"""
Motet - Reasoning Regression Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-28

Description:
    Regression tests for reasoning-path failures observed in production traces:
    - Dropped tool_call_ids when a single assistant turn emits multiple tool calls.
    - A skill id passed as the bundle catalog's bundle_id, mapped to its bundle.

Dependencies:
    - pytest: test framework
    - agentic_loop helper internals: tool-call filtering logic
    - agentic_loop helper internals: tool-call filtering logic

Usage:
    pytest tests/unit/core/test_reasoning_regressions.py

Notes:
    - These tests target pure helper behavior and avoid distributed runtime setup.
"""

from motet.core.types import tool_schema_name
from motet.core.reasoning.react.loop_discovery import (
    normalize_catalog_parameters,
)
from motet.core.reasoning.react.loop_skills import (
    expose_activated_skill_tools,
)
from motet.core.reasoning.react.loop_execution import (
    build_unique_tool_calls,
)
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.types import Message
from motet.core.types import SkillRef


class _FakeMotet:
    """Minimal context object for helper-level tests."""

    tools = None
    function_discovery_store = None

    def stream_event(self, *_args, **_kwargs) -> None:  # noqa: ANN002, ANN003
        return


def test_agentic_loop_keeps_all_tool_calls_in_same_turn():
    """All tool calls from one assistant message must be preserved and executed."""
    data = AgenticLoopData(
        input="test",
        conversation_history=[Message(role="user", content="test")],
        max_tools=1,
        remaining_iterations=3,
        max_iterations=3,
        stream_key="task:test:response",
    )
    motet = _FakeMotet()
    tool_calls = [
        {
            "call_id": "core__web_search:0",
            "tool_name": "core.web_search",
            "arguments": {"query": "first"},
        },
        {
            "call_id": "core__web_search:1",
            "tool_name": "core.web_search",
            "arguments": {"query": "second"},
        },
    ]

    result = build_unique_tool_calls(
        tool_calls=tool_calls,
        data=data,
        motet=motet,
        current_iteration=1,
    )

    assert len(result.unique_tool_calls) == 2
    assert {c["tool_call_id"] for c in result.unique_tool_calls} == {
        "core__web_search:0",
        "core__web_search:1",
    }


# A parser regression test lived here: internal error strings like
# "LLM inference failed: ... (BadRequestError)" were parsed out of freeform
# model output and dispatched as fan-out work items. ADR-0138 removed the
# parser rather than the bug — core.spawn_agents takes a typed ``tasks`` list
# straight from the tool call, so there is no prose to misread.



def test_catalog_normalization_maps_skill_id_to_bundle_id():
    """Bundle catalog lookup should translate skill_id input to bundle_id."""
    data = AgenticLoopData(
        input="show catalog",
        conversation_history=[Message(role="user", content="show catalog")],
        skill_refs=[
            SkillRef(
                skill_id="basic-skill-example.basic-script-skill",
                bundle_id="basic-skill-example",
                name="basic-script-skill",
                source="bundle",
            )
        ],
    )
    calls = [
        {
            "tool_name": "motet_admin.get_bundle_catalog",
            "parameters": {"bundle_id": "basic-skill-example.basic-script-skill"},
        }
    ]

    normalize_catalog_parameters(calls, data)
    assert calls[0]["parameters"]["bundle_id"] == "basic-skill-example"


def test_activate_skill_result_exposes_the_skill_workspace_tools_for_next_iteration():
    """The shell a core.activate_skill result names is pinned with the skill file tools; nothing else it lists is."""
    from motet.core.skills.turn_skills import SKILL_WORKSPACE_TOOLS
    from motet.core.tools import registry as tool_registry
    from motet.core.tools.builtin import skill_shell, workspace_files

    if tool_registry.get("core.skill_shell") is None:
        skill_shell.register(tool_registry)
    if tool_registry.get("core.skill_file_read") is None:
        workspace_files.register(tool_registry)
    data = AgenticLoopData(
        input="Use the PDF skill.",
        conversation_history=[Message(role="user", content="Use the PDF skill.")],
        tools=[],
    )
    motet = _FakeMotet()
    motet.tools = tool_registry

    exposed = expose_activated_skill_tools(
        [{"tool_call_id": "call_activate", "tool_name": "core.activate_skill", "parameters": {"name": "pdf"}}],
        [
            {
                "tool_call_id": "call_activate",
                "tool_name": "core.activate_skill",
                "status": "success",
                "result": {
                    "status": "success",
                    "result": {
                        "skill_id": "activate-loop-bundle.pdf",
                        "tools": [{"name": "activate-loop-bundle.pdf.check_fillable_fields"}],
                        "execution": {"tool": "core.skill_shell"},
                    },
                },
            }
        ],
        data,
        motet,
    )

    assert exposed == list(SKILL_WORKSPACE_TOOLS)
    assert data.tool_filter_metadata is not None
    assert data.tool_filter_metadata["required_tools"] == list(SKILL_WORKSPACE_TOOLS)
    assert {tool_schema_name(schema) for schema in data.tools or []} == set(SKILL_WORKSPACE_TOOLS)


def test_catalog_normalization_coerces_skill_id_bundle_without_skill_refs():
    """Bundle catalog calls should coerce skill-shaped bundle_id even without skill_refs."""
    data = AgenticLoopData(
        input="catalog",
        conversation_history=[Message(role="user", content="catalog")],
        skill_refs=[],
    )
    calls = [
        {
            "tool_name": "motet_admin.get_bundle_catalog",
            "parameters": {"bundle_id": "basic-skill-example.basic-script-skill"},
        }
    ]
    normalize_catalog_parameters(calls, data)
    assert calls[0]["parameters"]["bundle_id"] == "basic-skill-example"

