"""
Motet - Health API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``GET /api/v1/health`` and ``/health/agents``: an organization's admin
    reads its own, a member is refused, a platform admin names an
    organization (and that read goes on the audit record) or is asked to
    pick one, and the summary carries the record's agents, runs, the
    waiting approvals and what needs the admin; the admin lists who must
    reconnect a service. The record reads are stubbed; their SQL is tested
    on Postgres in tests/integration/test_audit_health_postgres.py.

Dependencies:
    - motet.interfaces.api.v1.health (through TestClient)

Usage:
    pytest tests/unit/interfaces/api/test_health_api.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

ADA = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Project-Id": "default"}
ADMIN = {**ADA, "X-Principal-Id": "admin", "X-Roles": "tenant-admin"}
ROOT = {"X-Principal-Id": "root", "X-Tenant-Id": "operator", "X-Project-Id": "default", "X-Roles": "motet-admin"}

RUNS = {"total": 12, "failed": 2, "by_cause": {"agents": 0, "tools": 2, "files": 0, "handlers": 0, "other": 0},
        "starts": 5, "start_failures": 0}
AGENTS = [{"agent_id": "core.default", "turns": 10, "failed": 1, "median_reply_seconds": 2.5}]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Iterator[Any]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    monkeypatch.setenv("MOTET_AUDIT_READ_DATABASE_URL", "postgresql://audit")
    for tenant in ("acme", "globex", "operator"):
        memory_records["tenant"].seed(tenant)
    calls: List[tuple] = []
    noted: List[tuple] = []

    def _agents(tenant_id: str, since: Any, *, admin: bool) -> List[Dict[str, Any]]:
        calls.append(("agents", tenant_id, admin))
        return AGENTS

    def _runs(tenant_id: str, since: Any, *, admin: bool) -> Dict[str, Any]:
        calls.append(("runs", tenant_id, admin))
        return RUNS

    monkeypatch.setattr("motet.core.audit.health.agent_stats", _agents)
    monkeypatch.setattr("motet.core.audit.health.organization_health",
                        lambda tenant_id, since, *, admin: (_agents(tenant_id, since, admin=admin),
                                                            _runs(tenant_id, since, admin=admin)))
    monkeypatch.setattr("motet.core.oversight.approvals.get_approval_record",
                        lambda: SimpleNamespace(count_pending=lambda tenant_id: 3))
    from motet.interfaces.api.v1 import health as health_api

    monkeypatch.setattr(health_api, "_attention", lambda tenant_id: [
        health_api.Attention(kind="connection", name="github", state="needs_reconnect", count=2)])
    monkeypatch.setattr("motet.core.security.connection_health.needs_reconnect", lambda tenant_id: [
        {"server_id": "github", "project_id": "default", "principal_id": "ada", "since": 1.0,
         "reason": "refresh_refused"}])
    monkeypatch.setattr("motet.core.audit.reader.record_admin_read",
                        lambda principal_id, tenant_id, command_type: noted.append((principal_id, tenant_id, command_type)))
    from motet.interfaces.http import create_app

    yield SimpleNamespace(http=TestClient(create_app()), calls=calls, noted=noted)


def test_an_admin_reads_its_organizations_health(client: Any) -> None:
    body = client.http.get("/api/v1/health", headers=ADMIN).json()
    assert body["tenant_id"] == "acme" and body["approvals_waiting"] == 3
    assert body["runs"] == RUNS and body["agents"] == AGENTS
    assert body["attention"] == [{"kind": "connection", "name": "github", "state": "needs_reconnect", "count": 2,
                                  "detail": ""}]
    assert ("runs", "acme", False) in client.calls and client.noted == []


def test_a_member_is_refused(client: Any) -> None:
    assert client.http.get("/api/v1/health", headers=ADA).status_code == 403
    assert client.http.get("/api/v1/health/agents", headers=ADA).status_code == 403
    assert client.http.get("/api/v1/health", headers=ADMIN, params={"tenant_id": "globex"}).status_code == 403


def test_a_platform_admin_names_an_organization_and_the_read_is_recorded(client: Any) -> None:
    assert client.http.get("/api/v1/health", headers=ROOT).status_code == 400
    body = client.http.get("/api/v1/health/agents", headers=ROOT, params={"tenant_id": "globex", "hours": 48}).json()
    assert body["tenant_id"] == "globex" and body["agents"] == AGENTS
    assert ("agents", "globex", True) in client.calls
    assert client.noted == [("root", "globex", "api.health_read")]


def test_a_record_that_cannot_be_read_is_a_503(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("postgres down")

    monkeypatch.setattr("motet.core.audit.health.organization_health", _down)
    assert client.http.get("/api/v1/health", headers=ADMIN).status_code == 503


def test_an_admin_lists_who_must_reconnect_and_a_member_cannot(client: Any) -> None:
    body = client.http.get("/api/v1/health/connections", headers=ADMIN).json()
    assert [(c["server_id"], c["principal_id"], c["reason"]) for c in body["connections"]] == [
        ("github", "ada", "refresh_refused")]
    assert client.http.get("/api/v1/health/connections", headers=ADA).status_code == 403


def test_attention_lists_only_what_the_admin_can_act_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp.server_control import MCPServiceStatus
    from motet.interfaces.api.v1 import health as health_api

    def _server(name: str, status: str, error: str = "", disabled: bool = False) -> MCPServiceStatus:
        return MCPServiceStatus(service_id=name, status=status, healthy=False,
                                transport="http", instance_count=0, last_error=error, updated_at=1.0, disabled=disabled)

    monkeypatch.setattr("motet.core.security.connection_health.needs_reconnect", lambda tenant_id: [
        *({"server_id": "github", "principal_id": p} for p in ("ada", "bob")),
        {"server_id": "org_supabase", "principal_id": "ada"}])
    # A remote server's sign-in is named by its server, as the admin added it.
    monkeypatch.setattr("motet.core.security.lockbox_services.own_server",
                        lambda entry, tenant_id: "supabase" if entry == "org_supabase" else "")
    monkeypatch.setattr("motet.interfaces.api.v1.mcp.organization_statuses", lambda tenant_id: [
        _server("github", "not_started"), _server("jira", "failed", "connect refused\n  Traceback"),
        _server("weather", "running"), _server("old", "failed", disabled=True)])
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: object())
    monkeypatch.setattr("motet.core.bundles.bundle_registry_ops._list_all_bundles", lambda redis, tenant_id: [
        {"bundle_id": "sales", "bundle_version": "v2"}, {"bundle_id": "notes", "bundle_version": "v1"}])
    reports = {"sales": {"w1": {"bundle_version": "v2", "status": "failed", "error": "ImportError: x"}},
               "notes": {"w1": {"bundle_version": "v1", "status": "loaded"}}}
    monkeypatch.setattr("motet.core.bundles.registry_views.worker_states",
                        lambda redis, bundle_ids, tenant_id: {b: reports[b] for b in bundle_ids})
    monkeypatch.setattr("motet.core.mcp.tenant_server_admin.tenant_servers", lambda tenant_id: [
        {"server_id": "linear", "changes": {"new": ["archive"], "schema_changed": ["create", "archive"]}},
        {"server_id": "notion", "changes": None}])
    items = [(a.kind, a.name, a.state, a.count, a.detail) for a in health_api._attention("acme")]
    assert items == [
        ("connection", "github", "needs_reconnect", 2, ""),
        ("connection", "supabase", "needs_reconnect", 1, ""),
        ("mcp_server", "jira", "failed", 1, "connect refused"),
        ("mcp_server", "linear", "tool_changes", 2, "1 new, 2 schema changed"),
        ("bundle", "sales", "failed", 1, "ImportError: x"),
    ]


def test_attention_names_refusals_at_the_seat_budget_and_packages_that_need_a_larger_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from motet.interfaces.api.v1 import health as health_api

    monkeypatch.setattr("motet.core.distributed.seats.seat_budget.recent_refusals", lambda tenant_id, since, limit: [
        {"role": "mcp_server", "what": "playwright", "valkey_class": "medium"}, {"role": "workspace", "what": ""}])
    rows = [
        {"role": "bundle", "package": "sales", "size_class": "medium", "peak_mib": 490, "oom_kills": 0},  # 96% of 512
        {"role": "mcp_server", "package": "playwright", "size_class": "large", "peak_mib": 900, "oom_kills": 3},
        {"role": "mcp_server", "package": "weather", "size_class": "small", "peak_mib": 120, "oom_kills": 0},
        {"role": "bundle", "package": "big", "size_class": "xlarge", "peak_mib": None, "oom_kills": 1},
    ]
    monkeypatch.setattr("motet.core.cost.get_cost_tracking_service",
                        lambda: SimpleNamespace(get_seat_packages=lambda tenant_id, start, days: rows))
    items = [(a.kind, a.name, a.state, a.count, a.detail) for a in health_api._seat_attention("acme")]
    assert items == [
        ("seat_budget", "", "refused", 2, "last: mcp server for playwright; its Valkey has grown to medium"),
        ("package_size", "sales", "near_limit", 1, "uses 96% of medium at peak; raise it to large"),
        ("package_size", "playwright", "out_of_memory", 3, "uses 44% of large at peak; raise it to xlarge"),
        ("package_size", "big", "out_of_memory", 1, "it is at the largest class"),
    ]


def test_seat_attention_that_cannot_be_read_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.v1 import health as health_api

    def _down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("record down")

    monkeypatch.setattr("motet.core.distributed.seats.seat_budget.recent_refusals", _down)
    monkeypatch.setattr("motet.core.cost.get_cost_tracking_service", _down)
    assert health_api._seat_attention("acme") == []
