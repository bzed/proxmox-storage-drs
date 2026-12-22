# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Migration cost and the payback test. See proxmox_storage_drs/payback.py.

Cross-checked against IMPLEMENTATION_PLAN.md section 14.5's worked
example exactly: the two-move plan's per-move durations/costs, the
accepted ratio (~8640 at the 365d default horizon, with the delta*F term in
absolute TiB and the kappa*A term folded in per sections 5.3 (C7) and 5.4/7.2), and the
separate failed-payback example (a 4 TiB archive disk, ratio 7.5, rejected).
"""

from __future__ import annotations

import dataclasses

import pytest

from proxmox_storage_drs.config import MigrationConfig
from proxmox_storage_drs.durations import compute_wipe_duration_seconds
from proxmox_storage_drs.payback import (
    compute_benefit_load_seconds,
    compute_move_cost,
    evaluate_plan_payback,
    executed_assignment,
    repair_markers,
)
from proxmox_storage_drs.schedule import ScheduledMove
from proxmox_storage_drs.topology import Disk, Group, Storage

TIB = 1 << 40
MIB = 1 << 20

# Section 14.5: bwlimit=200 MiB/s, w_src=w_dst=1.0, saferemove off
# everywhere so duration_wipe_d=0 -- the fixture states this explicitly
# rather than leaving it to be inferred (the plan's own note on why).
SECTION_14_5_MIGRATION = MigrationConfig(
    bwlimit_bytes_per_sec=200 * MIB,
    source_load_weight=1.0,
    target_load_weight=1.0,
    payback_horizon_seconds=31_536_000.0,  # 365d, section 12's default
    payback_ratio=10.0,
    max_single_move_duration_seconds=21600.0,  # 6h
    account_saferemove_wipe=True,  # the default; irrelevant since saferemove is off below
    wipe_load_weight=1.0,
)


def no_saferemove_storage(id_: str) -> Storage:
    return Storage(
        id=id_,
        capability_weight=1.0,
        reserve_factor=2.0,
        capacity_bytes=8 * TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=False,
        saferemove_throughput_bytes_per_sec=None,
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )


def move(disk_key: str, from_storage: str, to_storage: str, size_tib: float) -> ScheduledMove:
    vmid, device = disk_key.split(":")
    return ScheduledMove(
        disk_key=disk_key,
        vmid=int(vmid),
        device=device,
        from_storage=from_storage,
        to_storage=to_storage,
        size_bytes=round(size_tib * TIB),
        imbalance_reduction=0.0,
        resolves_reserve_violation=False,
    )


# ------------------------------------------------------------------- section 14.5


def test_section_14_5_move_durations_and_costs_match_exactly() -> None:
    san_a = no_saferemove_storage("san-a")

    m1 = move("102:scsi0", "san-a", "san-c", 1.5)
    cost1 = compute_move_cost(m1, san_a, SECTION_14_5_MIGRATION)
    assert cost1.duration_mirror_seconds == pytest.approx(7864.32, abs=0.01)
    assert cost1.duration_wipe_seconds == 0.0
    assert cost1.cost_load_seconds == pytest.approx(15728.64, abs=0.01)

    m2 = move("101:scsi1", "san-a", "san-b", 1.0)
    cost2 = compute_move_cost(m2, san_a, SECTION_14_5_MIGRATION)
    assert cost2.duration_mirror_seconds == pytest.approx(5242.88, abs=0.01)
    assert cost2.cost_load_seconds == pytest.approx(10485.76, abs=0.01)

    total_cost = cost1.cost_load_seconds + cost2.cost_load_seconds
    assert total_cost == pytest.approx(26214.4, abs=0.1)  # plan: "26 214 load*s"


def test_section_14_5_two_move_plan_is_accepted_at_ratio_8640() -> None:
    """Reworked by section 5.4/7.2's affinity-payback fix: the plan splits
    VM 101 (both disks on san-a before, scsi1 moves to san-b), so
    ``kappa*(A_before - A_after)`` -- A_before=0 (together), A_after=w_101
    (one extra storage), w_101=max(1, 4.0/(7.4/5))=2.7027 -- now enters the
    benefit as a negative term the split must pay for out of its alpha
    gain. ``F`` is in absolute TiB (section 5.3 (C7), 14/3 before and 2/3
    after), which gives the ratio ~8640 that fc-tier1.expected.json records
    and that the manual shows."""
    san_a = no_saferemove_storage("san-a")
    moves = [
        move("102:scsi0", "san-a", "san-c", 1.5),
        move("101:scsi1", "san-a", "san-b", 1.0),
    ]
    costs = [compute_move_cost(m, san_a, SECTION_14_5_MIGRATION) for m in moves]

    # Section 14.2/14.3's exact E_before/E_after and F_before/F_after for
    # the two-move plan, at the defaults alpha_spread=1.0,
    # delta_capacity_spread=0.5, and the 365d horizon (section 12/7.2).
    benefit = compute_benefit_load_seconds(
        1.0,
        8.066667,
        1.533333,
        0.5,
        4.666667,
        0.666667,
        31_536_000.0,
        kappa_vm_affinity=0.5,
        affinity_debt_before=0.0,
        affinity_debt_after=20 / 7.4,  # w_101 = 4.0 / (7.4/5), section 14.3
    )
    assert benefit == pytest.approx(226490984.0, rel=1e-6)  # plan: "~2.26e8"

    result = evaluate_plan_payback(
        costs, benefit, SECTION_14_5_MIGRATION.payback_ratio, 0, 0, cleared_storage_ids=frozenset()
    )

    assert result.total_cost_load_seconds == pytest.approx(26214.4, abs=0.1)
    assert result.ratio == pytest.approx(8640.0, abs=1.0)
    assert result.aggregate_ok
    assert result.accepted
    assert result.rejected_moves == ()


def test_section_14_5_archive_disk_fails_payback_at_ratio_7_5() -> None:
    """The plan's own counter-example: a 4 TiB disk whose relocation
    improves E by only 0.01 and leaves the data spread essentially
    unchanged (delta*F contributes ~0)."""
    san_x = no_saferemove_storage("san-x")
    archive_move = move("106:scsi0", "san-x", "san-y", 4.0)
    cost = compute_move_cost(archive_move, san_x, SECTION_14_5_MIGRATION)

    assert cost.duration_mirror_seconds == pytest.approx(20971.52, abs=0.01)
    assert cost.cost_load_seconds == pytest.approx(41943.04, abs=0.01)

    # plan states the improvement directly: alpha*0.01, delta*0 (unchanged spread).
    benefit = compute_benefit_load_seconds(1.0, 0.01, 0.0, 0.5, 0.0, 0.0, 31_536_000.0)
    assert benefit == pytest.approx(315360.0)

    result = evaluate_plan_payback(
        [cost], benefit, SECTION_14_5_MIGRATION.payback_ratio, 0, 0, cleared_storage_ids=frozenset()
    )

    assert result.ratio == pytest.approx(7.5, abs=0.05)
    assert not result.aggregate_ok
    assert not result.accepted


# --------------------------------------------------------------------- wipe accounting


def test_saferemove_wipe_is_included_when_enabled() -> None:
    source = Storage(
        id="san-a",
        capability_weight=1.0,
        reserve_factor=2.0,
        capacity_bytes=8 * TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=True,
        saferemove_throughput_bytes_per_sec=10 * MIB,  # PVE's LVM default
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )
    m = move("101:scsi0", "san-a", "san-b", 1.5)
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=200 * MIB,
        source_load_weight=1.0,
        target_load_weight=1.0,
        account_saferemove_wipe=True,
        wipe_load_weight=1.0,
        max_single_move_duration_seconds=999_999_999.0,
    )

    cost = compute_move_cost(m, source, migration)

    # 1.5 TiB / 10 MiB/s -- the plan's own "~44 hours" to *wipe* this disk
    # (the mirror itself is the separate ~2.2h from section 14.5).
    assert cost.duration_wipe_seconds == pytest.approx(1.5 * TIB / (10 * MIB))
    assert cost.duration_wipe_seconds / 3600 == pytest.approx(44.0, abs=0.5)  # plan says "about"
    assert cost.cost_load_seconds == pytest.approx(
        cost.duration_mirror_seconds * 2 + cost.duration_wipe_seconds * 1.0
    )


def test_account_saferemove_wipe_false_disables_the_term_even_if_enabled_on_the_storage() -> None:
    source = Storage(
        id="san-a",
        capability_weight=1.0,
        reserve_factor=2.0,
        capacity_bytes=8 * TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=True,
        saferemove_throughput_bytes_per_sec=10 * MIB,
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )
    m = move("101:scsi0", "san-a", "san-b", 1.5)
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=200 * MIB,
        account_saferemove_wipe=False,
        max_single_move_duration_seconds=999_999_999.0,
    )

    cost = compute_move_cost(m, source, migration)

    assert cost.duration_wipe_seconds == 0.0


def test_saferemove_on_but_throughput_unknown_skips_the_wipe_term() -> None:
    """`saferemove=True` with no known throughput (e.g. never surfaced by
    `GET /storage`) must not crash or invent a duration -- matches
    `verify-storages`'s own "saferemove is off or throughput unknown; no
    wipe-time check" handling of the identical gap."""
    source = Storage(
        id="san-a",
        capability_weight=1.0,
        reserve_factor=2.0,
        capacity_bytes=8 * TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=True,
        saferemove_throughput_bytes_per_sec=None,
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )
    m = move("101:scsi0", "san-a", "san-b", 1.5)
    migration = MigrationConfig(bwlimit_bytes_per_sec=200 * MIB, account_saferemove_wipe=True)

    cost = compute_move_cost(m, source, migration)

    assert cost.duration_wipe_seconds == 0.0


def test_compute_wipe_duration_seconds_returns_none_without_throughput() -> None:
    assert compute_wipe_duration_seconds(1 * TIB, None) is None
    assert compute_wipe_duration_seconds(1 * TIB, 0.0) is None
    assert compute_wipe_duration_seconds(1 * TIB, 10 * MIB) == pytest.approx(1 * TIB / (10 * MIB))


def test_negative_saferemove_throughput_is_a_rate_not_a_negative_duration() -> None:
    """Section 7.1: PVE hands `saferemove_throughput` straight to
    `cstream -t`, where a negative value is a per-syscall ceiling rather
    than a session average -- the sign picks the throttling mode, the
    magnitude is the rate. Both signs must therefore give the same,
    positive duration."""
    assert compute_wipe_duration_seconds(1 * TIB, -(10 * MIB)) == pytest.approx(
        1 * TIB / (10 * MIB)
    )
    assert compute_wipe_duration_seconds(1 * TIB, -(10 * MIB)) == compute_wipe_duration_seconds(
        1 * TIB, 10 * MIB
    )


def test_negative_throughput_cannot_cancel_the_mirror_and_hide_an_overlong_move() -> None:
    """The regression this fixes, at the exact shape that found it: a real
    cluster whose LVM storages carry `saferemove_throughput -1073741824`
    against a `bwlimit_bytes_per_sec` of the same magnitude. Dividing by
    the signed value made `duration_wipe` exactly `-duration_mirror`, so
    `duration_d` was 0 for *every* disk size and section 7.3's
    `max_single_move_duration` rejection could never fire."""
    gib = 1 << 30
    source = Storage(
        id="san-a",
        capability_weight=1.0,
        reserve_factor=2.0,
        capacity_bytes=8 * TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=True,
        saferemove_throughput_bytes_per_sec=-float(gib),
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="lvm",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=gib,
        account_saferemove_wipe=True,
        wipe_load_weight=1.0,
        max_single_move_duration_seconds=21600.0,  # 6h
    )

    cost = compute_move_cost(move("101:scsi0", "san-a", "san-b", 1.0), source, migration)

    # 1 TiB at 1 GiB/s: 1024s to mirror, 1024s to wipe -- both positive.
    assert cost.duration_mirror_seconds == pytest.approx(1024.0)
    assert cost.duration_wipe_seconds == pytest.approx(1024.0)
    assert cost.cost_load_seconds == pytest.approx(3 * 1024.0)  # 2*mirror + 1*wipe

    # And a move that genuinely cannot fit the 6h limit is seen to.
    huge = compute_move_cost(move("101:scsi1", "san-a", "san-b", 100.0), source, migration)
    assert huge.duration_mirror_seconds + huge.duration_wipe_seconds > 21600.0
    assert huge.exceeds_max_duration


# ------------------------------------------------------- the zero-cost branch


def test_an_all_tiny_plan_passes_the_aggregate_test_unconditionally() -> None:
    """Section 7.3, documented rather than guarded: every move below
    `migration.tiny_disk_bytes` costs 0, so `total_cost` is 0,
    `aggregate_ok` reduces to `benefit >= 0` and `ratio` is `+inf`. That is
    the exemption working as specified -- a 528 KiB efidisk0 rejoining its
    VM must not have to out-earn a rule written for multi-terabyte moves.

    Pinned here because the consequence is invisible from the code: for
    such a plan nothing downstream of the section 5.4 objective asks
    whether the moves are worth making, and no objective term has a
    materiality floor either. Adding one is a deliberate non-decision (see
    `payback.py`'s own note and section 7.3); this test exists so it cannot
    become a silent one.
    """
    source = no_saferemove_storage("san-a")
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=200 * MIB,
        payback_ratio=10.0,
        tiny_disk_bytes=64 * MIB,
    )
    tiny = move("101:efidisk0", "san-a", "san-b", 528 / (1 << 30) / 1024)  # 528 KiB
    cost = compute_move_cost(tiny, source, migration)
    assert cost.cost_load_seconds == 0.0

    # A benefit far below anything an operator would call material still passes...
    noise = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=1e-6,
        payback_ratio=10.0,
        current_shortfall_bytes=0,
        final_shortfall_bytes=0,
        cleared_storage_ids=frozenset(),
    )
    assert noise.total_cost_load_seconds == 0.0
    assert noise.ratio == float("inf")
    assert noise.aggregate_ok and noise.accepted

    # ... and so does a benefit of exactly zero.
    nothing = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=0.0,
        payback_ratio=10.0,
        current_shortfall_bytes=0,
        final_shortfall_bytes=0,
        cleared_storage_ids=frozenset(),
    )
    assert nothing.aggregate_ok and nothing.accepted

    # A negative benefit is still refused: the plan made things worse.
    worse = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=-1.0,
        payback_ratio=10.0,
        current_shortfall_bytes=0,
        final_shortfall_bytes=0,
        cleared_storage_ids=frozenset(),
    )
    assert not worse.aggregate_ok and not worse.accepted


# ------------------------------------------------------------------ hard duration rule


def test_move_exceeding_max_single_move_duration_is_flagged_and_rejects_the_plan() -> None:
    source = no_saferemove_storage("san-a")
    m = move("101:scsi0", "san-a", "san-b", 100.0)  # huge disk
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=200 * MIB,
        max_single_move_duration_seconds=3600.0,  # 1h -- this move takes far longer
    )

    cost = compute_move_cost(m, source, migration)
    assert cost.exceeds_max_duration

    # Even a huge, generously-profitable benefit cannot rescue a plan with
    # a hard-rejected move -- "report, never force" (section 8.3's phrase,
    # applied here to section 7.3's own hard per-move rule).
    result = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=1e12,
        payback_ratio=10.0,
        current_shortfall_bytes=0,
        final_shortfall_bytes=0,
        cleared_storage_ids=frozenset(),
    )
    assert result.aggregate_ok  # the aggregate ratio alone would pass
    assert result.rejected_moves == ("101:scsi0",)
    assert not result.accepted


def test_move_cost_duration_seconds_is_mirror_plus_wipe() -> None:
    source = Storage(
        id="san-a",
        capability_weight=1.0,
        reserve_factor=2.0,
        capacity_bytes=8 * TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=True,
        saferemove_throughput_bytes_per_sec=10 * MIB,
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )
    m = move("101:scsi0", "san-a", "san-b", 1.5)
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=200 * MIB,
        account_saferemove_wipe=True,
        max_single_move_duration_seconds=999_999_999.0,
    )
    cost = compute_move_cost(m, source, migration)
    assert cost.duration_seconds == pytest.approx(
        cost.duration_mirror_seconds + cost.duration_wipe_seconds
    )
    assert cost.duration_wipe_seconds > 0  # sanity: the wipe term is actually nonzero here


def test_move_within_max_single_move_duration_is_not_flagged() -> None:
    source = no_saferemove_storage("san-a")
    m = move("101:scsi0", "san-a", "san-b", 0.1)
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=200 * MIB, max_single_move_duration_seconds=21600.0
    )
    cost = compute_move_cost(m, source, migration)
    assert not cost.exceeds_max_duration


# -------------------------------------------------------------------------- edge cases


def test_zero_cost_plan_has_infinite_ratio_and_is_accepted_if_benefit_is_nonnegative() -> None:
    result = evaluate_plan_payback(
        [],
        benefit_load_seconds=0.0,
        payback_ratio=10.0,
        current_shortfall_bytes=0,
        final_shortfall_bytes=0,
        cleared_storage_ids=frozenset(),
    )
    assert result.total_cost_load_seconds == 0.0
    assert result.ratio == float("inf")
    assert result.aggregate_ok  # 0 >= 10*0
    assert result.accepted


def test_repair_outcome_trigger_exempts_a_plan_that_reduces_the_shortfall() -> None:
    """Section 13's "reserve is never traded against balance" applied to
    payback too: section 7.3's outcome trigger -- the plan's *final*
    Sum r_s strictly below its *current* one -- is not optional the way a
    balance-driven move is, so a plan whose shortfall it reduces always
    passes the aggregate ratio test, even with zero benefit and a real
    cost (the common case: moving the only loaded disk between two
    storages relocates the imbalance but does not reduce it). The trigger
    is the plan's OUTCOME (both shortfall sums are the caller's own, not
    derived from any one move's flag) -- see
    ``test_no_shortfall_reduction_gets_no_exemption`` for the converse."""
    source = no_saferemove_storage("san-a")
    reserve_move = move("101:scsi0", "san-a", "san-b", 3.0)
    cost = compute_move_cost(reserve_move, source, SECTION_14_5_MIGRATION)

    result = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=0.0,
        payback_ratio=10.0,
        current_shortfall_bytes=round(1.0 * TIB),
        final_shortfall_bytes=0,
        cleared_storage_ids=frozenset({"san-a"}),
    )

    assert result.total_cost_load_seconds > 0  # a real cost, not a free move
    assert result.repair_exempt
    assert result.aggregate_ok
    assert result.accepted


def test_shortfall_reduction_without_a_cleared_storage_is_not_exempt() -> None:
    """A plan that only trims a shortfall that no plan can clear (real bundle: a 6.84 TiB disk
    needing 22.23 TiB on a 20 TiB storage) gets no exemption and fails on its economics."""
    source = no_saferemove_storage("san-a")
    cost = compute_move_cost(
        move("101:scsi0", "san-a", "san-b", 3.0), source, SECTION_14_5_MIGRATION
    )

    result = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=-1.0,
        payback_ratio=10.0,
        current_shortfall_bytes=round(7.44 * TIB),
        final_shortfall_bytes=round(6.81 * TIB),
        cleared_storage_ids=frozenset(),
    )

    assert result.repair_exempt is False
    assert result.aggregate_ok is False
    assert result.cleared_storage_ids == ()


def test_a_cleared_storage_makes_the_plan_exempt() -> None:
    source = no_saferemove_storage("san-a")
    cost = compute_move_cost(
        move("101:scsi0", "san-a", "san-b", 3.0), source, SECTION_14_5_MIGRATION
    )

    result = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=-1.0,
        payback_ratio=10.0,
        current_shortfall_bytes=round(7.44 * TIB),
        final_shortfall_bytes=round(6.81 * TIB),
        cleared_storage_ids=frozenset({"a"}),
    )

    assert result.repair_exempt is True
    assert result.aggregate_ok is True
    assert result.cleared_storage_ids == ("a",)


def test_no_shortfall_reduction_gets_no_exemption() -> None:
    """The converse of the outcome trigger: a plan whose final shortfall is
    not strictly below its current one (nothing repaired) gets no
    exemption, so a plan with poor economics and no cost-blocking issue
    still correctly fails on its own merits."""
    source = no_saferemove_storage("san-a")
    m = move("101:scsi0", "san-a", "san-b", 3.0)
    cost = compute_move_cost(m, source, SECTION_14_5_MIGRATION)

    result = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=0.0,
        payback_ratio=10.0,
        current_shortfall_bytes=round(1.0 * TIB),
        final_shortfall_bytes=round(1.0 * TIB),
        cleared_storage_ids=frozenset(),
    )

    assert not result.repair_exempt
    assert not result.aggregate_ok  # 0 >= 10 * cost is false
    assert not result.accepted


def test_repair_exempt_plan_still_blocked_by_the_hard_duration_rule() -> None:
    """The exemption above is from the *economic* test only -- the hard
    per-move duration rule is operational, not economic, and section 7.3
    lists it as applying "regardless of the aggregate test"."""
    source = Storage(
        id="san-a",
        capability_weight=1.0,
        reserve_factor=2.0,
        capacity_bytes=8 * TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=True,
        saferemove_throughput_bytes_per_sec=10 * MIB,  # slow wipe
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )
    reserve_move = move("101:scsi0", "san-a", "san-b", 3.0)
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=200 * MIB,
        account_saferemove_wipe=True,
        max_single_move_duration_seconds=3600.0,  # far shorter than the wipe
    )
    cost = compute_move_cost(reserve_move, source, migration)
    assert cost.exceeds_max_duration

    result = evaluate_plan_payback(
        [cost],
        benefit_load_seconds=0.0,
        payback_ratio=10.0,
        current_shortfall_bytes=round(1.0 * TIB),
        final_shortfall_bytes=0,
        cleared_storage_ids=frozenset({"san-a"}),
    )

    assert result.repair_exempt
    assert result.aggregate_ok  # the economic test is exempted
    assert not result.accepted  # but the hard duration rule still blocks it
    assert result.rejected_moves == ("101:scsi0",)


def test_mirror_duration_is_size_over_bwlimit() -> None:
    """Section 7.1: ``duration_mirror_d = z_d / bwlimit`` -- `bwlimit` is the
    whole throttle, there is no per-storage headroom term."""
    m = move("101:scsi0", "san-a", "san-b", 1.5)
    migration = MigrationConfig(bwlimit_bytes_per_sec=200 * MIB)
    cost = compute_move_cost(m, no_saferemove_storage("san-a"), migration)
    assert cost.duration_mirror_seconds == pytest.approx(1.5 * TIB / (200 * MIB))


def test_negative_benefit_is_never_accepted() -> None:
    """A plan that makes imbalance worse (possible if beta/gamma/kappa
    dominate) must fail payback outright, not merely score low."""
    benefit = compute_benefit_load_seconds(
        alpha_spread=1.0,
        imbalance_before=1.0,
        imbalance_after=1.5,
        delta_capacity_spread=0.0,
        capacity_spread_before=0.0,
        capacity_spread_after=0.0,
        payback_horizon_seconds=604800.0,
    )
    assert benefit < 0
    source = no_saferemove_storage("san-a")
    m = move("101:scsi0", "san-a", "san-b", 0.1)
    migration = MigrationConfig(bwlimit_bytes_per_sec=200 * MIB)
    cost = compute_move_cost(m, source, migration)

    result = evaluate_plan_payback(
        [cost], benefit, migration.payback_ratio, 0, 0, cleared_storage_ids=frozenset()
    )
    assert not result.aggregate_ok
    assert not result.accepted


# ------------------------------------------------------- tiny_disk_bytes (section 7.1/7.3)


def test_compute_move_cost_is_zero_below_tiny_disk_bytes() -> None:
    """Section 7.1: ``cost_d = 0`` when ``z_d < tiny_disk_bytes`` -- but
    duration and the hard per-move rules are still computed normally
    (section 7.3: "every hard rule below applies to it exactly as to any
    other move"), so a tiny disk that happens to exceed
    ``max_single_move_duration`` (an absurdly throttled ``bwlimit``, here)
    is still correctly flagged even though its cost is zero."""
    source = no_saferemove_storage("san-a")
    migration = MigrationConfig(
        bwlimit_bytes_per_sec=1,  # absurdly slow, to make even a tiny move exceed the duration rule
        max_single_move_duration_seconds=1.0,
        tiny_disk_bytes=2 * MIB,
    )
    efidisk = move(
        "301:efidisk0", "san-a", "san-b", 1 / (1024 * 1024)
    )  # 1 MiB, below tiny_disk_bytes
    cost = compute_move_cost(efidisk, source, migration)
    assert cost.cost_load_seconds == 0.0
    assert cost.duration_mirror_seconds > 0.0  # duration itself is still real
    assert cost.exceeds_max_duration  # the hard rule still applies to a tiny disk


def test_compute_move_cost_is_nonzero_at_tiny_disk_bytes_threshold() -> None:
    """The boundary is inclusive on the ``D^big`` side: a disk exactly at
    ``tiny_disk_bytes`` still carries a real cost (section 5.4: ``D^big =
    {d : z_d >= tiny_disk_bytes}``)."""
    source = no_saferemove_storage("san-a")
    migration = MigrationConfig(bwlimit_bytes_per_sec=200 * MIB, tiny_disk_bytes=2 * MIB)
    at_threshold = ScheduledMove(
        disk_key="301:efidisk0",
        vmid=301,
        device="efidisk0",
        from_storage="san-a",
        to_storage="san-b",
        size_bytes=2 * MIB,
        imbalance_reduction=0.0,
        resolves_reserve_violation=False,
    )
    cost = compute_move_cost(at_threshold, source, migration)
    assert cost.cost_load_seconds > 0.0


def test_negative_delta_affinity_reduces_benefit() -> None:
    """Section 7.2: "dA may be negative, and then it reduces the benefit: a
    balance move that splits a VM must pay for the fragmentation out of
    its alpha gain." A plan that improves imbalance but splits a heavy VM
    (A_before=0, together -> A_after=3.0, split) sees its benefit cut by
    kappa*3.0*H."""
    without_split = compute_benefit_load_seconds(
        1.0, 5.0, 2.0, 0.0, 0.0, 0.0, 604800.0, kappa_vm_affinity=0.5
    )
    with_split = compute_benefit_load_seconds(
        1.0,
        5.0,
        2.0,
        0.0,
        0.0,
        0.0,
        604800.0,
        kappa_vm_affinity=0.5,
        affinity_debt_before=0.0,
        affinity_debt_after=3.0,
    )
    assert with_split < without_split
    assert with_split == pytest.approx(without_split - 0.5 * 3.0 * 604800.0)


def test_all_tiny_disk_plan_accepts_on_affinity_benefit_alone() -> None:
    """Section 14.7's affinity-repair fixture in miniature: two tiny disks
    reunite with their VM, each costing 0 (section 7.1), so the aggregate
    test degrades to ``benefit >= payback_ratio * 0`` -- accepted purely on
    the kappa*dA term, exactly the live dogfooding case section 5.4/7.2
    exist to fix."""
    source = no_saferemove_storage("stor-c")
    migration = MigrationConfig(bwlimit_bytes_per_sec=200 * MIB, tiny_disk_bytes=2 * MIB)
    moves = [
        move("301:efidisk0", "stor-c", "stor-a", 1 / (1024 * 1024)),  # 1 MiB
        move("301:tpmstate0", "stor-b", "stor-a", 1 / (1024 * 1024)),  # 1 MiB
    ]
    costs = [compute_move_cost(m, source, migration) for m in moves]
    assert all(c.cost_load_seconds == 0.0 for c in costs)

    benefit = compute_benefit_load_seconds(
        1.0,
        0.0,
        0.0,
        0.5,
        0.0,
        0.0,
        31_536_000.0,
        kappa_vm_affinity=0.5,
        affinity_debt_before=2.0,  # VM spread over 2 extra storages, w_v=1
        affinity_debt_after=0.0,  # reunited
    )
    assert benefit > 0

    result = evaluate_plan_payback(
        costs, benefit, migration.payback_ratio, 0, 0, cleared_storage_ids=frozenset()
    )
    assert result.total_cost_load_seconds == 0.0
    assert result.ratio == float("inf")
    assert result.aggregate_ok
    assert result.accepted


# ------------------------------------------------ section 7.3 revert test (5.3.1)


def _revert_test_group() -> Group:
    """Storage `a`: 6 TiB disk on a 10 TiB storage, `reserve_factor=2.0` --
    required 2*6=12, used 6, total 18 > 10: violates by 8 TiB. `b` is empty,
    20 TiB. The only sensible target assignment moves the disk to `b`."""
    storages = (
        Storage(
            id="a",
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=10 * TIB,
            used_bytes=0,
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        ),
        Storage(
            id="b",
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=20 * TIB,
            used_bytes=0,
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        ),
    )
    disks = (
        Disk(
            key="101:scsi0",
            vmid=101,
            device="scsi0",
            vm_name="vm101",
            node="pve01",
            size_bytes=6 * TIB,
            current_storage="a",
            format="raw",
            pinned_reason=None,
        ),
    )
    return Group(name="g", storages=storages, disks=disks)


def test_executed_assignment_holds_an_excluded_disk_at_its_current_storage() -> None:
    group = _revert_test_group()
    final_assignment = {"101:scsi0": "b"}

    kept = executed_assignment(group, final_assignment, excluded_disk_keys=frozenset())
    assert kept == {"101:scsi0": "b"}

    held_back = executed_assignment(
        group, final_assignment, excluded_disk_keys=frozenset({"101:scsi0"})
    )
    assert held_back == {"101:scsi0": "a"}  # refused/deferred: never really applied


def test_repair_markers_marks_a_move_that_carries_the_only_repair() -> None:
    """The direct case: the sole move IS what repairs `a`'s violation, so
    holding it back (via ``executed_assignment``) must strictly raise the
    plan's own Sum r_s -- section 7.3's revert test."""
    group = _revert_test_group()
    final_assignment = {"101:scsi0": "b"}
    move_ = move("101:scsi0", "a", "b", 6.0)

    markers = repair_markers(group, [move_], final_assignment)
    assert markers == {"101:scsi0": True}


def test_repair_markers_marks_false_when_reverting_changes_nothing() -> None:
    """A move whose disk never carried the group's own violation (nothing
    here needed it) scores False -- reverting it does not raise Sum r_s
    because there is nothing to raise: the storage it would return to was
    never short in the first place."""
    group = Group(
        name="g",
        storages=(
            Storage(
                id="a",
                capability_weight=1.0,
                reserve_factor=2.0,
                capacity_bytes=10 * TIB,
                used_bytes=0,
                foreign_used_bytes=0,
                saferemove=False,
                saferemove_throughput_bytes_per_sec=None,
                free_space_soft_bytes=0,
                free_space_hard_bytes=0,
                storage_type="dir",
                allowed_formats=frozenset({"raw", "qcow2"}),
            ),
            Storage(
                id="b",
                capability_weight=1.0,
                reserve_factor=2.0,
                capacity_bytes=20 * TIB,
                used_bytes=0,
                foreign_used_bytes=0,
                saferemove=False,
                saferemove_throughput_bytes_per_sec=None,
                free_space_soft_bytes=0,
                free_space_hard_bytes=0,
                storage_type="dir",
                allowed_formats=frozenset({"raw", "qcow2"}),
            ),
        ),
        disks=(
            Disk(
                key="101:scsi0",
                vmid=101,
                device="scsi0",
                vm_name="vm101",
                node="pve01",
                size_bytes=1 * TIB,  # small: neither storage ever violates
                current_storage="a",
                format="raw",
                pinned_reason=None,
            ),
        ),
    )
    final_assignment = {"101:scsi0": "b"}
    move_ = move("101:scsi0", "a", "b", 1.0)

    markers = repair_markers(group, [move_], final_assignment)
    assert markers == {"101:scsi0": False}


# ------------------------------------------- section 7.3's redundant-repair plan


def _two_single_disk_vms_on_a_short_storage() -> Group:
    """Storage `a` (6 TiB, f=2) holds two single-disk 2 TiB VMs: 4 + 2*2 = 8 > 6, short by 2.
    Either VM leaving alone repairs it (2 + 2*2 = 6 <= 6). `b` has plenty of room."""
    small = dataclasses.replace(no_saferemove_storage("a"), capacity_bytes=6 * TIB)
    roomy = dataclasses.replace(no_saferemove_storage("b"), capacity_bytes=20 * TIB)
    disks = tuple(
        Disk(
            key=f"{vmid}:scsi0",
            vmid=vmid,
            device="scsi0",
            vm_name=f"vm{vmid}",
            node="pve01",
            size_bytes=2 * TIB,
            current_storage="a",
            format="raw",
            pinned_reason=None,
        )
        for vmid in (101, 102)
    )
    return Group(name="g", storages=(small, roomy), disks=disks)


def test_a_redundant_repair_plan_is_exempt_with_no_marked_move() -> None:
    """Section 7.3: two moves from a violating storage, either of which alone repairs it. Holding
    either one back still leaves the storage compliant, so neither passes the revert test
    (`repair: false` on both) -- yet the plan repairs and is exempt by the *outcome* trigger,
    even with a benefit of zero. `fc-tier1` used to be this case under the per-disk reserve;
    under the per-VM footprint it is not, so this is its unit case."""
    group = _two_single_disk_vms_on_a_short_storage()
    moves = [move("101:scsi0", "a", "b", 2.0), move("102:scsi0", "a", "b", 2.0)]
    final_assignment = {"101:scsi0": "b", "102:scsi0": "b"}

    assert repair_markers(group, moves, final_assignment) == {
        "101:scsi0": False,
        "102:scsi0": False,
    }

    costs = [compute_move_cost(m, group.storages[0], SECTION_14_5_MIGRATION) for m in moves]
    result = evaluate_plan_payback(
        costs,
        0.0,
        10.0,
        current_shortfall_bytes=2 * TIB,
        final_shortfall_bytes=0,
        cleared_storage_ids=frozenset({"san-a"}),
    )
    assert result.repair_exempt
    assert result.aggregate_ok
    assert result.accepted


def test_repair_markers_mark_the_move_that_breaks_up_a_vms_footprint() -> None:
    """Per-VM footprint (section 5.3.3): VM 101's two disks on `a` make a 3 TiB footprint;
    moving only `101:scsi1` shrinks it, and holding that move back is what leaves `a` short."""
    small = dataclasses.replace(no_saferemove_storage("a"), capacity_bytes=8 * TIB)
    roomy = dataclasses.replace(no_saferemove_storage("b"), capacity_bytes=20 * TIB)

    def disk(key: str, size_tib: float) -> Disk:
        vmid, device = key.split(":")
        return Disk(
            key, int(vmid), device, f"vm{vmid}", "pve01", round(size_tib * TIB), "a", "raw", None
        )

    group = Group(
        name="g",
        storages=(small, roomy),
        disks=(disk("101:scsi0", 2.0), disk("101:scsi1", 1.0), disk("102:scsi0", 1.5)),
    )
    final_assignment = {"101:scsi1": "b", "102:scsi0": "b"}
    moves = [move("102:scsi0", "a", "b", 1.5), move("101:scsi1", "a", "b", 1.0)]
    markers = repair_markers(group, moves, final_assignment)
    assert markers == {"102:scsi0": False, "101:scsi1": True}


def test_benefit_gains_the_split_excess_term() -> None:
    """Section 7.2: `mu * (O_before - O_after) * H`, and a negative `dO` reduces the benefit."""
    horizon = 31_536_000.0
    paid = compute_benefit_load_seconds(
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, horizon, 0.0, 0.0, 0.0, 2.0, 5.0, 3.0
    )
    assert paid == pytest.approx(4.0 * horizon)
    piled_back = compute_benefit_load_seconds(
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, horizon, 0.0, 0.0, 0.0, 2.0, 3.0, 5.0
    )
    assert piled_back == pytest.approx(-4.0 * horizon)
    # With mu = 0 the excess figures are inert.
    assert compute_benefit_load_seconds(
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, horizon, 0.0, 0.0, 0.0, 0.0, 9.0, 1.0
    ) == pytest.approx(0.0)
