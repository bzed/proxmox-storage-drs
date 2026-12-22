# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""How long one disk move takes: the mirror, then the wipe of the source volume.

See IMPLEMENTATION_PLAN.md section 7.1. Pure arithmetic in a module of its own
because two layers need the same number: ``topology.py`` pins a disk that cannot
move within ``migration.max_single_move_duration`` (section 5.3 (C2)), and
``payback.py`` (which imports ``topology.py``) prices the finished plan.
"""

from __future__ import annotations

from proxmox_storage_drs.config import MigrationConfig


def compute_wipe_duration_seconds(
    disk_bytes: int, throughput_bytes_per_sec: float | None
) -> float | None:
    """``duration_wipe_d`` (section 7.1) for one disk on one storage, or
    ``None`` if there is nothing to wipe (no ``saferemove`` throughput
    known -- either the storage type has no such concept, e.g. Ceph RBD
    or ZFS, or ``saferemove`` is off there). Shared by
    ``compute_move_cost()`` below and ``cli.py``'s ``verify-storages``,
    which needs the identical number for its own, unrelated warning about
    cooldowns and move-duration limits being shorter than the implied
    wipe -- one implementation of the formula (AGENTS.md section 5).

    **A negative ``saferemove_throughput`` is normal, and its magnitude
    is the rate.** PVE passes the configured value straight through to
    ``cstream -t`` (section 7.1), whose sign selects *how* the limit is
    enforced, never how fast: a positive number is an average the whole
    session converges on, so a run may exceed the rate for a while to
    make good on earlier underutilization; a negative number is a hard
    ceiling on each individual read/write syscall pair, which is never
    exceeded. Both describe the same |num| bytes/second, so the duration
    is ``disk_bytes / abs(throughput)`` in both cases -- and if anything
    the negative form is the more dependable estimate of the two, since
    the wipe can never finish ahead of it. Dividing by the signed value
    instead yields a *negative duration*, which is not merely a cosmetic
    wrong number: it cancels ``duration_mirror_seconds`` in
    ``compute_move_cost()`` and silently disables section 7.3's
    ``max_single_move_duration`` rejection and ``verify-storages``'
    cooldown warning. Found by replaying a real bundle whose three LVM
    storages all carry ``saferemove_throughput -1073741824``.
    """
    if not throughput_bytes_per_sec:
        return None
    return disk_bytes / abs(throughput_bytes_per_sec)


def compute_move_durations_seconds(
    size_bytes: int,
    source_saferemove: bool,
    source_throughput_bytes_per_sec: float | None,
    migration: MigrationConfig,
) -> tuple[float, float]:
    """``(duration_mirror_d, duration_wipe_d)`` in seconds, section 7.1.

    Depends on the disk and its *source* storage only, never on the target: the
    mirror runs at ``migration.bwlimit_bytes_per_sec`` wherever it goes, and
    ``saferemove`` wipes the volume left behind. That is why whether a disk can
    move within ``migration.max_single_move_duration`` is known before any plan
    exists. The wipe is 0 when ``migration.account_saferemove_wipe`` is off,
    ``source_saferemove`` is false, or no throughput is known."""
    bwlimit = migration.bwlimit_bytes_per_sec
    mirror_seconds = size_bytes / bwlimit if bwlimit else 0.0
    wipe_seconds = None
    if migration.account_saferemove_wipe and source_saferemove:
        wipe_seconds = compute_wipe_duration_seconds(size_bytes, source_throughput_bytes_per_sec)
    return mirror_seconds, wipe_seconds or 0.0
