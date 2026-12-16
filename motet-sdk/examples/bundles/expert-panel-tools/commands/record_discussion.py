"""
Motet SDK - Expert Panel Example: Record Discussion Command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    The last step of the discuss workflow: keep the finished panel (the
    optimist's, skeptic's and synthesizer's responses) in the bundle's
    user-scoped state, where the recall_discussion tool finds it in later
    conversations, and hand the synthesizer's assessment on as the
    workflow's ``final_response``.

    Demonstrates a workflow step that persists what earlier agent turns
    produced with motet.state, without changing the workflow's output.

Dependencies:
    - motet_sdk: command decorator and MotetContext typing
    - pydantic: structured command inputs
    - _panels: the user-scoped panel store in motet.state

Usage:
    Called by workflows/discuss.yaml after the synthesize step:
      expert-panel.record_discussion(
          topic="remote work",
          optimist="{{analyze_optimist.final_response}}",
          skeptic="{{analyze_skeptic.final_response}}",
          synthesizer="{{synthesize.final_response}}",
      )

Notes:
    - The panel is kept under ``panel:<topic-slug>`` (the topic's latest
      three panels). ``state_key`` in the result names it.
    - A failed write does not fail the panel: the result carries
      ``store_status: "error"`` and ``store_error``, and ``final_response``
      is the synthesis either way.
"""

from __future__ import annotations

from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet

from ._panels import save_discussion


class RecordDiscussionData(BaseCommandData):
    """Input for expert-panel.record_discussion."""

    topic: str = Field(..., description="Topic the panel discussed")
    optimist: str = Field(default="", description="The optimist agent's final response")
    skeptic: str = Field(default="", description="The skeptic agent's final response")
    synthesizer: str = Field(default="", description="The synthesizer agent's final response")


@motet.command(timeout_seconds=30)
def record_discussion(data: RecordDiscussionData, motet: MotetContext) -> Dict[str, Any]:
    """Keep the finished panel for later recall and pass the synthesis through."""
    state_key = None
    store_error = None
    try:
        state_key = save_discussion(
            motet,
            topic=data.topic,
            contributions={
                "optimist": data.optimist,
                "skeptic": data.skeptic,
                "synthesizer": data.synthesizer,
            },
            conversation_id=getattr(motet, "conversation_id", None),
        )
        store_status = "stored"
    except Exception as exc:
        store_status = "error"
        store_error = str(exc)
        motet.add_warning(f"The panel was not kept for recall_discussion: {exc}")

    return {
        "topic": data.topic,
        "final_response": data.synthesizer,
        "state_key": state_key,
        "store_status": store_status,
        "store_error": store_error,
    }
