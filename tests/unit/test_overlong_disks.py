# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A disk whose move cannot finish within ``migration.max_single_move_duration`` is
pinned before the solve. See IMPLEMENTATION_PLAN.md sections 5.3 (C2) and 7.3."""

from __future__ import annotations

import dataclasses

import pytest

from proxmox_storage_drs import optimize
from proxmox_storage_drs.cli import _pin_action_hint
from proxmox_storage_drs.config import MigrationConfig, ObjectiveConfig
from proxmox_storage_drs.heuristic import run_heuristic
from proxmox_storage_drs.payback import compute_move_cost
from proxmox_storage_drs.schedule import order_moves
from proxmox_storage_drs.topology import Disk, Group, Storage, pin_overlong_disks

GIB = 1 << 30
TIB = 1 << 40
#: 350 MiB/s mirror and a 1 GiB/s wipe: 3 h moves about 2.69 TiB.
MIGRATION = MigrationConfig(
    bwlimit_bytes_per_sec=350 * (1 << 20), max_single_move_duration_seconds=3 * 3600.0
)


def _storage(storage_id: str, *, saferemove: bool = True) -> Storage:
    return Storage(
        id=storage_id,
        capability_weight=1.0,
        reserve_factor=1.0,
        capacity_bytes=20 * TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=saferemove,
        saferemove_throughput_bytes_per_sec=-float(GIB),
        free_space_soft_bytes=4 * TIB,
        free_space_hard_bytes=3 * TIB,
        storage_type="lvm",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )


def _disk(vmid: int, size_bytes: int, storage: str, pinned_reason: str | None = None) -> Disk:
    return Disk(
        key=f"{vmid}:scsi0",
        vmid=vmid,
        device="scsi0",
        vm_name=f"vm{vmid}",
        node="n1",
        size_bytes=size_bytes,
        current_storage=storage,
        format="qcow2",
        pinned_reason=pinned_reason,
    )


def test_pins_only_the_disk_that_cannot_move_in_time() -> None:
    disks = (_disk(1, 5 * TIB, "a"), _disk(2, TIB, "a"), _disk(3, 5 * TIB, "a", "locked: backup"))
    big, small, locked = pin_overlong_disks(disks, [_storage("a")], MIGRATION)

    assert big.pinned_reason is not None
    assert "migration.max_single_move_duration" in big.pinned_reason
    assert _pin_action_hint(big.pinned_reason) is not None
    assert small.pinned_reason is None
    assert locked.pinned_reason == "locked: backup"


def test_the_wipe_counts_only_where_the_source_is_wiped() -> None:
    # 3 TiB: 2.5 h mirror, plus 0.85 h wipe. Only the wiped source exceeds 3 h.
    disks = (_disk(1, 3 * TIB, "wiped"), _disk(2, 3 * TIB, "plain"))
    storages = [_storage("wiped"), _storage("plain", saferemove=False)]

    wiped, plain = pin_overlong_disks(disks, storages, MIGRATION)
    assert wiped.pinned_reason is not None
    assert plain.pinned_reason is None

    no_wipe = dataclasses.replace(MIGRATION, account_saferemove_wipe=False)
    assert pin_overlong_disks(disks, storages, no_wipe) == disks


def test_a_move_of_exactly_the_limit_is_allowed() -> None:
    storages = [_storage("a", saferemove=False)]
    at_limit = 350 * (1 << 20) * 3 * 3600
    disks = pin_overlong_disks(
        (_disk(1, at_limit, "a"), _disk(2, at_limit + (1 << 20), "a")), storages, MIGRATION
    )
    assert [d.pinned_reason is None for d in disks] == [True, False]


@pytest.mark.parametrize("backend", ["heuristic", "cbc"])
def test_a_full_storage_drains_instead_of_waiting_for_a_move_that_never_runs(backend: str) -> None:
    """The real failure: 'full' holds a 5.4 TiB disk that is too slow to move. A plan that
    counts on it leaving is stripped of that move at apply and 'full' never drains."""
    if backend == "cbc" and not optimize.cbc_available():
        pytest.skip("pulp/cbc not installed")
    storages = tuple(_storage(s) for s in ("full", "empty", "other"))
    disks = [_disk(1, 5 * TIB + 400 * GIB, "full")]
    disks += [_disk(10 + i, TIB, "full") for i in range(5)]
    disks += [_disk(20 + i, TIB, "empty") for i in range(2)]
    disks += [_disk(30 + i, TIB, "other") for i in range(7)]
    group = Group(name="g", storages=storages, disks=pin_overlong_disks(disks, storages, MIGRATION))
    load = {d.key: 0.1 for d in disks}
    objective = ObjectiveConfig()

    if backend == "cbc":
        result = optimize.solve(group, load, objective, "cbc", 20.0, 0.0, frozenset())
        assert result is not None
        assignment = result.assignment
    else:
        assignment = run_heuristic(group, load, objective, 5000, frozenset()).assignment

    order = order_moves(group, assignment, load, objective).order
    by_id = {s.id: s for s in storages}
    assert not any(
        compute_move_cost(m, by_id[m.from_storage], MIGRATION).exceeds_max_duration for m in order
    )
    assert not any(m.to_storage == "full" for m in order)
    assert sum(m.size_bytes for m in order if m.from_storage == "full") >= 3 * TIB
