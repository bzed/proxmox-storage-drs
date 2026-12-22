# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Order a target assignment's moves. See IMPLEMENTATION_PLAN.md section 8.

``heuristic.py`` (or, later, ``optimize.py``) produces a *target
assignment* — which storage each disk should end up on. It says nothing
about the order those moves happen in, and order matters: section 8.1's
transient invariant is a constraint on every intermediate state during a
migration, not just the before/after endpoints, since the mirror target
holds a full copy of the volume before the source is released.

``order_moves()`` implements section 8.2's scheduling loop: repeatedly
pick a pending move that is transient-feasible right now. Moves that
repair a currently-violating storage come first (section 13: safety is
not subject to hysteresis, here too), then moves that free space on a
storage another pending move is blocked on, each ranked by objective
reduction per byte. Every other move runs smallest disk first. A move whose source or
target the invariant rejects stays pending; if *no* pending move is
feasible, scheduling stops and reports the deadlock rather than forcing
an infeasible one (section 8.3's option 3 -- see the module docstring's
note on what is deliberately not implemented, below).

**Deliberately not implemented in this pass** (all documented, not
forgotten -- see ``docs/internals/95-schedule.md``):

- **Concurrent scheduling** (``execution.max_concurrent_migrations > 1``).
  This module schedules strictly sequentially -- each move is assumed to
  fully complete (including any ``saferemove`` wipe) before the next
  starts -- regardless of the configured concurrency. ``payback.py`` now
  provides the move-duration estimates concurrent scheduling would need,
  but reasoning about overlapping in-flight windows -- which pairs of
  moves can safely run together under the generalized section 8.1
  invariant -- is not implemented here yet; the plan's own generalized
  invariant is stated so scheduling can be extended to it later without
  changing this module's shape (section 8.1: "implement this as the
  single feasibility predicate and call it with M = {m} for the
  sequential case"), which is exactly what this module does.
- **Staging** (section 8.3 option 1): resolving an otherwise-genuine
  deadlock by temporarily parking a disk. Omitting it can only make this
  module report a deadlock where a more sophisticated scheduler would
  have found a way through, never produce an unsafe order.
- **Cooldowns and concurrency limits.** ``state.json`` (section 11.2, not
  yet written) is what a real cooldown or an accurate in-flight-move count
  needs; every move here is scheduled as if no cooldown applies and no
  other run's moves are already in flight, the same simplification
  ``gates.py`` already documents for ``last_load=None``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from proxmox_storage_drs.config import ObjectiveConfig
from proxmox_storage_drs.heuristic import (
    Assignment,
    evaluate_assignment,
    group_average_fill,
    group_average_utilization,
)
from proxmox_storage_drs.reserve import (
    compute_reserve_status,
    largest_footprint,
    managed_used_bytes,
    transient_charge_ok,
    vm_footprints_bytes,
)
from proxmox_storage_drs.topology import Disk, Group, Storage, disk_size_on, target_format

# Below this, an objective reduction is floating-point noise, not an improvement.
_REDUCTION_EPSILON = 1e-9


@dataclass(frozen=True, slots=True)
class ScheduledMove:
    """One move, in the position :func:`order_moves` assigned it."""

    disk_key: str
    vmid: int
    device: str
    from_storage: str
    to_storage: str
    size_bytes: int
    imbalance_reduction: float  # this move's own effect, at the moment it was scheduled
    resolves_reserve_violation: bool  # section 8.2 priority 1: scheduled first regardless of ratio
    # Section 5.3.2: the disk's format before the move and `phi(d, target)`, the format it
    # arrives in. Equal unless the target enforces another one; "" on a hand-built move.
    format_from: str = ""
    format_to: str = ""


@dataclass(frozen=True, slots=True)
class ScheduleResult:
    """One group's ordered plan, or as much of it as could be scheduled."""

    order: tuple[ScheduledMove, ...]
    # Disks the target assignment moves that no feasible order was found
    # for -- section 8.3 option 3, "report the blocking set and stop."
    # Empty unless a real deadlock was hit.
    deadlocked: tuple[str, ...]
    # The assignment actually reachable by applying `order` in sequence,
    # starting from the current (pre-plan) placement -- every disk, not
    # only the moved ones. Equal to the heuristic's target assignment when
    # `deadlocked` is empty; when it is not, this is what the group will
    # actually look like if every schedulable move runs, as distinct from
    # the target assignment's own numbers, which include moves that never
    # got scheduled (REVIEW.md R-02). A caller reporting "after" state
    # should evaluate this, not the heuristic's target assignment.
    final_assignment: Assignment

    @property
    def deadlocked_msg(self) -> str | None:
        """Operator message for the disks that no safe order could move, or None.

        Returns None when ``deadlocked`` is empty. Otherwise the message lists the
        sorted disk keys and says that the group needs a manual look. The moves are not
        scheduled, and the tool does not split or stage them automatically.
        """
        if not self.deadlocked:
            return None
        return (
            "no safe order found for: "
            + ", ".join(sorted(self.deadlocked))
            + " -- every remaining move would leave its target without enough free space "
            "while the disk briefly exists on both storages during the mirror; splitting "
            "this into a smaller plan or staging the moves is not automated yet, so this "
            "needs a manual look"
        )


def _pending_moves(group: Group, target_assignment: Assignment) -> dict[str, Disk]:
    return {
        d.key: d
        for d in group.disks
        if target_assignment.get(d.key, d.current_storage) != d.current_storage
    }


def transient_invariant_ok(
    group: Group,
    state: Assignment,
    disk: Disk,
    target_storage: Storage,
) -> bool:
    """Section 8.1's transient invariant, called with the single-move set
    ``{disk}`` -- ``used_b + z_d + max(f_b * max(Z_b, F_{v(d),b} + z_d), hard_b) <= C_b``
    (``Z_b`` the largest per-VM footprint on ``b``, section 5.3.3),
    via :func:`reserve.transient_charge_ok`, the one arithmetic core section
    8.1's own generalized (concurrent) form and this single-move form both
    reduce to (AGENTS.md section 5; see that function's docstring).

    ``state`` is the assignment as of *right before* this move starts --
    every previously-scheduled move already fully applied (this module's
    sequential-only simplification; see the module docstring), so
    ``target_storage``'s ``used``/``Z_b`` here do not yet include the
    disk this call is checking. The floor is ``target_storage.
    free_space_hard_bytes`` (section 5.3.1's ``hard_b``) -- the *transient*
    floor, not the endpoint ``soft_b`` (C5) checks -- resolved once at run
    start, so nothing here re-derives it.
    """

    def storage_of(d: Disk) -> str:
        """Return the storage of ``d`` in the state before this move.

        A disk that is not in ``state`` keeps its current storage.
        """
        return state.get(d.key, d.current_storage)

    used_b = (
        managed_used_bytes(
            group.disks, target_storage.id, storage_of=storage_of, storage=target_storage
        )
        + target_storage.foreign_used_bytes
    )
    footprints = vm_footprints_bytes(
        group.disks, target_storage.id, storage_of=storage_of, storage=target_storage
    )
    return transient_charge_ok(
        target_storage.reserve_factor,
        target_storage.capacity_bytes,
        used_b,
        largest_footprint(footprints)[0],
        footprints,
        [(disk.vmid, disk_size_on(disk, target_storage))],
        target_storage.free_space_hard_bytes,
    )


def _resolves_reserve_violation(group: Group, state: Assignment, disk: Disk) -> bool:
    """Section 8.2 priority 1: is ``disk``'s *current* (in ``state``)
    storage presently violating (C5)? Moving any disk off a violating
    storage always helps or leaves it unchanged (removing bytes cannot
    increase `used`, and cannot increase the largest-footprint-driven reserve
    term either) -- see ``heuristic._repair``'s identical reasoning -- so
    "source currently violates" is sufficient to qualify without needing
    to re-check the reduction amount here."""

    def storage_of(d: Disk) -> str:
        """Return the storage of ``d`` in the state before this move.

        A disk that is not in ``state`` keeps its current storage.
        """
        return state.get(d.key, d.current_storage)

    source_id = state.get(disk.key, disk.current_storage)
    source = next(s for s in group.storages if s.id == source_id)
    return compute_reserve_status(source, group.disks, storage_of=storage_of).violated


def order_moves(
    group: Group,
    target_assignment: Assignment,
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    tiny_disk_bytes: int = 0,
) -> ScheduleResult:
    """Section 8.2's scheduling loop for one group.

    ``target_assignment`` is normally a :class:`heuristic.HeuristicResult`'s
    ``.assignment``; ``load_by_key``/``objective`` are the same inputs
    :func:`heuristic.evaluate_assignment` takes, reused here (not
    re-derived) to score each candidate move's imbalance reduction with
    whichever ``objective.spread_metric`` is configured. The section 5.3.1
    free-space requirement needs no parameter here either, for the same
    reason: it is resolved onto each ``group.storages[]`` entry already.
    ``tiny_disk_bytes`` is ``config.migration.tiny_disk_bytes`` (section
    5.4's ``D^big``) -- used below to rank a tiny disk's move first within
    its tier, regardless of its own reduction, since it costs nothing to
    schedule.
    """
    storages_by_id = {s.id: s for s in group.storages}
    state: Assignment = {d.key: d.current_storage for d in group.disks}
    pending = _pending_moves(group, target_assignment)
    u_star = group_average_utilization(group, load_by_key)
    b_bar = group_average_fill(group)

    order: list[ScheduledMove] = []
    while pending:
        current_breakdown = evaluate_assignment(
            group, state, load_by_key, objective, u_star, b_bar, tiny_disk_bytes
        )
        current_imbalance = current_breakdown.imbalance_term
        # Section 8.2's revised ranking: "the alpha, delta, kappa*w and
        # mu terms of section 5.4 -- the parts whose improvement persists;
        # beta/gamma are one-time costs". `imbalance_term`/
        # `capacity_spread_term`/`fragmentation_term` are already
        # alpha-/delta-/kappa*w-weighted (heuristic.ObjectiveBreakdown), so
        # the persistent objective is just their sum -- ranking candidates
        # differently from `imbalance_reduction` (still alpha-only,
        # reported on `ScheduledMove` unchanged) whenever a pending move
        # trades I/O balance for data spread or VM affinity.
        current_persistent = (
            current_imbalance
            + current_breakdown.capacity_spread_term
            + current_breakdown.fragmentation_term
            + current_breakdown.split_excess_term
        )

        feasible: list[str] = []
        for key, disk in pending.items():
            target_id = target_assignment[key]
            target = storages_by_id[target_id]
            if transient_invariant_ok(group, state, disk, target):
                feasible.append(key)

        if not feasible:
            break

        priority = [
            key for key in feasible if _resolves_reserve_violation(group, state, pending[key])
        ]
        # Priority 2: a feasible move off a storage that a blocked move is waiting to enter.
        blocked_targets = {target_assignment[key] for key in pending if key not in feasible}
        makes_room = [key for key in feasible if state[key] in blocked_targets]
        urgent = priority or makes_room
        candidates = urgent or feasible

        best_key = None
        best_rank: tuple[float, float, float] | None = None
        best_reduction = 0.0
        for key in candidates:
            disk = pending[key]
            trial = dict(state)
            trial[key] = target_assignment[key]
            trial_breakdown = evaluate_assignment(
                group,
                trial,
                load_by_key,
                objective,
                u_star,
                b_bar,
                tiny_disk_bytes,
            )
            trial_persistent = (
                trial_breakdown.imbalance_term
                + trial_breakdown.capacity_spread_term
                + trial_breakdown.fragmentation_term
                + trial_breakdown.split_excess_term
            )
            reduction = current_imbalance - trial_breakdown.imbalance_term
            persistent_reduction = current_persistent - trial_persistent
            # An urgent move ranks by value per byte. A tiny disk costs nothing (section 7.1)
            # and so ranks first in its tier, whatever its own persistent_reduction: section
            # 8.2's "free value, delivered before anything pays". That presumes the value is
            # positive. The solver only proposes tiny moves that reduce kappa, so a negative
            # one would contradict its own optimum (REVIEW.md AB-07).
            cost = 0.0 if disk.size_bytes < tiny_disk_bytes else float(disk.size_bytes)
            rank: tuple[float, float, float]
            if urgent:
                ratio = float("inf") if cost == 0.0 else persistent_reduction / cost
                rank = (ratio, 0.0, 0.0)
            else:
                # Smallest disk first: if a lock or a time window ends the run, more moves
                # are complete and less copy time is lost. A move that makes the placement
                # worse on its own (one half of a swap) waits for those that improve it.
                improves = cost == 0.0 or persistent_reduction > _REDUCTION_EPSILON
                rank = (float(improves), -float(disk.size_bytes), persistent_reduction)
            if best_rank is None or rank > best_rank:
                best_rank = rank
                best_key = key
                best_reduction = reduction

        assert best_key is not None  # candidates is non-empty whenever feasible is
        disk = pending.pop(best_key)
        target_id = target_assignment[best_key]
        order.append(
            ScheduledMove(
                disk_key=best_key,
                vmid=disk.vmid,
                device=disk.device,
                from_storage=state[best_key],
                to_storage=target_id,
                size_bytes=disk.size_bytes,
                imbalance_reduction=best_reduction,
                resolves_reserve_violation=best_key in priority,
                format_from=disk.format,
                format_to=target_format(disk, storages_by_id[target_id]),
            )
        )
        state[best_key] = target_id

    return ScheduleResult(
        order=tuple(order), deadlocked=tuple(sorted(pending)), final_assignment=dict(state)
    )
