# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Section 6: decide whether to act on a group at all, before the solver runs.

``evaluate_group_gates()`` is a pure function -- no network I/O, no
``state.json`` access -- taking an already-computed ``loadmodel.GroupLoad``,
the already-computed ``reserve.ReserveStatus`` per storage, the group's
``topology.Group`` (needed only for the capacity gate's `b_s`/`b_bar`,
section 5.3 (C7) -- `GroupLoad` carries I/O, never bytes/capacity), and
(once ``state.json`` exists; not yet written, see the ``last_load``
parameter's own note) the load vector recorded at the last *executed*
balance. This mirrors ``reserve.py``'s own framing: given the inputs,
evaluate one formula, so the solver and any read-only reporting command
call the exact same function rather than each re-deriving section 6's
rules.

**Cooldowns (``gates.cooldown_per_disk``/``cooldown_per_storage``) are
deliberately not here.** They do not decide whether to act on a *group* --
they pin individual disks/storages once a plan is already being built, the
same way (C2)'s other pin reasons do. That decision belongs with whatever
module builds the movable-disk set for the solver (`heuristic.py`/
`schedule.py`, phase 4, not yet written), not with this module's
act/no-act-per-group question.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from proxmox_storage_drs.config import GatesConfig, ObjectiveConfig
from proxmox_storage_drs.heuristic import active_split_caps, group_average_fill
from proxmox_storage_drs.loadmodel import GroupLoad
from proxmox_storage_drs.reserve import ReserveStatus, compute_reserve_status, vm_footprints_bytes
from proxmox_storage_drs.topology import (
    Disk,
    Group,
    disk_size_on,
    storage_accepts_format,
    storage_accepts_incoming,
    target_format,
)
from proxmox_storage_drs.units import format_bytes

# Section 6's "treat as fully drifted, proceed" degenerate case has no
# well-defined ratio (0/0) -- 1.0 (100%) is the sentinel used to mean
# exactly that: guaranteed to meet any `drift_threshold` in its valid
# range (0, 1], without claiming a specific, meaningless percentage.
_FULLY_DRIFTED = 1.0


@dataclass(frozen=True, slots=True)
class GateDecision:
    """One group's act/no-act verdict, section 6, with the reasoning shown
    (phase 3's own "done when") -- ``reason`` is meant to be printed
    verbatim, not just logged."""

    act: bool
    reason: str
    reserve_override: bool
    # None means "not evaluated" -- the reserve override short-circuited
    # before reaching that gate, not that it evaluated to zero.
    drift_fraction: float | None
    imbalance_fraction: float | None
    # None means "not evaluated": gates.capacity_spread_threshold is null,
    # or the group holds no data at all (mean fill 0, section 5.3 (C7)).
    capacity_fraction: float | None = None
    # The large VM that opened the group through the split gate (section 6), None otherwise.
    split_vmid: int | None = None
    # Storages short today that no plan clears (sorted ids). ``evaluate_group_gates`` never
    # sets it: ``cli._plan_group`` does, after the solve, when it withdraws the reserve override.
    unfixable_reserve_storages: tuple[str, ...] = ()


def _l1_drift(load_now: Mapping[str, float], load_last: Mapping[str, float]) -> tuple[float, float]:
    """``(‖ℓ_last‖₁, ‖ℓ_now − ℓ_last‖₁)`` over the **union** of disk keys
    present in either vector (section 6: "a disk created since the last
    balance therefore contributes its full current load to the numerator,
    and a deleted disk contributes its full former load"), a missing key
    treated as load 0 in the vector it is absent from.
    """
    keys = set(load_now) | set(load_last)
    l1_last = sum(abs(load_last.get(key, 0.0)) for key in keys)
    l1_diff = sum(abs(load_now.get(key, 0.0) - load_last.get(key, 0.0)) for key in keys)
    return l1_last, l1_diff


def _capacity_spread(group: Group, reserve_statuses: Mapping[str, ReserveStatus]) -> float | None:
    """Section 5.3 (C7)'s `(max_s b_s - min_s b_s) / b_bar`, or ``None``
    when the gate cannot fire at all: "if b_bar = 0 the group holds no
    data: the term is inactive" -- an empty group has nothing to spread.
    ``reserve_statuses[s.id].managed_used_bytes`` already includes
    ``s.foreign_used_bytes`` (``reserve.compute_reserve_status()``), and
    ``heuristic.group_average_fill()`` is the one implementation of
    `b_bar` (AGENTS.md section 5), shared with the objective evaluator."""
    b_bar = group_average_fill(group)
    if not b_bar:
        return None
    fills = [
        reserve_statuses[s.id].managed_used_bytes / s.capacity_bytes
        for s in group.storages
        if s.capacity_bytes
    ]
    if not fills:
        return None
    return (max(fills) - min(fills)) / b_bar


def split_gate(
    group: Group,
    objective: ObjectiveConfig,
    cooldown_storages: frozenset[str] = frozenset(),
) -> tuple[int, str] | None:
    """Section 6's split gate: ``(vmid, reason)`` for the first large VM (``V^split``,
    section 5.3.3) with a movable disk ``d`` and an eligible storage ``s != sigma_0(d)`` (C2,
    not in cooldown) such that moving ``d`` alone to ``s`` strictly lowers the VM's peak
    footprint and leaves ``s`` without a (C5) shortfall, by the one shared reserve function.
    ``None`` when none does -- or when the rule is off (``active_split_caps`` is empty).

    A sufficient test, not an exact one: a split only a *pair* of moves improves does not open
    the group by itself. The single-move test is what keeps the gate quiet once the job is
    done -- a VM at the best split its storages allow has no single move that lowers its peak.

    Cost: one footprint pass per large VM, then ``O(|S|)`` per (disk, target) pair to find the
    peak after the move, and a reserve evaluation only for the pairs that do lower it.
    """
    caps = active_split_caps(group, objective)
    storages_by_id = {s.id: s for s in group.storages}
    for vmid in sorted(caps):
        footprints = {
            s.id: vm_footprints_bytes(group.disks, s.id, storage=s).get(vmid, 0)
            for s in group.storages
        }
        current = max(footprints.values(), default=0)
        for disk in group.disks:
            if disk.vmid != vmid or disk.pinned_reason is not None:
                continue
            source = storages_by_id.get(disk.current_storage)
            for target in group.storages:
                if (
                    source is None
                    or target.id == disk.current_storage
                    or target.id in cooldown_storages
                    or not storage_accepts_incoming(target)
                    or not storage_accepts_format(target, target_format(disk, target))
                ):
                    continue
                after = dict(footprints)
                after[source.id] -= disk_size_on(disk, source)
                after[target.id] += disk_size_on(disk, target)
                if max(after.values()) >= current:
                    continue

                def trial(d: Disk, _disk: Disk = disk, _to: str = target.id) -> str:
                    """Return the storage that ``d`` would have after the trial move.

                    The disk ``_disk`` moves to ``_to``. Every other disk keeps its current storage.
                    """
                    return _to if d.key == _disk.key else d.current_storage

                if compute_reserve_status(target, group.disks, storage_of=trial).violated:
                    continue
                return vmid, (
                    f"VM {vmid} holds {format_bytes(current)} on one storage against a "
                    f"{format_bytes(caps[vmid])} cap (snapshot_reserve.split_vm_footprint), and "
                    f"moving {disk.display_id} to {target.id} would lower that -- acting now "
                    "regardless of I/O drift/imbalance"
                )
    return None


def evaluate_group_gates(
    group_load: GroupLoad,
    reserve_statuses: Mapping[str, ReserveStatus],
    group: Group,
    gates: GatesConfig,
    last_load: Mapping[str, float] | None,
    objective: ObjectiveConfig | None = None,
    cooldown_storages: frozenset[str] = frozenset(),
    ignore_reserve: bool = False,
) -> GateDecision:
    """Section 6, applied in the order it lists: reserve override, then
    the capacity gate, then the split gate, then drift, then imbalance. Any gate that decides
    ends evaluation there.

    ``reserve_statuses`` is keyed by storage id -- one entry per
    ``group_load.storages``, from ``reserve.compute_reserve_status()`` (the
    caller's job; this function only reads ``.violated``/``.managed_used_bytes``,
    per AGENTS.md section 5's "one implementation of every rule" -- this is
    not a second one). ``group`` is needed only for the capacity gate's
    `b_s`/`b_bar` (section 5.3 (C7)): unlike the imbalance gate, this
    cannot be derived from ``group_load`` alone, which carries I/O, never
    bytes/capacity. ``last_load`` is the load vector recorded at the
    group's last *executed* balance, keyed by ``topology.Disk.key`` --
    ``None`` means no such run has ever happened (or ``state.json`` was
    reset), which section 6's own degenerate-case table says skips the
    drift gate outright, not "treat as zero drift". Passing ``None``
    unconditionally is exactly correct for any caller that has no
    ``state.json`` to read yet (nothing in this codebase does, as of this
    module).

    ``ignore_reserve=True`` skips the reserve override and runs every other gate as usual
    (they still read ``reserve_statuses``). The reserve override exists for a shortfall that a
    plan can clear. A caller cannot know that before the solve, so ``cli._plan_group`` opens the
    group on the override, solves, and calls this function again with the flag set when the
    plan clears no storage. See IMPLEMENTATION_PLAN.md section 6.
    """
    violated = sorted(sid for sid, status in reserve_statuses.items() if status.violated)
    if violated and not ignore_reserve:
        return GateDecision(
            act=True,
            reason=(
                f"reserve violated on {', '.join(violated)}; acting now regardless of the "
                "normal drift/imbalance thresholds -- a capacity shortfall is never delayed "
                "by them"
            ),
            reserve_override=True,
            drift_fraction=None,
            imbalance_fraction=None,
            capacity_fraction=None,
        )

    # Capacity gate: the data-spread counterpart of the imbalance gate,
    # evaluated on fill fractions rather than loads (section 6). It
    # bypasses the drift and imbalance gates the same way the reserve
    # override does -- "a stable workload is not a reason to keep data
    # concentrated" -- so it is checked here, before drift, not folded
    # into the imbalance branch below. `null` disables it outright.
    capacity_fraction: float | None = None
    if gates.capacity_spread_threshold is not None:
        capacity_fraction = _capacity_spread(group, reserve_statuses)
        if capacity_fraction is not None and capacity_fraction >= gates.capacity_spread_threshold:
            return GateDecision(
                act=True,
                reason=(
                    f"capacity spread {capacity_fraction:.1%} meets or exceeds "
                    f"gates.capacity_spread_threshold ({gates.capacity_spread_threshold:.1%}) -- "
                    "acting now regardless of I/O drift/imbalance"
                ),
                reserve_override=False,
                drift_fraction=None,
                imbalance_fraction=None,
                capacity_fraction=capacity_fraction,
            )

    # Split gate (section 6): off unless the caller supplies the objective weights, so a caller
    # that does not know them cannot open a group on a rule it cannot price.
    if objective is not None:
        opened = split_gate(group, objective, cooldown_storages)
        if opened is not None:
            return GateDecision(
                act=True,
                reason=opened[1],
                reserve_override=False,
                drift_fraction=None,
                imbalance_fraction=None,
                capacity_fraction=capacity_fraction,
                split_vmid=opened[0],
            )

    load_now = group_load.load_by_disk_key()
    drift_fraction: float | None = None

    if last_load is not None:
        l1_last, l1_diff = _l1_drift(load_now, last_load)
        if l1_last == 0.0:
            if sum(abs(value) for value in load_now.values()) == 0.0:
                return GateDecision(
                    act=False,
                    reason="no measured load now or at the last balance -- nothing to balance",
                    reserve_override=False,
                    drift_fraction=0.0,
                    imbalance_fraction=None,
                    capacity_fraction=capacity_fraction,
                )
            drift_fraction = _FULLY_DRIFTED
        else:
            drift_fraction = l1_diff / l1_last
            if drift_fraction < gates.drift_threshold:
                return GateDecision(
                    act=False,
                    reason=(
                        f"drift {drift_fraction:.1%} is below gates.drift_threshold "
                        f"({gates.drift_threshold:.1%})"
                    ),
                    reserve_override=False,
                    drift_fraction=drift_fraction,
                    imbalance_fraction=None,
                    capacity_fraction=capacity_fraction,
                )

    if not group_load.storages or group_load.average_utilization == 0.0:
        # REVIEW.md W-06/W-07: a resolved node selector that matched zero
        # series looks identical to a genuinely idle group from here --
        # ``group_load`` already told them apart.
        reason = (
            "the resolved query filter matched no series at all -- this is not necessarily "
            "an idle group; check metrics.labels.node against verify-metrics"
            if group_load.no_series_matched
            else "group is idle: no measured I/O to balance"
        )
        return GateDecision(
            act=False,
            reason=reason,
            reserve_override=False,
            drift_fraction=drift_fraction,
            imbalance_fraction=0.0,
            capacity_fraction=capacity_fraction,
        )

    utilizations = [storage.utilization for storage in group_load.storages]
    spread = (max(utilizations) - min(utilizations)) / group_load.average_utilization
    act = spread >= gates.imbalance_threshold
    comparison = "meets or exceeds" if act else "is below"
    return GateDecision(
        act=act,
        reason=(
            f"imbalance {spread:.1%} {comparison} gates.imbalance_threshold "
            f"({gates.imbalance_threshold:.1%})"
        ),
        capacity_fraction=capacity_fraction,
        reserve_override=False,
        drift_fraction=drift_fraction,
        imbalance_fraction=spread,
    )
