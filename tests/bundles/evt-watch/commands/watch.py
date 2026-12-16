"""
evt-watch: event handler fixture. Reacts to hello-world tool runs (as its bot
principal, in tenant scope) and publishes its declared tool_seen; a handler
that always fails (retries, then the dead letter); a handler whose events loop
(the depth cap ends it); and a webhook handler filtered on payload.total.
tests/unit/bundles/test_event_handler_fixtures.py drives it with LocalRuntime.
"""
from __future__ import annotations

from typing import Any, Dict

from motet_sdk import BaseCommandData, MotetContext, motet
from motet_sdk.events import CommandCompleted, EventBatch, MotetEvent, WebhookReceived


class Empty(BaseCommandData):
    """No input."""


@motet.on("core.tool_execution_completed", where={"tool_name": "hello-world.*"}, batch=5, window_seconds=1,
          run_as="evt-watch/bot")
def on_hello_tool(events: EventBatch[CommandCompleted], motet: MotetContext) -> None:
    """Record each hello-world tool run (by event id) and say so to other bundles."""
    for event in events:
        key = f"seen:{event.event_id}"
        if motet.state.get(key):
            continue
        motet.state.set(key, {"tool": event.data.tool_name, "command_id": event.data.command_id,
                              "principal": motet.principal_id, "attempt": events.attempt,
                              "model": type(event).__name__, "result_in_event": "result" in event.data.model_dump()})
        motet.events.publish({"kind": "tool_seen", "data": {"tool": event.data.tool_name,
                                                            "command_id": event.data.command_id}})


@motet.on("evt-watch.boom")
def on_boom(events: EventBatch[MotetEvent], motet: MotetContext) -> None:
    """Always fails: retries, then the dead letter."""
    count = int(motet.state.get("boom_tries") or 0) + 1
    motet.state.set("boom_tries", count)
    raise RuntimeError(f"boom try {count}")


@motet.on("evt-watch.ping")
def on_ping(events: EventBatch[MotetEvent], motet: MotetContext) -> None:
    """Each ping publishes another: the depth cap ends the loop."""
    depths = list(motet.state.get("ping_depths") or [])
    depths.extend(e.provenance.depth for e in events)
    motet.state.set("ping_depths", depths)
    motet.events.publish({"kind": "ping", "data": {}})


@motet.on("webhook.e2e-orders.order_created", where={"payload.total": [10, 20]})
def on_order_webhook(events: EventBatch[WebhookReceived], motet: MotetContext) -> None:
    """Record each order webhook (total 10 or 20 only), by delivery."""
    for event in events:
        motet.state.set(f"hook:{event.data.delivery_id}", {"type": event.data.type, "payload": event.data.payload,
                                                            "event_id": event.event_id,
                                                            "publisher": event.provenance.publisher,
                                                            "model": type(event).__name__})


@motet.command(timeout_seconds=30)
def fire(data: Empty, motet: MotetContext) -> Dict[str, Any]:
    """Publish one boom and one ping."""
    motet.events.publish({"kind": "boom", "data": {}})
    motet.events.publish({"kind": "ping", "data": {}})
    return {"fired": True}


@motet.command(timeout_seconds=30)
def report(data: Empty, motet: MotetContext) -> Dict[str, Any]:
    """What the handlers recorded."""
    seen = {k: motet.state.get(k) for k in motet.state.keys("seen:")}
    hooks = {k: motet.state.get(k) for k in motet.state.keys("hook:")}
    return {"hooks": hooks, "seen": seen, "boom_tries": motet.state.get("boom_tries"), "ping_depths": motet.state.get("ping_depths")}
