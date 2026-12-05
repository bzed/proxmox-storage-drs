# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The MILP solver backend. See proxmox_storage_drs/optimize.py.

Cross-checked against the same IMPLEMENTATION_PLAN.md section 14 worked
example `test_heuristic.py` reproduces (the exact 3-move/2-move solutions
and their objective totals) -- phase 6's original "done when" was "matches
or beats the heuristic on the section 14 fixture; CP-SAT and CBC agree"
while both backends existed; with CP-SAT's removal (REVIEW.md AL-02) the
same fixtures now bind CBC alone to the exhaustively-proven optimum --
and against `tests/fixtures/reserve-tradeoff.yaml`'s exhaustively-proven
lexicographic optimum, the one fixture built specifically to catch a
solver that fell for the single-stage big-M trap the plan warns against.

Every test that runs a real solve uses the `cbc` backend and skips when
pulp is not importable -- `solver = ["pulp>=2.7"]` is an *optional* extra
(pyproject.toml), and `make install`'s own `.[dev]` venv never pulls it
in. This mirrors `test_forecast.py`'s `pytest.importorskip("statsmodels")`
for the same reason: a real, useful test suite for an optional dependency
must still pass cleanly without it. On a Debian install (and in CI, via
`python3-pulp`/`coinor-cbc` from apt) CBC is always present.
"""

from __future__ import annotations

import dataclasses
import logging
import sys
from typing import Any

import pytest

from proxmox_storage_drs.config import ObjectiveConfig
from proxmox_storage_drs.optimize import (
    OptimizeResult,
    _pinned_by_storage,
    _relevant_vmids,
    cbc_available,
    solve,
)
from proxmox_storage_drs.topology import Disk, Group, Storage

TIB = 1 << 40
BACKENDS = [
    pytest.param("cbc", marks=pytest.mark.skipif(not cbc_available(), reason="pulp not installed")),
]


def make_disk(
    key: str,
    size_tib: float,
    load: float,
    storage: str,
    pinned: str | None = None,
    format: str = "raw",
) -> Disk:
    vmid, device = key.split(":")
    return Disk(
        key=key,
        vmid=int(vmid),
        device=device,
        vm_name=f"vm{vmid}",
        node="pve01",
        size_bytes=round(size_tib * TIB),
        current_storage=storage,
        format=format,
        pinned_reason=pinned,
    )


def make_storage(
    id_: str,
    capacity_tib: float = 8.0,
    capability_weight: float = 1.0,
    reserve_factor: float = 2.0,
    foreign_used_tib: float = 0.0,
    free_space_soft_bytes: int = 0,
    free_space_hard_bytes: int | None = None,
    allowed_formats: frozenset[str] = frozenset({"raw", "qcow2"}),
) -> Storage:
    return Storage(
        id=id_,
        capability_weight=capability_weight,
        reserve_factor=reserve_factor,
        capacity_bytes=round(capacity_tib * TIB),
        used_bytes=0,
        foreign_used_bytes=round(foreign_used_tib * TIB),
        saferemove=False,
        saferemove_throughput_bytes_per_sec=None,
        free_space_soft_bytes=free_space_soft_bytes,
        free_space_hard_bytes=(
            free_space_hard_bytes if free_space_hard_bytes is not None else free_space_soft_bytes
        ),
        storage_type="dir",
        allowed_formats=allowed_formats,
    )


# delta_capacity_spread=0.0: this file's fixtures/expected assignments
# predate section 12's capacity-spread term -- see test_capacity_spread
# coverage for the dedicated (C7) MILP tests, which set their own non-zero
# delta explicitly.
DEFAULT_OBJECTIVE = ObjectiveConfig(
    alpha_spread=1.0,
    beta_move_count=0.25,
    gamma_move_bytes_per_tib=0.05,
    kappa_vm_affinity=0.50,
    delta_capacity_spread=0.0,
)


def _solve(
    group: Group,
    loads: dict[str, float],
    objective: ObjectiveConfig,
    backend: str,
    cooldown_storages: frozenset[str] = frozenset(),
) -> OptimizeResult:
    result = solve(
        group,
        loads,
        objective,
        backend,
        time_limit_seconds=10.0,
        mip_gap=0.0,
        cooldown_storages=cooldown_storages,
    )
    assert result is not None, f"{backend} found no feasible solution"
    return result


# --------------------------------------------------------------- availability


def test_cbc_available_is_false_when_pulp_is_not_importable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pulp", None)
    assert cbc_available() is False


@pytest.mark.parametrize("backend", ["cbc"])
def test_solve_returns_none_when_the_library_is_unavailable(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deliberately *not* parametrized over the skip-guarded `BACKENDS`
    list above -- this test's whole point is the "library not importable"
    path, which is exactly as meaningful (and exercised the same way, via
    `sys.modules`) whether or not the real library happens to be installed
    in this environment."""
    if cbc_available():
        monkeypatch.setitem(sys.modules, "pulp", None)
    # else: the library is already not installed in this environment --
    # solve() must still return None, which is exactly what is asserted
    # below either way.
    group = Group(
        name="g",
        storages=(make_storage("san-a"), make_storage("san-b")),
        disks=(make_disk("101:scsi0", 1.0, 1.0, "san-a"),),
    )
    result = solve(
        group,
        {"101:scsi0": 1.0},
        DEFAULT_OBJECTIVE,
        backend,
        time_limit_seconds=1.0,
        mip_gap=0.0,
    )
    assert result is None


# --------------------------------------------------------------- section 14 fixture

_SECTION_14_DISKS = (
    ("101:scsi0", 2.0, 3.0, "san-a"),
    ("101:scsi1", 1.0, 1.0, "san-a"),
    ("102:scsi0", 1.5, 2.5, "san-a"),
    ("103:scsi0", 0.5, 0.4, "san-b"),
    ("104:scsi0", 1.0, 0.3, "san-b"),
    ("105:scsi0", 0.5, 0.2, "san-c"),
)


def section_14_group() -> Group:
    disks = tuple(
        make_disk(key, size, load, storage) for key, size, load, storage in _SECTION_14_DISKS
    )
    storages = (make_storage("san-a"), make_storage("san-b"), make_storage("san-c"))
    return Group(name="fc-tier1", storages=storages, disks=disks)


def section_14_loads() -> dict[str, float]:
    return {key: load for key, _size, load, _storage in _SECTION_14_DISKS}


@pytest.mark.parametrize("backend", BACKENDS)
def test_beta_025_reproduces_the_three_move_solution(backend: str) -> None:
    result = _solve(section_14_group(), section_14_loads(), DEFAULT_OBJECTIVE, backend)

    assert result.assignment == {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-b",
    }
    assert result.breakdown.moves == 3
    # Section 5.4's w_v reweights kappa: VM 101 (l_v=4.0, l_bar=7.4/5=1.48)
    # carries w=2.7027, raising the pre-section-12 2.533333 the same way
    # test_heuristic.py's identical fixture does (section 14.3).
    assert result.breakdown.total == pytest.approx(3.384685, abs=1e-4)
    assert not result.breakdown.reserve_statuses["san-a"].violated  # repaired
    assert result.backend == backend
    assert result.status == "optimal"


@pytest.mark.parametrize("backend", BACKENDS)
def test_beta_050_reproduces_the_two_move_solution(backend: str) -> None:
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, beta_move_count=0.50)
    result = _solve(section_14_group(), section_14_loads(), objective, backend)

    assert result.assignment == {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-c",  # stays -- the third move is not worth it at beta=0.50
    }
    assert result.breakdown.moves == 2
    # This plan also splits VM 101 (section 14.3), carrying the same
    # w_101=2.7027-weighted fragmentation_term as the three-move plan above.
    assert result.breakdown.total == pytest.approx(4.009685, abs=1e-4)


# --------------------------------------------------------- tiny_disk_bytes (D^big)


@pytest.mark.parametrize("backend", BACKENDS)
def test_tiny_disk_bytes_lets_a_tiny_disk_reunite_with_its_vm_for_free(backend: str) -> None:
    """Section 5.4's D^big: at beta_move_count=1.0, moving `201:efidisk0`
    (1 MiB) to rejoin `201:scsi0` costs a full migration (1.0) against a
    fragmentation benefit of only kappa*w=0.5*1=0.5 -- not worth it, so
    with tiny_disk_bytes=0 (no exemption) the solver leaves it split. Above
    the 1 MiB disk's own size, the same move costs zero beta/gamma, so the
    kappa benefit alone makes it worth taking -- reproducing, in miniature,
    the live dogfooding failure section 5.4/7.2 exist to fix."""
    disks = (
        make_disk("201:scsi0", 1.0, 3.0, "san-a"),
        make_disk("201:efidisk0", 1 / (1024 * 1024), 0.0, "san-b"),  # 1 MiB
        make_disk("202:scsi0", 1.0, 3.0, "san-b"),
    )
    group = Group(name="g", storages=(make_storage("san-a"), make_storage("san-b")), disks=disks)
    loads = {"201:scsi0": 3.0, "201:efidisk0": 0.0, "202:scsi0": 3.0}
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, beta_move_count=1.0)

    without_exemption = solve(
        group, loads, objective, backend, time_limit_seconds=10.0, mip_gap=0.0
    )
    assert without_exemption is not None
    assert without_exemption.assignment["201:efidisk0"] == "san-b"  # not worth a full migration

    with_exemption = solve(
        group,
        loads,
        objective,
        backend,
        time_limit_seconds=10.0,
        mip_gap=0.0,
        tiny_disk_bytes=2 * 1024 * 1024,  # 2 MiB -- above the 1 MiB efidisk0
    )
    assert with_exemption is not None
    assert with_exemption.assignment["201:efidisk0"] == "san-a"  # free to reunite
    assert with_exemption.breakdown.move_count_term == 0.0
    assert with_exemption.breakdown.bytes_moved_term == 0.0


# ---------------------------------------------------- capacity-spread (C7)/delta


@pytest.mark.parametrize("backend", BACKENDS)
def test_delta_050_at_the_default_beta_reproduces_the_two_move_solution(backend: str) -> None:
    """IMPLEMENTATION_PLAN.md section 14.3's "delta knob, demonstrated at
    the defaults": with delta_capacity_spread=0.5 (the section 12
    default) folded into beta=0.25's own three-move optimum, the third
    move (105:scsi0 san-c -> san-b) concentrates data enough that delta's
    penalty outweighs its I/O gain, so the two-move plan wins instead --
    both backends' own (C7) linearization must agree with the heuristic
    here, not just on beta's imbalance-only terms."""
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, delta_capacity_spread=0.5)
    result = _solve(section_14_group(), section_14_loads(), objective, backend)

    assert result.assignment == {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-c",
    }
    assert result.breakdown.moves == 2
    # Section 14.2/14.3's exact F_before/F_after for this group.
    # (absolute TiB, section 5.3 (C7): 14/3 before, 2/3 after).
    assert sum(result.initial_breakdown.fill_deviation.values()) == pytest.approx(14 / 3, abs=1e-5)
    assert sum(result.breakdown.fill_deviation.values()) == pytest.approx(2 / 3, abs=1e-5)
    assert result.breakdown.capacity_spread_term == pytest.approx(0.5 * 2 / 3, abs=1e-5)


@pytest.mark.parametrize("backend", BACKENDS)
def test_delta_negligible_does_not_swamp_the_objective(backend: str) -> None:
    """REVIEW.md AA-01: the then-CP-SAT backend's (C7) linearization once
    built `d_s` on a
    scale six orders of magnitude larger than every other term's, so even
    a negligible `delta_capacity_spread` acted, in effect, like ~100 --
    the exact "obvious formulation" trap section 5.5 warns the gamma term
    away from, reintroduced for (C7). At `delta=0.0001` the term's true
    contribution to the specified objective is ~3e-5, so the optimum is
    the delta=0 optimum (the three-move plan) -- the model's own (C7)
    linearization must agree with that, not silently prefer the two-move
    plan by amplifying delta's weight internally."""
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, delta_capacity_spread=0.0001)
    result = _solve(section_14_group(), section_14_loads(), objective, backend)

    assert result.assignment == {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-b",
    }
    assert result.breakdown.moves == 3


@pytest.mark.parametrize("backend", BACKENDS)
def test_delta_zero_reproduces_the_beta_only_three_move_solution(backend: str) -> None:
    """The inverse check: explicitly disabling delta must restore beta's
    own three-move optimum exactly, confirming `delta_capacity_spread: 0`
    "disables the term" (section 5.4) all the way through the MILP
    model, not just the heuristic."""
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, delta_capacity_spread=0.0)
    result = _solve(section_14_group(), section_14_loads(), objective, backend)

    assert result.assignment == {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-b",
    }
    assert result.breakdown.moves == 3
    assert result.breakdown.capacity_spread_term == 0.0


# ------------------------------------------------------- reserve-tradeoff fixture


def reserve_tradeoff_group() -> Group:
    """`tests/fixtures/reserve-tradeoff.yaml`: both hot disks on `roomy`
    (E=10, no violation); moving either to `cramped` balances perfectly
    (E=0) but breaches (C5) there by 1 TiB. The lexicographic solve must
    stay put -- `reserve-tradeoff.expected.json`'s own
    `big_m_undersized_p_demo` shows an under-calibrated big-M (P=5) would
    wrongly move a disk instead."""
    disks = (
        make_disk("201:scsi0", 1.0, 5.0, "roomy"),
        make_disk("202:scsi0", 1.0, 5.0, "roomy"),
    )
    storages = (
        make_storage("roomy", capacity_tib=20.0),
        make_storage("cramped", capacity_tib=5.0, foreign_used_tib=3.0),
    )
    return Group(name="fc-conflict", storages=storages, disks=disks)


@pytest.mark.parametrize("backend", BACKENDS)
def test_reserve_tradeoff_lexicographic_solve_does_not_fall_for_the_big_m_trap(
    backend: str,
) -> None:
    objective = ObjectiveConfig(
        alpha_spread=1.0, beta_move_count=0.25, gamma_move_bytes_per_tib=0.05, kappa_vm_affinity=0.5
    )
    result = _solve(
        reserve_tradeoff_group(), {"201:scsi0": 5.0, "202:scsi0": 5.0}, objective, backend
    )

    # expected_move_count: 0, min_total_slack_tib: 0.0, expected_objective_nonreserve: 10.0
    assert result.breakdown.moves == 0
    assert not result.breakdown.reserve_statuses["roomy"].violated
    assert not result.breakdown.reserve_statuses["cramped"].violated
    total_nonreserve = (
        result.breakdown.imbalance_term
        + result.breakdown.move_count_term
        + result.breakdown.bytes_moved_term
        + result.breakdown.fragmentation_term
    )
    assert total_nonreserve == pytest.approx(10.0, abs=1e-4)


@pytest.mark.parametrize("backend", BACKENDS)
def test_stage_one_reserve_floor_ignores_a_generous_mip_gap(backend: str) -> None:
    """REVIEW.md S-07: stage 1's own proof that the reserve floor is
    achieved must not be relaxed by `solver.mip_gap` -- only stage 2's
    real objective may trade off within that gap. A generous gap here
    must not let either backend "cheat" by moving a disk into a
    cheaper-looking but reserve-violating placement -- `_solve()`'s own
    helper always passes `mip_gap=0.0`, so this calls `solve()` directly
    to exercise a gap the fixed stage-1 solve must ignore."""
    objective = ObjectiveConfig(
        alpha_spread=1.0, beta_move_count=0.25, gamma_move_bytes_per_tib=0.05, kappa_vm_affinity=0.5
    )
    result = solve(
        reserve_tradeoff_group(),
        {"201:scsi0": 5.0, "202:scsi0": 5.0},
        objective,
        backend,
        time_limit_seconds=10.0,
        mip_gap=0.5,
    )
    assert result is not None
    assert result.breakdown.moves == 0
    assert not result.breakdown.reserve_statuses["cramped"].violated


# ---------------------------------------------------------------------- pinning


@pytest.mark.parametrize("backend", BACKENDS)
def test_pinned_disk_never_moves_even_when_it_would_improve_the_objective(backend: str) -> None:
    disks = (
        make_disk("101:scsi0", 2.0, 3.0, "san-a", pinned="locked: backup"),
        make_disk("102:scsi0", 0.5, 0.1, "san-b"),
    )
    group = Group(name="g", storages=(make_storage("san-a"), make_storage("san-b")), disks=disks)
    result = _solve(group, {"101:scsi0": 3.0, "102:scsi0": 0.1}, DEFAULT_OBJECTIVE, backend)

    assert result.assignment["101:scsi0"] == "san-a"  # never touched despite being all the load


@pytest.mark.parametrize("backend", BACKENDS)
def test_pinned_disks_count_toward_fragmentation_by_default(backend: str) -> None:
    """(C3): `affinity_counts_pinned_disks=True` (default) ranges the y
    -linking constraints over all of `D`, so a VM really split across two
    storages is counted as fragmented even when the disk holding it there
    cannot move; False ranges over `D^mov` and makes that spread invisible.
    Mirrors `test_heuristic.py`'s identical-in-spirit test, proving the
    MILP's own y-variable modeling agrees with `evaluate_assignment()`'s
    independent computation, not just with itself."""
    disks = (
        make_disk("101:scsi0", 1.0, 1.0, "san-a", pinned="locked: backup"),
        make_disk("101:scsi1", 1.0, 1.0, "san-b"),
    )
    group = Group(name="g", storages=(make_storage("san-a"), make_storage("san-b")), disks=disks)
    loads = {"101:scsi0": 1.0, "101:scsi1": 1.0}
    result = _solve(group, loads, DEFAULT_OBJECTIVE, backend)
    assert result.breakdown.fragmentation_term == pytest.approx(0.50)

    movable_only = dataclasses.replace(DEFAULT_OBJECTIVE, affinity_counts_pinned_disks=False)
    excluded = _solve(group, loads, movable_only, backend)
    assert excluded.breakdown.fragmentation_term == 0.0


# ------------------------------------------------------------------------ swaps


@pytest.mark.parametrize("backend", BACKENDS)
def test_finds_the_perfectly_balanced_swap_when_no_single_move_is_feasible(backend: str) -> None:
    """The same capacity-locked scenario `test_heuristic.py`'s own swap
    test uses -- unlike the heuristic, the MILP does not need "swap" as a
    distinct search step, it just optimizes every `x_{d,s}` jointly, so
    this mainly proves (C4)/(C5)'s linearization does not itself block the
    only two-move improvement that exists."""
    disks = (
        make_disk("201:scsi0", 1.0, 1.0, "san-a"),
        make_disk("202:scsi0", 1.0, 1.0, "san-a"),
        make_disk("203:scsi0", 1.0, 3.0, "san-b"),
        make_disk("204:scsi0", 1.0, 3.0, "san-b"),
    )
    storages = (
        dataclasses.replace(make_storage("san-a", capacity_tib=2.5), reserve_factor=0.0),
        dataclasses.replace(make_storage("san-b", capacity_tib=2.5), reserve_factor=0.0),
    )
    group = Group(name="g", storages=storages, disks=disks)
    loads = {"201:scsi0": 1.0, "202:scsi0": 1.0, "203:scsi0": 3.0, "204:scsi0": 3.0}

    result = _solve(group, loads, DEFAULT_OBJECTIVE, backend)

    assert result.breakdown.imbalance_term == pytest.approx(0.0, abs=1e-6)
    assert result.assignment["201:scsi0"] != result.assignment["202:scsi0"]
    assert result.assignment["203:scsi0"] != result.assignment["204:scsi0"]


# --------------------------------------------------------------- spread_metric


@pytest.mark.parametrize("backend", BACKENDS)
def test_minmax_spread_metric_matches_the_heuristics_own_result(backend: str) -> None:
    minmax = dataclasses.replace(DEFAULT_OBJECTIVE, spread_metric="minmax")
    result = _solve(section_14_group(), section_14_loads(), minmax, backend)
    # heuristic.py's own minmax run on this fixture (test_heuristic.py does
    # not assert this directly, so this is this module's own cross-check:
    # the hottest storage's raw u_s after the solve must not exceed the
    # pre-solve hottest value of 6.5 -- a sanity bound, not a fragile exact
    # match to a search path unique to the other backend).
    assert max(result.breakdown.utilization.values()) <= 6.5 + 1e-6


# ------------------------------------------------------------- helper functions


def test_pinned_by_storage_groups_only_pinned_disks() -> None:
    disks = (
        make_disk("101:scsi0", 1.0, 1.0, "san-a", pinned="locked: backup"),
        make_disk("102:scsi0", 1.0, 1.0, "san-a"),
    )
    group = Group(name="g", storages=(make_storage("san-a"), make_storage("san-b")), disks=disks)
    result = _pinned_by_storage(group)
    assert [d.key for d in result["san-a"]] == ["101:scsi0"]
    assert result["san-b"] == ()


def test_relevant_vmids_defaults_to_every_vm_with_a_disk_in_the_group() -> None:
    disks = (
        make_disk("101:scsi0", 1.0, 1.0, "san-a", pinned="locked: backup"),
        make_disk("102:scsi0", 1.0, 1.0, "san-a"),
    )
    group = Group(name="g", storages=(make_storage("san-a"),), disks=disks)
    movable = tuple(d for d in disks if d.pinned_reason is None)
    assert _relevant_vmids(group, movable, DEFAULT_OBJECTIVE) == [101, 102]
    movable_only = dataclasses.replace(DEFAULT_OBJECTIVE, affinity_counts_pinned_disks=False)
    assert _relevant_vmids(group, movable, movable_only) == [102]


# --------------------------------------------------------------------- no-op


@pytest.mark.parametrize("backend", BACKENDS)
def test_solve_with_no_movable_disks_skips_the_model_entirely(backend: str) -> None:
    disks = (make_disk("101:scsi0", 1.0, 5.0, "san-a", pinned="locked: backup"),)
    group = Group(name="g", storages=(make_storage("san-a"), make_storage("san-b")), disks=disks)
    result = _solve(group, {"101:scsi0": 5.0}, DEFAULT_OBJECTIVE, backend)
    assert result.assignment == {"101:scsi0": "san-a"}
    assert result.status == "optimal"


# --------------------------------------------------------------------- cooldown


@pytest.mark.parametrize("backend", BACKENDS)
def test_solve_excludes_a_cooldown_storage_as_a_target_for_a_movable_disk(backend: str) -> None:
    """Mirrors `test_heuristic.py`'s
    `test_descend_blocks_new_arrivals_onto_a_cooldown_storage` exactly,
    against both MILP backends (REVIEW.md S-04): section 6's "a storage
    involved in a migration ... accepts no new incoming moves". Structural,
    not an exact-assignment check, so it holds regardless of which
    alternative the solver settles on."""
    group = section_14_group()
    loads = section_14_loads()
    original_storage = {key: storage for key, _s, _l, storage in _SECTION_14_DISKS}

    result = _solve(
        group, loads, DEFAULT_OBJECTIVE, backend, cooldown_storages=frozenset({"san-b"})
    )

    for disk_key, target in result.assignment.items():
        if target == "san-b":
            assert original_storage[disk_key] == "san-b"  # never a *new* arrival
    # The cooldown had a real effect: the baseline's own san-b arrival
    # (see test_beta_025_reproduces_the_three_move_solution) is blocked.
    assert result.assignment["101:scsi1"] != "san-b"


@pytest.mark.parametrize("backend", BACKENDS)
def test_solve_never_targets_an_excluded_storage(backend: str) -> None:
    """exclude.storages: san-b is fixed x=0 for every disk not already on it, in both
    backends, so the section 14 optimum (which uses san-b) changes."""
    group = section_14_group()
    group = dataclasses.replace(
        group,
        storages=tuple(
            dataclasses.replace(s, excluded=True) if s.id == "san-b" else s for s in group.storages
        ),
    )
    original_storage = {key: storage for key, _s, _l, storage in _SECTION_14_DISKS}

    result = _solve(group, section_14_loads(), DEFAULT_OBJECTIVE, backend)

    for disk_key, target in result.assignment.items():
        if target == "san-b":
            assert original_storage[disk_key] == "san-b"
    assert result.assignment["101:scsi1"] != "san-b"


@pytest.mark.parametrize("backend", BACKENDS)
def test_solve_still_allows_a_disk_to_move_away_from_a_cooldown_storage(backend: str) -> None:
    """Mirrors `test_heuristic.py`'s
    `test_descend_still_allows_a_disk_to_move_away_from_a_cooldown_storage`:
    san-a is only ever a *source* in the section 14 three-move optimum, so
    putting it in cooldown must not change the result at all -- the
    cooldown blocks incoming moves, never outgoing ones (REVIEW.md S-04)."""
    result = _solve(
        section_14_group(),
        section_14_loads(),
        DEFAULT_OBJECTIVE,
        backend,
        cooldown_storages=frozenset({"san-a"}),
    )

    assert result.assignment == {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-b",
    }


@pytest.mark.parametrize("backend", BACKENDS)
def test_solve_does_not_repair_through_a_cooldown_storage_unlike_the_heuristic(
    backend: str,
) -> None:
    """REVIEW.md AK-01: mirrors `test_heuristic.py`'s
    `test_run_heuristic_repair_ignores_storage_cooldown` fixture exactly, but
    asserts the opposite outcome. `heuristic._repair()` grants an exemption
    from `cooldown_storages` to fix a live (C4)/(C5) violation (section 13's
    reserve-override principle); neither MILP backend replicates that
    exemption -- the cooldown exclusion is one feasibility constraint applied
    uniformly to both lexicographic stages, including stage 1's own
    reserve-shortfall minimization, so a cooldown storage stays unavailable
    even when it is the only way to resolve a violation. This pins that
    documented, deliberate divergence (`optimize.py`'s module docstring,
    `docs/internals/91-optimize.md`'s "Not replicated" paragraph) so a future
    change to either backend cannot narrow or widen it silently."""
    disks = (
        make_disk("101:scsi0", 3.0, 3.0, "san-a"),
        make_disk("102:scsi0", 2.0, 0.0, "san-a", pinned="locked: backup"),
    )
    storages = (make_storage("san-a"), make_storage("san-b", capacity_tib=16.0))
    group = Group(name="g", storages=storages, disks=disks)
    loads = {"101:scsi0": 3.0, "102:scsi0": 0.0}

    result = _solve(
        group, loads, DEFAULT_OBJECTIVE, backend, cooldown_storages=frozenset({"san-b"})
    )

    # Unlike the heuristic (which repairs onto san-b despite the cooldown),
    # both MILP backends leave the assignment untouched -- san-b is fixed to
    # x=0 for every disk, so no feasible move can resolve san-a's violation.
    assert result.assignment == {"101:scsi0": "san-a", "102:scsi0": "san-a"}
    assert result.breakdown.reserve_statuses["san-a"].violated


# ------------------------------------------------------- (C2) format eligibility


@pytest.mark.parametrize("backend", BACKENDS)
def test_solve_never_places_a_disk_on_a_storage_that_cannot_hold_its_format(
    backend: str,
) -> None:
    """Section 5.3 (C2): `x_{d,s}=0` for a format-ineligible pair, fixed in
    the model rather than merely scored against -- `block` (raw-only, an
    LVM-shaped storage) would otherwise be the solver's obvious pick for
    `201:scsi0` (qcow2), since it alone would perfectly balance the group's
    heavily skewed load. The solver must never place it there, whatever it
    decides for the rest of the group."""
    block = make_storage("block", allowed_formats=frozenset({"raw"}))
    file_storage = make_storage("file", allowed_formats=frozenset({"raw", "qcow2"}))
    disks = (
        make_disk("201:scsi0", 1.0, 10.0, "file", format="qcow2"),
        make_disk("202:scsi0", 1.0, 0.1, "file", format="raw"),
    )
    group = Group(name="g", storages=(block, file_storage), disks=disks)
    loads = {"201:scsi0": 10.0, "202:scsi0": 0.1}

    result = _solve(group, loads, DEFAULT_OBJECTIVE, backend)

    assert result.assignment["201:scsi0"] == "file"  # never the raw-only storage


# ------------------------------------------- backend probing (section 2.3)


def test_a_missing_optional_solver_is_not_a_warning_under_auto(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The defect that prompted IMPLEMENTATION_PLAN.md section 2.3, in the
    operator's own words (of the then-CP-SAT backend): "solver.backend=cpsat
    requested but ortools is not importable", at warning level, once per
    group, on every run of a cluster whose config says `solver.backend:
    auto` and never named a backend.

    Under `auto` this call is the cascade asking which optional dependency
    is installed, and "not this one" is the answer it exists to get.
    """
    from proxmox_storage_drs.optimize import _log_backend_unavailable

    with caplog.at_level(logging.DEBUG, logger="proxmox_storage_drs.optimize"):
        _log_backend_unavailable("cbc", "pulp is not importable", probing=True)
    record = caplog.records[-1]
    assert record.levelno == logging.DEBUG
    assert record.probing is True  # type: ignore[attr-defined]
    # ... and it no longer claims the operator asked for this backend.
    assert "requested" not in record.getMessage()


def test_an_explicitly_configured_solver_that_is_missing_still_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The other half: an operator who wrote `solver.backend: cbc` and is
    silently not getting cbc needs to hear about it."""
    from proxmox_storage_drs.optimize import _log_backend_unavailable

    with caplog.at_level(logging.DEBUG, logger="proxmox_storage_drs.optimize"):
        _log_backend_unavailable("cbc", "pulp is not importable", probing=False)
    record = caplog.records[-1]
    assert record.levelno == logging.WARNING
    assert "solver.backend=cbc" in record.getMessage()


# ------------------------------------ stage 2's bound on a non-round shortfall


def unfixable_non_round_shortfall_group() -> Group:
    """Reduced from a real corpus bundle (tests/corpus/local, not
    committed): a storage whose free-space requirement is not a whole
    number of MiB, short by ~138 GiB, with its one big disk pinned and only
    a 528 KiB EFI disk movable. The minimum achievable shortfall is
    therefore not a round number -- the case that made stage 2's former
    byte-sized tolerance (`min_slack + 1e-6` MiB) come back Infeasible
    against CBC's three-decimal readback of stage 1, on every run."""
    efi_bytes = 540_672  # 528 KiB, a real efidisk0
    disks = (
        dataclasses.replace(
            make_disk("616577:virtio0", 0.0, 0.0, "slow", pinned="pending config change"),
            size_bytes=650 * (1 << 30) - efi_bytes,
        ),
        dataclasses.replace(make_disk("616577:efidisk0", 0.0, 0.0, "slow"), size_bytes=efi_bytes),
        make_disk("101:scsi0", 1.0, 1.0, "fast"),
    )
    storages = (
        make_storage("slow", capacity_tib=5.0, free_space_soft_bytes=4_947_798_550_118),
        make_storage("fast", capacity_tib=20.0, free_space_soft_bytes=2_748_778_545_152),
    )
    return Group(name="g", storages=storages, disks=disks)


@pytest.mark.parametrize("backend", BACKENDS)
def test_stage_two_is_feasible_when_the_minimum_shortfall_is_not_a_round_number(
    backend: str, caplog: pytest.LogCaptureFixture
) -> None:
    group = unfixable_non_round_shortfall_group()
    loads = {"616577:virtio0": 0.0, "616577:efidisk0": 0.0, "101:scsi0": 1.0}
    with caplog.at_level(logging.WARNING, logger="proxmox_storage_drs.optimize"):
        result = _solve(group, loads, DEFAULT_OBJECTIVE, backend)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # The shortfall is reported in whole MiB, and it is the same one the
    # current assignment has: moving the EFI disk alone cannot close it.
    short = result.breakdown.reserve_statuses["slow"].shortfall_bytes
    assert short > 0 and short % (1 << 20) == 0


def test_no_feasible_solution_says_infeasible_rather_than_blaming_the_time_limit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The warning used to claim "within the time limit" for every status,
    including a plain Infeasible that took seven seconds of a sixty-second
    budget -- sending the operator to raise a limit that was never hit."""
    from proxmox_storage_drs.optimize import _no_feasible_solution

    group = Group(name="g", storages=(make_storage("a"),), disks=())
    with caplog.at_level(logging.WARNING, logger="proxmox_storage_drs.optimize"):
        _no_feasible_solution("cbc", group, "2 (objective)", "Infeasible")
        _no_feasible_solution("cbc", group, "1 (reserve)", "Not Solved")
    infeasible, timed_out = (r.getMessage() for r in caplog.records)
    assert "time limit" not in infeasible and "Infeasible" in infeasible
    assert "time_limit_seconds" in timed_out
    assert caplog.records[0].solver_status == "Infeasible"  # type: ignore[attr-defined]


# ------------------------------ solver.mip_gap against the real objective


@pytest.mark.skipif(not cbc_available(), reason="pulp not installed")
def test_objective_offset_is_carried_by_a_variable_fixed_to_one() -> None:
    """PuLP drops an objective's constant when handing the model to CBC, so
    CBC's relative gap was measured against a value shifted by it (on a real
    bundle -11.18 against a true optimum of 0.30: a 2 % gap stopped 30 %
    short). The constant must reach CBC as a fixed variable instead, and the
    expression's value must be unchanged."""
    import pulp

    from proxmox_storage_drs.optimize import _lp_variable, _objective_with_offset_as_variable

    x = _lp_variable(pulp, "x", cat="Binary")
    expr = _objective_with_offset_as_variable(pulp, 0.25 * (1 - x) - 3.0)
    assert expr.constant == 0
    (offset_var,) = [v for v in expr if v.name == "objective_offset"]
    assert (offset_var.lowBound, offset_var.upBound, expr[offset_var]) == (1, 1, -2.75)

    prob = pulp.LpProblem("p", pulp.LpMinimize)
    prob += expr
    prob += x >= 1
    prob.solve(pulp.COIN_CMD(msg=0))
    assert pulp.value(prob.objective) == pytest.approx(-3.0)

    unchanged = 2 * x
    assert _objective_with_offset_as_variable(pulp, unchanged) is unchanged


# ---------------------------------------- per-VM footprint and (C9) (section 5.3.3)


@pytest.mark.parametrize("backend", BACKENDS)
def test_c4_reserves_for_the_whole_vm_not_its_largest_disk(backend: str) -> None:
    """Two 2 TiB disks of VM 1 plus a 3 TiB disk of VM 2 on one 12 TiB storage: the per-disk rule
    sees Z = 3 and 7 + 6 = 13 > 12 (short by 1), the per-VM rule sees Z = 4 and 7 + 8 = 15 (short
    by 3). With a roomy second storage the stage-1 optimum must put the shortfall at zero by
    moving VM 1's disks, and the reported shortfall must agree with `reserve.py`."""
    group = Group(
        name="g",
        storages=(make_storage("a", 12.0), make_storage("b", 40.0)),
        disks=(
            make_disk("1:scsi0", 2.0, 0.0, "a"),
            make_disk("1:scsi1", 2.0, 0.0, "a"),
            make_disk("2:scsi0", 3.0, 0.0, "a"),
        ),
    )
    result = _solve(group, {}, DEFAULT_OBJECTIVE, backend)
    assert all(not s.violated for s in result.breakdown.reserve_statuses.values())
    # Whatever it chose, the model's Z agrees with the shared evaluator's.
    status = result.breakdown.reserve_statuses["a"]
    assert status.required_reserve_bytes == round(2.0 * status.largest_footprint_bytes)


@pytest.mark.parametrize("backend", BACKENDS)
def test_c4_counts_a_pinned_sibling_in_the_footprint(backend: str) -> None:
    """VM 1's 4 TiB disk is pinned on `a`; its movable 2 TiB sibling joining it would make a 6 TiB
    footprint on a 14 TiB storage (6 + 12 > 14) while `b` takes it freely. The solver must keep the
    sibling off `a`, i.e. the constant pinned footprint enters the VM's row."""
    group = Group(
        name="g",
        storages=(make_storage("a", 14.0), make_storage("b", 40.0)),
        disks=(
            make_disk("1:scsi0", 4.0, 0.0, "a", pinned="excluded"),
            make_disk("1:scsi1", 2.0, 0.0, "b"),
        ),
    )
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, kappa_vm_affinity=5.0)
    result = _solve(group, {}, objective, backend)
    assert result.assignment["1:scsi1"] == "b"
    assert not any(s.violated for s in result.breakdown.reserve_statuses.values())


@pytest.mark.parametrize("backend", BACKENDS)
def test_c9_spreads_a_large_vm_to_the_smallest_peak_the_storages_allow(backend: str) -> None:
    """Four 2 TiB disks of one VM on `a`, three storages, cap 2 TiB: peak 4 TiB is the best any
    split reaches (2/1/1 and 2/2/0 disks alike) and kappa breaks the tie toward fewer storages."""
    group = Group(
        name="g",
        storages=(make_storage("a", 40.0), make_storage("b", 40.0), make_storage("c", 40.0)),
        disks=tuple(make_disk(f"1:scsi{i}", 2.0, 0.0, "a") for i in range(4)),
        split_vm_footprint_bytes=2 * TIB,
    )
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, mu_vm_split_per_tib=1.0)
    result = _solve(group, {}, objective, backend)
    placed = [result.assignment[d.key] for d in group.disks]
    # 2 + 2 + 0 disks: peak 4 TiB, as 2 + 1 + 1 would give, but on fewer storages (kappa).
    assert sorted(placed.count(s) for s in "abc") == [0, 2, 2]
    assert result.breakdown.split_excess_bytes == {1: 2 * TIB}
    # Without the rule nothing moves.
    off = dataclasses.replace(group, split_vm_footprint_bytes=None)
    assert _solve(off, {}, objective, backend).breakdown.moves == 0
    # mu = 0 switches it off the same way.
    zero = dataclasses.replace(objective, mu_vm_split_per_tib=0.0)
    assert _solve(group, {}, zero, backend).breakdown.moves == 0


# ------------------------- stage 1b, stage 2 warm start, sol_status


def _instrumented_cbc(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Wraps the two CBC seams so a test can see each model's x variables,
    and each solve's command and starting x values. Solves run in the order
    1a (stage 1, Σ r_s), 1b (stage 1 again, fewest moves), 2."""
    from proxmox_storage_drs import optimize

    seen: dict[str, list[Any]] = {"x": [], "cmd": [], "start": []}
    real_constraints = optimize._cbc_feasibility_constraints
    real_solve = optimize._pulp_solve

    def constraints(*args: Any, **kwargs: Any) -> Any:
        out = real_constraints(*args, **kwargs)
        seen["x"].append(out[0])
        return out

    def pulp_solve(pulp: Any, prob: Any, cmd: Any, probing: bool = False) -> Any:
        x = seen["x"][0 if prob.name == "stage1_reserve" else 1]
        seen["start"].append({k: v.value() for k, v in x.items()})
        seen["cmd"].append(cmd)
        return real_solve(pulp, prob, cmd, probing)

    monkeypatch.setattr(optimize, "_cbc_feasibility_constraints", constraints)
    monkeypatch.setattr(optimize, "_pulp_solve", pulp_solve)
    return seen


def _moves_in(x: dict[tuple[str, str], Any], group: Group) -> int:
    return sum(
        d.pinned_reason is None and (x[d.key, d.current_storage].value() or 0.0) < 0.5
        for d in group.disks
    )


@pytest.mark.skipif(not cbc_available(), reason="pulp not installed")
def test_stage_one_b_picks_the_fewest_moves_among_minimum_shortfall_placements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Among every placement that reaches stage 1's minimum shortfall, stage
    1b returns one with the fewest moves -- checked against exhaustive
    enumeration of the section 14 group, whose san-a starts short."""
    import itertools

    from proxmox_storage_drs.heuristic import evaluate_assignment

    group = section_14_group()
    seen = _instrumented_cbc(monkeypatch)
    assert _solve(group, section_14_loads(), DEFAULT_OBJECTIVE, "cbc") is not None

    ids = [s.id for s in group.storages]
    best: tuple[int, int] | None = None
    for combo in itertools.product(ids, repeat=len(group.disks)):
        assignment = {d.key: sid for d, sid in zip(group.disks, combo)}
        breakdown = evaluate_assignment(
            group, assignment, section_14_loads(), DEFAULT_OBJECTIVE, 0.0, 0.0
        )
        short = sum(s.shortfall_bytes for s in breakdown.reserve_statuses.values())
        key = (short, breakdown.moves)
        best = key if best is None or key < best else best
    assert best is not None and best[1] > 0
    assert _moves_in(seen["x"][0], group) == best[1]


@pytest.mark.skipif(not cbc_available(), reason="pulp not installed")
def test_stage_two_is_warm_started_from_stage_one_b(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stage 2 starts from stage 1b's answer, and 1b from 1a's: without that
    incumbent CBC found no integer solution within 60 s on a 545-disk group.
    Stage 1a runs cold and at gapRel 0 -- it is the proof."""
    group = section_14_group()
    seen = _instrumented_cbc(monkeypatch)
    _solve(group, section_14_loads(), DEFAULT_OBJECTIVE, "cbc")

    stage1a_cmd, stage1b_cmd, stage2_cmd = seen["cmd"]
    assert not stage1a_cmd.optionsDict.get("warmStart")
    assert stage1a_cmd.optionsDict.get("gapRel") == 0.0
    assert stage1b_cmd.optionsDict.get("warmStart")
    assert stage2_cmd.optionsDict.get("warmStart")
    x1, x2 = seen["x"]
    start = seen["start"][2]
    assert start == {k: v.value() for k, v in x1.items()}
    assert set(start) == set(x2)


@pytest.mark.skipif(not cbc_available(), reason="pulp not installed")
@pytest.mark.parametrize(
    ("downgraded_solve", "sol_status", "status", "reserve_proven"),
    [
        (None, 2, "optimal", True),
        (1, 2, "feasible", False),  # stage 1a stopped at its time limit
        (2, 2, "optimal", True),  # stage 1b is only a start, never a proof
        (2, 0, "optimal", True),  # 1b found nothing: stage 2 starts from 1a
        (3, 2, "feasible", True),  # stage 2 stopped at its time limit
    ],
)
def test_a_time_limited_stage_reports_feasible_not_optimal(
    monkeypatch: pytest.MonkeyPatch,
    downgraded_solve: int | None,
    sol_status: int,
    status: str,
    reserve_proven: bool,
) -> None:
    """PuLP's `LpStatus` says "Optimal" for "stopped at the time limit with
    an incumbent"; only `sol_status` tells them apart. Simulated here by
    downgrading one solve's `sol_status` after the real solve."""
    from proxmox_storage_drs import optimize

    real_solve = optimize._pulp_solve
    calls: list[int] = []

    def pulp_solve(pulp_mod: Any, prob: Any, cmd: Any, probing: bool = False) -> Any:
        out = real_solve(pulp_mod, prob, cmd, probing)
        calls.append(1)
        if len(calls) == downgraded_solve:
            prob.sol_status = sol_status
        return out

    monkeypatch.setattr(optimize, "_pulp_solve", pulp_solve)
    result = _solve(section_14_group(), section_14_loads(), DEFAULT_OBJECTIVE, "cbc")
    assert len(calls) == 3
    assert result.status == status
    assert result.reserve_proven is reserve_proven
    assert not result.breakdown.reserve_statuses["san-a"].violated


@pytest.mark.parametrize("backend", BACKENDS)
def test_no_movable_disks_is_trivially_optimal_and_proven(backend: str) -> None:
    group = Group(
        name="g",
        storages=(make_storage("a"),),
        disks=(make_disk("101:scsi0", 1.0, 1.0, "a", pinned="tag"),),
    )
    result = _solve(group, {"101:scsi0": 1.0}, DEFAULT_OBJECTIVE, backend)
    assert (result.status, result.reserve_proven) == ("optimal", True)


@pytest.mark.skipif(not cbc_available(), reason="pulp not installed")
@pytest.mark.parametrize("start_found", [True, False])
def test_stage_one_a_reruns_from_todays_placement_when_it_found_nothing(
    monkeypatch: pytest.MonkeyPatch, start_found: bool
) -> None:
    """A cold stage 1a that ends "Not Solved" runs again from today's
    placement -- always valid for stage 1 -- built by one solve with every x
    fixed to today's value. Without that start the group has no plan."""
    import pulp

    from proxmox_storage_drs import optimize

    group = section_14_group()
    real_constraints = optimize._cbc_feasibility_constraints
    real_solve = optimize._pulp_solve
    xs: list[Any] = []
    calls: list[Any] = []
    starts: list[Any] = []

    def constraints(*args: Any, **kwargs: Any) -> Any:
        out = real_constraints(*args, **kwargs)
        xs.append(out[0])
        return out

    def pulp_solve(pulp_mod: Any, prob: Any, cmd: Any, probing: bool = False) -> Any:
        calls.append(cmd)
        starts.append({k: v.value() for k, v in xs[0].items()})
        if len(calls) == 1:  # the cold stage 1a: no solution in time
            prob.sol_status = pulp.LpSolutionNoSolutionFound
            return pulp.LpStatusNotSolved
        out = real_solve(pulp_mod, prob, cmd, probing)
        if len(calls) == 2 and not start_found:
            prob.sol_status = pulp.LpSolutionNoSolutionFound
        return out

    monkeypatch.setattr(optimize, "_cbc_feasibility_constraints", constraints)
    monkeypatch.setattr(optimize, "_pulp_solve", pulp_solve)
    result = optimize.solve(
        group, section_14_loads(), DEFAULT_OBJECTIVE, "cbc", time_limit_seconds=10.0, mip_gap=0.0
    )
    if not start_found:
        # No start, so no re-run: stage 1a's "Not Solved" stands.
        assert result is None and len(calls) == 2
        return
    assert result is not None and len(calls) == 5
    fixed_cmd, rescue_cmd = calls[1], calls[2]
    assert not fixed_cmd.optionsDict.get("warmStart")
    assert rescue_cmd.optionsDict.get("warmStart")
    today = {
        (d.key, s.id): float(d.current_storage == s.id) for d in group.disks for s in group.storages
    }
    assert {k: round(v) for k, v in starts[2].items()} == {k: today[k] for k in xs[0]}
    # The bounds the fixed solve set are restored: the rescue can move disks.
    assert all(v.lowBound == 0 and v.upBound == 1 for v in xs[0].values())
    assert result.reserve_proven
    assert not result.breakdown.reserve_statuses["san-a"].violated
