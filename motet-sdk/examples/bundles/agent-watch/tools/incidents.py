"""
Motet SDK - Agent Watch Example: incidents Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-09

Description:
    ``agent-watch.incidents`` lets any agent answer "what is broken right
    now?" from the incidents agent-watch's handlers keep: each tool's
    status, failure count, error types, outside alerts and diagnosis.

Dependencies:
    - motet_sdk: ``@motet.tool``, ``get_motet_context``
    - commands/_incidents: the incident record in bundle state

Usage:
    agent-watch.incidents(status="open")

Notes:
    - A tool reads its bundle's state through ``get_motet_context().state``.
    - It reads only; resolving is the ``agent-watch.resolve_incident``
      command.
"""

from __future__ import annotations

from typing import Any, Dict, Literal

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet

from ..commands._incidents import list_incidents, recent_alerts, settings

INCIDENTS_DESCRIPTION = (
    "List the incidents agent-watch opened for tools that keep failing in this tenant, with each "
    "one's failure count, error types, outside alerts and diagnosis. Use when someone asks what is "
    "broken, why a tool keeps failing, or before relying on a tool that failed recently. Do not use "
    "it to close an incident; run the agent-watch.resolve_incident command for that. Returns the "
    "incidents, newest first, the latest outside alerts and the current threshold and window."
)


class IncidentsParams(BaseModel):
    """Which incidents to list."""

    status: Literal["open", "resolved", "all"] = Field(
        "open", description="open (the default), resolved, or all: which incidents to list"
    )


def _summary(incident: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": incident["id"],
        "tool_name": incident["tool_name"],
        "status": incident["status"],
        "cause": incident["cause"],
        "opened_at": incident["opened_at"],
        "failures": incident["failures"],
        "error_types": incident["error_types"],
        "alerts": [a["title"] for a in incident.get("alerts") or []],
        "diagnosis": incident.get("diagnosis") or "not written yet",
        "diagnosis_artifact_id": incident.get("diagnosis_artifact_id"),
        "resolution": incident.get("resolution"),
    }


@motet.tool(description=INCIDENTS_DESCRIPTION, name="incidents", schema=IncidentsParams)
def incidents(params: Dict[str, Any]) -> Dict[str, Any]:
    """Return the incidents agent-watch keeps for this tenant."""
    state = get_motet_context().state
    conf = settings(state)
    return {
        "incidents": [_summary(i) for i in list_incidents(state, params["status"])],
        "recent_alerts": recent_alerts(state, limit=5),
        "threshold": conf["threshold"],
        "window_seconds": conf["window_seconds"],
    }
