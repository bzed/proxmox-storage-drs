# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build the disk/storage/group model. See IMPLEMENTATION_PLAN.md sections
3.5/3.6/3.7/3.8/5.1/5.3 (C2)/11.4.

This module joins ``pve.py``'s API responses with the configured
``groups`` into the per-group `D`/`S` sets the rest of the engine (the load
model, the solver, the scheduler) consumes. It never touches the network
itself and never touches Prometheus -- it takes a already-constructed
:class:`~proxmox_storage_drs.pve.PveClient` and reads through it, once, per
section 3.5's "a per-run topology cache" (this whole module's output *is*
that cache; nothing here fetches twice).

It is also where every ``groups[].storages[].id`` written as a ``/…/``
pattern (section 11.4) gets expanded into the real storage ids it matches
in this cluster -- ``_expand_and_validate_groups`` and friends, below.
Nothing past that point (``D``/``S``, cooldown keys, `state.json`) ever
sees a pattern; every one of them is a real, expanded storage id by
construction.

Terminology, matching the plan exactly: ``D`` is *every* disk this module
places into a group, pinned or not (section 5.1's own definition: "movable
disks currently in the group" -- (C2) is what fixes some of their
placement variables, it does not remove them from ``D``). A disk this
module never sees at all (a stopped VM, which is never
considered, or a disk whose current storage is not in any configured group) is what
"foreign" (`Uˢᵉˣᵗ`, section 5.1.1) means -- not merely "excluded by name".
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

from proxmox_storage_drs.config import (
    Config,
    FreeSpaceValue,
    GroupConfig,
    MigrationConfig,
    StorageConfig,
    is_storage_pattern,
    storage_pattern_text,
)
from proxmox_storage_drs.durations import compute_move_durations_seconds
from proxmox_storage_drs.exceptions import TopologyError
from proxmox_storage_drs.pve import PveClient
from proxmox_storage_drs.state import State, active_disk_cooldowns, empty_state
from proxmox_storage_drs.units import format_bytes, format_duration_seconds

logger = logging.getLogger(__name__)

# Section 3.5's disk-key regex, verbatim. Every bus counts (AGENTS.md section
# 6 domain rule 8) -- a regex that only matched scsi* would silently
# mis-account capacity.
DISK_KEY_RE = re.compile(
    r"^(?:ide[0-3]|sata[0-5]|scsi(?:[0-9]|[12][0-9]|30)|virtio(?:[0-9]|1[0-5])"
    r"|efidisk0|tpmstate0|unused\d+)$"
)

# PVE's own config-file size suffixes (section 3.5's `size=512G`): binary
# units without an explicit "i", unlike this project's own units.py, which
# is for *our* config file, not for parsing PVE's. Kept as a fallback only --
# GET /storage/{s}/content is the authoritative size (section 3.5), used
# whenever it has an entry for the volume.
_PVE_CONFIG_SIZE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([KMGT])$")

# Section 3.5: "falling back to the storage type's default (raw for LVM,
# qcow2 for directory storages, raw for ZFS zvols)".
_DEFAULT_FORMAT_BY_STORAGE_TYPE = {
    "lvm": "raw",
    "lvmthin": "raw",
    "zfspool": "raw",
    "rbd": "raw",
    "iscsi": "raw",
    "iscsidirect": "raw",
    "dir": "qcow2",
    "nfs": "qcow2",
    "cifs": "qcow2",
    "cephfs": "qcow2",
    "pbs": "raw",  # never holds `images`; content-listed only for completeness
}

# Section 5.3 (C2): "s cannot hold the disk's format." Block/LUN-backed
# storage types have no image container of their own -- a volume *is* a raw
# block device on the array -- so they can only ever hold `raw`. File-backed
# storage types hold a disk as a regular file and support the qemu-img
# formats PVE offers for them. This is the same type partition
# `_DEFAULT_FORMAT_BY_STORAGE_TYPE` already draws (its "raw" entries here are
# raw-only; its "qcow2" entries gain qcow2/vmdk alongside raw) -- one
# classification of "is this storage type block- or file-backed", not two --
# with one exception: ordinary (non-thin) `lvm`. PVE 9.2 added snapshot
# support there by formatting the LV itself as a qcow2 image instead of using
# it raw (section 3.5's `approximate-size` note has the full mechanism), so a
# qcow2 volume is a real, live state on that storage type and (C2) must treat
# it as eligible, not just raw. `lvmthin` needs no such carve-out -- its
# snapshots are native LVM-thin COW, never qcow2-on-the-LV.
_ALLOWED_FORMATS_BY_STORAGE_TYPE: dict[str, frozenset[str]] = {
    "lvm": frozenset({"raw", "qcow2"}),
    "lvmthin": frozenset({"raw"}),
    "zfspool": frozenset({"raw"}),
    "rbd": frozenset({"raw"}),
    "iscsi": frozenset({"raw"}),
    "iscsidirect": frozenset({"raw"}),
    "dir": frozenset({"raw", "qcow2", "vmdk"}),
    "nfs": frozenset({"raw", "qcow2", "vmdk"}),
    "cifs": frozenset({"raw", "qcow2", "vmdk"}),
    "cephfs": frozenset({"raw", "qcow2"}),
    "pbs": frozenset(),  # never holds `images` -- (C2)'s content-list rule already excludes it
}


def parse_pve_config_size_bytes(value: str) -> int | None:
    """Parse a `size=` value from a VM config line, e.g. ``"512G"``.

    Returns ``None`` if it does not match -- callers fall back further, or
    treat the disk's size as unknown, rather than raising: this is only a
    fallback for when ``GET /storage/{s}/content`` (authoritative, section
    3.5) has no entry for the volume.
    """
    match = _PVE_CONFIG_SIZE_RE.match(value)
    if not match:
        return None
    number, suffix = match.groups()
    factor = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}[suffix]
    return round(float(number) * factor)


def parse_disk_spec(value: str) -> tuple[str, str, dict[str, str]]:
    """Split a VM config disk value into ``(storage_id, volume_name, params)``.

    E.g. ``"san-a:vm-101-disk-0,size=512G,iothread=1"`` ->
    ``("san-a", "vm-101-disk-0", {"size": "512G", "iothread": "1"})``.
    """
    head, _, rest = value.partition(",")
    storage_id, _, volume_name = head.partition(":")
    params: dict[str, str] = {}
    for part in rest.split(","):
        if not part:
            continue
        key, sep, val = part.partition("=")
        if sep:
            params[key] = val
    return storage_id, volume_name, params


def _split_tags(raw: str) -> set[str]:
    """PVE tags as returned by `cluster/resources`: semicolon-separated,
    with comma tolerated defensively since older tooling used it."""
    if not raw:
        return set()
    normalized = raw.replace(",", ";")
    return {tag.strip() for tag in normalized.split(";") if tag.strip()}


def format_disk_id(disk_key: str, vm_name: str) -> str:
    """Human-readable disk identifier for CLI/log output, built from a
    `Disk.key`/`disk_key` string ("vmid:device") plus the VM's name:
    "name(vmid):device", e.g. "puppet001(102):scsi0". Never used in place of
    `disk_key` itself -- that stays the machine-readable identity/dict-key
    everywhere (state.json, JSON output's `disk_key` field, solver/scheduler
    internals); this is for display only."""
    vmid, _, device = disk_key.partition(":")
    return f"{vm_name}({vmid}):{device}"


@dataclass(frozen=True, slots=True)
class Disk:
    """One movable-or-pinned disk in `D` for its group. Section 5.1."""

    key: str  # "vmid:device", e.g. "101:scsi0" -- section 11.2's state.json key shape
    vmid: int
    device: str
    vm_name: str
    node: str
    size_bytes: int
    current_storage: str
    format: str
    pinned_reason: str | None  # None means movable (d in D^mov, section 5.3 (C3))
    # The disk line's parsed ``size=`` (section 5.3.2's ``z_d^cfg``); 0 when the line carries
    # none, which `disk_size_on()` treats as "no larger than the listed size".
    config_size_bytes: int = 0

    @property
    def display_id(self) -> str:
        """Human-readable form of `key` for output, e.g. "puppet001(101):scsi0"."""
        return format_disk_id(self.key, self.vm_name)


@dataclass(frozen=True, slots=True)
class Storage:
    """One storage in a group, with the data section 5.3's constraints need."""

    id: str
    capability_weight: float
    reserve_factor: float
    capacity_bytes: int
    used_bytes: int
    foreign_used_bytes: int  # U^ext, section 5.1.1
    saferemove: bool
    saferemove_throughput_bytes_per_sec: float | None
    # soft_s / hard_s (section 5.3.1), resolved per storage at run start:
    # plain byte constants, already through pattern-inheritance, percent
    # conversion -- nothing
    # downstream (reserve.py, the solver, the scheduler, execute.py's live
    # re-check) ever looks at free_space config again.
    free_space_soft_bytes: int
    free_space_hard_bytes: int
    # Section 5.3 (C2): storage type from `GET /storage` (never guessed),
    # and the disk formats it can hold, both needed to fix x_{d,s}=0 for an
    # ineligible pair.
    storage_type: str
    allowed_formats: frozenset[str]
    # Where each half of the pair came from, spelled for ``verify-storages``
    # (section 3.5) and nothing else -- display-only, never consulted by the
    # solver, the scheduler or execute.py. Empty for a hand-built Storage.
    free_space_soft_source: str = ""
    free_space_hard_source: str = ""
    # Section 5.3.2: the format a disk moved onto this storage must arrive in
    # (``"raw"``/``"qcow2"``), or None to keep the source's format. Resolved
    # through literal-beats-pattern like every per-storage option.
    enforce_format: str | None = None
    enforce_format_source: str = ""
    # ``exclude.storages`` (section 5.3 (C2)): the storage still holds its disks and still
    # counts in every sum, but it neither sends nor receives. Its disks are pinned (see
    # `_pin_reason`) and `storage_accepts_incoming` refuses it as a destination.
    excluded: bool = False


@dataclass(frozen=True, slots=True)
class Group:
    """One storage group: section 5's independent optimization unit."""

    name: str
    storages: tuple[Storage, ...]
    disks: tuple[Disk, ...]  # every d in D for this group, pinned or not
    # Section 5.3.3's ``T`` (``snapshot_reserve.split_vm_footprint``) resolved to bytes; None
    # means the split rule is off for this group (which is also what every Group built
    # without it means).
    split_vm_footprint_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class PatternExpansion:
    """One ``/…/`` storage pattern entry and what it matched this run
    (section 11.4). Carried on :class:`Topology` for ``verify-storages``
    (section 3.5) to print, and logged at INFO as it is computed --
    "which storages a pattern matches is a property of the cluster, not of
    the file", so the expansion is always visible, never silent.
    """

    group_name: str
    pattern: str  # the raw ``/…/`` entry, e.g. ``"/san-.*/"``
    matched_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Topology:
    """The whole cluster's worth of groups, as seen by this run.

    By the time anything reaches ``groups``, every ``/…/`` storage pattern
    (section 11.4) has already been expanded into real storage ids --
    ``pattern_expansions`` is the record of that expansion, kept only for
    logging/display, never consulted by any later stage.
    """

    groups: tuple[Group, ...]
    warnings: tuple[str, ...]
    pattern_expansions: tuple[PatternExpansion, ...] = ()
    unmanaged_storage_ids: tuple[str, ...] = ()


def _resolve_reserve_factor(storage_cfg: StorageConfig, config: Config) -> float:
    if storage_cfg.reserve_factor is not None:
        return storage_cfg.reserve_factor
    return config.snapshot_reserve.factor


def _resolve_free_space_value(value: FreeSpaceValue, capacity_bytes: int) -> int:
    """Section 5.3.1: an absolute value is used as written; a percentage is
    ``round(C_s * N / 100)`` against *this storage's own* capacity -- "a
    tenth of the LUN free" is one policy applied per storage, not one
    number shared by a whole group."""
    if value.absolute_bytes is not None:
        return value.absolute_bytes
    assert value.percent is not None
    return round(capacity_bytes * value.percent / 100.0)


@dataclass(frozen=True, slots=True)
class ResolvedFreeSpace:
    """One storage's resolved ``soft_s``/``hard_s`` and where each came from
    (section 5.3.1, section 3.5's ``verify-storages``). The two ``*_source``
    strings are display-only."""

    soft_bytes: int
    hard_bytes: int
    soft_source: str
    hard_source: str


def _free_space_source(value: FreeSpaceValue, level: str, capacity_bytes: int) -> str:
    """``level`` (global / storage entry / pattern ``/re/``), plus the
    percent-to-bytes conversion when the value was written as a percentage."""
    if value.percent is None:
        return level
    return f"{level}, {value.percent:g}% of {format_bytes(capacity_bytes)}"


def _free_space_level(storage_value: FreeSpaceValue | None, entry_level: str) -> str:
    return "global" if storage_value is None else entry_level


def _resolve_free_space(
    storage_cfg: StorageConfig,
    entry_level: str,
    config: Config,
    capacity_bytes: int,
) -> ResolvedFreeSpace:
    """Section 5.3.1: resolve ``soft_s``/``hard_s`` for one storage.

    The mandated order -- inheritance, then percent-to-bytes conversion, then
    section 11.1's two hard rules against the resolved values.

    Raises :class:`TopologyError` for either hard rule; both need ``C_s``,
    so -- like section 11.4's pattern rules -- they live here, once the
    cluster inventory is loaded, not in ``config.py``. A null ``hard`` (the
    global default) resolves to ``soft_s``, so the requirement stays charged
    on every in-flight state (section 8.1).

    ``entry_level`` names the config entry that supplied a per-storage
    value -- ``"storage entry"`` or ``"pattern /re/"`` -- for the
    provenance strings only.
    """
    soft_value = storage_cfg.free_space_soft
    soft_level = _free_space_level(soft_value, entry_level)
    if soft_value is None:
        soft_value = config.free_space.soft
    soft_written = _resolve_free_space_value(soft_value, capacity_bytes)

    hard_value = storage_cfg.free_space_hard
    hard_level = _free_space_level(hard_value, entry_level)
    if hard_value is None:
        hard_value = config.free_space.hard
    # ``None`` here is the *global* null -- "no dip below soft".
    hard_written = (
        None if hard_value is None else _resolve_free_space_value(hard_value, capacity_bytes)
    )

    if hard_written is not None and hard_written > soft_written:
        raise TopologyError(
            f"storage {storage_cfg.id!r}: free_space.hard ({hard_written} bytes) exceeds "
            f"its resolved free_space.soft ({soft_written} bytes) -- a floor above the "
            "requirement would make every plan for a compliant storage infeasible"
        )
    if soft_written >= capacity_bytes:
        raise TopologyError(
            f"storage {storage_cfg.id!r}: free_space.soft resolves to {soft_written} bytes, "
            f"not less than its capacity ({capacity_bytes} bytes) -- a requirement no disk "
            "could ever leave room for"
        )

    soft_bytes = soft_written
    soft_source = _free_space_source(soft_value, soft_level, capacity_bytes)
    if hard_written is None:
        # Section 5.3.1: ``hard: null`` means ``hard_s = soft_s``.
        return ResolvedFreeSpace(soft_bytes, soft_bytes, soft_source, "= soft (no dip)")
    assert hard_value is not None
    return ResolvedFreeSpace(
        soft_bytes,
        hard_written,
        soft_source,
        _free_space_source(hard_value, hard_level, capacity_bytes),
    )


def _entry_level(group_cfg: GroupConfig, storage_id: str) -> str:
    """Which entry of ``group_cfg.storages`` supplied this expanded storage's
    per-storage options: a literal entry (which always wins over a pattern,
    section 11.4) or the ``/…/`` pattern that matched it."""
    for entry in group_cfg.storages:
        if entry.id == storage_id:
            return "storage entry"
    for entry in group_cfg.storages:
        if is_storage_pattern(entry.id) and re.fullmatch(
            storage_pattern_text(entry.id), storage_id
        ):
            return f"pattern {entry.id}"
    return "storage entry"


def _pick_active_node(storage_id: str, storage_resources: list[dict[str, Any]]) -> str:
    """Any node reporting this (shared) storage as available. Section 3.5's
    node-scoped status/content calls need one concrete node even for a
    cluster-wide shared storage; capacity (`status`) and the *set* of
    volids (`content`) are the same from any node (verified against a live
    cluster), but a content item's own `size` is not always -- see
    `_needed_content_node_pairs()` below for the case that finds. Prefers a
    node reporting `status: "available"` over one that merely lists the
    storage, so a node that happens to have it configured but currently
    unreachable is not picked first when a working one exists.
    """
    candidates = [r for r in storage_resources if r.get("storage") == storage_id]
    candidates.sort(key=lambda r: r.get("status") != "available")
    for resource in candidates:
        node = resource.get("node")
        if isinstance(node, str):
            return node
    raise TopologyError(f"storage {storage_id!r} is not reported active on any node")


def _match_pattern_entries(
    group: GroupConfig, sorted_storage_ids: list[str], active_ids: set[str]
) -> tuple[dict[str, StorageConfig], list[PatternExpansion]]:
    """Match every ``/…/`` entry in ``group`` against the cluster's storage
    ids (section 11.4: ``re.fullmatch``, case-sensitive -- the pattern must
    match the *entire* id).

    Returns ``by_id``: storage id -> the pattern's effective
    :class:`StorageConfig` (``id`` rewritten to the real storage id) for
    every storage some pattern in this group matched, and one
    :class:`PatternExpansion` per pattern entry. Raises
    :class:`TopologyError` if a pattern matches zero storages -- handled
    exactly like a literal id that does not exist, since a typo is the
    likelier cause -- if a matched storage is not in ``active_ids`` (has a
    definition but is reported by no node, e.g. disabled -- REVIEW.md
    U-01: a literal reference to such a storage hits the same wall in
    ``_pick_active_node``, but with a message naming a storage the operator
    actually wrote; a pattern can pull one in without the operator ever
    typing its name, so this is caught here instead, with a message that
    names the pattern) -- or if two patterns in the same group match the
    same storage, where which entry's options should apply would be
    arbitrary.
    """
    by_id: dict[str, StorageConfig] = {}
    claimed_by: dict[str, str] = {}
    expansions: list[PatternExpansion] = []
    for storage_cfg in group.storages:
        if not is_storage_pattern(storage_cfg.id):
            continue
        matcher = re.compile(storage_pattern_text(storage_cfg.id))
        matched = [sid for sid in sorted_storage_ids if matcher.fullmatch(sid)]
        expansions.append(
            PatternExpansion(
                group_name=group.name, pattern=storage_cfg.id, matched_ids=tuple(matched)
            )
        )
        if not matched:
            raise TopologyError(
                f"group {group.name!r} storage pattern {storage_cfg.id!r} matches no "
                "storage in this cluster"
            )
        for sid in matched:
            if sid not in active_ids:
                raise TopologyError(
                    f"group {group.name!r} storage pattern {storage_cfg.id!r} matched "
                    f"storage {sid!r}, which no node reports active in this cluster "
                    "(disabled?) -- narrow the pattern so it no longer matches it"
                )
            other = claimed_by.get(sid)
            if other is not None and other != storage_cfg.id:
                raise TopologyError(
                    f"group {group.name!r}: storage {sid!r} is matched by two patterns, "
                    f"{other!r} and {storage_cfg.id!r} -- which entry's options should "
                    "apply would be arbitrary"
                )
            claimed_by[sid] = storage_cfg.id
            by_id[sid] = StorageConfig(
                id=sid,
                capability_weight=storage_cfg.capability_weight,
                reserve_factor=storage_cfg.reserve_factor,
                free_space_soft=storage_cfg.free_space_soft,
                free_space_hard=storage_cfg.free_space_hard,
                enforce_format=storage_cfg.enforce_format,
            )
    return by_id, expansions


def _expand_group(
    group: GroupConfig,
    definitions_by_id: dict[str, dict[str, Any]],
    storage_resources: list[dict[str, Any]],
) -> tuple[tuple[StorageConfig, ...], list[PatternExpansion], list[str]]:
    """Expand one group's ``storages[]`` into the real storages it names
    (section 11.4).

    Literal entries are validated exactly as before patterns existed --
    must exist, must have ``images`` in their content list (section 11.1:
    fatal, not a warning, since a typo should not silently exclude a
    storage). A literal entry always wins over a pattern that also matches
    its storage: pattern as the default, literal as the documented
    exception. Pattern-matched storages do *not* get that same
    content-type check -- an operator who names a storage explicitly gets
    a hard error for a typo, but a pattern that happens to pick up an
    unusable LUN is a balance-quality concern, not a safety one ((C2)
    still keeps any disk from ever landing there); see section 11.4's
    closing note. The not-``shared`` warning, unlike the content check, is
    computed once over the *final* expanded set below, uniformly for every
    storage regardless of whether a literal or a pattern named it
    (REVIEW.md U-03: a warning is not the typo-safety concern the content
    check is, so there is no reason for a pattern match to stay quiet
    about it the way it deliberately does for content).
    """
    sorted_ids = sorted(definitions_by_id)
    active_ids: set[str] = {
        r["storage"] for r in storage_resources if isinstance(r.get("storage"), str)
    }
    by_id, expansions = _match_pattern_entries(group, sorted_ids, active_ids)
    for storage_cfg in group.storages:
        if is_storage_pattern(storage_cfg.id):
            continue
        definition = definitions_by_id.get(storage_cfg.id)
        if definition is None:
            raise TopologyError(
                f"group {group.name!r} references storage {storage_cfg.id!r}, "
                "which does not exist in this cluster"
            )
        content_types = {c.strip() for c in definition.get("content", "").split(",")}
        if "images" not in content_types:
            raise TopologyError(
                f"group {group.name!r} storage {storage_cfg.id!r} does not have "
                f"'images' in its content list ({sorted(content_types)}); "
                "it can never hold a VM disk"
            )
        by_id[storage_cfg.id] = storage_cfg  # a literal entry always overrides a pattern match

    for sid in sorted(by_id):
        enforced = by_id[sid].enforce_format
        storage_type = str(definitions_by_id[sid].get("type", ""))
        if enforced is not None and enforced not in _allowed_formats(storage_type):
            raise TopologyError(
                f"group {group.name!r} storage {sid!r}: enforce_format {enforced!r} cannot be "
                f"honoured, a {storage_type!r} storage holds only "
                f"{sorted(_allowed_formats(storage_type))} (section 5.3.2)"
            )
    if len(by_id) < 2:
        raise TopologyError(
            f"group {group.name!r} matches only {len(by_id)} storage(s) after pattern "
            "expansion; a group needs at least 2 to balance"
        )
    warnings = [
        f"group {group.name!r} storage {sid!r} is not marked shared; migrations may only "
        "work for VMs already on its node"
        for sid in sorted(by_id)
        if not definitions_by_id[sid].get("shared")
    ]
    expanded = tuple(by_id[sid] for sid in sorted(by_id))
    return expanded, expansions, warnings


def _check_cross_group_uniqueness(expanded_by_group: dict[str, tuple[StorageConfig, ...]]) -> None:
    """No storage may end up in two groups after expansion (section 11.4 --
    the same rule section 11.1 already applies to literal ids). A disk's
    group would otherwise be ambiguous. Literal-vs-literal collisions are
    already caught at config load time (``config._check_group_storage_membership``);
    this is what additionally catches a pattern in one group and a literal
    -- or another pattern -- in another matching the very same real
    storage, which config.py cannot see without the cluster's inventory.
    """
    owner: dict[str, str] = {}
    for group_name, storages in expanded_by_group.items():
        for storage_cfg in storages:
            other = owner.get(storage_cfg.id)
            if other is not None and other != group_name:
                raise TopologyError(
                    f"storage {storage_cfg.id!r} is matched by both group {other!r} "
                    f"and group {group_name!r} after pattern expansion"
                )
            owner[storage_cfg.id] = group_name


def _expand_and_validate_groups(
    groups: tuple[GroupConfig, ...],
    definitions_by_id: dict[str, dict[str, Any]],
    storage_resources: list[dict[str, Any]],
) -> tuple[dict[str, tuple[StorageConfig, ...]], tuple[PatternExpansion, ...], list[str]]:
    """Section 11.4: expand every group's ``storages[]`` against the live
    cluster and validate the result. Returns the expanded storages per
    group, every pattern's expansion (for logging and ``verify-storages``),
    and non-fatal warnings.
    """
    expanded_by_group: dict[str, tuple[StorageConfig, ...]] = {}
    all_expansions: list[PatternExpansion] = []
    warnings: list[str] = []
    for group in groups:
        expanded, expansions, group_warnings = _expand_group(
            group, definitions_by_id, storage_resources
        )
        expanded_by_group[group.name] = expanded
        all_expansions.extend(expansions)
        warnings.extend(group_warnings)
    _check_cross_group_uniqueness(expanded_by_group)
    for expansion in all_expansions:
        logger.debug(
            "group %s: storage pattern %s matched %s",
            expansion.group_name,
            expansion.pattern,
            ", ".join(expansion.matched_ids),
            extra={
                "event": "storage_pattern_expanded",
                "group": expansion.group_name,
                "pattern": expansion.pattern,
                "matched_ids": list(expansion.matched_ids),
            },
        )
    return expanded_by_group, tuple(all_expansions), warnings


def _default_format(storage_type: str) -> str:
    return _DEFAULT_FORMAT_BY_STORAGE_TYPE.get(storage_type, "raw")


def _allowed_formats(storage_type: str) -> frozenset[str]:
    """Section 5.3 (C2): the disk formats ``storage_type`` can hold. An
    unrecognised type falls back to ``{"raw"}`` -- the same conservative
    default ``_default_format`` uses, and the safe side for a type this
    module has never seen: rejecting an unfamiliar format as an eligible
    target is a balance-quality cost, landing a qcow2 disk on a storage
    that cannot actually hold it is a broken move."""
    return _ALLOWED_FORMATS_BY_STORAGE_TYPE.get(storage_type, frozenset({"raw"}))


#: The pin reason for a small disk that has nothing to follow (section 5.3
#: (C8)): every disk of its VM in this group is below
#: ``migration.tiny_disk_bytes``.
LONE_SMALL_DISK_REASON = (
    "small disk with no larger disk of its VM in this group (migration.tiny_disk_bytes)"
)

#: Prefix of :func:`pin_overlong_disks`'s reason. ``cli.py`` matches it for its action hint.
OVERLONG_PIN_REASON_PREFIX = "move too long: mirror and wipe take"

#: How many unreferenced volumes a section 3.7 pin reason names before it
#: says "and N more" -- the reason is repeated on every disk of the VM.
_UNREFERENCED_VOLUMES_SHOWN = 2


def is_small_disk(disk: Disk, tiny_disk_bytes: int) -> bool:
    """Below ``migration.tiny_disk_bytes`` (bytes): section 5.4's `D^big`
    complement, and section 5.3 (C8)'s "small disk". ``tiny_disk_bytes = 0``
    makes no disk small, which switches (C8) off entirely."""
    return disk.size_bytes < tiny_disk_bytes


def larger_vm_disks(group: Group, disk: Disk, tiny_disk_bytes: int) -> tuple[Disk, ...]:
    """The disks of ``disk``'s VM in ``group`` that are *not* small --
    pinned ones included, since a pinned larger disk still anchors where a
    small one may go (it may stay with it). Disks of the same VM in other
    groups are never included: a group is planned on its own, and nothing
    ever moves between groups."""
    return tuple(
        d for d in group.disks if d.vmid == disk.vmid and not is_small_disk(d, tiny_disk_bytes)
    )


def small_disk_placement_ok(
    group: Group,
    disk: Disk,
    target_storage_id: str,
    storage_of: Callable[[Disk], str],
    tiny_disk_bytes: int,
) -> bool:
    """Section 5.3 (C8): a small disk ends a plan either where it is now,
    or on a storage where at least one larger disk of its VM *in this group*
    ends it (under ``storage_of``). Always true for a disk that is not
    small.

    This is what keeps a sub-64-MiB EFI or TPM disk from being moved on its
    own -- for balance it carries no load worth moving, and as a reserve
    "repair" it frees under a MiB of a shortfall that may be hundreds of
    GiB, while splitting it from its VM. Moving *with* the VM, or rejoining
    a VM already split, stays allowed. The one implementation both solver
    backends and the exhaustive fixture generator mirror (AGENTS.md
    section 5)."""
    if not is_small_disk(disk, tiny_disk_bytes):
        return True
    return _follows(
        disk, target_storage_id, larger_vm_disks(group, disk, tiny_disk_bytes), storage_of
    )


def _follows(
    disk: Disk,
    target_storage_id: str,
    larger: Iterable[Disk],
    storage_of: Callable[[Disk], str],
) -> bool:
    return target_storage_id == disk.current_storage or any(
        storage_of(d) == target_storage_id for d in larger
    )


def small_disks_follow_their_vm(
    group: Group, storage_of: Callable[[Disk], str], tiny_disk_bytes: int
) -> bool:
    """(C8) for every small disk of ``group`` at the assignment
    ``storage_of`` encodes -- the whole-assignment form the heuristic uses
    to discard a candidate, since moving a *larger* disk away can break
    the rule for a small one that followed it earlier. One pass over the
    group per call (the heuristic calls this for every candidate it
    scores), not one per small disk."""
    if tiny_disk_bytes <= 0:
        return True
    larger_by_vmid: dict[int, list[Disk]] = {}
    small: list[Disk] = []
    for d in group.disks:
        if is_small_disk(d, tiny_disk_bytes):
            small.append(d)
        else:
            larger_by_vmid.setdefault(d.vmid, []).append(d)
    return all(
        _follows(d, storage_of(d), larger_by_vmid.get(d.vmid, ()), storage_of) for d in small
    )


def pin_lone_small_disks(disks: Iterable[Disk], tiny_disk_bytes: int) -> tuple[Disk, ...]:
    """Pin, with :data:`LONE_SMALL_DISK_REASON`, every otherwise-movable
    small disk whose VM has no larger disk in the same group (``disks`` is
    one group's disk list). (C8) would already hold such a disk in place --
    it has nothing to follow -- but a pin is what ``show-load``/``explain``
    report, so the operator sees *why* it never moves. Order is preserved."""
    disks = tuple(disks)
    vmids_with_larger = {d.vmid for d in disks if not is_small_disk(d, tiny_disk_bytes)}
    return tuple(
        (
            replace(d, pinned_reason=LONE_SMALL_DISK_REASON)
            if d.pinned_reason is None
            and is_small_disk(d, tiny_disk_bytes)
            and d.vmid not in vmids_with_larger
            else d
        )
        for d in disks
    )


def pin_overlong_disks(
    disks: Iterable[Disk], storages: Iterable[Storage], migration: MigrationConfig
) -> tuple[Disk, ...]:
    """Pin every otherwise-movable disk whose move (mirror plus wipe, section 7.1)
    would take longer than ``migration.max_single_move_duration``. Section 5.3 (C2).

    The limit depends on the disk and its current storage only, so it is known
    before the solve and has to be applied there. Applied afterwards, it removes
    one move from a finished plan whose other moves were chosen because that disk
    was leaving: on a real cluster a 5.37 TiB disk was planned off a 52 % full
    storage and refused, while the disks meant to take its place still moved in.
    Order is preserved; an existing pin keeps its own reason."""
    storages_by_id = {s.id: s for s in storages}
    limit_seconds = migration.max_single_move_duration_seconds
    pinned: list[Disk] = []
    for disk in disks:
        source = storages_by_id[disk.current_storage]
        move_seconds = sum(
            compute_move_durations_seconds(
                disk.size_bytes,
                source.saferemove,
                source.saferemove_throughput_bytes_per_sec,
                migration,
            )
        )
        if disk.pinned_reason is None and move_seconds > limit_seconds:
            reason = (
                f"{OVERLONG_PIN_REASON_PREFIX} {format_duration_seconds(move_seconds)}, over "
                f"migration.max_single_move_duration ({format_duration_seconds(limit_seconds)})"
            )
            disk = replace(disk, pinned_reason=reason)
        pinned.append(disk)
    return tuple(pinned)


def storage_accepts_format(storage: Storage, disk_format: str) -> bool:
    """Section 5.3 (C2): can ``disk_format`` land on ``storage`` at all?
    The one place this question is answered -- both solver backends call
    it to fix ``x_{d,s} = 0`` for an ineligible pair (AGENTS.md section 5)."""
    return disk_format in storage.allowed_formats


def storage_accepts_incoming(storage: Storage) -> bool:
    """Section 5.3 (C2): may any disk move *onto* ``storage``? ``False`` for a storage named in
    ``exclude.storages``. The one place this is answered -- the heuristic (single, swap, VM
    relocation and repair moves), both MILP backends and the split gate all call it, so an
    excluded storage is never a destination (AGENTS.md section 5). The disks already on an
    excluded storage are pinned in `build_topology`; this is the other half of "never move
    onto or off"."""
    return not storage.excluded


#: Device whose volume is never converted (section 5.3.2): swtpm state is raw, and whether PVE
#: would convert or refuse a ``format=`` move of it is not verified.
TPM_STATE_DEVICE = "tpmstate0"

_QCOW2_LVM_HEADROOM_BYTES = 8 << 20


def qcow2_lvm_allocation_bytes(virtual_bytes: int) -> int:
    """Upper bound on the LV ``alloc_image`` creates for a ``qcow2`` volume of ``virtual_bytes``
    on an ``lvm`` storage (section 5.3.2).

    PVE sizes that LV with ``qemu-img measure``'s ``fully-allocated`` figure, i.e. the virtual
    size plus the image's own metadata, so it is larger than ``size=``. With the default 64 KiB
    clusters (the plugin passes no ``cluster_size`` for a non-backed volume) the metadata is one
    8-byte L2 entry and one 2-byte refcount entry per cluster, about 0.015 % of the size. This
    bound charges 0.0244 % (``size / 4096``) plus 8 MiB for the header, the L1 and refcount
    tables and extent rounding: at or above what qemu reports, never below -- the direction
    AGENTS.md section 6 requires. It is a bound, not a prediction.
    """
    return virtual_bytes + -(-virtual_bytes // 4096) + _QCOW2_LVM_HEADROOM_BYTES


def target_format(disk: Disk, storage: Storage) -> str:
    """Section 5.3.2's ``phi(d, s)``: the format ``disk`` would have on ``storage``.

    ``storage.enforce_format`` for a move onto an enforcing storage, otherwise the disk's own
    format. A disk already on ``storage``, and a ``tpmstate0``, keep theirs: enforcement never
    creates a move and never touches TPM state."""
    if (
        storage.enforce_format is None
        or storage.id == disk.current_storage
        or disk.device == TPM_STATE_DEVICE
    ):
        return disk.format
    return storage.enforce_format


def disk_size_on(disk: Disk, storage: Storage) -> int:
    """Section 5.3.2's ``z_{d,s}``, in bytes: what ``disk`` occupies when placed on ``storage``.

    ``disk.size_bytes`` for a disk that stays or arrives in its own format. A move that changes
    the format is charged at ``max(size_bytes, config_size_bytes)`` (PVE allocates a new volume
    of the target kind), and, when it produces a ``qcow2`` volume on an ``lvm`` storage, at least
    :func:`qcow2_lvm_allocation_bytes` of that. With no ``enforce_format`` anywhere this is
    ``size_bytes`` identically."""
    if target_format(disk, storage) == disk.format:
        return disk.size_bytes
    size = max(disk.size_bytes, disk.config_size_bytes)
    if storage.enforce_format == "qcow2" and storage.storage_type == "lvm":
        size = max(size, qcow2_lvm_allocation_bytes(size))
    return size


def nonconforming_disks(storage: Storage, disks: Iterable[Disk]) -> tuple[int, int]:
    """``(count, bytes)`` of the disks on ``storage`` whose format is not its ``enforce_format``
    (section 5.3.2) -- what ``verify-storages`` reports. Not a violation: enforcement only applies
    to moves, so this is how far the storage is from its policy. A ``tpmstate0`` is exempt and
    never counted; ``(0, 0)`` when the storage enforces nothing."""
    if storage.enforce_format is None:
        return 0, 0
    bad = [
        d
        for d in disks
        if d.current_storage == storage.id
        and d.device != TPM_STATE_DEVICE
        and d.format != storage.enforce_format
    ]
    return len(bad), sum(d.size_bytes for d in bad)


def _disk_snapshot_or_orphan_reason(
    vmid: int,
    disk_specs: dict[str, tuple[str, str, dict[str, str]]],
    real_snapshots: list[dict[str, Any]],
    content_by_storage: dict[str, list[dict[str, Any]]],
) -> str | None:
    """Section 3.7: pin every disk of a VM that has a real snapshot, or an
    unreferenced companion volume (a volume-chain member or an orphan) on
    any storage its own disks reference. Returns a human-readable reason,
    or None.
    """
    if real_snapshots:
        return f"{SNAPSHOT_PIN_REASON_PREFIX}{len(real_snapshots)})"

    # Name the volume(s): an orphan does not appear anywhere else the
    # operator looks (not in the VM config, not in the plan's disk list),
    # so a reason that only says "an unreferenced volume exists" sends them
    # hunting through every storage listing by hand (section 3.7 item 3).
    referenced_volids = {f"{storage}:{name}" for storage, name, _ in disk_specs.values()}
    unreferenced: set[str] = set()
    for storage_id in {storage for storage, _name, _params in disk_specs.values()}:
        for item in content_by_storage.get(storage_id, ()):
            volid = item.get("volid")
            if item.get("vmid") == vmid and volid not in referenced_volids:
                unreferenced.add(str(volid))
    if not unreferenced:
        return None
    names = sorted(unreferenced)
    shown = ", ".join(names[:_UNREFERENCED_VOLUMES_SHOWN])
    if len(names) > _UNREFERENCED_VOLUMES_SHOWN:
        shown += f" and {len(names) - _UNREFERENCED_VOLUMES_SHOWN} more"
    return f"{COMPANION_PIN_REASON_PREFIX} {shown} (snapshot chain or orphan)"


#: Prefixes of the two pin reasons section 3.7 specifies. `is_snapshot_pin_reason()` and the
#: per-pin action hint in `cli.py` both match on them, so the text lives in one place.
SNAPSHOT_PIN_REASON_PREFIX = "snapshots present ("
COMPANION_PIN_REASON_PREFIX = "unreferenced companion volume"


def is_snapshot_pin_reason(reason: str | None) -> bool:
    """Section 3.7: is ``reason`` a pin from a real snapshot or an unreferenced companion
    volume? The group of pins the section 3.7 warning reports, and no other pin."""
    return reason is not None and reason.startswith(
        (SNAPSHOT_PIN_REASON_PREFIX, COMPANION_PIN_REASON_PREFIX)
    )


def pending_disk_reasons(pending: list[dict[str, Any]]) -> dict[str, str]:
    """Section 3.8: which disk device keys in ``GET .../pending`` (section
    3.5's :meth:`~proxmox_storage_drs.pve.PveClient.vm_pending`) carry an
    unapplied pending change, and why -- device -> pin reason, for every
    entry whose ``key`` matches :data:`DISK_KEY_RE` and carries a
    ``"pending"`` field (an edited value, not yet in effect) or a truthy
    ``"delete"`` field (queued for removal, not yet removed). A key with
    neither -- the common case, and every non-disk key regardless -- is
    already fully in effect and is not returned.

    Public (unlike the sibling ``_pin_reason``/``_disk_snapshot_or_orphan_reason``
    helpers) because `execute.py`'s `_preflight()` re-check needs the exact
    same parsing immediately before issuing a move (section 9.2 step 6) --
    one implementation, per AGENTS.md section 5, rather than a second copy
    of what counts as "pending" drifting out of sync with this one."""
    reasons: dict[str, str] = {}
    for item in pending:
        key = item.get("key")
        if not isinstance(key, str) or not DISK_KEY_RE.match(key):
            continue
        if item.get("delete"):
            reasons[key] = "pending deletion (unapplied)"
        elif "pending" in item:
            reasons[key] = "pending config change (unapplied)"
    return reasons


@dataclass(frozen=True, slots=True)
class _ClusterData:
    """Everything fetched before the per-VM join, gathered in one place so
    the join itself (`_join_vm_disks`) takes one argument bundle (plus
    `content_by_node`, the per-`(node, storage)` fetch a later commit added
    alongside it) rather than eight separate parameters."""

    storage_group_of: dict[str, str]
    definitions_by_id: dict[str, dict[str, Any]]
    content_by_id: dict[str, list[dict[str, Any]]]
    status_by_id: dict[str, dict[str, Any]]
    expanded_by_group: dict[str, tuple[StorageConfig, ...]]
    active_node_of: dict[str, str]


def _fetch_cluster_data(
    client: PveClient, config: Config
) -> tuple[_ClusterData, list[str], tuple[PatternExpansion, ...]]:
    definitions_by_id = {d["storage"]: d for d in client.storage_definitions()}
    # storage_resources() is fetched exactly once here, never per-storage --
    # section 3.5's whole point in specifying a per-run cache. Needed
    # *before* expansion too (section 11.4/REVIEW.md U-01): a pattern must
    # not be able to silently pull in a storage no node reports active.
    storage_resources = client.storage_resources()
    expanded_by_group, pattern_expansions, warnings = _expand_and_validate_groups(
        config.groups, definitions_by_id, storage_resources
    )
    storage_group_of = {
        storage_cfg.id: group_name
        for group_name, storages in expanded_by_group.items()
        for storage_cfg in storages
    }

    active_node_of = {sid: _pick_active_node(sid, storage_resources) for sid in storage_group_of}
    content_by_id = {
        sid: client.storage_content(active_node_of[sid], sid) for sid in storage_group_of
    }
    status_by_id = {
        sid: client.storage_status(active_node_of[sid], sid) for sid in storage_group_of
    }
    data = _ClusterData(
        storage_group_of=storage_group_of,
        definitions_by_id=definitions_by_id,
        content_by_id=content_by_id,
        status_by_id=status_by_id,
        expanded_by_group=expanded_by_group,
        active_node_of=active_node_of,
    )
    return data, warnings, pattern_expansions


def _pin_reason(
    *,
    vm_excluded: bool,
    disk_excluded: bool,
    snapshot_reason: str | None,
    pending_reason: str | None,
    cooldown_remaining_seconds: float,
    lock: str | None,
    device: str,
    include_unused_disks: bool,
    storage_excluded: bool = False,
) -> str | None:
    """Section 5.3 (C2)'s pin conditions, in the order the plan lists them
    -- the first that applies is reported; a disk can only have one
    reason. ``cooldown_remaining_seconds`` (``> 0`` means still pinned) is
    a precomputed value, not a `state.State` lookup done here -- this
    function stays a pure decision over already-resolved flags, exactly
    like `snapshot_reason` already is, per AGENTS.md section 5 ("one
    implementation" of the cooldown-expiry arithmetic itself lives in
    `state.cooldown_remaining_seconds()`, not duplicated here).

    ``pending_reason`` (section 3.8) is this one disk's own entry from
    `pending_disk_reasons()`, unlike every other parameter here which is
    either VM-wide or already per-disk in the caller's loop -- passed
    through rather than recomputed so this function stays the same kind of
    pure decision over already-resolved flags as the rest of it."""
    if vm_excluded:
        return "excluded by config"
    if disk_excluded:
        return "excluded by config (exclude.disks)"
    if storage_excluded:
        return "excluded by config (exclude.storages)"
    if snapshot_reason is not None:
        return snapshot_reason
    if pending_reason is not None:
        return pending_reason
    if cooldown_remaining_seconds > 0:
        return (
            f"cooldown: moved recently, {format_duration_seconds(cooldown_remaining_seconds)} "
            "left on gates.cooldown_per_disk"
        )
    if lock:
        return f"locked: {lock}"
    if device.startswith("unused") and not include_unused_disks:
        return "excluded: unused disk (exclude.include_unused_disks=false)"
    return None


def content_item_size(item: Mapping[str, Any]) -> tuple[int, bool] | None:
    """One content-listing entry's size in bytes and whether it is exact, or
    ``None`` when the entry carries neither field -- the one place the
    ``size`` -> ``approximate-size`` fallback order lives, shared by the
    planning-time join here and by ``execute.py``'s live provisioned-use
    read (AGENTS.md section 5).

    ``size`` is PVE's exact figure. ``approximate-size`` is the storage
    plugin's own estimate where an exact one is expensive to determine (see
    :func:`_resolve_disk_size_and_format`), so the returned flag is ``False``
    for it and each caller decides how loudly to say so. What ``None``
    means is the caller's call too: a disk here falls back to the VM
    config's ``size=``, a foreign volume is skipped with a warning, and
    the live re-check refuses to start the move."""
    if "size" in item:
        return int(item["size"]), True
    if "approximate-size" in item:
        return int(item["approximate-size"]), False
    return None


def _resolve_disk_size_and_format(
    key: str,
    vm_name: str,
    volid: str,
    storage_id: str,
    params: dict[str, str],
    content_items: list[dict[str, Any]],
    data: _ClusterData,
) -> tuple[int, str, str | None]:
    """Section 3.5: content listing is authoritative; the config's own
    `size=` is only a last-resort fallback, flagged with a warning when
    used -- for the volume being altogether absent from the listing, or
    (rarer, but seen on a live cluster: a storage plugin can list a volid
    with no `size` key at all, not just a falsy one) present but missing
    its own size. `size`-less content items can still carry
    `approximate-size` -- PVE's own estimate for storage plugins where an
    exact size is expensive to determine -- which is preferred ahead of the
    VM config, since it is still a live figure from the storage plugin
    rather than a static one supplied at disk-attach time and never
    revisited. Format is trusted from the content item whenever one exists,
    regardless of which size field (if any) it carries -- format is an
    independent field, and there is no VM-config fallback for it the way
    there is for size.

    ``content_items`` is the caller's job to pick, not this function's: for
    a VM's own disk it is that VM's own node's content listing
    (`_needed_content_node_pairs()`), never the storage's single
    `_pick_active_node()` pick, which is the one this function used before
    -- confirmed against a live cluster (a PVE 9.2+ feature): an inactive
    qcow2-on-shared-LVM volume reports only `approximate-size` from a node
    that has not activated its LV, while the node actually running the VM
    -- which PVE always activates the LV on -- reports the real `size`.
    Querying any other node's view for this VM's own disk would silently
    settle for the approximate figure when the exact one was available one
    call away."""
    content_item = next((c for c in content_items if c.get("volid") == volid), None)
    storage_type = data.definitions_by_id[storage_id].get("type", "")
    disk_format = (content_item.get("format") if content_item else None) or _default_format(
        storage_type
    )
    sized = content_item_size(content_item) if content_item is not None else None
    if sized is not None:
        listed_bytes, exact = sized
        if exact:
            return listed_bytes, disk_format, None
        warning = (
            f"{format_disk_id(key, vm_name)}: {volid!r} has no exact size= in "
            f"{storage_id!r}'s content listing; using its approximate-size instead"
        )
        return listed_bytes, disk_format, warning
    gap = "not found in" if content_item is None else "has no size= or approximate-size in"
    size_bytes = parse_pve_config_size_bytes(params.get("size", "")) or 0
    warning = (
        f"{format_disk_id(key, vm_name)}: {volid!r} {gap} {storage_id!r}'s content listing; "
        "using the VM config's own size= instead, which can be stale if the volume was "
        "resized outside Proxmox"
    )
    return size_bytes, disk_format, warning


def _disk_specs_from_config(
    raw_config: dict[str, Any],
) -> dict[str, tuple[str, str, dict[str, str]]]:
    """Every disk device key in one VM's raw config, parsed into
    ``(storage_id, volume_name, params)`` -- section 3.5's bus
    enumeration, with CD-ROM media excluded (never a real disk). Shared
    between the join itself (`_join_vm_disks`) and the pre-pass
    (`_needed_content_node_pairs`) that figures out which ``(node,
    storage)`` content listings are worth fetching before the join runs,
    so the two never risk parsing a VM's disks two different ways."""
    disk_specs: dict[str, tuple[str, str, dict[str, str]]] = {}
    for device, value in raw_config.items():
        if not DISK_KEY_RE.match(device):
            continue
        storage_id, volume_name, params = parse_disk_spec(value)
        if params.get("media") == "cdrom":
            continue  # section 3.5: ISO/empty/cloudinit media -- never in D
        disk_specs[device] = (storage_id, volume_name, params)
    return disk_specs


@dataclass(frozen=True, slots=True)
class _VmFetch:
    """One VM's network-fetched data, before the join. Section 3.5/P-02:
    the fetch itself (this dataclass's construction, `_fetch_vm`) is what
    runs concurrently across `config.proxmox.read_workers` threads; the join
    that follows (`_join_vm_disks`) is pure and stays single-threaded so
    `disks_by_group`/`referenced_volids`/`warnings` never need locking."""

    resource: dict[str, Any]
    raw_config: dict[str, Any]
    real_snapshots: list[dict[str, Any]]
    pending: list[dict[str, Any]]


def _fetch_vm(client: PveClient, resource: dict[str, Any]) -> _VmFetch:
    """The three per-VM network calls (section 3.5/3.8), with nothing else --
    this is the unit `ThreadPoolExecutor` runs concurrently."""
    vmid = int(resource["vmid"])
    node = resource["node"]
    raw_config = client.vm_config(node, vmid)
    real_snapshots = [s for s in client.vm_snapshots(node, vmid) if s.get("name") != "current"]
    pending = client.vm_pending(node, vmid)
    return _VmFetch(
        resource=resource, raw_config=raw_config, real_snapshots=real_snapshots, pending=pending
    )


def _needed_content_node_pairs(
    fetched: list[_VmFetch], storage_group_of: dict[str, str]
) -> set[tuple[str, str]]:
    """``(node, storage_id)`` pairs worth their own dedicated content
    listing fetch: every managed storage a VM has a disk on, paired with
    *that VM's own node* -- not `_pick_active_node()`'s pick for the
    storage as a whole. Ungrouped storages are excluded: their content is
    never used (`_join_vm_disks` warns and skips those disks before ever
    resolving a size)."""
    pairs: set[tuple[str, str]] = set()
    for fetch in fetched:
        node = fetch.resource.get("node")
        if not isinstance(node, str):
            continue
        for storage_id, _volume_name, _params in _disk_specs_from_config(fetch.raw_config).values():
            if storage_id in storage_group_of:
                pairs.add((node, storage_id))
    return pairs


def _join_vm_disks(
    config: Config,
    fetch: _VmFetch,
    data: _ClusterData,
    content_by_node: dict[tuple[str, str], list[dict[str, Any]]],
    disks_by_group: dict[str, list[Disk]],
    referenced_volids: dict[str, set[str]],
    warnings: list[str],
    cooldowns_by_group: dict[str, dict[str, float]],
) -> None:
    """Join one already-fetched VM's disks into `disks_by_group`, appending
    any warnings (ungrouped disks, unauthoritative sizes) in place. Pure
    (no network I/O) so `build_topology` can run it single-threaded, in
    cluster-resource order, right after the concurrent fetch phase --
    keeping `disks_by_group`/`warnings` ordering identical to a fully
    sequential run regardless of `config.proxmox.read_workers`.

    ``content_by_node`` is ``build_topology()``'s pre-fetched ``(node,
    storage_id) -> content listing`` map (`_needed_content_node_pairs()`):
    every storage this VM's own disks reference is guaranteed a listing
    keyed by *this VM's own node* in there, not just the storage's single
    `_pick_active_node()` pick -- see `_resolve_disk_size_and_format()` for
    why that distinction matters.

    ``cooldowns_by_group`` is ``build_topology()``'s one-time-per-group
    ``state.active_disk_cooldowns()`` result (bare ``vmid:device`` ->
    seconds remaining), computed once up front rather than re-read from
    `state.State` per disk here."""
    resource = fetch.resource
    raw_config = fetch.raw_config
    vmid = int(resource["vmid"])
    node = resource["node"]
    vm_name = raw_config.get("name", resource.get("name", str(vmid)))
    lock = raw_config.get("lock")  # section 9.3: config carries it, no extra call needed
    tags = _split_tags(resource.get("tags", ""))
    vm_excluded = vmid in set(config.exclude.vmids) or bool(tags & set(config.exclude.tags))

    disk_specs = _disk_specs_from_config(raw_config)

    snapshot_reason = _disk_snapshot_or_orphan_reason(
        vmid, disk_specs, fetch.real_snapshots, data.content_by_id
    )
    pending_reasons = pending_disk_reasons(fetch.pending)
    excluded_disk_keys = set(config.exclude.disks)
    excluded_storage_ids = set(config.exclude.storages)

    for device, (storage_id, volume_name, params) in disk_specs.items():
        key = f"{vmid}:{device}"
        group_name = data.storage_group_of.get(storage_id)
        if group_name is None:
            # Section 5.3 (C2): unmanaged, not in any D, reported for
            # visibility so an omission from `groups` is not silent.
            warnings.append(
                f"{format_disk_id(key, vm_name)} is on storage {storage_id!r}, which is not in "
                "any configured group -- ungrouped, not managed"
            )
            continue

        volid = f"{storage_id}:{volume_name}"
        referenced_volids[storage_id].add(volid)
        content_items = content_by_node.get((node, storage_id), data.content_by_id[storage_id])
        size_bytes, disk_format, size_warning = _resolve_disk_size_and_format(
            key, vm_name, volid, storage_id, params, content_items, data
        )
        if size_warning:
            warnings.append(size_warning)

        pinned_reason = _pin_reason(
            vm_excluded=vm_excluded,
            disk_excluded=key in excluded_disk_keys,
            snapshot_reason=snapshot_reason,
            pending_reason=pending_reasons.get(device),
            cooldown_remaining_seconds=cooldowns_by_group.get(group_name, {}).get(key, 0.0),
            lock=lock,
            device=device,
            include_unused_disks=config.exclude.include_unused_disks,
            storage_excluded=storage_id in excluded_storage_ids,
        )

        disks_by_group[group_name].append(
            Disk(
                key=key,
                vmid=vmid,
                device=device,
                vm_name=vm_name,
                node=node,
                size_bytes=size_bytes,
                current_storage=storage_id,
                format=disk_format,
                pinned_reason=pinned_reason,
                config_size_bytes=parse_pve_config_size_bytes(params.get("size", "")) or 0,
            )
        )


def _build_storages(
    group_cfg: GroupConfig,
    config: Config,
    data: _ClusterData,
    referenced_volids: dict[str, set[str]],
    warnings: list[str],
) -> tuple[Storage, ...]:
    storages: list[Storage] = []
    for storage_cfg in data.expanded_by_group[group_cfg.name]:
        sid = storage_cfg.id
        definition = data.definitions_by_id[sid]
        status = data.status_by_id[sid]
        if config.snapshot_reserve.count_foreign_volumes:
            foreign_bytes = 0
            for item in data.content_by_id[sid]:
                if item.get("volid") in referenced_volids[sid]:
                    continue
                sized = content_item_size(item)
                if sized is not None:
                    # `approximate-size` is the same fallback tier
                    # _resolve_disk_size_and_format uses: PVE's own
                    # estimate, preferred over dropping the volume
                    # entirely.
                    foreign_bytes += sized[0]
                else:
                    # Same content-listing gap _resolve_disk_size_and_format
                    # guards against, but a foreign volume has no VM config
                    # to fall back to for a size -- skip it (undercounting
                    # the reserve here, the opposite of that function's
                    # conservative direction) and say so loudly, rather
                    # than crash.
                    warnings.append(
                        f"{sid!r}: foreign volume {item.get('volid', '?')!r} has no size= or "
                        "approximate-size in its content listing entry; not counted toward the "
                        "snapshot reserve, which may therefore be an undercount"
                    )
        else:
            foreign_bytes = 0
        # Kept exactly as PVE reports it, sign included: the value is a
        # `cstream -t` argument whose sign selects the throttling mode, not
        # the rate (section 7.1), and `verify-storages --json` reports it
        # verbatim so an operator can match it against their storage.cfg.
        # Every consumer of it goes through
        # `durations.compute_wipe_duration_seconds()`, which is where the
        # magnitude is taken -- do not normalize it here.
        throughput = definition.get("saferemove_throughput")
        capacity_bytes = int(status["total"])
        free_space = _resolve_free_space(
            storage_cfg, _entry_level(group_cfg, sid), config, capacity_bytes
        )
        storage_type = str(definition.get("type", ""))
        storages.append(
            Storage(
                id=sid,
                capability_weight=storage_cfg.capability_weight,
                reserve_factor=_resolve_reserve_factor(storage_cfg, config),
                capacity_bytes=capacity_bytes,
                used_bytes=int(status["used"]),
                foreign_used_bytes=foreign_bytes,
                saferemove=bool(definition.get("saferemove", False)),
                saferemove_throughput_bytes_per_sec=(
                    float(throughput) if throughput is not None else None
                ),
                free_space_soft_bytes=free_space.soft_bytes,
                free_space_hard_bytes=free_space.hard_bytes,
                storage_type=storage_type,
                allowed_formats=_allowed_formats(storage_type),
                free_space_soft_source=free_space.soft_source,
                free_space_hard_source=free_space.hard_source,
                enforce_format=storage_cfg.enforce_format,
                enforce_format_source=(
                    _entry_level(group_cfg, sid) if storage_cfg.enforce_format else ""
                ),
                excluded=sid in config.exclude.storages,
            )
        )
    return tuple(storages)


def _build_group(
    group_cfg: GroupConfig,
    config: Config,
    data: _ClusterData,
    disks_by_group: Mapping[str, list[Disk]],
    referenced_volids: dict[str, set[str]],
    warnings: list[str],
) -> Group:
    """One group's storages and disks, with the group-level pins of (C2) applied:
    these need the group's other disks or its storages, unlike `_pin_reason()`'s."""
    storages = _build_storages(group_cfg, config, data, referenced_volids, warnings)
    disks = pin_lone_small_disks(disks_by_group[group_cfg.name], config.migration.tiny_disk_bytes)
    return Group(
        name=group_cfg.name,
        storages=storages,
        disks=pin_overlong_disks(disks, storages, config.migration),
        split_vm_footprint_bytes=config.snapshot_reserve.split_vm_footprint_bytes,
    )


def build_topology(
    client: PveClient,
    config: Config,
    state: State | None = None,
    now: datetime | None = None,
) -> Topology:
    """Build the whole cluster's :class:`Topology` for this run.

    One pass: every read call this needs is made exactly once, in the order
    section 3.5 lists them, and the result is handed to every later stage
    (the load model, the solver, the scheduler) rather than re-fetched.

    ``state``/``now`` are section 5.3 (C2)'s "``d`` is within its per-disk
    cooldown -> also pin to current": ``state`` defaults to
    ``state.empty_state()`` (no cooldowns recorded, matching every call
    site until `execute.py` writes any), and ``now`` defaults to the real
    current time -- an explicit parameter, per `.agents/testing.md`'s
    "inject the clock", since this function is already a real I/O boundary
    (like `metrics.py`'s own `time.time()` calls) that a test can override
    without monkeypatching a module-global clock.
    """
    if state is None:
        state = empty_state()
    if now is None:
        now = datetime.now(timezone.utc)
    data, warnings, pattern_expansions = _fetch_cluster_data(client, config)

    disks_by_group: dict[str, list[Disk]] = {group.name: [] for group in config.groups}
    referenced_volids: dict[str, set[str]] = {sid: set() for sid in data.storage_group_of}
    cooldowns_by_group: dict[str, dict[str, float]] = {
        group.name: active_disk_cooldowns(
            state, group.name, config.gates.cooldown_per_disk_seconds, now
        )
        for group in config.groups
    }

    considered: list[dict[str, Any]] = []
    for resource in client.vm_resources():
        if resource.get("type") != "qemu":
            continue  # section 3.5 scopes this tool to QEMU VMs only, never LXC
        if resource.get("status") != "running":
            # Never fetched, never movable (section 3.5): a stopped VM's disks stay put
            # whatever violation they cause. ``exclude.stopped: false`` is refused at load.
            continue
        considered.append(resource)

    # REVIEW.md P-02: `config.proxmox.read_workers` bounds a thread pool for
    # the per-VM fetch (section 3.5's "no batch config endpoint, so
    # concurrency is the only lever"), not for the join that follows --
    # `Executor.map` returns results in `considered`'s order even though the
    # fetches themselves complete out of order, so the join phase below sees
    # exactly the same per-VM order a sequential run would, keeping
    # `disks_by_group`/`warnings` ordering (and so `show-load`'s output)
    # independent of `read_workers` and of thread scheduling.
    if considered:
        with ThreadPoolExecutor(max_workers=max(1, config.proxmox.read_workers)) as pool:
            fetched = list(pool.map(lambda resource: _fetch_vm(client, resource), considered))
    else:
        fetched = []

    # A content listing's own `size` for a given volume is only reliable
    # from the node actually running that volume's VM (section 3.5: PVE
    # activates a qcow2-on-shared-LVM volume's LV on that node, and only
    # an active LV's exact size is cheap to read back) -- `_pick_active_node`'s
    # single pick above is not guaranteed to be that node. Fetch every
    # `(node, storage)` pair this run's VMs actually need beyond what that
    # pick already covers, concurrently, the same way the per-VM fetch
    # above is.
    content_by_node: dict[tuple[str, str], list[dict[str, Any]]] = {
        (data.active_node_of[sid], sid): data.content_by_id[sid] for sid in data.storage_group_of
    }
    extra_pairs = sorted(
        _needed_content_node_pairs(fetched, data.storage_group_of) - set(content_by_node)
    )
    if extra_pairs:
        with ThreadPoolExecutor(max_workers=max(1, config.proxmox.read_workers)) as pool:
            fetched_content = list(
                pool.map(lambda pair: client.storage_content(pair[0], pair[1]), extra_pairs)
            )
        content_by_node.update(zip(extra_pairs, fetched_content))

    for fetch in fetched:
        _join_vm_disks(
            config,
            fetch,
            data,
            content_by_node,
            disks_by_group,
            referenced_volids,
            warnings,
            cooldowns_by_group,
        )

    groups = tuple(
        _build_group(group_cfg, config, data, disks_by_group, referenced_volids, warnings)
        for group_cfg in config.groups
    )
    # Section 11.4: the same "ungrouped, not managed" visibility (C2) gives
    # per-disk warnings above, but at the storage level and independent of
    # whether any disk currently happens to be on it.
    unmanaged_storage_ids = tuple(sorted(set(data.definitions_by_id) - set(data.storage_group_of)))
    return Topology(
        groups=groups,
        warnings=tuple(warnings),
        pattern_expansions=pattern_expansions,
        unmanaged_storage_ids=unmanaged_storage_ids,
    )
