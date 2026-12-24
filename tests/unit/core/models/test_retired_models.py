"""
Motet - retired provider models stay out of the registry

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    A model its provider has retired answers 404 to every call, so offering it
    makes anything that pins it fail only when it runs. These models were
    retired by their providers and must not be registered again.

Dependencies:
    - motet.core.models.specs: MODEL_REGISTRY

Usage:
    pytest tests/unit/core/models/test_retired_models.py -q

Notes:
    - On 2026-12-14 OpenAI answered "The model `<name>` has been deprecated"
      for the gpt models here and "does not exist or you do not have access
      to it" for o3 and o3-mini, which were removed too; Anthropic retired
      claude-opus-4-1 on 2026-08-05 and claude-sonnet-4-5 on 2026-11-30.
"""

import pytest

from motet.core.models.specs import MODEL_REGISTRY

RETIRED = [
    ("openai", "gpt-5"),
    ("openai", "gpt-5-mini"),
    ("openai", "gpt-5-nano"),
    ("openai", "gpt-4.1-nano"),
    ("openai", "o3"),
    ("openai", "o3-mini"),
    ("anthropic", "claude-opus-4-1-20250805"),
    ("anthropic", "claude-sonnet-4-5-20250929"),
    ("anthropic", "claude-sonnet-4.5"),
]


@pytest.mark.parametrize("provider,model", RETIRED)
def test_a_retired_model_is_not_offered(provider: str, model: str) -> None:
    assert model not in MODEL_REGISTRY.get(provider, {})
