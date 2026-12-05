# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Config loading, resolution order and section 11.1 semantic validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from proxmox_storage_drs import config
from proxmox_storage_drs.exceptions import ConfigError

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_CONFIG = REPO_ROOT / "config" / "drs.example.yaml"


def minimal_config_dict() -> dict[str, Any]:
    """The smallest config that passes structural + semantic validation."""
    return {
        "schema_version": 1,
        "proxmox": {"host": "pve01.example.com", "auth": {"username": "drs@pve"}},
        "prometheus": {"url": "http://localhost:9090"},
        "groups": [
            {
                "name": "fc-tier1",
                "storages": [{"id": "san-a"}, {"id": "san-b"}],
            }
        ],
    }


def write_config(tmp_path: Path, data: dict[str, Any], name: str = "drs.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


# --------------------------------------------------------------- resolution


def test_resolve_config_path_prefers_cli_argument() -> None:
    path, explicit = config.resolve_config_path(
        "/tmp/x.yaml", env={config.ENV_CONFIG_VAR: "/tmp/y.yaml"}
    )
    assert path == "/tmp/x.yaml"
    assert explicit is True


def test_resolve_config_path_falls_back_to_env() -> None:
    path, explicit = config.resolve_config_path(None, env={config.ENV_CONFIG_VAR: "/tmp/y.yaml"})
    assert path == "/tmp/y.yaml"
    assert explicit is True


def test_resolve_config_path_default_is_not_explicit() -> None:
    path, explicit = config.resolve_config_path(None, env={})
    assert path == config.DEFAULT_CONFIG_PATH
    assert explicit is False


def test_missing_explicit_config_is_a_hard_failure(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.yaml"
    with pytest.raises(ConfigError):
        config.load_config(str(missing), env={})


def test_missing_default_config_points_at_the_example(tmp_path: Path) -> None:
    # No --config and no env var: DEFAULT_CONFIG_PATH is used, which does not
    # exist on this machine. The error must not fall back silently -- it must
    # still fail, and it must point the operator somewhere useful.
    with pytest.raises(ConfigError, match="drs.example.yaml"):
        config.load_config(None, env={})


# ------------------------------------------------------------------ loading


@pytest.mark.skipif(
    not EXAMPLE_CONFIG.is_file(),
    reason="config/ sits outside the installed package; absent under dh_auto_test's pybuild "
    "isolation (.agents/packaging.md), present in a full checkout",
)
def test_loads_the_shipped_example_config() -> None:
    resolved = config.load_config(str(EXAMPLE_CONFIG), env={})
    assert resolved.path == str(EXAMPLE_CONFIG)
    assert len(resolved.sha256) == 64
    group_names = [g.name for g in resolved.config.groups]
    assert group_names == ["fc-tier1", "fc-tier2"]


def test_sha256_is_of_the_actual_bytes_read(tmp_path: Path) -> None:
    import hashlib

    path = write_config(tmp_path, minimal_config_dict())
    resolved = config.load_config(str(path), env={})
    assert resolved.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


def test_defaults_are_applied(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config_dict())
    resolved = config.load_config(str(path), env={})
    cfg = resolved.config
    assert cfg.window.lookback_seconds == 86400.0
    assert cfg.metrics.pvestatd_push_interval_seconds == 10.0  # pvestatd's own default
    assert cfg.forecast.holt_winters.trend == "none"
    assert cfg.gates.drift_threshold == 0.10
    assert cfg.execution.mode == "dry-run"
    assert cfg.groups[0].storages[0].capability_weight == 1.0


def test_duration_and_size_strings_are_parsed(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["window"] = {"lookback": "12h"}
    data["migration"] = {"bwlimit_bytes_per_sec": "100MiB"}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.window.lookback_seconds == 12 * 3600
    assert resolved.config.migration.bwlimit_bytes_per_sec == 100 * (1 << 20)


def test_locks_task_retry_defaults(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config_dict())
    resolved = config.load_config(str(path), env={})
    locks = resolved.config.execution.locks
    assert locks.task_retry_limit == 2
    assert locks.task_retry_backoff_seconds == 15.0


def test_locks_task_retry_backoff_duration_string_is_parsed(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["execution"] = {"locks": {"task_retry_limit": 5, "task_retry_backoff": "1m"}}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    locks = resolved.config.execution.locks
    assert locks.task_retry_limit == 5
    assert locks.task_retry_backoff_seconds == 60.0


def test_locks_task_retry_limit_below_zero_is_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["execution"] = {"locks": {"task_retry_limit": -1}}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError):
        config.load_config(str(path), env={})


def test_not_a_mapping_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "drs.yaml"
    path.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        config.load_config(str(path), env={})


def test_unparseable_yaml_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "drs.yaml"
    path.write_text("proxmox: [unterminated\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        config.load_config(str(path), env={})


# --------------------------------------------------------- secrets from env


def test_password_env_var_fills_in_null_password(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["proxmox"]["auth"]["password"] = None
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={config.ENV_PASSWORD_VAR: "s3cret"})
    assert resolved.config.proxmox.auth.password == "s3cret"


def test_password_in_file_is_not_overridden_by_env(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["proxmox"]["auth"]["password"] = "in-the-file"
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={config.ENV_PASSWORD_VAR: "from-env"})
    assert resolved.config.proxmox.auth.password == "in-the-file"


def test_token_secret_env_var(tmp_path: Path) -> None:
    data = minimal_config_dict()
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={config.ENV_TOKEN_SECRET_VAR: "tok"})
    assert resolved.config.proxmox.auth.token_secret == "tok"


def test_token_secret_in_file_is_not_overridden_by_env(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["proxmox"]["auth"]["token_secret"] = "in-the-file"
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={config.ENV_TOKEN_SECRET_VAR: "from-env"})
    assert resolved.config.proxmox.auth.token_secret == "in-the-file"


# ------------------------------------------------------------ jsonschema


def test_schema_rejects_unknown_top_level_key(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["not_a_real_key"] = True
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError):
        config.load_config(str(path), env={})


def test_schema_rejects_single_storage_group(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["groups"][0]["storages"] = [{"id": "san-a"}]
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError):
        config.load_config(str(path), env={})


def test_schema_rejects_bad_execution_mode(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["execution"] = {"mode": "yolo"}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError):
        config.load_config(str(path), env={})


# --------------------------------------------------------- semantic rules


def test_unsupported_schema_version_major(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["schema_version"] = 2
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="schema_version"):
        config.load_config(str(path), env={})


def test_storage_in_two_groups_is_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["groups"].append({"name": "other", "storages": [{"id": "san-a"}, {"id": "san-c"}]})
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="san-a"):
        config.load_config(str(path), env={})


def test_duplicate_storage_within_one_group_is_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["groups"][0]["storages"].append({"id": "san-a"})
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="more than once"):
        config.load_config(str(path), env={})


# ------------------------------------------------------ section 11.4 patterns


def test_is_storage_pattern() -> None:
    assert config.is_storage_pattern("/san-.*/") is True
    assert config.is_storage_pattern("//") is True  # empty pattern text, still a pattern
    assert config.is_storage_pattern("san-a") is False
    assert config.is_storage_pattern("/san-a") is False  # only one delimiter
    assert config.is_storage_pattern("/") is False  # too short to have two delimiters


def test_storage_pattern_text() -> None:
    assert config.storage_pattern_text("/san-.*/") == "san-.*"
    assert config.storage_pattern_text("//") == ""


def test_a_single_pattern_entry_is_not_rejected_for_group_size(tmp_path: Path) -> None:
    # config.py cannot know how many storages "/san-.*/" will match without
    # the cluster's inventory (section 11.4) -- that check is deferred to
    # topology.py, so a lone pattern entry must load cleanly here.
    data = minimal_config_dict()
    data["groups"][0]["storages"] = [{"id": "/san-.*/"}]
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.groups[0].storages[0].id == "/san-.*/"


def test_a_single_literal_storage_is_still_rejected_immediately(tmp_path: Path) -> None:
    # No pattern in the group -- the post-expansion count is already known
    # here, with no cluster access needed (section 11.4).
    data = minimal_config_dict()
    data["groups"][0]["storages"] = [{"id": "san-a"}]
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="at least 2"):
        config.load_config(str(path), env={})


def test_malformed_storage_pattern_is_rejected_at_load_time(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["groups"][0]["storages"] = [{"id": "/san-[/"}, {"id": "san-b"}]
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="does not compile as a regular expression"):
        config.load_config(str(path), env={})


def test_seasonal_naive_is_rejected_by_the_schema(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["forecast"] = {"model": "seasonal_naive"}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="seasonal_naive"):
        config.load_config(str(path), env={})


def test_duplicate_labels_are_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["metrics"] = {"labels": {"vmid": "same", "device": "same", "node": "nodename"}}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="pairwise distinct"):
        config.load_config(str(path), env={})


def test_cluster_label_key_is_rejected_by_schema(tmp_path: Path) -> None:
    """There is no ``metrics.labels.cluster`` any more -- an earlier
    revision's assumption that this project's deployments carry a
    cluster-naming tag "as standard practice" was simply wrong, so the key
    was removed. A config that still sets it fails schema validation
    (``additionalProperties: false``) rather than being silently ignored."""
    data = minimal_config_dict()
    data["metrics"] = {"labels": {"cluster": "site"}}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError):
        config.load_config(str(path), env={})


def test_assume_thick_provisioning_false_is_refused_not_ignored(tmp_path: Path) -> None:
    """Over-provisioning is never modelled: the key is kept only so a config
    that spells it out still loads, and ``false`` names a mode that does not
    exist -- refused loudly, naming the setting, rather than silently doing
    nothing."""
    data = minimal_config_dict()
    data["migration"] = {"assume_thick_provisioning": False}
    with pytest.raises(ConfigError, match="assume_thick_provisioning: false is not supported"):
        config.load_config(str(write_config(tmp_path, data)), env={})


def test_exclude_stopped_false_is_refused_not_ignored(tmp_path: Path) -> None:
    """A stopped VM's disks are never moved (Veeam breaks when a replicated VM's
    volumes move); ``false`` would promise a mode that does not exist."""
    data = minimal_config_dict()
    data["exclude"] = {"stopped": False}
    with pytest.raises(ConfigError, match="exclude.stopped: false is not supported"):
        config.load_config(str(write_config(tmp_path, data)), env={})


def test_exclude_stopped_true_or_absent_loads(tmp_path: Path) -> None:
    data = minimal_config_dict()
    absent = config.load_config(str(write_config(tmp_path, data)), env={})
    data["exclude"] = {"stopped": True}
    explicit = config.load_config(str(write_config(tmp_path, data, "b.yaml")), env={})
    assert absent.config.exclude.stopped is True
    assert explicit.config.exclude.stopped is True


def test_assume_thick_provisioning_true_or_absent_loads(tmp_path: Path) -> None:
    data = minimal_config_dict()
    absent = config.load_config(str(write_config(tmp_path, data)), env={})
    data["migration"] = {"assume_thick_provisioning": True}
    explicit = config.load_config(str(write_config(tmp_path, data, "b.yaml")), env={})
    assert absent.config.migration.assume_thick_provisioning is True
    assert explicit.config.migration.assume_thick_provisioning is True


def test_rate_window_too_short_is_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["metrics"] = {"rate_window": "1m", "pvestatd_push_interval": "60s"}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="rate_window"):
        config.load_config(str(path), env={})


def test_lookback_shorter_than_holt_winters_requirement_is_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["forecast"] = {"model": "holt_winters"}
    # default lookback (24h) is well below the 48h holt_winters needs at the
    # default seasonal_periods=288 and a 5m step.
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="holt_winters"):
        config.load_config(str(path), env={})


def test_lookback_long_enough_for_holt_winters_is_accepted(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["window"] = {"lookback": "48h"}
    data["forecast"] = {"model": "holt_winters"}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.forecast.model == "holt_winters"


def test_time_window_start_equals_end_is_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["execution"] = {"time_windows": [{"days": ["mon"], "start": "22:00", "end": "22:00"}]}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="start == end"):
        config.load_config(str(path), env={})


@pytest.mark.parametrize(
    "section, key, value",
    [
        ("migration", "saturation_ceiling", 0.85),
        ("window", "upper_quantile", 0.99),
        ("forecast", "seasonal_lookback_days", 7),
    ],
)
def test_removed_config_keys_are_rejected(
    tmp_path: Path, section: str, key: str, value: object
) -> None:
    data = minimal_config_dict()
    data[section] = {**data.get(section, {}), key: value}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match=key):
        config.load_config(str(path), env={})


def test_removed_storage_and_holt_winters_keys_are_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["groups"][0]["storages"] = [
        {"id": "san-a", "saturation_load": 64},
        {"id": "san-b"},
    ]
    with pytest.raises(ConfigError, match="saturation_load"):
        config.load_config(str(write_config(tmp_path, data)), env={})
    data = minimal_config_dict()
    data["window"] = {"lookback": "48h"}
    data["forecast"] = {"model": "holt_winters", "holt_winters": {"residual_z": 2.0}}
    with pytest.raises(ConfigError, match="residual_z"):
        config.load_config(str(write_config(tmp_path, data)), env={})


def test_payback_horizon_default_is_365d(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config_dict())
    resolved = config.load_config(str(path), env={})
    assert resolved.config.migration.payback_horizon_seconds == pytest.approx(31_536_000.0)


def test_payback_horizon_below_30d_is_a_warning_not_an_error(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["migration"] = {"payback_horizon": "7d"}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert any("payback_horizon" in w for w in resolved.warnings)


def test_payback_horizon_at_30d_silences_the_warning(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["migration"] = {"payback_horizon": "30d"}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert not any("payback_horizon" in w for w in resolved.warnings)


def test_delta_capacity_spread_default_is_half_of_alpha_spread(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config_dict())
    resolved = config.load_config(str(path), env={})
    assert resolved.config.objective.delta_capacity_spread == pytest.approx(0.5)
    assert resolved.config.objective.alpha_spread == pytest.approx(1.0)
    assert not any("delta_capacity_spread" in w for w in resolved.warnings)


def test_delta_capacity_spread_above_alpha_spread_no_longer_warns(tmp_path: Path) -> None:
    """delta is per TiB and alpha per in-flight request: comparing them was comparing unlike
    units, so the old warning at delta > alpha is gone (section 11.1)."""
    data = minimal_config_dict()
    data["objective"] = {"alpha_spread": 1.0, "delta_capacity_spread": 1.5}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert not any("delta_capacity_spread" in w for w in resolved.warnings)


def test_delta_capacity_spread_that_can_never_pay_is_a_warning(tmp_path: Path) -> None:
    """0 < 2 * delta <= gamma: the term is on but no disk of any size can pay (section 11.1)."""
    data = minimal_config_dict()
    data["objective"] = {"gamma_move_bytes_per_tib": 0.05, "delta_capacity_spread": 0.025}
    resolved = config.load_config(str(write_config(tmp_path, data)), env={})
    assert any("delta_capacity_spread" in w and "never pay" in w for w in resolved.warnings)
    data["objective"]["delta_capacity_spread"] = 0.0
    resolved = config.load_config(str(write_config(tmp_path, data)), env={})
    assert not any("delta_capacity_spread" in w for w in resolved.warnings)


def test_delta_capacity_spread_negative_is_a_structural_error(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["objective"] = {"delta_capacity_spread": -0.1}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="delta_capacity_spread"):
        config.load_config(str(path), env={})


def test_tiny_disk_bytes_default_is_64mib(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config_dict())
    resolved = config.load_config(str(path), env={})
    assert resolved.config.migration.tiny_disk_bytes == 67_108_864


def test_tiny_disk_bytes_accepts_a_size_string(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["migration"] = {"tiny_disk_bytes": "128MiB"}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.migration.tiny_disk_bytes == 128 * 1024 * 1024


def test_tiny_disk_bytes_zero_is_legal(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["migration"] = {"tiny_disk_bytes": 0}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.migration.tiny_disk_bytes == 0


def test_tiny_disk_bytes_negative_is_a_structural_error(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["migration"] = {"tiny_disk_bytes": -1}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="tiny_disk_bytes"):
        config.load_config(str(path), env={})


def test_capacity_spread_threshold_default_is_quarter(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config_dict())
    resolved = config.load_config(str(path), env={})
    assert resolved.config.gates.capacity_spread_threshold == pytest.approx(0.25)


def test_capacity_spread_threshold_null_disables_the_gate(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["gates"] = {"capacity_spread_threshold": None}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.gates.capacity_spread_threshold is None


def test_capacity_spread_threshold_zero_is_a_structural_error(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["gates"] = {"capacity_spread_threshold": 0}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="capacity_spread_threshold"):
        config.load_config(str(path), env={})


# --------------------------------------------------------------- free_space


def test_free_space_defaults_to_an_absolute_zero_soft_and_a_null_hard(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config_dict())
    resolved = config.load_config(str(path), env={})
    assert resolved.config.free_space.soft == config.FreeSpaceValue(absolute_bytes=0)
    assert resolved.config.free_space.hard is None


def test_free_space_soft_accepts_an_absolute_byte_count(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["free_space"] = {"soft": 1073741824}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.free_space.soft == config.FreeSpaceValue(absolute_bytes=1073741824)


def test_free_space_soft_accepts_a_byte_unit_string(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["free_space"] = {"soft": "10GiB"}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.free_space.soft == config.FreeSpaceValue(absolute_bytes=10 * (1 << 30))


def test_free_space_soft_accepts_a_percentage(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["free_space"] = {"soft": "10%"}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.free_space.soft == config.FreeSpaceValue(percent=10.0)


def test_free_space_hard_null_stays_none(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["free_space"] = {"soft": "5%", "hard": None}
    path = write_config(tmp_path, data)
    resolved = config.load_config(str(path), env={})
    assert resolved.config.free_space.hard is None


def test_free_space_soft_percentage_of_100_is_rejected(tmp_path: Path) -> None:
    """Section 5.3.1's grammar: ``0 <= N < 100`` -- rejected at parse time,
    not left to the ``soft_s < C_s`` semantic check once the cluster is
    known (config.py's own docstring on ``_parse_free_space_value``)."""
    data = minimal_config_dict()
    data["free_space"] = {"soft": "100%"}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="free_space.soft"):
        config.load_config(str(path), env={})


def test_free_space_soft_percentage_above_100_is_rejected(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["free_space"] = {"soft": "150%"}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="free_space.soft"):
        config.load_config(str(path), env={})


def test_min_free_bytes_is_rejected_in_favour_of_free_space(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["snapshot_reserve"] = {"min_free_bytes": "1GiB"}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="min_free_bytes"):
        config.load_config(str(path), env={})


def test_multiple_errors_are_all_reported(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["schema_version"] = 2
    data["migration"] = {"assume_thick_provisioning": False}
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError) as excinfo:
        config.load_config(str(path), env={})
    message = str(excinfo.value)
    assert "schema_version" in message
    assert "assume_thick_provisioning" in message


# ------------------------------------------------ large-VM split (section 5.3.3)


def test_split_defaults_are_two_tib_and_mu_one(tmp_path: Path) -> None:
    resolved = config.load_config(str(write_config(tmp_path, minimal_config_dict())), env={})
    assert resolved.config.snapshot_reserve.split_vm_footprint_bytes == 2 * (1 << 40)
    assert resolved.config.objective.mu_vm_split_per_tib == pytest.approx(1.0)
    assert not any("mu_vm_split" in w for w in resolved.warnings)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("500GiB", 500 * (1 << 30)), (1_000_000, 1_000_000), (None, None)],
)
def test_split_vm_footprint_accepts_bytes_units_and_null(
    tmp_path: Path, value: object, expected: int | None
) -> None:
    data = minimal_config_dict()
    data["snapshot_reserve"] = {"split_vm_footprint": value}
    resolved = config.load_config(str(write_config(tmp_path, data)), env={})
    assert resolved.config.snapshot_reserve.split_vm_footprint_bytes == expected


def test_split_vm_footprint_zero_is_an_error(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["snapshot_reserve"] = {"split_vm_footprint": 0}
    with pytest.raises(ConfigError, match="split_vm_footprint"):
        config.load_config(str(write_config(tmp_path, data)), env={})


def test_split_vm_footprint_garbage_is_an_error(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["snapshot_reserve"] = {"split_vm_footprint": "lots"}
    with pytest.raises(ConfigError):
        config.load_config(str(write_config(tmp_path, data)), env={})


def test_mu_negative_is_a_structural_error(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["objective"] = {"mu_vm_split_per_tib": -1}
    with pytest.raises(ConfigError, match="mu_vm_split_per_tib"):
        config.load_config(str(write_config(tmp_path, data)), env={})


def test_mu_below_kappa_warns_only_while_the_rule_is_on(tmp_path: Path) -> None:
    data = minimal_config_dict()
    data["objective"] = {"mu_vm_split_per_tib": 0.1, "kappa_vm_affinity": 0.5}
    resolved = config.load_config(str(write_config(tmp_path, data)), env={})
    assert any("mu_vm_split_per_tib" in w for w in resolved.warnings)

    data["snapshot_reserve"] = {"split_vm_footprint": None}
    resolved = config.load_config(str(write_config(tmp_path, data)), env={})
    assert not any("mu_vm_split_per_tib" in w for w in resolved.warnings)

    data = minimal_config_dict()
    data["objective"] = {"mu_vm_split_per_tib": 0}
    resolved = config.load_config(str(write_config(tmp_path, data)), env={})
    assert not any("mu_vm_split_per_tib" in w for w in resolved.warnings)


def test_exclude_skip_vms_with_snapshots_false_is_refused_not_ignored(tmp_path: Path) -> None:
    """PVE rejects moving a VM with snapshots; ``false`` promises a mode that
    does not exist (issue #5)."""
    data = minimal_config_dict()
    data["exclude"] = {"skip_vms_with_snapshots": False}
    with pytest.raises(
        ConfigError, match="exclude.skip_vms_with_snapshots: false is not supported"
    ):
        config.load_config(str(write_config(tmp_path, data)), env={})


def test_exclude_skip_vms_with_snapshots_true_or_absent_loads(tmp_path: Path) -> None:
    data = minimal_config_dict()
    absent = config.load_config(str(write_config(tmp_path, data)), env={})
    data["exclude"] = {"skip_vms_with_snapshots": True}
    explicit = config.load_config(str(write_config(tmp_path, data, "b.yaml")), env={})
    assert absent.config.exclude.skip_vms_with_snapshots is True
    assert explicit.config.exclude.skip_vms_with_snapshots is True


def test_duplicate_group_name_is_refused(tmp_path: Path) -> None:
    """A later group of the same name would replace the earlier one (issue #3)."""
    data = minimal_config_dict()
    first = data["groups"][0]
    data["groups"] = [first, {**first, "name": first["name"]}]
    with pytest.raises(ConfigError, match=f"duplicate group name '{first['name']}'"):
        config.load_config(str(write_config(tmp_path, data)), env={})


def test_with_rate_window_replaces_only_the_rate_window(tmp_path: Path) -> None:
    loaded = config.load_config(str(write_config(tmp_path, minimal_config_dict())), env={})
    original = loaded.config
    updated = config.with_rate_window(original, 1800.0)
    assert updated.metrics.rate_window_seconds == 1800.0
    assert updated.metrics.step_seconds == original.metrics.step_seconds
    assert original.metrics.rate_window_seconds == 300.0  # the original is untouched


@pytest.mark.parametrize("seconds", [0.0, -5.0, 10.0])
def test_with_rate_window_rejects_invalid_values(tmp_path: Path, seconds: float) -> None:
    """10s is below 4x the default 10s pvestatd_push_interval."""
    loaded = config.load_config(str(write_config(tmp_path, minimal_config_dict())), env={})
    with pytest.raises(ConfigError, match="--rate-window"):
        config.with_rate_window(loaded.config, seconds)
