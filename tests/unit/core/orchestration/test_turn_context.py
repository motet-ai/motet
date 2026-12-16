"""
Motet - Agent turn context tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A turn's data carries only the caller's options and overrides, typed
    and refusing any other key; Motet's own
    stamps (roles, surface, memory policy, approvals, the handoff chain, the
    transcript's primary agent, the tool filter) come only from the turn
    command's metadata. The chat and OpenAI-compatible routes split their
    context into the two, ``core.handoff`` passes its chain on the metadata,
    a hook's patch cannot set a stamp, and a turn whose agent may not use
    its surface is refused.

Dependencies:
    - motet.core.orchestration.turn.turn_context
    - motet.core.orchestration.turn.agent_turn: _check_surface
    - motet.core.orchestration.turn.hooks: _apply_context_inject_result
    - motet.core.tools.builtin.handoff: run

Usage:
    pytest tests/unit/core/orchestration/test_turn_context.py -q

Notes:
    - No Valkey: the surface catalog and the command context are stubbed.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.orchestration.turn import turn_context as tc


def test_a_turns_data_takes_only_the_callers_options_and_overrides() -> None:
    """Motet's keys in a turn's ``context`` or ``overrides`` are refused, whoever builds the turn."""
    from pydantic import ValidationError

    from motet.core.commands.command_data_classes import AgentTurnData

    for key, value in (("principal_roles", ["tenant-admin"]), ("surface_id", "ops"), ("handoff_depth", -3),
                       ("approvals_unavailable", False), ("memory_agent_scope_mode", "disabled"),
                       ("tool_filter_metadata", {"x": 1}), ("conversation_primary_agent_id", "core.subagent"),
                       ("model_name", "m")):
        with pytest.raises(ValidationError):
            AgentTurnData(messages=[], context={key: value})
    with pytest.raises(ValidationError):
        AgentTurnData(messages=[], overrides={"max_cost_usd": 0})

    data = AgentTurnData(messages=[], context={"mode": "no_tools", "prefilled_tool_calls": []},
                         overrides={"model_name": "m", "max_cost_usd": 0.1})
    assert tc.turn_context(data.context, data.overrides, {}, has_parent=False) == {
        "mode": "no_tools", "prefilled_tool_calls": [], "continue_after_budget": False,
        "model_name": "m", "max_cost_usd": 0.1,
    }


def test_motets_stamps_and_the_schedules_settings_come_from_the_metadata() -> None:
    from motet.core.commands.command_data_classes import TurnOverrides

    metadata = {
        "principal_roles": ["member"], "surface_id": "ops", "approvals_unavailable": True, "handoff_depth": 1,
        "handoff_path": ["acme.a"], "model_name": "scheduled", "agent_id": "acme.reports",
        "memory_tools_starting": True, "conversation_primary_agent_id": "core.default",
        "tool_filter_metadata": {"prefix": ["x."]}, "handoffs": ["acme.b"],
    }

    child = tc.turn_context(None, TurnOverrides(model_name="chosen"), metadata, has_parent=True)
    root = tc.turn_context(None, None, metadata, has_parent=False)

    assert child["model_name"] == "chosen"  # the caller's override wins over the schedule's setting
    assert (child["principal_roles"], child["surface_id"], child["approvals_unavailable"]) == (["member"], "ops", True)
    assert (child["handoff_depth"], child["handoff_path"], child["agent_id"]) == (1, ["acme.a"], "acme.reports")
    assert child["conversation_primary_agent_id"] == "core.default"
    assert "conversation_primary_agent_id" not in root  # a root turn names itself
    for context in (child, root):
        assert "tool_filter_metadata" not in context and "handoffs" not in context  # the turn sets its own


def test_a_routes_options_become_the_typed_fields() -> None:
    context, overrides, contract = tc.turn_request({"mode": "auto", "model_name": "m", "max_cost_usd": 0.2,
                                                    "output_contract": {"format": "json"}, "handback_tools": []})
    assert context.mode == "auto" and context.handback_tools == []
    assert overrides is not None and (overrides.model_name, overrides.max_cost_usd) == ("m", 0.2)
    assert contract == {"format": "json"}
    assert tc.turn_request({"mode": "auto"})[1] is None


def test_a_route_splits_its_context_into_options_and_stamps() -> None:
    options, stamps = tc.split_turn_context({
        "agent_id": "core.default", "conversation_id": "c1", "principal_roles": ["member"], "role": "member",
        "surface_id": "demo", "memory_tools_starting": False, "approvals_unavailable": True,
        "mode": "auto", "model_name": "m", "continue_after_budget": True, "handback_tools": [],
    })
    assert options == {"mode": "auto", "model_name": "m", "continue_after_budget": True, "handback_tools": []}
    assert stamps == {"principal_roles": ["member"], "role": "member", "surface_id": "demo",
                      "memory_tools_starting": False, "approvals_unavailable": True}


def test_metadata_from_outside_loses_the_stamps() -> None:
    assert tc.strip_turn_stamps({"principal_roles": ["x"], "handoff_depth": 0, "model_name": "m", "trace": "t"},
                                source="bundle") == {"model_name": "m", "trace": "t"}


def test_a_hook_patch_cannot_set_a_stamp() -> None:
    from motet.core.orchestration.turn.hooks import _apply_context_inject_result

    context: Dict[str, Any] = {}
    _apply_context_inject_result("acme.hook", {"context_patch": {"surface_id": "ops", "user_tier": "gold"}}, [],
                                 context)
    assert context == {"user_tier": "gold"}


def test_a_turn_whose_agent_may_not_use_its_surface_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.orchestration.turn.agent_turn import _check_surface
    from motet.core.surfaces import AgentNotOnSurfaceError, SurfaceNotFoundError

    def _refuse(surface_id: str, **_kw: Any) -> str:
        raise AgentNotOnSurfaceError(f"Agent core.default is not allowed on surface {surface_id}.")

    monkeypatch.setattr("motet.core.surfaces.agent_surface", _refuse)
    with pytest.raises(AgentNotOnSurfaceError, match="not allowed on surface ops"):
        _check_surface({"surface_id": "ops"}, None, "core.default", "acme")

    def _gone(surface_id: str, **_kw: Any) -> str:
        raise SurfaceNotFoundError(f"Surface not found: {surface_id}")

    # A surface the organization's catalog does not hold (a removed bundle's) is refused too.
    monkeypatch.setattr("motet.core.surfaces.agent_surface", _gone)
    with pytest.raises(SurfaceNotFoundError):
        _check_surface({"surface_id": "cursor.cursor_ide"}, None, "core.default", "acme")

    # A turn with no surface is not checked.
    context: dict = {}
    _check_surface(context, None, "core.default", "acme")
    assert context == {}

    monkeypatch.setattr("motet.core.surfaces.agent_surface", lambda surface_id, **_kw: surface_id.lower())
    context = {"surface_id": "Demo"}
    _check_surface(context, None, "core.default", "acme")
    assert context == {"surface_id": "demo"}


def test_a_handoff_passes_its_chain_on_the_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools.builtin import handoff

    calls: List[Dict[str, Any]] = []
    motet = SimpleNamespace(
        metadata={"agent_id": "acme.lead", "handoffs": ["acme.reviewer"], "handoff_depth": 0,
                  "principal_roles": ["member"], "tool_filter_metadata": {"prefix": ["acme."]}},
        do=lambda command, *, data, metadata: calls.append({"data": data, "metadata": metadata}) or {"response": "ok"},
    )
    monkeypatch.setattr(handoff, "get_motet_context_optional", lambda: motet)

    result = handoff.run({"agent_id": "acme.reviewer", "message": "check this"})

    assert result["status"] == "success"
    sent = calls[0]
    assert sent["data"].context is None
    assert sent["metadata"]["handoff_depth"] == 1 and sent["metadata"]["handoff_path"] == ["acme.lead"]
    assert sent["metadata"]["principal_roles"] == ["member"]
    assert "handoffs" not in sent["metadata"] and "tool_filter_metadata" not in sent["metadata"]
