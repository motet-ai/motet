"""
Motet - Memory evaluation layer 2: starting-tools comparison tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Unit tests for ``layer2.compare_runs`` (``--compare ON OFF``): the
    rates side by side, per step kind the mean model calls and the share
    of turns that called a memory tool, and the turns that changed.

Dependencies:
    - pytest
    - tests.evaluation.memory.layer2

Usage:
    pytest tests/unit/evaluation/test_memory_layer2_compare.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from tests.evaluation.memory.layer2 import compare_runs

pytestmark = pytest.mark.unit


def _report(ask_calls: int, ask_tools: List[List[str]], turn_calls: int) -> Dict[str, Any]:
    return {"metrics": {"ask_pass_rate": 0.9, "ask_single_call_rate": 0.5, "model_calls": ask_calls + turn_calls},
            "cases": {"s1": {"steps": [
                {"index": 1, "kind": "turn", "model_calls": turn_calls, "passed": True, "tools": []},
                {"index": 2, "kind": "ask", "model_calls": ask_calls, "passed": True, "tools": ask_tools},
            ]}}}


def test_compare_shows_extra_calls_and_memory_tool_use_per_kind() -> None:
    text = compare_runs(_report(2, [["core.memory_recall", "success"]], 1), _report(1, [], 1))
    assert "| ask | 2.00 | 1.00 | 1.000 | 0.000 |" in text
    assert "| turn | 1.00 | 1.00 | 0.000 | 0.000 |" in text
    assert "s1 step 2" in text and "s1 step 1" not in text
