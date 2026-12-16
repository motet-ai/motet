"""
Motet - Declared Schedules Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    An app bundle's ``schedules/<name>.yaml``: the SDK holds each file to its
    shape, the platform's lint refuses what it cannot create (cron, run_as,
    target, a core target's data), and an install reconciles the
    organization's schedules the bundle declared by name: created owned by
    the bundle in the install's project, kept when unchanged (paused or not),
    recreated when changed, cancelled when removed, with the admin's timing
    override and pause kept across an upgrade.

Dependencies:
    - motet_sdk.schedule_files, motet.core.bundles.bundle_lint, motet.core.bundles.declared_schedules
    - the unit conftest's in-memory schedule record (``memory_schedule_record``)

Usage:
    pytest tests/unit/bundles/test_declared_schedules.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator

import pytest
import yaml

from motet.core.bundles import declared_schedules as ds
from motet.core.bundles.bundle_lint import declared_schedule_problems
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import ScheduleFilter, ScheduleStatus
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from motet_sdk.bundle_types import bundle_parts, manifest_problems
from motet_sdk.schedule_files import read_declared_schedules
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

MANIFEST = {"format_version": "1", "type": "app", "namespace": "sales", "name": "sales-app", "version": "1",
            "run_as": ["sales/reporter"], "permissions": {"agents": ["sales.*"]}}
WEEKLY = {"name": "weekly-report", "description": "Monday summary", "target": "core.agent_turn",
          "data": {"agent_id": "sales.assistant", "messages": [{"role": "user", "content": "Summarise the week."}]},
          "when": {"cron": "0 9 * * MON", "timezone": "America/New_York", "max_runs": 52},
          "run_as": "sales/reporter"}


def _files(**schedules: Any) -> Dict[str, Any]:
    files: Dict[str, Any] = {"manifest.yaml": yaml.safe_dump(MANIFEST).encode()}
    for name, body in schedules.items():
        files[f"schedules/{name}.yaml"] = yaml.safe_dump(body).encode()
    return files


def test_a_schedule_file_is_an_app_part_held_to_its_shape() -> None:
    files = _files(**{"weekly-report": WEEKLY})
    assert bundle_parts(files) == {"app": ["schedules/weekly-report.yaml"]}
    [schedule], problems = read_declared_schedules(files)
    assert problems == [] and manifest_problems(MANIFEST, files) == []
    assert (schedule["cron"], schedule["timezone"], schedule["max_runs"], schedule["enabled"]) == (
        "0 9 * * MON", "America/New_York", 52, True)
    bad = {
        "other-name": {**WEEKLY},  # name differs from the file's
        "both": {**WEEKLY, "name": "both", "when": {"cron": "0 9 * * *", "interval_seconds": 600}},
        "short": {**WEEKLY, "name": "short", "when": {"interval_seconds": 5}},
        "zone": {**WEEKLY, "name": "zone", "when": {"cron": "0 9 * * *", "timezone": "Mars/Olympus"}},
        "tool": {**WEEKLY, "name": "tool", "target": "mcp.github.get_me"},
        "extra": {**WEEKLY, "name": "extra", "owner": "x"},
    }
    _, problems = read_declared_schedules(_files(**bad))
    said = " | ".join(problems)
    for expected in ("the file's own name", "one of cron or interval_seconds", "at least 60", "not a time zone",
                     "not a command", "sets owner"):
        assert expected in said, said


def test_the_platform_refuses_a_schedule_it_could_not_create() -> None:
    [ok], _ = read_declared_schedules(_files(**{"weekly-report": WEEKLY}))
    assert declared_schedule_problems(MANIFEST, ok) == []
    checks = {
        "a cron the scheduler cannot read": ({"cron": "61 9 * * *"}, "not a cron expression"),
        "a run_as the manifest does not list": ({"run_as": "sales/other"}, "not one of the manifest's run_as"),
        "another bundle's command": ({"target": "crm.sync"}, "not a core command or a command of a depends_on"),
        "data the target refuses": ({"data": {"agent_id": 3}}, "data does not fit core.agent_turn"),
        "an unknown core command": ({"target": "core.no_such_command"}, "not a core command"),
    }
    for label, (change, said) in checks.items():
        problems = declared_schedule_problems(MANIFEST, {**ok, **change})
        assert any(said in p for p in problems), (label, problems)


@pytest.fixture()
def scheduler(monkeypatch: pytest.MonkeyPatch, memory_schedule_record: Any) -> Iterator[ScheduledCommandManager]:
    redis = MemoryRedis()
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record, storage._redis, storage._encryption_service = None, redis, None
    storage._encrypt_sensitive_fields = lambda data, schedule_id: data
    storage._decrypt_sensitive_fields = lambda data, schedule_id: data
    monkeypatch.setattr("motet.core.orchestration.scheduling.manager.ScheduleStorage", lambda *a, **k: storage)
    granted = lambda **kw: SimpleNamespace(release_sync=lambda: True)  # noqa: E731
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", granted)
    yield ScheduledCommandManager()


def _rows(manager: ScheduledCommandManager) -> Dict[str, Any]:
    out = {}
    for s in manager.list_schedules(ScheduleFilter(tenant_id="acme", limit=None)):
        if s.status in (ScheduleStatus.ACTIVE, ScheduleStatus.PAUSED):
            out[ds._context(s)[ds.DECLARED_NAME_KEY]] = s
    return out


def test_an_install_creates_keeps_updates_and_cancels_the_bundles_schedules_by_name(
        scheduler: ScheduledCommandManager) -> None:
    [weekly], _ = read_declared_schedules(_files(**{"weekly-report": WEEKLY}))
    nightly = {**weekly, "name": "nightly", "cron": "0 2 * * *", "timezone": None, "enabled": False}
    report = ds.reconcile("acme", "sales-app", [weekly, nightly], namespace="sales", project_id="prod")
    assert sorted(report["created"]) == ["nightly", "weekly-report"] and report["failed"] == {}
    rows = _rows(scheduler)
    first = rows["weekly-report"]
    assert (first.project_id, first.created_by, first.timezone) == ("prod", "sales/reporter", "America/New_York")
    assert first.next_execution_at.astimezone(timezone.utc).hour in (13, 14)  # 09:00 in New York
    assert rows["nightly"].status == ScheduleStatus.PAUSED  # enabled: false installs it paused

    again = ds.reconcile("acme", "sales-app", [weekly, nightly], namespace="sales", project_id="prod")
    assert sorted(again["kept"]) == ["nightly", "weekly-report"]
    assert _rows(scheduler)["weekly-report"].schedule_id == first.schedule_id

    changed = {**weekly, "cron": "0 10 * * MON"}
    upgrade = ds.reconcile("acme", "sales-app", [changed], namespace="sales", project_id="prod")
    assert upgrade["updated"] == ["weekly-report"] and upgrade["cancelled"] == ["nightly"]
    rows = _rows(scheduler)
    assert list(rows) == ["weekly-report"] and rows["weekly-report"].schedule_id != first.schedule_id

    assert ds.reconcile("acme", "sales-app", [])["cancelled"] == ["weekly-report"] and _rows(scheduler) == {}


def test_the_admins_timing_and_pause_survive_an_upgrade(scheduler: ScheduledCommandManager) -> None:
    [weekly], _ = read_declared_schedules(_files(**{"weekly-report": WEEKLY}))
    overrides = {"weekly-report": {"interval_seconds": 3600, "paused": True}}
    ds.reconcile("acme", "sales-app", [weekly], namespace="sales", overrides=overrides)
    row = _rows(scheduler)["weekly-report"]
    assert (row.cron_expression, row.interval_seconds, row.status) == (None, 3600, ScheduleStatus.PAUSED)
    newer = {**weekly, "description": "New words, same schedule"}
    report = ds.reconcile("acme", "sales-app", [newer], namespace="sales", overrides=overrides)
    assert report["kept"] == ["weekly-report"]
    assert _rows(scheduler)["weekly-report"].status == ScheduleStatus.PAUSED
    assert ds.effective(weekly, {"timezone": "Europe/Paris"})["timezone"] == "Europe/Paris"
    assert ds.fingerprint(weekly, "default") != ds.fingerprint(weekly, "prod")
    assert isinstance(datetime.now(timezone.utc), datetime)


def test_an_organization_changes_only_the_timing_and_pause_of_a_declared_schedule() -> None:
    from motet.core.bundles.deploy import override_problems

    [weekly], _ = read_declared_schedules(_files(**{"weekly-report": WEEKLY}))
    assert override_problems([weekly], {"weekly-report": {"cron": "0 8 * * MON", "timezone": "Europe/Paris",
                                                          "paused": True}}) == []
    said = " | ".join(override_problems([weekly], {
        "nightly": {"paused": True},
        "weekly-report": {"cron": "0 8 * * MON", "interval_seconds": 600, "target": "core.x", "timezone": "Paris"},
    }))
    for expected in ("not one of the package's declared schedules", "only the timing and paused",
                     "one of cron or interval_seconds", "not a time zone"):
        assert expected in said, said


def test_the_routes_show_and_save_the_organizations_choices(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.core.types import Principal
    from motet.interfaces.api.v1.deploy import get_current_principal
    from motet.interfaces.api.v1 import deploy as deploy_api

    sent: list = []

    async def invoke(command: Any) -> Dict[str, Any]:
        sent.append(command.data)
        return {"status": "completed", "result": {"status": "success", "data": {"reconciled": {"kept": ["weekly-report"]}}}}

    monkeypatch.setattr(deploy_api, "_invoke_async", invoke)
    monkeypatch.setattr(deploy_api, "_declared_schedules_view", lambda tenant, bundle: {
        "bundle_id": bundle, "tenant_id": tenant, "project": "default", "schedules": []})
    app = FastAPI()
    app.include_router(deploy_api.router)
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="acme-admin", roles=["user", "tenant-admin"], tenant_id="acme")
    client = TestClient(app)
    assert client.get("/api/v1/deploy/sales-app/schedules").json()["tenant_id"] == "acme"
    got = client.put("/api/v1/deploy/sales-app/schedules",
                     json={"project": "prod", "overrides": {"weekly-report": {"paused": True}}})
    assert got.status_code == 200, got.json()
    assert got.json()["reconciled"] == {"kept": ["weekly-report"]}
    assert (sent[0].tenant_id, sent[0].project, sent[0].overrides) == ("acme", "prod",
                                                                      {"weekly-report": {"paused": True}})


def test_the_cli_lists_and_changes_the_declared_schedules(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from motet_sdk.cli.deploy import deploy_group

    view = {"bundle_id": "sales-app", "tenant_id": "acme", "project": "default", "schedules": [
        {"name": "weekly-report", "target": "core.agent_turn", "cron": "0 9 * * MON", "timezone": "America/New_York",
         "override": {}, "status": "active", "next_run": "2026-11-09T14:00:00+00:00"}]}
    sent: list = []

    class _Resp:
        def __init__(self, data: Any) -> None:
            self._data = data

        def json(self) -> Any:
            return self._data

    def fake(method: str, url: str, **kwargs: Any) -> Any:
        sent.append((method, kwargs.get("json")))
        return _Resp(view)

    monkeypatch.setattr("motet_sdk.cli.deploy.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.deploy.get_api_headers", lambda: {})
    listed = CliRunner().invoke(deploy_group, ["schedules", "sales-app", "--api-url", "http://x"])
    assert listed.exit_code == 0 and "weekly-report" in listed.output and "America/New_York" in listed.output
    changed = CliRunner().invoke(deploy_group, ["schedules", "sales-app", "--project", "prod", "--pause",
                                                "weekly-report", "--cron", "weekly-report=0 8 * * MON",
                                                "--api-url", "http://x"])
    assert changed.exit_code == 0, changed.output
    assert sent[-1] == ("PUT", {"project": "prod", "overrides": {"weekly-report": {"paused": True,
                                                                                    "cron": "0 8 * * MON"}}})
