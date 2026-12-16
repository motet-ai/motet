"""
Motet - Cache-write pricing by cache lifetime tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Anthropic bills prompt-cache writes by lifetime: 5-minute writes at 1.25x the
    input rate and 1-hour writes at 2x, on every rate card (Claude Haiku 5.5's
    long-prompt card included). ``ModelPricing.cache_write_per_1k`` prices
    default-lifetime writes and ``cache_write_1h_per_1k`` prices 1-hour writes.
    The Anthropic adapter copies ``usage.cache_creation.ephemeral_1h_input_tokens``
    into canonical ``cache_creation_1h_tokens``; the calculator prices that part at
    the 1-hour rate and the rest of ``cache_creation_tokens`` at the 5-minute rate.
    The adapter's own breakpoints request the default 5-minute lifetime.

Dependencies:
    - motet.core.cost: CostCalculator, ModelPricing, PricingTier, get_model_pricing
    - motet.core.models.specs: MODEL_REGISTRY (registered Anthropic rates)
    - motet.core.models.adapters.providers.anthropic_messages: usage parsing and
      cache_control placement

Usage:
    pytest tests/unit/core/cost/test_cache_write_pricing.py -q

Notes:
    - Pure arithmetic and request shaping; no Redis, no network.
    - Rates are per million tokens in the expected values for readability.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from motet.core.cost import CostCalculator, ModelPricing, PricingTier, get_model_pricing
from motet.core.models.adapters.providers.anthropic_messages import (
    _canonical_tools_to_anthropic,
    _extract_system_and_messages,
    _parse_usage,
)
from motet.core.models.specs import MODEL_REGISTRY
from motet.core.types import CanonicalToolSchema, LLMUsage, Message

M = 1_000_000


def _price(model: str, usage: LLMUsage) -> float:
    return CostCalculator().calculate_cost_canonical("anthropic", model, usage)


# ── Registered rates ────────────────────────────────────────────────────────


@pytest.mark.parametrize("model", sorted(MODEL_REGISTRY["anthropic"]))
def test_every_anthropic_model_prices_writes_by_lifetime(model: str) -> None:
    pricing = MODEL_REGISTRY["anthropic"][model].pricing
    assert pricing.cache_write_per_1k == pricing.input_per_1k * Decimal("1.25")
    assert pricing.cache_write_1h_per_1k == pricing.input_per_1k * 2
    for tier in pricing.prompt_tiers:
        assert tier.cache_write_per_1k == tier.input_per_1k * Decimal("1.25")
        assert tier.cache_write_1h_per_1k == tier.input_per_1k * 2


@pytest.mark.parametrize(
    "model,input_mtok,read_mtok,write_5m_mtok,write_1h_mtok",
    [
        ("claude-fable-5-1", "10", "0.25", "12.50", "20"),
        ("claude-opus-5-5", "4", "0.20", "5", "8"),
        ("claude-sonnet-5-5", "2", "0.20", "2.50", "4"),
        ("claude-haiku-5-5", "0.10", "0.01", "0.125", "0.20"),
    ],
)
def test_current_models_match_the_published_cache_rates(
    model: str, input_mtok: str, read_mtok: str, write_5m_mtok: str, write_1h_mtok: str
) -> None:
    p = get_model_pricing("anthropic", model)
    k = Decimal(1000)
    assert p.input_per_1k * k == Decimal(input_mtok)
    assert p.input_per_1k * (100 - p.cache_read_discount_pct) / 100 * k == Decimal(read_mtok)
    assert p.cache_write_per_1k * k == Decimal(write_5m_mtok)
    assert p.cache_write_1h_per_1k * k == Decimal(write_1h_mtok)


def test_haiku_5_5_long_prompt_card_cache_rates() -> None:
    card = get_model_pricing("anthropic", "claude-haiku-5-5").for_prompt(100_001)
    k = Decimal(1000)
    assert card.input_per_1k * k == Decimal("0.50")
    assert card.input_per_1k * (100 - card.cache_read_discount_pct) / 100 * k == Decimal("0.05")
    assert card.cache_write_per_1k * k == Decimal("0.625")
    assert card.cache_write_1h_per_1k * k == Decimal("1.00")


# ── Turns ───────────────────────────────────────────────────────────────────


def test_sonnet_5_5_turn_with_5_minute_writes() -> None:
    """The adapter's default: every write is a 5-minute write at 1.25x input."""
    usage = _parse_usage(
        {
            "usage": {
                "input_tokens": 500,
                "cache_read_input_tokens": 1_000,
                "cache_creation_input_tokens": 1_500,
                "cache_creation": {"ephemeral_5m_input_tokens": 1_500, "ephemeral_1h_input_tokens": 0},
                "output_tokens": 200,
            }
        }
    )
    expected = (500 * 2 + 1_000 * 0.20 + 1_500 * 2.50 + 200 * 10) / M
    assert _price("claude-sonnet-5-5", usage) == pytest.approx(expected)


def test_writes_without_a_lifetime_split_are_5_minute_writes() -> None:
    usage = LLMUsage(prompt_tokens=3_000, cache_read_tokens=1_000, cache_creation_tokens=1_500, output_tokens=0)
    expected = (500 * 4 + 1_000 * 0.20 + 1_500 * 5) / M
    assert _price("claude-opus-5-5", usage) == pytest.approx(expected)


def test_opus_5_5_turn_with_1_hour_writes() -> None:
    usage = _parse_usage(
        {
            "usage": {
                "input_tokens": 100,
                "cache_read_input_tokens": 50_000,
                "cache_creation_input_tokens": 8_000,
                "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 8_000},
                "output_tokens": 1_000,
            }
        }
    )
    assert usage.cache_creation_1h_tokens == 8_000
    expected = (100 * 4 + 50_000 * 0.20 + 8_000 * 8 + 1_000 * 20) / M
    assert _price("claude-opus-5-5", usage) == pytest.approx(expected)


def test_fable_5_1_turn_with_both_lifetimes() -> None:
    usage = _parse_usage(
        {
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 20_000,
                "cache_creation_input_tokens": 3_000,
                "cache_creation": {"ephemeral_5m_input_tokens": 1_000, "ephemeral_1h_input_tokens": 2_000},
                "output_tokens": 0,
            }
        }
    )
    expected = (10 * 10 + 20_000 * 0.25 + 1_000 * 12.50 + 2_000 * 20) / M
    assert _price("claude-fable-5-1", usage) == pytest.approx(expected)


def test_haiku_5_5_short_prompt_with_writes() -> None:
    usage = LLMUsage(prompt_tokens=90_000, cache_read_tokens=60_000, cache_creation_tokens=29_000, output_tokens=500)
    expected = (1_000 * 0.10 + 60_000 * 0.01 + 29_000 * 0.125 + 500 * 0.50) / M
    assert _price("claude-haiku-5-5", usage) == pytest.approx(expected)


def test_haiku_5_5_long_prompt_with_writes_of_both_lifetimes() -> None:
    """Writes count toward the 100K threshold and are priced on the long-prompt card."""
    usage = LLMUsage(
        prompt_tokens=150_000,
        cache_read_tokens=90_000,
        cache_creation_tokens=59_000,
        cache_creation_1h_tokens=19_000,
        output_tokens=1_000,
    )
    expected = (1_000 * 0.50 + 90_000 * 0.05 + 40_000 * 0.625 + 19_000 * 1.00 + 1_000 * 2.50) / M
    assert _price("claude-haiku-5-5", usage) == pytest.approx(expected)


def test_price_call_baseline_keeps_the_write_lifetimes() -> None:
    """The no-discount baseline drops only the read discount; writes stay at their rates."""
    usage = LLMUsage(
        prompt_tokens=10_000,
        cache_read_tokens=6_000,
        cache_creation_tokens=3_000,
        cache_creation_1h_tokens=1_000,
        output_tokens=0,
    )
    cost, full = CostCalculator().price_call("anthropic", "claude-sonnet-5-5", usage)
    writes = (2_000 * 2.50 + 1_000 * 4) / M
    assert cost == pytest.approx((1_000 * 2 + 6_000 * 0.20) / M + writes)
    assert full == pytest.approx((7_000 * 2) / M + writes)


# ── Fallbacks ───────────────────────────────────────────────────────────────


def test_1_hour_rate_falls_back_to_the_write_rate_then_input() -> None:
    usage = LLMUsage(prompt_tokens=2_000, cache_creation_tokens=2_000, cache_creation_1h_tokens=1_000)
    with_write = ModelPricing(input_per_1k=Decimal("0.001"), output_per_1k=Decimal("0"),
                              cache_write_per_1k=Decimal("0.003"))
    input_only = ModelPricing(input_per_1k=Decimal("0.001"), output_per_1k=Decimal("0"))
    calc = CostCalculator(tenant_pricing_overrides={"t": {"w": with_write, "i": input_only}})
    assert calc.calculate_cost_canonical("x", "w", usage, tenant_id="t") == pytest.approx(2 * 0.003)
    assert calc.calculate_cost_canonical("x", "i", usage, tenant_id="t") == pytest.approx(2 * 0.001)


def test_a_tier_card_carries_its_own_1_hour_rate() -> None:
    card = ModelPricing(
        input_per_1k=Decimal("0.001"),
        output_per_1k=Decimal("0.002"),
        cache_write_1h_per_1k=Decimal("0.002"),
        prompt_tiers=(
            PricingTier(above_prompt_tokens=10, input_per_1k=Decimal("0.01"), output_per_1k=Decimal("0.02"),
                        cache_write_1h_per_1k=Decimal("0.02")),
        ),
    ).for_prompt(11)
    assert card.cache_write_1h_per_1k == Decimal("0.02")


def test_1_hour_tokens_never_exceed_the_writes() -> None:
    usage = LLMUsage(prompt_tokens=1_000, cache_creation_tokens=1_000, cache_creation_1h_tokens=5_000)
    assert _price("claude-sonnet-5-5", usage) == pytest.approx(1_000 * 4 / M)


# ── Requested lifetime ──────────────────────────────────────────────────────


def test_adapter_breakpoints_request_the_default_5_minute_lifetime() -> None:
    system, _ = _extract_system_and_messages(
        [Message(role="system", content="stable"), Message(role="user", content="hi")],
        enable_prompt_caching=True,
    )
    tools = _canonical_tools_to_anthropic(
        [CanonicalToolSchema(name="t", json_schema={"type": "object", "properties": {}})],
        enable_prompt_caching=True,
    )
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    assert tools[-1]["cache_control"] == {"type": "ephemeral"}


def test_usage_without_a_lifetime_split_leaves_1_hour_unset() -> None:
    usage = _parse_usage({"usage": {"input_tokens": 5, "cache_creation_input_tokens": 100, "output_tokens": 1}})
    assert usage.cache_creation_tokens == 100
    assert usage.cache_creation_1h_tokens is None
