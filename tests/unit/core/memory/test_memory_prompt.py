"""
Motet - Memory Prompt Section Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Unit tests for the memory section an agent turn adds to the agent's
    system prompt: automatic memory with extraction on, the memory tools
    with it off, nothing with memory off, and the turn leaving the prompt
    as written when the policy cannot be read.

Dependencies:
    - pytest monkeypatch for the policy resolver
    - motet.core.memory.prompt and motet.core.orchestration.turn.agent_turn

Usage:
    pytest tests/unit/core/memory/test_memory_prompt.py -q

Notes:
    - Policies are SimpleNamespace stand-ins with ``memory`` and ``extraction``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.memory.prompt import memory_prompt_section, with_memory_section

pytestmark = pytest.mark.unit


def test_extraction_on_means_no_tool_to_remember_or_forget() -> None:
    section = memory_prompt_section(SimpleNamespace(memory=True, extraction=True))
    assert "you do not need a tool" in section
    assert "core.memory_store" not in section
    assert '"core.conversation_search"' in section


def test_extraction_off_names_the_memory_tools() -> None:
    section = memory_prompt_section(SimpleNamespace(memory=True, extraction=False))
    assert '"core.memory_store"' in section and '"core.memory_forget"' in section
    assert "you do not need a tool" not in section
    assert '"core.conversation_search"' in section


def test_memory_off_or_unknown_adds_nothing() -> None:
    assert memory_prompt_section(SimpleNamespace(memory=False, extraction=True)) == ""
    assert memory_prompt_section(None) == ""
    assert with_memory_section("Be brief.", SimpleNamespace(memory=False, extraction=False)) == "Be brief."


def test_the_section_follows_the_agent_prompt() -> None:
    prompt = with_memory_section("Be brief.\n", SimpleNamespace(memory=True, extraction=True))
    assert prompt.startswith("Be brief.\n\nMemory:")
    assert with_memory_section("", SimpleNamespace(memory=True, extraction=True)).startswith("Memory:")


def test_an_unreadable_policy_leaves_the_agent_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    agent_turn = importlib.import_module("motet.core.orchestration.turn.agent_turn")

    def _unreadable(*_a, **_k):
        raise RuntimeError("policy projection unreadable")

    monkeypatch.setattr("motet.core.memory.policy.resolve_memory_policy", _unreadable)
    motet = SimpleNamespace(tenant_id="acme", project_id="default")
    policy = agent_turn._turn_memory_policy(motet, "core.default")
    assert policy is None
    assert agent_turn._with_memory_section("Be brief.", policy) == "Be brief."

    monkeypatch.setattr("motet.core.memory.policy.resolve_memory_policy",
                        lambda *_a, **_k: SimpleNamespace(memory=True, extraction=True))
    policy = agent_turn._turn_memory_policy(motet, "core.default")
    assert "Earlier conversations" in agent_turn._with_memory_section("Be brief.", policy)
