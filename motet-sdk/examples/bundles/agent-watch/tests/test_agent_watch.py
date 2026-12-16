"""agent-watch's own tests: `motet bundle test motet-sdk/examples/bundles/agent-watch` runs them in its image.

Each test plays the platform with LocalRuntime: `emit` delivers events to the
handlers with the platform's matching rules, and an event a handler publishes
is fed back with another `emit`, as the platform would deliver it.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List

from motet_sdk.event_matching import declared_event_problems
from motet_sdk.testing import LocalRuntime

BUNDLE = Path(os.environ.get("MOTET_BUNDLE_DIR") or Path(__file__).resolve().parents[1])
TOOL = "mcp.salesforce.query"


def _failure(n: int, *, tool: str = TOOL, error: str = "AuthenticationError", event_id: str = "") -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "kind": "core.tool_execution_failed",
        "data": {"command_id": f"cmd-{tool}-{n}", "command_type": "core.tool_execution", "status": "error",
                 "tool_name": tool, "principal_id": "someone@acme", "error": {"type": error}},
    }
    if event_id:
        event["event_id"] = event_id
    return event


def _alert(severity: str, title: str, *, tool: str = "", delivery: str = "d-1") -> Dict[str, Any]:
    payload: Dict[str, Any] = {"title": title, "severity": severity}
    if tool:
        payload["tool"] = tool
    return {
        "kind": "webhook.alerts.firing",
        "provenance": {"publisher": "webhook"},
        "data": {"source": "alerts", "type": "firing", "delivery_id": delivery,
                 "received_at": "2026-10-09T14:02:00+00:00", "payload": payload},
    }


def _published(rt: LocalRuntime, kind: str) -> List[Dict[str, Any]]:
    """What the bundle published of ``kind``, each checked against the schema its manifest declares."""
    schema = json.loads((BUNDLE / "schemas" / f"{kind.split('.', 1)[1]}.json").read_text())
    events = [e for e in rt.report()["published_events"] if e.get("kind") == kind]
    for event in events:
        assert declared_event_problems(event, {kind: schema}) == []
    return events


def _ok(results) -> None:
    for result in results:
        assert result.ok, result.error


def test_failures_under_the_threshold_open_nothing() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        _ok(rt.emit(*[_failure(n) for n in range(4)]))
        assert _published(rt, "agent-watch.tool_degraded") == []
        listed = rt.call("incidents", {})
    assert listed.ok, listed.error
    assert listed.data["incidents"] == []


def test_a_burst_opens_one_incident_and_a_redelivery_counts_once() -> None:
    burst = [_failure(n, event_id=f"evt-{n}") for n in range(5)]
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        _ok(rt.emit(*burst))
        _ok(rt.emit(*burst))  # the platform delivers at least once
        degraded = _published(rt, "agent-watch.tool_degraded")
        listed = rt.call("incidents", {})
    assert len(degraded) == 1
    assert degraded[0]["data"]["tool_name"] == TOOL
    assert degraded[0]["data"]["error_types"] == {"AuthenticationError": 5}
    assert degraded[0]["provenance"]["publisher"] == "agent-watch"
    [incident] = listed.data["incidents"]
    assert incident["failures"] == 5 and incident["cause"] == "failures"


def test_an_open_incident_keeps_counting_without_a_second_event() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        _ok(rt.emit(*[_failure(n) for n in range(5)]))
        _ok(rt.emit(_failure(5, error="TimeoutError"), _failure(6)))
        degraded = _published(rt, "agent-watch.tool_degraded")
        listed = rt.call("incidents", {})
    assert len(degraded) == 1
    [incident] = listed.data["incidents"]
    assert incident["failures"] == 7
    assert incident["error_types"] == {"AuthenticationError": 6, "TimeoutError": 1}


def test_the_degraded_event_gets_a_diagnosis_written_as_the_bot() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        _ok(rt.emit(*[_failure(n, error="TimeoutError" if n % 2 else "AuthenticationError") for n in range(5)]))
        [degraded] = _published(rt, "agent-watch.tool_degraded")
        [diagnosed] = rt.emit(degraded)
        assert diagnosed.ok, diagnosed.error
        assert diagnosed.name == "agent-watch.diagnose"
        assert [u.method for u in diagnosed.upcalls if u.method.startswith(("models.", "artifacts."))] == \
            ["models.infer", "artifacts.put"]
        _ok(rt.emit(degraded))  # a redelivery does not diagnose twice
        listed = rt.call("incidents", {})
        upcalls = [u.method for u in rt.upcalls]
    [incident] = listed.data["incidents"]
    assert incident["diagnosis"].startswith("[stub ")
    assert incident["diagnosis_artifact_id"]
    assert upcalls.count("models.infer") == 1


def test_a_warning_alert_is_kept_and_an_info_alert_never_wakes_the_handler() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        assert rt.emit(_alert("info", "disk at 60%")) == []  # `where` filters it before anything wakes
        _ok(rt.emit(_alert("warning", "Salesforce API latency high", tool=TOOL)))
        listed = rt.call("incidents", {})
    assert listed.data["incidents"] == []
    assert [a["title"] for a in listed.data["recent_alerts"]] == ["Salesforce API latency high"]


def test_a_critical_alert_naming_a_tool_opens_an_incident() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        _ok(rt.emit(_alert("critical", "Salesforce login failing", tool=TOOL)))
        [degraded] = _published(rt, "agent-watch.tool_degraded")
        listed = rt.call("incidents", {})
    assert degraded["data"]["cause"] == "alert"
    [incident] = listed.data["incidents"]
    assert incident["alerts"] == ["Salesforce login failing"]


def test_resolving_closes_the_incident_and_says_so() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        _ok(rt.emit(*[_failure(n) for n in range(5)]))
        resolved = rt.call("resolve_incident", {"tool_name": TOOL, "note": "rotated the token"})
        assert resolved.ok, resolved.error
        [event] = _published(rt, "agent-watch.incident_resolved")
        still_open = rt.call("incidents", {})
        everything = rt.call("incidents", {"status": "all"})
        again = rt.call("resolve_incident", {"tool_name": TOOL})
    assert event["data"]["note"] == "rotated the token"
    assert still_open.data["incidents"] == []
    assert everything.data["incidents"][0]["resolution"] == "rotated the token"
    assert not again.ok and "no open incident" in again.error["message"]


def test_configure_lowers_the_threshold() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        configured = rt.call("configure", {"threshold": 2})
        assert configured.ok, configured.error
        _ok(rt.emit(_failure(1), _failure(2)))
        degraded = _published(rt, "agent-watch.tool_degraded")
    assert configured.data["settings"]["threshold"] == 2
    assert len(degraded) == 1
