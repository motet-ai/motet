"""
Motet - Local CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
Unit tests for `motet local` stack management commands, including the
device relay's TLS certificate (made from the local CA, required), the seat
templates (created stopped, recreated stopped, never restarted), warming
the seeded tenant, and the seats in status, logs and restart.

Dependencies:
- pytest: Test framework
- click.testing: CliRunner
- motet_sdk.cli.local: local_group
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.local import (
    DEFAULT_IMAGE_REGISTRY,
    _ensure_image_pin_env,
    _ensure_local_tls_certs,
    _tls_material_present,
    local_group,
)


@pytest.fixture(autouse=True)
def _no_image_input_record(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep local up/recreate tests off the repo's own .motet/ record (tests of the record opt out)."""
    if "image_inputs" in request.node.name:
        return
    monkeypatch.setattr("motet_sdk.cli.local._prerelease_rebuild_needed", lambda root: False)
    monkeypatch.setattr("motet_sdk.cli.local._record_image_inputs", lambda root: None)


@pytest.fixture(autouse=True)
def _no_warm(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """local up warms the seeded tenant once the platform serves; tests of warming opt out of this stub."""
    if "warm" in request.node.name:
        return
    monkeypatch.setattr("motet_sdk.cli.local._warm_tenants", lambda tenants: None)


@pytest.fixture(autouse=True)
def _no_roster_cleanup(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Creating the seat templates drops stale roster rows through redis-cli; tests of it opt out of this stub."""
    if "stale_rows" in request.node.name:
        return
    monkeypatch.setattr("motet_sdk.cli.local.drop_offline_worker_rows", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _isolate_local_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_LOCAL_MODE", "docker")
    monkeypatch.setenv("MOTET_FC_COMPOSE_IN_LIMA", "0")


@pytest.fixture(autouse=True)
def _isolate_bind_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    """No bind address from this machine or an earlier test; the engine is Docker Desktop unless a test says otherwise."""
    for name in ("MOTET_BIND_ADDRESS", "MOTET_PREVIEW_RELAY_BIND_ADDRESS"):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(local_cli.platform, "system", lambda: "Darwin")


class _Proc:
    """Simple subprocess result stub."""

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _Resp:
    """Simple HTTP response stub."""

    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> Dict[str, Any]:
        return self._payload


def test_local_up_build_and_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """local up forwards build/profile flags to compose."""
    calls: List[List[str]] = []
    ensured = {"called": False}

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        calls.append(cmd)
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0, stdout="Docker Compose version v2")
        return _Proc(returncode=0, stdout="started")

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr(
        "motet_sdk.cli.local._ensure_local_tls_certs",
        lambda: ensured.__setitem__("called", True),
    )
    monkeypatch.setattr("motet_sdk.cli.local._ensure_device_relay_cert", lambda: None)

    runner = CliRunner()
    result = runner.invoke(local_group, ["up", "--build", "--profile", "distributed"])

    assert result.exit_code == 0, result.output
    assert ensured["called"] is True
    up_calls = [call for call in calls if len(call) > 5 and call[0:2] == ["docker", "compose"] and "up" in call]
    assert up_calls
    assert "--build" in up_calls[0]
    assert "--profile" in up_calls[0]


def _compose_calls(calls: List[List[str]], verb: str) -> List[List[str]]:
    return [c for c in calls if c[:2] == ["docker", "compose"] and verb in c]


def _fake_compose(calls: List[List[str]], stdout: str = "ok"):
    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        calls.append(cmd)
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0, stdout="Docker Compose version v2")
        return _Proc(returncode=0, stdout=stdout)

    return _fake_run


def test_local_up_creates_the_seat_templates_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The templates are created with their profile and never started; --build builds them too."""
    calls: List[List[str]] = []
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_compose(calls))
    monkeypatch.setattr("motet_sdk.cli.local._ensure_local_tls_certs", lambda: None)
    monkeypatch.setattr("motet_sdk.cli.local._ensure_device_relay_cert", lambda: None)

    result = CliRunner().invoke(local_group, ["up", "--build"])
    assert result.exit_code == 0, result.output
    (up,) = _compose_calls(calls, "up")
    assert "seat-templates" not in up
    (create,) = _compose_calls(calls, "create")
    assert create[-4:] == ["--build", "worker-1", "media-1", "seat-runtime"]
    assert create[create.index("--profile") + 1] == "seat-templates"


def test_local_up_firecracker_applies_the_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    applied: List[str] = []
    calls: List[List[str]] = []
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_compose(calls))
    monkeypatch.setattr("motet_sdk.cli.local._ensure_local_tls_certs", lambda: None)
    monkeypatch.setattr("motet_sdk.cli.local._ensure_device_relay_cert", lambda: None)
    monkeypatch.setattr("motet_sdk.cli.local.apply_worker_backend", lambda backend: applied.append(backend))

    result = CliRunner().invoke(local_group, ["up", "--worker-backend", "firecracker"])
    assert result.exit_code == 0, result.output
    assert applied == ["firecracker"]
    assert not _compose_calls(calls, "stop")


def test_local_up_warms_the_seeded_tenant_unless_told_not_to(monkeypatch: pytest.MonkeyPatch) -> None:
    warmed: List[List[str]] = []
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_compose([]))
    monkeypatch.setattr("motet_sdk.cli.local._ensure_local_tls_certs", lambda: None)
    monkeypatch.setattr("motet_sdk.cli.local._ensure_device_relay_cert", lambda: None)
    monkeypatch.setattr("motet_sdk.cli.local._warm_tenants", lambda tenants: warmed.append(list(tenants)))

    runner = CliRunner()
    assert runner.invoke(local_group, ["up"]).exit_code == 0
    assert runner.invoke(local_group, ["up", "--warm-tenant", "globex", "--warm-tenant", "acme"]).exit_code == 0
    assert runner.invoke(local_group, ["up", "--no-warm"]).exit_code == 0
    assert warmed == [["acme"], ["globex", "acme"]]


def test_warm_runs_the_ensure_in_the_platform_container_once_it_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.cli import local as local_cli

    calls: List[List[str]] = []
    monkeypatch.setattr(local_cli, "_wait_for_platform", lambda timeout: True)
    monkeypatch.setattr(local_cli.subprocess, "run", _fake_compose(
        calls, stdout="noise\nSEAT_WARM_OK tenant_id=acme worker_id=core_a1 elapsed_s=6.1\n"))
    local_cli._warm_tenants(["acme"])
    (exec_call,) = _compose_calls(calls, "exec")
    assert exec_call[-6:] == ["-T", "platform", "python", "-m", "motet.core.distributed.seats.warm", "acme"]


def test_warm_is_skipped_when_the_platform_does_not_come_up(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from motet_sdk.cli import local as local_cli

    calls: List[List[str]] = []
    monkeypatch.setattr(local_cli, "_wait_for_platform", lambda timeout: False)
    monkeypatch.setattr(local_cli.subprocess, "run", _fake_compose(calls))
    local_cli._warm_tenants(["acme"])
    assert not _compose_calls(calls, "exec")
    assert "not warming" in capsys.readouterr().out


def test_creating_the_templates_drops_stale_rows_but_keeps_running_seats(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.cli import local as local_cli

    seen: Dict[str, Any] = {}
    monkeypatch.setattr(local_cli, "drop_offline_worker_rows",
                        lambda compose, live_ids: seen.update(live=live_ids()) or [])
    monkeypatch.setattr(local_cli.subprocess, "run", lambda cmd, **_k: _Proc(
        returncode=0, stdout=SEAT_ROW + "\n" if cmd[:2] == ["docker", "ps"] else ""))
    local_cli._create_seat_templates()
    assert seen["live"] == ["core_a1"]


def test_local_recreate_recreates_templates_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A named template goes to `create --force-recreate`; `up` would start it."""
    calls: List[List[str]] = []
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_compose(calls))
    monkeypatch.setattr("motet_sdk.cli.local._ensure_local_tls_certs", lambda: None)
    monkeypatch.setattr("motet_sdk.cli.local._ensure_device_relay_cert", lambda: None)

    result = CliRunner().invoke(local_group, ["recreate", "worker-1", "platform"])
    assert result.exit_code == 0, result.output
    (up,) = _compose_calls(calls, "up")
    assert up[-1] == "platform" and "worker-1" not in up
    (create,) = _compose_calls(calls, "create")
    assert create[-2:] == ["--force-recreate", "worker-1"]

    calls.clear()
    assert CliRunner().invoke(local_group, ["recreate", "seat-runtime"]).exit_code == 0
    assert not _compose_calls(calls, "up")
    assert _compose_calls(calls, "create")[0][-1] == "seat-runtime"


def test_ensure_image_pin_env_sets_product_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset image pins default to ghcr.io/motet-ai and v{package version}."""
    monkeypatch.delenv("MOTET_IMAGE_REGISTRY", raising=False)
    monkeypatch.delenv("MOTET_IMAGE_TAG", raising=False)
    monkeypatch.setattr("motet_sdk.cli.local.get_version", lambda: "0.1.0")

    _ensure_image_pin_env()

    assert os.environ["MOTET_IMAGE_REGISTRY"] == DEFAULT_IMAGE_REGISTRY
    assert os.environ["MOTET_IMAGE_TAG"] == "v0.1.0"


def test_ensure_image_pin_env_keeps_explicit_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit registry or tag is not overwritten."""
    monkeypatch.setenv("MOTET_IMAGE_REGISTRY", "ghcr.io/example/eval")
    monkeypatch.setenv("MOTET_IMAGE_TAG", "v9.9.9")

    _ensure_image_pin_env()

    assert os.environ["MOTET_IMAGE_REGISTRY"] == "ghcr.io/example/eval"
    assert os.environ["MOTET_IMAGE_TAG"] == "v9.9.9"


def test_local_down_defaults_remove_orphans(monkeypatch: pytest.MonkeyPatch) -> None:
    """local down includes --remove-orphans by default."""
    calls: List[List[str]] = []

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        calls.append(cmd)
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0)
        return _Proc(returncode=0, stdout="stopped")

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr("motet_sdk.cli.local.cleanup_firecracker_seats", lambda: 0)

    runner = CliRunner()
    result = runner.invoke(local_group, ["down"])

    assert result.exit_code == 0, result.output
    down_calls = [c for c in calls if "down" in c]
    assert down_calls
    assert "--remove-orphans" in down_calls[0]
    # The profile, so the stopped seat templates go with the stack.
    assert down_calls[0][down_calls[0].index("--profile") + 1] == "seat-templates"


def test_local_down_stops_firecracker_seats_before_compose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seat cleanup runs before compose down when the flag is on."""
    order: List[str] = []

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0)
        if "down" in cmd:
            order.append("compose_down")
        return _Proc(returncode=0)

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr(
        "motet_sdk.cli.local.cleanup_firecracker_seats",
        lambda: order.append("fc_seats") or 1,
    )

    result = CliRunner().invoke(local_group, ["down"])
    assert result.exit_code == 0, result.output
    assert order == ["fc_seats", "compose_down"]


def test_local_down_can_skip_firecracker_seats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaned = {"called": False}

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0)
        return _Proc(returncode=0)

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr(
        "motet_sdk.cli.local.cleanup_firecracker_seats",
        lambda: cleaned.__setitem__("called", True),
    )

    result = CliRunner().invoke(local_group, ["down", "--no-fc-seat-cleanup"])
    assert result.exit_code == 0, result.output
    assert cleaned["called"] is False


SEAT_ROW = "motet-seat-core_a1\tcore_a1\tworker\tacme\trunning\tUp 5 minutes"
VALKEY_ROW = "motet-seat-valkey_ab12\tvalkey_ab12\tvalkey\tacme\trunning\tUp 5 minutes"


def test_local_restart_restarts_compose_services_parks_seats_and_warms(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[List[str]] = []

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        calls.append(cmd)
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0)
        if cmd[:2] == ["docker", "ps"]:
            return _Proc(returncode=0, stdout=SEAT_ROW + "\n" + VALKEY_ROW + "\n")
        return _Proc(returncode=0, stdout="ok")

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    warmed: List[List[str]] = []
    monkeypatch.setattr("motet_sdk.cli.local._warm_tenants", lambda tenants: warmed.append(list(tenants)))
    result = CliRunner().invoke(local_group, ["restart"])
    assert result.exit_code == 0, result.output
    assert _compose_calls(calls, "restart")
    # Parked, never restarted: a restarted seat would hold a revoked lease.
    assert ["docker", "stop", "motet-seat-core_a1"] in calls  # the tenant's Valkey holds data: left running
    assert not [c for c in calls if c[:2] == ["docker", "restart"]]
    assert "Stopped 1 seat container(s)" in result.output
    assert warmed == [["acme"]]


def test_local_restart_skips_templates_and_named_services_leave_seats(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[List[str]] = []
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_compose(calls))

    result = CliRunner().invoke(local_group, ["restart", "worker-1"])
    assert result.exit_code == 0, result.output
    assert not _compose_calls(calls, "restart") and "seat templates never run" in result.output

    calls.clear()
    assert CliRunner().invoke(local_group, ["restart", "worker-1", "platform"]).exit_code == 0
    (restart,) = _compose_calls(calls, "restart")
    assert restart[-1] == "platform"
    assert not [c for c in calls if c[:2] == ["docker", "stop"]]


def test_local_logs_by_tenant_and_role_reads_the_seat_container(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[List[str]] = []

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        calls.append(cmd)
        if cmd[:2] == ["docker", "ps"]:
            return _Proc(returncode=0, stdout=SEAT_ROW + "\n")
        return _Proc(returncode=0)

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    result = CliRunner().invoke(local_group, ["logs", "--tenant", "acme", "--role", "worker", "--follow", "--tail", "50"])
    assert result.exit_code == 0, result.output
    ps = [c for c in calls if c[:2] == ["docker", "ps"]][0]
    assert "label=motet.seat.tenant=acme" in ps and "label=motet.seat.role=worker" in ps
    assert ["docker", "logs", "--tail", "50", "--follow", "motet-seat-core_a1"] in calls


def test_local_logs_follow_needs_one_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = SEAT_ROW + "\n" + SEAT_ROW.replace("core_a1", "core_b2") + "\n"
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run",
                        lambda cmd, **_k: _Proc(returncode=0, stdout=rows if cmd[:2] == ["docker", "ps"] else ""))
    result = CliRunner().invoke(local_group, ["logs", "--tenant", "acme", "--follow"])
    assert result.exit_code != 0 and "--follow needs one seat" in result.output


def test_local_status_shows_readiness_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """local status prints compose ps output and readiness summary.

    G96: the readiness rows carry no tenant field for a caller who is not a
    platform admin, so the platform is found by its role record instead.
    """
    member_row = '{"worker_id": "platform_a", "updated_at": 990.0}'

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0)
        if "redis-cli" in cmd and cmd[-1] == "TIME":
            return _Proc(returncode=0, stdout="1000\n0\n")
        if "redis-cli" in cmd and cmd[-2:] == ["HVALS", "motet:platform:members"]:
            return _Proc(returncode=0, stdout=member_row + "\n")
        return _Proc(returncode=0, stdout="NAME STATUS")

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr(
        "motet_sdk.cli.local.api_request",
        lambda *_args, **_kwargs: _Resp(
            {
                "system_stats": {"total_workers": 3, "ready_workers": 3},
                "workers": {"platform_a": {}, "core_worker1": {}, "core_worker2": {}},
            }
        ),
    )
    monkeypatch.setattr("motet_sdk.cli.local.get_api_headers", lambda: {"Authorization": "Bearer t"})

    runner = CliRunner()
    result = runner.invoke(local_group, ["status", "--api-url", "http://localhost:8000"])

    assert result.exit_code == 0, result.output
    assert "Readiness: workers ready 3/3; platform worker present (platform_a)" in result.output


@pytest.mark.parametrize(
    ("ps_stdout", "count"),
    [
        # Compose prints one JSON object per line.
        ('{"Service": "redis", "State": "running"}\n{"Service": "platform", "State": "running"}\n'
         '{"Service": "motet-api", "State": "running"}\n', 3),
        # Some Compose versions print a single array.
        ('[{"Service": "redis"}, {"Service": "platform"}]', 2),
        ("", 0),
    ],
)
def test_local_doctor_validates_docker_and_compose(
    monkeypatch: pytest.MonkeyPatch, ps_stdout: str, count: int
) -> None:
    """local doctor succeeds when docker/compose/readiness checks pass and counts the services (G97)."""
    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        if cmd == ["docker", "info"]:
            return _Proc(returncode=0, stdout="ok")
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0, stdout="ok")
        if "ps" in cmd and "--format" in cmd and "json" in cmd:
            return _Proc(returncode=0, stdout=ps_stdout)
        if "redis-cli" in cmd:
            return _Proc(returncode=1, stderr="service \"redis\" is not running")
        return _Proc(returncode=0, stdout="ok")

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr(
        "motet_sdk.cli.local.api_request",
        lambda *_args, **_kwargs: _Resp({"system_stats": {"total_workers": 1, "ready_workers": 1}, "workers": {}}),
    )
    monkeypatch.setattr("motet_sdk.cli.local.get_api_headers", lambda: {"Authorization": "Bearer t"})

    runner = CliRunner()
    result = runner.invoke(local_group, ["doctor", "--api-url", "http://localhost:8000"])

    assert result.exit_code == 0, result.output
    assert "OK: Docker daemon reachable" in result.output
    assert f"Compose stack query succeeded ({count} services listed)" in result.output
    assert "platform worker unknown (could not read motet:platform:members" in result.output


def test_local_manage_print_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """local manage --print-only does not attempt to open browser."""
    opened = {"called": False}

    monkeypatch.setattr("motet_sdk.cli.local._open_url", lambda _url: opened.__setitem__("called", True))

    runner = CliRunner()
    result = runner.invoke(local_group, ["manage", "--print-only"])

    assert result.exit_code == 0, result.output
    assert "Manage UI: http://localhost:8000/manage" in result.output
    assert opened["called"] is False


def test_local_manage_wait_calls_health_then_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    """local manage --wait checks health before opening browser."""
    calls: List[str] = []

    monkeypatch.setattr("motet_sdk.cli.local._wait_for_manage_ready", lambda _api_url, _timeout: calls.append("wait"))
    monkeypatch.setattr("motet_sdk.cli.local._open_url", lambda _url: calls.append("open"))

    runner = CliRunner()
    result = runner.invoke(
        local_group,
        ["manage", "--wait", "--timeout", "5", "--api-url", "http://localhost:8000"],
    )

    assert result.exit_code == 0, result.output
    assert calls == ["wait", "open"]
    assert "Opened browser." in result.output


def test_tls_material_present_requires_server_cert_and_key(tmp_path: Any) -> None:
    """redis-tls needs both redis.crt and redis.key."""
    tls_dir = tmp_path / "tls"
    tls_dir.mkdir()
    assert _tls_material_present(tmp_path) is False
    (tls_dir / "redis.crt").write_text("cert\n", encoding="utf-8")
    assert _tls_material_present(tmp_path) is False
    (tls_dir / "redis.key").write_text("key\n", encoding="utf-8")
    assert _tls_material_present(tmp_path) is True


def test_ensure_local_tls_certs_skips_when_present(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not regenerate certificates when tls/ already has a server pair."""
    tls_dir = tmp_path / "tls"
    tls_dir.mkdir()
    (tls_dir / "redis.crt").write_text("cert\n", encoding="utf-8")
    (tls_dir / "redis.key").write_text("key\n", encoding="utf-8")
    calls: List[List[str]] = []

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        calls.append(cmd)
        return _Proc(returncode=0)

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    _ensure_local_tls_certs(tmp_path)
    assert calls == []


def test_ensure_local_tls_certs_runs_generate_script(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean clone uses docker/redis/generate-tls-certs.sh when bash is available."""
    script = tmp_path / "docker" / "redis" / "generate-tls-certs.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/bash\n", encoding="utf-8")

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        tls_dir = tmp_path / "tls"
        tls_dir.mkdir(exist_ok=True)
        (tls_dir / "redis.crt").write_text("cert\n", encoding="utf-8")
        (tls_dir / "redis.key").write_text("key\n", encoding="utf-8")
        return _Proc(returncode=0, stdout="ok")

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr("motet_sdk.cli.local.shutil.which", lambda name: "/bin/bash" if name == "bash" else None)
    _ensure_local_tls_certs(tmp_path)
    assert _tls_material_present(tmp_path) is True


def test_ensure_local_tls_certs_falls_back_to_openssl(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the generate script, host openssl writes a minimal server pair."""
    openssl_calls: List[List[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "openssl":
            return "/usr/bin/openssl"
        return None

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        openssl_calls.append(cmd)
        tls_dir = tmp_path / "tls"
        tls_dir.mkdir(exist_ok=True)
        (tls_dir / "redis.crt").write_text("cert\n", encoding="utf-8")
        (tls_dir / "redis.key").write_text("key\n", encoding="utf-8")
        return _Proc(returncode=0)

    monkeypatch.setattr("motet_sdk.cli.local.shutil.which", _fake_which)
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    _ensure_local_tls_certs(tmp_path)
    assert openssl_calls
    assert openssl_calls[0][0] == "/usr/bin/openssl"
    assert _tls_material_present(tmp_path) is True
    assert (tmp_path / "tls" / "ca.crt").is_file()


def test_local_mode_lima_persists(monkeypatch: pytest.MonkeyPatch) -> None:
    written: Dict[str, Any] = {}

    monkeypatch.setattr(
        "motet_sdk.cli.local.set_cli_config_value",
        lambda key, value: written.__setitem__(key, value),
    )
    monkeypatch.setattr(
        "motet_sdk.cli.local.resolved_local_mode",
        lambda: written.get("local_mode", "docker"),
    )
    result = CliRunner().invoke(local_group, ["mode", "lima"])
    assert result.exit_code == 0, result.output
    assert written == {"local_mode": "lima"}
    assert "lima" in result.output
    show = CliRunner().invoke(local_group, ["mode"])
    assert show.exit_code == 0, show.output
    assert "lima" in show.output



def _device_verifies_relay(tls: Path) -> None:
    """A TLS handshake as a device makes it: Python's default settings, the relay's CA, the name localhost."""
    import socket
    import ssl
    import threading

    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(str(tls / "device-relay.crt"), str(tls / "device-relay.key"))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(10)

    def serve() -> None:
        try:
            conn, _addr = listener.accept()
            with server_context.wrap_socket(conn, server_side=True) as tls_conn:
                tls_conn.recv(1)
        except (OSError, ssl.SSLError):
            pass  # the client's failure is the one the test reports

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        context = ssl.create_default_context(cafile=str(tls / "device-relay-ca.crt"))
        with socket.create_connection(listener.getsockname(), timeout=10) as raw:
            with context.wrap_socket(raw, server_hostname="localhost") as client:
                client.sendall(b"x")
    finally:
        thread.join(timeout=10)
        listener.close()


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_local_up_makes_a_device_relay_certificate_a_device_verifies(tmp_path: Path) -> None:
    import subprocess

    from motet_sdk.cli import local as local_cli

    tls = tmp_path / "tls"
    assert local_cli._ensure_device_relay_cert(tmp_path) is False  # made, nothing replaced
    crt, ca = tls / "device-relay.crt", tls / "device-relay-ca.crt"
    _device_verifies_relay(tls)
    # ``-text`` prints the names on every openssl; ``-ext subjectAltName`` is missing from LibreSSL (macOS).
    names = subprocess.run(["openssl", "x509", "-in", str(crt), "-noout", "-text"],
                           capture_output=True, text=True).stdout
    assert "DNS:device-relay" in names and "DNS:localhost" in names and "IP Address:127.0.0.1" in names
    subject = subprocess.run(["openssl", "x509", "-in", str(crt), "-noout", "-subject"], capture_output=True,
                             text=True).stdout
    assert "CN=device-relay" in subject.replace(" ", "")
    ca_text = subprocess.run(["openssl", "x509", "-in", str(ca), "-noout", "-text"], capture_output=True, text=True).stdout
    assert "Certificate Sign" in ca_text and "CA:TRUE" in ca_text
    # Only the three files stay: the CA's key and the working files are gone.
    assert sorted(p.name for p in tls.iterdir()) == ["device-relay-ca.crt", "device-relay.crt", "device-relay.key"]
    assert (tls / "device-relay.key").stat().st_mode & 0o777 == 0o600
    # A second run keeps a certificate that works.
    before = crt.read_bytes()
    assert local_cli._ensure_device_relay_cert(tmp_path) is False and crt.read_bytes() == before


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_local_up_replaces_a_device_relay_certificate_a_device_would_refuse(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    import subprocess

    from motet_sdk.cli import local as local_cli

    tls = tmp_path / "tls"
    tls.mkdir()
    # A CA with no key usage that signed the relay's certificate: what older stacks hold.
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tls / "ca.key"),
                    "-out", str(tls / "device-relay-ca.crt"), "-days", "30", "-subj", "/CN=Old-CA"],
                   check=True, capture_output=True)
    subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tls / "device-relay.key"),
                    "-out", str(tls / "r.csr"), "-subj", "/CN=device-relay"], check=True, capture_output=True)
    subprocess.run(["openssl", "x509", "-req", "-in", str(tls / "r.csr"), "-CA", str(tls / "device-relay-ca.crt"),
                    "-CAkey", str(tls / "ca.key"), "-CAcreateserial", "-out", str(tls / "device-relay.crt"),
                    "-days", "30"], check=True, capture_output=True)
    old = (tls / "device-relay-ca.crt").read_bytes()
    assert local_cli._ensure_device_relay_cert(tmp_path) is True
    assert (tls / "device-relay-ca.crt").read_bytes() != old
    assert "Making the device relay's TLS certificate again" in capsys.readouterr().out
    _device_verifies_relay(tls)
    # A certificate close to its end is replaced too.
    monkeypatch.setattr(local_cli, "DEVICE_RELAY_CERT_RENEW_SECONDS", 366 * 24 * 3600)
    assert local_cli._ensure_device_relay_cert(tmp_path) is True
    assert "expires within 7 days" in capsys.readouterr().out
    _device_verifies_relay(tls)


def test_the_device_relay_certificate_is_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import click

    from motet_sdk.cli import local as local_cli

    (tmp_path / "tls").mkdir()
    (tmp_path / "tls" / "gateway-public.crt").write_text("an unrelated older certificate", encoding="utf-8")
    monkeypatch.setattr(local_cli.shutil, "which", lambda name: None)
    with pytest.raises(click.ClickException, match="openssl is required"):
        local_cli._ensure_device_relay_cert(tmp_path)
    # With its three files and no openssl there is nothing to check them with: they are kept.
    kept = tmp_path / "kept" / "tls"
    kept.mkdir(parents=True)
    for name in ("device-relay.crt", "device-relay.key", "device-relay-ca.crt"):
        (kept / name).write_text("pem", encoding="utf-8")
    assert local_cli._ensure_device_relay_cert(tmp_path / "kept") is False
    monkeypatch.setattr(local_cli.shutil, "which", lambda name: "/usr/bin/openssl")
    monkeypatch.setattr(local_cli.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=1, stderr="bad key size", stdout=""))
    with pytest.raises(click.ClickException, match="bad key size.*cannot start without it"):
        local_cli._ensure_device_relay_cert(tmp_path)
    assert not (tmp_path / "tls" / "device-relay.ext").exists()


def test_image_inputs_decide_a_prerelease_rebuild(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.cli import local as local_cli

    (tmp_path / "docker" / "images" / "worker").mkdir(parents=True)
    (tmp_path / "docker" / "locked").mkdir(parents=True)
    locked = tmp_path / "docker" / "locked" / "worker.txt"
    locked.write_text("taskiq==0.12.6\n")
    (tmp_path / "docker" / "images" / "worker" / "Dockerfile").write_text("FROM python\n")
    monkeypatch.delenv("MOTET_IMAGE_TAG", raising=False)
    monkeypatch.setattr(local_cli, "get_version", lambda: "0.5.0.dev0")
    assert local_cli._prerelease_rebuild_needed(tmp_path)  # nothing built from this tree yet
    local_cli._record_image_inputs(tmp_path)
    assert not local_cli._prerelease_rebuild_needed(tmp_path)
    locked.write_text("taskiq==0.13.0\n")
    assert local_cli._prerelease_rebuild_needed(tmp_path)  # the lock moved on
    local_cli._record_image_inputs(tmp_path)
    # A released version pulls its published images; an explicit tag is the operator's choice.
    locked.write_text("changed\n")
    monkeypatch.setattr(local_cli, "get_version", lambda: "0.5.0")
    monkeypatch.delenv("MOTET_IMAGE_TAG", raising=False)
    assert not local_cli._prerelease_rebuild_needed(tmp_path)
    monkeypatch.setattr(local_cli, "get_version", lambda: "0.5.0rc1")
    monkeypatch.setenv("MOTET_IMAGE_TAG", "v0.4.2")
    assert not local_cli._prerelease_rebuild_needed(tmp_path)


def test_local_up_rebuilds_when_image_inputs_changed_and_records_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.cli import local as local_cli

    calls: List[List[str]] = []

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        calls.append(cmd)
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0, stdout="Docker Compose version v2")
        return _Proc(returncode=0, stdout="started")

    compose = tmp_path / "docker-compose.distributed.yml"
    compose.write_text("services: {}\n")
    (tmp_path / "docker" / "locked").mkdir(parents=True)
    (tmp_path / "docker" / "locked" / "worker.txt").write_text("taskiq==0.12.6\n")
    monkeypatch.setenv("MOTET_COMPOSE_FILE", str(compose))
    monkeypatch.delenv("MOTET_IMAGE_TAG", raising=False)
    monkeypatch.setattr(local_cli, "get_version", lambda: "0.5.0.dev0")
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr("motet_sdk.cli.local._ensure_local_tls_certs", lambda: None)
    monkeypatch.setattr("motet_sdk.cli.local._ensure_device_relay_cert", lambda: None)
    runner = CliRunner()
    assert runner.invoke(local_group, ["up"]).exit_code == 0
    first = [c for c in calls if "up" in c and c[:2] == ["docker", "compose"]][-1]
    assert "--build" in first and (tmp_path / ".motet" / "local-images.inputs").is_file()
    calls.clear()
    assert runner.invoke(local_group, ["up"]).exit_code == 0
    second = [c for c in calls if "up" in c and c[:2] == ["docker", "compose"]][-1]
    assert "--build" not in second  # unchanged since the recorded build


from motet_sdk.cli import local as local_cli  # noqa: E402


def _seat_ps_row(name: str, seat_id: str, stack: str) -> str:
    """One ``docker ps`` row in ``_seat_containers``'s format: name, id, role, tenant, state, status, stack."""
    return "\t".join([name, seat_id, "worker", "acme", "running", "Up 1 minute", stack])


def test_local_down_removes_only_this_stacks_seats(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Another stack's seats on the same daemon stay; this stack's and unlabelled ones go."""
    compose = tmp_path / "docker-compose.distributed.yml"
    compose.write_text("name: motet_dev\nservices: {}\n", encoding="utf-8")
    monkeypatch.setattr("motet_sdk.cli.local._get_compose_file", lambda: compose)
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    rows = "\n".join([
        _seat_ps_row("motet-seat-core_ours", "core_ours", "motet_dev"),
        _seat_ps_row("motet-seat-core_old", "core_old", ""),
        _seat_ps_row("motet-seat-core_theirs", "core_theirs", "s4-probe"),
    ])
    removed: List[str] = []

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        if cmd == ["docker", "compose", "version"]:
            return _Proc(returncode=0)
        if cmd[:2] == ["docker", "ps"]:
            return _Proc(returncode=0, stdout=rows if "label=motet.seat.role" in cmd else "")
        if cmd[:3] == ["docker", "rm", "-f"]:
            removed.append(cmd[3])
        return _Proc(returncode=0)

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr("motet_sdk.cli.local.cleanup_firecracker_seats", lambda: 0)

    result = CliRunner().invoke(local_group, ["down"])

    assert result.exit_code == 0, result.output
    assert removed == ["motet-seat-core_ours", "motet-seat-core_old"]


def test_local_down_removes_this_stacks_workspace_gates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A gated workspace's egress gate has the stack label and no role label; it goes with its seat."""
    compose = tmp_path / "docker-compose.distributed.yml"
    compose.write_text("name: motet_dev\nservices: {}\n", encoding="utf-8")
    monkeypatch.setattr("motet_sdk.cli.local._get_compose_file", lambda: compose)
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    seats = _seat_ps_row("motet-seat-workspace_ab", "workspace_ab", "motet_dev")
    gates = "\n".join(["motet-seat-workspace_ab-gate\tmotet_dev", "motet-seat-workspace_cd-gate\ts4-probe",
                       "motet-seat-workspace_ef-gate\t"])
    removed: List[str] = []

    def _fake_run(cmd: List[str], **_kwargs: Any) -> _Proc:
        if cmd[:2] == ["docker", "ps"]:
            if "label=motet.seat.role" in cmd:
                return _Proc(returncode=0, stdout=seats)
            if "label=motet.seat.gate" in cmd:
                return _Proc(returncode=0, stdout=gates)
            return _Proc(returncode=0)
        if cmd[:3] == ["docker", "rm", "-f"]:
            removed.append(cmd[3])
        return _Proc(returncode=0)

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", _fake_run)
    monkeypatch.setattr("motet_sdk.cli.local.cleanup_firecracker_seats", lambda: 0)

    result = CliRunner().invoke(local_group, ["down"])

    assert result.exit_code == 0, result.output
    assert removed == ["motet-seat-workspace_ab", "motet-seat-workspace_ab-gate", "motet-seat-workspace_ef-gate"]
    assert "Removed 3 of this stack's seat container(s)" in result.output


def test_the_stack_is_compose_project_name_when_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    compose = tmp_path / "docker-compose.distributed.yml"
    compose.write_text("name: motet_dev\n", encoding="utf-8")
    monkeypatch.setattr("motet_sdk.cli.local._get_compose_file", lambda: compose)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "motet_other")
    assert local_cli._compose_project_name() == "motet_other"
    monkeypatch.delenv("COMPOSE_PROJECT_NAME")
    assert local_cli._compose_project_name() == "motet_dev"


def test_a_labelled_seat_is_left_alone_when_the_stack_is_unknown() -> None:
    assert local_cli._ours("", "") and local_cli._ours("motet_dev", "motet_dev")
    assert not local_cli._ours("motet_dev", "") and not local_cli._ours("s4-probe", "motet_dev")


# ---------------------------------------------------------------- outside a clone


def _outside_a_clone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MOTET_COMPOSE_FILE", raising=False)
    monkeypatch.chdir(tmp_path)


def test_no_compose_file_is_found_outside_a_clone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The SDK ships no compose file of its own: outside a clone there is none, in a clone its own is found."""
    _outside_a_clone(monkeypatch, tmp_path)
    assert local_cli.find_compose_file() is None

    (tmp_path / "docker-compose.distributed.yml").write_text("services: {}\n")
    nested = tmp_path / "motet" / "core"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    assert local_cli.find_compose_file() == tmp_path / "docker-compose.distributed.yml"


@pytest.mark.parametrize("command", ["status", "doctor", "up", "down"])
def test_local_commands_outside_a_clone_say_the_stack_runs_from_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    _outside_a_clone(monkeypatch, tmp_path)
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", lambda *a, **k: _Proc(returncode=0, stdout=""))
    out = CliRunner().invoke(local_group, [command])
    assert out.exit_code == 1
    assert "The local stack runs from a clone of the Motet repository" in out.output
    assert "MOTET_COMPOSE_FILE" in out.output
    assert not (tmp_path / "tls").exists()  # nothing is written into a folder that is not a clone


def test_a_compose_file_setting_that_names_no_file_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MOTET_COMPOSE_FILE", str(tmp_path / "gone.yml"))
    # The file is checked after the Compose plugin answers: a machine without docker would stop there.
    monkeypatch.setattr("motet_sdk.cli.local.compose_binary", lambda: ["docker", "compose"])
    out = CliRunner().invoke(local_group, ["status"])
    assert out.exit_code == 1
    assert "MOTET_COMPOSE_FILE names" in out.output and "which is not a file" in out.output



def test_bind_env_keeps_loopback_in_docker_mode(tmp_path: Path) -> None:
    local_cli._ensure_bind_env(tmp_path, "docker")
    assert os.environ["MOTET_BIND_ADDRESS"] == ""
    assert os.environ["MOTET_PREVIEW_RELAY_BIND_ADDRESS"] == ""


def test_bind_env_opens_the_ports_for_firecracker_seats_only_when_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    local_cli._ensure_bind_env(tmp_path, "firecracker")
    assert os.environ["MOTET_BIND_ADDRESS"] == "0.0.0.0"

    monkeypatch.setenv("MOTET_BIND_ADDRESS", "")
    (tmp_path / ".env").write_text('MOTET_BIND_ADDRESS="172.28.0.1"  # the bridge\n', encoding="utf-8")
    local_cli._ensure_bind_env(tmp_path, "firecracker")
    assert os.environ["MOTET_BIND_ADDRESS"] == ""  # Compose reads the person's own from .env


@pytest.mark.parametrize(("engine", "expected"), [("Ubuntu 24.04.3 LTS", "172.17.0.1"), ("Docker Desktop", "")])
def test_bind_env_puts_the_preview_port_on_the_linux_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, engine: str, expected: str
) -> None:
    monkeypatch.setattr(local_cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_cli.subprocess, "run", lambda cmd, **_k: _Proc(
        stdout=engine if cmd[1] == "info" else "172.17.0.1 "))
    local_cli._ensure_bind_env(tmp_path, "docker")
    assert os.environ["MOTET_PREVIEW_RELAY_BIND_ADDRESS"] == expected
    assert os.environ["MOTET_BIND_ADDRESS"] == ""


def _catalog_tree(tmp_path: Path) -> Path:
    """A tree with two sample servers whose Dockerfiles it has, one it lacks, and one pulled from a registry."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "operator_mcp_servers.yaml").write_text("""
services:
  - {service_id: weather, exec_image: "weather:local", x-build: {dockerfile: weather/Dockerfile, context: "."}}
  - {service_id: playwright, exec_image: "playwright:local", x-build: {dockerfile: playwright/Dockerfile, context: "."}}
  - {service_id: private, exec_image: "private:local", x-build: {dockerfile: private/Dockerfile, context: "."}}
  - {service_id: github, exec_image: "ghcr.io/github/github-mcp-server:latest"}
""", encoding="utf-8")
    for name in ("weather", "playwright"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    return tmp_path


def test_local_up_builds_the_sample_servers_images_it_lacks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    built: List[List[str]] = []

    class _Build:
        def __init__(self, cmd: List[str], stdout: Any, **_kwargs: Any) -> None:
            built.append(cmd)
            self._failed = "playwright:local" in cmd
            if self._failed:
                stdout.write("no space left on device")

        def wait(self) -> int:
            return 1 if self._failed else 0

    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", lambda *_a, **_k: _Proc(returncode=1))
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.Popen", _Build)
    missing = local_cli._build_operator_mcp_images(_catalog_tree(tmp_path))
    assert [cmd[cmd.index("-t") + 1] for cmd in built] == ["weather:local", "playwright:local"]
    assert "no space left on device" in missing["playwright"]
    assert "does not include" in missing["private"]
    assert set(missing) == {"playwright", "private"}


def test_local_up_builds_no_sample_image_it_has(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.run", lambda *_a, **_k: _Proc(returncode=0))
    monkeypatch.setattr("motet_sdk.cli.local.subprocess.Popen", lambda *_a, **_k: pytest.fail("built an image it has"))
    assert local_cli._build_operator_mcp_images(_catalog_tree(tmp_path)) == {}
