# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The size-scaled charge per move. See IMPLEMENTATION_PLAN.md section 5.4."""

from __future__ import annotations

import pytest

from proxmox_storage_drs import optimize
from proxmox_storage_drs.config import ObjectiveConfig
from proxmox_storage_drs.heuristic import (
    Assignment,
    break_even_disk_tib,
    evaluate_assignment,
    group_average_fill,
    group_average_utilization,
    move_charge_fraction,
    run_heuristic,
)
from proxmox_storage_drs.topology import Disk, Group, Storage

GIB = 1 << 30
TIB = 1 << 40


@pytest.mark.parametrize(
    ("size_gib", "fraction"),
    [(1, 0.2), (102, 0.2), (128, 0.25), (256, 0.5), (511, 511 / 512), (512, 1.0), (4096, 1.0)],
)
def test_the_charge_follows_the_size_between_a_fifth_and_one(
    size_gib: int, fraction: float
) -> None:
    assert move_charge_fraction(size_gib * GIB) == pytest.approx(fraction)


def _group(sizes: list[int]) -> Group:
    def storage(storage_id: str) -> Storage:
        return Storage(
            id=storage_id,
            capability_weight=1.0,
            reserve_factor=0.0,
            capacity_bytes=20 * TIB,
            used_bytes=0,
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="lvm",
            allowed_formats=frozenset({"raw"}),
        )

    disks = [Disk("1:scsi0", 1, "scsi0", "big", "n1", 4 * TIB, "full", "raw", "excluded")]
    disks += [
        Disk(f"{i}:scsi0", i, "scsi0", f"vm{i}", "n1", size, "full", "raw", None)
        for i, size in enumerate(sizes, start=2)
    ]
    return Group("g", (storage("full"), storage("empty")), tuple(disks))


def _solve(group: Group, backend: str, objective: ObjectiveConfig) -> Assignment:
    load = {d.key: 0.0 for d in group.disks}
    if backend == "heuristic":
        return run_heuristic(group, load, objective, 5000, frozenset()).assignment
    if not optimize.cbc_available():
        pytest.skip("pulp/cbc not installed")
    result = optimize.solve(group, load, objective, "cbc", 20.0, 0.0, frozenset())
    assert result is not None
    return result.assignment


@pytest.mark.parametrize("backend", ["heuristic", "cbc"])
@pytest.mark.parametrize(("size_gib", "moves"), [(50, False), (60, True), (200, True)])
def test_a_disk_moves_for_space_alone_only_above_the_break_even_size(
    backend: str, size_gib: int, moves: bool
) -> None:
    result = _solve(_group([size_gib * GIB]), backend, ObjectiveConfig())
    assert (result.get("2:scsi0", "full") == "empty") is moves


def test_the_evaluator_charges_each_moved_disk_by_its_size() -> None:
    group = _group([128 * GIB, 256 * GIB, TIB])
    load = {d.key: 0.0 for d in group.disks}
    breakdown = evaluate_assignment(
        group,
        {d.key: "empty" for d in group.disks if d.pinned_reason is None},
        load,
        ObjectiveConfig(),
        group_average_utilization(group, load),
        group_average_fill(group),
    )
    assert breakdown.move_count_term == pytest.approx(0.25 * (0.25 + 0.5 + 1.0))
    assert breakdown.moves == 3


@pytest.mark.parametrize(
    ("beta", "delta", "expected_tib"),
    [
        (0.25, 0.5, 0.05 / 0.95),  # the defaults, about 54 GiB: on the minimum charge
        (0.25, 0.15, 1.0),  # too weak for the scaled charge: only the full one breaks even
        (0.0, 0.5, 0.0),
        (0.25, 0.025, None),
    ],
)
def test_break_even_size(beta: float, delta: float, expected_tib: float | None) -> None:
    objective = ObjectiveConfig(beta_move_count=beta, delta_capacity_spread=delta)
    result = break_even_disk_tib(objective)
    assert result == (None if expected_tib is None else pytest.approx(expected_tib))


@pytest.mark.parametrize(("beta", "delta"), [(0.25, 0.5), (0.25, 0.15), (0.6, 0.5), (0.1, 0.2)])
def test_break_even_size_agrees_with_the_charge_it_summarises(beta: float, delta: float) -> None:
    objective = ObjectiveConfig(beta_move_count=beta, delta_capacity_spread=delta)
    x_star = break_even_disk_tib(objective)
    assert x_star is not None
    for size_tib in (x_star * 0.5, x_star * 0.99, x_star * 1.01, x_star * 3):
        gain = (2 * delta - objective.gamma_move_bytes_per_tib) * size_tib
        assert (gain > beta * move_charge_fraction(round(size_tib * TIB))) is (size_tib > x_star)
