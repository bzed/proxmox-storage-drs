# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Section 6 gating. See proxmox_storage_drs/gates.py.

The initial-state imbalance check is cross-checked against
IMPLEMENTATION_PLAN.md section 14.2's worked example (spread 255%, same
u*=2.4667 reserve.py and loadmodel.py's own fixtures already reproduce),
not just self-consistent numbers.
"""

from __future__ import annotations

import dataclasses

import pytest

from proxmox_storage_drs.config import GatesConfig, ObjectiveConfig
from proxmox_storage_drs.gates import GateDecision, evaluate_group_gates, split_gate
from proxmox_storage_drs.loadmodel import DiskLoad, GroupLoad, StorageLoad
from proxmox_storage_drs.reserve import ReserveStatus, compute_reserve_status
from proxmox_storage_drs.topology import Disk, Group, Storage

TIB = 1 << 40

GATES = GatesConfig(drift_threshold=0.10, imbalance_threshold=0.20)

# A storage-free group: group_average_fill() is then 0.0, so the capacity
# gate is structurally inactive (section 5.3 (C7): "if b_bar = 0 the group
# holds no data") -- the right stand-in for every test below that is about
# the drift/imbalance/reserve gates, not section 6's capacity gate (see the
# dedicated "capacity gate" tests further down for that).
NO_CAPACITY_GROUP = Group(name="g", storages=(), disks=())


def ok_reserve() -> ReserveStatus:
    return ReserveStatus(
        largest_footprint_bytes=0,
        largest_footprint_vmid=None,
        required_reserve_bytes=0,
        managed_used_bytes=0,
        shortfall_bytes=0,
    )


def violated_reserve() -> ReserveStatus:
    return ReserveStatus(
        largest_footprint_bytes=0,
        largest_footprint_vmid=None,
        required_reserve_bytes=0,
        managed_used_bytes=0,
        shortfall_bytes=1,
    )


def section_14_2_group_load() -> GroupLoad:
    """The exact section 14.2 initial state: L=(6.50, 0.70, 0.20), u*=2.4667."""
    return GroupLoad(
        group_name="fc-tier1",
        idle=False,
        average_utilization=7.4 / 3,
        disks=(
            DiskLoad("101:scsi0", 3.0, None),
            DiskLoad("101:scsi1", 1.0, None),
            DiskLoad("102:scsi0", 2.5, None),
            DiskLoad("103:scsi0", 0.4, None),
            DiskLoad("104:scsi0", 0.3, None),
            DiskLoad("105:scsi0", 0.2, None),
        ),
        storages=(
            StorageLoad("san-a", 6.5, 6.5),
            StorageLoad("san-b", 0.7, 0.7),
            StorageLoad("san-c", 0.2, 0.2),
        ),
    )


def reserves_ok(group_load: GroupLoad) -> dict[str, ReserveStatus]:
    return {s.storage_id: ok_reserve() for s in group_load.storages}


# --------------------------------------------------------------- reserve override


def test_reserve_violation_bypasses_drift_and_imbalance_and_always_acts() -> None:
    """Balanced (spread 0) and no drift history -- would never act on
    imbalance/drift grounds alone, but a reserve violation must still win."""
    group_load = GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=1.0,
        disks=(),
        storages=(StorageLoad("san-a", 1.0, 1.0), StorageLoad("san-b", 1.0, 1.0)),
    )
    statuses = {"san-a": violated_reserve(), "san-b": ok_reserve()}

    decision = evaluate_group_gates(group_load, statuses, NO_CAPACITY_GROUP, GATES, last_load=None)

    assert decision == GateDecision(
        act=True,
        reason=(
            "reserve violated on san-a; acting now regardless of the normal "
            "drift/imbalance thresholds -- a capacity shortfall is never delayed by them"
        ),
        reserve_override=True,
        drift_fraction=None,
        imbalance_fraction=None,
    )


def test_reserve_violation_names_every_violating_storage_sorted() -> None:
    group_load = GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=1.0,
        disks=(),
        storages=(StorageLoad("san-b", 1.0, 1.0), StorageLoad("san-a", 1.0, 1.0)),
    )
    statuses = {"san-b": violated_reserve(), "san-a": violated_reserve()}

    decision = evaluate_group_gates(group_load, statuses, NO_CAPACITY_GROUP, GATES, last_load=None)

    assert "san-a, san-b" in decision.reason


def test_ignore_reserve_skips_the_reserve_override() -> None:
    group_load = GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=1.0,
        disks=(),
        storages=(StorageLoad("san-a", 1.0, 1.0), StorageLoad("san-b", 1.0, 1.0)),
    )
    statuses = {"san-a": violated_reserve(), "san-b": ok_reserve()}

    default = evaluate_group_gates(group_load, statuses, NO_CAPACITY_GROUP, GATES, last_load=None)
    ignored = evaluate_group_gates(
        group_load, statuses, NO_CAPACITY_GROUP, GATES, last_load=None, ignore_reserve=True
    )

    assert default.act is True
    assert default.reserve_override is True
    assert ignored.act is False
    assert ignored.reserve_override is False
    assert ignored.unfixable_reserve_storages == ()


def test_ignore_reserve_still_lets_the_imbalance_gate_open() -> None:
    group_load = section_14_2_group_load()
    statuses = {s.storage_id: violated_reserve() for s in group_load.storages}

    decision = evaluate_group_gates(
        group_load, statuses, NO_CAPACITY_GROUP, GATES, last_load=None, ignore_reserve=True
    )

    assert decision.act is True
    assert decision.reserve_override is False
    assert decision.imbalance_fraction is not None


# --------------------------------------------------------------------- imbalance gate


def test_section_14_2_initial_state_acts_at_255_percent_imbalance() -> None:
    group_load = section_14_2_group_load()

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=None
    )

    assert decision.act
    assert decision.reserve_override is False
    assert decision.drift_fraction is None  # first run: drift gate skipped entirely
    assert decision.imbalance_fraction is not None
    assert round(decision.imbalance_fraction, 4) == round((6.5 - 0.2) / (7.4 / 3), 4)
    assert "25" in decision.reason  # 255.4% -- formatted with one decimal place


def test_two_move_solution_still_acts_at_53_percent_imbalance() -> None:
    """section 9.5's own example: after the two-move plan, spread is 53% --
    still above the default 20% threshold, so a subsequent run would act
    again (that next run's actual moves are the solver's job, not gates')."""
    group_load = GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=7.4 / 3,
        disks=(),
        storages=(
            StorageLoad("san-a", 3.00, 3.00),
            StorageLoad("san-b", 1.70, 1.70),
            StorageLoad("san-c", 2.70, 2.70),
        ),
    )

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=None
    )

    assert decision.act
    assert decision.imbalance_fraction is not None
    assert round(decision.imbalance_fraction, 3) == round((3.00 - 1.70) / (7.4 / 3), 3)


def test_balanced_group_does_not_act() -> None:
    group_load = GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=1.0,
        disks=(),
        storages=(StorageLoad("san-a", 1.0, 1.0), StorageLoad("san-b", 1.0, 1.0)),
    )

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=None
    )

    assert not decision.act
    assert decision.imbalance_fraction == 0.0
    assert "below" in decision.reason


def test_imbalance_exactly_at_threshold_acts() -> None:
    """The spec's `>=`, not `>` -- an exact-threshold spread must act."""
    gates = GatesConfig(drift_threshold=0.10, imbalance_threshold=0.20)
    # u* = 1.0; spread = (1.1 - 0.9) / 1.0 = 0.20 exactly.
    group_load = GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=1.0,
        disks=(),
        storages=(StorageLoad("san-a", 1.1, 1.1), StorageLoad("san-b", 0.9, 0.9)),
    )

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, gates, last_load=None
    )

    assert decision.act
    assert decision.imbalance_fraction == pytest.approx(0.20)


def test_idle_group_never_acts_on_first_run() -> None:
    """average_utilization == 0.0 (idle, section 4) always means no-act,
    checked independently of the drift gate's own zero/zero short-circuit
    (test_zero_last_load_and_zero_now_exits_immediately covers that one)."""
    group_load = GroupLoad(
        group_name="g",
        idle=True,
        average_utilization=0.0,
        disks=(DiskLoad("101:scsi0", 0.0, None),),
        storages=(StorageLoad("san-a", 0.0, 0.0),),
    )

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=None
    )

    assert not decision.act
    assert "idle" in decision.reason


def test_no_series_matched_reports_the_query_filter_not_idle() -> None:
    """REVIEW.md W-06/W-07: the same act=False verdict as the ordinary idle
    case, but the reason must name the actual cause (a scoping mismatch)
    rather than call a possibly-busy group idle."""
    group_load = GroupLoad(
        group_name="g",
        idle=True,
        average_utilization=0.0,
        disks=(DiskLoad("101:scsi0", 0.0, "sample coverage 0% is below window.min_coverage"),),
        storages=(StorageLoad("san-a", 0.0, 0.0),),
        no_series_matched=True,
    )

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=None
    )

    assert not decision.act
    assert "matched no series" in decision.reason
    assert "group is idle" not in decision.reason


def test_no_storages_at_all_does_not_act() -> None:
    group_load = GroupLoad(
        group_name="g", idle=True, average_utilization=0.0, disks=(), storages=()
    )

    decision = evaluate_group_gates(group_load, {}, NO_CAPACITY_GROUP, GATES, last_load=None)

    assert not decision.act


# ------------------------------------------------------------------------ drift gate


def test_first_run_skips_drift_gate_and_proceeds_to_imbalance() -> None:
    group_load = section_14_2_group_load()

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=None
    )

    assert decision.drift_fraction is None
    assert decision.imbalance_fraction is not None  # imbalance gate did run


def test_drift_below_threshold_blocks_even_a_large_imbalance() -> None:
    group_load = section_14_2_group_load()  # 255% imbalance -- would act on its own
    load_now = group_load.load_by_disk_key()
    last_load = dict(load_now)  # identical -- zero drift

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=last_load
    )

    assert not decision.act
    assert decision.drift_fraction == 0.0
    assert decision.imbalance_fraction is None  # never reached
    assert "drift" in decision.reason


def test_drift_at_or_above_threshold_proceeds_to_imbalance() -> None:
    group_load = GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=1.0,
        disks=(DiskLoad("101:scsi0", 1.0, None), DiskLoad("102:scsi0", 1.0, None)),
        storages=(StorageLoad("san-a", 1.0, 1.0), StorageLoad("san-b", 1.0, 1.0)),
    )
    # l1_last = 2.0 (1.0 + 1.0); l1_diff = |1.0-0.5| + |1.0-1.5| = 1.0 -> 50% drift.
    last_load = {"101:scsi0": 0.5, "102:scsi0": 1.5}

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=last_load
    )

    assert decision.drift_fraction == 0.5
    assert decision.imbalance_fraction is not None  # imbalance gate ran (spread=0 -> no act)
    assert not decision.act  # balanced group, so imbalance gate says no despite the drift


def test_drift_alignment_counts_a_new_disk_fully() -> None:
    """A disk with no entry in `last_load` (created since the last balance)
    must contribute its full current load to the drift numerator."""
    group_load = GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=1.0,
        disks=(DiskLoad("101:scsi0", 1.0, None), DiskLoad("102:scsi0", 2.0, None)),
        storages=(StorageLoad("san-a", 3.0, 3.0),),
    )
    last_load = {"101:scsi0": 1.0}  # 102:scsi0 is new since the last balance

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=last_load
    )

    # l1_last = 1.0; l1_diff = |1-1| + |2-0| = 2.0 -> 200% drift.
    assert decision.drift_fraction == 2.0


def test_zero_last_load_with_nonzero_now_is_fully_drifted() -> None:
    group_load = section_14_2_group_load()
    last_load = {key: 0.0 for key in group_load.load_by_disk_key()}

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=last_load
    )

    assert decision.drift_fraction == 1.0
    assert decision.imbalance_fraction is not None  # proceeded to the imbalance gate


def test_zero_last_load_and_zero_now_exits_immediately() -> None:
    group_load = GroupLoad(
        group_name="g",
        idle=True,
        average_utilization=0.0,
        disks=(DiskLoad("101:scsi0", 0.0, None),),
        storages=(StorageLoad("san-a", 0.0, 0.0),),
    )
    last_load = {"101:scsi0": 0.0}

    decision = evaluate_group_gates(
        group_load, reserves_ok(group_load), NO_CAPACITY_GROUP, GATES, last_load=last_load
    )

    assert not decision.act
    assert decision.drift_fraction == 0.0
    assert decision.imbalance_fraction is None  # exited before the imbalance gate ran
    assert "nothing to balance" in decision.reason


# ------------------------------------------------------------------- capacity gate


def make_storage(id_: str, capacity_tib: float = 8.0) -> Storage:
    # reserve_factor=0.0: these tests are about the capacity *gate* (C7),
    # not the (C5) snapshot reserve -- san-a's real section 14.2 state
    # would otherwise violate (C5) on its own and trip the reserve
    # override before the capacity gate is ever reached (see
    # test_heuristic.py's identical isolation for the same reason).
    return Storage(
        id=id_,
        capability_weight=1.0,
        reserve_factor=0.0,
        capacity_bytes=round(capacity_tib * TIB),
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=False,
        saferemove_throughput_bytes_per_sec=None,
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )


def make_disk(key: str, size_tib: float, storage: str) -> Disk:
    vmid, device = key.split(":")
    return Disk(
        key=key,
        vmid=int(vmid),
        device=device,
        vm_name=f"vm{vmid}",
        node="pve01",
        size_bytes=round(size_tib * TIB),
        current_storage=storage,
        format="raw",
        pinned_reason=None,
    )


def section_14_2_fill_group() -> Group:
    """Section 14.2's initial byte layout: san-a/b/c used 4.5/1.5/0.5 TiB of
    8.0 TiB each -- fills 56.25%/18.75%/6.25% against b_bar=0.270833,
    spread (0.5625-0.0625)/0.270833 = 1.85 (185%), far above the default
    25% gate."""
    disks = (
        make_disk("101:scsi0", 2.0, "san-a"),
        make_disk("101:scsi1", 1.0, "san-a"),
        make_disk("102:scsi0", 1.5, "san-a"),
        make_disk("103:scsi0", 0.5, "san-b"),
        make_disk("104:scsi0", 1.0, "san-b"),
        make_disk("105:scsi0", 0.5, "san-c"),
    )
    storages = (make_storage("san-a"), make_storage("san-b"), make_storage("san-c"))
    return Group(name="fc-tier1", storages=storages, disks=disks)


def fill_reserve_statuses(group: Group) -> dict[str, ReserveStatus]:
    return {s.id: compute_reserve_status(s, group.disks) for s in group.storages}


def balanced_load(group: Group) -> GroupLoad:
    """A perfectly I/O-balanced GroupLoad for ``group`` -- so only the
    capacity gate, not the imbalance gate, could ever decide to act."""
    return GroupLoad(
        group_name=group.name,
        idle=False,
        average_utilization=1.0,
        disks=(),
        storages=tuple(StorageLoad(s.id, 1.0, 1.0) for s in group.storages),
    )


def test_capacity_spread_matches_section_14_2_at_185_percent() -> None:
    group = section_14_2_fill_group()
    statuses = fill_reserve_statuses(group)

    decision = evaluate_group_gates(balanced_load(group), statuses, group, GATES, last_load=None)

    assert decision.capacity_fraction is not None
    assert round(decision.capacity_fraction, 2) == 1.85


def test_capacity_gate_fires_and_bypasses_drift_and_imbalance() -> None:
    """Section 6: the capacity gate acts even though the group is
    perfectly I/O-balanced (imbalance gate would never fire) and drift is
    identical to the last balance (drift gate would otherwise block)."""
    group = section_14_2_fill_group()
    statuses = fill_reserve_statuses(group)
    load = balanced_load(group)
    last_load = load.load_by_disk_key()  # identical -- zero drift

    decision = evaluate_group_gates(load, statuses, group, GATES, last_load=last_load)

    assert decision.act
    assert decision.reserve_override is False
    assert decision.drift_fraction is None  # never reached -- capacity gate short-circuited first
    assert decision.imbalance_fraction is None
    assert decision.capacity_fraction is not None
    assert "capacity_spread_threshold" in decision.reason


def test_capacity_gate_disabled_by_null_threshold() -> None:
    group = section_14_2_fill_group()
    statuses = fill_reserve_statuses(group)
    gates = GatesConfig(
        drift_threshold=0.10, imbalance_threshold=0.20, capacity_spread_threshold=None
    )

    decision = evaluate_group_gates(balanced_load(group), statuses, group, gates, last_load=None)

    assert decision.capacity_fraction is None
    assert not decision.act  # balanced I/O, no drift history override, gate disabled


def test_capacity_gate_cannot_fire_on_a_group_with_no_data() -> None:
    """Section 5.3 (C7): "if b_bar = 0 the group holds no data: the term is
    inactive" -- an empty group has nothing to spread."""
    empty_group = Group(name="g", storages=(make_storage("san-a"),), disks=())

    decision = evaluate_group_gates(
        balanced_load(empty_group), {}, empty_group, GATES, last_load=None
    )

    assert decision.capacity_fraction is None


def test_capacity_fraction_still_reported_when_below_threshold() -> None:
    """A group whose data is evenly spread must not fire the capacity gate,
    but the computed fraction is still surfaced for `explain`/logging --
    the same "always report once evaluated" convention as
    ``drift_fraction``/``imbalance_fraction``."""
    disks = (make_disk("101:scsi0", 1.0, "san-a"), make_disk("102:scsi0", 1.0, "san-b"))
    storages = (make_storage("san-a"), make_storage("san-b"))
    group = Group(name="g", storages=storages, disks=disks)
    statuses = fill_reserve_statuses(group)

    decision = evaluate_group_gates(balanced_load(group), statuses, group, GATES, last_load=None)

    assert decision.capacity_fraction == pytest.approx(0.0, abs=1e-9)
    assert not decision.act


# ------------------------------------------------------- split gate (section 6)


# The capacity gate is switched off, as in section 14.9's fixture: the data is concentrated on
# st-a on purpose, and the split gate is what is under test.
SPLIT_GATES = GatesConfig(
    drift_threshold=0.10, imbalance_threshold=0.20, capacity_spread_threshold=None
)


def _split_group(*, split_bytes: int | None = 2 * TIB) -> Group:
    """VM 701 (five 2 TiB disks) whole on st-a of three 40 TiB storages: balanced I/O,
    every reserve satisfied -- only the split rule can open it."""

    def storage(id_: str) -> Storage:
        return Storage(
            id=id_,
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=40 * TIB,
            used_bytes=0,
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        )

    disks = tuple(
        Disk(f"701:scsi{i}", 701, f"scsi{i}", "vm701", "pve01", 2 * TIB, "st-a", "raw", None)
        for i in range(5)
    )
    return Group(
        name="g",
        storages=(storage("st-a"), storage("st-b"), storage("st-c")),
        disks=disks,
        split_vm_footprint_bytes=split_bytes,
    )


def _balanced_load() -> GroupLoad:
    return GroupLoad(
        group_name="g",
        idle=False,
        average_utilization=1.0,
        disks=(),
        storages=(
            StorageLoad("st-a", 1.0, 1.0),
            StorageLoad("st-b", 1.0, 1.0),
            StorageLoad("st-c", 1.0, 1.0),
        ),
    )


def _statuses(group: Group) -> dict[str, ReserveStatus]:
    return {s.id: compute_reserve_status(s, group.disks) for s in group.storages}


def test_the_split_gate_opens_a_balanced_group_and_names_the_vm() -> None:
    group = _split_group()
    objective = ObjectiveConfig()
    decision = evaluate_group_gates(
        _balanced_load(), _statuses(group), group, SPLIT_GATES, None, objective=objective
    )
    assert decision.act
    assert decision.split_vmid == 701
    assert not decision.reserve_override
    assert "VM 701" in decision.reason and "split_vm_footprint" in decision.reason


def test_without_objective_weights_the_split_gate_does_not_exist() -> None:
    group = _split_group()
    decision = evaluate_group_gates(_balanced_load(), _statuses(group), group, SPLIT_GATES, None)
    assert not decision.act
    assert decision.split_vmid is None


def test_the_reserve_override_outranks_the_split_gate() -> None:
    group = _split_group()
    statuses = {**_statuses(group), "st-b": violated_reserve()}
    decision = evaluate_group_gates(
        _balanced_load(), statuses, group, SPLIT_GATES, None, objective=ObjectiveConfig()
    )
    assert decision.reserve_override
    assert decision.split_vmid is None


def test_split_gate_ignores_a_target_that_would_itself_fall_short() -> None:
    """Moving a 2 TiB disk onto a storage that cannot take it (and keep its reserve) does not
    count as progress: with both targets full, the gate stays shut."""
    group = _split_group()
    full = tuple(
        dataclasses.replace(s, capacity_bytes=3 * TIB) if s.id != "st-a" else s
        for s in group.storages
    )
    group = dataclasses.replace(group, storages=full)
    assert split_gate(group, ObjectiveConfig()) is None


def test_split_gate_never_targets_an_excluded_storage() -> None:
    """exclude.storages: the only storages a split could use are excluded, so the gate stays
    shut; with one of them open again it opens."""
    group = _split_group()
    closed = tuple(
        dataclasses.replace(s, excluded=True) if s.id != "st-a" else s for s in group.storages
    )
    assert split_gate(dataclasses.replace(group, storages=closed), ObjectiveConfig()) is None
    reopened = tuple(
        dataclasses.replace(s, excluded=False) if s.id == "st-b" else s for s in closed
    )
    opened = split_gate(dataclasses.replace(group, storages=reopened), ObjectiveConfig())
    assert opened is not None and opened[0] == 701


def test_split_gate_respects_format_eligibility() -> None:
    group = _split_group()
    qcow_only = tuple(
        dataclasses.replace(s, allowed_formats=frozenset({"qcow2"})) if s.id != "st-a" else s
        for s in group.storages
    )
    group = dataclasses.replace(group, storages=qcow_only)
    assert split_gate(group, ObjectiveConfig()) is None


def test_split_gate_charges_a_converting_move_at_its_converted_size() -> None:
    """REVIEW.md AO-02 (refuted, pinned): the reserve check inside the gate is
    `compute_reserve_status(target, ...)`, which already counts every disk at `z_{d,s}` for the
    storage it is evaluated on. A 2 TiB disk whose config size is 3 TiB lands as 3 TiB on an
    `enforce_format: qcow2` target (2 + 2*... fits at 2 TiB, not at 3), so the gate stays shut."""
    group = _split_group()
    disks = tuple(dataclasses.replace(d, config_size_bytes=3 * TIB) for d in group.disks)
    strict = tuple(
        (
            dataclasses.replace(s, capacity_bytes=8 * TIB, enforce_format="qcow2")
            if s.id != "st-a"
            else s
        )
        for s in group.storages
    )
    converting = dataclasses.replace(group, disks=disks, storages=strict)
    # 3 TiB landed + 2 * 3 TiB footprint = 9 TiB > 8 TiB; at the listed 2 TiB it would be 6 <= 8.
    assert split_gate(converting, ObjectiveConfig()) is None
    plain = dataclasses.replace(
        converting,
        storages=tuple(dataclasses.replace(s, enforce_format=None) for s in strict),
    )
    assert split_gate(plain, ObjectiveConfig()) is not None
