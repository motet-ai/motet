"""
Motet - Oversight agent tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The agent an organization's oversight settings are read by is the
    command metadata's ``oversight_agent_id``, which only an agent's turn
    writes. These tests hold each way a caller could once choose that
    agent (a ``core.agent_loop`` step's data, a bundle's command
    metadata, a schedule's context) to no effect, and each case that must
    keep working: a turn's tool calls, sub-agents and workflow loop steps
    are held to the turn's agent, a called agent to its own, and a
    resumed turn or workflow run to the agent it paused under.

Usage:
    pytest tests/unit/core/oversight/test_oversight_agent.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Optional
from unittest.mock import patch

from motet.core.commands.command_data_classes import DELEGATED_CONTEXT_KEYS
from motet.core.orchestration.turn import _build_child_metadata
from motet.core.orchestration.turn.turn_context import TURN_STAMP_KEYS, strip_turn_stamps, turn_context
from motet.core.oversight.checks import Check, CheckSetting, Mode, mode_for
from motet.core.oversight.oversight_agent import (
    OVERSIGHT_AGENT_KEY,
    carry_oversight_agent,
    current_oversight_agent,
    oversight_agent_id,
    oversight_agent_of,
)

STRICT, LOOSE = "finance.strict", "billing.reconciler"
NOW = datetime.now(timezone.utc)
# The organization flags personal data; the strict agent blocks it; the loose agent has it off.
SETTINGS = [
    CheckSetting("s1", "acme", Check.PERSONAL_DATA, Mode.FLAG, created_at=NOW),
    CheckSetting("s2", "acme", Check.PERSONAL_DATA, Mode.BLOCK, agent_id=STRICT, created_at=NOW),
    CheckSetting("s3", "acme", Check.PERSONAL_DATA, Mode.OFF, agent_id=LOOSE, created_at=NOW),
]


def _motet(metadata: Optional[Dict[str, Any]]) -> Any:
    """A command context whose command carries ``metadata``."""
    context = SimpleNamespace(metadata=metadata)
    return SimpleNamespace(_command=SimpleNamespace(distributed_context=context), metadata=metadata)


def _mode(motet: Any) -> Mode:
    return mode_for(SETTINGS, Check.PERSONAL_DATA, "default", oversight_agent_id(motet))


def test_the_settings_are_read_by_the_oversight_agent_and_no_label() -> None:
    assert _mode(_motet({OVERSIGHT_AGENT_KEY: STRICT})) is Mode.BLOCK
    # The labels a stream frame carries choose nothing, alone or beside the key.
    assert oversight_agent_id(_motet({"agent_id": LOOSE, "parent_agent_id": LOOSE})) is None
    assert _mode(_motet({"agent_id": LOOSE, "parent_agent_id": LOOSE})) is Mode.FLAG
    assert _mode(_motet({OVERSIGHT_AGENT_KEY: STRICT, "agent_id": LOOSE, "parent_agent_id": LOOSE})) is Mode.BLOCK
    # No agent's turn, no command, no metadata: the project's and the organization's settings.
    assert oversight_agent_id(_motet(None)) is None and oversight_agent_id(None) is None
    assert oversight_agent_of({OVERSIGHT_AGENT_KEY: ""}) is None


def test_the_key_is_motets_own_and_travels_to_what_a_turn_starts() -> None:
    assert OVERSIGHT_AGENT_KEY in TURN_STAMP_KEYS       # a bundle, a schedule and a turn hook cannot write it
    assert OVERSIGHT_AGENT_KEY in DELEGATED_CONTEXT_KEYS  # the loop puts it on its tool calls and sub-agents
    assert "agent_id" not in TURN_STAMP_KEYS and "parent_agent_id" not in TURN_STAMP_KEYS  # labels, free to set


def test_a_turn_writes_its_own_agent_over_its_callers() -> None:
    """A called agent works under its own settings; the caller's turn keeps its own metadata."""
    caller = {"agent_id": STRICT, OVERSIGHT_AGENT_KEY: STRICT}
    called = _build_child_metadata(caller, {}, DELEGATED_CONTEXT_KEYS, qualified_id=LOOSE, is_root_turn=False)
    assert called[OVERSIGHT_AGENT_KEY] == LOOSE and _mode(_motet(called)) is Mode.OFF
    assert caller[OVERSIGHT_AGENT_KEY] == STRICT and _mode(_motet(caller)) is Mode.BLOCK
    # A turn's working context never takes the key from metadata, so nothing a caller carried is copied back.
    effective = turn_context(None, None, {OVERSIGHT_AGENT_KEY: STRICT}, has_parent=True)
    assert OVERSIGHT_AGENT_KEY not in effective
    root = _build_child_metadata({}, {OVERSIGHT_AGENT_KEY: STRICT}, DELEGATED_CONTEXT_KEYS,
                                 qualified_id=LOOSE, is_root_turn=True)
    assert root[OVERSIGHT_AGENT_KEY] == LOOSE


def test_a_loop_steps_agent_id_is_a_label() -> None:
    """A workflow's ``core.agent_loop`` step inside a strict agent's turn stays under that agent's settings,
    whether the step names no agent (the default label) or another agent."""
    from motet.core.reasoning.react.agent import _stamp_stream_agent_identity
    from motet.core.reasoning.react.agent_data import AgentData

    for step in (AgentData(input="summarize the ledger"),
                 AgentData(input="summarize the ledger", agent_id=LOOSE),
                 AgentData(input="summarize the ledger", agent_id="worker", parent_agent_id=LOOSE)):
        motet = _motet({"agent_id": STRICT, OVERSIGHT_AGENT_KEY: STRICT})
        _stamp_stream_agent_identity(motet, step)
        assert oversight_agent_id(motet) == STRICT and _mode(motet) is Mode.BLOCK
    # A loop step in a workflow no agent's turn started borrows no agent's settings by naming it.
    motet = _motet({})
    _stamp_stream_agent_identity(motet, AgentData(input="summarize the ledger", agent_id=LOOSE))
    assert oversight_agent_id(motet) is None and _mode(motet) is Mode.FLAG


def test_the_loop_reads_its_tool_rules_by_the_oversight_agent() -> None:
    """A tool the strict agent is denied is not offered inside a loop step that names another agent."""
    from motet.core.oversight.tool_policy import Effect, ToolRule
    from motet.core.reasoning.react.agent_data import AgentData
    from motet.core.reasoning.react.agentic_loop import _without_denied_tools

    rules = [ToolRule(rule_id="r1", tenant_id="acme", tool="mcp.shop.refund", effect=Effect.DENY, agent_id=STRICT)]
    schemas = [{"name": "mcp.shop.refund"}, {"name": "mcp.shop.lookup"}]
    data = AgentData(input="refund it", agent_id=LOOSE, parent_agent_id=LOOSE)
    with patch("motet.core.oversight.tool_policy.tenant_rules", return_value=rules):
        strict = _motet({"agent_id": LOOSE, OVERSIGHT_AGENT_KEY: STRICT})
        strict.tenant_id, strict.project_id = "acme", "default"
        assert [s["name"] for s in _without_denied_tools(strict, data, schemas)] == ["mcp.shop.lookup"]
        other = _motet({"agent_id": STRICT, "parent_agent_id": STRICT})  # the labels alone deny nothing
        other.tenant_id, other.project_id = "acme", "default"
        assert len(_without_denied_tools(other, data, schemas)) == 2


def test_a_bundles_command_metadata_cannot_name_the_oversight_agent() -> None:
    from motet.core.bundles.process.servicer import CallServicer

    own = {"agent_id": "support.helper", OVERSIGHT_AGENT_KEY: STRICT}  # the bundle's command, in a strict turn
    asked = {"agent_id": LOOSE, "parent_agent_id": LOOSE, OVERSIGHT_AGENT_KEY: LOOSE, "note": "kept"}
    kwargs = CallServicer._kw(SimpleNamespace(motet=SimpleNamespace(metadata=own)), {"kwargs": {"metadata": asked}})
    sent = kwargs["metadata"]
    assert sent[OVERSIGHT_AGENT_KEY] == STRICT and sent["note"] == "kept"
    assert _mode(_motet(sent)) is Mode.BLOCK
    # Outside any agent's turn the bundle's key is dropped, not kept.
    kwargs = CallServicer._kw(SimpleNamespace(motet=SimpleNamespace(metadata={})), {"kwargs": {"metadata": asked}})
    assert OVERSIGHT_AGENT_KEY not in kwargs["metadata"] and _mode(_motet(kwargs["metadata"])) is Mode.FLAG


def test_a_schedules_context_cannot_name_the_oversight_agent() -> None:
    kept = strip_turn_stamps({"agent_id": LOOSE, OVERSIGHT_AGENT_KEY: LOOSE, "surface_id": "chat"},
                             source="schedule", keep=("surface_id",))
    assert kept == {"agent_id": LOOSE, "surface_id": "chat"}
    assert _mode(_motet(kept)) is Mode.FLAG


def test_a_resume_is_held_to_the_agent_its_checkpoint_kept() -> None:
    context = SimpleNamespace(metadata={"agent_id": LOOSE, OVERSIGHT_AGENT_KEY: LOOSE, "note": "kept"})
    before = context.metadata
    carry_oversight_agent(context, STRICT)
    assert context.metadata == {"agent_id": LOOSE, OVERSIGHT_AGENT_KEY: STRICT, "note": "kept"}
    assert before[OVERSIGHT_AGENT_KEY] == LOOSE  # the dict another command may share is not changed
    carry_oversight_agent(context, None)  # the paused work had no agent: whatever the resume carried is dropped
    assert OVERSIGHT_AGENT_KEY not in context.metadata and context.metadata["note"] == "kept"
    carry_oversight_agent(None, STRICT)  # no command context: nothing to do


def test_checkpoints_keep_the_running_commands_oversight_agent() -> None:
    """Read from the command that makes it, so no place that builds a checkpoint can leave it out."""
    from motet.core.checkpoints import TurnCheckpoint
    from motet.core.workflow.checkpoint import WorkflowCheckpoint

    running = _motet({"agent_id": "agent", OVERSIGHT_AGENT_KEY: STRICT})
    with patch("motet.core.commands.context.get_motet_context_optional", return_value=running):
        assert current_oversight_agent() == STRICT
        turn, run = TurnCheckpoint(), WorkflowCheckpoint(workflow_id="w1")
    assert turn.oversight_agent_id == STRICT and run.oversight_agent_id == STRICT
    # Loaded in another command (the resume), a stored checkpoint keeps what it was made with.
    with patch("motet.core.commands.context.get_motet_context_optional", return_value=_motet({OVERSIGHT_AGENT_KEY: LOOSE})):
        assert TurnCheckpoint.from_storage_dict(turn.to_storage_dict()).oversight_agent_id == STRICT
        assert WorkflowCheckpoint.from_storage_dict(run.to_storage_dict()).oversight_agent_id == STRICT
        # One made with no agent stays so: loading never reads the field from the command that resumes it.
        for made in (TurnCheckpoint(oversight_agent_id=None), WorkflowCheckpoint(workflow_id="w1", oversight_agent_id=None)):
            assert type(made).from_storage_dict(made.to_storage_dict()).oversight_agent_id is None
    assert TurnCheckpoint().oversight_agent_id is None  # no command at all
