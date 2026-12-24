"""
Motet - OpenAI Responses system prompt placement tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    The Responses adapter sends the system prompt where the provider's prompt
    cache covers it: a leading developer message on OpenAI models from GPT-6.2
    on, `instructions` everywhere else.

Dependencies:
    - pytest

Usage:
    pytest tests/unit/core/providers/test_openai_system_prompt_placement.py -q

Notes:
    - No network: only the request parameters are built.
"""

from typing import Any, Dict

import pytest

from motet.core.models.adapters.providers.openai_responses import OpenAIResponsesAdapter

USER = {"role": "user", "content": "Hello"}


def _place(provider: str, model: str) -> Dict[str, Any]:
    adapter = OpenAIResponsesAdapter(provider=provider, adapter_name="responses", credentials={})
    params: Dict[str, Any] = {"input": [USER]}
    adapter._set_system_prompt(params, "You are a clerk.", model)
    return params


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.3-astra", "gpt-7"])
def test_newer_openai_models_take_the_system_prompt_as_a_developer_message(model: str) -> None:
    assert _place("openai", model) == {"input": [{"role": "developer", "content": "You are a clerk."}, USER]}


@pytest.mark.parametrize(
    "provider,model",
    [("openai", "gpt-6.1-terra"), ("openai", "gpt-6-luna"), ("openai", "gpt-4.1"), ("openai", "o3"), ("xai", "gpt-7")],
)
def test_other_models_and_providers_take_instructions(provider: str, model: str) -> None:
    assert _place(provider, model) == {"input": [USER], "instructions": "You are a clerk."}
