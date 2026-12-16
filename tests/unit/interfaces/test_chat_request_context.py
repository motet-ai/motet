"""
Motet - Chat request context and overrides tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    What a chat request puts in its turn's context. A caller's ``context``
    passes only ``REQUEST_CONTEXT_KEYS``; keys meant for the agent or the server
    (``tool_filter_metadata``, ``handoffs``, ``surface_id``, the limits) are
    dropped and logged. Model choice and the turn limits come only through
    ``overrides``, and a limit there must be a positive number.

Dependencies:
    - motet.interfaces.api.v1.chat: _prepare_turn, _caller_context, _caller_overrides

Usage:
    pytest tests/unit/interfaces/test_chat_request_context.py -q

Notes:
    - ``_prepare_turn`` runs with its ownership and agent lookups monkeypatched,
      so no Valkey or stack is needed.
"""

from __future__ import annotations

from typing import Any

import pytest

from motet.core.agents import resolve_agent_id
from types import SimpleNamespace
from motet.core.commands.public_errors import PublicErrorException
from motet.interfaces.api.v1 import chat as chat_api


def _any_agent(raw_id: Any, tenant_id: Any) -> tuple:
    """Stands in for the organization's agent lookup: every agent is known and allowed on every surface."""
    return resolve_agent_id(raw_id), SimpleNamespace(allowed_surface_ids=None), True


class _Principal:
    id = "user:alice"
    tenant_id = "acme"
    project_id = "default"
    roles: list[str] = ["member"]


async def _prepare(monkeypatch: pytest.MonkeyPatch, agent: Any = _any_agent, **request: Any) -> dict:
    async def _own(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(chat_api, "_require_own_conversation", _own)
    monkeypatch.setattr(chat_api, "_chat_agent", agent)
    req = chat_api.ChatRequest(messages=[{"role": "user", "content": "hi"}], **request)
    _msgs, context = await chat_api._prepare_turn(req, _Principal(), None, None)  # type: ignore[arg-type]
    return context


@pytest.mark.asyncio
async def test_a_callers_context_passes_only_the_allowed_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    context = await _prepare(
        monkeypatch,
        context={
            "mode": "no_tools",
            "page_context": {"current_page": "seats"},
            "max_tools": 5,
            "tool_filter_metadata": {"required_tools": ["core.spawn_agents"]},
            "handoffs": ["acme.reviewer"],
            "handoff_depth": -5,
            "surface_id": "ops_dashboard",
            "conversation_primary_agent_id": "core.subagent",
            "approvals_unavailable": True,
            "max_cost_usd": 0,
            "model_name": "big-model",
            "principal_roles": ["admin"],
            "prefilled_tool_calls": [{"tool_name": "core.web_search", "arguments": {}}],
        },
    )

    assert context["mode"] == "no_tools"
    assert context["page_context"] == {"current_page": "seats"}
    assert context["max_tools"] == 5
    for key in (
        "tool_filter_metadata", "handoffs", "handoff_depth", "surface_id", "conversation_primary_agent_id",
        "approvals_unavailable", "max_cost_usd", "model_name", "prefilled_tool_calls",
    ):
        assert key not in context, key
    assert context["principal_roles"] == ["member"]


def test_dropped_keys_are_logged_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(chat_api.logger, "warning", lambda event, **kw: seen.append((event, kw)))

    kept = chat_api._caller_context({"mode": "auto", "handoffs": ["x"], "max_cost_usd": 0}, "core.default")

    assert kept == {"mode": "auto"}
    assert seen == [("chat_context_keys_dropped", {"agent_id": "core.default", "keys": ["handoffs", "max_cost_usd"]})]


@pytest.mark.asyncio
async def test_overrides_set_model_choice_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    context = await _prepare(
        monkeypatch,
        overrides={"model_name": "claude-haiku-5-5", "temperature": 0.7, "max_cost_usd": 0.25,
                   "max_prompt_tokens": 50_000, "max_model_calls": 4, "unrelated": 1},
    )

    assert context["model_name"] == "claude-haiku-5-5"
    assert context["temperature"] == 0.7
    assert (context["max_cost_usd"], context["max_prompt_tokens"], context["max_model_calls"]) == (0.25, 50_000, 4)
    assert "unrelated" not in context


@pytest.mark.parametrize("value", [0, -1, "1", True])
def test_a_limit_override_must_be_a_positive_number(value: Any) -> None:
    with pytest.raises(PublicErrorException):
        chat_api._caller_overrides({"max_cost_usd": value})


# --- the agent a request names, and the surface it may be used on ---


def _portal_only(raw_id: Any, tenant_id: Any) -> tuple:
    """A bundle's agent, named by its alias, whose own config allows one surface."""
    return "support.helper", SimpleNamespace(allowed_surface_ids=["support_portal"]), True


def _surfaces(monkeypatch: pytest.MonkeyPatch, *held: str) -> None:
    """The organization's catalog holds ``held``; no agent has an override."""
    registry = SimpleNamespace(exists=lambda surface_id: surface_id in held,
                               get_agent_allowlist_overlay=lambda _agent_id: (False, None))
    monkeypatch.setattr("motet.core.surfaces.registry.SurfaceRegistry", lambda _tenant_id: registry)


@pytest.mark.asyncio
async def test_a_turn_names_the_agent_by_its_qualified_id(monkeypatch: pytest.MonkeyPatch) -> None:
    context = await _prepare(monkeypatch, agent=_portal_only, agent_id="helpdesk")

    assert context["agent_id"] == "support.helper"


@pytest.mark.asyncio
async def test_a_bundle_agents_own_surface_list_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    _surfaces(monkeypatch, "support_portal", "demo_chat")

    allowed = await _prepare(monkeypatch, agent=_portal_only, agent_id="support.helper", surface_id="support_portal")
    assert allowed["surface_id"] == "support_portal"

    with pytest.raises(PublicErrorException) as refused:
        await _prepare(monkeypatch, agent=_portal_only, agent_id="support.helper", surface_id="demo_chat")
    assert refused.value.error.code.value == "invalid_request"
    assert "not allowed on surface demo_chat" in refused.value.error.message


@pytest.mark.asyncio
async def test_an_agent_the_organization_does_not_have_is_agent_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(PublicErrorException) as refused:
        await _prepare(monkeypatch, agent=lambda raw_id, tenant_id: ("support.nope", None, True), agent_id="support.nope")

    assert refused.value.error.code.value == "agent_not_found"


@pytest.mark.asyncio
async def test_agents_that_cannot_be_read_leave_the_turn_to_decide_but_refuse_a_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unread(raw_id: Any, tenant_id: Any) -> tuple:
        return "support.helper", None, False

    context = await _prepare(monkeypatch, agent=unread, agent_id="support.helper")
    assert context["agent_id"] == "support.helper" and "surface_id" not in context

    with pytest.raises(PublicErrorException) as refused:
        await _prepare(monkeypatch, agent=unread, agent_id="support.helper", surface_id="demo_chat")
    assert refused.value.error.code.value == "unavailable"
