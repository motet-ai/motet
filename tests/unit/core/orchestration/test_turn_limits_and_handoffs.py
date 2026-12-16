"""
Motet - Turn limits and handoffs tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A turn's context can only lower the agent's limits (``_lowered_limit``,
    ``_agent_data_for_turn``), and the handoffs a turn offers are the agent's
    declared ones at the depth and path ``core.handoff`` gave it
    (``_turn_handoffs``), less any that may not be used on the turn's surface.

Dependencies:
    - motet.core.orchestration.turn.agent_turn: _lowered_limit, _turn_handoffs, _agent_data_for_turn

Usage:
    pytest tests/unit/core/orchestration/test_turn_limits_and_handoffs.py -q

Notes:
    - Agent configs are plain namespaces; the surface catalog and the agent
      registry are stand-ins, so no Valkey is needed.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from motet.core.orchestration.turn.agent_turn import _agent_data_for_turn, _lowered_limit, _turn_handoffs


@pytest.mark.parametrize(
    ("agent_value", "requested", "expected"),
    [
        (1.0, 0.25, 0.25),  # lowered
        (1.0, 5.0, 1.0),  # never raised
        (1.0, 0, 1.0),  # never turned off
        (1.0, -1, 1.0),
        (None, 0.25, 0.25),  # under the default
        (None, 5.0, None),  # over the default: the default stands
        (0, 0.25, 0.25),  # an agent with the rail off is still lowered
        (1.0, None, 1.0),
        (1.0, "nope", 1.0),
    ],
)
def test_a_request_only_lowers_a_limit(agent_value: Any, requested: Any, expected: Any) -> None:
    assert _lowered_limit(agent_value, requested, default=0.75, cast=float) == expected


def _agent(**fields: Any) -> SimpleNamespace:
    base = dict(max_iterations=20, max_model_calls=None, max_cost_usd=None, max_prompt_tokens=None,
                temperature=0.2, max_tools=None, handoffs=[])
    base.update(fields)
    return SimpleNamespace(**base)


def _data(agent: SimpleNamespace, context: dict) -> Any:
    return _agent_data_for_turn(
        query="hi", history=[], qualified_id="core.default", agent_config=agent, provider="anthropic",
        model_name="m", model_profile_name=None, enable_thinking=False, reasoning_effort="low",
        resolved_tools=None, metadata={}, effective_context=context,
    )


def test_agent_data_takes_lower_request_limits_only() -> None:
    agent = _agent(max_cost_usd=1.0, max_prompt_tokens=100_000, max_model_calls=10)

    lowered = _data(agent, {"max_cost_usd": 0.5, "max_prompt_tokens": 20_000, "max_model_calls": 3, "temperature": 0.9})
    raised = _data(agent, {"max_cost_usd": 9.0, "max_prompt_tokens": 0, "max_model_calls": 99})

    assert (lowered.max_cost_usd, lowered.max_prompt_tokens, lowered.max_model_calls) == (0.5, 20_000, 3)
    assert lowered.temperature == 0.9
    assert (raised.max_cost_usd, raised.max_prompt_tokens, raised.max_model_calls) == (1.0, 100_000, 10)


def test_model_calls_are_lowered_under_the_iteration_default() -> None:
    assert _data(_agent(), {"max_model_calls": 5}).max_model_calls == 5
    assert _data(_agent(), {"max_model_calls": 500}).max_model_calls is None


def test_a_turn_offers_the_agents_declared_handoffs() -> None:
    context: dict = {}
    offered = _turn_handoffs(_agent(handoffs=["acme.reviewer", "core.default", "acme.writer"]), "core.default", context)

    assert offered == ["acme.reviewer", "acme.writer"]
    assert context == {"handoff_depth": 0, "handoff_path": [], "handoffs": offered}


def test_a_handoff_target_that_may_not_use_the_turns_surface_is_not_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    configs = {
        "acme.reviewer": SimpleNamespace(allowed_surface_ids=["partner_portal"]),  # its own list leaves demo_chat out
        "acme.writer": SimpleNamespace(allowed_surface_ids=None),  # any surface
        "acme.editor": SimpleNamespace(allowed_surface_ids=["demo_chat"]),  # the admin's override below leaves it out
        "acme.clerk": SimpleNamespace(allowed_surface_ids=["partner_portal"]),  # the admin's override lets it in
    }
    overrides = {"acme.editor": ["partner_portal"], "acme.clerk": ["demo_chat"]}

    class _Catalog:
        def __init__(self, tenant_id: str) -> None:
            assert tenant_id == "acme"

        def get_agent_allowlist_overlay(self, qualified_agent_id: str) -> Any:
            return (qualified_agent_id in overrides, overrides.get(qualified_agent_id))

    monkeypatch.setattr("motet.core.surfaces.SurfaceRegistry", _Catalog)
    monkeypatch.setattr("motet.core.agents.get_agent_registry", lambda: SimpleNamespace(get=configs.get))
    agent = _agent(handoffs=list(configs) + ["acme.unknown"])

    context: dict = {"surface_id": "demo_chat"}
    offered = _turn_handoffs(agent, "core.default", context, "acme")
    assert offered == ["acme.writer", "acme.clerk", "acme.unknown"]
    assert context["handoffs"] == offered

    # A turn with no surface offers them all, and reads no catalog.
    monkeypatch.setattr("motet.core.surfaces.SurfaceRegistry", lambda tenant_id: pytest.fail("no catalog read"))
    assert _turn_handoffs(agent, "core.default", {}, "acme") == list(configs) + ["acme.unknown"]

    # When none of its handoffs may be used there, the turn offers none.
    monkeypatch.setattr("motet.core.surfaces.SurfaceRegistry", _Catalog)
    only: dict = {"surface_id": "demo_chat"}
    assert _turn_handoffs(_agent(handoffs=["acme.reviewer"]), "core.default", only, "acme") == []
    assert "handoffs" not in only


def test_a_context_cannot_grant_handoffs_or_lift_the_depth_cap() -> None:
    context: dict = {"handoffs": ["acme.anyone"], "handoff_depth": -5}
    assert _turn_handoffs(_agent(), "core.default", context) == []
    assert "handoffs" not in context and context["handoff_depth"] == 0

    deep: dict = {"handoff_depth": 2, "handoff_path": ["acme.a", "acme.b"]}
    assert _turn_handoffs(_agent(handoffs=["acme.c"]), "acme.b2", deep) == []


def test_an_agent_on_the_path_is_not_offered_again() -> None:
    context: dict = {"handoff_depth": 1, "handoff_path": ["acme.a"]}
    assert _turn_handoffs(_agent(handoffs=["acme.a", "acme.c"]), "acme.b", context) == ["acme.c"]
