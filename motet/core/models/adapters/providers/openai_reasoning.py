"""
Motet - OpenAI Reasoning Effort

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Which OpenAI models reason, which reasoning efforts each accepts, and the
    effort a request sends. Shared by the Responses and Chat Completions
    adapters so both map Motet's canonical effort the same way.

    A reasoning model always reasons; when a request sends no effort OpenAI
    applies the model's own default (medium on gpt-5.6 and gpt-6). So the
    adapters send the turn's effort on every call to a reasoning model, with
    thinking on or off; thinking on adds reasoning summaries on top.

Dependencies:
    - motet.core.types: normalize_reasoning_effort clamps the canonical effort to a model's subset

Usage:
    from motet.core.models.adapters.providers.openai_reasoning import (
        is_openai_reasoning_model, openai_reasoning_effort,
    )

    if is_openai_reasoning_model("gpt-6-luna"):
        effort = openai_reasoning_effort({"reasoning_effort": "none"}, "gpt-6-luna", responses=True)  # "none"

Notes:
    - Verified against the live API (2026-10-23): ``none`` is accepted by
      gpt-5.1, gpt-5.2, gpt-5.4 (and mini, nano), gpt-5.5, gpt-5.6 (and sol,
      terra, luna), gpt-6-luna and gpt-6.1-terra, and refused by gpt-6-astra,
      gpt-6.2-sol, gpt-6.3-astra, gpt-5,
      gpt-5-mini, gpt-5-nano, o3 and o4-mini. A model without ``none`` gets
      its cheapest rung.
    - ``max`` is gpt-5.6 and gpt-6 on Responses only; Chat Completions clamps to ``xhigh``.
"""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet

from ....types import ReasoningEffort, normalize_reasoning_effort

_BASE_EFFORTS: FrozenSet[str] = frozenset({"low", "medium", "high", "xhigh"})
# gpt-5.<minor> with a minor version of 1 or more (gpt-5.1, gpt-5.4-mini, gpt-5.6-luna, ...).
_GPT5_POINT_RELEASE = re.compile(r"^gpt-5\.[1-9]")


def is_openai_reasoning_model(model_name: str) -> bool:
    """True for the OpenAI families that always reason (o-series, gpt-5, gpt-6)."""
    model = (model_name or "").lower().strip()
    return model.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6"))


def openai_model_supports_max_effort(model_name: str) -> bool:
    """True when the Responses API accepts ``reasoning.effort=max`` (gpt-5.6 and gpt-6)."""
    model = (model_name or "").lower().strip()
    return model == "gpt-5.6" or model.startswith("gpt-5.6-") or model.startswith("gpt-6")


def openai_model_caches_instructions(model_name: str) -> bool:
    """False from GPT-6.2 on: those models put ``instructions`` after ``input``, where the prompt cache misses it."""
    match = re.match(r"gpt-(\d+)(?:\.(\d+))?", (model_name or "").lower().strip())
    return not match or (int(match.group(1)), int(match.group(2) or 0)) < (6, 2)


def openai_model_supports_no_reasoning(model_name: str) -> bool:
    """True when the model accepts ``reasoning.effort=none`` (gpt-5.1 and later, gpt-6-luna, gpt-6.1-terra)."""
    model = (model_name or "").lower().strip()
    return bool(_GPT5_POINT_RELEASE.match(model)) or model.startswith(("gpt-6-luna", "gpt-6.1-terra"))


def openai_reasoning_efforts(model_name: str, *, responses: bool) -> FrozenSet[str]:
    """The efforts this model accepts on the Responses API (``responses``) or Chat Completions."""
    efforts = set(_BASE_EFFORTS)
    if responses and openai_model_supports_max_effort(model_name):
        efforts.add("max")
    if openai_model_supports_no_reasoning(model_name):
        efforts.add("none")
    return frozenset(efforts)


def openai_reasoning_effort(settings: Dict[str, Any], model_name: str, *, responses: bool) -> ReasoningEffort:
    """The request's ``reasoning_effort`` (default medium) clamped to what the model accepts."""
    return normalize_reasoning_effort(
        settings.get("reasoning_effort"),
        default="medium",
        supported=openai_reasoning_efforts(model_name, responses=responses),
    )
