"""
Motet - Observation Budgets

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    The two character budgets for a live tool observation, read once from
    the environment. The agentic loop clips every tool message to one of
    them by the tool's presentation.observation_clip side, and tools that
    page an artifact (core.artifact_read) size their window from the head
    budget so one page is exactly what the loop would have kept. Living in
    the tools package keeps builtin tools from importing the reasoning
    layer for a number.

Dependencies:
    - motet.core.utils.env: reads MOTET_AGENTIC_TOOL_OBSERVATION_MAX_CHARS
      and MOTET_AGENTIC_SNAPSHOT_OBSERVATION_MAX_CHARS

Usage:
    from motet.core.tools.observation_budget import (
        HEAD_OBSERVATION_MAX_CHARS,
        TAIL_OBSERVATION_MAX_CHARS,
    )

Notes:
    - Head (48k default) is the default side: page text, lists, ranked results
      and windows of the windowed tools. Tail (8k default) is declared by the
      shell tools, whose verdict is at the end.
    - A malformed or non-positive environment value falls back to the
      default rather than disabling the clip.
"""

from __future__ import annotations

from motet.core.utils.env import env_int

_TAIL_DEFAULT = 8_000
_HEAD_DEFAULT = 48_000


def _read_budget(name: str, default: int) -> int:
    value = env_int(name, default)
    return value if value > 0 else default


#: Live-observation budget for observation_clip=tail (the shell tools).
TAIL_OBSERVATION_MAX_CHARS = _read_budget(
    "MOTET_AGENTIC_TOOL_OBSERVATION_MAX_CHARS", _TAIL_DEFAULT
)

#: Live-observation budget for observation_clip=head, the default side, and
#: the size of one window of a windowed tool. Matches the browser tool's
#: preferred token budget.
HEAD_OBSERVATION_MAX_CHARS = _read_budget(
    "MOTET_AGENTIC_SNAPSHOT_OBSERVATION_MAX_CHARS", _HEAD_DEFAULT
)
