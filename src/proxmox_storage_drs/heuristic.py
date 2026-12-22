# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The dependency-free heuristic solver. See IMPLEMENTATION_PLAN.md section 5.5.

Seed from the current assignment, repair any (C5) reserve violation first
and unconditionally (never traded against balance -- section 13), then
descend the section 5.4 objective with single-disk moves and pairwise
swaps until nothing improves it or ``heuristic_iterations`` is reached.

``evaluate_assignment()`` is the one place the section 5.4 objective is
computed from an arbitrary candidate assignment -- built specifically so
``optimize.py`` (the MILP path) can call the identical
function section 5.5 requires ("the heuristic must use the same
feasibility and objective functions as the MILP path so the two backends
are directly comparable"). Everything here is pure: no network I/O, and
no ``state.json`` access of its own -- ``run_heuristic()``'s
``cooldown_storages`` parameter is a plain, already-derived
``frozenset[str]`` its caller (`cli.py`, via
``state.active_storage_cooldowns()``) computes, not a `state.State` this
module reads itself.

**Implements** section 6's "a storage involved in a migration within
`cooldown_per_storage` accepts no new incoming moves": `_descend()`
excludes any storage in ``cooldown_storages`` as a move/swap
*destination* (never as a source -- a disk is always free to move away
from one). `_repair()` deliberately does **not** consult it at all; see
that function's own docstring for why a live (C5) violation is never
deferred for a storage cooldown, mirroring the reserve-override exemption
already established in `gates.py`/`payback.py`.

**Also implements** ``exclude.storages`` (section 5.3 (C2)): a storage with
``excluded=True`` is refused as a destination by every move kind, repair
included, through `topology.storage_accepts_incoming()`. The disks on it
are pinned by `topology.py`, so it never sends either.

**Descend's neighbourhood is single-disk moves, pairwise swaps, and
whole-VM co-relocation** (a multi-disk VM's every movable disk moved to
one target storage together, in the same step -- see `_descend()`'s own
docstring for why this had to be added beyond the plan's own step 3
wording: without it, a multi-disk VM entirely on one overloaded storage
can leave descend with *zero* improving moves at all, confirmed live on a
real production cluster).

**Not implemented in this pass:** heuristic step 4, "polish" (reuniting a
fragmented VM when doing so does not worsen imbalance beyond
``imbalance_threshold``) for the *N-way rotation* case whole-VM
co-relocation above does not cover -- e.g. disk A needs S1→S2, disk B
needs S2→S3, and disk C needs S3→S1 in a cycle, no single disk's own move
improving on its own and no two disks belonging to the same VM. The
section 14 acceptance fixture's exact three-move and two-move solutions
are both reachable by repair+descend alone (verified in
``tests/unit/test_heuristic.py``): the objective's own ``kappa`` term
already makes descend prefer co-location whenever it does not cost more
than it is worth, which covers everything the fixture exercises. A real
gap, not forgotten, just not yet needed to pass the one fixture that
exists to prove this module correct.

**(C2)'s format-compatibility eligibility rule** (a storage that cannot
hold a disk's format is fixed `x_{d,s}=0`) is implemented here the same
way the MILP path implements it (section 12's phase 13): every
candidate-generating function below (`_single_move_trials`,
`_swap_trials`, `_vm_relocation_trials`, `_best_repair_candidate`'s target
loop, `best_single_disk_alternative`) excludes a target storage whose
`allowed_formats` does not contain the format the disk would arrive in
(`topology.storage_accepts_format` of `topology.target_format`, section
5.3.2's `phi(d,s)`: the storage's `enforce_format` when it sets one) -- a swap
excludes the pair unless *both* legs are eligible. The section 14 fixture is homogeneous (all three
storages accept the same format) and does not exercise this; section
14.8's ``free-space-repair.yaml`` does.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from proxmox_storage_drs.config import ObjectiveConfig
from proxmox_storage_drs.reserve import (
    ReserveStatus,
    compute_reserve_status,
    split_peak_footprints_bytes,
    split_vm_caps,
)
from proxmox_storage_drs.topology import (
    Disk,
    Group,
    Storage,
    small_disk_placement_ok,
    small_disks_follow_their_vm,
    storage_accepts_format,
    storage_accepts_incoming,
    target_format,
)

# Every byte-valued objective term (`gamma`, and `r_s` for reporting) is
# expressed in TiB here, matching `objective.gamma_move_bytes_per_tib` and
# the section 14 worked example's own units -- this is the plain,
# floating-point objective at true weights, not a solver's rescaled one
# (section 5.5), so there is no reason to use anything but the
# unit the config and the worked example already use.
_BYTES_PER_TIB = 1 << 40

# Section 5.4's phi(z): the share of `objective.beta_move_count` that a move of a disk
# of z bytes pays. The full charge from 512 GiB on, less in proportion below that, and
# never less than a fifth: a small disk is quick and low-risk to move, but every move
# still costs a VM lock and a source clean-up, so it is never nearly free.
_FULL_MOVE_CHARGE_BYTES = 512 << 30
_MIN_MOVE_CHARGE_FRACTION = 0.2

Assignment = dict[str, str]  # topology.Disk.key -> storage id


def move_charge_fraction(size_bytes: int) -> float:
    """The share (0.2 to 1.0) of ``objective.beta_move_count`` that moving a disk of
    ``size_bytes`` costs. The one implementation both solvers use. Does not handle
    ``migration.tiny_disk_bytes``: the caller charges a disk below it nothing.
    See IMPLEMENTATION_PLAN.md section 5.4."""
    return min(1.0, max(_MIN_MOVE_CHARGE_FRACTION, size_bytes / _FULL_MOVE_CHARGE_BYTES))


def break_even_disk_tib(objective: ObjectiveConfig) -> float | None:
    """``X*`` in TiB: the smallest disk whose move the data-spread term alone can pay
    for, or ``None`` when no size can (``2 delta <= gamma``).

    Gain and cost are ``2 delta X`` and ``beta phi(X) + gamma X``. On the minimum charge
    the break-even is ``0.2 beta / (2 delta - gamma)``. If that lies above the size where
    the minimum ends, the charge grows at least as fast as the gain until it is full, and
    the break-even is the full-charge one. See IMPLEMENTATION_PLAN.md section 5.4."""
    gain_per_tib = 2 * objective.delta_capacity_spread - objective.gamma_move_bytes_per_tib
    if gain_per_tib <= 0:
        return None
    full_tib = _FULL_MOVE_CHARGE_BYTES / _BYTES_PER_TIB
    on_minimum = _MIN_MOVE_CHARGE_FRACTION * objective.beta_move_count / gain_per_tib
    if on_minimum <= _MIN_MOVE_CHARGE_FRACTION * full_tib:
        return on_minimum
    return objective.beta_move_count / gain_per_tib


@dataclass(frozen=True, slots=True)
class ObjectiveBreakdown:
    """The section 5.4 objective, evaluated for one candidate assignment,
    broken into its seven terms -- kept separate rather than collapsed into
    only ``total`` because ``explain`` (``cli._render_group_explain_human()``'s
    "objective:" line) needs to show the arithmetic, not just the answer,
    and because tests cross-checking this against the section 14 worked
    example need each term individually."""

    imbalance_term: float  # alpha * (sum(e_s) [l1] or max(u_s) [minmax] -- objective.spread_metric)
    # beta * sum(move_charge_fraction) over the disks that moved AT OR ABOVE
    # migration.tiny_disk_bytes (D^big, section 5.4)
    move_count_term: float
    bytes_moved_term: float  # gamma * TiB moved, D^big only (section 5.4)
    fragmentation_term: float  # kappa * affinity_debt -- affinity_debt = sum(w_v * extra storages)
    capacity_spread_term: float  # delta * sum(d_s) with d_s in TiB, section 5.3 (C7)
    reserve_penalty_term: float  # objective.reserve_violation_penalty * TiB short
    spread_e: dict[str, float]  # storage id -> e_s = |u_s - u*|, for reporting (both metrics)
    utilization: dict[str, float]  # storage id -> u_s, for reporting and the minmax metric
    fill_fraction: dict[str, float]  # storage id -> b_s = used/capacity, section 5.3 (C7)
    fill_deviation: dict[str, float]  # storage id -> d_s = |B_s - b_bar * C_s| in TiB
    reserve_statuses: dict[str, ReserveStatus]  # storage id -> (C4)/(C5) at this assignment
    moved_disk_keys: frozenset[str]  # every disk that moved, tiny disks included (for reporting)
    # Section 7.2's raw (kappa-unscaled) A = sum(w_v * extra storages) -- payback.py's
    # compute_benefit_load_seconds() needs this via raw_affinity_debt(), never fragmentation_term
    # (REVIEW.md R-01's discipline: never pass an already-weighted quantity across that boundary).
    affinity_debt: float = 0.0
    vm_weights: dict[int, float] = field(default_factory=dict)  # vmid -> w_v
    # Section 5.3.3 (C9): mu * sum(o_v) in TiB, and the o_v behind it (bytes, per VM in V^split).
    split_excess_term: float = 0.0
    split_excess_bytes: dict[int, int] = field(default_factory=dict)  # vmid -> o_v
    split_caps_bytes: dict[int, int] = field(default_factory=dict)  # vmid -> T_v
    split_peak_bytes: dict[int, int] = field(default_factory=dict)  # vmid -> max_s F_{v,s}

    @property
    def total(self) -> float:
        """Sum of the seven terms of the objective, in objective units.

        The terms have no common unit. Each is already scaled by its weight in
        ``objective``. A lower total is a better assignment.
        """
        return (
            self.imbalance_term
            + self.move_count_term
            + self.bytes_moved_term
            + self.fragmentation_term
            + self.capacity_spread_term
            + self.split_excess_term
            + self.reserve_penalty_term
        )

    @property
    def moves(self) -> int:
        """Number of disks that changed storage, in this assignment.

        Counts every disk that moved, including disks below ``migration.tiny_disk_bytes``.
        A disk in the same storage as its current storage is not counted.
        """
        return len(self.moved_disk_keys)


@dataclass(frozen=True, slots=True)
class HeuristicResult:
    """One group's heuristic solve. ``assignment`` is the final target
    placement (every disk, pinned or not -- a pinned disk's entry always
    equals its ``current_storage``, by construction, never by having been
    specially checked); ``initial`` is section 14.2's "before" for the same
    breakdown, so a caller can report the improvement without re-deriving
    it."""

    assignment: Assignment
    breakdown: ObjectiveBreakdown
    initial_breakdown: ObjectiveBreakdown
    repair_moves: int  # how many of `breakdown.moves` were forced by (C5)


def _movable_disks(group: Group) -> tuple[Disk, ...]:
    """`D^mov` (section 5.3): disks (C2) has not fixed in place. A pinned
    disk's assignment entry is never touched by any function in this
    module -- it is seeded to `current_storage` and every search step here
    iterates `_movable_disks()`, never `group.disks`, when proposing a
    change."""
    return tuple(d for d in group.disks if d.pinned_reason is None)


def seed_assignment(group: Group) -> Assignment:
    """Section 5.5 step 1: "seed with the current assignment (not from
    scratch -- we are minimizing *change*)." Every disk, pinned or not."""
    return {d.key: d.current_storage for d in group.disks}


def group_average_utilization(group: Group, load_by_key: Mapping[str, float]) -> float:
    """`u* = (Sum_d l_d) / (Sum_s c_s)` (C6) -- a constant under any
    reassignment of `D`'s own disks (section 5.3): moving a disk changes
    which storage its load counts toward, never the group's total load or
    total capability. Computed once per group, not once per candidate."""
    total_load = sum(load_by_key.get(d.key, 0.0) for d in group.disks)
    total_capability = sum(s.capability_weight for s in group.storages)
    return total_load / total_capability if total_capability else 0.0


def group_average_fill(group: Group) -> float:
    """`b_bar = (Sum_d z_d + Sum_s U^ext) / (Sum_s C_s)` (section 5.3 (C7)) -- a
    constant under any reassignment of `D`'s own disks, exactly like `u*`
    (`group_average_utilization`): moving a disk changes which storage its
    bytes count toward, never the group's total managed+foreign bytes or
    total capacity. Unlike `u*` this needs no per-candidate load lookup at
    all -- every disk's `z_d` is fixed regardless of assignment -- so it
    takes only ``group``, not ``reserve_statuses`` (which *is*
    assignment-dependent, since a pinned disk's byte contribution still
    only counts toward whichever storage `storage_of()` resolves it to)."""
    total_used = sum(d.size_bytes for d in group.disks) + sum(
        s.foreign_used_bytes for s in group.storages
    )
    total_capacity = sum(s.capacity_bytes for s in group.storages)
    return total_used / total_capacity if total_capacity else 0.0


def active_split_caps(group: Group, objective: ObjectiveConfig) -> dict[int, int]:
    """``{vmid: T_v}`` for ``V^split`` (section 5.3.3), or empty when the rule is off --
    either ``snapshot_reserve.split_vm_footprint`` is ``null`` (``group.
    split_vm_footprint_bytes is None``) or ``objective.mu_vm_split_per_tib`` is 0, which
    disables the term, the weight rule and the gate together. The one place that decision
    is made, for the heuristic, both MILP stages, the gate and payback."""
    if objective.mu_vm_split_per_tib <= 0:
        return {}
    return split_vm_caps(group.disks, group.split_vm_footprint_bytes)


def compute_vm_weights(
    group: Group,
    load_by_key: Mapping[str, float],
    vmids: Iterable[int],
    split_vmids: Iterable[int] = (),
) -> dict[int, float]:
    """Section 5.4's `w_v = max(1, l_v / l_bar)` -- the per-VM weight that
    scales `kappa`'s fragmentation term, shared by `evaluate_assignment()`
    below and the `optimize.py` MILP path (AGENTS.md section 5: one
    implementation, every caller).

    `l_v = Sum_{d in D: v(d)=v} l_d` is the VM's total load across *every*
    one of its disks in the group -- **pinned disks included**, since their
    I/O is the VM's I/O regardless of whether `objective.
    affinity_counts_pinned_disks` counts them toward the fragmentation
    *count* itself. `l_bar = T_g / |V|` -- but here `|V|` is **every
    distinct vmid with a disk in the group at all**, pinned-only VMs
    included, not merely the (possibly narrower) `vmids` this function
    returns weights *for* -- section 14.7's own worked number is explicit
    about this: with VM 309 pinned out of the kappa sum entirely, `l_bar`
    still reads `6.0/3`, dividing by all three of the group's VMs, not the
    two left in `V` once 309 drops out. A VM's contribution to "what a
    typical VM's load looks like" does not depend on whether its own disks
    happen to be movable right now. Both `l_v` and `l_bar` are constants
    under any reassignment of `D` (a disk's `vmid` never changes), exactly
    like `group_average_utilization()`/`group_average_fill()` above --
    computed once per group and folded into the objective as data, never a
    solver variable (section 5.4: "w_v is data, not a variable").

    The floor of 1 keeps a quiet VM's fragmentation weighted exactly as it
    was before this term existed; only VMs doing above-average I/O are
    weighted up. Returns an empty dict for an empty `vmids` (no VMs to
    weight) and weights every VM at 1.0 when the group's total load is 0
    (division would otherwise be undefined, and an idle group has no basis
    to weight one VM over another).

    ``split_vmids`` is ``V^split`` (section 5.3.3): a VM the split rule says should be
    spread gets ``w_v = 1`` whatever its I/O -- the weight exists to keep a busy VM
    together, and its I/O must not veto the policy."""
    vmid_list = list(vmids)
    split = frozenset(split_vmids)
    if not vmid_list:
        return {}
    all_vmids = {disk.vmid for disk in group.disks}
    load_per_vm: dict[int, float] = {v: 0.0 for v in vmid_list}
    for disk in group.disks:
        if disk.vmid in load_per_vm:
            load_per_vm[disk.vmid] += load_by_key.get(disk.key, 0.0)
    total_load = sum(load_by_key.get(d.key, 0.0) for d in group.disks)
    average_load_per_vm = total_load / len(all_vmids)
    if not average_load_per_vm:
        return {v: 1.0 for v in vmid_list}
    return {
        v: 1.0 if v in split else max(1.0, load_per_vm[v] / average_load_per_vm) for v in vmid_list
    }


def raw_capacity_spread(breakdown: ObjectiveBreakdown) -> float:
    """Section 7.2's unweighted ``F`` -- ``sum(d_s)``, always L1 regardless of
    ``objective.spread_metric`` (section 5.4: "the term is L1 and stays L1
    whatever ``objective.spread_metric`` is set to"). As with
    ``raw_spread()``/``imbalance_term``, ``payback.py`` needs this raw
    quantity rather than ``breakdown.capacity_spread_term``, which is
    already scaled by ``objective.delta_capacity_spread`` (REVIEW.md R-01)."""
    return sum(breakdown.fill_deviation.values())


def raw_spread(breakdown: ObjectiveBreakdown, spread_metric: str) -> float:
    """Section 7.2's unweighted ``E`` -- ``sum(e_s)`` (``"l1"``) or
    ``max(u_s)`` (``"minmax"``) -- as distinct from
    ``breakdown.imbalance_term``, which is that same quantity multiplied by
    ``objective.alpha_spread`` for section 5.4's *solver* objective.
    ``payback.py``'s ``compute_benefit_load_seconds()`` needs this raw
    quantity: section 7.2 defines ``E_before = Sum_s e_s`` with no alpha
    factor, so passing ``imbalance_term`` instead would make the payback
    ratio depend on a solver tuning knob rather than only on the imbalance
    reduction and migration cost a plan actually produces (REVIEW.md
    R-01)."""
    if spread_metric == "minmax":
        return max(breakdown.utilization.values()) if breakdown.utilization else 0.0
    return sum(breakdown.spread_e.values())


def raw_split_excess_tib(breakdown: ObjectiveBreakdown) -> float:
    """Section 7.2's unweighted ``O = sum_{v in V^split} o_v`` in TiB, as distinct from
    ``breakdown.split_excess_term`` (already scaled by ``mu``) -- the same raw-quantity
    discipline as ``raw_spread()`` (REVIEW.md R-01)."""
    return sum(breakdown.split_excess_bytes.values()) / _BYTES_PER_TIB


def raw_affinity_debt(breakdown: ObjectiveBreakdown) -> float:
    """Section 7.2's unweighted (by ``kappa``, but ``w_v``-weighted) ``A`` --
    ``Sum_v w_v * (extra storages)``, as distinct from
    ``breakdown.fragmentation_term``, which is that same quantity multiplied
    by ``objective.kappa_vm_affinity`` for section 5.4's *solver* objective.
    ``payback.py``'s ``compute_benefit_load_seconds()`` needs this raw
    quantity for the same reason ``raw_spread()``/``raw_capacity_spread()``
    do (REVIEW.md R-01): passing the already-``kappa``-scaled term would
    double-apply the weight."""
    return breakdown.affinity_debt


def evaluate_assignment(
    group: Group,
    assignment: Assignment,
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    average_utilization: float,
    average_fill: float,
    tiny_disk_bytes: int = 0,
) -> ObjectiveBreakdown:
    """Section 5.4's objective for one candidate ``assignment``.

    ``average_utilization`` is ``u*`` (see ``group_average_utilization``)
    and ``average_fill`` is ``b_bar`` (see ``group_average_fill``) -- both
    parameters, not recomputed here, since every candidate evaluated during
    a single heuristic run shares the same values and recomputing them from
    scratch on every call would be pure waste.

    ``objective.spread_metric`` picks (C6)'s two alternative imbalance
    forms (section 5.4): ``"l1"`` (default) is ``alpha * sum(e_s)``, the
    sum of every storage's absolute deviation from ``u*``; ``"minmax"`` is
    ``alpha * max(u_s)`` -- the plan's own "``t >= u_s`` for all s", the
    *raw* utilization of the single hottest storage, not the largest
    deviation from ``u*`` (those are not the same quantity: minmax is
    "indifferent to everything below" the hottest storage, which a
    deviation-based measure is not, since a storage far *below* u* would
    also produce a large deviation). ``spread_e``/``utilization`` are
    always both populated regardless of which metric is selected, so a
    caller (or a test) can inspect either view either way.
    """

    def storage_of(disk: Disk) -> str:
        """Return the storage of ``disk`` in the assignment under evaluation.

        A disk that is not in the assignment keeps its current storage.
        """
        return assignment.get(disk.key, disk.current_storage)

    reserve_statuses: dict[str, ReserveStatus] = {}
    spread_e: dict[str, float] = {}
    utilization: dict[str, float] = {}
    fill_fraction: dict[str, float] = {}
    fill_deviation: dict[str, float] = {}
    for storage in group.storages:
        status = compute_reserve_status(storage, group.disks, storage_of=storage_of)
        reserve_statuses[storage.id] = status
        load = sum(load_by_key.get(d.key, 0.0) for d in group.disks if storage_of(d) == storage.id)
        u_s = load / storage.capability_weight if storage.capability_weight else 0.0
        utilization[storage.id] = u_s
        spread_e[storage.id] = abs(u_s - average_utilization)
        b_s = status.managed_used_bytes / storage.capacity_bytes if storage.capacity_bytes else 0.0
        fill_fraction[storage.id] = b_s
        # Section 5.3 (C7): absolute TiB off the capacity-proportional share, so a
        # TiB moved toward the targets earns 2*delta whatever the group's size.
        fill_deviation[storage.id] = (
            abs(status.managed_used_bytes - average_fill * storage.capacity_bytes) / _BYTES_PER_TIB
            if average_fill
            else 0.0
        )

    if objective.spread_metric == "minmax":
        spread = max(utilization.values()) if utilization else 0.0
    else:
        spread = sum(spread_e.values())
    capacity_spread = sum(fill_deviation.values())

    moved = frozenset(
        d.key for d in group.disks if assignment.get(d.key, d.current_storage) != d.current_storage
    )
    # Section 5.4's D^big: beta/gamma range only over moved disks at or above
    # tiny_disk_bytes -- `moved` itself (and moved_disk_keys below, and the
    # reported move count elsewhere) still includes a tiny disk, since it is
    # a real scheduled move, just a free one for these two terms.
    big_moved_disks = [d for d in group.disks if d.key in moved and d.size_bytes >= tiny_disk_bytes]
    move_charges = sum(move_charge_fraction(d.size_bytes) for d in big_moved_disks)
    bytes_moved_tib = sum(d.size_bytes for d in big_moved_disks) / _BYTES_PER_TIB
    reserve_shortfall_tib = (
        sum(s.shortfall_bytes for s in reserve_statuses.values()) / _BYTES_PER_TIB
    )

    fragmentation_disks = (
        group.disks if objective.affinity_counts_pinned_disks else _movable_disks(group)
    )
    storages_per_vm: dict[int, set[str]] = {}
    for disk in fragmentation_disks:
        storages_per_vm.setdefault(disk.vmid, set()).add(storage_of(disk))
    # Section 5.4's w_v = max(1, l_v/l_bar): V is exactly the set of vmids
    # the fragmentation sum ranges over (respecting
    # objective.affinity_counts_pinned_disks), but l_v itself always sums a
    # VM's *entire* load, pinned disks included (compute_vm_weights()'s own
    # docstring) -- affinity_counts_pinned_disks only decides V's
    # membership, never which disks count toward a member's own l_v.
    split_caps = active_split_caps(group, objective)
    vm_weights = compute_vm_weights(group, load_by_key, sorted(storages_per_vm), split_caps)
    affinity_debt = sum(
        vm_weights[v] * max(0, len(storages) - 1) for v, storages in storages_per_vm.items()
    )

    # Section 5.3.3 (C9): o_v is the peak footprint beyond the cap, charged at mu per TiB.
    peaks = split_peak_footprints_bytes(
        group.storages, group.disks, split_caps, storage_of=storage_of
    )
    excess = {vmid: max(0, peaks[vmid] - cap) for vmid, cap in split_caps.items()}
    split_excess_term = objective.mu_vm_split_per_tib * sum(excess.values()) / _BYTES_PER_TIB

    return ObjectiveBreakdown(
        imbalance_term=objective.alpha_spread * spread,
        move_count_term=objective.beta_move_count * move_charges,
        bytes_moved_term=objective.gamma_move_bytes_per_tib * bytes_moved_tib,
        fragmentation_term=objective.kappa_vm_affinity * affinity_debt,
        capacity_spread_term=objective.delta_capacity_spread * capacity_spread,
        reserve_penalty_term=objective.reserve_violation_penalty * reserve_shortfall_tib,
        spread_e=spread_e,
        utilization=utilization,
        fill_fraction=fill_fraction,
        fill_deviation=fill_deviation,
        reserve_statuses=reserve_statuses,
        moved_disk_keys=moved,
        affinity_debt=affinity_debt,
        vm_weights=vm_weights,
        split_excess_term=split_excess_term,
        split_excess_bytes=excess,
        split_caps_bytes=dict(split_caps),
        split_peak_bytes=peaks,
    )


@dataclass(frozen=True, slots=True)
class RejectedCandidate:
    """One single-disk move, evaluated and found not worth taking --
    ``explain``'s answer to "the gate wanted to act; why didn't anything
    move?" (found needed for real, dogfooding against a live cluster: a
    two-disk VM sitting entirely on one storage means the *only* move that
    meaningfully improves spread also fragments that VM across two
    storages, and ``objective.kappa_vm_affinity``'s penalty for that can
    legitimately outweigh the improvement. The solver is correct to reject
    it -- this is not a bug -- but an operator reading `explain` deserves
    to see the arithmetic that made "do nothing" win, not silence)."""

    disk_key: str
    vmid: int
    device: str
    from_storage: str
    to_storage: str
    baseline: ObjectiveBreakdown
    breakdown: ObjectiveBreakdown

    @property
    def worse_by(self) -> float:
        """How much the alternative is worse than the baseline, in objective units.

        This is ``breakdown.total - baseline.total``. A positive value means the
        alternative has the higher objective, so the baseline wins. The ``explain``
        report shows this value.
        """
        return self.breakdown.total - self.baseline.total


def best_single_disk_alternative(
    group: Group,
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    average_utilization: float,
    average_fill: float,
    baseline: ObjectiveBreakdown,
    tiny_disk_bytes: int = 0,
) -> RejectedCandidate | None:
    """The single-disk move closest to being worth taking, among every
    (movable disk, other group storage) pair -- section 5.3's neighbourhood
    restricted to one move at a time, evaluated in full via
    :func:`evaluate_assignment` rather than sampled or approximated: a
    group's disk-count x storage-count is always small enough for this to
    be cheap, which is exactly why `explain` (unlike `plan`, which must
    stay fast enough to run every cycle) can afford to do it. Returns
    ``None`` when the group has no movable disk or only one storage --
    i.e. no alternative to compare against ever existed."""
    best: RejectedCandidate | None = None
    for disk in _movable_disks(group):
        for storage in group.storages:
            if storage.id == disk.current_storage:
                continue
            if not storage_accepts_format(storage, target_format(disk, storage)):
                continue  # (C2): fixed x_{d,s}=0, not a real alternative
            if not small_disk_placement_ok(
                group, disk, storage.id, lambda d: d.current_storage, tiny_disk_bytes
            ):
                continue  # (C8): a small disk alone is not a real alternative either
            assignment = seed_assignment(group)
            assignment[disk.key] = storage.id
            breakdown = evaluate_assignment(
                group,
                assignment,
                load_by_key,
                objective,
                average_utilization,
                average_fill,
                tiny_disk_bytes,
            )
            if best is None or breakdown.total < best.breakdown.total:
                best = RejectedCandidate(
                    disk_key=disk.key,
                    vmid=disk.vmid,
                    device=disk.device,
                    from_storage=disk.current_storage,
                    to_storage=storage.id,
                    baseline=baseline,
                    breakdown=breakdown,
                )
    return best


_RepairCandidate = tuple[float, Disk, str, bool, int]  # ratio, disk, target_id, worsens, used


def _best_repair_candidate(
    group: Group,
    assignment: Assignment,
    movable: tuple[Disk, ...],
    worst_id: str,
    current_total_shortfall: int,
    tiny_disk_bytes: int = 0,
) -> _RepairCandidate | None:
    """The inner search of one `_repair` iteration, factored out only to
    keep that function's own branching within the project's complexity
    limit -- picks, among every (disk on `worst_id`, other target) pair,
    the one with the highest group-wide shortfall reduction per byte, then
    not worsening the target, then the target with the least existing
    usage (section 5.5: "the feasible storage with the lowest u_s"; used
    bytes is a monotonic proxy for u_s here since every candidate compared
    is a trial where load itself has not changed)."""
    best: _RepairCandidate | None = None
    for disk in movable:
        if assignment.get(disk.key, disk.current_storage) != worst_id or disk.size_bytes <= 0:
            continue
        for target in group.storages:
            if target.id == worst_id or not storage_accepts_incoming(target):
                continue  # an excluded storage (exclude.storages) is never a repair target
            if not storage_accepts_format(target, target_format(disk, target)):
                continue  # (C2): fixed x_{d,s}=0, not a real repair target
            trial = dict(assignment)
            trial[disk.key] = target.id

            def trial_storage_of(d: Disk, _trial: Assignment = trial) -> str:
                """Return the storage of ``d`` in the trial assignment.

                A disk that is not in the trial assignment keeps its current storage.
                """
                return _trial.get(d.key, d.current_storage)

            # (C8): a small disk is never a repair on its own -- it frees
            # under tiny_disk_bytes of a shortfall while splitting its VM.
            if not small_disks_follow_their_vm(group, trial_storage_of, tiny_disk_bytes):
                continue

            trial_total = sum(
                compute_reserve_status(s, group.disks, storage_of=trial_storage_of).shortfall_bytes
                for s in group.storages
            )
            reduction = current_total_shortfall - trial_total
            if reduction <= 0:
                continue
            ratio = reduction / disk.size_bytes

            target_status = compute_reserve_status(target, group.disks, storage_of=trial_storage_of)
            candidate: _RepairCandidate = (
                ratio,
                disk,
                target.id,
                target_status.violated,
                target_status.managed_used_bytes,
            )
            if best is None or (ratio, not candidate[3], -candidate[4]) > (
                best[0],
                not best[3],
                -best[4],
            ):
                best = candidate
    return best


def _repair(
    group: Group,
    assignment: Assignment,
    tiny_disk_bytes: int = 0,
) -> tuple[Assignment, int]:
    """Section 5.5 step 2: "while any `s` violates (C5), move the disk from
    `s` that most reduces the violation per byte moved, to the feasible
    storage with the lowest `u_s`."

    Each candidate is judged by the reduction in the **group-wide total**
    shortfall, not the source storage's shortfall alone: moving a disk off
    a violating storage always reduces *that* storage's own shortfall (it
    has fewer bytes and, if anything, a smaller or equal largest-disk
    requirement), but it can just as easily create or worsen a violation
    on whichever storage receives it -- reducing the source's problem
    while making the group's total worse, or merely relocating it rather
    than repairing it. Requiring the *group* total to strictly decrease is
    what makes the loop's termination bound below actually correct, and
    is also what stops it from oscillating a disk back and forth between
    two storages that can never both hold it -- an earlier version of this
    function checked only the source and did exactly that (see
    ``test_repair_does_not_oscillate_when_no_target_can_fully_absorb_the_violation``).
    Bounded generously (movable disks times storages) rather than tightly,
    since "one repair per disk" is not actually how many steps a multi-
    storage violation can need; the strict-decrease requirement is what
    actually guarantees termination, this bound is only a defensive cap.

    **Never consults ``gates.cooldown_per_storage``.** A storage's
    cooldown exists to reduce churn/wear on a target that was just written
    to -- a purely economic, hysteresis-style throttle, exactly the kind
    section 13's "the reserve is never traded against balance" already
    overrides everywhere else in this codebase (`gates.py`'s reserve
    override bypasses drift/imbalance; `payback.py`'s aggregate test is
    exempted for a reserve-fixing plan). A storage actively needed to
    resolve a live (C4)/(C5) violation is not a candidate an operator gets
    to defer because it was recently written to -- see
    ``docs/internals/15-state.md`` for this reasoning applied to
    `_descend()`'s own, non-exempt use of the same cooldown data.
    """
    assignment = dict(assignment)
    movable = _movable_disks(group)
    repairs = 0
    max_iterations = len(movable) * max(1, len(group.storages)) + 1

    def storage_of(disk: Disk) -> str:
        """Return the storage of ``disk`` in the assignment being repaired.

        A disk that is not in the assignment keeps its current storage.
        """
        return assignment.get(disk.key, disk.current_storage)

    for _ in range(max_iterations):
        statuses = {
            s.id: compute_reserve_status(s, group.disks, storage_of=storage_of)
            for s in group.storages
        }
        violating = [sid for sid, status in statuses.items() if status.violated]
        if not violating:
            break
        worst_id = max(violating, key=lambda sid: statuses[sid].shortfall_bytes)
        current_total = sum(status.shortfall_bytes for status in statuses.values())

        best = _best_repair_candidate(
            group, assignment, movable, worst_id, current_total, tiny_disk_bytes
        )
        if best is None:
            break  # no repair move helps: report the residual as unfixable (caller's job)
        _ratio, disk, target_id, _worsens, _used = best
        assignment[disk.key] = target_id
        repairs += 1

    return assignment, repairs


def _vm_relocation_candidates(movable: tuple[Disk, ...]) -> dict[int, tuple[Disk, ...]]:
    """Movable disks grouped by ``vmid``, for the "co-relocate this whole
    VM" candidate in :func:`_descend` -- restricted to a vmid with **more
    than one** movable disk, since a single-disk VM's co-relocation is
    already exactly the plain single-disk-move candidate. Computed once,
    outside `_descend()`'s own iteration loop: it depends only on `group`,
    never on the current trial assignment."""
    by_vmid: dict[int, list[Disk]] = {}
    for disk in movable:
        by_vmid.setdefault(disk.vmid, []).append(disk)
    return {vmid: tuple(disks) for vmid, disks in by_vmid.items() if len(disks) > 1}


def _best_of(
    trials: Iterable[Assignment],
    group: Group,
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    average_utilization: float,
    average_fill: float,
    best_value: float,
    best_assignment: Assignment | None,
    tiny_disk_bytes: int = 0,
) -> tuple[float, Assignment | None]:
    """Evaluates every candidate in ``trials`` against the shared
    section 5.4 objective, keeping whichever (including the incumbent
    ``best_value``/``best_assignment`` passed in) scores lowest --
    factored out of `_descend()`'s three candidate-generating helpers
    below purely to stay within this project's flake8 complexity limit,
    and so all three score candidates through the exact same comparison.

    Also the one place `_descend()` applies section 5.3 (C8): a candidate
    that leaves a small disk anywhere but its current storage or beside a
    larger disk of its VM is not a legal assignment, and is skipped rather
    than scored -- the MILP's own (C8) constraint, applied to the
    heuristic's neighbourhood."""
    for trial in trials:

        def trial_storage_of(d: Disk, _trial: Assignment = trial) -> str:
            """Return the storage of ``d`` in the trial assignment.

            A disk that is not in the trial assignment keeps its current storage.
            """
            return _trial.get(d.key, d.current_storage)

        if not small_disks_follow_their_vm(group, trial_storage_of, tiny_disk_bytes):
            continue
        value = evaluate_assignment(
            group,
            trial,
            load_by_key,
            objective,
            average_utilization,
            average_fill,
            tiny_disk_bytes,
        ).total
        if value < best_value:
            best_value = value
            best_assignment = trial
    return best_value, best_assignment


def _single_move_trials(
    assignment: Assignment,
    movable: tuple[Disk, ...],
    storages: tuple[Storage, ...],
    cooldown_storages: frozenset[str],
) -> Iterable[Assignment]:
    for disk in movable:
        here = assignment[disk.key]
        for target in storages:
            if (
                target.id == here
                or target.id in cooldown_storages
                or not storage_accepts_incoming(target)
            ):
                continue
            if not storage_accepts_format(target, target_format(disk, target)):
                continue  # (C2): fixed x_{d,s}=0
            trial = dict(assignment)
            trial[disk.key] = target.id
            yield trial


def _swap_trials(
    assignment: Assignment,
    movable: tuple[Disk, ...],
    storages_by_id: dict[str, Storage],
    cooldown_storages: frozenset[str],
) -> Iterable[Assignment]:
    for i, disk_a in enumerate(movable):
        for disk_b in movable[i + 1 :]:
            here_a = assignment[disk_a.key]
            here_b = assignment[disk_b.key]
            if here_a == here_b:
                continue  # no-op swap
            if here_a in cooldown_storages or here_b in cooldown_storages:
                continue  # the swap would send a disk to each of these
            if not (
                storage_accepts_incoming(storages_by_id[here_a])
                and storage_accepts_incoming(storages_by_id[here_b])
            ):
                continue  # exclude.storages: same two legs
            # (C2): a swap sends disk_a to here_b and disk_b to here_a -- both legs
            # must be format-eligible, or this pair fixes x_{d,s}=0 for it.
            if not storage_accepts_format(
                storages_by_id[here_b], target_format(disk_a, storages_by_id[here_b])
            ):
                continue
            if not storage_accepts_format(
                storages_by_id[here_a], target_format(disk_b, storages_by_id[here_a])
            ):
                continue
            trial = dict(assignment)
            trial[disk_a.key], trial[disk_b.key] = here_b, here_a
            yield trial


def _vm_relocation_trials(
    assignment: Assignment,
    vm_relocation_candidates: dict[int, tuple[Disk, ...]],
    storages: tuple[Storage, ...],
    cooldown_storages: frozenset[str],
) -> Iterable[Assignment]:
    for disks in vm_relocation_candidates.values():
        here = {assignment[d.key] for d in disks}
        for target in storages:
            if (
                here == {target.id}
                or target.id in cooldown_storages
                or not storage_accepts_incoming(target)
            ):
                continue
            # (C2): every disk in the VM must be format-eligible for the shared target.
            if any(
                not storage_accepts_format(target, target_format(disk, target)) for disk in disks
            ):
                continue
            trial = dict(assignment)
            for disk in disks:
                trial[disk.key] = target.id
            yield trial


# Above this many swap pairs, _descend() tries swaps only when no single
# move and no whole-VM relocation improves. About 100 movable disks.
EAGER_SWAP_PAIR_LIMIT = 5_000


def _descend_candidate_tiers(
    assignment: Assignment,
    movable: tuple[Disk, ...],
    vm_relocation_candidates: dict[int, tuple[Disk, ...]],
    storages: tuple[Storage, ...],
    storages_by_id: dict[str, Storage],
    cooldown_storages: frozenset[str],
    lazy_swaps: bool,
) -> tuple[Iterable[Assignment], ...]:
    """The candidate families of one `_descend()` step, as tiers scored in
    order. Eager (small groups): one tier holding all three families, so
    the step applies the best candidate of any kind -- what section 14's
    worked example needs to reach its proven optimum. Lazy (more than
    ``EAGER_SWAP_PAIR_LIMIT`` swap pairs): single moves and whole-VM
    relocations first, swaps as a second tier the caller only scores when
    the first tier improves nothing.

    Why lazy exists: swaps are O(n^2) candidates against O(n*|S|) for the
    other two -- 128,710 against 7,978 on a real 545-disk group, at 1.5 ms
    per full evaluation, 209 s per step. Section 5.5 keeps swaps for the
    case where no single move improves, and the lazy order still tries them
    exactly then, so descend still stops only where none of the three
    families improves. See IMPLEMENTATION_PLAN.md section 5.5."""
    singles = _single_move_trials(assignment, movable, storages, cooldown_storages)
    swaps = _swap_trials(assignment, movable, storages_by_id, cooldown_storages)
    relocations = _vm_relocation_trials(
        assignment, vm_relocation_candidates, storages, cooldown_storages
    )
    if lazy_swaps:
        return (itertools.chain(singles, relocations), swaps)
    return (itertools.chain(singles, swaps, relocations),)


def _descend(
    group: Group,
    assignment: Assignment,
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    average_utilization: float,
    average_fill: float,
    max_iterations: int,
    cooldown_storages: frozenset[str] = frozenset(),
    tiny_disk_bytes: int = 0,
) -> Assignment:
    """Section 5.5 step 3: repeatedly apply whichever single-disk move,
    pairwise swap, or whole-VM co-relocation (below) most improves the
    full objective; stop when nothing does, or after
    ``heuristic_iterations``. Swaps matter (the plan is explicit): when
    every storage is near its cap, no single move is feasible-and
    -improving, and only an exchange of two disks can help.

    **Whole-VM co-relocation, beyond what the plan's own step 3 names.**
    Moving every one of a multi-disk VM's movable disks to the same target
    storage together is *not* reachable by single-disk moves or pairwise
    swaps alone whenever the objective's own ``kappa`` (VM affinity) term
    is large enough to make every individual disk's move a net loss on its
    own -- moving one disk of an N-disk VM temporarily *fragments* it
    (paying `kappa`) before a second, third, ... move could reunite it
    elsewhere, and `_descend()` only ever accepts a single step that is
    *itself* improving. A swap does not help either: it exchanges two
    disks' positions with *each other*, never relocates a whole group of
    disks to a third storage together. Confirmed live on a real,
    heavily-imbalanced production cluster (two-disk VM entirely on one
    storage, `kappa_vm_affinity` at its default `0.50`): without this
    candidate, `_descend()` found *zero* improving moves at all and left
    the cluster at its full initial imbalance, even though relocating that
    one VM's disks together is a large, unambiguous improvement a MILP
    solver finds immediately -- the "dependency-free ... path for very large
    groups" the plan describes this heuristic as must not be able to get
    stuck this badly. Tried in the same "evaluate every candidate, apply
    the best one" step as single-disk moves and swaps, so it is scored by
    exactly the same objective and cannot itself ever choose a worse
    assignment.

    ``cooldown_storages`` (section 6: "a storage involved in a migration
    within `cooldown_per_storage` accepts no new incoming moves") excludes
    a storage as a *destination* only -- a disk already on one is free to
    move away, a swap involving one is skipped only because a swap always
    sends a disk *to* both storages it touches, and a whole-VM
    co-relocation is skipped as a target the same way for the same
    reason. Deliberately not consulted by ``_repair()`` -- see that
    function's own docstring for why a (C5) repair move ignores this the
    same way it ignores every other form of hysteresis (section 13)."""
    assignment = dict(assignment)
    movable = _movable_disks(group)
    vm_relocation_candidates = _vm_relocation_candidates(movable)
    storages_by_id = {s.id: s for s in group.storages}
    lazy_swaps = len(movable) * (len(movable) - 1) // 2 > EAGER_SWAP_PAIR_LIMIT
    current = evaluate_assignment(
        group,
        assignment,
        load_by_key,
        objective,
        average_utilization,
        average_fill,
        tiny_disk_bytes,
    ).total

    for _ in range(max_iterations):
        best_value: float = current
        best_assignment: Assignment | None = None

        for trials in _descend_candidate_tiers(
            assignment,
            movable,
            vm_relocation_candidates,
            group.storages,
            storages_by_id,
            cooldown_storages,
            lazy_swaps,
        ):
            best_value, best_assignment = _best_of(
                trials,
                group,
                load_by_key,
                objective,
                average_utilization,
                average_fill,
                best_value,
                best_assignment,
                tiny_disk_bytes,
            )
            if lazy_swaps and best_assignment is not None:
                break

        if best_assignment is None:
            break
        assignment = best_assignment
        current = best_value

    return assignment


def run_heuristic(
    group: Group,
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    heuristic_iterations: int = 5000,
    cooldown_storages: frozenset[str] = frozenset(),
    tiny_disk_bytes: int = 0,
) -> HeuristicResult:
    """Section 5.5's four-step heuristic (minus "polish"; see the module
    docstring), producing a :class:`HeuristicResult` for one group.

    ``load_by_key`` is ``loadmodel.GroupLoad.load_by_disk_key()``. The
    section 5.3.1 free-space requirement needs no parameter here: it is
    already resolved onto ``storage.free_space_soft_bytes`` per storage
    (``topology.py``), read directly by ``reserve.compute_reserve_status()``,
    the same way ``storage.reserve_factor`` already is.
    ``cooldown_storages`` -- storage ids currently within
    ``gates.cooldown_per_storage`` (``state.active_storage_cooldowns()``,
    bare ids for this group) -- is passed to ``_descend()`` only, never to
    ``_repair()``; see ``_repair()``'s own docstring for why a (C5) repair
    move is never blocked by it. ``tiny_disk_bytes`` is
    ``config.migration.tiny_disk_bytes`` (section 5.4's ``D^big``).
    """
    average_utilization = group_average_utilization(group, load_by_key)
    average_fill = group_average_fill(group)
    initial = seed_assignment(group)
    initial_breakdown = evaluate_assignment(
        group,
        initial,
        load_by_key,
        objective,
        average_utilization,
        average_fill,
        tiny_disk_bytes,
    )

    repaired, repair_moves = _repair(group, initial, tiny_disk_bytes)
    final = _descend(
        group,
        repaired,
        load_by_key,
        objective,
        average_utilization,
        average_fill,
        heuristic_iterations,
        cooldown_storages,
        tiny_disk_bytes,
    )
    final_breakdown = evaluate_assignment(
        group,
        final,
        load_by_key,
        objective,
        average_utilization,
        average_fill,
        tiny_disk_bytes,
    )
    return HeuristicResult(
        assignment=final,
        breakdown=final_breakdown,
        initial_breakdown=initial_breakdown,
        repair_moves=repair_moves,
    )
