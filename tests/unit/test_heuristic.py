# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The heuristic solver. See proxmox_storage_drs/heuristic.py.

Cross-checked against IMPLEMENTATION_PLAN.md section 14's worked example --
not just the moves and per-storage loads (section 14.2/14.3), but the exact
total objective values REVIEW.md Appendix A independently re-derived by
hand (2.533333 / 2.658333 / 3.158333 / 3.283333), which is the strongest
evidence available that this module's objective and this module's search
agree with the plan's own arithmetic, not merely with each other.
"""

from __future__ import annotations

import dataclasses
from typing import Callable

import pytest

from proxmox_storage_drs.config import ObjectiveConfig
from proxmox_storage_drs.heuristic import (
    _repair,
    active_split_caps,
    best_single_disk_alternative,
    compute_vm_weights,
    evaluate_assignment,
    group_average_utilization,
    raw_affinity_debt,
    raw_split_excess_tib,
    run_heuristic,
    seed_assignment,
)
from proxmox_storage_drs.reserve import compute_reserve_status
from proxmox_storage_drs.topology import Disk, Group, Storage

TIB = 1 << 40


def make_disk(
    key: str,
    size_tib: float,
    load: float,
    storage: str,
    pinned: str | None = None,
    *,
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
    *,
    allowed_formats: frozenset[str] = frozenset({"raw", "qcow2"}),
) -> Storage:
    return Storage(
        id=id_,
        capability_weight=capability_weight,
        reserve_factor=2.0,
        capacity_bytes=round(capacity_tib * TIB),
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=False,
        saferemove_throughput_bytes_per_sec=None,
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=allowed_formats,
    )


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


# delta_capacity_spread=0.0: this file's fixtures and assertions predate
# section 12's capacity-spread term and are cross-checked against
# IMPLEMENTATION_PLAN.md numbers computed without it (REVIEW.md Appendix
# A) -- see test_optimize.py's own dedicated (C7) coverage, which uses a
# non-zero delta.
DEFAULT_OBJECTIVE = ObjectiveConfig(
    alpha_spread=1.0,
    beta_move_count=0.25,
    gamma_move_bytes_per_tib=0.05,
    kappa_vm_affinity=0.50,
    delta_capacity_spread=0.0,
)


# ------------------------------------------------------------- compute_vm_weights


def test_compute_vm_weights_matches_section_14_3_exactly() -> None:
    group = section_14_group()
    loads = section_14_loads()
    weights = compute_vm_weights(group, loads, [101, 102, 103, 104, 105])
    # w_101 = max(1, 4.0 / (7.4/5)) = 2.7027 -- the group's heaviest VM.
    assert weights[101] == pytest.approx(2.702703, abs=1e-5)
    assert weights[102] == pytest.approx(1.689189, abs=1e-5)
    assert weights[103] == 1.0  # below the mean -- floored, not negative
    assert weights[104] == 1.0
    assert weights[105] == 1.0


def test_compute_vm_weights_returns_empty_dict_for_no_vmids() -> None:
    group = section_14_group()
    loads = section_14_loads()
    assert compute_vm_weights(group, loads, []) == {}


def test_compute_vm_weights_floors_every_vm_at_one_when_the_group_is_idle() -> None:
    """An idle group (every disk's load is 0) has no basis to weight one VM
    over another -- l_bar itself is 0, so the division that would normally
    produce w_v is skipped and every VM gets the floor."""
    group = section_14_group()
    idle_loads = {key: 0.0 for key, *_ in _SECTION_14_DISKS}
    weights = compute_vm_weights(group, idle_loads, [101, 102, 103, 104, 105])
    assert weights == {101: 1.0, 102: 1.0, 103: 1.0, 104: 1.0, 105: 1.0}


def test_compute_vm_weights_includes_a_pinned_disks_load_in_l_v() -> None:
    """Section 5.4: "l_v ... pinned disks included -- their I/O is the
    VM's I/O", regardless of objective.affinity_counts_pinned_disks (which
    only decides V's own membership, never l_v's disk set)."""
    pinned = make_disk("201:scsi1", 1.0, 3.0, "san-b", pinned="locked: backup")
    movable = make_disk("201:scsi0", 1.0, 1.0, "san-a")
    other = make_disk("202:scsi0", 1.0, 1.0, "san-a")
    storages = (make_storage("san-a"), make_storage("san-b"))
    group = Group(name="g", storages=storages, disks=(pinned, movable, other))
    loads = {"201:scsi0": 1.0, "201:scsi1": 3.0, "202:scsi0": 1.0}
    weights = compute_vm_weights(group, loads, [201, 202])
    # l_201 = 1.0 + 3.0 = 4.0 (pinned scsi1 counted); l_bar = 5.0/2 = 2.5.
    assert weights[201] == pytest.approx(4.0 / 2.5)
    assert weights[202] == 1.0  # 1.0/2.5 < 1, floored


def test_compute_vm_weights_l_bar_divides_by_every_vmid_including_pinned_only_ones() -> None:
    """Section 14.7's own worked number: l_bar divides by every VM with a
    disk in the group -- including one pinned entirely out of V, like VM
    309 there -- not merely the vmids this call is asked to weight. Chosen
    so the two denominators (2 vs. 3) give genuinely different, non-floored
    answers: dividing by 2 (the old, wrong behaviour, before this VM
    existed to catch it) would give w_301 = 4.0/3.0 = 1.333; dividing by 3
    (correct) gives w_301 = 4.0/2.0 = 2.0."""
    vm301 = make_disk("301:scsi0", 1.0, 4.0, "san-a")
    vm302 = make_disk("302:scsi0", 1.0, 1.0, "san-b")
    vm309_pinned = make_disk("309:scsi0", 1.0, 1.0, "san-c", pinned="excluded")
    storages = (make_storage("san-a"), make_storage("san-b"), make_storage("san-c"))
    group = Group(name="g", storages=storages, disks=(vm301, vm302, vm309_pinned))
    loads = {"301:scsi0": 4.0, "302:scsi0": 1.0, "309:scsi0": 1.0}
    # V (what the kappa sum ranges over) excludes VM 309 -- only 301/302 are
    # passed in, matching affinity_counts_pinned_disks=false's own V.
    weights = compute_vm_weights(group, loads, [301, 302])
    assert set(weights) == {301, 302}  # 309 never appears -- not part of V
    assert weights[301] == pytest.approx(2.0)  # 4.0 / (6.0/3) = 2.0, not 4.0/(6.0/2)=1.333


def test_raw_affinity_debt_matches_breakdowns_own_field() -> None:
    group = section_14_group()
    loads = section_14_loads()
    breakdown = evaluate_assignment(
        group, seed_assignment(group), loads, DEFAULT_OBJECTIVE, 7.4 / 3, 0
    )
    assert raw_affinity_debt(breakdown) == breakdown.affinity_debt


# ------------------------------------------------------------------------ seeding


def test_seed_assignment_matches_current_storage_for_every_disk() -> None:
    group = section_14_group()
    assignment = seed_assignment(group)
    assert assignment == {key: storage for key, _s, _l, storage in _SECTION_14_DISKS}


def test_initial_imbalance_term_matches_section_14_2_e_before() -> None:
    group = section_14_group()
    loads = section_14_loads()
    assignment = seed_assignment(group)
    breakdown = evaluate_assignment(group, assignment, loads, DEFAULT_OBJECTIVE, 7.4 / 3, 0, 0)
    assert breakdown.imbalance_term == pytest.approx(8.0667, abs=1e-4)
    assert breakdown.reserve_statuses["san-a"].violated
    # 3.0 TiB footprint (VM 101: 2.0 + 1.0): 4.95 TiB used + 2 x 3.0 = 10.95 - 8.0 -- section 14.1
    assert breakdown.reserve_statuses["san-a"].shortfall_bytes == round(2.5 * TIB)
    assert breakdown.utilization["san-a"] == pytest.approx(6.5)  # c_s=1.0 -> u_s == L_s


# ------------------------------------------------------------- REVIEW.md Q-01


def test_spread_metric_l1_is_the_default_and_sums_every_deviation() -> None:
    group = section_14_group()
    loads = section_14_loads()
    assignment = seed_assignment(group)
    assert DEFAULT_OBJECTIVE.spread_metric == "l1"
    breakdown = evaluate_assignment(group, assignment, loads, DEFAULT_OBJECTIVE, 7.4 / 3, 0, 0)
    assert breakdown.imbalance_term == pytest.approx(sum(breakdown.spread_e.values()))


def test_spread_metric_minmax_uses_only_the_hottest_storages_raw_utilization() -> None:
    """Section 5.4: minmax is `t >= u_s` -- the hottest storage's own u_s,
    not its deviation from u* (those disagree whenever a cold storage's
    deviation below u* happens to be the largest one, which this fixture
    is not, so this test also cross-checks the two forms are computed
    independently rather than one derived from the other by accident)."""
    group = section_14_group()
    loads = section_14_loads()
    assignment = seed_assignment(group)
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, spread_metric="minmax")

    breakdown = evaluate_assignment(group, assignment, loads, objective, 7.4 / 3, 0, 0)

    assert breakdown.imbalance_term == pytest.approx(6.5)  # san-a's raw u_s, the hottest
    assert breakdown.imbalance_term != pytest.approx(max(breakdown.spread_e.values()))
    # Both views are always populated, regardless of which metric is active.
    assert breakdown.utilization["san-a"] == pytest.approx(6.5)
    assert breakdown.spread_e["san-a"] == pytest.approx(abs(6.5 - 7.4 / 3))


def test_spread_metric_minmax_is_indifferent_to_a_second_nearly_as_bad_storage() -> None:
    """The manual's own claim, made concrete: with the same hottest storage
    (u_s=5.0) in both scenarios, minmax scores them identically no matter
    how the *other* storages are doing, while l1 correctly tells a group
    with two problem storages apart from one with only a single problem."""
    storages = (make_storage("san-a"), make_storage("san-b"), make_storage("san-c"))
    disks = (
        make_disk("101:scsi0", 1.0, 0.0, "san-a"),
        make_disk("102:scsi0", 1.0, 0.0, "san-b"),
        make_disk("103:scsi0", 1.0, 0.0, "san-c"),
    )
    group = Group(name="g", storages=storages, disks=disks)
    assignment = seed_assignment(group)
    minmax = dataclasses.replace(DEFAULT_OBJECTIVE, spread_metric="minmax")
    l1 = dataclasses.replace(DEFAULT_OBJECTIVE, spread_metric="l1")

    # Only san-a is hot; san-b/san-c already sit at the target.
    one_problem_loads = {"101:scsi0": 5.0, "102:scsi0": 3.0, "103:scsi0": 3.0}
    # san-a is equally hot, but san-b/san-c are now nearly as bad too.
    two_problem_loads = {"101:scsi0": 5.0, "102:scsi0": 2.9, "103:scsi0": 2.9}

    one_minmax = evaluate_assignment(group, assignment, one_problem_loads, minmax, 3.0, 0, 0)
    two_minmax = evaluate_assignment(group, assignment, two_problem_loads, minmax, 3.0, 0, 0)
    one_l1 = evaluate_assignment(group, assignment, one_problem_loads, l1, 3.0, 0, 0)
    two_l1 = evaluate_assignment(group, assignment, two_problem_loads, l1, 3.0, 0, 0)

    assert one_minmax.imbalance_term == pytest.approx(two_minmax.imbalance_term) == 5.0
    assert one_l1.imbalance_term != pytest.approx(two_l1.imbalance_term)
    assert two_l1.imbalance_term > one_l1.imbalance_term  # l1 correctly sees it got worse


# --------------------------------------------------------------- full heuristic runs


def test_beta_025_reproduces_the_three_move_solution() -> None:
    group = section_14_group()
    loads = section_14_loads()
    result = run_heuristic(group, loads, DEFAULT_OBJECTIVE)

    assert result.assignment == {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-b",
    }
    assert result.breakdown.moves == 3
    assert result.breakdown.imbalance_term == pytest.approx(1.1333, abs=1e-4)
    # Section 5.4's w_v reweights the flat kappa term: VM 101 (l_v=4.0
    # against l_bar=7.4/5=1.48) carries w=2.7027 instead of 1, so the split
    # it incurs here (fragmentation_term 0.5*2.7027=1.3514, not 0.5) raises
    # the total from the pre-w_v 2.533333 to 3.384685 (section 14.3).
    assert result.breakdown.total == pytest.approx(3.384685, abs=1e-5)
    assert not result.breakdown.reserve_statuses["san-a"].violated  # repaired
    assert result.repair_moves == 1  # 102:scsi0 alone repairs san-a


def test_beta_050_reproduces_the_two_move_solution() -> None:
    group = section_14_group()
    loads = section_14_loads()
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, beta_move_count=0.50)
    result = run_heuristic(group, loads, objective)

    assert result.assignment == {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-c",  # stays -- the third move is not worth it at beta=0.50
    }
    assert result.breakdown.moves == 2
    assert result.breakdown.imbalance_term == pytest.approx(1.5333, abs=1e-4)
    # This plan also splits VM 101 (scsi0 on san-a, scsi1 on san-b, section
    # 14.3), so it carries the same w_101=2.7027-weighted fragmentation_term
    # (0.5*2.7027=1.3514) as the three-move plan above, raising total from
    # the pre-w_v 3.158333 to 4.009685.
    assert result.breakdown.total == pytest.approx(4.009685, abs=1e-5)


def test_beta_knob_crossover_matches_section_14_3_exactly() -> None:
    """The plan's own demonstration: at beta=0.25 the three-move plan beats
    the two-move one; at beta=0.50 the reverse. Evaluate both fixed
    assignments directly (bypassing search) so this test is about the
    objective arithmetic itself, independent of whether the heuristic's
    search finds either optimum."""
    group = section_14_group()
    loads = section_14_loads()
    two_move = {
        "101:scsi0": "san-a",
        "101:scsi1": "san-b",
        "102:scsi0": "san-c",
        "103:scsi0": "san-b",
        "104:scsi0": "san-b",
        "105:scsi0": "san-c",
    }
    three_move = {**two_move, "105:scsi0": "san-b"}
    u_star = 7.4 / 3

    for beta, three_move_wins in ((0.25, True), (0.50, False)):
        objective = dataclasses.replace(DEFAULT_OBJECTIVE, beta_move_count=beta)
        two = evaluate_assignment(group, two_move, loads, objective, u_star, 0, 0)
        three = evaluate_assignment(group, three_move, loads, objective, u_star, 0, 0)
        assert (three.total < two.total) is three_move_wins


def test_heuristic_iterations_bounds_the_descend_search() -> None:
    """``heuristic_iterations`` caps descend's own loop: capped at 1, only
    the single best-improving move after repair is applied, not the full
    local optimum -- a real, bounded-computation guarantee worth its own
    test, not just an implementation detail.

    Under the per-VM footprint (section 5.3.3) san-a's only repair is `101:scsi1`
    (its leaving drops VM 101's footprint from 3.0 to 2.0 TiB and frees a TiB, a
    2.5 TiB shortfall repaired in one move; moving `102:scsi0` would leave the footprint
    at 3.0). Descend, capped at one step, then makes the single most valuable move,
    `102:scsi0` to san-b: two net moves from the original. Uncapped, the same
    run keeps going and ends on the three-move local optimum."""
    group = section_14_group()
    loads = section_14_loads()
    result = run_heuristic(group, loads, DEFAULT_OBJECTIVE, heuristic_iterations=1)
    assert result.repair_moves == 1
    assert result.assignment["101:scsi1"] == "san-c"
    assert result.breakdown.moves == 2
    uncapped = run_heuristic(group, loads, DEFAULT_OBJECTIVE)
    assert uncapped.breakdown.moves == 3


def test_reserve_violation_is_repaired_even_with_beta_high_enough_to_forbid_balance_moves() -> None:
    """Safety first: even a beta so high that no balance-only move is ever
    worth it must still see the repair-phase move that fixes (C5)."""
    group = section_14_group()
    loads = section_14_loads()
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, beta_move_count=100.0)
    result = run_heuristic(group, loads, objective)
    assert not result.breakdown.reserve_statuses["san-a"].violated
    assert result.repair_moves >= 1


def test_repair_does_not_oscillate_when_no_target_can_fully_absorb_the_violation() -> None:
    """A 3 TiB disk on an 8 TiB, reserve_factor=2.0 storage cannot be fully
    repaired by moving it anywhere: landing alone on either storage still
    needs 2x its own size reserved, which alone exceeds 8 TiB once you add
    the 3 TiB itself. An earlier version of `_repair` judged a candidate
    move only by whether the *source*'s shortfall fell, which it always
    does when bytes leave it -- so it moved the disk to fix the source,
    then on the next iteration moved it right back to fix the (now
    violating) target, forever alternating without ever reducing the
    group's total shortfall. The fix requires the group-wide total to
    strictly decrease, which this fixture cannot fully reach (best
    possible is 3 TiB -> 1 TiB, not 0) but must still not oscillate."""
    disks = (
        make_disk("101:scsi0", 3.0, 3.0, "san-a"),
        make_disk("102:scsi0", 2.0, 0.0, "san-a", pinned="locked: backup"),
    )
    storages = (make_storage("san-a"), make_storage("san-b"))
    group = Group(name="g", storages=storages, disks=disks)

    assignment, repairs = _repair(group, seed_assignment(group))

    assert repairs == 1  # not 2 -- no back-and-forth
    assert assignment == {"101:scsi0": "san-b", "102:scsi0": "san-a"}

    # Residual shortfall (1 TiB on san-b) is real and expected -- this
    # fixture cannot be fully repaired, only improved from 3 TiB to 1 TiB.
    def storage_of(d: Disk) -> str:
        return assignment[d.key]

    san_b = next(s for s in storages if s.id == "san-b")
    status = compute_reserve_status(san_b, disks, storage_of=storage_of)
    assert status.shortfall_bytes == round(1.0 * TIB)


# ------------------------------------------------------------- storage cooldowns


def test_descend_blocks_new_arrivals_onto_a_cooldown_storage() -> None:
    """Section 6: "a storage involved in a migration within
    `cooldown_per_storage` accepts no new incoming moves." Structural, not
    an exact-assignment check, so it holds regardless of exactly which
    alternative the search settles on."""
    group = section_14_group()
    loads = section_14_loads()
    original_storage = {key: storage for key, _s, _l, storage in _SECTION_14_DISKS}

    result = run_heuristic(
        group,
        loads,
        DEFAULT_OBJECTIVE,
        cooldown_storages=frozenset({"san-b"}),
    )

    for disk_key, target in result.assignment.items():
        if target == "san-b":
            assert original_storage[disk_key] == "san-b"  # never a *new* arrival
    # The cooldown had a real effect: the baseline's own san-b arrival
    # (see test_beta_025_reproduces_the_three_move_solution) is blocked.
    assert result.assignment["101:scsi1"] != "san-b"


def test_descend_still_allows_a_disk_to_move_away_from_a_cooldown_storage() -> None:
    """Cooldown blocks incoming moves, never outgoing ones -- structural,
    like ``test_descend_blocks_new_arrivals_onto_a_cooldown_storage``
    above, rather than an exact-assignment check: section 5.4's w_v
    reweighting (VM 101's fragmentation now costs 2.7027x a flat VM's, see
    ``test_beta_025_reproduces_the_three_move_solution``) can steer
    descend's local search through an intermediate swap that would
    otherwise use san-a as a target, so blocking san-a as a destination can
    legitimately land on a *different* three-move local optimum than the
    unconstrained search finds -- the invariant that matters is that
    nothing new ever arrives there, and that a disk already there remains
    free to leave."""
    group = section_14_group()
    loads = section_14_loads()
    original_storage = {key: storage for key, _s, _l, storage in _SECTION_14_DISKS}

    result = run_heuristic(
        group,
        loads,
        DEFAULT_OBJECTIVE,
        cooldown_storages=frozenset({"san-a"}),
    )

    for disk_key, target in result.assignment.items():
        if target == "san-a":
            assert original_storage[disk_key] == "san-a"  # never a *new* arrival
    # The cooldown had a real effect: at least one disk originally on san-a
    # still leaves it (cooldown only blocks arrivals, not departures).
    assert any(
        result.assignment[key] != "san-a"
        for key, storage in original_storage.items()
        if storage == "san-a"
    )


def test_run_heuristic_repair_ignores_storage_cooldown() -> None:
    """A repair move fixing a live (C5) violation must still happen even
    when its only viable target is in `cooldown_storages` -- section 13's
    reserve-override principle applies to the storage cooldown exactly as
    it already does to `gates.py`'s drift/imbalance gates and
    `payback.py`'s economic test (see `_repair()`'s own docstring)."""
    disks = (
        make_disk("101:scsi0", 3.0, 3.0, "san-a"),
        make_disk("102:scsi0", 2.0, 0.0, "san-a", pinned="locked: backup"),
    )
    storages = (make_storage("san-a"), make_storage("san-b", capacity_tib=16.0))
    group = Group(name="g", storages=storages, disks=disks)
    loads = {"101:scsi0": 3.0, "102:scsi0": 0.0}

    result = run_heuristic(
        group,
        loads,
        DEFAULT_OBJECTIVE,
        cooldown_storages=frozenset({"san-b"}),
    )

    assert result.assignment["101:scsi0"] == "san-b"  # repaired despite the cooldown
    assert not result.breakdown.reserve_statuses["san-a"].violated


# ------------------------------------------------------------- excluded storages


def _exclude(group: Group, *ids: str) -> Group:
    storages = tuple(
        dataclasses.replace(s, excluded=True) if s.id in ids else s for s in group.storages
    )
    return dataclasses.replace(group, storages=storages)


def test_descend_never_sends_a_disk_to_an_excluded_storage() -> None:
    """exclude.storages: no single move, swap or VM relocation lands on san-b, unlike the
    unconstrained search whose optimum uses it (see the cooldown test above)."""
    group = _exclude(section_14_group(), "san-b")
    original_storage = {key: storage for key, _s, _l, storage in _SECTION_14_DISKS}

    result = run_heuristic(group, section_14_loads(), DEFAULT_OBJECTIVE)

    for disk_key, target in result.assignment.items():
        if target == "san-b":
            assert original_storage[disk_key] == "san-b"
    assert result.assignment["101:scsi1"] != "san-b"


def test_repair_never_targets_an_excluded_storage() -> None:
    """Unlike a cooldown, nothing exempts a repair: san-b is the only target that would fix
    san-a's violation, and it stays untouched."""
    disks = (
        make_disk("101:scsi0", 3.0, 3.0, "san-a"),
        make_disk("102:scsi0", 2.0, 0.0, "san-a", pinned="locked: backup"),
    )
    storages = (make_storage("san-a"), make_storage("san-b", capacity_tib=16.0))
    loads = {"101:scsi0": 3.0, "102:scsi0": 0.0}

    open_result = run_heuristic(
        Group(name="g", storages=storages, disks=disks), loads, DEFAULT_OBJECTIVE
    )
    assert open_result.assignment["101:scsi0"] == "san-b"  # the repair exists...

    group = _exclude(Group(name="g", storages=storages, disks=disks), "san-b")
    result = run_heuristic(group, loads, DEFAULT_OBJECTIVE)
    assert result.assignment == {"101:scsi0": "san-a", "102:scsi0": "san-a"}  # ...and is refused


# ------------------------------------------------------------------- pinned disks


def test_pinned_disk_never_moves_even_when_it_would_improve_the_objective() -> None:
    disks = (
        make_disk("101:scsi0", 2.0, 3.0, "san-a", pinned="locked: backup"),
        make_disk("102:scsi0", 0.5, 0.1, "san-b"),
    )
    storages = (make_storage("san-a"), make_storage("san-b"))
    group = Group(name="g", storages=storages, disks=disks)
    loads = {"101:scsi0": 3.0, "102:scsi0": 0.1}

    result = run_heuristic(group, loads, DEFAULT_OBJECTIVE)

    assert result.assignment["101:scsi0"] == "san-a"  # never touched despite being all the load
    assert result.repair_moves == 0


def test_pinned_disks_count_toward_fragmentation_by_default() -> None:
    """(C3): affinity_counts_pinned_disks=True (default) ranges over all of
    `D`, so a VM really split across two storages is counted as fragmented
    even when the disk holding it there cannot move. Setting it False
    ranges over `D^mov` and makes that spread invisible."""
    disks = (
        make_disk("101:scsi0", 1.0, 1.0, "san-a", pinned="locked: backup"),
        make_disk("101:scsi1", 1.0, 1.0, "san-b"),
    )
    storages = (make_storage("san-a"), make_storage("san-b"))
    group = Group(name="g", storages=storages, disks=disks)
    assignment = seed_assignment(group)
    loads = {"101:scsi0": 1.0, "101:scsi1": 1.0}

    default = evaluate_assignment(group, assignment, loads, DEFAULT_OBJECTIVE, 1.0, 0.0)
    assert default.fragmentation_term == pytest.approx(0.50)  # both disks count -> 2 storages

    movable_only = dataclasses.replace(DEFAULT_OBJECTIVE, affinity_counts_pinned_disks=False)
    excluded = evaluate_assignment(group, assignment, loads, movable_only, 1.0, 0.0)
    assert excluded.fragmentation_term == 0.0  # 101:scsi1 alone in D^mov -> 1 storage


def test_a_pinned_disk_anchors_its_movable_sibling_under_the_default() -> None:
    """The reason (C3)'s default is True, in the two shapes the plan's
    section 3.6 works through. A VM with a pinned disk on san-a:

    - one movable disk on san-b: under `affinity_counts_pinned_disks=False`
      the debt is 0 wherever that disk goes, so reuniting the VM is
      *unrewarded*; under the default it is 1 -> 0.
    - two movable disks on san-b: under False, moving one to san-a to
      rejoin the pinned disk raises the debt 0 -> 1 -- the tool *charges*
      kappa for a step towards reassembling the VM; under the default that
      step is neutral and moving both is a gain.

    Found replaying a real bundle (VM 717219, whose two pinned disks shared
    a storage its movable efidisk0 was then sent away from)."""
    storages = (make_storage("san-a"), make_storage("san-b"))
    movable_only = dataclasses.replace(DEFAULT_OBJECTIVE, affinity_counts_pinned_disks=False)

    def debt_of(group: Group) -> Callable[[ObjectiveConfig, dict[str, str]], float]:
        loads = {d.key: 0.0 for d in group.disks}

        def debt(objective: ObjectiveConfig, assignment: dict[str, str]) -> float:
            breakdown = evaluate_assignment(group, assignment, loads, objective, 0.0, 0.0)
            return breakdown.affinity_debt

        return debt

    # One movable disk.
    one = Group(
        name="g",
        storages=storages,
        disks=(
            make_disk("101:scsi0", 1.0, 0.0, "san-a", pinned="snapshots present (2)"),
            make_disk("101:scsi1", 1.0, 0.0, "san-b"),
        ),
    )
    debt = debt_of(one)
    split = seed_assignment(one)
    reunited = dict(split) | {"101:scsi1": "san-a"}
    assert debt(DEFAULT_OBJECTIVE, split) == pytest.approx(1.0)
    assert debt(DEFAULT_OBJECTIVE, reunited) == pytest.approx(0.0)
    assert debt(movable_only, split) == pytest.approx(0.0)  # unrewarded ...
    assert debt(movable_only, reunited) == pytest.approx(0.0)  # ... either way

    # Two movable disks.
    two = Group(
        name="g",
        storages=storages,
        disks=(
            make_disk("101:scsi0", 1.0, 0.0, "san-a", pinned="snapshots present (2)"),
            make_disk("101:scsi1", 1.0, 0.0, "san-b"),
            make_disk("101:scsi2", 1.0, 0.0, "san-b"),
        ),
    )
    debt = debt_of(two)
    start = seed_assignment(two)
    half = dict(start) | {"101:scsi1": "san-a"}
    whole = dict(half) | {"101:scsi2": "san-a"}
    assert debt(movable_only, start) == pytest.approx(0.0)
    assert debt(movable_only, half) == pytest.approx(1.0)  # charged for rejoining
    assert debt(DEFAULT_OBJECTIVE, start) == pytest.approx(1.0)
    assert debt(DEFAULT_OBJECTIVE, half) == pytest.approx(1.0)  # neutral
    assert debt(DEFAULT_OBJECTIVE, whole) == pytest.approx(0.0)  # gain


# -------------------------------------------------------------------------- swaps


def test_descend_uses_a_swap_when_no_single_move_is_feasible() -> None:
    """Section 5.5: "when both storages are near their capacity limit, no
    single move is feasible, and only an exchange of two disks can improve
    the balance." Both storages here have exactly 0.5 TiB of headroom --
    too little for any of the four 1.0 TiB disks to move alone -- so the
    only way to reach a better balance is to swap one disk from each."""
    a1 = make_disk("201:scsi0", 1.0, 1.0, "san-a")
    a2 = make_disk("202:scsi0", 1.0, 1.0, "san-a")
    b1 = make_disk("203:scsi0", 1.0, 3.0, "san-b")
    b2 = make_disk("204:scsi0", 1.0, 3.0, "san-b")
    # reserve_factor=0 isolates pure capacity-fit reasoning from (C5)'s
    # snapshot-reserve overhead, which is not what this test is about.
    storages = (
        dataclasses.replace(make_storage("san-a", capacity_tib=2.5), reserve_factor=0.0),
        dataclasses.replace(make_storage("san-b", capacity_tib=2.5), reserve_factor=0.0),
    )
    group = Group(name="g", storages=storages, disks=(a1, a2, b1, b2))
    loads = {"201:scsi0": 1.0, "202:scsi0": 1.0, "203:scsi0": 3.0, "204:scsi0": 3.0}

    initial = seed_assignment(group)
    before = evaluate_assignment(group, initial, loads, DEFAULT_OBJECTIVE, 4.0, 0, 0)
    assert before.imbalance_term == pytest.approx(4.0)  # |2.0-4.0| + |6.0-4.0|

    result = run_heuristic(group, loads, DEFAULT_OBJECTIVE)

    assert result.breakdown.imbalance_term == pytest.approx(0.0, abs=1e-9)  # perfectly balanced
    assert result.breakdown.moves == 2  # exactly one disk from each side, swapped
    assert result.assignment["201:scsi0"] != result.assignment["202:scsi0"]
    assert result.assignment["203:scsi0"] != result.assignment["204:scsi0"]


def test_lazy_swaps_still_find_the_swap_when_no_single_move_is_feasible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A large group tries swaps only when nothing cheaper improves -- which
    is exactly the case section 5.5 keeps swaps for, so the swap is still
    found. The limit is forced to 0 to put this 4-disk group on that path."""
    from proxmox_storage_drs import heuristic

    monkeypatch.setattr(heuristic, "EAGER_SWAP_PAIR_LIMIT", 0)
    test_descend_uses_a_swap_when_no_single_move_is_feasible()


@pytest.mark.parametrize(("limit", "swaps_scored"), [(5_000, True), (0, False)])
def test_lazy_swaps_skip_the_swap_tier_while_a_single_move_improves(
    monkeypatch: pytest.MonkeyPatch, limit: int, swaps_scored: bool
) -> None:
    """Section 14's group has one improving single move in its first step.
    Under the eager limit the step scores swaps as well; past the limit it
    applies the single move without generating a single swap candidate."""
    from proxmox_storage_drs import heuristic

    monkeypatch.setattr(heuristic, "EAGER_SWAP_PAIR_LIMIT", limit)
    real_swaps = heuristic._swap_trials
    generated: list[int] = []

    def counting_swaps(*args: object, **kwargs: object) -> object:
        for trial in real_swaps(*args, **kwargs):  # type: ignore[arg-type]
            generated.append(1)
            yield trial

    monkeypatch.setattr(heuristic, "_swap_trials", counting_swaps)
    run_heuristic(section_14_group(), section_14_loads(), DEFAULT_OBJECTIVE, heuristic_iterations=1)
    assert bool(generated) is swaps_scored


def test_descend_relocates_a_whole_multi_disk_vm_neither_single_moves_nor_swaps_can_reach() -> None:
    """Confirmed live against a real, heavily-imbalanced production
    cluster (REVIEW.md-style finding, found by dogfooding rather than
    review): a multi-disk VM entirely on one overloaded storage, with
    enough other, *pinned* (immovable) load on that same storage that no
    *single* one of the VM's own disks is worth moving alone once
    `kappa_vm_affinity`'s fragmentation penalty is paid for the resulting
    split -- but relocating every one of the VM's disks *together* is a
    clear win (no fragmentation, and the combined load shift easily clears
    both moves' `beta_move_count` cost). Hand-verified: moving `200:scsi0`
    alone raises the objective by +0.43 (rejected); moving both of
    200's disks together lowers it by -0.14 (the only improving move that
    exists at all, before this candidate: `_descend()` found none)."""
    pinned = make_disk("300:scsi0", 1.0, 0.89, "san-a", pinned="locked: test")
    vm_a = make_disk("200:scsi0", 1.0, 0.185, "san-a")
    vm_b = make_disk("200:scsi1", 1.0, 0.185, "san-a")
    idle = make_disk("400:scsi0", 1.0, 0.0, "san-b")
    storages = (make_storage("san-a", capacity_tib=10.0), make_storage("san-b", capacity_tib=10.0))
    group = Group(name="g", storages=storages, disks=(pinned, vm_a, vm_b, idle))
    loads = {"300:scsi0": 0.89, "200:scsi0": 0.185, "200:scsi1": 0.185, "400:scsi0": 0.0}

    initial = seed_assignment(group)
    before = evaluate_assignment(group, initial, loads, DEFAULT_OBJECTIVE, 0.63, 0, 0)
    assert before.imbalance_term == pytest.approx(1.26, abs=1e-6)

    # A single one of 200's disks moved alone: fragmentation makes it a
    # net loss, exactly as it was on the real cluster before this fix.
    one_moved = dict(initial)
    one_moved["200:scsi0"] = "san-b"
    one_moved_total = evaluate_assignment(group, one_moved, loads, DEFAULT_OBJECTIVE, 0.63, 0).total
    before_total = before.total
    assert one_moved_total > before_total  # worse, not better

    result = run_heuristic(group, loads, DEFAULT_OBJECTIVE)

    assert result.assignment["200:scsi0"] == "san-b"
    assert result.assignment["200:scsi1"] == "san-b"
    assert result.assignment["300:scsi0"] == "san-a"  # pinned, untouched
    assert result.breakdown.moves == 2
    assert result.breakdown.fragmentation_term == pytest.approx(0.0)  # never split
    assert result.breakdown.total < before_total  # the whole run improved


# ------------------------------------------------ best_single_disk_alternative


def test_best_single_disk_alternative_picks_the_lowest_total_candidate() -> None:
    """``explain``'s "why didn't anything move?" answer, found needed the
    same way as the whole-VM-co-relocation fix above: a real cluster where
    a 2-disk VM sitting entirely on the busier storage is the only lever,
    and moving its *smaller* disk alone gets closest to the balance a
    bigger move (or the VM's other disk) would overshoot or fragment its
    way out of. Hand-verified: baseline l1 spread is 0.5 (0.25 + 0.25 from
    u* = 0.75); moving `2:scsi1` (load 0.1) alone leaves s1=0.6/s2=0.9, l1
    0.3, plus 0.25 (one move) + 0.05 (1 TiB) + a fragmentation_term of
    0.6667 (VM 2's l_v=1.0 against l_bar=1.5/2=0.75 gives w_2=1.3333,
    section 5.4, so the split costs kappa*w_2 = 0.5*1.3333, not the flat
    0.5) = 1.2667 total -- worse than doing nothing (0.5), but the
    least-worse of the three single-disk moves available (moving `1:scsi0`
    gives 1.8; moving `2:scsi0` gives 2.1)."""
    vm1 = make_disk("1:scsi0", 1.0, 0.5, "s1")
    vm2_big = make_disk("2:scsi0", 1.0, 0.9, "s2")
    vm2_small = make_disk("2:scsi1", 1.0, 0.1, "s2")
    storages = (make_storage("s1"), make_storage("s2"))
    group = Group(name="g", storages=storages, disks=(vm1, vm2_big, vm2_small))
    loads = {"1:scsi0": 0.5, "2:scsi0": 0.9, "2:scsi1": 0.1}
    u_star = group_average_utilization(group, loads)
    baseline = evaluate_assignment(
        group, seed_assignment(group), loads, DEFAULT_OBJECTIVE, u_star, 0
    )
    assert baseline.total == pytest.approx(0.5)

    candidate = best_single_disk_alternative(group, loads, DEFAULT_OBJECTIVE, u_star, 0, baseline)

    assert candidate is not None
    assert candidate.disk_key == "2:scsi1"
    assert candidate.vmid == 2
    assert candidate.device == "scsi1"
    assert candidate.from_storage == "s2"
    assert candidate.to_storage == "s1"
    assert candidate.baseline is baseline
    assert candidate.breakdown.vm_weights[2] == pytest.approx(4 / 3)
    assert candidate.breakdown.total == pytest.approx(1.266667, abs=1e-5)
    assert candidate.worse_by == pytest.approx(0.766667, abs=1e-5)


def test_best_single_disk_alternative_returns_none_with_only_one_storage() -> None:
    disk = make_disk("1:scsi0", 1.0, 0.5, "s1")
    group = Group(name="g", storages=(make_storage("s1"),), disks=(disk,))
    loads = {"1:scsi0": 0.5}
    baseline = evaluate_assignment(group, seed_assignment(group), loads, DEFAULT_OBJECTIVE, 0.5, 0)

    assert best_single_disk_alternative(group, loads, DEFAULT_OBJECTIVE, 0.5, 0, baseline) is None


def test_best_single_disk_alternative_returns_none_when_every_disk_is_pinned() -> None:
    disk = make_disk("1:scsi0", 1.0, 0.5, "s1", pinned="locked: test")
    storages = (make_storage("s1"), make_storage("s2"))
    group = Group(name="g", storages=storages, disks=(disk,))
    loads = {"1:scsi0": 0.5}
    baseline = evaluate_assignment(group, seed_assignment(group), loads, DEFAULT_OBJECTIVE, 0.25, 0)

    assert best_single_disk_alternative(group, loads, DEFAULT_OBJECTIVE, 0, 0.25, baseline) is None


# --------------------------------------------- large-VM split term (section 5.3.3)


def _large_vm_group(split_bytes: int | None) -> Group:
    def storage(id_: str) -> Storage:
        return dataclasses.replace(make_storage(id_, capacity_tib=40.0))

    disks = tuple(make_disk(f"701:scsi{i}", 2.0, 0.0, "san-a") for i in range(3))
    return Group(
        name="g",
        storages=(storage("san-a"), storage("san-b")),
        disks=disks,
        split_vm_footprint_bytes=split_bytes,
    )


def test_split_excess_term_charges_mu_per_tib_of_peak_beyond_the_cap() -> None:
    """Three 2 TiB disks of one VM on one storage: peak 6 TiB, cap 2 TiB, excess 4 TiB."""
    group = _large_vm_group(2 * TIB)
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, mu_vm_split_per_tib=1.5)
    breakdown = evaluate_assignment(group, seed_assignment(group), {}, objective, 0.0, 0.0)
    assert breakdown.split_excess_bytes == {701: 4 * TIB}
    assert breakdown.split_peak_bytes == {701: 6 * TIB}
    assert breakdown.split_caps_bytes == {701: 2 * TIB}
    assert breakdown.split_excess_term == pytest.approx(1.5 * 4.0)
    assert raw_split_excess_tib(breakdown) == pytest.approx(4.0)
    assert breakdown.total >= breakdown.split_excess_term
    # Spreading one disk off lowers the peak to 4 TiB: excess 2.
    moved = dict(seed_assignment(group), **{"701:scsi2": "san-b"})
    after = evaluate_assignment(group, moved, {}, objective, 0.0, 0.0)
    assert after.split_excess_bytes == {701: 2 * TIB}


def test_split_term_is_peak_not_a_sum_over_storages() -> None:
    """6 TiB over two storages as 4 + 2 and as 2 + 4 are equally good; 6 + 0 is worse."""
    group = _large_vm_group(2 * TIB)
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, mu_vm_split_per_tib=1.0)
    even = dict(seed_assignment(group), **{"701:scsi2": "san-b"})
    assert evaluate_assignment(group, even, {}, objective, 0.0, 0.0).split_excess_term == 2.0


@pytest.mark.parametrize(
    ("split_bytes", "mu"), [(None, 1.0), (2 * TIB, 0.0)], ids=["rule-off", "mu-zero"]
)
def test_split_term_is_absent_when_the_rule_is_off(split_bytes: int | None, mu: float) -> None:
    group = _large_vm_group(split_bytes)
    objective = dataclasses.replace(DEFAULT_OBJECTIVE, mu_vm_split_per_tib=mu)
    assert active_split_caps(group, objective) == {}
    breakdown = evaluate_assignment(group, seed_assignment(group), {}, objective, 0.0, 0.0)
    assert breakdown.split_excess_term == 0.0
    assert breakdown.split_excess_bytes == {}


def test_a_vm_no_larger_than_the_cap_is_never_in_v_split() -> None:
    group = _large_vm_group(6 * TIB)  # total 6 TiB is not above 6 TiB
    assert active_split_caps(group, DEFAULT_OBJECTIVE) == {}


def test_a_disk_larger_than_the_cap_raises_its_vms_cap_to_its_own_size() -> None:
    group = dataclasses.replace(
        _large_vm_group(2 * TIB),
        disks=(
            make_disk("701:scsi0", 5.0, 0.0, "san-a"),
            make_disk("701:scsi1", 1.0, 0.0, "san-a"),
        ),
    )
    assert active_split_caps(group, DEFAULT_OBJECTIVE) == {701: 5 * TIB}


def test_a_large_vms_affinity_weight_is_one_whatever_its_io() -> None:
    group = _large_vm_group(2 * TIB)
    loads = {"701:scsi0": 9.0, "701:scsi1": 0.0, "701:scsi2": 0.0}
    busy = Group(
        name="g",
        storages=group.storages,
        disks=group.disks + (make_disk("702:scsi0", 0.5, 0.1, "san-b"),),
        split_vm_footprint_bytes=2 * TIB,
    )
    loads["702:scsi0"] = 0.1
    assert compute_vm_weights(busy, loads, [701, 702])[701] > 1.0
    assert compute_vm_weights(busy, loads, [701, 702], split_vmids=[701])[701] == 1.0


def test_mu_zero_restores_the_io_weight_of_a_large_vm() -> None:
    """REVIEW.md AO-04: `mu = 0` empties V^split for the weights too (plan 5.3.3)."""
    group = _large_vm_group(2 * TIB)
    busy = Group(
        name="g",
        storages=group.storages,
        disks=group.disks + (make_disk("702:scsi0", 0.5, 0.1, "san-b"),),
        split_vm_footprint_bytes=2 * TIB,
    )
    loads = {"701:scsi0": 9.0, "701:scsi1": 0.0, "701:scsi2": 0.0, "702:scsi0": 0.1}
    off = dataclasses.replace(DEFAULT_OBJECTIVE, mu_vm_split_per_tib=0.0)
    on = dataclasses.replace(DEFAULT_OBJECTIVE, mu_vm_split_per_tib=1.0)
    assert (
        evaluate_assignment(busy, seed_assignment(busy), loads, off, 1.0, 0.0).vm_weights[701] > 1
    )
    assert (
        evaluate_assignment(busy, seed_assignment(busy), loads, on, 1.0, 0.0).vm_weights[701] == 1
    )
