"""
Motet - Image model pricing tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    Every image model in the catalog carries a price, so a
    ``core.image_generation`` call is recorded with a cost: $5 per million
    input tokens and $30 per million image output tokens. The adapter reports
    one input count, so every input token is priced at the text rate.

Dependencies:
    - motet.core.cost: CostCalculator, get_model_pricing
    - motet.core.config, motet.core.models.specs: the default image model and the catalog
    - motet.core.types: LLMUsage (the usage an image call reports)

Usage:
    pytest tests/unit/core/cost/test_image_model_pricing.py -q

Notes:
    - Pure arithmetic; no Redis, no network.
    - Rates are per million tokens in the expected values for readability.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from motet.core.config import get_config
from motet.core.cost import CostCalculator, get_model_pricing
from motet.core.models.specs import CAP_IMAGE_GENERATION, MODEL_REGISTRY
from motet.core.types import LLMUsage

M = 1_000_000


IMAGE_MODELS = ("gpt-image-2.6-flare", "gpt-image-2.6-sunburst", "gpt-image-2")


def test_the_default_image_model_is_in_the_catalog() -> None:
    cfg = get_config()
    assert cfg.image_model_name == "gpt-image-2.6-sunburst"
    spec = MODEL_REGISTRY[cfg.image_model_provider][cfg.image_model_name]
    assert CAP_IMAGE_GENERATION in spec.capabilities


@pytest.mark.parametrize("model", IMAGE_MODELS)
def test_the_image_model_has_a_catalog_price(model: str) -> None:
    pricing = get_model_pricing("openai", model)
    assert pricing is not None
    assert pricing.input_per_1k * 1000 == Decimal("5")
    assert pricing.output_per_1k * 1000 == Decimal("30")


@pytest.mark.parametrize("model", IMAGE_MODELS)
def test_an_image_call_is_priced_from_its_tokens(model: str) -> None:
    """A text prompt of 60 tokens that drew 4,160 image output tokens."""
    usage = LLMUsage(prompt_tokens=60, output_tokens=4_160, total_tokens=4_220)
    priced = CostCalculator().price_call("openai", model, usage)
    assert priced is not None
    cost, full = priced
    assert cost == pytest.approx((60 * 5 + 4_160 * 30) / M)
    assert full == pytest.approx(cost)
