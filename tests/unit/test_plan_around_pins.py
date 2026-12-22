# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A VM with snapshots stays put and the plan moves other VMs instead.
See IMPLEMENTATION_PLAN.md sections 3.7 and 5.3 (C2)."""

from __future__ import annotations

import pytest

from proxmox_storage_drs import optimize
from proxmox_storage_drs.config import ObjectiveConfig
from proxmox_storage_drs.heuristic import Assignment, run_heuristic
from proxmox_storage_drs.reserve import compute_reserve_status
from proxmox_storage_drs.topology import Disk, Group, Storage

GIB = 1 << 30
TIB = 1 << 40


def _group(capacity_bytes: int, full_vm_sizes: list[int]) -> Group:
    """'full' holds a 400 GiB VM with a snapshot plus one VM per given size."""

    def storage(storage_id: str) -> Storage:
        return Storage(
            id=storage_id,
            capability_weight=1.0,
            reserve_factor=1.0,
            capacity_bytes=capacity_bytes,
            used_bytes=0,
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=4 * TIB,
            free_space_hard_bytes=3 * TIB,
            storage_type="lvm",
            allowed_formats=frozenset({"raw", "qcow2"}),
        )

    def disk(vmid: int, size_bytes: int, pinned_reason: str | None = None) -> Disk:
        key = f"{vmid}:scsi0"
        return Disk(
            key, vmid, "scsi0", f"vm{vmid}", "n1", size_bytes, "full", "qcow2", pinned_reason
        )

    disks = [disk(100, 400 * GIB, "snapshots present (1)")]
    disks += [disk(200 + i, size) for i, size in enumerate(full_vm_sizes)]
    return Group("g", (storage("full"), storage("empty")), tuple(disks))


def _solve(group: Group, backend: str) -> Assignment:
    load = {d.key: 0.1 for d in group.disks}
    if backend == "heuristic":
        return run_heuristic(group, load, ObjectiveConfig(), 5000, frozenset()).assignment
    if not optimize.cbc_available():
        pytest.skip("pulp/cbc not installed")
    result = optimize.solve(group, load, ObjectiveConfig(), "cbc", 20.0, 0.0, frozenset())
    assert result is not None
    return result.assignment


@pytest.mark.parametrize("backend", ["heuristic", "cbc"])
def test_other_vms_leave_a_full_storage_when_one_vm_has_snapshots(backend: str) -> None:
    group = _group(20 * TIB, [TIB] * 6)
    result = _solve(group, backend)

    assert result.get("100:scsi0", "full") == "full"
    assert sum(1 for d in group.disks if result.get(d.key) == "empty") == 3


@pytest.mark.parametrize("backend", ["heuristic", "cbc"])
def test_other_vms_repair_the_free_space_when_one_vm_has_snapshots(backend: str) -> None:
    # 10 TiB storage, 4 TiB must stay free, 6.4 TiB used: short by 0.4 TiB, exactly the
    # size of the VM that cannot move. Small VMs, so balance alone would not pay for them.
    group = _group(10 * TIB, [200 * GIB] * 31)
    result = _solve(group, backend)

    def storage_of(d: Disk) -> str:
        return result.get(d.key, d.current_storage)

    assert compute_reserve_status(group.storages[0], group.disks).violated
    assert storage_of(group.disks[0]) == "full"
    for storage in group.storages:
        assert not compute_reserve_status(storage, group.disks, storage_of=storage_of).violated
