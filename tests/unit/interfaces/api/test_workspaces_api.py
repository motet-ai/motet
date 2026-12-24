"""
Motet - Workspaces API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    Pins the GET /api/v1/workspaces contract the WorkspacesPage UI
    consumes: the envelope shape (status / config / tenants / workspaces /
    timestamp); each row carries every field the page renders, from the
    seat registry's workspace records, running and hibernated; the default
    sort is last active descending; tenant_id narrows ``workspaces`` but
    not ``tenants``; an unknown tenant is an empty list, not a 404; the
    config block reflects the operator gates; the link's secret never
    appears; the endpoint requires authentication, and a tenant user sees
    only their own tenant and cannot name another. A person's conversation
    lists its own and its skills' workspaces (never a fresh one), another
    person's conversation is a 404, and a reset discards the workspace it
    names as that person, refusing half a skill name and saying why the
    platform could not. A row carries the disk use its workspace last
    reported (used and limit), its last call and when it retires; a
    workspace with no report has none, and a running one retires only
    after it parks.

Dependencies:
    - motet.interfaces.http.app: the full application, driven by TestClient
    - motet.core.distributed.seats.registry: SeatRegistry over
      MemorySeatStore, installed with set_seat_registry
    - motet.core.types.Principal; get_authenticated_principal overridden per test

Usage:
    pytest tests/unit/interfaces/api/test_workspaces_api.py -q

Notes:
    - An autouse fixture overrides get_authenticated_principal with an admin so
      contract assertions stay focused on payload shape; two tests swap in
      a tenant user and one removes the override.
    - _start writes a workspace record with the tuple in ``fields``; _age
      rewrites ``updated_at`` by patching the registry clock.
    - The config block reads MOTET_WORKSPACE_RETIRE_TTL_S.
"""

from __future__ import annotations

import time
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from motet.core.distributed.seats import workspace_usage
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.previews.store import PreviewStore
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.http import app
from tests.fixtures.memory_redis import MemoryRedis

ADMIN = Principal(id="admin-user", roles=["motet-admin"], tenant_id="operator")
ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="tenant-a")
ACME_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="tenant-a")

client = TestClient(app)


@pytest.fixture(autouse=True)
def usage(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """The workspaces' usage reports and the previews on an in-memory Redis."""
    redis = MemoryRedis()
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    monkeypatch.setattr(PreviewStore, "redis", property(lambda self: redis))
    return redis


@pytest.fixture(autouse=True)
def _admin_auth() -> Iterator[None]:
    app.dependency_overrides[get_authenticated_principal] = lambda: ADMIN
    yield
    app.dependency_overrides.pop(get_authenticated_principal, None)


def _start(reg: SeatRegistry, *, seat_id: str, tenant_id: str, conversation_id: str,
           updated_at: float, link: dict | None = None, snapshot_id: str = "") -> None:
    reg.record_start(
        seat_id, role="workspace", tenant_id=tenant_id, host_id="local", owner="core_w1", service_id="python-minimal",
        instance_key=seat_id[-4:], snapshot_id=snapshot_id, link=link,
        fields={"conversation_id": conversation_id, "bundle_id": "reports", "skill_name": "sum", "image_stack": "python-minimal",
                "volume_id": f"ws-{tenant_id}-{seat_id[-4:]}", "image": "reg/acme/reports@sha256:aa"},
    )
    _age(reg, seat_id, updated_at)


def _age(reg: SeatRegistry, seat_id: str, updated_at: float) -> None:
    """Every write stamps ``updated_at`` with the clock, so age a record by writing it at that time."""
    from unittest.mock import patch

    raw, record = reg._load(seat_id)
    assert record is not None
    record.created_at = min(record.created_at, updated_at - 600)
    with patch("motet.core.distributed.seats.registry.time.time", return_value=updated_at):
        assert reg._put(record, expected=raw)


@pytest.fixture()
def registry() -> Iterator[SeatRegistry]:
    """Three workspaces across two tenants: one running, one parked, one on another tenant."""
    reg = SeatRegistry(MemorySeatStore())
    now = time.time()
    _start(reg, seat_id="workspace_aaaa", tenant_id="tenant-a", conversation_id="conv-1", updated_at=now - 5,
           link={"host": "motet-seat-workspace_aaaa", "port": 7788, "secret": "s3cr3t"}, snapshot_id="motet-seat-workspace_aaaa")
    _start(reg, seat_id="workspace_bbbb", tenant_id="tenant-a", conversation_id="conv-2", updated_at=now - 50,
           link={"host": "10.77.8.2", "port": 7788, "secret": "s3cr3t"})
    reg.record_release("workspace_bbbb", "hibernated", snapshot_id="workspace-ws-tenant-a-bbbb-1790170067")
    _age(reg, "workspace_bbbb", now - 50)
    _start(reg, seat_id="workspace_cccc", tenant_id="tenant-b", conversation_id="conv-x", updated_at=now - 200)
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def test_envelope_shape_pins_fe_contract(registry) -> None:
    r = client.get("/api/v1/workspaces")
    assert r.status_code == 200, r.text
    body = r.json()
    for key in ("status", "config", "tenants", "workspaces", "timestamp"):
        assert key in body, f"missing envelope key {key!r}: {body!r}"
    assert body["status"] == "success"


def test_a_row_carries_every_fe_field_and_never_the_secret(registry) -> None:
    body = client.get("/api/v1/workspaces").json()
    rows = {row["seat_id"]: row for row in body["workspaces"]}
    running = rows["workspace_aaaa"]
    for key in ("tenant_id", "conversation_id", "bundle_id", "skill_name", "image_stack", "seat_id", "state", "image",
                "volume_id", "snapshot_id", "endpoint", "owner", "created_at", "last_active_at", "idle_seconds"):
        assert key in running, key
    assert running["state"] == "running" and running["endpoint"] == "motet-seat-workspace_aaaa:7788" and running["owner"] == "core_w1"
    assert running["volume_id"] == "ws-tenant-a-aaaa" and running["image"] == "reg/acme/reports@sha256:aa" and running["idle_seconds"] >= 0
    parked = rows["workspace_bbbb"]
    assert parked["state"] == "hibernated" and parked["endpoint"] is None and "mode" not in parked
    assert parked["snapshot_id"] == "workspace-ws-tenant-a-bbbb-1790170067"
    assert "s3cr3t" not in client.get("/api/v1/workspaces").text


def test_a_row_carries_its_reported_use_last_call_and_retire_time(registry, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_WORKSPACE_RETIRE_TTL_S", "86400")
    workspace_usage.note_usage("tenant-a", "workspace_bbbb", {"used_bytes": 3 << 30, "total_bytes": 5 << 30}, now=1234.5)
    rows = {row["seat_id"]: row for row in client.get("/api/v1/workspaces").json()["workspaces"]}
    parked = rows["workspace_bbbb"]
    assert (parked["used_bytes"], parked["limit_bytes"], parked["last_call_at"]) == (3 << 30, 5 << 30, 1234.5)
    assert parked["retires_at"] == pytest.approx(parked["last_active_at"] + 86400)  # a TTL after it parked
    running = rows["workspace_aaaa"]
    assert running["used_bytes"] is None and running["last_call_at"] is None  # no call has reported yet
    assert running["retires_at"] is None  # it parks when idle first


def test_the_operator_sees_each_hosts_held_volumes_and_each_tenants_storage(registry, monkeypatch) -> None:
    from motet.core.distributed.seats.registry import SeatHost
    from motet.core.tenancy import tenant_domains

    monkeypatch.setattr(tenant_domains, "get_tenant_domain", lambda tid: tenant_domains.TenantDomainRecord(
        tenant_id=tid, workspace_storage_gib=10))
    registry.upsert_host(SeatHost(host_id="local", agent_url="http://local:9400"))
    registry.record_observation("local", {"volume_bytes": {"ws-tenant-a-aaaa": 700 << 20, "ws-other": 1 << 20}})
    workspace_usage.note_usage("tenant-a", "workspace_aaaa", {"used_bytes": 3 << 30, "total_bytes": 5 << 30})
    workspace_usage.note_usage("tenant-a", "workspace_bbbb", {"used_bytes": 1 << 30, "total_bytes": 5 << 30})
    body = client.get("/api/v1/workspaces").json()
    rows = {row["seat_id"]: row for row in body["workspaces"]}
    assert rows["workspace_aaaa"]["host_id"] == "local" and rows["workspace_aaaa"]["held_bytes"] == 700 << 20
    assert rows["workspace_bbbb"]["held_bytes"] is None  # the host holds no volume of that name
    assert body["hosts"] == {"local": {"volumes": 2, "held_bytes": (700 << 20) + (1 << 20)}}
    assert body["storage"]["tenant-a"] == {"used_bytes": 4 << 30, "storage_bytes": 10 << 30}
    # A tenant admin sees its own storage and no host.
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_ADMIN
    own = client.get("/api/v1/workspaces").json()
    assert own["hosts"] == {} and set(own["storage"]) == {"tenant-a"}


def test_default_sort_is_last_active_descending(registry) -> None:
    body = client.get("/api/v1/workspaces").json()
    assert [row["seat_id"] for row in body["workspaces"]] == ["workspace_aaaa", "workspace_bbbb", "workspace_cccc"]


def test_tenant_filter_narrows_workspaces_but_not_tenants_map(registry) -> None:
    body = client.get("/api/v1/workspaces", params={"tenant_id": "tenant-a"}).json()
    assert {row["tenant_id"] for row in body["workspaces"]} == {"tenant-a"} and len(body["workspaces"]) == 2
    assert body["tenants"] == {"tenant-a": 2, "tenant-b": 1}


def test_a_row_names_the_accounts_its_workspace_was_given_and_none_otherwise(registry) -> None:
    registry.set_fields("workspace_aaaa", {"accounts": "github,linear"})
    registry.set_fields("workspace_bbbb", {"accounts": "-"})  # had some once, has none now
    rows = {w["seat_id"]: w for w in client.get("/api/v1/workspaces").json()["workspaces"]}
    assert rows["workspace_aaaa"]["accounts"] == ["github", "linear"]
    assert rows["workspace_bbbb"]["accounts"] == [] and rows["workspace_cccc"]["accounts"] == []


def test_unknown_tenant_returns_empty_list_not_404(registry) -> None:
    r = client.get("/api/v1/workspaces", params={"tenant_id": "nobody"})
    assert r.status_code == 200 and r.json()["workspaces"] == []


def test_config_block_reflects_the_retire_ttl(monkeypatch, registry) -> None:
    monkeypatch.setenv("MOTET_WORKSPACE_RETIRE_TTL_S", "3600")
    config = client.get("/api/v1/workspaces").json()["config"]
    assert config == {"retire_ttl_seconds": 3600}
    monkeypatch.delenv("MOTET_WORKSPACE_RETIRE_TTL_S", raising=False)
    config = client.get("/api/v1/workspaces").json()["config"]
    assert config == {"retire_ttl_seconds": 7 * 24 * 3600}


def test_endpoint_requires_auth(registry) -> None:
    app.dependency_overrides.pop(get_authenticated_principal, None)
    r = client.get("/api/v1/workspaces")
    assert r.status_code in (401, 403)


def test_a_tenant_admin_cannot_name_another_tenant(registry) -> None:
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_ADMIN
    r = client.get("/api/v1/workspaces", params={"tenant_id": "tenant-b"})
    assert r.status_code == 403


def test_a_tenant_admin_sees_only_its_own_tenant(registry) -> None:
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_ADMIN
    body = client.get("/api/v1/workspaces").json()
    assert {row["tenant_id"] for row in body["workspaces"]} == {"tenant-a"} and body["tenants"] == {"tenant-a": 2}


def test_a_member_does_not_list_the_organizations_workspaces(registry) -> None:
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_USER
    r = client.get("/api/v1/workspaces")
    assert r.status_code == 403, r.text


# --- one conversation's workspaces, and the person's reset ---


@pytest.fixture()
def owner(monkeypatch):
    """ACME_USER owns conv-1 only; the ownership checks made are recorded."""
    from motet.core.conversations import ownership

    checks = []

    def _authorize(*, project_id, tenant_id, principal_id, conversation_id, bind_if_unclaimed):
        checks.append((tenant_id, principal_id, conversation_id, bind_if_unclaimed))
        if conversation_id != "conv-1":
            raise ownership.ConversationAccessDenied(conversation_id=conversation_id)

    monkeypatch.setattr(ownership, "authorize_conversation_access_sync", _authorize)
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_USER
    return checks


def test_a_conversation_lists_its_own_and_its_skills_workspaces_never_a_fresh_one(registry, owner) -> None:
    registry.record_start("workspace_dddd", role="workspace", tenant_id="tenant-a", host_id="local", owner="core_w1",
                          service_id="code", instance_key="dddd",
                          fields={"conversation_id": "conv-1", "bundle_id": "", "skill_name": "", "volume_id": "v"})
    registry.record_start("workspace_eeee", role="workspace", tenant_id="tenant-a", host_id="local", owner="core_w1",
                          service_id="code", instance_key="eeee",
                          fields={"conversation_id": "conv-1", "call_id": "cmd-9", "volume_id": "v2"})
    r = client.get("/api/v1/workspaces/conversations/conv-1")
    assert r.status_code == 200, r.text
    rows = r.json()["workspaces"]
    assert [(w["kind"], w["bundle_id"], w["skill_name"]) for w in rows] == [
        ("conversation", "", ""), ("skill", "reports", "sum")]
    assert owner == [("tenant-a", "acme-user", "conv-1", False)]


def test_a_conversation_workspace_shows_its_use_end_programs_and_open_previews(registry, owner, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_WORKSPACE_RETIRE_TTL_S", "86400")
    registry.record_start("workspace_dddd", role="workspace", tenant_id="tenant-a", host_id="local", owner="core_w1",
                          service_id="code", instance_key="dddd",
                          fields={"conversation_id": "conv-1", "bundle_id": "", "skill_name": "", "volume_id": "v"})
    workspace_usage.note_usage("tenant-a", "workspace_dddd", {"used_bytes": 1 << 30, "total_bytes": 5 << 30},
                               running=["web"], now=1000.0)
    store = PreviewStore()
    shown = store.create(tenant_id="tenant-a", project_id="default", conversation_id="conv-1", owner_id="acme-user",
                         process="web", port=5173)[0]
    closed = store.create(tenant_id="tenant-a", project_id="default", conversation_id="conv-1", owner_id="acme-user",
                          process="api", port=8000)[0]
    store.end("tenant-a", closed.id, "closed")
    rows = {w["kind"]: w for w in client.get("/api/v1/workspaces/conversations/conv-1").json()["workspaces"]}
    own = rows["conversation"]
    assert (own["used_bytes"], own["limit_bytes"], own["last_call_at"], own["running"]) == (1 << 30, 5 << 30, 1000.0, ["web"])
    assert own["retires_at"] is None  # running: it parks when idle first
    assert own["previews"] == [{"id": shown.id, "process": "web", "port": 5173, "live": False}]  # the closed one is not open
    skill = rows["skill"]  # no report yet; a skill workspace shows no previews
    assert skill["used_bytes"] is None and skill["running"] == [] and skill["previews"] == []


def test_another_persons_conversation_is_a_404(registry, owner) -> None:
    assert client.get("/api/v1/workspaces/conversations/conv-2").status_code == 404
    assert client.post("/api/v1/workspaces/conversations/conv-2/reset", json={}).status_code == 404


def test_a_reset_discards_the_named_workspace_as_the_person(registry, owner, monkeypatch) -> None:
    from motet.core.execution import workspace_seat_client

    resets = []
    monkeypatch.setattr(workspace_seat_client, "reset_workspace", lambda **kw: resets.append(kw))
    r = client.post("/api/v1/workspaces/conversations/conv-1/reset", json={"bundle_id": "reports", "skill_name": "sum"})
    assert r.status_code == 200, r.text
    assert r.json() == {"conversation_id": "conv-1", "kind": "skill", "bundle_id": "reports", "skill_name": "sum",
                        "reset": True}
    assert resets == [{"tenant_id": "tenant-a", "conversation_id": "conv-1", "bundle_id": "reports", "skill_name": "sum",
                       "identity": {"project_id": "default", "principal_id": "acme-user"}}]
    assert client.post("/api/v1/workspaces/conversations/conv-1/reset", json={}).json()["kind"] == "conversation"


def test_a_reset_naming_half_a_skill_or_failing_on_the_platform_says_why(registry, owner, monkeypatch) -> None:
    from motet.core.execution import workspace_seat_client

    r = client.post("/api/v1/workspaces/conversations/conv-1/reset", json={"skill_name": "sum"})
    assert r.status_code == 400

    def _fail(**_kw):
        raise RuntimeError("the workspace could not be reset: volume held")

    monkeypatch.setattr(workspace_seat_client, "reset_workspace", _fail)
    r = client.post("/api/v1/workspaces/conversations/conv-1/reset", json={})
    assert r.status_code == 502 and "volume held" in r.json()["detail"]
