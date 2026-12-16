"""
evt-follow: cross-bundle event handler fixture. Subscribes to evt-watch's
declared tool_seen through depends_on and records what arrives.
"""
from __future__ import annotations

from typing import Any, Dict

from motet_sdk import BaseCommandData, MotetContext, motet
from motet_sdk.events import BundleEvent, EventBatch


class Empty(BaseCommandData):
    """No input."""


@motet.on("evt-watch.tool_seen")
def on_tool_seen(events: EventBatch[BundleEvent], motet: MotetContext) -> None:
    """Record what evt-watch saw."""
    for event in events:
        motet.state.set(f"followed:{event.event_id}", {"data": event.data, "publisher": event.provenance.publisher,
                                                       "depth": event.provenance.depth})


@motet.command(timeout_seconds=30)
def report(data: Empty, motet: MotetContext) -> Dict[str, Any]:
    """What the handler recorded."""
    return {k: motet.state.get(k) for k in motet.state.keys("followed:")}
