"""
Motet - Local Firecracker Backend CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Unit tests for motet local Firecracker worker-backend preflight:
    docker vs firecracker env, agent health gate, lima mode,
    Compose-in-Lima wrapping, and the platform role check behind
    ``local status``.

Dependencies:
    - pytest
    - click.exceptions
    - motet_sdk.cli._firecracker_local

Usage:
    pytest tests/unit/cli/test_firecracker_local.py

Notes:
    - An autouse fixture sets MOTET_FC_COMPOSE_IN_LIMA=0, so Compose-in-Lima
      wrapping is opt-in per test.
    - Agent health, seat listing, seat stop, subprocess.run, urlopen and
      redis-cli are injected as callables or monkeypatched; nothing reaches a
      real agent, Docker or limactl.
    - apply_worker_backend writes MOTET_LIFECYCLE_* into os.environ; tests
      read the environment back after the call.
"""

from __future__ import annotations

import os
import subprocess

import click
import pytest

from motet_sdk.cli import _firecracker_local as fc_local
from motet_sdk.cli._firecracker_local import (
    apply_worker_backend,
    backend_for_mode,
    cleanup_firecracker_seats,
    compose_in_lima,
    drop_offline_worker_rows,
    fetch_agent_health,
    lima_compose_file,
    lima_compose_host,
    lima_shell_prefix,
    resolve_worker_backend,
    resolved_local_mode,
)


@pytest.fixture(autouse=True)
def _no_lima_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_FC_COMPOSE_IN_LIMA", "0")


def test_docker_backend_sets_lifecycle_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_LIFECYCLE_BACKEND", raising=False)
    apply_worker_backend("docker")
    assert os.environ["MOTET_LIFECYCLE_BACKEND"] == "docker"


def test_firecracker_backend_requires_healthy_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_FC_SKIP_LIMA_CHECK", "1")
    monkeypatch.setenv("MOTET_FC_COMPOSE_IN_LIMA", "0")
    monkeypatch.delenv("MOTET_LIFECYCLE_BACKEND", raising=False)
    with pytest.raises(click.ClickException, match="not reachable"):
        apply_worker_backend("firecracker", probe_health=lambda _url: False)


def test_firecracker_backend_sets_compose_url_when_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_FC_COMPOSE_IN_LIMA", "0")
    monkeypatch.delenv("MOTET_LIFECYCLE_FC_BASE_URL", raising=False)
    apply_worker_backend("firecracker", probe_health=lambda _url: True)
    assert os.environ["MOTET_LIFECYCLE_BACKEND"] == "firecracker"
    assert os.environ["MOTET_LIFECYCLE_FC_BASE_URL"] == "http://host.docker.internal:9400"


def test_fetch_agent_health_none_when_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "motet_sdk.cli._firecracker_local.urllib.request.urlopen",
        lambda *a, **k: (_ for _ in ()).throw(OSError("down")),
    )
    assert fetch_agent_health("http://127.0.0.1:9") is None


def test_unknown_backend_rejected() -> None:
    with pytest.raises(click.ClickException, match="Unknown worker backend"):
        apply_worker_backend("kata")


def test_lima_compose_host_uses_compose_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_FC_COMPOSE_HOST", "192.168.64.1")
    assert lima_compose_host() == "192.168.64.1"


def test_lima_compose_host_default_ignores_other_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_FC_COMPOSE_HOST", raising=False)
    monkeypatch.setenv("MOTET_FC_MAC_HOST", "192.168.64.1")
    assert lima_compose_host() == "172.28.0.1"


def test_cleanup_skips_when_agent_down() -> None:
    assert cleanup_firecracker_seats(probe_health=lambda _url: False) == 0


def test_cleanup_stops_listed_seats() -> None:
    stopped: list[str] = []

    def _stop(worker_id: str) -> dict:
        stopped.append(worker_id)
        return {"success": True}

    count = cleanup_firecracker_seats(
        probe_health=lambda _url: True,
        list_ids=lambda: ["fc_acme_1", "fc_blank_1"],
        stop=_stop,
    )
    assert count == 2
    assert stopped == ["fc_acme_1", "fc_blank_1"]


def test_cleanup_continues_after_one_seat_fails() -> None:
    def _stop(worker_id: str) -> dict:
        if worker_id == "bad":
            return {"success": False, "error": "not on shelf"}
        return {"success": True}

    count = cleanup_firecracker_seats(
        probe_health=lambda _url: True,
        list_ids=lambda: ["bad", "ok"],
        stop=_stop,
    )
    assert count == 1


def test_drop_offline_worker_rows_keeps_lcm_and_live_seats() -> None:
    calls: list[list[str]] = []

    def _redis(args: list[str]) -> str:
        calls.append(list(args))
        if args[0] == "SMEMBERS" and args[1] == "worker:registered":
            return "\n".join(
                [
                    "platform_a",
                    "core_worker1",
                    "core_7140fd62",
                    "core_live",
                ]
            )
        if args[0] == "SMEMBERS":
            return ""
        if args[0] == "HGET":
            return "platform\n" if args[1] == "worker:registration:platform_a" else "acme\n"
        if args[0] == "HVALS":
            return ""
        return "1"

    dropped = drop_offline_worker_rows(
        lambda args: ["docker", "compose", *args],
        redis_cli=_redis,
        tenant_redis_cli=lambda args: "",
        live_ids=lambda: ["core_live"],
    )
    assert sorted(dropped) == ["core_7140fd62", "core_worker1"]
    deleted = [c[1] for c in calls if c[0] == "DEL"]
    assert "worker:registration:core_worker1" in deleted
    assert "worker:registration:core_live" not in deleted


def test_drop_offline_worker_rows_keeps_every_platform_member_by_role() -> None:
    """A platform member is kept by its role, whatever its worker id."""
    calls: list[list[str]] = []
    rows = {
        "platform_a": "platform",
        "platform_b": "platform",
        "core_member_x": "acme",
        "core_worker1": "acme",
        "platform_zz": "acme",
    }

    def _redis(args: list[str]) -> str:
        calls.append(list(args))
        if args[0] == "SMEMBERS" and args[1] == "worker:registered":
            return "\n".join([*rows, "core_listed_member"])
        if args[0] == "SMEMBERS":
            return ""
        if args[0] == "HGET" and args[2] == "assigned_tenant_id":
            return rows.get(args[1].split(":", 2)[2], "") + "\n"
        if args[0] == "HVALS" and args[1] == "motet:platform:members":
            return '{"role": "serving", "worker_id": "core_listed_member", "updated_at": 1}\nnot-json\n'
        return "1"

    dropped = drop_offline_worker_rows(
        lambda args: ["docker", "compose", *args],
        redis_cli=_redis,
        tenant_redis_cli=lambda args: "",
        live_ids=lambda: [],
    )
    assert sorted(dropped) == ["core_member_x", "core_worker1", "platform_zz"]


def test_drop_offline_worker_rows_reads_each_tenants_rows_in_its_own_valkey() -> None:
    """A tenant's seats' rows are ``{tenant}:worker:*`` in its own Valkey, for every tenant in the index."""
    platform_calls: list[list[str]] = []
    tenant_calls: list[list[str]] = []

    def _platform(args: list[str]) -> str:
        platform_calls.append(list(args))
        if args[:2] == ["SMEMBERS", "motet:tenant:index"]:
            return "acme\nplatform\n"
        return ""

    def _tenant(args: list[str]) -> str:
        tenant_calls.append(list(args))
        if args[:2] == ["SMEMBERS", "acme:worker:registered"]:
            return "core_gone\ncore_live\n"
        return "1"

    dropped = drop_offline_worker_rows(
        lambda args: ["docker", "compose", *args],
        redis_cli=_platform,
        tenant_redis_cli=_tenant,
        live_ids=lambda: ["core_live"],
    )
    assert dropped == ["core_gone"]
    assert ["DEL", "acme:worker:registration:core_gone", "acme:worker:tools:core_gone"] in tenant_calls
    assert ["SREM", "acme:worker:ready", "core_gone"] in tenant_calls
    assert not any(c[0] == "DEL" for c in platform_calls)
    assert not any("platform:worker" in " ".join(c) for c in tenant_calls)  # the platform tenant has no Valkey of its own


def test_the_tenant_rows_are_read_in_the_platform_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Compose service holds tenants' keys: the platform's routing client reaches each tenant's own Valkey."""
    from motet_sdk.cli import _firecracker_local as fcl

    seen: list[list[str]] = []

    def _run(cmd: list, **_kw: object) -> subprocess.CompletedProcess:
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "core_gone\n", "")

    monkeypatch.setattr(fcl.subprocess, "run", _run)
    out = fcl._compose_routed_command(lambda args: ["docker", "compose", *args], ["SMEMBERS", "acme:worker:registered"])
    assert out == "core_gone\n"
    assert seen[0][:6] == ["docker", "compose", "exec", "-T", "platform", "python"]
    assert seen[0][-2:] == ["SMEMBERS", "acme:worker:registered"] and "get_sync_redis_client" in seen[0][7]


def test_readiness_summary_finds_the_platform_by_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """G96: the platform is found by its role record, not by a tenant field only a platform admin sees."""
    from motet_sdk.cli import local as local_cli

    class _Resp:
        def json(self) -> dict:
            # The readiness rows a caller without the platform role gets: no tenant field.
            return {"system_stats": {"ready_workers": 2, "total_workers": 2},
                    "workers": {"platform_a": {}, "core_worker1": {}}}

    def _members(rows: list) -> object:
        def _redis(args: list) -> str:
            if args == ["TIME"]:
                return "1000\n12\n"
            assert args == ["HVALS", "motet:platform:members"]
            return "".join(row + "\n" for row in rows)
        return _redis

    monkeypatch.setattr(local_cli, "get_api_headers", lambda: {})
    monkeypatch.setattr(local_cli, "api_request", lambda *a, **k: _Resp())
    summary = local_cli._workers_readiness_summary
    fresh = '{"worker_id": "platform_a", "updated_at": 995.5}'
    assert summary("http://x", redis_cli=_members([fresh])) == (
        "workers ready 2/2; platform worker present (platform_a)"
    )
    # A row a stopped member left behind ages out after a minute, as routing reads it.
    stale = '{"worker_id": "platform_a", "updated_at": 900}'
    assert summary("http://x", redis_cli=_members([stale, "not-json"])).endswith("platform worker missing")
    assert summary("http://x", redis_cli=_members([])).endswith("platform worker missing")

    def _down(args: list) -> str:
        raise RuntimeError("service redis is not running")

    assert "platform worker unknown" in summary("http://x", redis_cli=_down)


def test_live_platform_members_uses_the_valkey_clock() -> None:
    rows = ['{"worker_id": "platform_b", "updated_at": 99}', '{"worker_id": "platform_a", "updated_at": 159}']
    runner = lambda args: "160\n0\n" if args == ["TIME"] else "\n".join(rows)
    assert fc_local.live_platform_members(runner) == ["platform_a"]
    assert fc_local.live_platform_members(runner, now=150) == ["platform_a", "platform_b"]


def test_lima_mode_maps_to_firecracker_backend() -> None:
    assert backend_for_mode("lima") == "firecracker"
    assert backend_for_mode("docker") == "docker"


def test_resolve_worker_backend_uses_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MOTET_LOCAL_MODE", raising=False)
    monkeypatch.setattr(
        "motet_sdk.cli._config.get_cli_config",
        lambda: {"local_mode": "lima"},
    )
    assert resolved_local_mode() == "lima"
    assert resolve_worker_backend(None) == "firecracker"
    assert resolve_worker_backend("docker") == "docker"


def test_compose_in_lima_respects_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_FC_COMPOSE_IN_LIMA", "0")
    monkeypatch.setenv("MOTET_LIFECYCLE_BACKEND", "firecracker")
    assert compose_in_lima() is False
    monkeypatch.setenv("MOTET_FC_COMPOSE_IN_LIMA", "1")
    assert compose_in_lima() is True
    monkeypatch.setenv("MOTET_FC_COMPOSE_IN_LIMA", " Off ")
    assert compose_in_lima() is False
    monkeypatch.setenv("MOTET_FC_COMPOSE_IN_LIMA", "ON")
    assert compose_in_lima() is True


def test_lima_shell_prefix_forwards_lifecycle_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_BACKEND", "firecracker")
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://host.docker.internal:9400")
    monkeypatch.setattr(
        "motet_sdk.cli._firecracker_local.shutil.which",
        lambda name: "/usr/bin/limactl" if name == "limactl" else None,
    )
    prefix = lima_shell_prefix()
    assert prefix[:2] == ["/usr/bin/limactl", "shell"]
    assert "--workdir" in prefix
    assert lima_compose_file().endswith("docker-compose.distributed.yml")
    assert any(item.startswith("MOTET_LIFECYCLE_BACKEND=") for item in prefix)


def test_agent_vault_problem_follows_the_agents_vault_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_FC_COMPOSE_HOST", "172.28.0.1")
    problem = fc_local._agent_vault_problem({"vault_mode": "lease", "vault_resolve_url": False, "vault_key": False})
    assert problem and "MOTET_FC_GUEST_VAULT_RESOLVE_URL=http://172.28.0.1:8000/api/v1/vault/resolve" in problem
    assert fc_local._agent_vault_problem({"vault_mode": "lease", "vault_resolve_url": True, "vault_key": False}) is None
    assert "master key" in (fc_local._agent_vault_problem({"vault_mode": "master_key", "vault_key": False}) or "")
    assert fc_local._agent_vault_problem({"vault_mode": "master_key", "vault_key": True}) is None
