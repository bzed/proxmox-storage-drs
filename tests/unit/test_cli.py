# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI argument parsing and dispatch. See proxmox_storage_drs/cli.py."""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ContextManager

import pytest
import yaml

from proxmox_storage_drs import __version__, cli, collect, replay
from proxmox_storage_drs.config import MetricsConfig, ResolvedConfig, load_config
from proxmox_storage_drs.execute import MoveOutcome
from proxmox_storage_drs.forecast import ForecastReport
from proxmox_storage_drs.heuristic import ObjectiveBreakdown
from proxmox_storage_drs.loadmodel import DiskLoad, GroupLoad, StorageLoad
from proxmox_storage_drs.schedule import ScheduledMove
from proxmox_storage_drs.state import empty_state, load_state
from proxmox_storage_drs.topology import Disk, Group, PatternExpansion, Storage, Topology

MINIMAL_CONFIG = {
    "schema_version": 1,
    "proxmox": {"host": "pve01.example.com", "auth": {"username": "drs@pve"}},
    "prometheus": {"url": "http://localhost:9090"},
    "groups": [{"name": "fc-tier1", "storages": [{"id": "san-a"}, {"id": "san-b"}]}],
}


def write_config(tmp_path: Path, **overrides: object) -> Path:
    data = {**MINIMAL_CONFIG, **overrides}
    path = tmp_path / "drs.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


class _FakeClient(str):
    """The ``"fake-client"`` sentinel every ``build_pve_client`` mock in
    this file returns, subclassed just enough to also answer
    ``node_names()`` -- ``cli._resolve_node_selector_for_run()`` calls that
    on whatever ``build_pve_client`` produced. A plain ``str`` subclass
    rather than a new type entirely: every existing
    ``client == "fake-client"`` assertion (and every direct
    ``cli._run_auto_group("fake-client", ...)`` call) keeps working
    unchanged, since this compares and hashes identically to the base
    string. Empty by default -- no test here relies on a real node list,
    only on the selector-building call getting *something* back instead of
    an ``AttributeError``, which resolves to the same ``None`` selector."""

    def node_names(self) -> list[str]:
        return []

    def outage_tolerance(self, seconds: float) -> ContextManager[None]:
        return nullcontext()


FAKE_CLIENT = _FakeClient("fake-client")


def _fake_build_topology(topology: Topology) -> object:
    """A ``cli.build_topology`` stand-in that ignores the ``state``/``now``
    cooldown parameters entirely -- every test that only cares about the
    topology itself uses this, so a future parameter added to the real
    function does not require updating every call site by hand."""

    def build(client: object, cfg: object, state: object = None, now: object = None) -> Topology:
        return topology

    return build


# ------------------------------------------------------- node-scoping selector


class _NodeNamesClient:
    """A ``PveClient`` stand-in exposing ``node_names()`` -- enough for
    ``_resolve_node_selector_for_run()``'s branches. Raises if called when
    it should not be (an operator override set): a real PVE API round-trip
    in production, so a test asserting it was skipped needs it to actually
    blow up, not just go unasserted."""

    def __init__(self, names: list[str] | None = None, forbid_call: bool = False) -> None:
        self._names = names or []
        self._forbid_call = forbid_call

    def node_names(self) -> list[str]:
        if self._forbid_call:
            raise AssertionError("node_names() must not be called when already settled")
        return self._names


def test_resolve_node_selector_for_run_skips_the_api_call_when_overridden() -> None:
    resolved = MetricsConfig(extra_selector='cluster="mycluster"')
    client: Any = _NodeNamesClient(forbid_call=True)
    selector = cli._resolve_node_selector_for_run(client, resolved)
    assert selector == 'cluster="mycluster"'


def test_resolve_node_selector_for_run_defaults_to_the_node_list() -> None:
    client: Any = _NodeNamesClient(names=["pve02", "pve01"])
    selector = cli._resolve_node_selector_for_run(client, MetricsConfig())
    assert selector == 'nodename=~"pve01|pve02"'


def test_resolve_node_selector_for_run_is_none_when_neither_resolves() -> None:
    client: Any = _NodeNamesClient(names=[])
    assert cli._resolve_node_selector_for_run(client, MetricsConfig()) is None


# --------------------------------------------------------------------- --version


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version"]) == 0
    assert __version__ in capsys.readouterr().out


# --------------------------------------------------------------------- no command


def test_no_command_prints_usage_and_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == 2
    assert "usage:" in capsys.readouterr().err


def test_unknown_subcommand_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["not-a-real-command"])
    assert excinfo.value.code == 2


# --------------------------------------------------------------------- --manual


def test_manual_flag_uses_man_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fake_which(name: str) -> str | None:
        return "/usr/bin/man"

    def fake_run(cmd: list[str], check: bool = False) -> object:
        calls.append(cmd)

        class _Result:
            returncode = 0

        return _Result()

    monkeypatch.setattr("proxmox_storage_drs.cli.shutil.which", fake_which)
    monkeypatch.setattr("proxmox_storage_drs.cli.subprocess.run", fake_run)
    assert cli.main(["--manual"]) == 0
    assert calls == [["man", "pve-storage-drs"]]


def test_manual_falls_back_when_man_exits_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    # man(1) is installed but has no entry for us (e.g. running uninstalled).
    def fake_run(cmd: list[str], check: bool = False) -> object:
        class _Result:
            returncode = 1

        return _Result()

    monkeypatch.setattr("proxmox_storage_drs.cli.shutil.which", lambda name: "/usr/bin/man")
    monkeypatch.setattr("proxmox_storage_drs.cli.subprocess.run", fake_run)
    assert cli.main(["--manual"]) == 0


def test_manual_falls_back_when_man_is_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.shutil.which", lambda name: None)
    assert cli.main(["help"]) == 0
    out = capsys.readouterr().out
    assert "pve-storage-drs" in out.lower() or "PVE-STORAGE-DRS" in out


def test_manual_fallback_text_with_no_source_tree_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "Path", lambda *_a, **_k: Path("/nonexistent-root-only"))
    text = cli._fallback_manual_text()
    assert "not available" in text


# --------------------------------------------------------------------- --mode


def test_apply_mode_override_no_change_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        result = cli.apply_mode_override("dry-run", "dry-run")
    assert result == "dry-run"
    assert caplog.records == []


def test_apply_mode_override_escalation_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        result = cli.apply_mode_override("dry-run", "auto")
    assert result == "auto"
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING


def test_apply_mode_override_deescalation_is_info(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        result = cli.apply_mode_override("auto", "dry-run")
    assert result == "dry-run"
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.INFO


# --------------------------------------------------------------------- config errors


def test_missing_config_is_reported_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "nope.yaml"
    assert cli.main(["-c", str(missing), "plan"]) == 1
    assert "pve-storage-drs:" in capsys.readouterr().err


# --------------------------------------------------------------------- dispatch


def test_not_yet_implemented_handler_reports_the_command_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every real subcommand now has a real handler (``explain`` was the
    last one) so ``_make_not_yet_implemented_handler()`` is never reached
    through dispatch any more -- exercised directly instead, as the
    extension point it remains for the next new command
    (``docs/internals/40-cli-and-logging.md``)."""
    resolved = _resolved_config(tmp_path)
    handler = cli._make_not_yet_implemented_handler("some-future-command")
    assert handler(resolved, argparse.Namespace(), "dry-run") == 1
    err = capsys.readouterr().err
    assert "'some-future-command' is not implemented yet" in err


def test_drs_error_from_a_handler_is_reported_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.exceptions import DrsError

    def raising_handler(resolved: object, args: object, mode: str) -> int:
        raise DrsError("boom")

    monkeypatch.setitem(cli._COMMAND_HANDLERS, "apply", raising_handler)
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "apply"]) == 1
    assert "boom" in capsys.readouterr().err


def test_every_subcommand_is_registered() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["show-load"])
    assert args.command == "show-load"


def test_run_started_and_config_warnings_are_logged_at_info(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Section 2.3: ``run_started`` replaces ``config_loaded``, and a
    configuration advisory is INFO (a fact about a file, equally true every
    run) rather than a WARNING repeated every 15 minutes forever. Both are
    part of the audit trail, so both need ``-v`` to be seen -- see
    ``test_a_clean_read_only_run_is_silent`` for the other half of that."""
    # A payback_horizon under 30 days is the advisory this config triggers.
    path = write_config(tmp_path, migration={"payback_horizon": "7d"})
    cli.main(["-c", str(path), "-v", "--log-format", "json", "apply"])
    err_lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("{")]
    records = [json.loads(ln) for ln in err_lines]
    by_event = {r["event"]: r for r in records}
    assert "config_loaded" not in by_event
    assert by_event["run_started"]["command"] == "apply"
    assert by_event["run_started"]["config_sha256"]
    assert by_event["config_warning"]["level"] == "INFO"  # short payback_horizon
    # Emitted even though this run fails without a reachable cluster: "it
    # exited 1 having issued nothing" is exactly what the summary is for.
    assert by_event["run_summary"]["command"] == "apply"


def test_verify_metrics_dispatches_and_renders_human(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.metrics import Finding, VerifyMetricsReport

    fake_report = VerifyMetricsReport(
        findings=(Finding("info", "all good"),),
        sample_series={},
        coverage_by_disk={},
        observed_spacing_seconds=300.0,
        missing_disks_by_metric={},
    )
    monkeypatch.setattr("proxmox_storage_drs.cli.verify_metrics", lambda *a, **k: fake_report)
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "verify-metrics"]) == 0
    assert "all good" in capsys.readouterr().out


def test_verify_metrics_json_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.metrics import DiskKey, Finding, VerifyMetricsReport

    fake_report = VerifyMetricsReport(
        findings=(Finding("error", "bad"),),
        sample_series={},
        coverage_by_disk={DiskKey(101, "scsi0"): 0.9},
        observed_spacing_seconds=None,
        missing_disks_by_metric={},
    )
    monkeypatch.setattr("proxmox_storage_drs.cli.verify_metrics", lambda *a, **k: fake_report)
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--json", "verify-metrics"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["coverage_by_disk"] == {"101:scsi0": 0.9}


def _sample_topology() -> Topology:
    disks = (
        Disk(
            key="101:scsi0",
            vmid=101,
            device="scsi0",
            vm_name="web01",
            node="pve01",
            size_bytes=3 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
        Disk(
            key="102:scsi0",
            vmid=102,
            device="scsi0",
            vm_name="db01",
            node="pve01",
            size_bytes=2 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason="locked: backup",
        ),
    )
    storages = (
        Storage(
            id="san-a",
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=8 * (1 << 40),
            used_bytes=3 * (1 << 40),
            foreign_used_bytes=0,
            saferemove=True,
            saferemove_throughput_bytes_per_sec=10 * (1 << 20),
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        ),
        Storage(
            id="san-b",
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=8 * (1 << 40),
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
    group = Group(name="fc-tier1", storages=storages, disks=disks)
    return Topology(groups=(group,), warnings=("108:scsi0 is ungrouped, not managed",))


# --------------------------------------------------------------------- show-load


def _sample_group_load() -> GroupLoad:
    """Matches `_sample_topology()`'s two disks (both on san-a) and adds
    san-b as a second, idle-for-this-group storage -- one flagged disk so
    the flagged-disk rendering path is exercised by the same fixture."""
    return GroupLoad(
        group_name="fc-tier1",
        idle=False,
        average_utilization=2.25,
        disks=(
            DiskLoad(disk_key="101:scsi0", load=3.0, flagged_reason=None),
            DiskLoad(
                disk_key="102:scsi0",
                load=0.0,
                flagged_reason="sample coverage 40% is below window.min_coverage (80%); "
                "no last known load recorded",
            ),
        ),
        storages=(
            StorageLoad(storage_id="san-a", load=3.0, utilization=3.0),
            StorageLoad(storage_id="san-b", load=0.0, utilization=0.0),
        ),
    )


def _patch_show_load_deps(
    monkeypatch: pytest.MonkeyPatch, group_load: GroupLoad | Exception
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology", _fake_build_topology(_sample_topology())
    )

    def fake_compute_group_load(
        prom_client: object,
        metrics: object,
        window: object,
        load_weights: object,
        group: object,
        last_known_loads: object = None,
        node_selector: object = None,
        *,
        now: object = None,
    ) -> GroupLoad:
        if isinstance(group_load, Exception):
            raise group_load
        return group_load

    monkeypatch.setattr("proxmox_storage_drs.cli.compute_group_load", fake_compute_group_load)


def test_show_load_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_show_load_deps(monkeypatch, _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "show-load"]) == 0
    out = capsys.readouterr().out
    assert "Group fc-tier1" in out
    assert "web01(101):scsi0" in out
    assert "[pinned: locked: backup]" in out
    assert "reserve short by" in out or "reserve OK" in out
    assert "ungrouped" in out
    assert "L=3.00 u=3.00" in out  # san-a's StorageLoad
    # Section 5.1: the reserve shortfall is computed from the provisioned
    # sum (3 + 2 TiB of disks), so that is the headline figure; the pool's
    # own, lower `used` (3 TiB, as a thin pool would report) is shown
    # beside it instead of in its place.
    assert "san-a  provisioned 5.00 TiB/8.00 TiB (pool reports 3.00 TiB allocated)" in out
    # san-b: nothing provisioned, nothing allocated -- they agree, no note.
    assert "san-b  provisioned 0 B/8.00 TiB  " in out
    assert "ℓ 3.00" in out  # 101:scsi0's DiskLoad
    # Section 5.3.3: Z_s is named with the VM that drives it.
    assert "largest VM footprint 3.00 TiB = web01(101)" in out
    assert "db01(102):scsi0: sample coverage 40%" in out  # the flagged disk
    # san-a's reserve is violated in this fixture (see the json test's own
    # comment) -- the gate must show the reserve override, not imbalance.
    assert "Group fc-tier1 → ACT: reserve violated on san-a" in out


def test_show_load_json_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_show_load_deps(monkeypatch, _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--json", "show-load"]) == 0
    payload = json.loads(capsys.readouterr().out)
    group_payload = payload["groups"][0]
    assert group_payload["name"] == "fc-tier1"
    assert group_payload["load_computed"] is True
    assert group_payload["idle"] is False
    assert group_payload["load_error"] is None
    keys = {d["key"] for d in group_payload["disks"]}
    assert keys == {"101:scsi0", "102:scsi0"}
    disk_101 = next(d for d in group_payload["disks"] if d["key"] == "101:scsi0")
    assert disk_101["load"] == 3.0
    assert disk_101["load_flagged_reason"] is None
    disk_102 = next(d for d in group_payload["disks"] if d["key"] == "102:scsi0")
    assert disk_102["load_flagged_reason"] is not None
    gate = group_payload["gate"]
    assert gate["act"] is True
    assert gate["reserve_override"] is True
    assert gate["drift_fraction"] is None
    assert gate["imbalance_fraction"] is None
    assert "reserve violated on san-a" in gate["reason"]
    san_a = next(s for s in group_payload["storages"] if s["id"] == "san-a")
    # managed_used 3+2=5 TiB, largest=3 TiB, reserve=2.0*3=6 TiB, 5+6=11 > capacity 8 TiB.
    assert san_a["reserve_violated"] is True
    assert san_a["largest_footprint_bytes"] == 3 * (1 << 40)
    assert san_a["largest_footprint_vmid"] == 101
    assert group_payload["gate"]["split_vmid"] is None
    assert san_a["used_bytes"] == 3 * (1 << 40)  # the pool's own, allocated figure
    assert san_a["provisioned_used_bytes"] == 5 * (1 << 40)  # what the shortfall is computed from
    assert san_a["load"] == 3.0
    assert san_a["utilization"] == 3.0


def _patch_show_load_forecast(
    monkeypatch: pytest.MonkeyPatch, report: ForecastReport | None
) -> None:
    _patch_show_load_deps(monkeypatch, _sample_group_load())
    monkeypatch.setattr(
        "proxmox_storage_drs.cli._compute_group_load",
        lambda *_a, **_k: (_sample_group_load(), report),
    )


def test_show_load_says_when_its_loads_are_forecast_scaled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """REVIEW.md AM-01: forecast-scaled loads must not pass as measured ones."""
    _patch_show_load_forecast(monkeypatch, ForecastReport("holt_winters", True, 1.4, 2.3, 35, 4))
    assert cli.main(["-c", str(write_config(tmp_path)), "show-load"]) == 0
    out = capsys.readouterr().out.splitlines()
    header = next(i for i, line in enumerate(out) if line.startswith("Group fc-tier1"))
    assert out[header + 1].startswith("  forecast: holt_winters used")
    assert "35 disks scaled" in out[header + 1]


def test_show_load_says_when_the_forecast_was_not_used(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_show_load_forecast(monkeypatch, ForecastReport("holt_winters", False, 6.4, 6.0, 0, 39))
    assert cli.main(["-c", str(write_config(tmp_path)), "show-load"]) == 0
    assert "forecast: holt_winters not used" in capsys.readouterr().out


def test_show_load_json_carries_the_forecast_block(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    report = ForecastReport("holt_winters", True, 1.4, 2.3, 35, 4)
    _patch_show_load_forecast(monkeypatch, report)
    assert cli.main(["-c", str(write_config(tmp_path)), "--json", "show-load"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["groups"][0]["forecast"] == report.as_dict()


def test_show_load_under_the_quantile_model_prints_no_forecast(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_show_load_forecast(monkeypatch, None)
    assert cli.main(["-c", str(write_config(tmp_path)), "show-load"]) == 0
    assert "forecast" not in capsys.readouterr().out
    assert cli.main(["-c", str(write_config(tmp_path)), "--json", "show-load"]) == 0
    assert "forecast" not in json.loads(capsys.readouterr().out)["groups"][0]


def test_show_load_reports_a_pve_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.exceptions import PveApiError

    def raise_pve_error(
        client: object, cfg: object, state: object = None, now: object = None
    ) -> None:
        raise PveApiError("cluster unreachable")

    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr("proxmox_storage_drs.cli.build_topology", raise_pve_error)
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "show-load"]) == 1
    assert "cluster unreachable" in capsys.readouterr().err


def test_show_load_degrades_gracefully_on_a_metrics_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Prometheus outage must not hide the size/reserve report the rest of
    this command already has -- section 4's load is reported unavailable,
    not fatal."""
    from proxmox_storage_drs.exceptions import MetricsError

    _patch_show_load_deps(monkeypatch, MetricsError("connection refused"))
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "show-load"]) == 0
    out = capsys.readouterr().out
    assert "reserve short by" in out or "reserve OK" in out  # unaffected
    assert "per-disk load unavailable: connection refused" in out
    assert "Group fc-tier1\n" in out  # no gate verdict possible without a GroupLoad


def test_show_load_human_output_notes_an_idle_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    idle_load = GroupLoad(
        group_name="fc-tier1",
        idle=True,
        average_utilization=0.0,
        disks=(
            DiskLoad(disk_key="101:scsi0", load=0.0, flagged_reason=None),
            DiskLoad(disk_key="102:scsi0", load=0.0, flagged_reason=None),
        ),
        storages=(
            StorageLoad(storage_id="san-a", load=0.0, utilization=0.0),
            StorageLoad(storage_id="san-b", load=0.0, utilization=0.0),
        ),
    )
    _patch_show_load_deps(monkeypatch, idle_load)
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "show-load"]) == 0
    assert "idle: no measured I/O" in capsys.readouterr().out


def test_show_load_human_output_names_a_selector_matching_nothing_not_idle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """REVIEW.md W-06/W-07: the same all-zero GroupLoad as the idle test
    above, but with ``no_series_matched`` set -- the human output must name
    the scoping mismatch, not print "(idle: ...)"."""
    no_series_load = GroupLoad(
        group_name="fc-tier1",
        idle=True,
        average_utilization=0.0,
        disks=(
            DiskLoad(disk_key="101:scsi0", load=0.0, flagged_reason=None),
            DiskLoad(disk_key="102:scsi0", load=0.0, flagged_reason=None),
        ),
        storages=(
            StorageLoad(storage_id="san-a", load=0.0, utilization=0.0),
            StorageLoad(storage_id="san-b", load=0.0, utilization=0.0),
        ),
        no_series_matched=True,
    )
    _patch_show_load_deps(monkeypatch, no_series_load)
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "show-load"]) == 0
    out = capsys.readouterr().out
    assert "matched no series at all" in out
    assert "idle: no measured I/O" not in out


def test_show_load_json_reports_a_metrics_error_per_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.exceptions import MetricsError

    _patch_show_load_deps(monkeypatch, MetricsError("connection refused"))
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--json", "show-load"]) == 0
    payload = json.loads(capsys.readouterr().out)
    group_payload = payload["groups"][0]
    assert group_payload["load_computed"] is False
    assert group_payload["idle"] is None
    assert group_payload["load_error"] == "connection refused"
    assert group_payload["gate"] is None  # no GroupLoad to evaluate gates against
    disk_101 = next(d for d in group_payload["disks"] if d["key"] == "101:scsi0")
    assert "load" not in disk_101


# --------------------------------------------------------------------- state.json wiring


def _no_reserve_violation_topology() -> Topology:
    """Two storages, generously sized -- unlike `_sample_topology()`, no
    (C4)/(C5) violation anywhere, so the drift/imbalance gates (not the
    reserve override) are what actually decide act/no-act, which is what
    these tests need to isolate."""
    disks = (
        Disk(
            key="101:scsi0",
            vmid=101,
            device="scsi0",
            vm_name="a",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
        Disk(
            key="102:scsi0",
            vmid=102,
            device="scsi0",
            vm_name="b",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-b",
            format="raw",
            pinned_reason=None,
        ),
    )
    storages = tuple(
        Storage(
            id=sid,
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=100 * (1 << 40),
            used_bytes=1 * (1 << 40),
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        )
        for sid in ("san-a", "san-b")
    )
    return Topology(groups=(Group(name="fc-tier1", storages=storages, disks=disks),), warnings=())


def _imbalanced_group_load() -> GroupLoad:
    """san-a all the load, san-b none -- imbalance is 200% of `u*`, far
    above the default `gates.imbalance_threshold` (20%), so this group ACTs
    whenever the drift gate does not intervene first."""
    return GroupLoad(
        group_name="fc-tier1",
        idle=False,
        average_utilization=5.0,
        disks=(
            DiskLoad(disk_key="101:scsi0", load=10.0, flagged_reason=None),
            DiskLoad(disk_key="102:scsi0", load=0.0, flagged_reason=None),
        ),
        storages=(
            StorageLoad(storage_id="san-a", load=10.0, utilization=10.0),
            StorageLoad(storage_id="san-b", load=0.0, utilization=0.0),
        ),
    )


def test_show_load_acts_on_imbalance_when_there_is_no_state_json_yet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Baseline for the next test: with no `state.json` at all,
    `last_load` is `None`, the drift gate is skipped outright (section 6's
    own first-run rule), and this fixture's 200% imbalance triggers ACT."""
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        _fake_build_topology(_no_reserve_violation_topology()),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.compute_group_load",
        lambda *a, **k: _imbalanced_group_load(),
    )
    state_path = tmp_path / "state.json"
    path = write_config(tmp_path, state={"path": str(state_path)})
    assert cli.main(["-c", str(path), "show-load"]) == 0
    out = capsys.readouterr().out
    assert "ACT: imbalance" in out


def test_show_load_gate_reflects_real_drift_history_from_state_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same fixture as above, except `state.json` now records a
    `last_balance` identical to the current load -- zero drift -- which
    must suppress the ACT the imbalance alone would otherwise trigger.
    This is the actual behavioural payoff of state.py's wiring into
    `show-load`: the gate verdict now depends on real history, not
    `last_load=None` pretending every run is the first one ever."""
    from proxmox_storage_drs.state import LastBalance, State, save_state_atomic

    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        _fake_build_topology(_no_reserve_violation_topology()),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.compute_group_load",
        lambda *a, **k: _imbalanced_group_load(),
    )
    state_path = tmp_path / "state.json"
    save_state_atomic(
        str(state_path),
        State(
            last_balance=LastBalance(
                at="2026-09-05T00:00:00Z",
                load_vector={"fc-tier1:101:scsi0": 10.0, "fc-tier1:102:scsi0": 0.0},
            )
        ),
    )
    path = write_config(tmp_path, state={"path": str(state_path)})
    assert cli.main(["-c", str(path), "show-load"]) == 0
    out = capsys.readouterr().out
    assert "NO ACTION: drift" in out
    assert "below gates.drift_threshold" in out


def test_plan_gate_also_reflects_real_drift_history_from_state_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same drift-suppression scenario as `show-load`'s, through `plan` --
    the two commands share `_last_loads_by_group()`, not two independent
    readings of `state.json` (AGENTS.md section 5)."""
    from proxmox_storage_drs.state import LastBalance, State, save_state_atomic

    _patch_plan_deps(monkeypatch, _no_reserve_violation_topology(), _imbalanced_group_load())
    state_path = tmp_path / "state.json"
    save_state_atomic(
        str(state_path),
        State(
            last_balance=LastBalance(
                at="2026-09-05T00:00:00Z",
                load_vector={"fc-tier1:101:scsi0": 10.0, "fc-tier1:102:scsi0": 0.0},
            )
        ),
    )
    path = write_config(tmp_path, state={"path": str(state_path)})
    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert "NO ACTION: drift" in out
    assert "below gates.drift_threshold" in out


def test_plan_passes_active_storage_cooldowns_to_the_heuristic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_handle_plan()` must compute `state.active_storage_cooldowns()` for
    this group and pass it through to `run_heuristic()` -- checked by
    spying on the real function (still exercised, not replaced) rather
    than needing a full rebalancing scenario to observe the effect only
    indirectly."""
    from datetime import datetime, timedelta, timezone

    import proxmox_storage_drs.heuristic as heuristic_module
    from proxmox_storage_drs.state import Cooldowns, State, save_state_atomic, storage_state_key

    real_run_heuristic = heuristic_module.run_heuristic
    captured: dict[str, object] = {}

    def spy(*args: object, **kwargs: object) -> object:
        captured["cooldown_storages"] = kwargs.get(
            "cooldown_storages", args[4] if len(args) > 4 else frozenset()
        )
        return real_run_heuristic(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("proxmox_storage_drs.cli.run_heuristic", spy)
    _patch_plan_deps(monkeypatch, _sample_topology(), _sample_group_load())
    state_path = tmp_path / "state.json"
    # 30 minutes ago, relative to whenever this test actually runs -- cli.py
    # uses the real clock (datetime.now(timezone.utc)) for `now`, so this
    # timestamp cannot be a fixed literal without becoming flaky.
    recent = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    save_state_atomic(
        str(state_path),
        State(cooldowns=Cooldowns(storage={storage_state_key("fc-tier1", "san-b"): recent})),
    )
    # Pin the heuristic explicitly: this test is about cooldown plumbing
    # into `run_heuristic()`, not about `solver.backend: auto`'s own
    # dispatch -- when pulp genuinely is importable (the Debian
    # package build and CI's own apt-installed toolchain both install
    # coinor-cbc/python3-pulp deliberately, unlike the plain dev venv),
    # "auto" picks cbc and `run_heuristic()` is never called at all.
    path = write_config(tmp_path, state={"path": str(state_path)}, solver={"backend": "heuristic"})

    assert cli.main(["-c", str(path), "plan"]) == 0
    assert captured["cooldown_storages"] == frozenset({"san-b"})


# --------------------------------------------------------------------- verify-storages


def test_verify_storages_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology", _fake_build_topology(_sample_topology())
    )
    path = write_config(tmp_path, gates={"cooldown_per_storage": "1s"})
    assert cli.main(["-c", str(path), "verify-storages"]) == 0
    out = capsys.readouterr().out
    assert "san-a  saferemove=on" in out
    assert "largest VM footprint (Z_s): 3.00 TiB = web01(101)" in out
    assert "implied wipe time" in out
    assert "gates.cooldown_per_storage" in out  # 1s is far shorter than the implied wipe
    assert "san-b  saferemove=off" in out
    assert "no wipe-time check" in out


def test_verify_storages_json_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology", _fake_build_topology(_sample_topology())
    )
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--json", "verify-storages"]) == 0
    payload = json.loads(capsys.readouterr().out)
    san_a = next(s for s in payload["groups"][0]["storages"] if s["id"] == "san-a")
    assert san_a["saferemove"] is True
    # The snapshot reserve is computed from the footprint, the wipe from the largest disk.
    assert san_a["largest_footprint_vmid"] == 101
    assert san_a["largest_footprint_bytes"] == 3 * (1 << 40)
    assert san_a["largest_disk_bytes"] == 3 * (1 << 40)
    assert san_a["implied_wipe_seconds"] == pytest.approx(3 * (1 << 40) / (10 * (1 << 20)))
    san_b = next(s for s in payload["groups"][0]["storages"] if s["id"] == "san-b")
    assert san_b["implied_wipe_seconds"] is None


def test_verify_storages_reports_a_negative_saferemove_throughput_as_a_positive_wipe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Section 7.1's signed `saferemove_throughput`, end to end: the
    configured value is echoed back verbatim (so it can be matched against
    storage.cfg) while the duration derived from it is positive, and the
    two warnings that compare against it can fire again -- with the signed
    division they never could, since every wipe time came out negative."""
    topology = _sample_topology()
    san_a = topology.groups[0].storages[0]
    patched = Group(
        name=topology.groups[0].name,
        storages=(
            dataclasses.replace(san_a, saferemove_throughput_bytes_per_sec=-10.0 * (1 << 20)),
            topology.groups[0].storages[1],
        ),
        disks=topology.groups[0].disks,
    )
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        _fake_build_topology(Topology(groups=(patched,), warnings=())),
    )
    path = write_config(tmp_path, gates={"cooldown_per_storage": "1s"})
    assert cli.main(["-c", str(path), "--json", "verify-storages"]) == 0

    payload = json.loads(capsys.readouterr().out)
    out = next(s for s in payload["groups"][0]["storages"] if s["id"] == "san-a")
    assert out["saferemove_throughput_bytes_per_sec"] == -10.0 * (1 << 20)
    assert out["implied_wipe_seconds"] == pytest.approx(3 * (1 << 40) / (10 * (1 << 20)))
    assert out["cooldown_per_storage_too_short"] is True
    assert out["max_single_move_duration_too_short"] is True


def test_verify_storages_shows_where_each_free_space_half_came_from(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Section 3.5 / AH-04: the resolved pair is printed with its provenance,
    in both renderers."""
    base = _sample_topology()
    group = base.groups[0]
    storages = tuple(
        dataclasses.replace(
            storage,
            free_space_soft_source="global, 10% of 10.00 TiB",
            free_space_hard_source="= soft (no dip)",
        )
        for storage in group.storages
    )
    topology = dataclasses.replace(
        base, groups=(dataclasses.replace(group, storages=storages),) + base.groups[1:]
    )
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr("proxmox_storage_drs.cli.build_topology", _fake_build_topology(topology))
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "verify-storages"]) == 0
    out = capsys.readouterr().out
    assert "(global, 10% of 10.00 TiB)" in out
    assert "(= soft (no dip))" in out
    assert cli.main(["-c", str(path), "--json", "verify-storages"]) == 0
    payload = json.loads(capsys.readouterr().out)
    san_a = next(s for s in payload["groups"][0]["storages"] if s["id"] == "san-a")
    assert san_a["free_space_soft_source"] == "global, 10% of 10.00 TiB"
    assert san_a["free_space_hard_source"] == "= soft (no dip)"


def _two_group_topology() -> Topology:
    """`_sample_topology()`'s one group plus a second, empty one -- enough
    to prove `--group` actually restricts which groups a handler visits
    (REVIEW.md R-03), without needing a second `GroupLoad` fixture for
    handlers that don't need one (`verify-storages`)."""
    base = _sample_topology()
    second = Group(name="fc-tier2", storages=base.groups[0].storages, disks=())
    return Topology(groups=(base.groups[0], second), warnings=())


def test_group_flag_restricts_verify_storages_to_the_named_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology", _fake_build_topology(_two_group_topology())
    )
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--group", "fc-tier1", "verify-storages"]) == 0
    out = capsys.readouterr().out
    assert "Group fc-tier1" in out
    assert "Group fc-tier2" not in out


def test_group_flag_is_repeatable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology", _fake_build_topology(_two_group_topology())
    )
    path = write_config(tmp_path)
    args = ["-c", str(path), "--group", "fc-tier1", "--group", "fc-tier2", "verify-storages"]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "Group fc-tier1" in out
    assert "Group fc-tier2" in out


def _topology_with_pattern_expansion() -> Topology:
    """`_sample_topology()` plus a section 11.4 pattern expansion and one
    cluster storage matched by no group."""
    base = _sample_topology()
    return dataclasses.replace(
        base,
        pattern_expansions=(
            PatternExpansion(group_name="fc-tier1", pattern="/san-.*/", matched_ids=("san-a",)),
        ),
        unmanaged_storage_ids=("san-z",),
    )


def test_verify_storages_human_output_shows_pattern_expansions_and_unmanaged_storages(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        _fake_build_topology(_topology_with_pattern_expansion()),
    )
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "verify-storages"]) == 0
    out = capsys.readouterr().out
    assert "[fc-tier1] /san-.*/ → san-a" in out
    assert "Cluster storages matched by no group:" in out
    assert "  - san-z" in out


def test_verify_storages_json_output_includes_pattern_expansions_and_unmanaged_storages(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        _fake_build_topology(_topology_with_pattern_expansion()),
    )
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--json", "verify-storages"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pattern_expansions"] == [
        {"group": "fc-tier1", "pattern": "/san-.*/", "matched_ids": ["san-a"]}
    ]
    assert payload["unmanaged_storage_ids"] == ["san-z"]


def test_group_flag_with_an_unknown_name_is_a_hard_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology", _fake_build_topology(_sample_topology())
    )
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--group", "no-such-group", "verify-storages"]) == 1
    err = capsys.readouterr().err
    assert "no-such-group" in err
    assert "fc-tier1" in err  # names the groups that do exist


# --------------------------------------------------------------------------- plan


def _fake_reconcile_inflight(
    client: object, state: object, auth: object
) -> tuple[frozenset[int], object]:
    """Every `apply` test here uses `build_pve_client`'s "fake-client"
    string stand-in, which `crashrecovery.reconcile_inflight()`'s own
    `client.cluster_tasks()`/`client.task_status()` calls cannot run
    against -- this is `_handle_apply()`'s crash-recovery scan finding
    nothing in flight and leaving ``state`` untouched, the ordinary case
    every test not specifically about that scan should get by default
    (see `test_crashrecovery.py` for the scan's own unit tests, and
    `test_reconcile_inflight_and_fold_exclusions_merges_discovered_vmids`
    below for `_handle_apply()`'s wiring of a non-empty result)."""
    return frozenset(), state


def test_reconcile_inflight_and_fold_exclusions_merges_discovered_vmids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Section 13: a vmid `crashrecovery.reconcile_inflight()` reports is
    folded into ``exclude.vmids`` on the *returned* `ResolvedConfig`
    -- reusing `topology.py`'s existing (C2) pin (AGENTS.md section 5)
    rather than a second exclusion mechanism -- deduplicated against
    whatever the config already excluded."""

    def fake_reconcile(
        client: object, state: object, auth: object
    ) -> tuple[frozenset[int], object]:
        assert client == "fake-client"
        return frozenset({101, 105}), state

    monkeypatch.setattr("proxmox_storage_drs.cli.reconcile_inflight", fake_reconcile)
    resolved = _resolved_config(tmp_path, exclude={"vmids": [105, 200]})
    box = cli._InflightStateBox(empty_state())
    new_resolved, new_state = cli._reconcile_inflight_and_fold_exclusions(
        "fake-client", resolved, box  # type: ignore[arg-type]
    )
    assert new_resolved.config.exclude.vmids == (101, 105, 200)
    # The original ResolvedConfig is untouched -- callers that still hold
    # a reference to it (there are none today, but nothing here should
    # assume otherwise) must not see the fold-in reach through it.
    assert resolved.config.exclude.vmids == (105, 200)
    assert new_state is box.value


def test_reconcile_inflight_and_fold_exclusions_is_a_noop_when_nothing_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.reconcile_inflight", _fake_reconcile_inflight)
    resolved = _resolved_config(tmp_path)
    box = cli._InflightStateBox(empty_state())
    new_resolved, _new_state = cli._reconcile_inflight_and_fold_exclusions(
        "fake-client", resolved, box  # type: ignore[arg-type]
    )
    assert new_resolved is resolved


def _patch_plan_deps(
    monkeypatch: pytest.MonkeyPatch, topology: Topology, group_load: GroupLoad
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr("proxmox_storage_drs.cli.build_topology", _fake_build_topology(topology))
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.compute_group_load",
        lambda *a, **k: group_load,
    )
    monkeypatch.setattr("proxmox_storage_drs.cli.reconcile_inflight", _fake_reconcile_inflight)


def _repairable_sample_topology() -> Topology:
    """`_sample_topology()` with san-b given more headroom (16 TiB instead
    of 8): san-a still violates (C5) exactly as in that fixture, but now
    the only possible move (101:scsi0, san-a -> san-b -- 102:scsi0 is
    pinned) actually fits at the other end too, so the plan can fully
    resolve it rather than merely improve it. `_sample_topology()` itself
    is intentionally left alone: several other tests depend on its exact
    numbers, including the fact that a 3 TiB disk does *not* fit cleanly
    into an 8 TiB, reserve_factor=2.0 storage on its own -- see
    ``test_plan_reports_a_deadlock_when_even_the_best_target_still_violates``,
    which relies on exactly that to test deadlock reporting honestly."""
    topology = _sample_topology()
    group = topology.groups[0]
    roomier_storages = tuple(
        Storage(
            id=s.id,
            capability_weight=s.capability_weight,
            reserve_factor=s.reserve_factor,
            capacity_bytes=16 * (1 << 40) if s.id == "san-b" else s.capacity_bytes,
            used_bytes=s.used_bytes,
            foreign_used_bytes=s.foreign_used_bytes,
            saferemove=s.saferemove,
            saferemove_throughput_bytes_per_sec=s.saferemove_throughput_bytes_per_sec,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        )
        for s in group.storages
    )
    roomier_group = Group(name=group.name, storages=roomier_storages, disks=group.disks)
    return Topology(groups=(roomier_group,), warnings=topology.warnings)


def test_plan_human_output_acts_via_reserve_override_and_shows_the_one_possible_move(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """san-a violates (C5); its only movable disk is 101:scsi0 (102:scsi0
    is pinned, `locked: backup`) -- moving it away is the only possible
    plan, and (with san-b's extra headroom) it would resolve the violation. But san-a's
    saferemove wipe is slower than the hard duration rule allows, so the executed plan clears
    nothing: the reserve override is withdrawn and the capacity gate opens the group."""
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert (
        "Group fc-tier1 → ACT: reserve short on san-a (3.00 TiB), "
        "but this run's plan clears none of it" in out
    )
    assert "web01(101):scsi0" in out
    assert "san-a → san-b" in out
    assert "102:scsi0" not in out  # pinned -- never proposed as a move
    assert "payback" in out.lower()  # the phase-5-not-implemented caveat


def test_plan_json_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    payload = json.loads(capsys.readouterr().out)
    group_payload = payload["groups"][0]
    assert group_payload["gate"]["act"] is True
    # The only move is held back by the hard duration rule, so the plan clears no storage and
    # the reserve override is withdrawn (section 6); the capacity gate opens the group instead.
    assert group_payload["gate"]["reserve_override"] is False
    assert group_payload["gate"]["unfixable_reserve_storages"] == ["san-a"]
    # REVIEW.md AA-05: plan --json's gate object claims "identical shape to
    # show-load's" in docs/manual/27-plan.md, but was missing
    # capacity_fraction -- show-load's own gate object has always carried it.
    assert "capacity_fraction" in group_payload["gate"]
    # REVIEW.md AA-01's own recommendation: the full six-term objective at
    # true weights, re-scorable independently of either spread axis alone.
    assert group_payload["before_objective_total"] is not None
    assert group_payload["after_objective_total"] is not None
    assert len(group_payload["moves"]) == 1
    move = group_payload["moves"][0]
    assert move["disk_key"] == "101:scsi0"
    assert move["from_storage"] == "san-a"
    assert move["to_storage"] == "san-b"
    # Rejected by the hard duration rule below -- never part of "what will
    # really run" (section 7.3), so the revert test scores it False: the
    # executed assignment already holds it back at its current storage.
    assert move["repair"] is False
    assert move["duration_mirror_seconds"] > 0
    assert move["load_per_tib"] > 0
    assert group_payload["deadlocked"] == []
    assert group_payload["deadlock_message"] is None
    assert group_payload["before_spread"] is not None
    assert group_payload["after_spread"] is not None
    # san-a's saferemove throughput (10 MiB/s) makes the wipe of this 3 TiB
    # disk take far longer than the default 6h max_single_move_duration --
    # a real, useful case for the hard per-move duration rule to catch.
    assert move["duration_wipe_seconds"] > 0
    assert move["exceeds_max_duration"] is True
    payback = group_payload["payback"]
    assert payback["aggregate_ok"] is True  # accepted on economics alone here
    # Not repair_exempt: the only move is excluded from the executed
    # assignment (the hard duration rule), so nothing actually repairs
    # san-a's violation in what will really run -- current and final
    # shortfall are therefore equal, not strictly reduced.
    assert payback["repair_exempt"] is False
    assert payback["reserve_shortfall_bytes_before"] > 0
    assert payback["reserve_shortfall_bytes_after"] == payback["reserve_shortfall_bytes_before"]
    assert payback["rejected_moves"] == ["101:scsi0"]
    assert payback["accepted"] is False  # but still blocked by the hard duration rule
    # Section 9.5: the split-excess pair is always present, and the plan changes no VM's excess.
    assert payback["split_excess_bytes_before"] == payback["split_excess_bytes_after"]
    assert isinstance(group_payload["vm_splits"], list)
    # The *solver* closes the shortfall; the duration rule blocking the move
    # is reported by its own line, not as an unfixable shortfall.
    assert group_payload["unfixable_shortfall"] is None


def test_plan_json_output_accepts_payback_when_saferemove_is_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same repairable plan, but with san-a's `saferemove` off, so the
    hard duration rule no longer blocks it. This fixture's move has a real
    cost and exactly *zero* imbalance benefit (moving the only loaded disk
    between two storages, one of which holds nothing but a zero-load
    pinned disk, just relocates which side carries it -- `ratio` is
    genuinely 0.0, not a rounding artefact) -- it is accepted anyway
    because it resolves san-a's reserve violation, and section 13's
    "never traded against balance" applies to payback too
    (`evaluate_plan_payback()`'s own docstring). `delta_capacity_spread` is
    set to 0 here: the move *does* change which storage holds the bytes,
    so at the section 12 default it would contribute a real, nonzero data
    -spread benefit -- not what this fixture is about."""
    topology = _repairable_sample_topology()
    group = topology.groups[0]
    no_wipe_storages = tuple(
        Storage(
            id=s.id,
            capability_weight=s.capability_weight,
            reserve_factor=s.reserve_factor,
            capacity_bytes=s.capacity_bytes,
            used_bytes=s.used_bytes,
            foreign_used_bytes=s.foreign_used_bytes,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        )
        for s in group.storages
    )
    topology = Topology(
        groups=(Group(name=group.name, storages=no_wipe_storages, disks=group.disks),),
        warnings=topology.warnings,
    )
    _patch_plan_deps(monkeypatch, topology, _sample_group_load())
    path = write_config(tmp_path, objective={"delta_capacity_spread": 0.0})
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    payload = json.loads(capsys.readouterr().out)
    group_payload = payload["groups"][0]
    move = group_payload["moves"][0]
    assert move["duration_wipe_seconds"] == 0.0
    assert move["exceeds_max_duration"] is False
    payback = group_payload["payback"]
    assert payback["rejected_moves"] == []
    assert payback["aggregate_ok"] is True  # exempted -- resolves a reserve violation
    assert payback["accepted"] is True
    assert payback["benefit_load_seconds"] == 0.0  # genuinely zero, not a failure to compute it
    assert payback["ratio"] == 0.0  # a real cost with zero benefit -> ratio 0, still accepted


# ------------------------------------------------------- forecast-driven group load

FORECAST_NOW = datetime(2026, 9, 8, 12, 0, 0, tzinfo=timezone.utc)
FAKE_PROM: Any = "fake-client"  # every forecast dependency is monkeypatched


def _one_disk_group_load(idle: bool = False) -> GroupLoad:
    return GroupLoad(
        group_name="fc-tier1",
        idle=idle,
        average_utilization=1.0,
        disks=(DiskLoad(disk_key="101:scsi0", load=2.0, flagged_reason=None),),
        storages=(
            StorageLoad(storage_id="san-a", load=2.0, utilization=2.0),
            StorageLoad(storage_id="san-b", load=0.0, utilization=0.0),
        ),
    )


def _patch_forecast_deps(
    monkeypatch: pytest.MonkeyPatch, group_load: GroupLoad, calls: dict[str, Any]
) -> None:
    from proxmox_storage_drs.forecast import ForecastReport

    monkeypatch.setattr("proxmox_storage_drs.cli.compute_group_load", lambda *a, **k: group_load)

    def fake_series(*args: Any, **kwargs: Any) -> dict[str, object]:
        calls["range_seconds"] = args[4]
        return {"101:scsi0": ()}

    def fake_forecast(*args: Any, **kwargs: Any) -> tuple[dict[str, float], ForecastReport]:
        calls["forecast_args"] = args
        return {"101:scsi0": 1.5}, ForecastReport("holt_winters", True, 0.08, 0.14, 1, 0)

    monkeypatch.setattr("proxmox_storage_drs.cli.compute_disk_load_series", fake_series)
    monkeypatch.setattr("proxmox_storage_drs.cli.forecast_group", fake_forecast)


def test_group_load_under_quantile_issues_no_series_query_and_no_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default model must cost nothing extra: no per-disk series fetch."""

    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("quantile must not fetch a forecast history")

    monkeypatch.setattr(
        "proxmox_storage_drs.cli.compute_group_load", lambda *a, **k: _one_disk_group_load()
    )
    monkeypatch.setattr("proxmox_storage_drs.cli.compute_disk_load_series", fail)
    monkeypatch.setattr("proxmox_storage_drs.cli.forecast_group", fail)
    resolved = _resolved_config(tmp_path)
    load, report = cli._compute_group_load(
        FAKE_PROM, resolved, _one_disk_group(), None, None, FORECAST_NOW
    )
    assert report is None
    assert load == _one_disk_group_load()


def test_group_load_under_holt_winters_scales_the_load_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: dict[str, Any] = {}
    _patch_forecast_deps(monkeypatch, _one_disk_group_load(), calls)
    resolved = _resolved_config(
        tmp_path,
        window={"lookback": "50h"},  # 180000s -> 2W = 360000s
        forecast={"model": "holt_winters", "holt_winters": {"seasonal_periods": 10}},
    )
    with caplog.at_level(logging.INFO):
        load, report = cli._compute_group_load(
            FAKE_PROM, resolved, _one_disk_group(), None, None, FORECAST_NOW
        )
    assert calls["range_seconds"] == 2 * 180000.0  # 2W floor over the model's own need
    assert report is not None and report.used
    assert load.disks[0].load == pytest.approx(3.0)  # 2.0 * 1.5
    assert {s.storage_id: s.load for s in load.storages} == {"san-a": 3.0, "san-b": 0.0}
    assert any("forecast holt_winters used" in r.message for r in caplog.records)


def test_group_load_warns_when_holt_winters_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from proxmox_storage_drs.forecast import ForecastReport

    calls: dict[str, Any] = {}
    _patch_forecast_deps(monkeypatch, _one_disk_group_load(), calls)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.forecast_group",
        lambda *a, **k: ({}, ForecastReport("holt_winters", False, 0.4, 0.3, 0, 1)),
    )
    resolved = _resolved_config(
        tmp_path,
        window={"lookback": "50h"},
        forecast={"model": "holt_winters", "holt_winters": {"seasonal_periods": 10}},
    )
    with caplog.at_level(logging.WARNING):
        load, report = cli._compute_group_load(
            FAKE_PROM, resolved, _one_disk_group(), None, None, FORECAST_NOW
        )
    assert report is not None and not report.used
    assert load == _one_disk_group_load()  # unchanged
    assert any(getattr(r, "event", None) == "forecast_backtest_failed" for r in caplog.records)


def test_group_load_keeps_the_observed_load_when_the_forecast_history_query_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: dict[str, Any] = {}
    _patch_forecast_deps(monkeypatch, _one_disk_group_load(), calls)

    from proxmox_storage_drs.exceptions import MetricsError

    def fail(*_a: object, **_k: object) -> None:
        raise MetricsError("query timed out")

    monkeypatch.setattr("proxmox_storage_drs.cli.compute_disk_load_series", fail)
    resolved = _resolved_config(
        tmp_path,
        window={"lookback": "50h"},
        forecast={"model": "holt_winters", "holt_winters": {"seasonal_periods": 10}},
    )
    with caplog.at_level(logging.WARNING):
        load, report = cli._compute_group_load(
            FAKE_PROM, resolved, _one_disk_group(), None, None, FORECAST_NOW
        )
    assert load == _one_disk_group_load()
    assert report is not None and not report.used and report.disks_kept == 1
    assert any(getattr(r, "event", None) == "forecast_history_unavailable" for r in caplog.records)


def test_group_load_does_not_forecast_an_idle_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, Any] = {}
    _patch_forecast_deps(monkeypatch, _one_disk_group_load(idle=True), calls)
    resolved = _resolved_config(
        tmp_path,
        window={"lookback": "50h"},
        forecast={"model": "holt_winters", "holt_winters": {"seasonal_periods": 10}},
    )
    load, report = cli._compute_group_load(
        FAKE_PROM, resolved, _one_disk_group(), None, None, FORECAST_NOW
    )
    assert report is None and "range_seconds" not in calls
    assert load.idle


def test_plan_json_carries_a_forecast_block_only_under_holt_winters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, Any] = {}
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    _patch_forecast_deps(monkeypatch, _sample_group_load(), calls)
    path = write_config(
        tmp_path,
        window={"lookback": "50h"},
        forecast={"model": "holt_winters", "holt_winters": {"seasonal_periods": 10}},
    )
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    forecast = json.loads(capsys.readouterr().out)["groups"][0]["forecast"]
    assert forecast == {
        "model": "holt_winters",
        "used": True,
        "backtest_error": 0.08,
        "baseline_error": 0.14,
        "disks_scaled": 1,
        "disks_kept": 0,
    }

    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    path = write_config(tmp_path)  # default quantile model
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    assert "forecast" not in json.loads(capsys.readouterr().out)["groups"][0]


def test_render_forecast_line_says_whether_the_forecast_was_used() -> None:
    from proxmox_storage_drs.forecast import ForecastReport

    used = cli._render_forecast_line(ForecastReport("holt_winters", True, 0.08, 0.14, 37, 5))
    assert "used" in used and "37 disks scaled" in used and "5 kept" in used
    unused = cli._render_forecast_line(ForecastReport("holt_winters", False, None, None, 0, 42))
    assert "not used" in unused and "loads are as observed" in unused


def test_plan_human_output_shows_the_payback_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert "payback: benefit" in out
    assert "⚠ exceeds migration.max_single_move_duration" in out
    # aggregate_ok is True here (exempted -- resolves a reserve violation), so
    # the *economic* failure line must not appear; only the hard-duration one
    # should (REVIEW.md R-05 -- these are reported separately, not conflated).
    assert "this plan's balance benefit does not outweigh its migration cost" not in out
    assert "blocked by the hard per-move duration rule" in out
    assert "web01(101):scsi0" in out


def test_load_per_tib_is_zero_not_a_division_error_for_a_zero_size_disk() -> None:
    """REVIEW.md R-06: `move.size_bytes == 0` must not raise
    `ZeroDivisionError` -- PVE does not report zero-size disks in practice,
    but `config_schema.json` does not forbid it either, and the value comes
    from the PVE API rather than validated config."""
    from proxmox_storage_drs.schedule import ScheduledMove

    zero_size_move = ScheduledMove(
        disk_key="101:scsi0",
        vmid=101,
        device="scsi0",
        from_storage="san-a",
        to_storage="san-b",
        size_bytes=0,
        imbalance_reduction=0.0,
        resolves_reserve_violation=False,
    )
    assert (
        cli._load_per_tib({"101:scsi0": 3.0}, zero_size_move.disk_key, zero_size_move.size_bytes)
        == 0.0
    )


def test_render_plan_payback_lines_separates_economic_and_duration_failures() -> None:
    """REVIEW.md R-05: an economic failure (benefit < ratio*cost) and a hard
    per-move duration failure are different problems with different fixes,
    and must produce different warning text -- never the same generic
    "does not pass section 7.3's payback test" for both."""
    from proxmox_storage_drs.payback import MoveCost, PaybackResult

    def make_result(
        *, aggregate_ok: bool, rejected_moves: tuple[str, ...], resolves: bool = False
    ) -> PaybackResult:
        move_cost = MoveCost(
            disk_key="101:scsi0",
            duration_mirror_seconds=100.0,
            duration_wipe_seconds=0.0,
            cost_load_seconds=100.0,
            exceeds_max_duration=bool(rejected_moves),
            repair=resolves,
        )
        return PaybackResult(
            move_costs=(move_cost,),
            benefit_load_seconds=10.0,
            rejected_moves=rejected_moves,
            aggregate_ok=aggregate_ok,
        )

    vm_name_by_key = {"101:scsi0": "vm1"}

    # Economic failure only: no move exceeds the duration rule.
    economic = make_result(aggregate_ok=False, rejected_moves=())
    lines = cli._render_plan_payback_lines(
        economic, payback_ratio=10.0, vm_name_by_key=vm_name_by_key
    )
    text = "\n".join(lines)
    assert "does not outweigh its migration cost" in text
    assert "hard per-move duration rule" not in text

    # Hard-duration failure only: passes economically (e.g. reserve-exempt).
    duration = make_result(aggregate_ok=True, rejected_moves=("101:scsi0",), resolves=True)
    lines = cli._render_plan_payback_lines(
        duration, payback_ratio=10.0, vm_name_by_key=vm_name_by_key
    )
    text = "\n".join(lines)
    assert "does not outweigh its migration cost" not in text
    assert "hard per-move duration rule" in text
    assert "vm1(101):scsi0" in text

    # Both failures at once: both lines present.
    both = make_result(aggregate_ok=False, rejected_moves=("101:scsi0",))
    lines = cli._render_plan_payback_lines(both, payback_ratio=10.0, vm_name_by_key=vm_name_by_key)
    text = "\n".join(lines)
    assert "does not outweigh its migration cost" in text
    assert "hard per-move duration rule" in text

    # Fully accepted: neither warning line.
    accepted = make_result(aggregate_ok=True, rejected_moves=())
    lines = cli._render_plan_payback_lines(
        accepted, payback_ratio=10.0, vm_name_by_key=vm_name_by_key
    )
    assert len(lines) == 1


def test_plan_reports_a_deadlock_when_even_the_best_target_still_violates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real `_sample_topology()`, unmodified: its 3 TiB 101:scsi0 does
    not fit *anywhere* in this two-storage, 8 TiB, reserve_factor=2.0 group
    without violating (C5) somewhere -- landing alone on either storage
    needs 6 TiB reserved on top of its own 3 TiB, which alone exceeds 8
    TiB. The heuristic still proposes moving it (group-wide shortfall
    drops from 3 TiB to 1 TiB, a real improvement), but the scheduler must
    refuse to actually schedule a move into a state that still violates
    the transient invariant -- reporting a deadlock is the safe, honest
    outcome, not a false all-clear."""
    _patch_plan_deps(monkeypatch, _sample_topology(), _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    payload = json.loads(capsys.readouterr().out)
    group_payload = payload["groups"][0]
    # No plan clears san-a (the move deadlocks), so the override is withdrawn; the capacity
    # gate still opens the group and the scheduler reports the deadlock.
    assert group_payload["gate"]["reserve_override"] is False
    assert group_payload["gate"]["unfixable_reserve_storages"] == ["san-a"]
    assert group_payload["moves"] == []  # but nothing could actually be scheduled
    assert group_payload["deadlocked"] == ["101:scsi0"]
    assert group_payload["deadlock_message"] is not None
    assert "no safe order found" in group_payload["deadlock_message"]


def _all_pinned_sample_topology() -> Topology:
    """`_sample_topology()` with its one movable disk pinned too: san-a
    violates (C5) and nothing at all can relieve it -- the "acting now
    regardless of the thresholds" run that used to print ACT and then
    nothing, with the breach it acted on never mentioned again."""
    topology = _sample_topology()
    group = topology.groups[0]
    disks = tuple(
        dataclasses.replace(d, pinned_reason=d.pinned_reason or "pending config change (unapplied)")
        for d in group.disks
    )
    return Topology(groups=(dataclasses.replace(group, disks=disks),), warnings=topology.warnings)


@pytest.mark.parametrize("backend", ["heuristic", "auto"])
def test_plan_reports_an_unfixable_shortfall_and_the_pins_that_block_it(
    backend: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Section 5.3/9.5: a residual `r_s > 0` is reported prominently, with
    the byte amount -- and, since every disk on the short storage is
    pinned, with the pins an operator has to clear to let a run fix it."""
    _patch_plan_deps(monkeypatch, _all_pinned_sample_topology(), _sample_group_load())
    path = write_config(tmp_path, solver={"backend": backend})
    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert (
        "Group fc-tier1 → ACT: reserve short on san-a (3.00 TiB), "
        "but this run's plan clears none of it" in out
    )
    assert "⚠ unfixable shortfall: 3.00 TiB still short" in out
    assert "(san-a 3.00 TiB)" in out
    assert "web01(101):scsi0 on san-a -- pending config change (unapplied)" in out
    assert "db01(102):scsi0 on san-a -- locked: backup" in out

    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    unfixable = json.loads(capsys.readouterr().out)["groups"][0]["unfixable_shortfall"]
    assert unfixable["total_bytes"] == 3 * (1 << 40)
    assert unfixable["by_storage"] == {"san-a": 3 * (1 << 40)}
    assert [b["disk_key"] for b in unfixable["pinned_blockers"]] == ["101:scsi0", "102:scsi0"]
    assert unfixable["pinned_blockers"][1] == {
        "disk_key": "102:scsi0",
        "storage": "san-a",
        "reason": "locked: backup",
    }
    # Nothing is movable, so under `auto` CBC's "solve" is the trivially
    # optimal current assignment -- a proof; the heuristic never is one.
    from proxmox_storage_drs.optimize import cbc_available

    assert unfixable["proven"] is (backend == "auto" and cbc_available())


def test_unfixable_shortfall_is_proven_only_for_an_optimal_cbc_solve() -> None:
    from proxmox_storage_drs.config import ObjectiveConfig
    from proxmox_storage_drs.heuristic import evaluate_assignment, seed_assignment

    group = _all_pinned_sample_topology().groups[0]
    violated = evaluate_assignment(group, seed_assignment(group), {}, ObjectiveConfig(), 0.0, 0.0)
    assert violated.reserve_statuses["san-a"].violated
    breakdown = dataclasses.replace(violated, reserve_statuses={})  # nothing short

    def outcome(
        backend: str, status: str | None, reserve_proven: bool | None = None
    ) -> cli._SolveOutcome:
        return cli._SolveOutcome(
            assignment={},
            initial_breakdown=violated,
            backend=backend,
            status=status,
            reserve_proven=status == "optimal" if reserve_proven is None else reserve_proven,
        )

    def proven(solve_outcome: cli._SolveOutcome | None) -> bool:
        result = cli._unfixable_shortfall(group, violated, solve_outcome)
        assert result is not None
        return result.proven

    assert proven(outcome("cbc", "optimal")) is True
    assert proven(outcome("cbc", "feasible")) is False
    # Stage 1 proved its minimum, stage 2 only hit the time limit: still a theorem.
    assert proven(outcome("cbc", "feasible", reserve_proven=True)) is True
    assert proven(outcome("heuristic", None)) is False
    assert proven(None) is False
    assert cli._unfixable_shortfall(group, breakdown, outcome("cbc", "optimal")) is None
    lines = cli._render_unfixable_shortfall_lines(
        cli._unfixable_shortfall(group, violated, outcome("heuristic", None)), {}
    )
    assert "not proven: CBC did not solve" in lines[0]
    lines = cli._render_unfixable_shortfall_lines(
        cli._unfixable_shortfall(group, violated, outcome("cbc", "feasible")), {}
    )
    assert "not proven: CBC stopped at its time limit" in lines[0]
    assert "heuristic" not in lines[0]
    assert cli._render_unfixable_shortfall_lines(None, {}) == []


def test_plan_after_and_payback_reflect_only_the_scheduled_moves_on_partial_deadlock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """REVIEW.md R-02: when the scheduler can only order *some* of the
    heuristic's target moves, `after_spread` and the payback benefit must
    be computed from what actually got scheduled (`final_assignment`), not
    from the solver's full, partly-unreachable target. `run_heuristic()`
    and `order_moves()` are stubbed here so the scenario -- one move
    scheduled, one deadlocked -- is exact and deterministic, rather than
    relying on the heuristic and scheduler to happen to produce a partial
    deadlock on some fixture (that combination is `schedule.py`'s own
    concern, not this module's)."""
    from proxmox_storage_drs.config import load_config
    from proxmox_storage_drs.heuristic import (
        HeuristicResult,
        evaluate_assignment,
        group_average_fill,
        group_average_utilization,
        raw_capacity_spread,
        raw_spread,
        seed_assignment,
    )
    from proxmox_storage_drs.schedule import ScheduledMove, ScheduleResult

    disks = (
        Disk(
            key="101:scsi0",
            vmid=101,
            device="scsi0",
            vm_name="a",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
        Disk(
            key="102:scsi0",
            vmid=102,
            device="scsi0",
            vm_name="b",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
    )
    storages = (
        Storage(
            id="san-a",
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=8 * (1 << 40),
            used_bytes=2 * (1 << 40),
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        ),
        Storage(
            id="san-b",
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=8 * (1 << 40),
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
    group = Group(name="fc-tier1", storages=storages, disks=disks)
    topology = Topology(groups=(group,), warnings=())
    load_by_key = {"101:scsi0": 3.0, "102:scsi0": 1.0}
    group_load = GroupLoad(
        group_name="fc-tier1",
        idle=False,
        average_utilization=2.0,
        disks=(
            DiskLoad(disk_key="101:scsi0", load=3.0, flagged_reason=None),
            DiskLoad(disk_key="102:scsi0", load=1.0, flagged_reason=None),
        ),
        storages=(
            StorageLoad(storage_id="san-a", load=4.0, utilization=4.0),
            StorageLoad(storage_id="san-b", load=0.0, utilization=0.0),
        ),
    )
    _patch_plan_deps(monkeypatch, topology, group_load)
    path = write_config(tmp_path)
    resolved = load_config(str(path))
    objective = resolved.config.objective
    u_star = group_average_utilization(group, load_by_key)
    b_bar = group_average_fill(group)

    initial_breakdown = evaluate_assignment(
        group, seed_assignment(group), load_by_key, objective, u_star, b_bar
    )
    # The heuristic's aspirational target: both disks move to san-b.
    target_assignment = {"101:scsi0": "san-b", "102:scsi0": "san-b"}
    target_breakdown = evaluate_assignment(
        group, target_assignment, load_by_key, objective, u_star, b_bar
    )
    heuristic_result = HeuristicResult(
        assignment=target_assignment,
        breakdown=target_breakdown,
        initial_breakdown=initial_breakdown,
        repair_moves=0,
    )
    # The scheduler can only actually order 101:scsi0's move; 102:scsi0 is
    # left deadlocked, so the real reachable state keeps it on san-a.
    final_assignment = {"101:scsi0": "san-b", "102:scsi0": "san-a"}
    scheduled_move = ScheduledMove(
        disk_key="101:scsi0",
        vmid=101,
        device="scsi0",
        from_storage="san-a",
        to_storage="san-b",
        size_bytes=1 * (1 << 40),
        imbalance_reduction=1.0,
        resolves_reserve_violation=False,
    )
    schedule_result = ScheduleResult(
        order=(scheduled_move,), deadlocked=("102:scsi0",), final_assignment=final_assignment
    )
    monkeypatch.setattr("proxmox_storage_drs.cli.run_heuristic", lambda *a, **k: heuristic_result)
    monkeypatch.setattr("proxmox_storage_drs.cli.order_moves", lambda *a, **k: schedule_result)

    final_breakdown = evaluate_assignment(
        group, final_assignment, load_by_key, objective, u_star, b_bar
    )
    expected_after_spread = cli._spread_fraction(
        final_breakdown.utilization, group_load.average_utilization
    )
    target_after_spread = cli._spread_fraction(
        target_breakdown.utilization, group_load.average_utilization
    )
    assert expected_after_spread != pytest.approx(target_after_spread)  # fixture sanity
    expected_benefit = (
        objective.alpha_spread
        * (
            raw_spread(initial_breakdown, objective.spread_metric)
            - raw_spread(final_breakdown, objective.spread_metric)
        )
        + objective.delta_capacity_spread
        * (raw_capacity_spread(initial_breakdown) - raw_capacity_spread(final_breakdown))
    ) * resolved.config.migration.payback_horizon_seconds

    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    payload = json.loads(capsys.readouterr().out)
    group_payload = payload["groups"][0]
    assert group_payload["deadlocked"] == ["102:scsi0"]
    assert group_payload["after_spread"] == pytest.approx(expected_after_spread)
    assert group_payload["after_spread"] != pytest.approx(target_after_spread)
    assert group_payload["payback"]["benefit_load_seconds"] == pytest.approx(expected_benefit)


def test_plan_human_output_shows_the_deadlock_warning_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _sample_topology(), _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert "⚠" in out
    assert "no safe order found" in out


def _balanced_non_violating_topology() -> Topology:
    """Unlike `_sample_topology()`, san-a here does *not* violate (C5) --
    needed to reach a pure imbalance-based NO ACTION, since a reserve
    violation would otherwise always force ACT regardless of load."""
    disks = (
        Disk(
            key="101:scsi0",
            vmid=101,
            device="scsi0",
            vm_name="web01",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
        Disk(
            key="102:scsi0",
            vmid=102,
            device="scsi0",
            vm_name="db01",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-b",
            format="raw",
            pinned_reason=None,
        ),
    )
    storages = (
        Storage(
            id="san-a",
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=8 * (1 << 40),
            used_bytes=1 * (1 << 40),
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        ),
        Storage(
            id="san-b",
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=8 * (1 << 40),
            used_bytes=1 * (1 << 40),
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        ),
    )
    return Topology(groups=(Group(name="fc-tier1", storages=storages, disks=disks),), warnings=())


def test_plan_no_action_when_balanced_and_no_violation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        _fake_build_topology(_balanced_non_violating_topology()),
    )
    balanced = GroupLoad(
        group_name="fc-tier1",
        idle=False,
        average_utilization=1.5,
        disks=(
            DiskLoad(disk_key="101:scsi0", load=1.5, flagged_reason=None),
            DiskLoad(disk_key="102:scsi0", load=1.5, flagged_reason=None),
        ),
        storages=(
            StorageLoad(storage_id="san-a", load=1.5, utilization=1.5),
            StorageLoad(storage_id="san-b", load=1.5, utilization=1.5),
        ),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.compute_group_load",
        lambda *a, **k: balanced,
    )
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert "NO ACTION" in out
    assert "1." not in out  # no numbered move lines when there is nothing to schedule


def test_plan_reports_a_metrics_error_per_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.exceptions import MetricsError

    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology", _fake_build_topology(_sample_topology())
    )

    def raise_metrics_error(
        prom_client: object,
        metrics: object,
        window: object,
        load_weights: object,
        group: object,
        last_known_loads: object = None,
        node_selector: object = None,
        *,
        now: object = None,
    ) -> None:
        raise MetricsError("connection refused")

    monkeypatch.setattr("proxmox_storage_drs.cli.compute_group_load", raise_metrics_error)
    path = write_config(tmp_path)
    # A group whose load could not be computed is a failed plan (exit 1), not
    # a quiet one -- but the report still says which group and why.
    assert cli.main(["-c", str(path), "plan"]) == 1
    out = capsys.readouterr().out
    assert "plan unavailable: connection refused" in out


def test_mode_override_flows_through_main(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # "apply --mode auto" refuses outright before touching the network
    # (phase 8 is not implemented yet) -- this test is about the
    # mode-override log happening before dispatch, for any command, not
    # about "plan" specifically. "plan" itself is real now and would try a
    # genuine network connection here if used unmocked (.agents/testing.md).
    path = write_config(tmp_path)
    cli.main(["-c", str(path), "--log-format", "json", "--mode", "auto", "apply"])
    err_lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("{")]
    events = [json.loads(ln) for ln in err_lines]
    override_events = [e for e in events if e["event"] == "mode_override"]
    assert override_events
    assert override_events[0]["effective_mode"] == "auto"
    assert override_events[0]["level"] == "WARNING"


# --------------------------------------------------------------------- apply


def _balanced_apply_topology() -> Topology:
    """Two evenly-sized, evenly-loaded disks on one storage, none on the
    other, no `saferemove` -- deliberately *not*
    `_repairable_sample_topology()`: that fixture's one movable disk sits
    on a `saferemove` storage and is large enough that its wipe alone
    exceeds `migration.max_single_move_duration`, so REVIEW.md S-02's
    payback gate now refuses it outright. Every apply test that only
    cares about execution mechanics (dry-run, confirm, state recording,
    `--json` shape, a failed move) uses this fixture instead, so the
    payback gate never has an opinion about them; S-02's own gate
    behaviour gets its own dedicated fixtures/tests below."""
    disks = (
        Disk(
            key="101:scsi0",
            vmid=101,
            device="scsi0",
            vm_name="a",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
        Disk(
            key="102:scsi0",
            vmid=102,
            device="scsi0",
            vm_name="b",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
    )
    storages = tuple(
        Storage(
            id=sid,
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=100 * (1 << 40),
            used_bytes=2 * (1 << 40) if sid == "san-a" else 0,
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        )
        for sid in ("san-a", "san-b")
    )
    return Topology(groups=(Group(name="fc-tier1", storages=storages, disks=disks),), warnings=())


def _balanced_apply_group_load() -> GroupLoad:
    """Matches `_balanced_apply_topology()`: both disks on san-a, load 5.0
    each (200% imbalance -> ACT), san-b idle. The heuristic's one
    resulting move (101:scsi0 san-a -> san-b) mirrors in under 1.5h with
    no wipe, and its huge load-imbalance benefit clears
    `migration.payback_ratio` (10, by default) by two orders of
    magnitude -- both halves of section 7.3's test pass comfortably."""
    return GroupLoad(
        group_name="fc-tier1",
        idle=False,
        average_utilization=5.0,
        disks=(
            DiskLoad(disk_key="101:scsi0", load=5.0, flagged_reason=None),
            DiskLoad(disk_key="102:scsi0", load=5.0, flagged_reason=None),
        ),
        storages=(
            StorageLoad(storage_id="san-a", load=10.0, utilization=10.0),
            StorageLoad(storage_id="san-b", load=0.0, utilization=0.0),
        ),
    )


def test_apply_auto_mode_honours_a_configured_concurrency_above_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`execute.execute_plan()` itself now dispatches to a concurrent
    executor once either cap is configured above `1`
    (`docs/internals/92-execute.md`) -- `_handle_apply()` no longer
    refuses this outright the way it once did; the configured
    `ExecutionConfig` simply reaches `execute_plan()` unchanged, exactly
    as it always has for every other setting."""
    from proxmox_storage_drs.execute import ExecutionResult, MoveOutcome

    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    seen_execution: list[object] = []

    def fake_execute_plan(
        client: object,
        group: object,
        schedule_result: object,
        migration: object,
        execution: object,
        mode: object,
        exclude: object,
        confirm: object = None,
        clock: object = None,
        deadline: object = None,
        move_costs_by_key: object = None,
        max_migrations: object = None,
        on_inflight_started: object = None,
        on_inflight_finished: object = None,
    ) -> ExecutionResult:
        seen_execution.append(execution)
        move = schedule_result.order[0]  # type: ignore[attr-defined]
        return ExecutionResult(
            (MoveOutcome(move.disk_key, move.from_storage, move.to_storage, "moved", "ok"),),
            False,
            None,
        )

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fake_execute_plan)
    path = write_config(
        tmp_path,
        state={"path": str(tmp_path / "state.json")},
        execution={"max_concurrent_migrations": 3, "max_concurrent_per_storage": 2},
    )
    assert cli.main(["-c", str(path), "--mode", "auto", "apply"]) == 0
    assert len(seen_execution) == 1
    assert seen_execution[0].max_concurrent_migrations == 3  # type: ignore[attr-defined]
    assert seen_execution[0].max_concurrent_per_storage == 2  # type: ignore[attr-defined]


def test_apply_dry_run_reports_would_move_and_writes_no_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dry-run's own `execute_plan()` path issues zero API calls (see
    `test_execute.py`), so `build_pve_client`'s "fake-client" string is
    never actually called into -- this only checks `_handle_apply()`'s
    wiring, not `execute.py`'s own dry-run behaviour again."""
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    state_path = tmp_path / "state.json"
    path = write_config(tmp_path, state={"path": str(state_path)})
    assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 0
    out = capsys.readouterr().out
    assert "a(101):scsi0" in out
    assert "would_move" in out
    # Nothing was executed, so section 11.2's "updated only after a run
    # that executed at least one migration" must not have fired.
    assert not state_path.exists() or load_state(str(state_path)).last_balance.at is None


def test_apply_confirm_mode_prompts_and_honours_a_decline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declined move never reaches `execute.py`'s own move-issuing code
    (see `execute_plan()`), so "fake-client" is never called into here
    either -- this checks that `_handle_apply()` wires the interactive
    `input()`-based callback through correctly and honours its answer."""
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    prompts = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return "n"

    monkeypatch.setattr("builtins.input", fake_input)
    state_path = tmp_path / "state.json"
    path = write_config(tmp_path, state={"path": str(state_path)})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 0
    assert len(prompts) == 1
    assert "a(101):scsi0" in prompts[0]
    assert "san-a → san-b" in prompts[0]
    out = capsys.readouterr().out
    assert "skipped: operator declined" in out
    assert load_state(str(state_path)).last_balance.at is None


def test_apply_confirm_mode_retries_on_unrecognized_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    answers = iter(["maybe", "n"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    state_path = tmp_path / "state.json"
    path = write_config(tmp_path, state={"path": str(state_path)})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 0
    err = capsys.readouterr().err
    assert "please answer y, n, a or q" in err


def test_apply_records_balance_and_cooldowns_after_an_executed_move(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_handle_apply()` itself decides which moves count as "executed"
    (section 11.2) -- this stubs `execute_plan()` (already covered, move
    by move, in `test_execute.py`) so the test is only about that
    decision and its `state.json` write, not about re-driving a fake PVE
    API through the whole executor again."""
    from proxmox_storage_drs.execute import ExecutionResult, MoveOutcome
    from proxmox_storage_drs.state import disk_state_key, storage_state_key

    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())

    def fake_execute_plan(
        client: object,
        group: object,
        schedule_result: object,
        migration: object,
        execution: object,
        mode: object,
        exclude: object = None,
        confirm: object = None,
        clock: object = None,
        deadline: object = None,
        move_costs_by_key: object = None,
        max_migrations: object = None,
        on_inflight_started: object = None,
        on_inflight_finished: object = None,
    ) -> ExecutionResult:
        return ExecutionResult(
            outcomes=(
                MoveOutcome(
                    disk_key="101:scsi0",
                    from_storage="san-a",
                    to_storage="san-b",
                    status="moved",
                    detail="task UPID:... completed OK",
                    upid="UPID:pve01:00001234:00ABCDEF:qmmove:101:root@pam:",
                ),
            ),
            stopped_early=False,
            stop_reason=None,
        )

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fake_execute_plan)
    state_path = tmp_path / "state.json"
    path = write_config(tmp_path, state={"path": str(state_path)})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 0
    out = capsys.readouterr().out
    assert "moved: task UPID" in out

    saved = load_state(str(state_path))
    assert saved.last_balance.at is not None
    assert saved.last_balance.load_vector == {"fc-tier1:101:scsi0": 5.0, "fc-tier1:102:scsi0": 5.0}
    disk_key = disk_state_key("fc-tier1", 101, "scsi0")
    assert disk_key in saved.cooldowns.disk
    # Both endpoints -- section 6's "a storage involved in a migration
    # ... accepts no new incoming moves" covers source and destination
    # alike (REVIEW.md S-03); recording is independent of the heuristic's
    # own destination-only *enforcement* of the cooldown.
    assert storage_state_key("fc-tier1", "san-b") in saved.cooldowns.storage
    assert storage_state_key("fc-tier1", "san-a") in saved.cooldowns.storage


def test_apply_writes_inflight_upid_to_disk_synchronously_during_a_move(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Section 13's whole point: `state.json` must carry the UPID
    *before* the move that owns it can crash the engine, and lose it
    again once that move has finished -- not only once `_handle_apply()`
    itself gets back control after `execute_plan()` returns. Stubs
    `execute_plan()` to call `on_inflight_started()`/`on_inflight_finished()`
    itself (mirroring exactly when `execute.py`'s own `_execute_one_move()`
    calls them) and reads `state.json` straight off disk in between, the
    same way a crash-dump inspection or a second instance's own startup
    scan would."""
    from proxmox_storage_drs.execute import ExecutionResult, MoveOutcome

    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    upid = "UPID:pve01:00001234:00ABCDEF:qmmove:101:root@pam:"
    state_path = tmp_path / "state.json"
    observed: dict[str, tuple[str, ...]] = {}

    def fake_execute_plan(
        client: object,
        group: object,
        schedule_result: object,
        migration: object,
        execution: object,
        mode: object,
        exclude: object = None,
        confirm: object = None,
        clock: object = None,
        deadline: object = None,
        move_costs_by_key: object = None,
        max_migrations: object = None,
        on_inflight_started: object = None,
        on_inflight_finished: object = None,
    ) -> ExecutionResult:
        assert on_inflight_started is not None and on_inflight_finished is not None
        on_inflight_started(upid)  # type: ignore[operator]
        observed["during"] = load_state(str(state_path)).inflight_upids
        on_inflight_finished(upid)  # type: ignore[operator]
        observed["after"] = load_state(str(state_path)).inflight_upids
        return ExecutionResult(
            outcomes=(
                MoveOutcome(
                    disk_key="101:scsi0",
                    from_storage="san-a",
                    to_storage="san-b",
                    status="moved",
                    detail="task UPID:... completed OK",
                    upid=upid,
                ),
            ),
            stopped_early=False,
            stop_reason=None,
        )

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fake_execute_plan)
    path = write_config(tmp_path, state={"path": str(state_path)})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 0
    assert observed["during"] == (upid,)
    assert observed["after"] == ()
    # And the run's own final save (recording this move's cooldowns) must
    # not have reverted `on_inflight_finished()`'s own already-persisted
    # clearing of it (see `_handle_apply()`'s own `finally` block).
    assert load_state(str(state_path)).inflight_upids == ()


def test_apply_stops_the_whole_run_when_the_operator_quits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    balanced = _balanced_apply_topology()
    two_groups = Topology(
        groups=(
            balanced.groups[0],
            Group(name="fc-tier2", storages=balanced.groups[0].storages, disks=()),
        ),
        warnings=(),
    )
    _patch_plan_deps(monkeypatch, two_groups, _balanced_apply_group_load())

    def fake_execute_plan(
        client: object,
        group: object,
        schedule_result: object,
        migration: object,
        execution: object,
        mode: object,
        exclude: object = None,
        confirm: object = None,
        clock: object = None,
        deadline: object = None,
        move_costs_by_key: object = None,
        max_migrations: object = None,
        on_inflight_started: object = None,
        on_inflight_finished: object = None,
    ) -> ExecutionResult:
        return ExecutionResult(outcomes=(), stopped_early=True, stop_reason="operator quit")

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fake_execute_plan)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 0
    out = capsys.readouterr().out
    # Only the first group's own report -- fc-tier2 was never even planned
    # once the operator quit on fc-tier1.
    assert out.count("→ ACT") == 1


def test_apply_exits_quietly_when_state_json_is_already_locked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.state import acquire_lock, release_lock

    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("a locked run must never reach PVE at all")

    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", fail)
    state_path = tmp_path / "state.json"
    path = write_config(tmp_path, state={"path": str(state_path)})
    handle = acquire_lock(str(state_path))
    assert handle is not None
    try:
        assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 0
        assert capsys.readouterr().out == ""
    finally:
        release_lock(handle)


def test_apply_stops_and_exits_1_on_a_metrics_error_without_visiting_later_groups(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.exceptions import MetricsError

    two_groups = _two_group_topology()
    monkeypatch.setattr("proxmox_storage_drs.cli.build_pve_client", lambda cfg: FAKE_CLIENT)
    monkeypatch.setattr("proxmox_storage_drs.cli.build_topology", _fake_build_topology(two_groups))
    monkeypatch.setattr("proxmox_storage_drs.cli.reconcile_inflight", _fake_reconcile_inflight)

    def per_group_load(
        prom_client: object,
        metrics: object,
        window: object,
        load_weights: object,
        group: Group,
        last_known_loads: object = None,
        node_selector: object = None,
        *,
        now: object = None,
    ) -> GroupLoad:
        if group.name == "fc-tier1":
            raise MetricsError("connection refused")
        return GroupLoad(
            group_name=group.name,
            idle=True,
            average_utilization=0.0,
            disks=(),
            storages=(
                StorageLoad(storage_id="san-a", load=0.0, utilization=0.0),
                StorageLoad(storage_id="san-b", load=0.0, utilization=0.0),
            ),
        )

    monkeypatch.setattr("proxmox_storage_drs.cli.compute_group_load", per_group_load)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 1
    out = capsys.readouterr().out
    assert "fc-tier1 — plan unavailable: connection refused" in out
    # The first group's metrics error ends the run: fc-tier2, planned after
    # it, is never reached (a cluster the tool cannot fully observe is not
    # one it plans further groups on).
    assert "fc-tier2 → NO ACTION" not in out


def test_apply_json_output_includes_the_execution_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "dry-run", "--json", "apply"]) == 0
    payload = json.loads(capsys.readouterr().out)
    group_out = next(g for g in payload["groups"] if g["name"] == "fc-tier1")
    assert group_out["execution"]["stopped_early"] is False
    assert group_out["execution"]["outcomes"][0]["status"] == "would_move"


def test_apply_stops_visiting_groups_after_an_aborting_outcome(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PVE API error the executor cannot plan around fails the *whole* run:
    the second group is never executed (it would run against a cluster the
    tool has just failed to read), and the exit code is 1."""
    from proxmox_storage_drs.execute import ExecutionResult, MoveOutcome

    base = _balanced_apply_topology()
    first = base.groups[0]
    second = Group(name="fc-tier2", storages=first.storages, disks=first.disks)
    _patch_plan_deps(
        monkeypatch, Topology(groups=(first, second), warnings=()), _balanced_apply_group_load()
    )
    executed: list[str] = []

    def fake_execute_plan(client: object, group: Group, *args: object, **kwargs: object) -> object:
        executed.append(group.name)
        return ExecutionResult(
            outcomes=(
                MoveOutcome(
                    "101:scsi0",
                    "san-a",
                    "san-b",
                    "failed",
                    "could not re-read 'san-b'",
                    always_stop=True,
                    abort_run=True,
                ),
            ),
            stopped_early=True,
            stop_reason="101:scsi0 failed: could not re-read 'san-b'",
        )

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fake_execute_plan)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 1
    assert executed == [first.name]


def test_apply_exits_1_when_a_move_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult, MoveOutcome

    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())

    def fake_execute_plan(
        client: object,
        group: object,
        schedule_result: object,
        migration: object,
        execution: object,
        mode: object,
        exclude: object = None,
        confirm: object = None,
        clock: object = None,
        deadline: object = None,
        move_costs_by_key: object = None,
        max_migrations: object = None,
        on_inflight_started: object = None,
        on_inflight_finished: object = None,
    ) -> ExecutionResult:
        return ExecutionResult(
            outcomes=(
                MoveOutcome(
                    disk_key="101:scsi0",
                    from_storage="san-a",
                    to_storage="san-b",
                    status="failed",
                    detail="move_disk task failed: mirror error",
                ),
            ),
            stopped_early=True,
            stop_reason="101:scsi0 failed: move_disk task failed: mirror error",
        )

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fake_execute_plan)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 1
    out = capsys.readouterr().out
    assert "failed: move_disk task failed" in out
    assert "run stopped early" in out


# ------------------------------------------------------ apply's payback gate (S-02)


def test_apply_refuses_a_move_rejected_by_the_hard_duration_rule(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_repairable_sample_topology()`'s one move sits on a `saferemove`
    storage large enough that its wipe alone exceeds the default
    `migration.max_single_move_duration` (6h) -- `payback_result.rejected_moves`
    names it, `aggregate_ok` is still `True` (the reserve-override
    exemption). Section 7.3's hard per-move rule must refuse it
    regardless: `execute_plan()` must never be called at all (REVIEW.md
    S-02), not merely have its outcome relabeled afterwards."""

    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("a payback-rejected move must never reach execute_plan()")

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fail)
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 0
    out = capsys.readouterr().out
    assert (
        "web01(101):scsi0" in out
        and "refused: would take longer than migration.max_single_move_duration allows" in out
    )


def test_apply_refuses_the_whole_plan_when_the_aggregate_payback_test_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_balanced_apply_topology()`'s one move easily clears the default
    `migration.payback_ratio` (10) on its own economics -- raising the
    configured ratio well above its real one fails the *aggregate* test
    without tripping the hard per-move duration rule, so this exercises
    the other half of S-02's gate: refuse the whole plan, never call
    `execute_plan()` at all, even though nothing about this move is
    individually rejected. `delta_capacity_spread` is set to 0 so the
    real ratio stays a pure alpha/imbalance number, not entangled with
    the section 12 data-spread term this test is not about."""

    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("a plan failing the aggregate payback test must never execute")

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fail)
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    # The 365d default horizon (section 12) makes the real ratio here
    # roughly 30,000 -- payback_ratio must clear that to still fail the
    # aggregate test, unlike the pre-section-12 7d horizon's ~577.
    path = write_config(
        tmp_path,
        state={"path": str(tmp_path / "state.json")},
        migration={"payback_ratio": 100_000},
        objective={"delta_capacity_spread": 0.0},
    )
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 0
    out = capsys.readouterr().out
    assert "a(101):scsi0" in out
    assert "refused: this plan's balance benefit does not outweigh its migration cost" in out
    # Refused, not failed -- state.json must be untouched, same as a
    # group the gate never acted on.
    assert load_state(str(tmp_path / "state.json")).last_balance.at is None


def test_apply_confirm_mode_shows_the_payback_verdict_before_the_first_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    seen_before_prompt = {}

    def fake_input(prompt: str) -> str:
        seen_before_prompt["out"] = capsys.readouterr().out
        return "n"

    monkeypatch.setattr("builtins.input", fake_input)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 0
    assert "payback:" in seen_before_prompt["out"]
    assert "✓" in seen_before_prompt["out"]


# --------------------------------------------------------- auto mode (phase 8)


def test_real_local_now_resolves_a_real_iana_zone_when_available() -> None:
    """On a real Linux host (this project's only packaged target), the
    result should carry a genuine `zoneinfo.ZoneInfo`, not a frozen UTC
    offset -- the whole reason `cli._real_local_now()` exists instead of
    a bare `datetime.now().astimezone()` call."""
    import os
    from zoneinfo import ZoneInfo

    if not os.path.exists("/etc/localtime"):
        pytest.skip("no /etc/localtime on this system")
    now = cli._real_local_now()
    assert isinstance(now.tzinfo, ZoneInfo)


def test_real_local_now_falls_back_when_the_zone_cannot_be_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_a: object, **_k: object) -> str:
        raise OSError("no such file")

    monkeypatch.setattr("proxmox_storage_drs.cli.os.path.realpath", fail)
    now = cli._real_local_now()
    # Still a usable, timezone-aware datetime -- just not IANA-backed.
    assert now.tzinfo is not None


def test_real_local_now_falls_back_for_an_unknown_zone_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.os.path.realpath", lambda _p: "/usr/share/zoneinfo/Nowhere/Fake"
    )
    now = cli._real_local_now()
    assert now.tzinfo is not None


def _make_group_plan(
    group: Group,
    resolved: ResolvedConfig,
    moves: tuple[ScheduledMove, ...],
    act: bool = True,
    rejected_moves: tuple[str, ...] = (),
    aggregate_ok: bool = True,
    deadlocked: tuple[str, ...] = (),
) -> cli._GroupPlan:
    from proxmox_storage_drs.gates import GateDecision
    from proxmox_storage_drs.payback import MoveCost, PaybackResult
    from proxmox_storage_drs.schedule import ScheduleResult

    load_by_key = {d.key: 1.0 for d in group.disks}
    decision = GateDecision(
        act=act,
        reason="test",
        reserve_override=False,
        drift_fraction=None,
        imbalance_fraction=0.5,
    )
    if not act:
        return cli._GroupPlan(
            group_load=GroupLoad(
                group_name=group.name,
                idle=False,
                average_utilization=1.0,
                disks=(),
                storages=(),
            ),
            decision=decision,
        )
    group_load = GroupLoad(
        group_name=group.name,
        idle=False,
        average_utilization=1.0,
        disks=tuple(DiskLoad(disk_key=d.key, load=1.0, flagged_reason=None) for d in group.disks),
        storages=tuple(
            StorageLoad(storage_id=s.id, load=0.0, utilization=0.0) for s in group.storages
        ),
    )
    schedule_result = ScheduleResult(
        order=moves,
        deadlocked=deadlocked,
        final_assignment={d.key: d.current_storage for d in group.disks},
    )
    move_costs = tuple(
        MoveCost(m.disk_key, 100.0, 0.0, 100.0, m.disk_key in rejected_moves, False) for m in moves
    )
    payback_result = PaybackResult(
        move_costs=move_costs,
        benefit_load_seconds=1_000_000.0,
        rejected_moves=rejected_moves,
        aggregate_ok=aggregate_ok,
    )
    solve_outcome = cli._SolveOutcome(
        assignment={d.key: d.current_storage for d in group.disks},
        initial_breakdown=_fake_breakdown(group, load_by_key, resolved),
        backend="heuristic",
        status=None,
    )
    return cli._GroupPlan(
        group_load=group_load,
        decision=decision,
        solve_outcome=solve_outcome,
        schedule_result=schedule_result,
        final_breakdown=_fake_breakdown(group, load_by_key, resolved),
        payback_result=payback_result,
    )


def _one_move(group: Group) -> ScheduledMove:
    disk = group.disks[0]
    return ScheduledMove(
        disk_key=disk.key,
        vmid=disk.vmid,
        device=disk.device,
        from_storage="san-a",
        to_storage="san-b",
        size_bytes=disk.size_bytes,
        imbalance_reduction=1.0,
        resolves_reserve_violation=False,
    )


def _moved_outcome(move: ScheduledMove) -> MoveOutcome:
    # `upid` set, like every real "moved" outcome -- REVIEW.md T-06's
    # launches-only budget accounting keys off it.
    return MoveOutcome(
        move.disk_key, move.from_storage, move.to_storage, "moved", "task OK", upid="UPID:test"
    )


def _replan_needed_outcome(move: ScheduledMove) -> MoveOutcome:
    return MoveOutcome(
        move.disk_key, move.from_storage, move.to_storage, "replan_needed", "no longer matches"
    )


# --------------------------------------------------------------------- explain


def _fragmented_group() -> Group:
    """VM 101 has one movable disk (``scsi0``, on ``san-a``) and one
    snapshot-pinned disk (``scsi1``, on ``san-b``) -- section 3.6's
    "cannot fully consolidate" case. VM 102's one disk is pinned too, but
    alone on its own storage, so it is *not* fragmented (section 5.4's
    kappa only fires, and ``explain`` only reports, when a pin actually
    keeps a VM spread across more than one storage)."""
    storages = tuple(
        Storage(
            id=sid,
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=8 * (1 << 40),
            used_bytes=0,
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        )
        for sid in ("san-a", "san-b")
    )
    disks = (
        Disk(
            key="101:scsi0",
            vmid=101,
            device="scsi0",
            vm_name="web01",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
        Disk(
            key="101:scsi1",
            vmid=101,
            device="scsi1",
            vm_name="web01",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-b",
            format="raw",
            pinned_reason="snapshots present (1)",
        ),
        Disk(
            key="102:scsi0",
            vmid=102,
            device="scsi0",
            vm_name="db01",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-b",
            format="raw",
            pinned_reason="locked: backup",
        ),
    )
    return Group(name="fc-tier1", storages=storages, disks=disks)


def test_pinned_disks_lists_only_pinned_ones_sorted_by_vmid_and_device() -> None:
    group = _fragmented_group()
    pinned = cli._pinned_disks(group)
    assert [d.key for d in pinned] == ["101:scsi1", "102:scsi0"]


def test_fragmented_vms_names_the_vm_with_a_pin_across_two_storages() -> None:
    group = _fragmented_group()
    fragmented = cli._fragmented_vms(group, assignment=None)
    assert len(fragmented) == 1
    vmid, vm_name, pinned = fragmented[0]
    assert (vmid, vm_name) == (101, "web01")
    assert [d.key for d in pinned] == ["101:scsi1"]


def test_fragmented_vms_ignores_a_pin_alone_on_one_storage() -> None:
    # 102 has exactly one disk, pinned or not -- never "spread" at all.
    group = _fragmented_group()
    fragmented = cli._fragmented_vms(group, assignment=None)
    assert 102 not in {vmid for vmid, _, _ in fragmented}


def test_fragmented_vms_uses_the_final_assignment_when_one_was_computed() -> None:
    """A plan that (hypothetically) moved 101:scsi0 onto san-b would
    reunite VM 101 -- ``explain`` must reflect the plan's own outcome, not
    just current placement (REVIEW.md R-02's same reasoning)."""
    group = _fragmented_group()
    reunited = {"101:scsi0": "san-b", "101:scsi1": "san-b", "102:scsi0": "san-b"}
    assert cli._fragmented_vms(group, assignment=reunited) == []


def test_pin_action_hint_names_something_to_do_only_when_there_is_something() -> None:
    """Section 9.5's own example: a standing policy exclusion carries no
    hint (there is nothing to "unblock"), everything else does."""
    assert (
        cli._pin_action_hint("snapshots present (2)")
        == "planned around; clear snapshots to make this VM movable"
    )
    assert cli._pin_action_hint(
        "unreferenced companion volume s:vm-1-disk-1 (snapshot chain or orphan)"
    ) == (
        "planned around; check that volume and, if it is a leftover copy, "
        "delete it by hand to make this VM movable"
    )
    assert cli._pin_action_hint("cooldown: moved recently, 5.0m left") == "re-check next run"
    assert cli._pin_action_hint("locked: backup") == "re-check next run once the lock releases"
    assert (
        cli._pin_action_hint("pending config change (unapplied)")
        == "apply the pending change (reboot the VM) or revert it, then re-check"
    )
    assert (
        cli._pin_action_hint("pending deletion (unapplied)")
        == "apply the pending change (reboot the VM) or revert it, then re-check"
    )
    assert cli._pin_action_hint("excluded by config") is None
    assert (
        cli._pin_action_hint("excluded: unused disk (exclude.include_unused_disks=false)") is None
    )
    assert cli._pin_action_hint(None) is None


def test_pinned_load_fraction_divides_pinned_by_total() -> None:
    group = _fragmented_group()
    load_by_key = {"101:scsi0": 1.0, "101:scsi1": 2.0, "102:scsi0": 1.0}
    result = cli._pinned_load_fraction(group, load_by_key)
    assert result == (3.0, 4.0)


def test_pinned_load_fraction_is_none_for_an_idle_group() -> None:
    group = _fragmented_group()
    assert cli._pinned_load_fraction(group, {}) is None


def test_render_explain_data_source_line_names_the_selector_and_window(tmp_path: Path) -> None:
    resolved = _resolved_config(tmp_path)
    line = cli._render_explain_data_source_line(resolved, 'nodename=~"pve01|pve02"')
    assert 'nodename=~"pve01|pve02"' in line
    assert "lookback" in line and "quantile" in line and "rate_window" in line


def test_render_explain_data_source_line_names_no_filter_when_unset(tmp_path: Path) -> None:
    resolved = _resolved_config(tmp_path)
    line = cli._render_explain_data_source_line(resolved, None)
    assert "no node-scoping filter" in line


def test_render_explain_human_verbose_adds_the_data_source_line_once(tmp_path: Path) -> None:
    """One line for the whole run, not once per group -- every group here
    shares the identical node selector and window settings."""
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, (_one_move(group),))
    topology = Topology(groups=(group, dataclasses.replace(group, name="fc-tier2")), warnings=())
    group_plans = {"fc-tier1": group_plan, "fc-tier2": group_plan}

    quiet = cli._render_explain_human(topology, group_plans, resolved, None, verbose=False)
    assert "data source:" not in quiet

    loud = cli._render_explain_human(
        topology, group_plans, resolved, 'nodename=~"pve01"', verbose=True
    )
    assert loud.count("data source:") == 1
    assert 'nodename=~"pve01"' in loud


def test_render_group_explain_human_shows_pins_fragmentation_and_objective(
    tmp_path: Path,
) -> None:
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    move = ScheduledMove(
        disk_key="101:scsi0",
        vmid=101,
        device="scsi0",
        from_storage="san-a",
        to_storage="san-b",
        size_bytes=group.disks[0].size_bytes,
        imbalance_reduction=1.0,
        resolves_reserve_violation=False,
    )
    group_plan = _make_group_plan(group, resolved, (move,))
    lines = cli._render_group_explain_human(group, group_plan, resolved)
    text = "\n".join(lines)
    assert "objective:" in text
    assert "measured load:" in text
    assert "san-a" in text and "san-b" in text  # the group's own storages, not just pins
    assert "pinned (not movable this run):" in text
    assert "web01(101):scsi1" in text and "snapshots present (1)" in text
    assert "planned around; clear snapshots to make this VM movable" in text
    assert "db01(102):scsi0" in text and "locked: backup" in text
    assert "re-check next run once the lock releases" in text
    assert "cannot fully consolidate:" in text
    assert "101 (web01)" in text
    assert "pinned load" in text
    assert lines[-1] == ""  # exactly one trailing blank line, plan's own contract
    assert lines[-2] != ""  # ... not two


def test_render_group_explain_human_no_action_still_shows_pins(tmp_path: Path) -> None:
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    from proxmox_storage_drs.gates import GateDecision

    group_plan = cli._GroupPlan(
        group_load=GroupLoad(
            group_name=group.name, idle=False, average_utilization=1.0, disks=(), storages=()
        ),
        decision=GateDecision(
            act=False,
            reason="imbalance below threshold",
            reserve_override=False,
            drift_fraction=None,
            imbalance_fraction=0.05,
        ),
    )
    lines = cli._render_group_explain_human(group, group_plan, resolved)
    text = "\n".join(lines)
    assert "NO ACTION: imbalance below threshold" in text
    assert "cannot fully consolidate:" in text
    assert "101 (web01)" in text
    assert "objective:" not in text  # nothing was solved this run


def test_render_group_explain_human_load_error_is_unchanged_from_plan(tmp_path: Path) -> None:
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = cli._GroupPlan(load_error="Prometheus unreachable")
    lines = cli._render_group_explain_human(group, group_plan, resolved)
    assert lines == ["Group fc-tier1 — plan unavailable: Prometheus unreachable", ""]


def test_render_group_explain_human_pinned_load_over_threshold_warns(tmp_path: Path) -> None:
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, (_one_move(group),))
    # `_make_group_plan()` gives every disk load 1.0; two of this group's
    # three disks are pinned, so the fraction (0.667) clears any
    # reasonable warn threshold.
    lines = cli._render_group_explain_human(group, group_plan, resolved)
    text = "\n".join(lines)
    assert "warn at 25%" in text
    assert "may be structural" in text


def test_render_explain_json_includes_objective_pins_fragmentation_and_pinned_load(
    tmp_path: Path,
) -> None:
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, (_one_move(group),))
    # Round-tripped through JSON, like every other `--json` test here, so
    # this is also a check that the payload is actually JSON-serializable,
    # not just a `dict[str, object]` mypy accepts.
    out = json.loads(
        json.dumps(
            cli._render_group_explain_json(
                group,
                group_plan,
                warn_fraction=0.25,
                objective=resolved.config.objective,
                tiny_disk_bytes=resolved.config.migration.tiny_disk_bytes,
            )
        )
    )
    assert out["objective"] is not None
    assert {d["disk_key"] for d in out["pinned_disks"]} == {"101:scsi1", "102:scsi0"}
    assert {s["id"] for s in out["storages"]} == {"san-a", "san-b"}
    assert {d["key"] for d in out["disks"]} == {"101:scsi0", "101:scsi1", "102:scsi0"}
    assert out["fragmentation"] == [
        {
            "vmid": 101,
            "vm_name": "web01",
            "blockers": [
                {"device": "scsi1", "disk_key": "101:scsi1", "reason": "snapshots present (1)"}
            ],
        }
    ]
    assert out["pinned_load"]["warn_fraction"] == 0.25
    assert out["pinned_load"]["fraction"] == pytest.approx(2 / 3)
    pinned_by_key = {d["disk_key"]: d for d in out["pinned_disks"]}
    assert (
        pinned_by_key["101:scsi1"]["action_hint"]
        == "planned around; clear snapshots to make this VM movable"
    )
    assert pinned_by_key["102:scsi0"]["action_hint"] == "re-check next run once the lock releases"


def test_render_group_explain_human_shows_the_closest_alternative_when_act_but_nothing_moved(
    tmp_path: Path,
) -> None:
    """Found needed dogfooding against a real cluster: the gate said ACT
    (44.5% imbalance) and the solver's own "optimal" verdict was to move
    nothing, with no other line anywhere explaining why. `_make_group_plan`
    with an empty ``moves`` tuple reproduces exactly that shape -- act,
    but the group's own final breakdown reflects the seeded (unmoved)
    assignment, section 5.4's "do nothing" outcome."""
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, moves=())
    text = "\n".join(cli._render_group_explain_human(group, group_plan, resolved))
    assert "no moves made: the objective is lowest at the current assignment" in text
    assert "closest alternative: web01(101):scsi0 san-a → san-b" in text
    assert "rejected" in text


def test_render_group_explain_human_names_a_total_deadlock_not_the_objective(
    tmp_path: Path,
) -> None:
    """X-10: the final assignment equals the seed both when the solver's
    own optimal choice was to move nothing, and when order_moves() staged
    away every move it *did* propose (total deadlock). The two are not the
    same fact and must not share the "objective is lowest" wording."""
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, moves=(), deadlocked=("101:scsi0",))
    text = "\n".join(cli._render_group_explain_human(group, group_plan, resolved))
    assert "the objective is lowest at the current assignment" not in text
    assert "staged away by the scheduler (1 deadlocked)" in text


def test_render_group_explain_json_includes_rejected_alternative_when_act_but_nothing_moved(
    tmp_path: Path,
) -> None:
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, moves=())
    out = json.loads(
        json.dumps(
            cli._render_group_explain_json(
                group,
                group_plan,
                warn_fraction=0.25,
                objective=resolved.config.objective,
                tiny_disk_bytes=resolved.config.migration.tiny_disk_bytes,
            )
        )
    )
    alt = out["rejected_alternative"]
    assert alt is not None
    assert alt["disk_key"] == "101:scsi0"
    assert alt["vmid"] == 101
    assert alt["device"] == "scsi0"
    assert alt["from_storage"] == "san-a"
    assert alt["to_storage"] == "san-b"
    assert alt["objective"]["total"] > alt["baseline"]["total"]
    assert alt["worse_by"] == pytest.approx(alt["objective"]["total"] - alt["baseline"]["total"])


def test_render_group_explain_json_omits_rejected_alternative_when_gate_did_not_act(
    tmp_path: Path,
) -> None:
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, moves=(), act=False)
    out = json.loads(
        json.dumps(
            cli._render_group_explain_json(
                group,
                group_plan,
                warn_fraction=0.25,
                objective=resolved.config.objective,
                tiny_disk_bytes=resolved.config.migration.tiny_disk_bytes,
            )
        )
    )
    assert out["rejected_alternative"] is None


def test_render_group_explain_json_omits_rejected_alternative_once_a_move_is_scheduled(
    tmp_path: Path,
) -> None:
    """Unlike the other two cases above, this needs a hand-built
    ``final_breakdown`` -- `_make_group_plan`'s own ``final_breakdown`` is
    always derived from the seeded (unmoved) assignment regardless of the
    ``moves`` tuple it is given (a test-harness simplification), so it can
    never exercise "a real move was actually scheduled" on its own."""
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, moves=())
    assert group_plan.final_breakdown is not None
    moved_breakdown = dataclasses.replace(
        group_plan.final_breakdown, moved_disk_keys=frozenset({"101:scsi0"})
    )
    group_plan = dataclasses.replace(group_plan, final_breakdown=moved_breakdown)
    out = json.loads(
        json.dumps(
            cli._render_group_explain_json(
                group,
                group_plan,
                warn_fraction=0.25,
                objective=resolved.config.objective,
                tiny_disk_bytes=resolved.config.migration.tiny_disk_bytes,
            )
        )
    )
    assert out["rejected_alternative"] is None


def test_render_explain_json_always_includes_query_provenance(tmp_path: Path) -> None:
    """Unlike the human report's `-v`-gated line, JSON has no notion of
    verbosity -- the query provenance is always present."""
    resolved = _resolved_config(tmp_path)
    group = _fragmented_group()
    group_plan = _make_group_plan(group, resolved, (_one_move(group),))
    topology = Topology(groups=(group,), warnings=())
    out = cli._render_explain_json(
        topology, {"fc-tier1": group_plan}, resolved, 'nodename=~"pve01"'
    )
    assert out["query"] == {
        "node_selector": 'nodename=~"pve01"',
        "window_lookback_seconds": resolved.config.window.lookback_seconds,
        "quantile": resolved.config.window.quantile,
        "rate_window_seconds": resolved.config.metrics.rate_window_seconds,
        "step_seconds": resolved.config.metrics.step_seconds,
    }


def test_explain_handler_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "explain"]) == 0
    out = capsys.readouterr().out
    assert (
        "Group fc-tier1 → ACT: reserve short on san-a (3.00 TiB), "
        "but this run's plan clears none of it" in out
    )
    assert "web01(101):scsi0" in out
    assert "san-a → san-b" in out
    assert "pinned (not movable this run):" in out
    assert "db01(102):scsi0" in out and "locked: backup" in out
    assert "objective:" in out
    assert "measured load:" in out
    assert "data source:" not in out  # -v not passed


def test_explain_handler_verbose_shows_the_data_source_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "-v", "explain"]) == 0
    out = capsys.readouterr().out
    assert "data source:" in out
    # FAKE_CLIENT.node_names() is empty and no extra_selector is configured
    # here, so the auto-derived filter has nothing to build from.
    assert "no node-scoping filter" in out


def test_explain_handler_json_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    path = write_config(tmp_path)
    assert cli.main(["-c", str(path), "--json", "explain"]) == 0
    payload = json.loads(capsys.readouterr().out)
    (group_out,) = payload["groups"]
    assert group_out["name"] == "fc-tier1"
    assert group_out["objective"] is not None
    assert any(d["disk_key"] == "102:scsi0" for d in group_out["pinned_disks"])
    assert {s["id"] for s in group_out["storages"]} == {"san-a", "san-b"}
    assert {d["key"] for d in group_out["disks"]} == {"101:scsi0", "102:scsi0"}
    assert payload["query"]["node_selector"] is None  # FAKE_CLIENT has no nodes configured


def test_run_auto_group_refuses_outside_every_configured_time_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(
        tmp_path,
        execution={
            "time_windows": [{"days": ["mon"], "start": "01:00", "end": "02:00"}],
        },
    )
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))

    def fail(*_a: object, **_k: object) -> ExecutionResult:
        raise AssertionError("outside every window: _apply_payback_gate must never be called")

    monkeypatch.setattr("proxmox_storage_drs.cli._apply_payback_gate", fail)

    # 2026-09-07 is a Monday; 12:00 is well outside 01:00-02:00.
    fixed_now = datetime(2026, 9, 7, 12, 0, tzinfo=timezone.utc)
    result, budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
        local_now=lambda: fixed_now,
    )
    assert result.stopped_early is True
    assert result.stop_reason == "outside execution.time_windows"
    assert result.outcomes[0].status == "skipped"
    assert budget is None


def test_run_auto_group_allows_execution_inside_a_configured_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(
        tmp_path,
        execution={
            "time_windows": [{"days": ["mon"], "start": "00:00", "end": "23:59"}],
        },
    )
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))

    monkeypatch.setattr(
        "proxmox_storage_drs.cli._apply_payback_gate",
        lambda *a, **k: ExecutionResult((_moved_outcome(move),), False, None),
    )
    fixed_now = datetime(2026, 9, 7, 12, 0, tzinfo=timezone.utc)
    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
        local_now=lambda: fixed_now,
    )
    assert result.outcomes[0].status == "moved"
    assert result.stopped_early is False


def test_run_auto_group_no_time_windows_configured_means_unrestricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))
    monkeypatch.setattr(
        "proxmox_storage_drs.cli._apply_payback_gate",
        lambda *a, **k: ExecutionResult((_moved_outcome(move),), False, None),
    )
    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
    )
    assert result.outcomes[0].status == "moved"


def test_run_auto_group_replans_and_succeeds_on_the_second_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))
    second_plan = _make_group_plan(group, resolved, (move,))

    calls = {"n": 0}

    def fake_gate(*a: object, **k: object) -> ExecutionResult:
        calls["n"] += 1
        if calls["n"] == 1:
            return ExecutionResult((_replan_needed_outcome(move),), True, "no longer matches")
        return ExecutionResult((_moved_outcome(move),), False, None)

    monkeypatch.setattr("proxmox_storage_drs.cli._apply_payback_gate", fake_gate)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        lambda *a, **k: Topology(groups=(group,), warnings=()),
    )
    monkeypatch.setattr("proxmox_storage_drs.cli._plan_group", lambda *a, **k: second_plan)

    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
    )
    assert calls["n"] == 2
    assert [o.status for o in result.outcomes] == ["replan_needed", "moved"]
    assert result.stopped_early is False
    assert result.stop_reason is None


def test_run_auto_group_replans_when_the_mismatch_is_not_the_last_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REVIEW.md T-01: the concurrent executor cannot return the instant a
    `replan_needed` mismatch is found -- other moves already in flight
    keep polling to their own conclusion first
    (`test_concurrent_replan_mismatch_can_land_before_a_still_inflight_moves_outcome`
    in `test_execute.py` reproduces this against the real executor), so a
    single `_apply_payback_gate()` call's own ``ExecutionResult.outcomes``
    can already contain a `"replan_needed"` outcome that is *not* last.
    `needs_replan` must key off membership (`any(...)`), not
    `outcomes[-1]` -- otherwise this run would stop here instead of
    re-planning, silently narrowing the manual's own auto-mode contract
    under concurrency."""
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    other_move = ScheduledMove(
        disk_key="999:scsi0",
        vmid=999,
        device="scsi0",
        from_storage="san-a",
        to_storage="san-b",
        size_bytes=move.size_bytes,
        imbalance_reduction=1.0,
        resolves_reserve_violation=False,
    )
    group_plan = _make_group_plan(group, resolved, (move, other_move))
    second_plan = _make_group_plan(group, resolved, (move,))

    calls = {"n": 0}

    def fake_gate(*a: object, **k: object) -> ExecutionResult:
        calls["n"] += 1
        if calls["n"] == 1:
            # The mismatch (`other_move`) lands *first*; the still-inflight
            # `move` resolves cleanly afterwards -- exactly the ordering
            # the concurrent executor can produce.
            return ExecutionResult(
                (_replan_needed_outcome(other_move), _moved_outcome(move)),
                True,
                "no longer matches",
            )
        return ExecutionResult((_moved_outcome(move),), False, None)

    monkeypatch.setattr("proxmox_storage_drs.cli._apply_payback_gate", fake_gate)
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        lambda *a, **k: Topology(groups=(group,), warnings=()),
    )
    monkeypatch.setattr("proxmox_storage_drs.cli._plan_group", lambda *a, **k: second_plan)

    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
    )
    assert calls["n"] == 2
    assert [o.status for o in result.outcomes] == ["replan_needed", "moved", "moved"]
    assert result.stopped_early is False
    assert result.stop_reason is None


def test_run_auto_group_records_each_attempts_cooldown_before_replanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REVIEW.md T-02: section 9.2 step 2 ("record the moves already
    completed ... including their cooldown timestamps") must happen
    *before* step 3 re-plans, so the re-plan sees the first attempt's own
    executed move as history -- not the pre-group `state` snapshot. This
    also covers the crash-window half of T-02: `state_box.value` (what
    `_handle_apply()`'s `finally` block actually saves) must already
    carry the first attempt's cooldown by the time the second attempt
    starts, not only once the whole group's loop returns."""
    from proxmox_storage_drs.execute import ExecutionResult
    from proxmox_storage_drs.state import disk_state_key

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))
    second_plan = _make_group_plan(group, resolved, (move,))

    calls = {"n": 0}
    seen_state_cooldowns: list[dict[str, str]] = []

    def fake_gate(*a: object, **k: object) -> ExecutionResult:
        calls["n"] += 1
        if calls["n"] == 1:
            return ExecutionResult((_moved_outcome(move), _replan_needed_outcome(move)), True, "x")
        return ExecutionResult((_moved_outcome(move),), False, None)

    def fake_build_topology(
        client: object, config: object, *, state: object, now: object
    ) -> Topology:
        seen_state_cooldowns.append(dict(state.cooldowns.disk))  # type: ignore[attr-defined]
        return Topology(groups=(group,), warnings=())

    box = cli._InflightStateBox(empty_state())
    monkeypatch.setattr("proxmox_storage_drs.cli._apply_payback_gate", fake_gate)
    monkeypatch.setattr("proxmox_storage_drs.cli.build_topology", fake_build_topology)
    monkeypatch.setattr("proxmox_storage_drs.cli._plan_group", lambda *a, **k: second_plan)

    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        box,
        group,
        group_plan,
        None,
    )
    assert calls["n"] == 2
    # The re-plan's own `build_topology()` call must already see the first
    # attempt's cooldown -- not an empty dict.
    key = disk_state_key(group.name, move.vmid, move.device)
    assert seen_state_cooldowns == [{key: seen_state_cooldowns[0][key]}]
    # And the box the crash-recovery `finally` block would save reflects
    # it too, independent of whether this function ever returns normally.
    assert key in box.value.cooldowns.disk
    assert result.stopped_early is False


def test_run_auto_group_stops_cleanly_when_a_replan_concludes_no_action_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))
    no_action_plan = _make_group_plan(group, resolved, (), act=False)

    monkeypatch.setattr(
        "proxmox_storage_drs.cli._apply_payback_gate",
        lambda *a, **k: ExecutionResult((_replan_needed_outcome(move),), True, "no longer matches"),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        lambda *a, **k: Topology(groups=(group,), warnings=()),
    )
    monkeypatch.setattr("proxmox_storage_drs.cli._plan_group", lambda *a, **k: no_action_plan)

    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
    )
    assert [o.status for o in result.outcomes] == ["replan_needed"]
    assert result.stopped_early is False
    assert result.stop_reason is None
    assert not result.aborted and not result.replans_exhausted


def test_run_auto_group_stops_after_exhausting_max_replans_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(tmp_path, execution={"max_replans_per_run": 2})
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))

    monkeypatch.setattr(
        "proxmox_storage_drs.cli._apply_payback_gate",
        lambda *a, **k: ExecutionResult((_replan_needed_outcome(move),), True, "no longer matches"),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        lambda *a, **k: Topology(groups=(group,), warnings=()),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli._plan_group",
        lambda *a, **k: _make_group_plan(group, resolved, (move,)),
    )

    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
    )
    # One initial attempt plus two re-plans = three replan_needed outcomes.
    assert [o.status for o in result.outcomes] == ["replan_needed"] * 3
    assert result.stopped_early is True
    assert result.stop_reason is not None
    assert "max_replans_per_run" in result.stop_reason
    assert "exceeded" in result.stop_reason
    # Bailing out after too much external churn is a warning, not a failure:
    # the next run starts from fresh state.
    assert result.replans_exhausted is True
    assert result.aborted is False


def test_run_auto_group_fails_the_run_when_a_replan_cannot_load_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Prometheus error while re-planning is *not* "the gates concluded no
    action is needed" -- it aborts the run (non-zero), instead of ending it
    quietly as if the re-plan had succeeded."""
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))

    monkeypatch.setattr(
        "proxmox_storage_drs.cli._apply_payback_gate",
        lambda *a, **k: ExecutionResult((_replan_needed_outcome(move),), True, "no longer matches"),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology",
        lambda *a, **k: Topology(groups=(group,), warnings=()),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli._plan_group",
        lambda *a, **k: cli._GroupPlan(load_error="connection refused"),
    )
    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
    )
    assert result.aborted is True
    assert result.abort_reason is not None and "connection refused" in result.abort_reason
    assert result.stopped_early is True
    assert result.stop_reason == result.abort_reason
    assert result.replans_exhausted is False


def test_run_auto_group_does_not_replan_after_an_aborting_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `abort_run` outcome (a PVE API error the executor could not plan
    around) ends the run even when a `replan_needed` outcome sits beside it:
    re-planning against the same unreadable cluster cannot help."""
    from proxmox_storage_drs.execute import ExecutionResult, MoveOutcome

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))
    aborting = MoveOutcome(
        move.disk_key,
        move.from_storage,
        move.to_storage,
        "failed",
        "could not re-read 'san-b'",
        always_stop=True,
        abort_run=True,
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli._apply_payback_gate",
        lambda *a, **k: ExecutionResult((_replan_needed_outcome(move), aborting), True, "x"),
    )

    def must_not_replan(*a: object, **k: object) -> None:
        raise AssertionError("an aborted run must not re-plan")

    monkeypatch.setattr("proxmox_storage_drs.cli.build_topology", must_not_replan)
    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
    )
    assert result.aborted is True


def test_run_auto_group_stops_when_the_group_vanishes_after_replanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edge case (every storage in the group removed from config
    between plans), but a real one: `build_topology()`'s fresh result may
    simply no longer contain a group by this name."""
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))

    monkeypatch.setattr(
        "proxmox_storage_drs.cli._apply_payback_gate",
        lambda *a, **k: ExecutionResult((_replan_needed_outcome(move),), True, "no longer matches"),
    )
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.build_topology", lambda *a, **k: Topology(groups=(), warnings=())
    )

    result, _budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        None,
    )
    assert [o.status for o in result.outcomes] == ["replan_needed"]
    assert result.stopped_early is True
    assert result.stop_reason is not None
    assert "no longer exists" in result.stop_reason


def test_run_auto_group_decrements_the_shared_migrations_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    resolved = _resolved_config(tmp_path)
    group = _one_disk_group()
    move = _one_move(group)
    group_plan = _make_group_plan(group, resolved, (move,))
    monkeypatch.setattr(
        "proxmox_storage_drs.cli._apply_payback_gate",
        lambda *a, **k: ExecutionResult((_moved_outcome(move),), False, None),
    )
    _result, budget = cli._run_auto_group(
        "fake-client",  # type: ignore[arg-type]
        resolved,
        "fake-prom",  # type: ignore[arg-type]
        cli._InflightStateBox(empty_state()),
        group,
        group_plan,
        3,
    )
    assert budget == 2


def test_apply_auto_mode_shares_max_migrations_per_run_across_groups(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`execution.max_migrations_per_run` is a per-*invocation* cap
    (`IMPLEMENTATION_PLAN.md` section 9.1: "auto must... honour
    max_migrations_per_run"), shared across every group `apply` visits in
    one run, not reset per group -- this exercises `_handle_apply()`'s
    own threading of the budget from group to group, end to end through
    `cli.main()`, distinct from `_run_auto_group()`'s already-unit-tested
    arithmetic for a single group."""
    from proxmox_storage_drs.execute import ExecutionResult, MoveOutcome

    balanced = _balanced_apply_topology()
    two_groups = Topology(
        groups=(
            balanced.groups[0],
            Group(
                name="fc-tier2",
                storages=balanced.groups[0].storages,
                disks=balanced.groups[0].disks,
            ),
        ),
        warnings=(),
    )
    _patch_plan_deps(monkeypatch, two_groups, _balanced_apply_group_load())

    calls: list[tuple[str, object]] = []

    def fake_execute_plan(
        client: object,
        group: Group,
        schedule_result: object,
        migration: object,
        execution: object,
        mode: object,
        exclude: object,
        confirm: object = None,
        clock: object = None,
        deadline: object = None,
        move_costs_by_key: object = None,
        max_migrations: object = None,
        on_inflight_started: object = None,
        on_inflight_finished: object = None,
    ) -> ExecutionResult:
        calls.append((group.name, max_migrations))
        move = schedule_result.order[0]  # type: ignore[attr-defined]
        return ExecutionResult(
            (
                MoveOutcome(
                    move.disk_key,
                    move.from_storage,
                    move.to_storage,
                    "moved",
                    "ok",
                    upid="UPID:test",
                ),
            ),
            False,
            None,
        )

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fake_execute_plan)
    path = write_config(
        tmp_path,
        state={"path": str(tmp_path / "state.json")},
        execution={"max_migrations_per_run": 1},
    )
    assert cli.main(["-c", str(path), "--mode", "auto", "apply"]) == 0
    assert [name for name, _budget in calls] == ["fc-tier1", "fc-tier2"]
    assert calls[0][1] == 1  # the full budget, for the first group
    assert calls[1][1] == 0  # already spent by the first group's one move


# --------------------------------------------------------- solver backend dispatch


def _resolved_config(tmp_path: Path, **overrides: object) -> ResolvedConfig:
    from proxmox_storage_drs.config import load_config

    path = write_config(tmp_path, **overrides)
    return load_config(str(path), env={})


def _one_disk_group() -> Group:
    storages = tuple(
        Storage(
            id=sid,
            capability_weight=1.0,
            reserve_factor=2.0,
            capacity_bytes=8 * (1 << 40),
            used_bytes=0,
            foreign_used_bytes=0,
            saferemove=False,
            saferemove_throughput_bytes_per_sec=None,
            free_space_soft_bytes=0,
            free_space_hard_bytes=0,
            storage_type="dir",
            allowed_formats=frozenset({"raw", "qcow2"}),
        )
        for sid in ("san-a", "san-b")
    )
    disks = (
        Disk(
            key="101:scsi0",
            vmid=101,
            device="scsi0",
            vm_name="a",
            node="pve01",
            size_bytes=1 * (1 << 40),
            current_storage="san-a",
            format="raw",
            pinned_reason=None,
        ),
    )
    return Group(name="fc-tier1", storages=storages, disks=disks)


def _fake_breakdown(
    group: Group, loads: dict[str, float], resolved: ResolvedConfig
) -> ObjectiveBreakdown:
    from proxmox_storage_drs.heuristic import (
        evaluate_assignment,
        group_average_fill,
        group_average_utilization,
        seed_assignment,
    )

    u_star = group_average_utilization(group, loads)
    b_bar = group_average_fill(group)
    return evaluate_assignment(
        group, seed_assignment(group), loads, resolved.config.objective, u_star, b_bar
    )


def test_solve_group_uses_the_milp_result_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.optimize import OptimizeResult

    resolved = _resolved_config(tmp_path, solver={"backend": "cbc"})
    group = _one_disk_group()
    loads = {"101:scsi0": 1.0}
    breakdown = _fake_breakdown(group, loads, resolved)
    fake_result = OptimizeResult(
        assignment={"101:scsi0": "san-b"},
        breakdown=breakdown,
        initial_breakdown=breakdown,
        backend="cbc",
        status="feasible",
        reserve_proven=True,
    )
    calls: list[str] = []

    def fake_solve(
        group: object,
        load_by_key: object,
        objective: object,
        backend: str,
        time_limit_seconds: object,
        mip_gap: object,
        cooldown_storages: object = frozenset(),
        probing: bool = False,
        tiny_disk_bytes: object = 0,
    ) -> object:
        calls.append(backend)
        return fake_result

    def fail_heuristic(*args: object, **kwargs: object) -> None:
        raise AssertionError("must not fall back to the heuristic when cbc succeeds")

    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.solve", fake_solve)
    monkeypatch.setattr("proxmox_storage_drs.cli.run_heuristic", fail_heuristic)

    outcome = cli._solve_group(group, loads, resolved, frozenset())

    assert calls == ["cbc"]
    assert outcome.backend == "cbc"
    assert (outcome.status, outcome.reserve_proven) == ("feasible", True)
    assert outcome.assignment == {"101:scsi0": "san-b"}


def test_solve_group_auto_selects_the_heuristic_without_pulp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No pulp: `auto` chooses the heuristic. That is backend selection, so
    the default `solver.fallback: none` does not stop the run."""
    resolved = _resolved_config(tmp_path)  # solver.backend defaults to "auto"
    assert resolved.config.solver.fallback == "none"
    group = _one_disk_group()
    loads = {"101:scsi0": 1.0}
    calls: list[str] = []

    def fake_solve(*args: object, **kwargs: object) -> None:
        calls.append(args[3])  # type: ignore[arg-type]
        return None

    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.solve", fake_solve)
    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.cbc_available", lambda: False)

    outcome = cli._solve_group(group, loads, resolved, frozenset())

    assert calls == ["cbc"]
    assert outcome.backend == "heuristic"
    assert outcome.status is None
    assert outcome.assignment == {"101:scsi0": "san-a"}  # nothing improves a lone disk's spread


def test_solve_group_never_calls_optimize_when_backend_is_heuristic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = _resolved_config(tmp_path, solver={"backend": "heuristic"})
    group = _one_disk_group()

    def fail_solve(*args: object, **kwargs: object) -> None:
        raise AssertionError("solver.backend=heuristic must never call optimize.solve")

    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.solve", fail_solve)

    outcome = cli._solve_group(group, {"101:scsi0": 1.0}, resolved, frozenset())
    assert outcome.backend == "heuristic"


@pytest.mark.parametrize("backend", ["auto", "cbc"])
def test_solve_group_warns_when_cbc_fails_and_fallback_is_heuristic(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    import logging

    resolved = _resolved_config(tmp_path, solver={"backend": backend, "fallback": "heuristic"})
    group = _one_disk_group()
    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.solve", lambda *a, **k: None)
    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.cbc_available", lambda: True)

    with caplog.at_level(logging.WARNING):
        outcome = cli._solve_group(group, {"101:scsi0": 1.0}, resolved, frozenset())

    assert outcome.backend == "heuristic"
    assert any("falling back to the heuristic" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    ("backend", "pulp_present"), [("auto", True), ("cbc", True), ("cbc", False)]
)
def test_solve_group_fails_when_cbc_fails_under_the_default_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, pulp_present: bool
) -> None:
    """`solver.fallback: none` (the default): a CBC that was selected or
    named and produced no plan stops the run -- the heuristic never runs."""
    from proxmox_storage_drs.exceptions import SolverError

    resolved = _resolved_config(tmp_path, solver={"backend": backend})
    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.solve", lambda *a, **k: None)
    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.cbc_available", lambda: pulp_present)

    def fail_heuristic(*args: object, **kwargs: object) -> None:
        raise AssertionError("solver.fallback=none must never run the heuristic")

    monkeypatch.setattr("proxmox_storage_drs.cli.run_heuristic", fail_heuristic)
    with pytest.raises(SolverError, match="solver.fallback: heuristic"):
        cli._solve_group(_one_disk_group(), {"101:scsi0": 1.0}, resolved, frozenset())


def test_plan_human_output_shows_the_solver_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    # Pinned explicitly, not left at the default `auto`: CI's own
    # apt-installed toolchain and the Debian package build both install
    # coinor-cbc/python3-pulp deliberately (to exercise `optimize.py` for
    # real), so "auto" would pick cbc there instead of falling back to
    # heuristic -- this test is about the human report's own solver line,
    # not about backend dispatch.
    path = write_config(tmp_path, solver={"backend": "heuristic"})
    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert "solver: heuristic" in out


def test_plan_exits_1_when_cbc_produces_no_plan_and_fallback_is_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.solve", lambda *a, **k: None)
    path = write_config(tmp_path, solver={"backend": "cbc"})
    assert cli.main(["-c", str(path), "plan"]) == 1
    captured = capsys.readouterr()
    assert "CBC produced no plan" in captured.err
    assert "solver: heuristic" not in captured.out


def test_plan_json_output_includes_the_solver_backend_and_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _repairable_sample_topology(), _sample_group_load())
    # See test_plan_human_output_shows_the_solver_line's own comment on
    # why this is pinned rather than left at `auto`.
    path = write_config(tmp_path, solver={"backend": "heuristic"})
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    payload = json.loads(capsys.readouterr().out)
    group_payload = payload["groups"][0]
    assert group_payload["solver_backend"] == "heuristic"
    assert group_payload["solver_status"] is None


# ------------------------------------------------ collect-testdata / --replay


def test_pre_config_usage_error_collect_testdata_with_mode_confirm() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["--mode", "confirm", "collect-testdata"])
    assert cli._pre_config_usage_error(args) is not None


def test_pre_config_usage_error_replay_apply() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["--replay", "/nonexistent", "apply"])
    assert cli._pre_config_usage_error(args) is not None


def test_pre_config_usage_error_replay_collect_testdata() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["--replay", "/nonexistent", "collect-testdata"])
    assert cli._pre_config_usage_error(args) is not None


def test_pre_config_usage_error_none_for_ordinary_commands() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["plan"])
    assert cli._pre_config_usage_error(args) is None


def test_main_collect_testdata_with_mode_confirm_exits_2() -> None:
    assert cli.main(["--mode", "confirm", "collect-testdata"]) == 2


def test_main_replay_apply_exits_2_before_touching_the_config() -> None:
    # The path does not exist -- if this reached config loading it would
    # fail with exit 1 (ConfigError), not 2, so exit 2 here proves the
    # usage-error check ran first.
    assert cli.main(["--replay", "/nonexistent-bundle", "apply"]) == 2


def test_main_replay_collect_testdata_exits_2() -> None:
    assert cli.main(["--replay", "/nonexistent-bundle", "collect-testdata"]) == 2


def test_replay_config_path_defaults_to_the_bundle_config_yaml() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["--replay", "/some/bundle", "plan"])
    path, require_connection = cli._replay_config_path(args)
    assert path == "/some/bundle/config.yaml"
    assert require_connection is False


def test_replay_config_path_dash_c_overrides_it() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["--replay", "/some/bundle", "-c", "/other/drs.yaml", "plan"])
    path, require_connection = cli._replay_config_path(args)
    assert path == "/other/drs.yaml"
    assert require_connection is False


def test_replay_config_path_without_replay_is_unchanged() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["-c", "/etc/pve/drs.yaml", "plan"])
    path, require_connection = cli._replay_config_path(args)
    assert path == "/etc/pve/drs.yaml"
    assert require_connection is True


def test_pve_client_for_returns_replay_client_when_replay_is_set(tmp_path: Path) -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["--replay", str(tmp_path), "plan"])
    path = write_config(tmp_path)
    resolved = load_config(str(path))
    client = cli._pve_client_for(resolved, args)
    assert isinstance(client, replay.ReplayPveClient)


def test_metrics_client_for_returns_replay_client_when_replay_is_set(tmp_path: Path) -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["--replay", str(tmp_path), "plan"])
    path = write_config(tmp_path)
    resolved = load_config(str(path))
    client = cli._metrics_client_for(resolved, args)
    assert isinstance(client, replay.ReplayPrometheusClient)


def test_pve_client_for_returns_a_real_client_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_pve_client", lambda *a, **k: FAKE_CLIENT)
    parser = cli.build_parser()
    args = parser.parse_args(["plan"])
    path = write_config(tmp_path)
    resolved = load_config(str(path))
    client = cli._pve_client_for(resolved, args)
    assert not isinstance(client, replay.ReplayPveClient)


def test_state_path_for_replay_points_inside_the_bundle(tmp_path: Path) -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["--replay", str(tmp_path), "plan"])
    path = write_config(tmp_path)
    resolved = load_config(str(path))
    assert cli._state_path_for(resolved, args) == str(tmp_path / "state.json")


def test_state_path_for_without_replay_is_the_configured_path(tmp_path: Path) -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["plan"])
    path = write_config(tmp_path, state={"path": str(tmp_path / "st.json")})
    resolved = load_config(str(path))
    assert cli._state_path_for(resolved, args) == str(tmp_path / "st.json")


def _write_real_bundle(tmp_path: Path) -> Path:
    """A real, on-disk diagnostic bundle -- built the same way
    test_collect.py does, against the same fakes -- so the --replay tests
    below exercise a genuine capture -> write -> replay round trip rather
    than a hand-built fixture that might not match what collect.py
    actually produces."""
    from proxmox_storage_drs import collect
    from tests.unit.test_collect import capture

    bundle = capture(tmp_path)
    out = tmp_path / "bundle"
    collect.write_bundle_dir(out, bundle)
    return out


def test_main_replay_verify_metrics_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    bundle_dir = _write_real_bundle(tmp_path)

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("--replay must never construct a real requests.Session")

    monkeypatch.setattr(requests, "Session", boom)

    exit_code = cli.main(["--replay", str(bundle_dir), "--json", "verify-metrics"])
    assert exit_code in (0, 1)  # a real report, not a crash -- findings may include warnings
    payload = json.loads(capsys.readouterr().out)
    assert "findings" in payload


def test_main_replay_show_load_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    bundle_dir = _write_real_bundle(tmp_path)

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("--replay must never construct a real requests.Session")

    monkeypatch.setattr(requests, "Session", boom)

    exit_code = cli.main(["--replay", str(bundle_dir), "--json", "show-load"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["groups"]


def test_main_replay_mode_confirm_is_refused_after_config_load(tmp_path: Path) -> None:
    bundle_dir = _write_real_bundle(tmp_path)
    assert cli.main(["--replay", str(bundle_dir), "--mode", "confirm", "show-load"]) == 2


def test_main_replay_mode_auto_refusal_precedes_the_run_announcement(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """X-10: `--replay ... --mode auto <cmd>` used to log `run_started` and
    an escalating `mode_override` WARNING *before* refusing to start the
    run it had just announced (verified live in REVIEW.md section 29) --
    backwards. The refusal must come first, with nothing logged at all."""
    bundle_dir = _write_real_bundle(tmp_path)
    with caplog.at_level(logging.DEBUG):
        exit_code = cli.main(["--replay", str(bundle_dir), "--mode", "auto", "plan"])
    assert exit_code == 2
    assert caplog.records == []  # neither run_started nor mode_override fired
    assert "refusing effective mode 'auto'" in capsys.readouterr().err


def test_main_replay_apply_refused_even_with_a_real_bundle(tmp_path: Path) -> None:
    bundle_dir = _write_real_bundle(tmp_path)
    assert cli.main(["--replay", str(bundle_dir), "apply"]) == 2


def test_handle_collect_testdata_estimate_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    topology = _sample_topology()
    monkeypatch.setattr(cli, "build_topology", _fake_build_topology(topology))
    monkeypatch.setattr(cli, "build_pve_client", lambda *a, **k: FAKE_CLIENT)
    path = write_config(tmp_path, support={"salt_path": str(tmp_path / "salt")})
    assert cli.main(["-c", str(path), "--json", "collect-testdata", "--estimate"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["disk_count"] == len(topology.groups[0].disks)
    assert "sample_points" in payload


def test_handle_collect_testdata_estimate_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    topology = _sample_topology()
    monkeypatch.setattr(cli, "build_topology", _fake_build_topology(topology))
    monkeypatch.setattr(cli, "build_pve_client", lambda *a, **k: FAKE_CLIENT)
    path = write_config(tmp_path, support={"salt_path": str(tmp_path / "salt")})
    assert cli.main(["-c", str(path), "collect-testdata", "--estimate"]) == 0
    out = capsys.readouterr().out
    assert "groups:" in out
    assert "estimated series sample points" in out


def test_handle_collect_testdata_estimate_with_rate_window(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_topology", _fake_build_topology(_sample_topology()))
    monkeypatch.setattr(cli, "build_pve_client", lambda *a, **k: FAKE_CLIENT)
    path = write_config(tmp_path, support={"salt_path": str(tmp_path / "salt")})
    argv = ["-c", str(path), "--json", "collect-testdata", "--estimate"]
    assert cli.main(argv + ["--step", "30m", "--rate-window", "30m"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rate_window_seconds"] == 1800.0
    assert payload["query_step_seconds"] == 900.0


def test_handle_collect_testdata_rejects_a_too_small_rate_window(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_topology", _fake_build_topology(_sample_topology()))
    monkeypatch.setattr(cli, "build_pve_client", lambda *a, **k: FAKE_CLIENT)
    path = write_config(tmp_path, support={"salt_path": str(tmp_path / "salt")})
    argv = ["-c", str(path), "collect-testdata", "--estimate", "--rate-window", "10s"]
    assert cli.main(argv) != 0
    assert "rate-window" in capsys.readouterr().err


def test_handle_collect_testdata_actual_capture_does_not_repeat_the_topology_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X-05: cli.py used to build one bare topology (for the estimate
    check) and then unconditionally call `collect.capture_bundle()`, which
    builds a *second*, recorded one -- doubling every PVE read call (every
    VM config, every content listing, every status call) on an actual
    capture, contradicting section 16.2's "one planning run's worth of API
    calls, not a multiple of it". After the fix, the non---estimate path
    never calls `cli.build_topology` at all; only `capture_bundle()`'s own
    topology pass runs (exercised, and its call count pinned, separately
    in test_collect.py)."""
    topology_calls = 0

    def counting_build_topology(*_a: object, **_k: object) -> Topology:
        nonlocal topology_calls
        topology_calls += 1
        return _sample_topology()

    monkeypatch.setattr(cli, "build_topology", counting_build_topology)
    monkeypatch.setattr(cli, "build_pve_client", lambda *a, **k: FAKE_CLIENT)

    fake_bundle = collect.Bundle(
        manifest={
            "counts": {"groups": 0, "storages": 0, "vms": 0, "disks": 0},
            "calls": [],
        },
        config_yaml={},
        findings={},
        pve_files={},
        prometheus_files={},
        salt_fingerprint="deadbeef",
        ok=True,
    )
    monkeypatch.setattr(collect, "capture_bundle", lambda *a, **k: fake_bundle)
    monkeypatch.setattr(collect, "write_bundle_dir", lambda *a, **k: None)
    monkeypatch.setattr(collect, "write_tarball", lambda *a, **k: None)

    path = write_config(tmp_path, support={"salt_path": str(tmp_path / "salt")})
    exit_code = cli.main(["-c", str(path), "--json", "collect-testdata"])
    assert exit_code == 0
    assert topology_calls == 0  # the redundant cli.py-side pass is gone


# --------------------------------------------------------- logging policy (2.3)

CORPUS_BUNDLE = Path(__file__).resolve().parents[2] / "tests" / "corpus" / "bzed-dev-cluster-24h"


def test_a_clean_read_only_run_is_silent(capsys: pytest.CaptureFixture[str]) -> None:
    """Section 2.3's headline property, and the defect that prompted it: a
    run in which nothing went wrong prints its report and nothing else.
    Replayed from the committed corpus bundle so it needs no cluster."""
    assert cli.main(["--replay", str(CORPUS_BUNDLE), "plan"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.strip()


def test_quiet_changes_nothing_about_the_report(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--replay", str(CORPUS_BUNDLE), "plan"]) == 0
    default_report = capsys.readouterr().out
    assert cli.main(["--replay", str(CORPUS_BUNDLE), "--quiet", "plan"]) == 0
    assert capsys.readouterr().out == default_report


def test_v_logs_the_decision_trail(capsys: pytest.CaptureFixture[str]) -> None:
    """Section 2.1's requirement, which was unimplemented: every gate
    decision with its computed value *and* the threshold it was compared
    against, plus the load it was computed from.

    This bundle's real data trips the section 12 capacity gate (its data
    is concentrated enough to bypass drift/imbalance, per that gate's own
    "bypasses the drift and imbalance gates" rule) -- so it is
    ``capacity_fraction``, not ``imbalance_fraction``, that is populated
    here; both gates' thresholds must still be logged either way."""
    assert cli.main(["--replay", str(CORPUS_BUNDLE), "-v", "--log-format", "json", "plan"]) == 0
    records = [
        json.loads(ln, parse_constant=_strict_json_constant)
        for ln in capsys.readouterr().err.splitlines()
        if ln.startswith("{")
    ]
    by_event = {r["event"]: r for r in records}
    assert {"run_started", "load_digest", "gate_decision", "run_summary"} <= set(by_event)
    gate = by_event["gate_decision"]
    assert gate["capacity_fraction"] is not None
    assert gate["imbalance_threshold"] is not None  # the threshold, not only the verdict
    assert gate["capacity_spread_threshold"] is not None
    assert by_event["load_digest"]["disks"] > 0


def test_log_format_auto_emits_text_even_when_stderr_is_not_a_tty(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """JSON is opt-in: under journald (a non-TTY) the default is text."""
    assert cli.main(["--replay", str(CORPUS_BUNDLE), "-v", "plan"]) == 0
    err = capsys.readouterr().err
    assert "run started: plan" in err
    assert not err.lstrip().startswith("{")
    assert cli.main(["--replay", str(CORPUS_BUNDLE), "-v", "--log-format", "auto", "plan"]) == 0
    assert not capsys.readouterr().err.lstrip().startswith("{")


def test_log_format_text_emits_no_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--replay", str(CORPUS_BUNDLE), "-v", "--log-format", "text", "plan"]) == 0
    err = capsys.readouterr().err
    assert err
    assert not err.lstrip().startswith("{")
    assert "run started: plan" in err


def _strict_json_constant(constant: str) -> object:
    """What Go's `encoding/json`, serde_json and Loki do with a bare
    ``Infinity``/``NaN`` literal: refuse it. Python accepts them by default,
    which is exactly why an earlier version of the test below passed while
    the tool emitted JSON no other parser could read."""
    raise ValueError(f"invalid JSON literal: {constant}")


def test_json_report_on_stdout_stays_parseable_at_every_verbosity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two properties at once: no combination of level and format may put a
    log line on stdout, and what lands there is JSON a *strict* parser
    accepts -- section 7's payback ratio is `+inf` whenever a plan has no
    moves to pay for, which is every run whose gate acts and whose solver
    then decides to move nothing."""
    for extra_args in ([], ["-v"], ["-vv"], ["--quiet"], ["--log-format", "text"]):
        assert cli.main(["--replay", str(CORPUS_BUNDLE), *extra_args, "--json", "plan"]) == 0
        payload = json.loads(capsys.readouterr().out, parse_constant=_strict_json_constant)
        assert "groups" in payload


def test_a_failing_run_reports_its_failure_exactly_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Section 2.3: in text format the log record *is* the human line, so
    the separate `pve-storage-drs: ...` print is dropped rather than
    reporting one failure twice on one stream."""

    from proxmox_storage_drs.exceptions import DrsError

    def boom(*_a: object, **_k: object) -> None:
        raise DrsError("prometheus is unreachable")

    monkeypatch.setattr(cli, "build_pve_client", lambda *a, **k: FAKE_CLIENT)
    monkeypatch.setattr(cli, "build_topology", boom)
    path = write_config(tmp_path)

    assert cli.main(["-c", str(path), "--log-format", "text", "plan"]) == 1
    text_err = capsys.readouterr().err
    assert text_err.count("prometheus is unreachable") == 1

    assert cli.main(["-c", str(path), "--log-format", "json", "plan"]) == 1
    json_err = capsys.readouterr().err
    # JSON callers still get the plain line; the record is for the journal.
    assert json_err.count("prometheus is unreachable") == 2
    assert any(
        json.loads(ln)["event"] == "command_failed"
        for ln in json_err.splitlines()
        if ln.startswith("{")
    )


def _stub_execute_plan(monkeypatch: pytest.MonkeyPatch, status: str = "moved") -> None:
    """`execute_plan()` replaced by one that reports every scheduled move as
    `status`, so an `auto` run reaches its own reporting and logging without
    `execute.py` calling into the "fake-client" sentinel."""
    from proxmox_storage_drs.execute import ExecutionResult, MoveOutcome

    def fake_execute_plan(*args: object, **kwargs: object) -> ExecutionResult:
        schedule_result = args[2]
        return ExecutionResult(
            tuple(
                MoveOutcome(m.disk_key, m.from_storage, m.to_storage, status, "ok", upid="UPID:t")
                for m in schedule_result.order  # type: ignore[attr-defined]
            ),
            False,
            None,
        )

    monkeypatch.setattr("proxmox_storage_drs.cli.execute_plan", fake_execute_plan)


def test_apply_dry_run_keeps_the_ordinary_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`dry-run` changes nothing, so it has nothing to audit and stays as
    quiet as every other read-only command (section 2.3)."""
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 0
    assert capsys.readouterr().err == ""


def test_apply_auto_logs_its_audit_trail_without_being_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The requirement section 2.1 always stated and nothing implemented:
    "in auto mode this log is the only record a human will see". No `-v`
    here -- an audit trail an operator has to remember to switch on is not
    an audit trail, so `auto` raises its own floor (section 2.3)."""
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    _stub_execute_plan(monkeypatch)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--log-format", "json", "--mode", "auto", "apply"]) == 0
    records = [json.loads(ln) for ln in capsys.readouterr().err.splitlines() if ln.startswith("{")]
    events = {r["event"] for r in records}
    assert {"run_started", "load_digest", "gate_decision", "run_summary"} <= events
    summary = next(r for r in records if r["event"] == "run_summary")
    assert summary["mode"] == "auto"
    assert "moves_issued" in summary and "bytes_moved" in summary


def test_quiet_discards_even_an_auto_runs_audit_trail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented cost of --quiet under a timer: the operator may
    insist on silence, and gets it."""
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    _stub_execute_plan(monkeypatch)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    argv = ["-c", str(path), "--quiet", "--mode", "auto", "apply"]
    assert cli.main(argv) == 0
    assert capsys.readouterr().err == ""


def test_solve_group_tells_optimize_whether_it_is_probing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only `_solve_group()` knows whether a backend was named by the
    operator or reached by `auto`'s cascade, so it is what has to tell
    `optimize.solve()` -- which decides whether a missing optional solver is
    a warning or a DEBUG statement of fact (section 2.3)."""
    group = _one_disk_group()
    loads = {"101:scsi0": 1.0}
    seen: list[bool] = []

    def fake_solve(*args: object, **kwargs: object) -> None:
        seen.append(bool(kwargs["probing"]))
        return None

    # The real heuristic runs afterwards, exactly as in
    # `test_solve_group_auto_cascades_cbc_then_heuristic`: a
    # lone disk has nothing to improve, so it returns quickly.
    monkeypatch.setattr("proxmox_storage_drs.cli.optimize.solve", fake_solve)

    for backend, expected in (("auto", True), ("cbc", False)):
        seen.clear()
        resolved = _resolved_config(tmp_path, solver={"backend": backend, "fallback": "heuristic"})
        cli._solve_group(group, loads, resolved, frozenset())
        assert seen, f"optimize.solve() was never called for backend {backend!r}"
        assert all(probing is expected for probing in seen), backend


# ------------------------------------------- monitoring status file (section 2.4)

CHECK_STATUSFILE = "/usr/lib/nagios/plugins/check_statusfile"


def _check_statusfile(path: Path) -> tuple[int, str] | None:
    """Run the real ``check_statusfile`` plugin on ``path`` when it is
    installed (monitoring-plugins-contrib); ``None`` when it is not."""
    import os
    import subprocess

    if not os.access(CHECK_STATUSFILE, os.X_OK):
        return None
    done = subprocess.run(
        [CHECK_STATUSFILE, str(path)], capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout


def _monitored_config(tmp_path: Path, **overrides: object) -> tuple[Path, Path]:
    status = tmp_path / "out" / "drs.status"
    path = write_config(
        tmp_path,
        state={"path": str(tmp_path / "state.json")},
        monitoring={"status_file": str(status)},
        **overrides,
    )
    return path, status


def test_apply_dry_run_leaves_an_ok_status_file_the_plugin_accepts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    path, status = _monitored_config(tmp_path)
    assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 0
    text = status.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "OK"
    assert "dry-run" in text.splitlines()[1]
    plugin = _check_statusfile(status)
    if plugin is not None:
        assert plugin[0] == 0
        assert plugin[1].splitlines()[0].startswith("apply (dry-run) completed")


def test_apply_writes_no_status_file_unless_one_is_configured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["drs.yaml", "state.json"]


def test_a_metrics_error_leaves_a_critical_status_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.exceptions import MetricsError

    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())

    def refuse(*_a: object, **_k: object) -> None:
        raise MetricsError("connection refused")

    monkeypatch.setattr("proxmox_storage_drs.cli.compute_group_load", refuse)
    path, status = _monitored_config(tmp_path)
    assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 1
    lines = status.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "CRITICAL"
    assert "load model unavailable: connection refused" in lines[1]
    plugin = _check_statusfile(status)
    if plugin is not None:
        assert plugin[0] == 2


def test_a_failed_move_leaves_a_critical_status_file_naming_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    monkeypatch.setattr(
        "proxmox_storage_drs.cli.execute_plan",
        lambda *a, **k: ExecutionResult(
            (
                MoveOutcome(
                    "101:scsi0",
                    "san-a",
                    "san-b",
                    "failed",
                    "mirror error",
                    upid="UPID:x",
                    orphaned_volumes=("san-b:vm-101-disk-0",),
                ),
            ),
            True,
            "101:scsi0 failed: mirror error",
        ),
    )
    path, status = _monitored_config(tmp_path)
    assert cli.main(["-c", str(path), "--mode", "confirm", "apply"]) == 1
    text = status.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "CRITICAL"
    assert "a(101):scsi0 san-a -> san-b failed: mirror error" in text.splitlines()[1]
    assert "moves_failed=1" in text
    # the orphan is reported (never deleted) as a warning line
    assert "san-b:vm-101-disk-0" in text and "NOT deleted" in text


def test_bailing_out_after_too_many_replans_is_a_warning_not_a_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.execute import ExecutionResult

    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    monkeypatch.setattr(
        "proxmox_storage_drs.cli._run_auto_group",
        lambda *a, **k: (
            ExecutionResult(
                (),
                True,
                "execution.max_replans_per_run (3) exceeded (last mismatch: VM 101 moved)",
                replans_exhausted=True,
                replans=3,
            ),
            None,
        ),
    )
    path, status = _monitored_config(tmp_path)
    assert cli.main(["-c", str(path), "--mode", "auto", "apply"]) == 0
    text = status.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "WARNING"
    assert "max_replans_per_run (3) exceeded" in text.splitlines()[1]
    assert "replans=3" in text
    plugin = _check_statusfile(status)
    if plugin is not None:
        assert plugin[0] == 1


def test_a_group_still_short_of_its_reserve_after_the_plan_is_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_sample_topology()`'s san-a violates its reserve and cannot be repaired
    (`test_plan_reports_a_deadlock_when_even_the_best_target_still_violates`),
    so a quiet dry-run over it still leaves the shortfall for a human."""
    _patch_plan_deps(monkeypatch, _sample_topology(), _sample_group_load())
    path, status = _monitored_config(tmp_path)
    assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 0
    text = status.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "WARNING"
    assert "short of its snapshot reserve / free-space requirement" in text


def test_another_instance_holding_the_lock_leaves_the_status_file_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.state import acquire_lock, release_lock

    path, status = _monitored_config(tmp_path)
    status.parent.mkdir()
    status.write_text("OK\nthe last real run | x=1\n", encoding="utf-8")
    handle = acquire_lock(str(tmp_path / "state.json"))
    assert handle is not None
    try:
        assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 0
    finally:
        release_lock(handle)
    assert status.read_text(encoding="utf-8") == "OK\nthe last real run | x=1\n"


def test_plan_never_writes_the_status_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the scheduled command reports: an operator running `plan` by hand
    must not overwrite the timer's last result."""
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    path, status = _monitored_config(tmp_path)
    assert cli.main(["-c", str(path), "plan"]) == 0
    assert not status.exists()


def test_a_status_file_that_cannot_be_written_does_not_change_the_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    path = write_config(
        tmp_path,
        state={"path": str(tmp_path / "state.json")},
        monitoring={"status_file": str(blocker / "drs.status")},
    )
    assert cli.main(["-c", str(path), "--mode", "dry-run", "apply"]) == 0
    assert "could not write status file" in capsys.readouterr().err


def test_a_crash_leaves_a_critical_status_file_and_still_raises(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bug must not leave the previous run's OK in place."""

    def crash(*_a: object, **_k: object) -> int:
        raise RuntimeError("a bug")

    monkeypatch.setitem(cli._COMMAND_HANDLERS, "apply", crash)
    path, status = _monitored_config(tmp_path)
    with pytest.raises(RuntimeError, match="a bug"):
        cli.main(["-c", str(path), "--mode", "dry-run", "apply"])
    text = status.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "CRITICAL"
    assert "unexpected RuntimeError: a bug" in text


def test_replay_never_writes_the_status_file(tmp_path: Path) -> None:
    resolved = _resolved_config(tmp_path, monitoring={"status_file": str(tmp_path / "s")})
    args = argparse.Namespace(command="apply", replay="/some/bundle")
    cli._publish_status_file(resolved, args, "dry-run", 0, 0.0)
    assert not (tmp_path / "s").exists()


# ------------------------------------------- "ACT" followed by an empty plan


def _no_move_schedule(deadlocked: tuple[str, ...] = ()) -> Any:
    from proxmox_storage_drs.schedule import ScheduleResult

    return ScheduleResult(order=(), deadlocked=deadlocked, final_assignment={})


def _gate(**fields: Any) -> Any:
    from proxmox_storage_drs.gates import GateDecision

    base: dict[str, Any] = {
        "act": True,
        "reason": "r",
        "reserve_override": False,
        "drift_fraction": None,
        "imbalance_fraction": None,
        "capacity_fraction": None,
    }
    base.update(fields)
    return GateDecision(**base)


def _outcome(backend: str, status: str | None) -> cli._SolveOutcome:
    group = _one_disk_group()
    from proxmox_storage_drs.config import ObjectiveConfig
    from proxmox_storage_drs.heuristic import evaluate_assignment, seed_assignment

    breakdown = evaluate_assignment(group, seed_assignment(group), {}, ObjectiveConfig(), 0.0, 0.0)
    return cli._SolveOutcome(
        assignment={}, initial_breakdown=breakdown, backend=backend, status=status
    )


def test_a_capacity_gated_empty_plan_names_the_two_weights_that_decided_it() -> None:
    """A replayed dev-cluster bundle: capacity spread 112 %, I/O balanced,
    the gate says ACT and CBC proves doing nothing optimal -- at the default
    delta_capacity_spread 0.5 no fix pays for its moves. The output used to
    stop after the solver line."""
    from proxmox_storage_drs.config import ObjectiveConfig

    lines = cli._render_plan_no_moves_lines(
        _gate(capacity_fraction=1.122),
        _no_move_schedule(),
        None,
        ObjectiveConfig(delta_capacity_spread=0.5, beta_move_count=0.25),
        _outcome("cbc", "optimal"),
    )
    assert lines[0].startswith("  no moves made: keeping the current placement scores best")
    assert "objective.delta_capacity_spread" in lines[1]
    # X* = 0.2 beta / (2 delta - gamma) = 0.05 / (1.0 - 0.05) TiB, about 54 GiB
    assert "X* = 54 GiB" in lines[1]
    assert "gates.capacity_spread_threshold" in lines[1]


def test_a_capacity_gated_empty_plan_says_when_no_disk_can_pay() -> None:
    """At 2 * delta <= gamma the data-spread term cannot pay for a move of any size, so
    the line says that instead of printing an unbounded X*."""
    from proxmox_storage_drs.config import ObjectiveConfig

    lines = cli._render_plan_no_moves_lines(
        _gate(capacity_fraction=1.122),
        _no_move_schedule(),
        None,
        ObjectiveConfig(delta_capacity_spread=0.02, gamma_move_bytes_per_tib=0.05),
        _outcome("cbc", "optimal"),
    )
    assert "no disk of any size can pay" in lines[1]
    assert "X* =" not in lines[1]


def test_an_imbalance_gated_empty_plan_gets_only_the_general_line() -> None:
    """The local cluster bundle under minmax: one disk carries 80 % of the
    group's load, so no placement improves the hottest storage -- a
    structural hotspot, not a data-spread weight."""
    lines = cli._render_plan_no_moves_lines(
        _gate(imbalance_fraction=2.4, capacity_fraction=0.09),
        _no_move_schedule(),
        None,
        None,
        _outcome("cbc", "optimal"),
    )
    assert len(lines) == 1 and "no moves made" in lines[0]


def test_the_heuristic_never_claims_its_empty_plan_is_best() -> None:
    lines = cli._render_plan_no_moves_lines(
        _gate(imbalance_fraction=0.5), _no_move_schedule(), None, None, _outcome("heuristic", None)
    )
    assert "not proven: CBC did not solve" in lines[0]
    assert "scores best" not in lines[0]


def test_a_time_limited_cbc_solve_never_claims_its_empty_plan_is_best() -> None:
    lines = cli._render_plan_no_moves_lines(
        _gate(imbalance_fraction=0.5), _no_move_schedule(), None, None, _outcome("cbc", "feasible")
    )
    assert "CBC found nothing better" in lines[0]
    assert "not proven: CBC stopped at its time limit" in lines[0]
    assert "scores best" not in lines[0]


def test_no_moves_line_stays_silent_when_something_else_already_explains_it() -> None:
    from proxmox_storage_drs.gates import GateDecision

    cbc = _outcome("cbc", "optimal")
    deadlocked = _no_move_schedule(deadlocked=("101:scsi0",))
    assert cli._render_plan_no_moves_lines(_gate(), deadlocked, None, None, cbc) == []
    unfixable = cli._UnfixableShortfall(
        by_storage={"san-a": 1 << 20}, proven=True, backend="cbc", pinned_blockers=()
    )
    assert cli._render_plan_no_moves_lines(_gate(), _no_move_schedule(), unfixable, None, cbc) == []
    idle = GateDecision(
        act=False,
        reason="idle",
        reserve_override=False,
        drift_fraction=None,
        imbalance_fraction=None,
    )
    assert cli._render_plan_no_moves_lines(idle, _no_move_schedule(), None, None, cbc) == []


def test_plan_output_explains_an_empty_plan_and_explain_does_not_repeat_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end on the all-pinned sample, with 64 TiB storages so its
    reserve breach is gone and a zero imbalance threshold so the gate still
    acts: nothing but "the objective prefers staying" explains the empty plan,
    and `explain` must not print its own block and this line both."""
    topology = _all_pinned_sample_topology()
    group = topology.groups[0]
    roomy = tuple(dataclasses.replace(s, capacity_bytes=64 * (1 << 40)) for s in group.storages)
    topology = Topology(
        groups=(dataclasses.replace(group, storages=roomy),), warnings=topology.warnings
    )
    _patch_plan_deps(monkeypatch, topology, _sample_group_load())
    path = write_config(tmp_path, gates={"imbalance_threshold": 0.0})
    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert "→ ACT" in out
    assert out.count("no moves made") == 1

    assert cli.main(["-c", str(path), "explain"]) == 0
    assert capsys.readouterr().out.count("no moves made") == 1


# ------------------------------------------------ split: lines (section 9.5, 5.3.3)


def _breakdown_with_split(
    peak_tib: float, excess_tib: float, cap_tib: float = 2.0
) -> ObjectiveBreakdown:
    tib = 1 << 40
    return ObjectiveBreakdown(
        imbalance_term=0.0,
        move_count_term=0.0,
        bytes_moved_term=0.0,
        fragmentation_term=0.0,
        capacity_spread_term=0.0,
        reserve_penalty_term=0.0,
        spread_e={},
        utilization={},
        fill_fraction={},
        fill_deviation={},
        reserve_statuses={},
        moved_disk_keys=frozenset(),
        split_excess_bytes={701: round(excess_tib * tib)},
        split_caps_bytes={701: round(cap_tib * tib)},
        split_peak_bytes={701: round(peak_tib * tib)},
    )


def test_vm_splits_lists_a_vm_the_plan_changes_and_one_still_above_its_cap() -> None:
    before = _breakdown_with_split(10.0, 8.0)
    after = _breakdown_with_split(4.0, 2.0)
    (split,) = cli._vm_splits(before, after)
    assert split.vmid == 701
    assert split.as_dict() == {
        "vmid": 701,
        "cap_bytes": 2 * (1 << 40),
        "peak_footprint_bytes_before": 10 * (1 << 40),
        "peak_footprint_bytes_after": 4 * (1 << 40),
        "excess_bytes_before": 8 * (1 << 40),
        "excess_bytes_after": 2 * (1 << 40),
    }
    # Unchanged but still above the cap: listed too, "whether or not anything moved".
    assert cli._vm_splits(after, after)
    # At or below the cap before and after: nothing to say.
    at_cap = _breakdown_with_split(2.0, 0.0)
    assert cli._vm_splits(at_cap, at_cap) == []


def test_split_line_never_claims_a_proven_best_split() -> None:
    splits = cli._vm_splits(_breakdown_with_split(10.0, 8.0), _breakdown_with_split(4.0, 2.0))
    (proven,) = cli._render_split_lines(splits, 3, solver_settled=True)
    assert proven == (
        "  split: VM 701 largest footprint 10.00 TiB → 4.00 TiB "
        "(cap 2.00 TiB, excess 8.00 TiB → 2.00 TiB — "
        "the solver found no better split across 3 storages)"
    )
    (unproven,) = cli._render_split_lines(splits, 3, solver_settled=False)
    assert unproven.endswith("— still above the cap)")
    # Reaching the cap needs no qualifier at all.
    done = cli._vm_splits(_breakdown_with_split(10.0, 8.0), _breakdown_with_split(2.0, 0.0))
    (line,) = cli._render_split_lines(done, 5, solver_settled=True)
    assert line.endswith("excess 8.00 TiB → 0 B)")


def test_the_explain_objective_terms_sum_to_the_printed_total() -> None:
    """REVIEW.md AO-01: the split term is the seventh, so the printed terms must add up."""
    breakdown = dataclasses.replace(
        _breakdown_with_split(6.0, 4.0),
        imbalance_term=0.5,
        move_count_term=0.25,
        split_excess_term=4.0,
        reserve_penalty_term=0.125,
    )
    line = cli._render_objective_breakdown_line(breakdown)
    assert "split 4 + reserve 0.125 = 4.88" in line
    as_json = cli._objective_breakdown_json(breakdown)
    terms = [v for k, v in as_json.items() if k != "total"]
    assert len(terms) == 7
    assert sum(terms) == pytest.approx(as_json["total"])


# ------------------------------------------------- snapshot pins (section 3.7 point 3)


def _snapshot_pinned_fixture() -> tuple[Topology, GroupLoad]:
    """`_balanced_apply_topology()` plus VM 103 (two disks, snapshots) and VM 104 (one disk, an
    unreferenced companion volume) and VM 105 (pinned by a lock: not a snapshot pin)."""
    from dataclasses import replace

    topology = _balanced_apply_topology()
    group = topology.groups[0]
    base = group.disks[0]

    def pinned(vmid: int, device: str, size_tib: int, reason: str) -> Disk:
        return replace(
            base,
            key=f"{vmid}:{device}",
            vmid=vmid,
            device=device,
            vm_name=f"vm{vmid}",
            size_bytes=size_tib * (1 << 40),
            pinned_reason=reason,
        )

    extra = (
        pinned(103, "scsi0", 1, "snapshots present (2)"),
        pinned(103, "scsi1", 2, "snapshots present (2)"),
        pinned(
            104,
            "scsi0",
            1,
            "unreferenced companion volume san-a:vm-104-disk-1 (snapshot chain or orphan)",
        ),
        pinned(105, "scsi0", 1, "locked: backup"),
    )
    load = _balanced_apply_group_load()
    group_load = replace(
        load,
        disks=load.disks
        + tuple(DiskLoad(disk_key=d.key, load=0.5, flagged_reason=None) for d in extra),
    )
    new_group = replace(group, disks=group.disks + extra)
    return replace(topology, groups=(new_group,)), group_load


def _warn_records(err: str, event: str) -> list[dict[str, Any]]:
    records = [json.loads(ln) for ln in err.splitlines() if ln.startswith("{")]
    return [r for r in records if r["event"] == event]


def test_plan_warns_about_each_snapshot_pinned_vm_and_the_group_total(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    topology, group_load = _snapshot_pinned_fixture()
    _patch_plan_deps(monkeypatch, topology, group_load)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})

    assert cli.main(["-c", str(path), "--log-format", "json", "plan"]) == 0

    err = capsys.readouterr().err
    per_vm = _warn_records(err, "snapshot_pinned")
    assert [r["vmid"] for r in per_vm] == [103, 104]  # the locked VM 105 is not reported
    assert all(r["level"] == "WARNING" for r in per_vm)
    vm103, vm104 = per_vm
    assert vm103["pinned_bytes"] == 3 * (1 << 40)
    assert vm103["pinned_load"] == 1.0
    assert vm103["disks"] == ["103:scsi0", "103:scsi1"]
    assert vm103["reason"] == "snapshots present (2)"
    assert "unreferenced companion volume san-a:vm-104-disk-1" in vm104["reason"]
    (total,) = _warn_records(err, "snapshot_pinned_total")
    assert total["level"] == "WARNING"
    assert (total["vms"], total["disks"]) == (2, 3)
    assert total["pinned_bytes"] == 4 * (1 << 40)
    assert total["pinned_load"] == 1.5


def test_apply_warns_about_snapshot_pinned_vms_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    topology, group_load = _snapshot_pinned_fixture()
    _patch_plan_deps(monkeypatch, topology, group_load)
    _stub_execute_plan(monkeypatch)
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})

    assert cli.main(["-c", str(path), "--log-format", "json", "--mode", "auto", "apply"]) == 0

    err = capsys.readouterr().err
    assert len(_warn_records(err, "snapshot_pinned")) == 2
    assert len(_warn_records(err, "snapshot_pinned_total")) == 1


def test_a_group_without_snapshot_pins_logs_no_snapshot_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _balanced_apply_topology(), _balanced_apply_group_load())
    path = write_config(tmp_path, state={"path": str(tmp_path / "state.json")})
    assert cli.main(["-c", str(path), "--log-format", "json", "plan"]) == 0
    assert capsys.readouterr().err == ""


def test_snapshot_pin_warning_survives_a_load_failure_with_null_load(
    caplog: pytest.LogCaptureFixture,
) -> None:
    topology, _ = _snapshot_pinned_fixture()
    with caplog.at_level("WARNING", logger="proxmox_storage_drs.cli"):
        cli._log_snapshot_pins(topology.groups[0], None)
    totals = [r for r in caplog.records if getattr(r, "event", "") == "snapshot_pinned_total"]
    assert len(totals) == 1
    assert totals[0].pinned_load is None  # type: ignore[attr-defined]
    assert totals[0].pinned_bytes == 4 * (1 << 40)  # type: ignore[attr-defined]


# ------------------------------------------- a shortfall no plan can clear (section 7.3)

_TIB = 1 << 40


def _unfixable_storage(storage_id: str, *, saferemove: bool = False) -> Storage:
    return Storage(
        id=storage_id,
        capability_weight=1.0,
        reserve_factor=2.25,
        capacity_bytes=20 * _TIB,
        used_bytes=0,
        foreign_used_bytes=0,
        saferemove=saferemove,
        saferemove_throughput_bytes_per_sec=None,
        free_space_soft_bytes=0,
        free_space_hard_bytes=0,
        storage_type="dir",
        allowed_formats=frozenset({"raw", "qcow2"}),
    )


def _unfixable_disk(key: str, size_tib: float, storage: str) -> Disk:
    vmid, device = key.split(":")
    return Disk(
        key=key,
        vmid=int(vmid),
        device=device,
        vm_name=f"vm{vmid}",
        node="pve01",
        size_bytes=round(size_tib * _TIB),
        current_storage=storage,
        format="raw",
        pinned_reason=None,
    )


def _unfixable_group_load(loads: dict[str, float], storage_loads: dict[str, float]) -> GroupLoad:
    return GroupLoad(
        group_name="fc-tier1",
        idle=False,
        average_utilization=sum(storage_loads.values()) / len(storage_loads),
        disks=tuple(DiskLoad(disk_key=k, load=v, flagged_reason=None) for k, v in loads.items()),
        storages=tuple(
            StorageLoad(storage_id=sid, load=v, utilization=v) for sid, v in storage_loads.items()
        ),
    )


def _bundle_c4_like_topology() -> Topology:
    """Two 20 TiB storages, reserve factor 2.25. VM 17891 holds a 6.84 TiB disk that needs
    6.84 + 2.25 * 6.84 = 22.23 TiB on one storage: it fits nowhere, so its storage is short for
    ever. A 0.2 TiB disk of the same VM can move, which trims the shortfall but clears nothing."""
    disks = (
        _unfixable_disk("17891:scsi1", 6.84, "san-a"),
        _unfixable_disk("17891:scsi0", 0.2, "san-a"),
        _unfixable_disk("5:scsi0", 1.0, "san-b"),
    )
    group = Group(
        name="fc-tier1",
        storages=(_unfixable_storage("san-a"), _unfixable_storage("san-b")),
        disks=disks,
    )
    return Topology(groups=(group,), warnings=())


_BALANCED_LOAD = _unfixable_group_load(
    {"17891:scsi1": 0.5, "17891:scsi0": 0.0, "5:scsi0": 0.5}, {"san-a": 0.5, "san-b": 0.5}
)
_NO_CAPACITY_GATE = {"gates": {"capacity_spread_threshold": None}}


def test_plan_does_not_move_disks_for_a_shortfall_no_plan_can_clear(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_plan_deps(monkeypatch, _bundle_c4_like_topology(), _BALANCED_LOAD)
    path = write_config(tmp_path, **_NO_CAPACITY_GATE)
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    group_payload = json.loads(capsys.readouterr().out)["groups"][0]
    gate = group_payload["gate"]
    assert gate["act"] is False
    assert gate["reserve_override"] is False
    assert gate["unfixable_reserve_storages"] == ["san-a"]
    assert "this run's plan clears none of it" in gate["reason"]
    assert "17891:scsi1" in gate["reason"]
    assert group_payload["moves"] == []

    assert cli.main(["-c", str(path), "plan"]) == 0
    out = capsys.readouterr().out
    assert "Group fc-tier1 → NO ACTION: reserve short on san-a" in out


def test_plan_still_repairs_a_shortfall_it_can_clear(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    topology = _repairable_sample_topology()
    group = topology.groups[0]
    no_wipe = tuple(
        dataclasses.replace(s, saferemove=False, saferemove_throughput_bytes_per_sec=None)
        for s in group.storages
    )
    topology = Topology(
        groups=(dataclasses.replace(group, storages=no_wipe),), warnings=topology.warnings
    )
    _patch_plan_deps(monkeypatch, topology, _sample_group_load())
    path = write_config(tmp_path, objective={"delta_capacity_spread": 0.0})
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    group_payload = json.loads(capsys.readouterr().out)["groups"][0]
    assert group_payload["gate"]["reserve_override"] is True
    assert group_payload["gate"]["unfixable_reserve_storages"] == []
    assert group_payload["payback"]["repair_exempt"] is True
    assert group_payload["moves"]


def test_plan_clearing_one_storage_stays_exempt_while_another_is_unfixable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """san-a is short and one move clears it; san-b holds a disk that fits nowhere."""
    disks = (
        _unfixable_disk("10:scsi0", 4.0, "san-a"),
        _unfixable_disk("10:scsi1", 4.0, "san-a"),
        _unfixable_disk("20:scsi0", 6.84, "san-b"),
        _unfixable_disk("30:scsi0", 0.5, "san-c"),
    )
    group = Group(
        name="fc-tier1",
        storages=tuple(_unfixable_storage(sid) for sid in ("san-a", "san-b", "san-c")),
        disks=disks,
    )
    load = _unfixable_group_load(
        {"10:scsi0": 0.5, "10:scsi1": 0.5, "20:scsi0": 0.5, "30:scsi0": 0.0},
        {"san-a": 1.0, "san-b": 0.5, "san-c": 0.0},
    )
    _patch_plan_deps(monkeypatch, Topology(groups=(group,), warnings=()), load)
    path = write_config(tmp_path, **_NO_CAPACITY_GATE)
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    group_payload = json.loads(capsys.readouterr().out)["groups"][0]
    assert group_payload["gate"]["act"] is True
    assert group_payload["gate"]["reserve_override"] is True
    assert group_payload["payback"]["repair_exempt"] is True
    assert group_payload["moves"]
    nowhere = group_payload["unfixable_shortfall"]["disks_fitting_nowhere"]
    assert [d["disk_key"] for d in nowhere] == ["20:scsi0"]


def test_unfixable_shortfall_with_imbalance_is_judged_by_payback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    imbalanced = _unfixable_group_load(
        {"17891:scsi1": 5.0, "17891:scsi0": 0.0, "5:scsi0": 0.1}, {"san-a": 5.0, "san-b": 0.1}
    )
    _patch_plan_deps(monkeypatch, _bundle_c4_like_topology(), imbalanced)
    path = write_config(tmp_path, **_NO_CAPACITY_GATE)
    assert cli.main(["-c", str(path), "--json", "plan"]) == 0
    group_payload = json.loads(capsys.readouterr().out)["groups"][0]
    assert group_payload["gate"]["act"] is True
    assert group_payload["gate"]["reserve_override"] is False
    assert group_payload["gate"]["unfixable_reserve_storages"] == ["san-a"]
    assert group_payload["payback"]["repair_exempt"] is False


def test_status_shortfall_still_reported_when_not_moving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from proxmox_storage_drs.reserve import total_shortfall_bytes

    topology = _bundle_c4_like_topology()
    group = topology.groups[0]
    _patch_plan_deps(monkeypatch, topology, _BALANCED_LOAD)
    resolved = _resolved_config(tmp_path, **_NO_CAPACITY_GATE)
    group_plan = cli._plan_group(
        group,
        resolved,
        None,  # type: ignore[arg-type]
        {},
        empty_state(),
        datetime(2026, 12, 5, tzinfo=timezone.utc),
    )
    assert group_plan.decision is not None and group_plan.decision.act is False
    expected = total_shortfall_bytes(group.storages, group.disks)
    assert expected > 0
    assert group_plan.shortfall_bytes == expected
