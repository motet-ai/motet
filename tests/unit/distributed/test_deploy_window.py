"""
Motet - Deploy window: the sleeping tenants a deploy woke (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    The first deploy step opens the window with the tenants asleep then; a
    later step leaves it. The report splits the wakes of those tenants into
    the deploy's own (the installed-bundles check, the migration catch-up) and
    the rest, names a tenant awake with no wake logged, ignores wakes
    before the window and tenants that were awake, and closes the window.
    The deployer opens it with a script of its own (the platform container
    may be an older build): run against the platform Valkey, it writes the
    window the runtime reads, and the two halves agree on the key and the
    markers. The deployer's lines name each tenant woken by the deploy.

Dependencies:
    - motet.core.distributed.deploy_window, motet.core.distributed.tenant_valkey_sleep (the wake log)
    - hosting.deployer.deploy_window (the opener script, the report's lines)
    - tests.fixtures.memory_redis.MemoryRedis (the platform Valkey)

Usage:
    pytest tests/unit/distributed/test_deploy_window.py -q
"""

from __future__ import annotations

import contextlib
import io
import json
import time
from typing import Any, Dict

import pytest

from hosting.deployer import deploy_window as deployer_window
from motet.core.distributed import deploy_window as dw
from motet.core.distributed import tenant_valkey_sleep as sleep
from motet.core.distributed import tenant_valkeys as tv
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    redis = MemoryRedis()
    monkeypatch.setattr(tv, "_platform", lambda: redis)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
    return redis


def _woke(tenant: str, cause: str) -> None:
    sleep.record_wake(tenant, cause, 0.4)


def test_a_deploy_that_wakes_only_on_purpose_names_no_one(platform: MemoryRedis) -> None:
    platform.sadd(sleep.ASLEEP_KEY, "acme", "byok-test", "examples")
    assert dw.open_window("deploy-app")["created"]
    assert not dw.open_window("enable-firecracker")["created"]  # a later step keeps the first's start
    _woke("acme", "base_check")  # holds, wakes, checks, re-sleeps
    _woke("examples", "migration_catch_up")
    report = dw.report()
    assert report["window"]["step"] == "deploy-app" and report["named"] == [] and not report["unexpected"]
    assert [(w["tenant_id"], w["cause"]) for w in report["deliberate"]] == [("acme", "base_check"),
                                                                            ("examples", "migration_catch_up")]
    assert report["asleep_before"] == report["asleep_now"] == ["acme", "byok-test", "examples"]


def test_the_report_names_each_tenant_the_deploy_woke_and_why(platform: MemoryRedis) -> None:
    """dev-ovh, 2026-11-06: byok-test and examples woken through the gateway at the platform's restart."""
    platform.sadd(sleep.ASLEEP_KEY, "acme", "byok-test", "examples", "initech")
    _woke("byok-test", "wake_request")  # before the window: not the deploy's
    time.sleep(0.002)
    dw.open_window("deploy-app", now=time.time())
    _woke("byok-test", "wake_request")
    _woke("acme", "bundle_reaudit")
    _woke("globex", "wake_request")  # awake when the deploy began: not counted
    platform.srem(sleep.ASLEEP_KEY, "byok-test", "acme", "examples")  # examples: started by a path that logs nothing
    report = dw.report(close=True)
    assert [(w["tenant_id"], w["cause"]) for w in report["unexpected"]] == [("byok-test", "wake_request"),
                                                                            ("acme", "bundle_reaudit")]
    assert report["awake_unlogged"] == ["examples"]
    assert report["named"] == ["acme", "byok-test", "examples"]
    assert report["closed"] and dw.read_window() is None
    assert dw.report()["window"] is None  # closed: the next deploy opens its own


def test_the_command_line_prints_its_marker(platform: MemoryRedis) -> None:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert dw.main(["open", "add-seat-host"]) == 0
        assert dw.main(["report", "--close"]) == 0
        assert dw.main(["report", "--now"]) == 2
    lines = out.getvalue().splitlines()
    assert lines[0].startswith(f"{dw.OPEN_MARKER} ") and json.loads(lines[0].split(" ", 1)[1])["created"]
    assert lines[1].startswith(f"{dw.REPORT_MARKER} ") and json.loads(lines[1].split(" ", 1)[1])["closed"]


def test_the_deployers_opener_writes_the_window_the_runtime_reads(platform: MemoryRedis) -> None:
    """The opener runs in the platform container about to be replaced: it uses only the platform client."""
    assert (deployer_window.WINDOW_KEY, deployer_window.OPEN_MARKER, deployer_window.REPORT_MARKER,
            deployer_window.ASLEEP_KEY, deployer_window.WINDOW_TTL_SECONDS) == (
        dw.WINDOW_KEY, dw.OPEN_MARKER, dw.REPORT_MARKER, sleep.ASLEEP_KEY, dw.WINDOW_TTL_SECONDS)
    platform.sadd(sleep.ASLEEP_KEY, "acme")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(deployer_window.open_window_source("deploy-app"), "<opener>", "exec"), {})  # noqa: S102
        exec(compile(deployer_window.open_window_source("enable-firecracker"), "<opener>", "exec"), {})  # noqa: S102
    first, second = (json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines())
    assert first["created"] and not second["created"] and second["window"]["step"] == "deploy-app"
    assert dw.read_window()["asleep"] == ["acme"]


def test_the_deployers_lines_name_each_woken_tenant() -> None:
    report: Dict[str, Any] = {
        "window": {"step": "deploy-app"}, "asleep_before": ["acme", "byok-test"], "asleep_now": ["acme"],
        "deliberate": [{"tenant_id": "acme", "cause": "base_check"}],
        "unexpected": [{"tenant_id": "byok-test", "cause": "wake_request"}], "awake_unlogged": [],
        "named": ["byok-test"]}
    lines = deployer_window.describe_wakes(report)
    assert "Woken on purpose: acme (base_check)." in lines
    assert "WOKEN BY THE DEPLOY WINDOW: byok-test (cause wake_request)." in lines
    clean = {**report, "unexpected": [], "named": []}
    assert deployer_window.describe_wakes(clean)[-1].startswith("No sleeping tenant was woken")
    assert deployer_window.describe_wakes({"window": None, "note": "no deploy window is open"}) == [
        "no deploy window is open"]


def test_a_window_that_cannot_be_opened_does_not_stop_the_deploy(monkeypatch: pytest.MonkeyPatch) -> None:
    from hosting.deployer.ssh_remote import PlatformCommandError

    logged = []
    monkeypatch.setattr(deployer_window, "log", lambda scope, message: logged.append(message))
    monkeypatch.setattr("hosting.deployer.ssh_remote.run_in_platform",
                        lambda *a, **k: (_ for _ in ()).throw(PlatformCommandError("no platform container")))
    assert deployer_window.open_deploy_window(object(), "1.2.3.4", "deploy-app") is None
    assert deployer_window.report_deploy_wakes(object(), "1.2.3.4") is None
    assert "Could not open the deploy window" in logged[0] and "Could not read" in logged[1]
