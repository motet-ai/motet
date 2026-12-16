"""
Motet - Event Handler Fixture Bundle Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    The evt-watch and evt-follow fixtures (tests/bundles) under
    LocalRuntime, the platform's matching rules without a stack: evt-watch
    hears hello-world tool runs as its bot principal and publishes its
    declared tool_seen, which fits its schema; a redelivered event changes
    nothing; its webhook handler takes only the totals its ``where`` names;
    its failing handler fails and its looping handler publishes again.
    evt-follow gets evt-watch's tool_seen only when evt-watch declares it,
    and nothing else of evt-watch's. Both bundles pass the contract and the
    check's handler step.

Dependencies:
    - motet_sdk.testing.LocalRuntime: emit / call against each bundle
    - motet_sdk.event_matching.declared_event_problems: the declared schema
    - motet_sdk.bundle_build: the contract and the handler step

Usage:
    pytest tests/unit/bundles/test_event_handler_fixtures.py -q

Notes:
    - Retries, the dead letter and the depth cap are the platform's
      delivery (motet/core/event_handlers), which LocalRuntime does not play;
      a dev stack checks those with the same two bundles.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet_sdk.bundle_build import check
from motet_sdk.bundle_build.contract import contract_errors
from motet_sdk.event_matching import declared_event_problems
from motet_sdk.testing import LocalRuntime

pytestmark = pytest.mark.unit

BUNDLES = Path(__file__).resolve().parents[2] / "bundles"
WATCH = BUNDLES / "evt-watch"
FOLLOW = BUNDLES / "evt-follow"
DECLARED = {"evt-watch": ["tool_seen"]}


def _completed(tool: str, *, event_id: str = "", command_id: str = "cmd-1") -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "kind": "core.tool_execution_completed",
        "data": {"command_id": command_id, "command_type": "core.tool_execution", "status": "success",
                 "tool_name": tool, "principal_id": "someone@acme"},
    }
    if event_id:
        event["event_id"] = event_id
    return event


def _order(total: int, delivery: str) -> Dict[str, Any]:
    return {
        "kind": "webhook.e2e-orders.order_created",
        "provenance": {"publisher": "webhook"},
        "data": {"source": "e2e-orders", "type": "order_created", "delivery_id": delivery,
                 "received_at": "2026-10-09T12:00:00+00:00", "payload": {"total": total}},
    }


def _published(rt: LocalRuntime, kind: str) -> List[Dict[str, Any]]:
    return [e for e in rt.report()["published_events"] if e.get("kind") == kind]


@pytest.mark.parametrize("bundle", [WATCH, FOLLOW], ids=lambda p: p.name)
def test_the_fixtures_pass_the_contract_and_the_handler_step(bundle: Path) -> None:
    files = check.bundle_files(bundle)
    assert contract_errors(files) == []
    step = check.handlers(files)
    assert step["ok"], step["problems"]


def test_a_hello_world_tool_run_is_seen_as_the_bot_and_published_once() -> None:
    schema = json.loads((WATCH / "schemas" / "tool_seen.json").read_text())
    with LocalRuntime(WATCH, launcher="in-process", fresh=True) as rt:
        [handled] = rt.emit(_completed("hello-world.hello_world_tool", event_id="evt-1"),
                            _completed("core.web_search", command_id="cmd-2"))
        assert handled.ok, handled.error
        assert handled.name == "evt-watch.on_hello_tool"
        rt.emit(_completed("hello-world.hello_world_tool", event_id="evt-1"))  # a redelivery
        seen = _published(rt, "evt-watch.tool_seen")
        report = rt.call("report", {})
    assert len(seen) == 1
    assert declared_event_problems(seen[0], {"evt-watch.tool_seen": schema}) == []
    assert seen[0]["data"]["tool"] == "hello-world.hello_world_tool"
    [record] = report.data["seen"].values()
    assert record["principal"] == "evt-watch/bot"
    assert record["model"] == "CommandCompleted" and record["result_in_event"] is False


def test_the_webhook_handler_takes_only_the_totals_its_where_names() -> None:
    with LocalRuntime(WATCH, launcher="in-process", fresh=True) as rt:
        [handled] = rt.emit(_order(10, "d-10"), _order(15, "d-15"), _order(20, "d-20"))
        assert handled.ok, handled.error
        report = rt.call("report", {})
    hooks = report.data["hooks"]
    assert sorted(hooks) == ["hook:d-10", "hook:d-20"]
    assert {h["publisher"] for h in hooks.values()} == {"webhook"}
    assert {h["model"] for h in hooks.values()} == {"WebhookReceived"}


def test_the_failing_handler_fails_and_the_looping_handler_publishes_again() -> None:
    with LocalRuntime(WATCH, launcher="in-process", fresh=True) as rt:
        fired = rt.call("fire", {})
        assert fired.ok, fired.error
        boom = _published(rt, "evt-watch.boom")
        ping = _published(rt, "evt-watch.ping")
        results = {r.name: r for r in rt.emit(*boom, *ping)}
        pings = _published(rt, "evt-watch.ping")
    assert not results["evt-watch.on_boom"].ok
    assert "boom try 1" in results["evt-watch.on_boom"].error["message"]
    assert results["evt-watch.on_ping"].ok
    assert len(pings) == 2


def test_evt_follow_gets_evt_watchs_declared_event_and_nothing_else() -> None:
    with LocalRuntime(WATCH, launcher="in-process", fresh=True) as rt:
        rt.emit(_completed("hello-world.hello_world_tool"))
        rt.call("fire", {})
        published = rt.report()["published_events"]
    assert {e["kind"] for e in published} == {"evt-watch.tool_seen", "evt-watch.boom", "evt-watch.ping"}
    with LocalRuntime(FOLLOW, launcher="in-process", fresh=True) as rt:
        [handled] = rt.emit(*published, declared=DECLARED)
        assert handled.ok, handled.error
        undeclared = rt.emit(*published, declared={"evt-watch": []})
        report = rt.call("report", {})
    assert handled.name == "evt-follow.on_tool_seen"
    assert undeclared == []  # not subscribed: evt-watch does not declare the kind
    [record] = report.data.values()
    assert record["publisher"] == "evt-watch"
    assert record["data"]["tool"] == "hello-world.hello_world_tool"
