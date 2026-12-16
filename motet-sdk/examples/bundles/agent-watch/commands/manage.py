"""
Motet SDK - Agent Watch Example: Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The commands people and agents run against agent-watch:

    - ``agent-watch.configure`` changes the failure threshold, the window
      and the diagnosis model for the tenant, with no republish.
    - ``agent-watch.resolve_incident`` closes a tool's open incident,
      clears its failure window and publishes
      ``agent-watch.incident_resolved`` for any bundle that follows it.

Dependencies:
    - motet_sdk: ``@motet.command``, ``BaseCommandData``, ``MotetContext``
    - _incidents: the incident record in bundle state

Usage:
    motet commands run agent-watch.configure --data '{"threshold": 3}'
    agent-watch.resolve_incident(tool_name="mcp.salesforce.query", note="rotated the token")

Notes:
    - Settings and incidents live in the ``bundle`` state scope, so every
      Motet in the tenant shares them.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet

from ._incidents import clear_failures, get_incident, now_iso, put_incident, save_settings


class ConfigureData(BaseCommandData):
    """Input for agent-watch.configure; a field left out keeps its current value."""

    threshold: Optional[int] = Field(None, ge=1, le=1000, description="Failures inside the window that open an incident")
    window_seconds: Optional[int] = Field(None, ge=10, le=86400, description="How far back failures count, in seconds")
    provider: Optional[str] = Field(None, description="The model provider for diagnoses, e.g. openai or anthropic")
    model_name: Optional[str] = Field(None, description="The model for diagnoses, e.g. gpt-4o-mini")


class ResolveIncidentData(BaseCommandData):
    """Input for agent-watch.resolve_incident."""

    tool_name: str = Field(..., description="The tool whose open incident to resolve, e.g. mcp.salesforce.query")
    note: str = Field("", description="What was done about it")


@motet.command(timeout_seconds=30)
def configure(data: ConfigureData, motet: MotetContext) -> Dict[str, Any]:
    """Change agent-watch's threshold, window or diagnosis model for the tenant."""
    changes = {"threshold": data.threshold, "window_seconds": data.window_seconds,
               "provider": data.provider, "model_name": data.model_name}
    return {"settings": save_settings(motet.state, changes)}


@motet.command(timeout_seconds=30)
def resolve_incident(data: ResolveIncidentData, motet: MotetContext) -> Dict[str, Any]:
    """Resolve a tool's open incident and tell any bundle that follows agent-watch."""
    incident = get_incident(motet.state, data.tool_name)
    if not incident or incident.get("status") != "open":
        raise ValueError(f"no open incident for {data.tool_name!r}")
    incident.update(status="resolved", resolved_at=now_iso(), resolved_by=motet.principal_id, resolution=data.note)
    put_incident(motet.state, incident)
    clear_failures(motet.state, data.tool_name)
    motet.publish_event({
        "kind": "incident_resolved",
        "data": {"incident_id": incident["id"], "tool_name": data.tool_name,
                 "resolved_by": str(motet.principal_id or ""), "note": data.note},
    })
    return {"incident": incident}
