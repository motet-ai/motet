"""
Motet - {{model}} in an agent's system prompt

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    An agent's system prompt can name the model its turn runs on with
    ``{{model}}``; agent_turn fills it in as ``provider/model``. The cursor
    example agent, which answers as the model an OpenAI client chose, uses it.

Dependencies:
    - motet.core.orchestration.turn.agent_turn: with_model_name
    - yaml: reads the cursor example bundle's agent definition

Usage:
    pytest tests/unit/core/orchestration/test_agent_prompt_model_name.py -q

Notes:
    - The turn chooses its model before it builds the prompt, so the name is
      the one the turn's model calls use.
"""

import importlib
from pathlib import Path

import yaml

agent_turn = importlib.import_module("motet.core.orchestration.turn.agent_turn")

_CURSOR_AGENTS = (
    Path(__file__).resolve().parents[4]
    / "motet-sdk/examples/bundles/cursor/agents/agents.yaml"
)


def test_the_placeholder_reads_as_the_turns_provider_and_model() -> None:
    prompt = "This request runs on {{model}}. Say so when asked."
    assert agent_turn.with_model_name(prompt, "openai", "gpt-5.4-mini") == (
        "This request runs on openai/gpt-5.4-mini. Say so when asked."
    )


def test_an_unset_model_reads_as_the_stacks_default() -> None:
    expected = f"{agent_turn.DEFAULT_MODEL_PROVIDER}/{agent_turn.DEFAULT_MODEL_NAME}"
    assert agent_turn.with_model_name("On {{model}}.", None, None) == f"On {expected}."


def test_a_prompt_without_the_placeholder_is_unchanged() -> None:
    prompt = "Be brief. Template text like {{topic}} is left alone."
    assert agent_turn.with_model_name(prompt, "openai", "gpt-5.4-mini") == prompt


def test_the_cursor_agent_names_its_model() -> None:
    agents = yaml.safe_load(_CURSOR_AGENTS.read_text())["agents"]
    backend = next(a for a in agents if a["agent_id"] == "backend")
    assert agent_turn.MODEL_PLACEHOLDER in backend["system_prompt"]
