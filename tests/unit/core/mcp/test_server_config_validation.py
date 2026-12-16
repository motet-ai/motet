"""
Motet - MCP Server Config Validation Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for the MCP server entry contract:
    normalize_server_config_dict rejects replica-pool keys and any
    ``instances`` value other than 0 or 1 and an entry with no command,
    the per-service start cap reads its environment variable, and an
    entry carrying keys the model does not have (``x-discovery`` among
    them) loads without them.

Dependencies:
    - pytest: test runner
    - motet.core.mcp.server_config: normalize_server_config_dict and
      per_service_init_timeout_seconds under test

Usage:
    pytest tests/unit/core/mcp/test_server_config_validation.py -q

Notes:
    - No Redis or subprocesses: only pure helpers run.
"""

from __future__ import annotations

import pytest

from motet.core.mcp.server_config import normalize_server_config_dict, per_service_init_timeout_seconds


def test_a_plain_entry_is_stamped_with_its_service_id() -> None:
    out = normalize_server_config_dict("weather", {"command": "mcp-weather", "instances": "1"})
    assert out == {"command": "mcp-weather", "instances": 1, "service_id": "weather"}


def test_discovery_only_instances_zero_is_kept() -> None:
    assert normalize_server_config_dict("weather", {"command": "x", "instances": 0})["instances"] == 0


def test_a_stored_server_with_keys_the_model_does_not_define_still_loads() -> None:
    """A published package's server.yaml may carry ``startup_timeout_seconds`` and ``startup_probe_interval_seconds``."""
    from motet.core.mcp.server_config import MCPInstanceConfig

    stored = {"command": "mcp-server-everything", "transport": "http", "start_server": True,
              "base_url": "http://127.0.0.1:3301/mcp", "port": 3301,
              "startup_timeout_seconds": 90, "startup_probe_interval_seconds": 2}
    cfg = MCPInstanceConfig(**normalize_server_config_dict("everything_http_test", stored))
    assert cfg.start_server and cfg.port == 3301
    assert not hasattr(cfg, "startup_timeout_seconds") and not hasattr(cfg, "startup_probe_interval_seconds")
    assert not hasattr(cfg, "discovery_only")


@pytest.mark.parametrize("key", ["auto_scaling", "min_instances", "max_instances"])
def test_replica_pool_keys_are_rejected(key: str) -> None:
    with pytest.raises(ValueError, match=key):
        normalize_server_config_dict("weather", {"command": "x", key: 2})


@pytest.mark.parametrize("instances", [2, 5, -1, "many"])
def test_instances_other_than_zero_or_one_is_rejected(instances: object) -> None:
    with pytest.raises(ValueError, match="instances must be 0 or 1"):
        normalize_server_config_dict("weather", {"command": "x", "instances": instances})


def test_a_missing_command_is_rejected() -> None:
    with pytest.raises(ValueError, match="requires 'command'"):
        normalize_server_config_dict("weather", {})


def test_the_per_service_init_timeout_reads_its_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_MCP_PER_SERVICE_INIT_TIMEOUT_SECONDS", raising=False)
    assert per_service_init_timeout_seconds() == 240
    monkeypatch.setenv("MOTET_MCP_PER_SERVICE_INIT_TIMEOUT_SECONDS", "90")
    assert per_service_init_timeout_seconds() == 90
    monkeypatch.setenv("MOTET_MCP_PER_SERVICE_INIT_TIMEOUT_SECONDS", "soon")
    assert per_service_init_timeout_seconds() == 240


def test_a_stored_entry_with_keys_the_model_does_not_have_still_loads() -> None:
    """A published version's ``server.yaml`` may carry keys no setting reads: they are left out, not refused."""
    from motet.core.mcp.server_config import MCPInstanceConfig

    entry = normalize_server_config_dict(
        "weather", {"command": "mcp-weather", "health_check_interval": 10, "restart_on_failure": True})
    config = MCPInstanceConfig(**entry)
    assert config.command == "mcp-weather"
    assert not hasattr(config, "health_check_interval") and not hasattr(config, "restart_on_failure")
    assert not {"health_check_interval", "restart_on_failure"} & set(config.model_dump())


def test_a_stored_definition_that_still_carries_x_discovery_loads_without_it() -> None:
    """A package or catalog entry published with ``x-discovery`` is read as any other: the key is dropped."""
    from motet.core.mcp.server_config import MCPInstanceConfig, normalize_server_config_dict

    for value in ("live", "stored"):
        stored = {"command": "srv", "transport": "stdio", "x-discovery": value, "discovery": value}
        data = normalize_server_config_dict("srv", stored)
        assert "x-discovery" not in data and "discovery" not in data
        assert stored["x-discovery"] == value  # the caller's dict is not changed
        model = MCPInstanceConfig(**data)
        assert not hasattr(model, "discovery") and not hasattr(model, "live_discovery")
        assert "x-discovery" not in model.model_dump(by_alias=True)
