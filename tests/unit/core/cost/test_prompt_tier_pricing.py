"""
Motet - Prompt-length rate card and whole-prompt usage tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    A model can carry higher rate cards chosen by prompt length
    (``ModelPricing.prompt_tiers``). The calculator picks the card from the whole
    prompt, which is canonical ``prompt_tokens``: uncached tokens plus cache reads
    and cache writes. Claude Haiku 5.5 is $0.10 / $0.50 per MTok up to 100K prompt
    tokens and $0.50 / $2.50 above. The Anthropic adapter reports
    ``prompt_tokens`` as that whole prompt (Anthropic's own ``input_tokens`` counts
    only the uncached tail).

Dependencies:
    - motet.core.cost: CostCalculator, ModelPricing, PricingTier
    - motet.core.models.adapters.providers.anthropic_messages._parse_usage

Usage:
    pytest tests/unit/core/cost/test_prompt_tier_pricing.py -q

Notes:
    - Pure arithmetic; no Redis, no network.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from motet.core.cost import CostCalculator, ModelPricing, PricingTier
from motet.core.types import LLMUsage


def _two_card_pricing() -> ModelPricing:
    return ModelPricing(
        input_per_1k=Decimal("0.001"),
        output_per_1k=Decimal("0.002"),
        prompt_tiers=(
            PricingTier(above_prompt_tokens=1000, input_per_1k=Decimal("0.01"), output_per_1k=Decimal("0.02")),
            PricingTier(above_prompt_tokens=5000, input_per_1k=Decimal("0.1"), output_per_1k=Decimal("0.2")),
        ),
    )


@pytest.mark.parametrize(
    "prompt,expected_input",
    [(0, "0.001"), (1000, "0.001"), (1001, "0.01"), (5000, "0.01"), (5001, "0.1")],
)
def test_the_card_is_the_highest_threshold_the_prompt_exceeds(prompt: int, expected_input: str) -> None:
    card = _two_card_pricing().for_prompt(prompt)
    assert card.input_per_1k == Decimal(expected_input)


def test_a_tier_card_falls_back_to_its_own_rates() -> None:
    card = ModelPricing(
        input_per_1k=Decimal("0.001"),
        output_per_1k=Decimal("0.002"),
        cache_write_per_1k=Decimal("0.00125"),
        reasoning_per_1k=Decimal("0.002"),
        prompt_tiers=(PricingTier(above_prompt_tokens=10, input_per_1k=Decimal("0.01"), output_per_1k=Decimal("0.02")),),
    ).for_prompt(11)
    assert card.cache_write_per_1k is None  # → this card's input rate
    assert card.reasoning_per_1k is None  # → this card's output rate
    assert card.prompt_tiers == ()


def test_a_single_card_model_is_returned_unchanged() -> None:
    pricing = ModelPricing(input_per_1k=Decimal("0.001"), output_per_1k=Decimal("0.002"))
    assert pricing.for_prompt(10_000_000) is pricing


def test_haiku_5_5_short_prompt_is_on_the_base_card() -> None:
    usage = LLMUsage(prompt_tokens=100_000, output_tokens=1_000)
    cost = CostCalculator().calculate_cost_canonical("anthropic", "claude-haiku-5-5", usage)
    assert cost == pytest.approx(100_000 * 0.10 / 1e6 + 1_000 * 0.50 / 1e6)


def test_haiku_5_5_long_prompt_is_on_the_higher_card() -> None:
    usage = LLMUsage(prompt_tokens=100_001, output_tokens=1_000)
    cost = CostCalculator().calculate_cost_canonical("anthropic", "claude-haiku-5-5", usage)
    assert cost == pytest.approx(100_001 * 0.50 / 1e6 + 1_000 * 2.50 / 1e6)


def test_haiku_5_5_cached_tokens_count_toward_the_threshold() -> None:
    """A 150K prompt with 140K read from cache is a long prompt, discount at the long card."""
    usage = LLMUsage(prompt_tokens=150_000, cache_read_tokens=140_000, output_tokens=100)
    cost = CostCalculator().calculate_cost_canonical("anthropic", "claude-haiku-5-5", usage)
    expected = 10_000 * 0.50 / 1e6 + 140_000 * 0.50 * 0.1 / 1e6 + 100 * 2.50 / 1e6
    assert cost == pytest.approx(expected)


def test_cache_writes_are_priced_once_at_the_write_rate() -> None:
    """prompt_tokens includes cache writes; they are not also charged at the full input rate."""
    usage = LLMUsage(prompt_tokens=3_000, cache_read_tokens=1_000, cache_creation_tokens=1_500, output_tokens=0)
    cost = CostCalculator().calculate_cost_canonical("anthropic", "claude-sonnet-5-5", usage)
    # Sonnet 5.5: $2/MTok input, 90% cache-read discount, 5-minute writes at $2.50/MTok.
    expected = 500 * 2 / 1e6 + 1_000 * 2 * 0.1 / 1e6 + 1_500 * 2.5 / 1e6
    assert cost == pytest.approx(expected)


def test_providers_without_cache_writes_are_priced_as_before() -> None:
    usage = LLMUsage(prompt_tokens=10_000, cache_read_tokens=4_000, output_tokens=1_000)
    pricing = CostCalculator().calculate_cost_canonical("openai", "gpt-4o-mini", usage)
    from motet.core.cost import get_model_pricing

    p = get_model_pricing("openai", "gpt-4o-mini")
    rate_in, rate_out = float(p.input_per_1k), float(p.output_per_1k)
    discount = float(p.cache_read_discount_pct) / 100
    expected = 6 * rate_in + 4 * rate_in * (1 - discount) + 1 * rate_out
    assert pricing == pytest.approx(expected)


def test_price_call_baseline_uses_the_same_card() -> None:
    usage = LLMUsage(prompt_tokens=200_000, cache_read_tokens=190_000, output_tokens=0)
    cost, full = CostCalculator().price_call("anthropic", "claude-haiku-5-5", usage)
    assert full == pytest.approx(200_000 * 0.50 / 1e6)
    assert cost == pytest.approx(10_000 * 0.50 / 1e6 + 190_000 * 0.05 / 1e6)


def test_anthropic_usage_reports_the_whole_prompt() -> None:
    from motet.core.models.adapters.providers.anthropic_messages import _parse_usage

    usage = _parse_usage(
        {
            "usage": {
                "input_tokens": 40,
                "cache_read_input_tokens": 120_000,
                "cache_creation_input_tokens": 2_000,
                "output_tokens": 10,
            }
        }
    )
    assert usage.prompt_tokens == 122_040
    assert usage.cache_read_tokens == 120_000
    assert usage.cache_creation_tokens == 2_000
    assert usage.total_tokens == 122_050


def test_anthropic_usage_without_cache_fields_is_input_tokens() -> None:
    from motet.core.models.adapters.providers.anthropic_messages import _parse_usage

    usage = _parse_usage({"usage": {"input_tokens": 596, "output_tokens": 61}})
    assert usage.prompt_tokens == 596
    assert usage.total_tokens == 657
