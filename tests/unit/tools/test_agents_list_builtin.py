"""
Motet - Built-in agents_list Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07
"""

from __future__ import annotations

from unittest.mock import patch

from motet.core.tools.builtin.agents_list import register, run
from motet.core.tools.registry import ToolRegistry


def test_agents_list_run_returns_result_payload() -> None:
    """run() should return ok(result=...) payload with filtered agents."""
    fake_agents = [
        {
            "qualified_id": "core.default",
            "bundle_id": None,
            "display_name": "Motet Agent",
            "description": "Core",
        },
        {
            "qualified_id": "agent-configured.support",
            "bundle_id": "agent-configured",
            "display_name": "Support Agent",
            "description": "Bundle",
        },
    ]
    with patch(
        "motet.core.agents.discovery.list_visible_agents",
        return_value=fake_agents,
    ):
        out = run({"bundle_id": "core"})

    assert out.get("status") == "success"
    result = out.get("result", {})
    assert result.get("total") == 1
    assert result.get("agents", [])[0].get("qualified_id") == "core.default"


def test_agents_list_takes_roles_from_the_turn_not_from_its_parameters() -> None:
    """A role named in the tool call is ignored; visibility uses the recorded roles and tenant."""
    from motet.core.workers.invoker_context import IdentityContext

    with (
        patch("motet.core.agents.discovery.list_visible_agents", return_value=[]) as listed,
        patch("motet.core.tools.builtin.agents_list.get_tool_execution_context",
              return_value={"principal_roles": ["ci"]}),
        patch("motet.core.tools.builtin.agents_list.get_runtime_stack", return_value=None),
        patch("motet.core.workers.invoker_context.resolve_current_identity",
              return_value=IdentityContext(tenant_id="acme", project_id="prod", principal_id="u1")),
    ):
        out = run({"role": "motet-admin", "principal_roles": ["motet-admin"]})

    assert out.get("status") == "success"
    listed.assert_called_once_with(principal_roles=["ci"], tenant_id="acme")
    assert out["result"]["roles_used"] == ["ci"]


def test_agents_list_registers_tool() -> None:
    """register() should add core.agents_list into the registry."""
    registry = ToolRegistry()
    register(registry)
    assert registry.supports("core.agents_list")


def test_agents_list_is_eagerly_registered_in_core_tools() -> None:
    """core.tools eager built-in registration should include core.agents_list."""
    from motet.core.tools import registry as global_registry

    assert global_registry.supports("core.agents_list")



def _many(count: int, description: str = "An agent") -> list:
    return [{"qualified_id": f"demo.agent{n:03d}", "bundle_id": "demo", "display_name": f"Agent {n}",
             "description": description} for n in range(count)]


def test_agents_list_pages_by_records_and_names_the_next_page() -> None:
    with patch("motet.core.agents.discovery.list_visible_agents", return_value=_many(5)):
        first = run({"limit": 2})["result"]
        last = run({"limit": 2, "offset": 4})["result"]
    assert [a["qualified_id"] for a in first["agents"]] == ["demo.agent000", "demo.agent001"]
    assert first["total"] == 5 and first["next_offset"] == 2
    assert [a["qualified_id"] for a in last["agents"]] == ["demo.agent004"] and last["next_offset"] is None


def test_an_agents_page_stops_before_the_observation_clip() -> None:
    """A page that would pass the clip ends early and says where the next one starts."""
    from motet.core.tools.windowing import PAGE_ENVELOPE_RESERVE_CHARS, WINDOW_MAX_CHARS

    budget = WINDOW_MAX_CHARS - PAGE_ENVELOPE_RESERVE_CHARS
    with patch("motet.core.agents.discovery.list_visible_agents", return_value=_many(100, "x" * (budget // 10))):
        page = run({})["result"]
    assert 0 < len(page["agents"]) < 100 and page["next_offset"] == len(page["agents"]) and page["total"] == 100
