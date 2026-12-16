"""
Motet - Bundle Lifecycle Hook Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    ``@motet.on_hibernate`` / ``@motet.on_wake`` hooks run in a bundle's
    process, through the runners the process manager registers.
    ``run_bundle_hooks`` reports what every runner reports (ran, failed,
    timed out), passes each the hook timeout, and reports a runner that
    raises without stopping the rest; a runner registers once; startup
    catch-up runs the wake hooks and a notice-driven sync does not; the
    seat's hook runner never raises; the SDK records hooks for
    ``run_hibernate_wake_cycle``.

Dependencies:
    - pytest: test runner
    - motet.core.bundles.lifecycle_hooks: system under test
    - tests/unit/test_bundle_loading: registry isolation fixture

Usage:
    pytest tests/unit/bundles/test_bundle_lifecycle_hooks.py -q

Notes:
    - The runner list is emptied around every test and put back afterwards.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.bundles import lifecycle_hooks as hooks
from tests.unit.test_bundle_loading import isolate_registries  # noqa: F401 - autouse fixture

CALLS: List[Tuple[str, Optional[float]]] = []


@pytest.fixture(autouse=True)
def _no_runners():
    saved = list(hooks._runners)
    hooks._runners.clear()
    CALLS.clear()
    yield
    hooks._runners[:] = saved
    CALLS.clear()


def _runner(report: Dict[str, Any]):
    def run(kind: str, timeout: Optional[float]) -> Dict[str, Any]:
        CALLS.append((kind, timeout))
        return report

    return run


def test_run_bundle_hooks_reports_what_every_runner_reports() -> None:
    hooks.register_hook_runner(_runner({"ran": ["sales:close_pool"], "failed": {}, "timed_out": []}))
    hooks.register_hook_runner(_runner({"ran": ["crm:close"], "failed": {"crm:flush": "RuntimeError: gone"},
                                        "timed_out": ["crm:drain"]}))

    report = hooks.run_bundle_hooks(hooks.HOOK_HIBERNATE, timeout_seconds=0.5)

    assert CALLS == [(hooks.HOOK_HIBERNATE, 0.5), (hooks.HOOK_HIBERNATE, 0.5)]
    assert report["kind"] == hooks.HOOK_HIBERNATE
    assert report["ran"] == ["sales:close_pool", "crm:close"]
    assert report["failed"] == {"crm:flush": "RuntimeError: gone"}
    assert report["timed_out"] == ["crm:drain"]
    assert isinstance(report["seconds"], float)


def test_a_runner_that_raises_is_reported_and_the_rest_still_run() -> None:
    def broken(kind: str, timeout: Optional[float]) -> Dict[str, Any]:
        raise RuntimeError("process gone")

    hooks.register_hook_runner(broken)
    hooks.register_hook_runner(_runner({"ran": ["sales:open_pool"]}))

    report = hooks.run_bundle_hooks(hooks.HOOK_WAKE, timeout_seconds=0.2)

    assert report["failed"] == {"runner:broken": "RuntimeError: process gone"}
    assert report["ran"] == ["sales:open_pool"]
    assert CALLS == [(hooks.HOOK_WAKE, 0.2)]


def test_the_timeout_defaults_to_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hooks.TIMEOUT_ENV, "1.5")
    hooks.register_hook_runner(_runner({}))

    report = hooks.run_bundle_hooks(hooks.HOOK_WAKE)

    assert CALLS == [(hooks.HOOK_WAKE, 1.5)]
    assert report["ran"] == [] and report["failed"] == {} and report["timed_out"] == []


def test_a_runner_registers_once() -> None:
    run = _runner({"ran": ["sales:open_pool"]})
    hooks.register_hook_runner(run)
    hooks.register_hook_runner(run)

    assert hooks.run_bundle_hooks(hooks.HOOK_WAKE)["ran"] == ["sales:open_pool"]
    assert len(CALLS) == 1


def test_startup_catch_up_runs_the_wake_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_reload

    from tests.fixtures.memory_redis import MemoryRedis

    hooks.register_hook_runner(_runner({"ran": ["sales:open_pool"]}))
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: MemoryRedis())
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "w1")
    monkeypatch.setattr(bundle_reload, "_registry_entries", lambda client: [])
    monkeypatch.setattr(bundle_reload, "_sync_owners", lambda client: ["acme"])
    bundle_reload.reset_for_tests()
    bundle_reload.sync_installs("startup")
    assert [kind for kind, _ in CALLS] == [hooks.HOOK_WAKE]
    # A notice-driven sync does not: the bundles were already awake.
    bundle_reload.sync_installs("notice")
    assert [kind for kind, _ in CALLS] == [hooks.HOOK_WAKE]
    bundle_reload.reset_for_tests()


def test_the_seat_hook_runner_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import worker as seat_worker

    def broken(kind: str) -> Any:
        raise RuntimeError("registry gone")

    monkeypatch.setattr(hooks, "run_bundle_hooks", broken)
    seat_worker._run_bundle_hooks("on_hibernate")  # logs, does not raise


def test_the_sdk_records_hooks_for_a_hibernate_wake_cycle() -> None:
    from motet_sdk.motet_namespace import clear_lifecycle_hooks, motet
    from motet_sdk.testing import run_hibernate_wake_cycle

    clear_lifecycle_hooks()
    called_hooks: List[str] = []

    @motet.on_hibernate
    def close() -> None:
        called_hooks.append("close")

    @motet.on_wake()
    async def reopen() -> None:
        called_hooks.append("reopen")

    called = run_hibernate_wake_cycle(clear=True)
    assert called_hooks == ["close", "reopen"]
    assert [n.rsplit(".", 1)[-1] for n in called["on_hibernate"]] == ["close"]
    assert [n.rsplit(".", 1)[-1] for n in called["on_wake"]] == ["reopen"]
