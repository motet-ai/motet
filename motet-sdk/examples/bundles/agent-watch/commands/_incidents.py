"""
Motet SDK - Agent Watch Example: Incident Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The incident record agent-watch keeps in its bundle state, shared by
    its event handlers, its commands and its tool. Everything lives in the
    ``bundle`` scope, so every Motet in the tenant sees the same incidents:

    - ``settings``: the failure threshold, the window and the diagnosis model
    - ``failures:<tool>``: the tool's recent failures, pruned to the window
    - ``incident:<tool>``: the tool's latest incident, open or resolved
    - ``alerts``: the latest outside alerts from the webhook source
    - ``seen:<event_id>``: a claim per event, so a redelivered event counts once

Dependencies:
    - motet_sdk: the state helper's protocol, for typing

Usage:
    from ._incidents import claim, settings, get_incident

    if claim(motet.state, event.event_id):
        conf = settings(motet.state)

Notes:
    - Delivery is at least once. ``claim`` uses ``set(..., if_absent=True)``,
      an atomic claim, and expires after a day.
    - The handlers run with concurrency 1, so batches for the bundle arrive
      in order and the read-modify-write updates here do not race.
    - Values stay small: failures and alerts are capped, well under the
      256 KB a state value may hold.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

SCOPE = "namespace"
SEEN_TTL_SECONDS = 24 * 3600
MAX_FAILURES = 200
MAX_ALERTS = 50
MAX_INCIDENT_ALERTS = 20

DEFAULT_SETTINGS: Dict[str, Any] = {
    "threshold": 5,
    "window_seconds": 600,
    "provider": "openai",
    "model_name": "gpt-4o-mini",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def event_time(timestamp: Optional[str]) -> float:
    """The event's time in epoch seconds; now when it has none or it does not parse."""
    if timestamp:
        try:
            parsed = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            pass
    return datetime.now(timezone.utc).timestamp()


def claim(state: Any, event_id: str) -> bool:
    """True the first time this event is seen; False on a redelivery."""
    return bool(state.set(f"seen:{event_id}", True, ttl_seconds=SEEN_TTL_SECONDS, scope=SCOPE, if_absent=True))


def settings(state: Any) -> Dict[str, Any]:
    return {**DEFAULT_SETTINGS, **(state.get("settings", scope=SCOPE) or {})}


def save_settings(state: Any, changes: Dict[str, Any]) -> Dict[str, Any]:
    merged = {**settings(state), **{k: v for k, v in changes.items() if v is not None}}
    state.set("settings", merged, scope=SCOPE)
    return merged


def record_failure(state: Any, tool_name: str, at: float, error_type: str, command_id: str,
                   window_seconds: int) -> List[Dict[str, Any]]:
    """Add one failure to the tool's window and return the failures still inside it."""
    key = f"failures:{tool_name}"
    failures = [f for f in state.get(key, scope=SCOPE) or [] if f.get("at", 0) > at - window_seconds]
    failures.append({"at": at, "error_type": error_type, "command_id": command_id})
    failures = failures[-MAX_FAILURES:]
    state.set(key, failures, scope=SCOPE)
    return failures


def clear_failures(state: Any, tool_name: str) -> None:
    state.delete(f"failures:{tool_name}", scope=SCOPE)


def error_counts(failures: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for failure in failures:
        name = str(failure.get("error_type") or "unknown")
        counts[name] = counts.get(name, 0) + 1
    return counts


def get_incident(state: Any, tool_name: str) -> Optional[Dict[str, Any]]:
    return state.get(f"incident:{tool_name}", scope=SCOPE)


def put_incident(state: Any, incident: Dict[str, Any]) -> None:
    incident["updated_at"] = now_iso()
    state.set(f"incident:{incident['tool_name']}", incident, scope=SCOPE)


def open_incident(state: Any, tool_name: str, *, cause: str, failures: List[Dict[str, Any]],
                  window_seconds: int, alerts: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    incident = {
        "id": f"inc-{uuid.uuid4().hex[:10]}",
        "tool_name": tool_name,
        "status": "open",
        "cause": cause,
        "opened_at": now_iso(),
        "failures": len(failures),
        "window_seconds": window_seconds,
        "error_types": error_counts(failures),
        "alerts": list(alerts or [])[-MAX_INCIDENT_ALERTS:],
        "diagnosis": None,
        "diagnosis_artifact_id": None,
    }
    put_incident(state, incident)
    return incident


def degraded_event(incident: Dict[str, Any]) -> Dict[str, Any]:
    """The ``tool_degraded`` event for an incident; its data fits ``schemas/tool_degraded.json``."""
    return {
        "kind": "tool_degraded",
        "data": {
            "incident_id": incident["id"],
            "tool_name": incident["tool_name"],
            "cause": incident["cause"],
            "failures": int(incident["failures"]),
            "window_seconds": int(incident["window_seconds"]),
            "error_types": dict(incident["error_types"]),
        },
    }


def list_incidents(state: Any, status: str = "open") -> List[Dict[str, Any]]:
    incidents = [state.get(key, scope=SCOPE) for key in state.keys("incident:", scope=SCOPE)]
    found = [i for i in incidents if i and (status == "all" or i.get("status") == status)]
    return sorted(found, key=lambda i: str(i.get("opened_at") or ""), reverse=True)


def add_alert(state: Any, alert: Dict[str, Any]) -> None:
    alerts = (state.get("alerts", scope=SCOPE) or []) + [alert]
    state.set("alerts", alerts[-MAX_ALERTS:], scope=SCOPE)


def recent_alerts(state: Any, tool_name: Optional[str] = None, limit: int = 10) -> List[Dict[str, Any]]:
    """The latest outside alerts: those naming ``tool_name`` or no tool at all, when it is given."""
    alerts = state.get("alerts", scope=SCOPE) or []
    if tool_name:
        alerts = [a for a in alerts if a.get("tool_name") in (None, "", tool_name)]
    return alerts[-limit:]
