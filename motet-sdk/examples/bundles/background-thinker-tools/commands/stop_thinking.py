"""
Motet SDK - Background Thinker Example: Stop Thinking Command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
Manage the lifecycle of background thinking schedules: cancel, suspend,
or resume an active schedule by topic or direct schedule ID. Looks up
schedule IDs from the bundle's user-scoped state (kept by start_thinking)
and changes the schedule through ``motet.schedules``, which acts only on
the schedules this bundle created.

Dependencies:
- motet_sdk: command decorator and MotetContext typing
- pydantic: structured command inputs
- motet.schedules: suspend / resume / cancel of the bundle's own schedule
- _insights: the user-scoped schedule record in motet.state

Usage:
  # Cancel by topic (looks up the stored schedule ID)
  background-thinker.stop_thinking(topic="quantum computing", action="cancel")

  # Suspend by schedule ID
  background-thinker.stop_thinking(schedule_id="sch_abc123", action="suspend")

  # Resume a suspended schedule
  background-thinker.stop_thinking(schedule_id="sch_abc123", action="resume")

Notes:
- "cancel" stops the schedule for good (it never fires again); "suspend"
  pauses it and "resume" reactivates it.
- When managing by topic, this command reads the schedule_id that
  start_thinking / start_thinking_tool kept under ``schedule:<topic-slug>``.
  A successful cancel drops that record.
- The change raises when the runtime refuses it (a schedule this bundle did
  not create, or a status that does not allow the change), so the command
  fails and the topic record stays.
- Needs ``schedules: manage`` in the manifest and no tool.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet

from . import _insights as store


class StopThinkingData(BaseCommandData):
    """Input for background-thinker.stop_thinking."""

    topic: Optional[str] = Field(
        default=None,
        description="Topic to stop thinking about (looks up the schedule stored for it)",
    )
    schedule_id: Optional[str] = Field(
        default=None,
        description="Direct schedule ID to manage (takes precedence over topic lookup)",
    )
    action: str = Field(
        default="cancel",
        description="Lifecycle action: 'cancel', 'suspend', or 'resume'",
    )


@motet.command(timeout_seconds=30)
def stop_thinking(data: StopThinkingData, motet: MotetContext) -> Dict[str, Any]:
    """Cancel, suspend, or resume a background thinking schedule."""

    sid = data.schedule_id
    if not sid and data.topic:
        sid = store.find_schedule_id(motet, data.topic)

    if not sid:
        return {
            "status": "not_found",
            "message": "No schedule found. Provide a schedule_id or a topic with an active schedule.",
            "topic": data.topic,
            "action": data.action,
        }

    action = (data.action or "cancel").strip().lower()
    result = store.change_schedule(motet, sid, action)
    if action == "cancel" and data.topic:
        try:
            store.forget_schedule(motet, data.topic, sid)
        except Exception as exc:
            motet.add_warning(f"Schedule cancelled but its topic record was not dropped: {exc}")
    return {
        "status": "success",
        "schedule_id": sid,
        "action": action,
        "topic": data.topic,
        "result": result,
    }
