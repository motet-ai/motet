"""
Motet - Keep-awake API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    The conversation's owner keeps one of its workspaces running, sees it
    in the workspace list and the status, and stops it; anyone else is
    answered 404. A refusal answers its cause with its status (409 with no
    program running, 403 with the setting off, 400 past the cap), and an
    Audit row that cannot be written changes nothing (503). The
    organization's admin lists its workspaces kept running, with the names
    of the people who keep them, and stops one; a member cannot. The
    chat's read says how each workspace's last keep-awake ended, until one
    starts again.

Dependencies:
    - motet.interfaces.api.v1.workspaces: the routes under test
    - motet.core.distributed.seats.keep_awake: the record, over an in-memory Redis
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore
    - tests.fixtures.memory_redis: the tenant's Valkey

Usage:
    pytest tests/unit/interfaces/api/test_keep_awake_api.py -q

Notes:
    - ``owner`` makes ACME_USER the owner of conv-1 only.
    - ``record_api_action`` is replaced by a list; a test appends ``"fail"`` to make the next row fail.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from motet.core.distributed.seats import keep_awake, workspace_usage
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.seats.tenant import workspace_names
from motet.core.tenancy.tenant_domains import TenantDomainRecord
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.http import app
from tests.fixtures.memory_redis import MemoryRedis

ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="tenant-a")
ACME_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="tenant-a")
SEAT = workspace_names(tenant_id="tenant-a", conversation_id="conv-1", bundle_id="", skill_name="")["seat_id"]
PATH = "/api/v1/workspaces/conversations/conv-1/keep-awake"

client = TestClient(app)


@pytest.fixture(autouse=True)
def valkey(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    redis = MemoryRedis()
    monkeypatch.setattr(keep_awake, "_client", lambda: redis)
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    monkeypatch.setattr("motet.core.previews.store.PreviewStore.redis", property(lambda self: redis))
    return redis


@pytest.fixture(autouse=True)
def domain(monkeypatch: pytest.MonkeyPatch) -> Dict[str, TenantDomainRecord]:
    holder = {"record": TenantDomainRecord(tenant_id="tenant-a", status="ready")}
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain", lambda _tid: holder["record"])
    return holder


@pytest.fixture(autouse=True)
def audit(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    rows: List[Any] = []

    def _record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        if rows and rows[-1] == "fail":
            raise RuntimeError("audit down")
        rows.append(envelope)

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _record)
    return rows


@pytest.fixture()
def registry() -> Iterator[SeatRegistry]:
    reg = SeatRegistry(MemorySeatStore())
    reg.record_start(SEAT, role="workspace", tenant_id="tenant-a", host_id="local", owner="core_w1",
                     fields={"conversation_id": "conv-1", "bundle_id": "", "skill_name": "", "volume_id": "v"})
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


@pytest.fixture()
def owner(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from motet.core.conversations import ownership

    def _authorize(*, project_id, tenant_id, principal_id, conversation_id, bind_if_unclaimed):
        if conversation_id != "conv-1" or principal_id != "acme-user":
            raise ownership.ConversationAccessDenied(conversation_id=conversation_id)

    monkeypatch.setattr(ownership, "authorize_conversation_access_sync", _authorize)
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_USER
    yield
    app.dependency_overrides.pop(get_authenticated_principal, None)


def _running(*names: str) -> None:
    workspace_usage.note_usage("tenant-a", SEAT, {"used_bytes": 1, "total_bytes": 2}, running=list(names))


def test_the_owner_keeps_the_chats_workspace_running_sees_it_and_stops_it(registry, owner, audit) -> None:
    _running("train")
    started = client.post(PATH, json={"choice": "4h"})
    assert started.status_code == 200, started.text
    assert (started.json()["seat_id"], started.json()["approved_by"], started.json()["choice"]) == (
        SEAT, "acme-user", "4h")
    listed = client.get("/api/v1/workspaces/conversations/conv-1").json()
    (workspace,) = listed["workspaces"]
    assert workspace["kept_awake_until"] == started.json()["ends_at"] and workspace["kept_awake_choice"] == "4h"
    assert listed["keep_awake"] == {"allowed": True, "cap_seconds": 28800,
                                    "choices": {"1h": 3600, "4h": 14400, "8h": 28800, "until_finished": 28800}}
    status = client.get(PATH).json()
    assert [k["seat_id"] for k in status["kept"]] == [SEAT]
    stopped = client.delete(PATH, params={"bundle_id": "", "skill_name": ""})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["kept"] == []
    assert registry.kept_awake_until([SEAT]) == {}
    assert [row["command_type"] for row in audit] == [keep_awake.STARTED, keep_awake.STOPPED]


def test_only_the_conversations_owner_reaches_its_keep_awake(registry, owner) -> None:
    _running("train")
    assert client.post("/api/v1/workspaces/conversations/conv-2/keep-awake", json={"choice": "1h"}).status_code == 404
    app.dependency_overrides[get_authenticated_principal] = lambda: Principal(
        id="someone-else", roles=["user"], tenant_id="tenant-a")
    assert client.post(PATH, json={"choice": "1h"}).status_code == 404
    assert client.delete(PATH).status_code == 404
    assert registry.kept_awake_until([SEAT]) == {}


def test_a_refused_start_answers_its_cause(registry, owner, domain, audit) -> None:
    assert client.post(PATH, json={"choice": "1h"}).status_code == 409  # no program running
    _running("train")
    past_cap = client.post(PATH, json={"duration_seconds": 9 * 3600})
    assert past_cap.status_code == 400 and "at most 8 hours" in past_cap.json()["detail"]
    assert client.post(PATH, json={"choice": "1h", "duration_seconds": 3600}).status_code == 400
    assert client.post(PATH, json={"bundle_id": "acme", "skill_name": "pdf", "choice": "1h"}).status_code == 404
    from dataclasses import replace

    domain["record"] = replace(domain["record"], keep_awake_enabled=False)
    off = client.post(PATH, json={"choice": "1h"})
    assert off.status_code == 403 and "an admin can turn it on" in off.json()["detail"]
    audit.append("fail")
    domain["record"] = replace(domain["record"], keep_awake_enabled=True)
    assert client.post(PATH, json={"choice": "1h"}).status_code == 503
    assert registry.kept_awake_until([SEAT]) == {}


def test_the_admin_lists_the_organizations_kept_awake_workspaces_and_stops_one(registry, owner, audit) -> None:
    _running("train")
    assert client.post(PATH, json={"choice": "until_finished"}).status_code == 200
    assert client.get("/api/v1/workspaces/keep-awake").status_code == 403  # a member
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_ADMIN
    listed = client.get("/api/v1/workspaces/keep-awake")
    assert listed.status_code == 200, listed.text
    assert [(k["seat_id"], k["approved_by"], k["choice"]) for k in listed.json()["kept"]] == [
        (SEAT, "acme-user", "until_finished")]
    assert client.delete("/api/v1/workspaces/keep-awake/workspace_unknown").status_code == 404
    stopped = client.delete(f"/api/v1/workspaces/keep-awake/{SEAT}")
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["kept"] == []
    assert audit[-1]["command_type"] == keep_awake.STOPPED and audit[-1]["principal_id"] == "acme-admin"
    assert registry.kept_awake_until([SEAT]) == {}


def test_the_chat_reads_how_its_workspaces_last_keep_awake_ended_until_one_starts_again(registry, owner) -> None:
    _running("train")
    assert client.get(PATH).json()["ended"] == []
    assert client.post(PATH, json={"choice": "4h"}).status_code == 200
    assert client.delete(PATH).status_code == 200
    (ended,) = client.get(PATH).json()["ended"]
    assert (ended["seat_id"], ended["kind"], ended["choice"], ended["skill_name"]) == (
        SEAT, "stopped_by_person", "4h", "")
    assert client.post(PATH, json={"choice": "1h"}).status_code == 200
    assert client.get(PATH).json()["ended"] == []  # a new keep-awake is the news now


def test_the_admins_list_names_the_people_who_keep_workspaces_running(registry, owner, monkeypatch) -> None:
    from motet.interfaces.api.shared.models import PrincipalLabel

    async def _names(tenant_ids: Any, ids: Any) -> Dict[str, PrincipalLabel]:
        return {i: PrincipalLabel(principal_id=i, display_name="Acme User") for i in ids}

    monkeypatch.setattr("motet.interfaces.api.shared.principals.resolve_principals", _names)
    _running("train")
    assert client.post(PATH, json={"choice": "1h"}).status_code == 200
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_ADMIN
    listed = client.get("/api/v1/workspaces/keep-awake").json()
    assert listed["principals"]["acme-user"]["display_name"] == "Acme User"
