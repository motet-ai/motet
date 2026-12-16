"""
Motet - Child turn metadata tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-12

Description:
    ``_build_child_metadata`` copies the delegated context keys (schedule,
    tool filter, handoff) into a child's distributed metadata, stamps the
    agent, and copies nothing else from the turn's context: a key a client
    put in the chat request's context (an old RAG scope flag, say) does not
    reach the child. A nested turn names the agent whose command started
    it (``calling_agent_id``), which its stream frames give as their
    ``parent_agent_id``.

Usage:
    pytest tests/unit/core/orchestration/test_child_turn_metadata.py -q
"""

from __future__ import annotations

from motet.core.commands.command_data_classes import DELEGATED_CONTEXT_KEYS, SCHEDULE_CONTEXT_KEYS
from motet.core.orchestration.turn import _build_child_metadata


def test_delegated_keys_include_the_schedule_keys() -> None:
    assert "model_provider" in SCHEDULE_CONTEXT_KEYS
    assert set(SCHEDULE_CONTEXT_KEYS).issubset(DELEGATED_CONTEXT_KEYS)
    assert "artifact_rag_scope" not in DELEGATED_CONTEXT_KEYS
    assert "allow_broader_artifact_rag_scope" not in DELEGATED_CONTEXT_KEYS


def test_child_metadata_copies_delegated_keys_and_stamps_the_agent() -> None:
    meta = _build_child_metadata(
        {"routing": "keep"},
        {"model_provider": "xai", "artifact_rag_scope": "project", "allow_broader_artifact_rag_scope": True},
        DELEGATED_CONTEXT_KEYS,
        qualified_id="app-builder.engineer",
        is_root_turn=True,
    )

    assert meta["routing"] == "keep" and meta["model_provider"] == "xai"
    assert meta["agent_id"] == "app-builder.engineer"
    assert meta["conversation_primary_agent_id"] == "app-builder.engineer"
    assert "artifact_rag_scope" not in meta and "allow_broader_artifact_rag_scope" not in meta


def test_a_nested_turn_names_the_agent_that_started_it() -> None:
    """A panelist a bundle tool starts names the facilitator as its caller, not as a sub-agent's parent."""
    meta = _build_child_metadata(
        {"agent_id": "roundtable.facilitator"},
        {},
        DELEGATED_CONTEXT_KEYS,
        qualified_id="roundtable.skeptic",
        is_root_turn=False,
    )

    assert meta["agent_id"] == "roundtable.skeptic"
    assert meta["calling_agent_id"] == "roundtable.facilitator"
    # The tool policy and the audit record read parent_agent_id: the panelist keeps its own rules.
    assert "parent_agent_id" not in meta
    assert "conversation_primary_agent_id" not in meta


def test_a_resumed_slice_keeps_its_caller_and_a_root_turn_has_none() -> None:
    resumed = _build_child_metadata(
        {"agent_id": "roundtable.skeptic", "calling_agent_id": "roundtable.facilitator"},
        {},
        DELEGATED_CONTEXT_KEYS,
        qualified_id="roundtable.skeptic",
        is_root_turn=False,
    )
    assert resumed["calling_agent_id"] == "roundtable.facilitator"

    root = _build_child_metadata(
        {"agent_id": "roundtable.facilitator"},
        {},
        DELEGATED_CONTEXT_KEYS,
        qualified_id="roundtable.facilitator",
        is_root_turn=True,
    )
    assert "calling_agent_id" not in root


def test_stream_frames_name_the_caller_as_parent_and_a_spawn_parent_first() -> None:
    from types import SimpleNamespace

    from motet.core.commands.context.streaming import _resolve_stream_parent_agent_id_plaintext

    called = SimpleNamespace(metadata={"agent_id": "roundtable.skeptic", "calling_agent_id": "roundtable.facilitator"})
    assert _resolve_stream_parent_agent_id_plaintext(called) == "roundtable.facilitator"

    spawned = SimpleNamespace(metadata={"agent_id": "core.default.spawn-1", "parent_agent_id": "core.default",
                                        "calling_agent_id": "roundtable.facilitator"})
    assert _resolve_stream_parent_agent_id_plaintext(spawned) == "core.default"

    root = SimpleNamespace(metadata={"agent_id": "roundtable.facilitator"})
    assert _resolve_stream_parent_agent_id_plaintext(root) is None
