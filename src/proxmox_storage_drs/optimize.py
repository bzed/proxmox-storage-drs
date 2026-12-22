# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The MILP solver backend. See IMPLEMENTATION_PLAN.md section 5.5.

One backend, CBC (via `pulp`), solving the section 5.3 constraint set with
the **lexicographic** two-stage reserve solve the plan recommends as the
default: stage 1 minimizes ``Σ_s r_s`` (the total reserve shortfall)
alone; stage 2 fixes that total as a hard constraint and minimizes the
real section 5.4 objective over every assignment that does not exceed it.
The reserve is then never traded against balance at *any* weight -- there
is no `P` to calibrate, and ``Σ r_s > 0`` in the result provably means
"physically impossible for any assignment", never "not worth it". The
single-stage big-M alternative the plan also describes is not implemented
here: it exists in the plan to be *compared against* the lexicographic
solve (see ``tests/fixtures/generate_expected.py``, which proves both
against exhaustive enumeration on ``reserve-tradeoff.yaml``), not as a
second runtime mode -- there is no `solver.*` config knob that selects
it, and the plan itself says "use the lexicographic solve by default"
without qualification.

A CP-SAT (`ortools`) backend shared this module until REVIEW.md AL-02
removed it: `ortools` is not in Debian, is excluded from vendoring by the
plan's own dependency rules, and is not something operators install by
hand on PVE hosts, so on every deployment ``solver.backend: auto``
resolved to CBC regardless -- a second model builder, its integral
coefficient discipline and its int64 assertions existed only for a
backend production could never run.

The backend solves for `x_{d,s}` alone (and, internally, whatever
auxiliary variables it needs to linearize the objective) and then hands
the resulting assignment to `heuristic.evaluate_assignment()` for the
*reported* :class:`~proxmox_storage_drs.heuristic.ObjectiveBreakdown` --
one implementation of the objective, shared by the solver and the
heuristic alike (AGENTS.md section 5; `heuristic.py`'s own module
docstring was written anticipating exactly this). A MILP modeling mistake
in this module can at worst make the solver choose a *suboptimal* (but
always correctly *reported*) assignment; it can never make the tool
*believe* an assignment is better than it is, because the number that
ends up in `plan`'s output never comes from this module's own objective
value.

**Failure is not exceptional here.** Section 13's own failure-mode table
says plainly: "Solver infeasible or timing out -> fall back to the
heuristic; never emit a partial/unvalidated assignment" -- with no
carve-out for a backend the operator explicitly asked for via
`solver.backend`. `solve()` therefore returns `None`, not an exception,
whenever `pulp` cannot be imported or the solve produces no feasible
incumbent within `solver.time_limit_seconds`; the caller (`cli.py`) is
what turns that into "fall back to `heuristic.run_heuristic()`". Nothing
here raises :class:`~proxmox_storage_drs.exceptions.SolverError` -- that
exception's own docstring is "neither solver backend **could produce a
feasible or heuristic plan**", and the heuristic never fails, so this
module has no occasion to reach for it.

**Deliberately not implemented in this pass** (see
``docs/internals/91-optimize.md``):

- **The storage cooldown's repair-exemption asymmetry is not replicated
  here** (REVIEW.md S-04 fixed the gap this bullet used to describe: the
  MILP model now hard-fixes `x_{d,s}=0` for `s in cooldown_storages` in
  *both* lexicographic stages, whenever `s` is not `d`'s current storage
  -- section 6's "accepts no new incoming moves", identical to
  `heuristic._descend()`'s own `target.id in cooldown_storages` check).
  What is *not* replicated is `heuristic._repair()`'s own exemption from
  that same cooldown when fixing a live (C4)/(C5) violation (section 13's
  reserve-override principle) -- the fix here is a single feasibility
  constraint applied uniformly to both stages, including stage 1's own
  reserve-shortfall minimization, so a cooldown storage stays unavailable
  even when it is the *only* way to resolve a violation, which the
  heuristic would still do. Replicating the exemption exactly needs
  either a second, repair-only relaxation of the same constraint or a
  restructured two-phase solve; this pass takes the simpler, uniform
  fix instead, on the judgment that a group both mid-violation and
  mid-cooldown on the one storage that could fix it is a narrow edge
  case, and reports the fixture's own numbers if it is ever hit (the
  slack is genuinely 0 with the cooldown storage excluded, so `plan`
  reports an accurate, if pessimistic-relative-to-the-heuristic,
  shortfall rather than a wrong one).
**(C2) format-compatibility eligibility is implemented** (section 12's
phase 13): `_cbc_feasibility_constraints()` fixes `x_{d,s} = 0` for every
``(d, s)`` pair where `topology.storage_accepts_format(s, d.format)` is
false, in the same loop and alongside the same fix the storage-cooldown
exclusion above already applies -- a disk already resident on an
ineligible storage is never fixed there by this rule (only (C2)'s own pin
at topology build time puts it there), but is never proposed as a target
for any *other* disk either.

- **The plan's post-solve objective-agreement assertion** ("assert...
  recomputed in floating point agrees with the solver's value... a cheap
  guard against a scaling mistake") is not a separate check here:
  `evaluate_assignment()` *is* that recomputation, called
  unconditionally on every solve, and its result is what gets reported
  -- there is no second code path whose silent disagreement would go
  unnoticed. `test_optimize.py`'s cross-checks against the
  exhaustively-enumerated fixtures are the sharper version of the same
  guard: not just "internally consistent" but "agrees with an
  independently proven optimum". (Section 5.5's former integer
  coefficient assertions, REVIEW.md S-09, guarded CP-SAT's integral
  discipline alone and were removed with that backend, AL-02; this
  model is continuous and unscaled, so there is nothing they could
  guard here.)
"""

from __future__ import annotations

import logging
import warnings
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from proxmox_storage_drs.config import ObjectiveConfig
from proxmox_storage_drs.heuristic import (
    Assignment,
    ObjectiveBreakdown,
    active_split_caps,
    compute_vm_weights,
    evaluate_assignment,
    group_average_fill,
    group_average_utilization,
    move_charge_fraction,
    seed_assignment,
)
from proxmox_storage_drs.topology import (
    Disk,
    Group,
    Storage,
    disk_size_on,
    is_small_disk,
    larger_vm_disks,
    storage_accepts_format,
    storage_accepts_incoming,
    target_format,
)

logger = logging.getLogger(__name__)

_BYTES_PER_MIB = 1 << 20
_BYTES_PER_TIB = 1 << 40


def _movable_disks(group: Group) -> tuple[Disk, ...]:
    """`D^mov` (section 5.3) -- identical filter to
    `heuristic._movable_disks()`, duplicated rather than imported since
    that name is private to that module (AGENTS.md section 5 is about one
    *implementation* per rule, not one importable helper for every trivial
    filter; every sibling test/module in this codebase already duplicates
    this exact one-liner rather than reach into another module's private
    names)."""
    return tuple(d for d in group.disks if d.pinned_reason is None)


def _pinned_by_storage(group: Group) -> dict[str, tuple[Disk, ...]]:
    by_storage: dict[str, list[Disk]] = {s.id: [] for s in group.storages}
    for disk in group.disks:
        if disk.pinned_reason is not None and disk.current_storage in by_storage:
            by_storage[disk.current_storage].append(disk)
    return {sid: tuple(disks) for sid, disks in by_storage.items()}


def _relevant_vmids(
    group: Group, movable: tuple[Disk, ...], objective: ObjectiveConfig
) -> list[int]:
    """(C3)'s `V`: vmids of `D^mov`, or of all of `D` when
    `objective.affinity_counts_pinned_disks` ranges the constraint over
    every disk instead (section 5.3's own text on that flag)."""
    disks = group.disks if objective.affinity_counts_pinned_disks else movable
    return sorted({d.vmid for d in disks})


def _fixed_zero_pairs(
    movable: tuple[Disk, ...], storages: tuple[Storage, ...], cooldown_storages: frozenset[str]
) -> Iterable[tuple[Disk, Storage]]:
    """Every ``(disk, storage)`` pair a destination-only rule forbids --
    section 6's cooldown ("accepts no new incoming moves"), section 5.3
    (C2)'s ``exclude.storages`` or its format rule ("s cannot hold the disk's format") -- fixed
    ``x_{d,s}=0`` for the MILP solver, in both lexicographic stages.
    A disk already resident on a storage is never fixed away from it by
    any of these rules, so all are skipped once ``s.id == d.current_storage``.
    Shared so the solver's own feasibility-constraint function does not carry
    the rules' branching inline (AGENTS.md section 5)."""
    for d in movable:
        for s in storages:
            if s.id == d.current_storage:
                continue
            if (
                s.id in cooldown_storages
                or not storage_accepts_incoming(s)
                or not storage_accepts_format(s, target_format(d, s))
            ):
                yield d, s


def _pinned_of_vmid(group: Group, vmid: int, objective: ObjectiveConfig) -> tuple[Disk, ...]:
    if not objective.affinity_counts_pinned_disks:
        return ()
    return tuple(d for d in group.disks if d.vmid == vmid and d.pinned_reason is not None)


def cbc_available() -> bool:
    """True when the ``pulp`` module can be imported.

    This does not check that the CBC binary runs. :func:`_pulp_solve` handles a
    CBC that cannot run, by returning None.
    """
    try:
        import pulp  # noqa: F401
    except ImportError:
        return False
    return True


def _lp_variable(pulp: Any, name: str, **kwargs: Any) -> Any:
    """``pulp.LpVariable(name, ...)`` -- not ``prob.add_variable(...)``,
    PuLP v4's replacement, which does not exist before pulp 3.3.1.
    Debian trixie packages pulp **2.7.0** (`python3-pulp`), and
    section 2.1 designates that as the primary, packaged CBC path, so
    `add_variable` would crash on the platform this project targets
    (REVIEW.md S-01 -- confirmed by wheel inspection across every pulp
    release from 2.7.0 to 3.3.2). Direct construction works unchanged on
    every one of those versions; on 3.3+ it also raises a v4-migration
    `DeprecationWarning` recommending `add_variable` instead, which this
    function suppresses explicitly -- adopting an API the target platform
    cannot provide, just to silence a warning about an alternative that
    does not yet apply there, would fix the wrong thing."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return pulp.LpVariable(name, **kwargs)


def _pulp_solve(pulp: Any, prob: Any, solver_cmd: Any, probing: bool = False) -> int | None:
    """``prob.solve(solver_cmd)``, returning ``None`` instead of raising
    when the CBC binary itself cannot be executed -- `pulp` can still be
    importable with no working `cbc` on `PATH` behind it (a non-Debian
    `pip install pulp`, or a broken install; `python3-pulp` itself
    `Depends: coinor-cbc` on Debian, and so does this package's own
    `debian/control`, so this is not the normal case there) (REVIEW.md
    S-01). Matches this module's own contract (see the module
    docstring): a backend that cannot produce a plan returns ``None``,
    never an exception, so `cli.py`'s fallback cascade -- not a
    traceback -- is what an operator sees.

    Always a WARNING, ``probing`` or not: pulp *is* importable here, so
    under ``solver.backend: auto`` CBC was selected, and a CBC that then
    cannot run is a failure the operator must see -- with the default
    ``solver.fallback: none`` it is the reason the run stops. ``probing``
    stays in the signature for the callers' uniformity."""
    try:
        return int(prob.solve(solver_cmd))
    except pulp.PulpSolverError as exc:
        _log_backend_unavailable("cbc", f"the CBC solver itself failed: {exc}", probing=False)
        return None


@dataclass(frozen=True, slots=True)
class OptimizeResult:
    """One group's MILP solve. ``breakdown``/``initial_breakdown`` are
    computed by the identical `heuristic.evaluate_assignment()` every
    other backend uses -- see the module docstring. ``status`` is
    ``"optimal"`` (both stages proved optimal within `mip_gap`) or
    ``"feasible"`` (a stage hit `time_limit_seconds` with an incumbent in
    hand but did not prove the gap closed) -- `solve()` returns `None`
    instead of constructing this at all when even that much could not be
    achieved. ``reserve_proven`` is stage 1 alone: the minimum total
    reserve shortfall is *proven* (CBC closed stage 1's gap at
    ``gapRel=0``), whatever happened in stage 2 -- the fact behind "this
    shortfall cannot be fixed by any placement" (section 5.3.1), which a
    time-limited stage 2 does not weaken."""

    assignment: Assignment
    breakdown: ObjectiveBreakdown
    initial_breakdown: ObjectiveBreakdown
    backend: str  # "cbc"
    status: str  # "optimal" | "feasible"
    reserve_proven: bool


def solve(
    group: Group,
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    backend: str,
    time_limit_seconds: float,
    mip_gap: float,
    cooldown_storages: frozenset[str] = frozenset(),
    probing: bool = False,
    tiny_disk_bytes: int = 0,
) -> OptimizeResult | None:
    """Solve one group with ``backend`` (``"cbc"``).

    ``probing`` says this backend was chosen by ``solver.backend: auto``'s
    cascade rather than named by the operator, which is what decides
    whether a missing optional dependency is worth a warning: ``auto``
    *means* "use the best solver installed here", so probing for pulp on
    a plain ``pip`` install without the ``solver`` extra and not finding
    it is that option working, not degrading (section 2.3).
    ``tiny_disk_bytes`` is ``config.migration.tiny_disk_bytes`` (section
    5.4's ``D^big``).

    Returns ``None`` -- never raises -- when ``backend``'s library is not
    importable, or when the lexicographic solve cannot produce even one
    feasible incumbent within ``time_limit_seconds`` (section 13: "solver
    infeasible or timing out -> fall back to the heuristic"). The caller
    decides what "fall back" means; this function's only job is one
    group's solve attempt.
    """
    movable = _movable_disks(group)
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

    if not movable:
        # Nothing this solver could change -- the solve is trivially the
        # current assignment, so skip building a degenerate empty model.
        return OptimizeResult(
            assignment=initial,
            breakdown=initial_breakdown,
            initial_breakdown=initial_breakdown,
            backend=backend,
            status="optimal",
            reserve_proven=True,
        )

    if backend != "cbc":  # pragma: no cover - cli.py never passes anything else
        raise ValueError(f"optimize.solve() does not know backend {backend!r}")
    outcome = _solve_cbc(
        group,
        movable,
        load_by_key,
        objective,
        time_limit_seconds,
        mip_gap,
        cooldown_storages,
        probing,
        tiny_disk_bytes,
    )

    if outcome is None:
        return None
    assignment, status, reserve_proven = outcome
    breakdown = evaluate_assignment(
        group,
        assignment,
        load_by_key,
        objective,
        average_utilization,
        average_fill,
        tiny_disk_bytes,
    )
    return OptimizeResult(
        assignment=assignment,
        breakdown=breakdown,
        initial_breakdown=initial_breakdown,
        backend=backend,
        status=status,
        reserve_proven=reserve_proven,
    )


def _log_backend_unavailable(backend: str, detail: str, probing: bool) -> None:
    """One implementation of section 2.3's level rule for a solver backend
    that could not run.

    Under ``solver.backend: auto`` this is a probe: the cascade is asking
    which optional dependency is installed, and "not this one" is the
    answer it exists to get -- DEBUG, and worded as a statement of fact
    rather than as a thwarted request, since the operator requested nothing.
    Under an explicitly configured backend the operator named this solver
    and is not getting it, which is a WARNING they need in order to notice
    that `auto`-like behaviour happened anyway.
    """
    if probing:
        logger.debug(
            "solver backend %s is not available (%s); trying the next one",
            backend,
            detail,
            extra={"event": "optimize_backend_unavailable", "backend": backend, "probing": True},
        )
    else:
        logger.warning(
            "solver.backend=%s was configured but is not usable: %s",
            backend,
            detail,
            extra={"event": "optimize_backend_unavailable", "backend": backend, "probing": False},
        )


def _no_feasible_solution(backend: str, group: Group, stage: str, status: str) -> None:
    """Say *why* a stage produced nothing, from the solver's own status.

    ``status`` is PuLP's ``LpStatus`` string. Only ``"Not Solved"`` means the
    time limit ran out before an incumbent was found; ``"Infeasible"`` means
    the stage's constraint set admits no assignment at all -- which, since
    the current assignment always satisfies stage 1's constraints, is a
    modelling bug worth a different message than "give it more time" (the
    stage-2 bound once was one: a byte-exact bound against CBC's
    three-decimal MiB readback, section 5.5)."""
    reason = (
        "hit solver.time_limit_seconds before finding a feasible solution"
        if status == "Not Solved"
        else f"returned no usable solution (CBC status: {status})"
    )
    logger.warning(
        "%s stage %s %s",
        backend,
        stage,
        reason,
        extra={
            "event": "optimize_no_feasible_solution",
            "backend": backend,
            "group": group.name,
            "stage": stage,
            "solver_status": status,
        },
    )


# --------------------------------------------------------------------- CBC


def _cbc_small_disks_follow_their_vm(
    pulp: Any,
    prob: Any,
    group: Group,
    movable: tuple[Disk, ...],
    x: dict[Any, Any],
    tiny_disk_bytes: int,
) -> None:
    """(C8), linear: for a movable small disk `d` and every storage `s`
    other than its current one,

        x_{d,s}  <=  Σ_{b larger, movable, same VM} x_{b,s}  +  #{b larger, pinned, same VM, on s}

    -- `d` may land on `s` only if some larger disk of its VM in this group
    ends there too. `topology.small_disk_placement_ok()` is the rule's one
    definition; this is its transcription, and the heuristic calls that
    function directly. No constraint for `s = σ₀(d)`: staying is always
    allowed."""
    movable_keys = {d.key for d in movable}
    for d in movable:
        if not is_small_disk(d, tiny_disk_bytes):
            continue
        larger = larger_vm_disks(group, d, tiny_disk_bytes)
        for s in group.storages:
            if s.id == d.current_storage:
                continue
            anchors = pulp.lpSum(
                x[big.key, s.id] for big in larger if big.key in movable_keys
            ) + sum(
                1 for big in larger if big.key not in movable_keys and big.current_storage == s.id
            )
            prob += x[d.key, s.id] <= anchors


def _cbc_vm_footprint(
    pulp: Any,
    movable: tuple[Disk, ...],
    pinned_by_storage: dict[str, tuple[Disk, ...]],
    x: dict[Any, Any],
    vmid: int,
    s: Storage,
    bytes_per_unit: int,
) -> Any:
    """``F_{v,s}`` (section 5.3.3) as a linear expression in ``x``, in units of
    ``bytes_per_unit``: the VM's movable disks that land on ``s`` at ``z_{d,s}``, plus its
    pinned disks already there. The one place the model sums a VM's disks on a storage --
    (C4) and (C9) both call it, as `reserve.vm_footprints_bytes()` is the one place the
    reported figure does."""
    pinned_bytes = sum(d.size_bytes for d in pinned_by_storage[s.id] if d.vmid == vmid)
    return (
        pulp.lpSum(
            (disk_size_on(d, s) / bytes_per_unit) * x[d.key, s.id]
            for d in movable
            if d.vmid == vmid
        )
        + pinned_bytes / bytes_per_unit
    )


def _cbc_feasibility_constraints(
    pulp: Any,
    prob: Any,
    group: Group,
    movable: tuple[Disk, ...],
    vmids: list[int],
    pinned_by_storage: dict[str, tuple[Disk, ...]],
    objective: ObjectiveConfig,
    cooldown_storages: frozenset[str] = frozenset(),
    tiny_disk_bytes: int = 0,
) -> tuple[dict[Any, Any], dict[Any, Any], dict[Any, Any], dict[Any, Any]]:
    """(C1)/(C2)/(C3)/(C4)/(C5)/(C8), continuous -- "direct transcription" per the
    plan's own words for this backend, no scaling needed. Factored out so
    both lexicographic stages of `_solve_cbc()` share one constraint
    builder instead of duplicating it inline."""
    x = {
        (d.key, s.id): _lp_variable(pulp, f"x_{d.key}_{s.id}", cat="Binary")
        for d in movable
        for s in group.storages
    }
    y = {
        (v, s.id): _lp_variable(pulp, f"y_{v}_{s.id}", cat="Binary")
        for v in vmids
        for s in group.storages
    }
    z = {s.id: _lp_variable(pulp, f"Z_{s.id}", lowBound=0) for s in group.storages}
    r = {s.id: _lp_variable(pulp, f"R_{s.id}", lowBound=0) for s in group.storages}
    # Integer, in whole MiB: section 5.3 (C5) measures every shortfall in
    # whole MiB rounded up, exactly as `reserve.compute_reserve_status()`
    # does, and an integer optimum is something stage 2 can bound *exactly*
    # (see `_solve_cbc()`), where a continuous one comes back from CBC's
    # solution file rounded to about three decimals.
    slack = {
        s.id: _lp_variable(pulp, f"r_{s.id}", lowBound=0, cat="Integer") for s in group.storages
    }

    for d in movable:
        prob += pulp.lpSum(x[d.key, s.id] for s in group.storages) == 1
    for d, s in _fixed_zero_pairs(movable, group.storages, cooldown_storages):
        prob += x[d.key, s.id] == 0
    _cbc_small_disks_follow_their_vm(pulp, prob, group, movable, x, tiny_disk_bytes)

    for v in vmids:
        movable_of_v = [d for d in movable if d.vmid == v]
        pinned_of_v = _pinned_of_vmid(group, v, objective)
        for s in group.storages:
            for d in movable_of_v:
                prob += x[d.key, s.id] <= y[v, s.id]
            prob += y[v, s.id] <= pulp.lpSum(x[d.key, s.id] for d in movable_of_v) + sum(
                1 for d in pinned_of_v if d.current_storage == s.id
            )
            if any(d.current_storage == s.id for d in pinned_of_v):
                prob += y[v, s.id] == 1

    # (C4), section 5.3.3: Z_s is the largest per-VM footprint, so one row per (VM, storage)
    # over *every* VM with a disk in the group -- a VM whose disks are all pinned still
    # contributes its constant footprint.
    for s in group.storages:
        for v in sorted({d.vmid for d in group.disks}):
            has_movable = any(d.vmid == v for d in movable)
            has_pinned = any(d.vmid == v for d in pinned_by_storage[s.id])
            if has_movable or has_pinned:
                prob += z[s.id] >= _cbc_vm_footprint(
                    pulp, movable, pinned_by_storage, x, v, s, _BYTES_PER_MIB
                )

    for s in group.storages:
        prob += r[s.id] >= s.reserve_factor * z[s.id]
        prob += r[s.id] >= s.free_space_soft_bytes / _BYTES_PER_MIB
        pinned_used = sum(d.size_bytes for d in pinned_by_storage[s.id]) / _BYTES_PER_MIB
        foreign_mib = s.foreign_used_bytes / _BYTES_PER_MIB
        prob += (
            pulp.lpSum((disk_size_on(d, s) / _BYTES_PER_MIB) * x[d.key, s.id] for d in movable)
            + pinned_used
            + foreign_mib
            + r[s.id]
            <= s.capacity_bytes / _BYTES_PER_MIB + slack[s.id]
        )

    return x, y, z, slack


def _cbc_storage_load(
    pulp: Any,
    s: Any,
    movable: tuple[Disk, ...],
    pinned_by_storage: dict[str, tuple[Disk, ...]],
    load_by_key: Mapping[str, float],
    x: dict[Any, Any],
) -> Any:
    pinned_load = sum(load_by_key.get(d.key, 0.0) for d in pinned_by_storage[s.id])
    moved_load = pulp.lpSum(load_by_key.get(d.key, 0.0) * x[d.key, s.id] for d in movable)
    return (moved_load + pinned_load) / s.capability_weight if s.capability_weight else moved_load


def _cbc_storage_used_mib(
    pulp: Any,
    s: Any,
    movable: tuple[Disk, ...],
    pinned_by_storage: dict[str, tuple[Disk, ...]],
    x: dict[Any, Any],
) -> Any:
    """(C7)'s `B_s`, in MiB -- the same numerator (C5)'s capacity constraint already
    assembles (managed disks assigned here, plus pinned disks, plus foreign volumes --
    excluding the reserve term `R_s`, which the fill deliberately does not count, section 5.3
    (C7)). MiB, like every other size-valued quantity in this model: raw bytes here
    (~1e12-1e14) alongside load values (~1-10) would badly condition the LP matrix for CBC's
    simplex, and CBC does not raise on that, it just returns a numerically poor "optimal"
    (confirmed against a real corpus bundle)."""
    pinned_used = sum(d.size_bytes for d in pinned_by_storage[s.id]) / _BYTES_PER_MIB
    moved_bytes = pulp.lpSum(
        (disk_size_on(d, s) / _BYTES_PER_MIB) * x[d.key, s.id] for d in movable
    )
    return moved_bytes + pinned_used + s.foreign_used_bytes / _BYTES_PER_MIB


def _cbc_objective_terms(
    pulp: Any,
    prob: Any,
    group: Group,
    movable: tuple[Disk, ...],
    vmids: list[int],
    pinned_by_storage: dict[str, tuple[Disk, ...]],
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    u_star: float,
    average_fill: float,
    x: dict[Any, Any],
    y: dict[Any, Any],
    tiny_disk_bytes: int,
) -> list[Any]:
    terms: list[Any] = []
    # Section 5.4's D^big: beta/gamma range only over movable disks at or
    # above tiny_disk_bytes.
    for d in movable:
        if d.size_bytes < tiny_disk_bytes:
            continue
        moved = 1 - x[d.key, d.current_storage]
        if objective.beta_move_count:
            terms.append(objective.beta_move_count * move_charge_fraction(d.size_bytes) * moved)
        if objective.gamma_move_bytes_per_tib:
            terms.append(
                objective.gamma_move_bytes_per_tib * (d.size_bytes / _BYTES_PER_TIB) * moved
            )
    # Section 5.4's w_v = max(1, l_v/l_bar) is data, not a variable --
    # computed from the same load vector everything else here uses and
    # folded per vmid at full float precision (CBC's coefficients are
    # continuous, so there is nothing to round).
    split_caps = active_split_caps(group, objective)
    if objective.kappa_vm_affinity:
        vm_weights = compute_vm_weights(group, load_by_key, vmids, split_caps)
        for v in vmids:
            terms.append(
                objective.kappa_vm_affinity
                * vm_weights[v]
                * (pulp.lpSum(y[v, s.id] for s in group.storages) - 1)
            )

    if objective.spread_metric == "minmax":
        t = _lp_variable(pulp, "t", lowBound=0)
        for s in group.storages:
            prob += _cbc_storage_load(pulp, s, movable, pinned_by_storage, load_by_key, x) <= t
        if objective.alpha_spread:
            terms.append(objective.alpha_spread * t)
    else:
        e = {s.id: _lp_variable(pulp, f"e_{s.id}", lowBound=0) for s in group.storages}
        for s in group.storages:
            lhs = _cbc_storage_load(pulp, s, movable, pinned_by_storage, load_by_key, x)
            prob += lhs - u_star <= e[s.id]
            prob += u_star - lhs <= e[s.id]
        if objective.alpha_spread:
            terms.append(objective.alpha_spread * pulp.lpSum(e.values()))

    _cbc_capacity_spread_term(
        pulp, prob, group, movable, pinned_by_storage, objective, average_fill, x, terms
    )
    _cbc_split_excess_term(pulp, prob, group, movable, pinned_by_storage, objective, x, terms)
    return terms


def _cbc_split_excess_term(
    pulp: Any,
    prob: Any,
    group: Group,
    movable: tuple[Disk, ...],
    pinned_by_storage: dict[str, tuple[Disk, ...]],
    objective: ObjectiveConfig,
    x: dict[Any, Any],
    terms: list[Any],
) -> None:
    """(C9), section 5.3.3: one continuous ``o_v >= 0`` per large VM, bounded below by its
    footprint on every storage less its cap, and ``mu * sum(o_v)`` in the objective. In TiB,
    the unit ``mu`` and ``gamma`` are quoted in. Stage 2 only, with the rest of the objective:
    a split is a preference and never displaces a reserve repair (stage 1). Appends to
    ``terms`` in place; adds nothing when the rule is off."""
    caps = active_split_caps(group, objective)
    if not caps:
        return
    o = {v: _lp_variable(pulp, f"o_{v}", lowBound=0) for v in sorted(caps)}
    for v, cap_bytes in sorted(caps.items()):
        for s in group.storages:
            prob += o[v] >= (
                _cbc_vm_footprint(pulp, movable, pinned_by_storage, x, v, s, _BYTES_PER_TIB)
                - cap_bytes / _BYTES_PER_TIB
            )
    terms.append(objective.mu_vm_split_per_tib * pulp.lpSum(o.values()))


def _cbc_capacity_spread_term(
    pulp: Any,
    prob: Any,
    group: Group,
    movable: tuple[Disk, ...],
    pinned_by_storage: dict[str, tuple[Disk, ...]],
    objective: ObjectiveConfig,
    average_fill: float,
    x: dict[Any, Any],
    terms: list[Any],
) -> None:
    """(C7): data spread, always L1 (section 5.4: no minmax alternative for
    `d_s`). Inactive when the group holds no data at all (``average_fill
    == 0``, section 5.3 (C7): "if b_bar = 0 the group holds no data: the
    term is inactive") or the weight is 0 (section 5.4: "0 disables the
    term"). Appends its term to ``terms`` in place -- factored out of
    `_cbc_objective_terms()` purely to stay within this project's
    complexity limit."""
    if objective.delta_capacity_spread and average_fill:
        # Section 5.3 (C7): d_s = |B_s - b_bar * C_s|, absolute. Sizes are MiB here, like
        # every size in this model, so delta enters as delta / 2^20 per MiB (as gamma does).
        d = {s.id: _lp_variable(pulp, f"d_{s.id}", lowBound=0) for s in group.storages}
        for s in group.storages:
            b_mib = _cbc_storage_used_mib(pulp, s, movable, pinned_by_storage, x)
            share_mib = average_fill * s.capacity_bytes / _BYTES_PER_MIB
            prob += b_mib - share_mib <= d[s.id]
            prob += share_mib - b_mib <= d[s.id]
        terms.append(
            objective.delta_capacity_spread
            * (_BYTES_PER_MIB / _BYTES_PER_TIB)
            * pulp.lpSum(d.values())
        )


def _objective_with_offset_as_variable(pulp: Any, objective_expr: Any) -> Any:
    """``objective_expr`` with its constant term carried by a variable fixed
    to 1, so CBC sees the *real* objective value rather than one shifted by
    a constant it never received.

    PuLP writes the model to CBC without the expression's constant (an MPS
    objective row has none), and CBC's relative gap (``gapRel``, i.e.
    ``solver.mip_gap``) is then measured against the shifted value. Stage
    2's move-count/bytes terms are written as ``1 - x_{d,σ₀(d)}``, so that
    constant is large and negative: on a real corpus bundle it was -11.18
    against a true optimum of 0.30, which turned a configured 2 % gap into
    an absolute tolerance of about 0.23 -- CBC stopped at 0.389 and called
    it optimal. A fixed variable costs nothing and makes the gap mean what
    `solver.mip_gap`'s documentation says it means."""
    offset = objective_expr.constant
    if not offset:
        return objective_expr
    objective_expr.constant = 0
    one = _lp_variable(pulp, "objective_offset", lowBound=1, upBound=1)
    return objective_expr + offset * one


def _current_placement_start(
    pulp: Any,
    prob1: Any,
    x1: dict[Any, Any],
    current_storage_of: Mapping[str, str],
    time_limit_seconds: float,
    probing: bool,
) -> bool:
    """The rescue start for stage 1a: today's placement, as a complete set
    of variable values left on ``prob1`` (section 5.5). Returns whether it
    produced one. Used only after a cold stage 1a ended "Not Solved".

    Today's placement satisfies every stage 1 constraint (staying put is
    never forbidden, and `r_s` has no upper bound), so with it CBC holds a
    solution from the start and the re-run of stage 1a cannot end "Not
    Solved" again. CBC does not complete a start that gives only the placement
    (measured: "mipstart values could not be used to build a solution"),
    so this solves ``prob1`` once with every x fixed to today's value --
    trivial, since no placement is left to choose -- and the solve's own
    y/z/r values complete the start. The bounds are restored afterwards.
    A start never weakens stage 1a's proof: it is a solution to beat, not
    a bound."""
    saved = {key: (v.lowBound, v.upBound) for key, v in x1.items()}
    for (disk_key, storage_id), variable in x1.items():
        value = 1 if current_storage_of[disk_key] == storage_id else 0
        variable.lowBound = variable.upBound = value
    cmd = pulp.COIN_CMD(msg=0, timeLimit=time_limit_seconds, gapRel=0.0)
    try:
        status = _pulp_solve(pulp, prob1, cmd, probing)
    finally:
        for key, (low, up) in saved.items():
            x1[key].lowBound, x1[key].upBound = low, up
    found = status is not None and prob1.sol_status in (
        pulp.LpSolutionOptimal,
        pulp.LpSolutionIntegerFeasible,
    )
    if not found:
        for variable in prob1.variables():
            variable.varValue = None  # setInitialValue(None) trips bound checks on pulp 3
    return found


def _solve_stage_1a(
    pulp: Any,
    prob1: Any,
    x1: dict[Any, Any],
    stage1_solver_cmd: Any,
    current_storage_of: Mapping[str, str],
    time_limit_seconds: float,
    probing: bool,
) -> int | None:
    """Stage 1a: minimize ``Σ r_s`` cold, and when that ends "Not Solved"
    -- no solution at all within the time limit -- once more from today's
    placement, which is always valid (`_current_placement_start()`).
    Returns PuLP's status code, or ``None`` when CBC could not run.

    Only a rescue, never the first try: a cold stage 1a proved the
    168-variable corpus group in 0.2 s, and the same group warm-started
    stalled at the 60 s limit, unproven. See IMPLEMENTATION_PLAN.md
    section 5.5."""
    status = _pulp_solve(pulp, prob1, stage1_solver_cmd, probing)
    if status is None or pulp.LpStatus[status] != "Not Solved":
        return status
    if not _current_placement_start(
        pulp, prob1, x1, current_storage_of, time_limit_seconds, probing
    ):
        return status
    rescue_cmd = pulp.COIN_CMD(msg=0, timeLimit=time_limit_seconds, gapRel=0.0, warmStart=True)
    return _pulp_solve(pulp, prob1, rescue_cmd, probing)


def _fewest_moves_start(
    pulp: Any,
    prob1: Any,
    x1: dict[Any, Any],
    slack1: dict[Any, Any],
    movable: tuple[Disk, ...],
    min_slack_mib: int,
    time_limit_seconds: float,
    mip_gap: float,
    probing: bool,
) -> dict[str, float | None]:
    """Stage 1b: among the placements with stage 1's minimum shortfall, the
    one with the fewest moves, as ``{variable name: value}`` -- stage 2's
    warm start (section 5.5). Re-solves ``prob1`` in place with
    ``Σ r_s <= min_slack_mib`` and a move-count objective, warm-started
    from stage 1's own answer.

    Only a starting point, never a proof: any incumbent will do, so it runs
    at ``mip_gap`` and ``time_limit_seconds``. When it finds nothing, stage
    1's own placement is returned instead -- also feasible for stage 2,
    just further from today's (492 moves on a real 545-disk group, against
    4 for this one).

    A separate solve rather than a tie-break term weighted under ``Σ r_s``
    in stage 1 itself: the weighted form stopped CBC from proving stage 1
    on a 168-variable corpus group within 60 s, and stage 1's proof is
    what "no placement closes this shortfall" rests on."""
    stage1_values = {v.name: v.value() for v in prob1.variables()}
    prob1 += pulp.lpSum(slack1.values()) <= min_slack_mib
    prob1.setObjective(
        pulp.lpSum(
            1 - x1[d.key, d.current_storage] for d in movable if (d.key, d.current_storage) in x1
        )
    )
    for variable in prob1.variables():
        value = stage1_values.get(variable.name)
        if value is not None:
            variable.setInitialValue(value)
    cmd = pulp.COIN_CMD(msg=0, timeLimit=time_limit_seconds, gapRel=mip_gap, warmStart=True)
    status = _pulp_solve(pulp, prob1, cmd, probing)
    if status is None or prob1.sol_status not in (
        pulp.LpSolutionOptimal,
        pulp.LpSolutionIntegerFeasible,
    ):
        return stage1_values
    return {v.name: v.value() for v in prob1.variables()}


def _solve_cbc(
    group: Group,
    movable: tuple[Disk, ...],
    load_by_key: Mapping[str, float],
    objective: ObjectiveConfig,
    time_limit_seconds: float,
    mip_gap: float,
    cooldown_storages: frozenset[str] = frozenset(),
    probing: bool = False,
    tiny_disk_bytes: int = 0,
) -> tuple[Assignment, str, bool] | None:
    """Section 5.5's lexicographic CBC solve. Returns the assignment, the
    status (``"optimal"`` only when *both* stages proved optimality,
    otherwise ``"feasible"``) and whether stage 1's minimum shortfall is
    proven; ``None`` when either stage has no incumbent at all."""
    try:
        import pulp
    except ImportError:
        _log_backend_unavailable("cbc", "pulp is not importable", probing)
        return None

    pinned_by_storage = _pinned_by_storage(group)
    vmids = _relevant_vmids(group, movable, objective)
    u_star = group_average_utilization(group, load_by_key)
    b_bar = group_average_fill(group)
    # Stage 1's whole point is a *proven* minimum -- "Σ r_s > 0 provably
    # means physically impossible", not "impossible within mip_gap"
    # (REVIEW.md S-07). PuLP's own `LpStatus` collapses "proved optimal"
    # and "stopped because gapRel was satisfied" into the identical
    # "Optimal" string, so the only way to make that distinction real is
    # to force `gapRel=0` for this stage's own solve, regardless of what
    # the operator configured `solver.mip_gap` to -- that setting is
    # stage 2's tolerance on the real objective, not stage 1's on the
    # reserve floor. Cheap: this stage is a near-feasibility problem that
    # closes instantly on realistic groups, per this module's own
    # docstring.
    # COIN_CMD, not the older PULP_CBC_CMD alias PuLP now deprecates -- same
    # CBC binary, same keyword arguments.
    stage1_solver_cmd = pulp.COIN_CMD(msg=0, timeLimit=time_limit_seconds, gapRel=0.0)
    current_storage_of = {d.key: d.current_storage for d in movable}

    prob1 = pulp.LpProblem("stage1_reserve", pulp.LpMinimize)
    x1, _y1, _z1, slack1 = _cbc_feasibility_constraints(
        pulp,
        prob1,
        group,
        movable,
        vmids,
        pinned_by_storage,
        objective,
        cooldown_storages,
        tiny_disk_bytes,
    )
    prob1 += pulp.lpSum(slack1.values())
    status1 = _solve_stage_1a(
        pulp, prob1, x1, stage1_solver_cmd, current_storage_of, time_limit_seconds, probing
    )
    if status1 is None:
        return None
    if pulp.LpStatus[status1] not in ("Optimal",):
        _no_feasible_solution("cbc", group, "1 (reserve)", pulp.LpStatus[status1])
        return None
    # Whole MiB (the slack variables are integer): `round()` strips CBC's
    # integrality-tolerance noise so the bound below is an exact integer.
    min_slack_mib = round(sum(v.value() or 0.0 for v in slack1.values()))
    # `LpStatus` "Optimal" also covers "stopped on the time limit holding an
    # incumbent"; only `sol_status` tells the two apart (PuLP >= 2.1).
    reserve_proven = prob1.sol_status == pulp.LpSolutionOptimal
    start_values = _fewest_moves_start(
        pulp, prob1, x1, slack1, movable, min_slack_mib, time_limit_seconds, mip_gap, probing
    )

    prob2 = pulp.LpProblem("stage2_objective", pulp.LpMinimize)
    x2, y2, _z2, slack2 = _cbc_feasibility_constraints(
        pulp,
        prob2,
        group,
        movable,
        vmids,
        pinned_by_storage,
        objective,
        cooldown_storages,
        tiny_disk_bytes,
    )
    # Exact, because both sides are whole MiB. This used to be a continuous
    # `min_slack + 1e-6` -- a tolerance of about one *byte* against a value
    # CBC writes back to roughly three decimals of a MiB, so stage 2 came
    # back Infeasible on every run whose minimum shortfall was not a round
    # number and the group silently fell back to the heuristic.
    prob2 += pulp.lpSum(slack2.values()) <= min_slack_mib
    terms = _cbc_objective_terms(
        pulp,
        prob2,
        group,
        movable,
        vmids,
        pinned_by_storage,
        load_by_key,
        objective,
        u_star,
        b_bar,
        x2,
        y2,
        tiny_disk_bytes,
    )
    prob2 += _objective_with_offset_as_variable(pulp, pulp.lpSum(terms))
    # Warm start: the stage 1 placement already meets stage 2's reserve
    # bound (it *is* the minimum), so CBC gets it as its first incumbent.
    # Without one, CBC found no integer solution at all within 60 s on a
    # 545-disk group and the run fell back to the far slower heuristic.
    # Only the x/y/z/slack variables share names between the two models;
    # stage 2's own auxiliaries start unset and CBC completes them.
    for variable in prob2.variables():
        value = start_values.get(variable.name)
        if value is not None:
            variable.setInitialValue(value)
    solver_cmd = pulp.COIN_CMD(msg=0, timeLimit=time_limit_seconds, gapRel=mip_gap, warmStart=True)
    status2 = _pulp_solve(pulp, prob2, solver_cmd, probing)
    if status2 is None:
        return None
    if pulp.LpStatus[status2] not in ("Optimal",):
        _no_feasible_solution("cbc", group, "2 (objective)", pulp.LpStatus[status2])
        return None

    assignment: Assignment = {}
    for d in movable:
        chosen = max(group.storages, key=lambda s: x2[d.key, s.id].value() or 0.0)
        assignment[d.key] = chosen.id
    for disk in group.disks:
        if disk.pinned_reason is not None:
            assignment[disk.key] = disk.current_storage
    proven = reserve_proven and prob2.sol_status == pulp.LpSolutionOptimal
    return assignment, "optimal" if proven else "feasible", reserve_proven
