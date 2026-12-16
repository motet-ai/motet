"""
Motet SDK - Agent Watch Example: Event Handlers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    The three ``@motet.on`` handlers that make agent-watch work. Nothing
    polls: the platform matches each event to a handler before anything
    wakes, then calls the handler on the bundle's seat with a batch.

    - ``tally_failures`` gets the tenant's failed tool runs
      (``core.tool_execution_failed``) in batches, counts them per tool in
      a sliding window, and when a tool crosses the threshold opens an
      incident and publishes ``agent-watch.tool_degraded``.
    - ``diagnose`` gets ``agent-watch.tool_degraded`` (the bundle's own
      declared event), runs as the service principal ``agent-watch/bot``,
      asks a model for a short diagnosis and stores it as a markdown
      artifact on the incident.
    - ``take_alert`` gets outside alerts from the webhook source
      ``alerts`` (``webhook.alerts.*``), keeps them beside the incidents,
      and opens an incident for a critical alert that names a tool.

Dependencies:
    - motet_sdk: ``@motet.on``, ``MotetContext``
    - motet_sdk.events: ``EventBatch`` and the catalog models
      (``CommandFailed``, ``WebhookReceived``, ``BundleEvent``)
    - _incidents: the incident record in bundle state

Usage:
    Nothing calls these directly. Publish the bundle, and the platform
    subscribes them for the tenant. Locally:

        with LocalRuntime("agent-watch", launcher="in-process", fresh=True) as rt:
            rt.emit({"kind": "core.tool_execution_failed", "data": {...}})

Notes:
    - Delivery is at least once: every handler claims each event id before
      acting on it, so a redelivered batch changes nothing.
    - A handler that raises is retried (three tries in all), then its batch
      goes to the handler's dead letter (Manage, Handlers).
    - The ``failed`` event carries the error's type, never its message, so
      the diagnosis works from failure counts, error types and outside
      alerts.
"""

from __future__ import annotations

from typing import Any, Dict, List

from pydantic import BaseModel, Field

from motet_sdk import MotetContext, motet
from motet_sdk.events import BundleEvent, CommandFailed, EventBatch, WebhookReceived

from ._incidents import (
    MAX_INCIDENT_ALERTS,
    add_alert,
    claim,
    degraded_event,
    event_time,
    get_incident,
    now_iso,
    open_incident,
    put_incident,
    recent_alerts,
    record_failure,
    settings,
)


class ToolDegradedData(BaseModel):
    """The data of ``agent-watch.tool_degraded``; the platform checks it against ``schemas/tool_degraded.json``."""

    incident_id: str = Field(..., description="The incident's id")
    tool_name: str = Field(..., description="The tool, e.g. mcp.salesforce.query")
    cause: str = Field(..., description="What opened the incident: failures or alert")
    failures: int = Field(0, description="Failures inside the window when it opened")
    window_seconds: int = Field(600, description="The window the failures were counted in")
    error_types: Dict[str, int] = Field(default_factory=dict, description="Failures by error type name")


class ToolDegraded(BundleEvent):
    """``agent-watch.tool_degraded`` with typed data."""

    data: ToolDegradedData


@motet.on("core.tool_execution_failed", batch=50, window_seconds=30)
def tally_failures(events: EventBatch[CommandFailed], motet: MotetContext) -> None:
    """Count failed tool runs per tool; open an incident when one crosses the threshold."""
    conf = settings(motet.state)
    for event in events:
        if not claim(motet.state, event.event_id):
            continue
        tool_name = event.data.tool_name or event.data.command_type
        error_type = event.data.error.type or "unknown"
        failures = record_failure(motet.state, tool_name, event_time(event.timestamp), error_type,
                                  event.data.command_id, int(conf["window_seconds"]))
        incident = get_incident(motet.state, tool_name)
        if incident and incident.get("status") == "open":
            # An open incident counts every failure since it opened, not only those still in the window.
            incident["failures"] = int(incident.get("failures") or 0) + 1
            incident["error_types"][error_type] = int(incident["error_types"].get(error_type) or 0) + 1
            put_incident(motet.state, incident)
        elif len(failures) >= int(conf["threshold"]):
            incident = open_incident(motet.state, tool_name, cause="failures", failures=failures,
                                     window_seconds=int(conf["window_seconds"]),
                                     alerts=recent_alerts(motet.state, tool_name, limit=5))
            motet.publish_event(degraded_event(incident))


@motet.on("agent-watch.tool_degraded", run_as="agent-watch/bot")
def diagnose(events: EventBatch[ToolDegraded], motet: MotetContext) -> None:
    """Write a short diagnosis for each new incident and keep it as a markdown artifact."""
    conf = settings(motet.state)
    for event in events:
        incident = get_incident(motet.state, event.data.tool_name)
        if not incident or incident["id"] != event.data.incident_id or incident.get("diagnosis_artifact_id"):
            continue  # resolved and replaced since, or already diagnosed on an earlier delivery
        reply = motet.models.infer(
            provider=conf["provider"],
            model_name=conf["model_name"],
            messages=[
                {"role": "system", "content": _DIAGNOSE_SYSTEM},
                {"role": "user", "content": _diagnosis_prompt(incident)},
            ],
            temperature=0.2,
            max_tokens=400,
        )
        diagnosis = str(reply.get("content") or "").strip() or "The model returned no diagnosis."
        note = _incident_note(incident, diagnosis)
        artifact_id = motet.artifact_store.put(
            note,
            content_type="text/markdown",
            kind="incident_note",
            metadata={"incident_id": incident["id"], "tool_name": incident["tool_name"]},
        )
        incident["diagnosis"] = diagnosis
        incident["diagnosis_artifact_id"] = artifact_id
        put_incident(motet.state, incident)


@motet.on("webhook.alerts.*", where={"payload.severity": ["critical", "warning"]})
def take_alert(events: EventBatch[WebhookReceived], motet: MotetContext) -> None:
    """Keep outside alerts beside the incidents; a critical alert naming a tool opens one."""
    conf = settings(motet.state)
    for event in events:
        if not claim(motet.state, event.event_id):
            continue
        payload: Dict[str, Any] = event.data.payload if isinstance(event.data.payload, dict) else {}
        alert = {
            "title": str(payload.get("title") or event.data.type),
            "severity": str(payload.get("severity") or "warning"),
            "tool_name": str(payload.get("tool") or "") or None,
            "source": event.data.source,
            "delivery_id": event.data.delivery_id,
            "received_at": event.data.received_at or now_iso(),
        }
        add_alert(motet.state, alert)
        tool_name = alert["tool_name"]
        if not tool_name:
            continue
        incident = get_incident(motet.state, tool_name)
        if incident and incident.get("status") == "open":
            incident["alerts"] = (list(incident.get("alerts") or []) + [alert])[-MAX_INCIDENT_ALERTS:]
            put_incident(motet.state, incident)
        elif alert["severity"] == "critical":
            incident = open_incident(motet.state, tool_name, cause="alert", failures=[],
                                     window_seconds=int(conf["window_seconds"]), alerts=[alert])
            motet.publish_event(degraded_event(incident))


_DIAGNOSE_SYSTEM = (
    "You are an on-call engineer reading an incident about one tool that AI agents call. "
    "In at most five sentences: say what most likely went wrong, judging from the error types "
    "and any outside alerts, and the first thing to check. Do not invent details you were not given."
)


def _diagnosis_prompt(incident: Dict[str, Any]) -> str:
    lines: List[str] = [
        f"Tool: {incident['tool_name']}",
        f"Opened by: {incident['cause']}",
        f"Failures in the last {incident['window_seconds']} s: {incident['failures']}",
        "Errors by type: " + (", ".join(f"{k} x{v}" for k, v in sorted(incident["error_types"].items())) or "none"),
    ]
    for alert in incident.get("alerts") or []:
        lines.append(f"Outside alert ({alert['severity']}, from {alert['source']}): {alert['title']}")
    return "\n".join(lines)


def _incident_note(incident: Dict[str, Any], diagnosis: str) -> str:
    errors = "\n".join(f"- `{k}`: {v}" for k, v in sorted(incident["error_types"].items())) or "- none"
    alerts = "\n".join(f"- {a['severity']}: {a['title']} ({a['source']})" for a in incident.get("alerts") or []) \
        or "- none"
    return (
        f"# Incident {incident['id']}: `{incident['tool_name']}`\n\n"
        f"Opened {incident['opened_at']} by {incident['cause']}; "
        f"{incident['failures']} failures in {incident['window_seconds']} s.\n\n"
        f"## Errors\n\n{errors}\n\n## Outside alerts\n\n{alerts}\n\n## Diagnosis\n\n{diagnosis}\n"
    )
