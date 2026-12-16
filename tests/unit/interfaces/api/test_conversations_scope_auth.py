"""
Motet - Conversation Scope Authorization Tests (ADR-0083 / #55)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Unit tests for conversation list surface validation, agent visibility
    (a core agent, and an agent of a bundle the organization has installed,
    which the API process does not hold), clear_conversation envelope
    unwrapping, and the conversation's typed summary on get.

Dependencies:
    - fastapi.testclient
    - motet.interfaces.api.v1.conversations

Usage:
    pytest tests/unit/interfaces/api/test_conversations_scope_auth.py -q
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.v1.conversations import router


USER = Principal(id="user-1", roles=["user"], tenant_id="acme")
ADMIN = Principal(id="admin-1", roles=["motet-admin"], tenant_id="operator")
ACME_HOLDING_PLATFORM_ROLE = Principal(id="admin-2", roles=["motet-admin"], tenant_id="acme")


class _FakeAgent:
    def __init__(self, allowed_roles: list[str]) -> None:
        self.allowed_roles = allowed_roles


class _FakeRegistry:
    def __init__(self, agents: Dict[str, _FakeAgent]) -> None:
        self._agents = agents

    def get(self, qualified_id: str) -> _FakeAgent | None:
        return self._agents.get(qualified_id)

    def alias_target(self, alias: str) -> str | None:
        return None

    def resolve_id(self, raw_id: str | None) -> str:
        return raw_id or "core.default"


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def _ok_list_result() -> Dict[str, Any]:
    return {
        "status": "completed",
        "result": {
            "status": "completed",
            "data": {
                "conversations": [
                    {
                        "id": "conv-1",
                        "title": "Chat",
                        "created_at": 1.0,
                        "updated_at": 2.0,
                        "agent_id": "core.default",
                        "surface_id": "demo_chat",
                        "turn_agent_id": "core.subagent",
                        "parent_conversation_id": "conv-parent",
                    }
                ]
            },
        },
    }


@pytest.fixture
def agent_registry() -> _FakeRegistry:
    return _FakeRegistry(
        {
            "core.default": _FakeAgent(["*"]),
            "core.motet_admin": _FakeAgent(["motet-admin"]),
        }
    )


def test_invalid_surface_id_rejected(agent_registry: _FakeRegistry) -> None:
    with (
        patch("motet.core.agents.discovery.get_agent_registry", return_value=agent_registry),
    ):
        response = _client(USER).get(
            "/api/v1/conversations",
            params={"surface_id": "NOT VALID"},
        )

    assert response.status_code == 400, response.text


def test_unknown_surface_id_rejected(agent_registry: _FakeRegistry) -> None:
    fake_surfaces = MagicMock()
    fake_surfaces.exists.return_value = False
    with (
        patch("motet.core.agents.discovery.get_agent_registry", return_value=agent_registry),
        patch(
            "motet.core.surfaces.registry.SurfaceRegistry",
            return_value=fake_surfaces,
        ),
    ):
        response = _client(USER).get(
            "/api/v1/conversations",
            params={"surface_id": "not_a_real_surface"},
        )

    assert response.status_code == 400, response.text
    assert "not_a_real_surface" in response.json()["detail"]


@pytest.mark.parametrize("caller", [USER, ACME_HOLDING_PLATFORM_ROLE])
def test_unauthorized_agent_filter_is_403(agent_registry: _FakeRegistry, caller: Principal) -> None:
    with (
        patch("motet.core.agents.discovery.get_agent_registry", return_value=agent_registry),
    ):
        response = _client(caller).get(
            "/api/v1/conversations",
            params={"agent_id": "core.motet_admin"},
        )

    assert response.status_code == 403, response.text
    assert "core.motet_admin" in response.json()["detail"]


ACME_BUNDLE_CATALOGS: Dict[str, Dict[str, Any]] = {
    "support-bundle": {
        "namespace": "support",
        "agents": ["support.helper", "support.staff"],
        "agent_configs": [
            {"agent_id": "helper", "system_prompt": "Help.", "aliases": ["helpdesk"]},
            {"agent_id": "staff", "system_prompt": "Help staff.", "allowed_roles": ["support-staff"]},
        ],
    },
}


@pytest.fixture
def bundle_catalogs(monkeypatch: pytest.MonkeyPatch, agent_registry: _FakeRegistry) -> None:
    """acme has installed the support bundle; the API process holds the core agents only."""
    monkeypatch.setattr("motet.core.agents.discovery.get_agent_registry", lambda: agent_registry)
    monkeypatch.setattr(
        "motet.core.bundles.bundle_catalog._list_all_catalogs",
        lambda _client, tenant_id=None: ACME_BUNDLE_CATALOGS if tenant_id == "acme" else {},
    )
    _registries_answer(monkeypatch)


def _registries_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each organization sees its own registry and the platform's, all at one generation; nothing is kept between tests."""
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda _name: object())
    monkeypatch.setattr("motet.core.bundles.registry_views.read_owners", lambda _client, tenant_id=None: [tenant_id, "platform"])
    monkeypatch.setattr("motet.core.bundles.bundle_registry.generation", lambda _client, _owner: "1")
    monkeypatch.setattr("motet.core.agents.discovery._installed", OrderedDict())


@pytest.mark.parametrize("named", ["support.helper", "helpdesk"], ids=["by its id", "by its alias"])
def test_bundle_agent_of_the_organization_lists(bundle_catalogs: None, named: str) -> None:
    with patch("motet.core.workers.global_invoker") as invoker:
        invoker.execute_command.return_value = _ok_list_result()
        response = _client(USER).get("/api/v1/conversations", params={"agent_id": named})

    assert response.status_code == 200, response.text
    assert response.json()["conversations"][0]["id"] == "conv-1"
    command = invoker.execute_command.call_args.args[0]
    assert command.data.agent_id == "support.helper"


def test_bundle_agent_the_callers_roles_may_not_use_is_403(bundle_catalogs: None) -> None:
    response = _client(USER).get("/api/v1/conversations", params={"agent_id": "support.staff"})

    assert response.status_code == 403, response.text
    assert "support.staff" in response.json()["detail"]


@pytest.mark.parametrize(
    "caller, agent_id",
    [(USER, "support.nope"), (ADMIN, "support.helper")],
    ids=["no such agent in the bundle", "a bundle the caller's organization has not installed"],
)
def test_bundle_agent_the_organization_does_not_have_is_404(bundle_catalogs: None, caller: Principal, agent_id: str) -> None:
    response = _client(caller).get("/api/v1/conversations", params={"agent_id": agent_id})

    assert response.status_code == 404, response.text
    assert agent_id in response.json()["detail"]


def test_unreadable_bundle_catalog_is_503_not_unknown_agent(
    monkeypatch: pytest.MonkeyPatch, agent_registry: _FakeRegistry
) -> None:
    def _fail(_client: Any, tenant_id: Any = None) -> Dict[str, Dict[str, Any]]:
        raise ConnectionError("valkey down")

    monkeypatch.setattr("motet.core.agents.discovery.get_agent_registry", lambda: agent_registry)
    monkeypatch.setattr("motet.core.bundles.bundle_catalog._list_all_catalogs", _fail)
    _registries_answer(monkeypatch)

    response = _client(USER).get("/api/v1/conversations", params={"agent_id": "support.helper"})

    assert response.status_code == 503, response.text
    assert "valkey down" not in response.text


def test_admin_may_list_admin_agent(agent_registry: _FakeRegistry) -> None:
    fake_surfaces = MagicMock()
    fake_surfaces.exists.return_value = True
    with (
        patch("motet.core.agents.discovery.get_agent_registry", return_value=agent_registry),
        patch("motet.core.workers.global_invoker") as invoker,
    ):
        invoker.execute_command.return_value = _ok_list_result()
        response = _client(ADMIN).get(
            "/api/v1/conversations",
            params={"agent_id": "core.motet_admin"},
        )

    assert response.status_code == 200, response.text
    item = response.json()["conversations"][0]
    assert item["id"] == "conv-1"
    assert item["turn_agent_id"] == "core.subagent"
    assert item["parent_conversation_id"] == "conv-parent"


def test_clear_conversation_unwraps_invoker_envelope() -> None:
    """clear_conversation must read payload['data'], not the outer envelope."""
    with patch("motet.core.workers.global_invoker") as invoker:
        invoker.execute_command.return_value = {
            "status": "completed",
            "result": {
                "status": "completed",
                "data": {
                    "conversation_id": "conv-9",
                    "cleared": {"memory": 3, "vector": 1},
                },
            },
        }
        response = _client(USER).post("/api/v1/conversations/conv-9/clear")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["conversation_id"] == "conv-9"
    assert body["cleared"] == {"memory": 3, "vector": 1}


def test_get_conversation_returns_the_typed_summary() -> None:
    summary = {"text": "You chose the blue boat.", "summarized_at": "2026-10-12T18:40:00+00:00",
               "sentences": [{"text": "You chose the blue boat.", "fact_ids": ["f-1"]}]}

    def answer(data: Dict[str, Any]) -> Dict[str, Any]:
        return {"status": "completed", "result": {"status": "completed", "data": data}}

    base = {"conversation_id": "conv-9", "history": [], "counts": {"memory": 0, "vector": 0},
            "parent_conversation_id": None}
    with patch("motet.core.workers.global_invoker") as invoker, \
            patch("motet.interfaces.api.v1.conversations._conversation_priced_cost", return_value=None):
        invoker.execute_command.return_value = answer({**base, "summary": summary})
        with_summary = _client(USER).get("/api/v1/conversations/conv-9")
        invoker.execute_command.return_value = answer({**base, "summary": None})
        without = _client(USER).get("/api/v1/conversations/conv-9")

    assert with_summary.status_code == 200, with_summary.text
    assert with_summary.json()["summary"] == summary
    assert without.json()["summary"] is None
