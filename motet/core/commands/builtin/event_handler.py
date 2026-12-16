"""
Motet - Event handler invocation: the command a delivered batch runs as

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    ``core.event_handler_invoke`` runs one batch of events through one
    bundle event handler (``@motet.on``). The platform's delivery
    (``motet.core.event_handlers.delivery``) sends it, as the handler's
    ``run_as`` principal and with a command id fixed per batch and try; the
    router sends it to the bundle's worker (its bundle seat when the bundle
    is hosted), so timeouts, the audit record, metering, budgets and the
    bundle's permissions apply as for any of its commands. Bundle authors
    never send it.

    The command's metadata carries ``event_depth`` (the batch's deepest
    event + 1): every event the handler publishes and every command it
    runs inherits it, which is how the platform caps handler loops.

Dependencies:
    - motet.core.bundles.event_handlers: finds and runs the handler

Usage:
    # sent by the platform's delivery only
    from motet.core.commands.builtin.event_handler import EventHandlerInvokeData, event_handler_invoke

Notes:
    - A handler's return value is ignored; the command answers how many
      events it delivered.
"""

from __future__ import annotations

from typing import Any, Dict, List

from pydantic import BaseModel, Field

from motet import motet


class EventHandlerInvokeData(BaseModel):
    """One batch of events for one bundle event handler."""

    bundle_id: str = Field(..., description="The bundle that declares the handler",
                           json_schema_extra={"example": "shop"})
    handler: str = Field(..., description="The handler's name", json_schema_extra={"example": "review_orders"})
    handler_id: str = Field(..., description="The handler the batch belongs to: {bundle}:{handler}",
                                 json_schema_extra={"example": "shop:review_orders"})
    batch_id: str = Field(..., description="The batch's id: the same on every try",
                          json_schema_extra={"example": "5f1c0d2e9a4b4c6e8f0a1b2c3d4e5f60"})
    attempt: int = Field(1, description="Which try of the batch this is (1 for the first)",
                         json_schema_extra={"example": 1})
    events: List[Dict[str, Any]] = Field(default_factory=list,
                                         description="The events, in stream order, as the platform published them")
    event_model: str = Field("MotetEvent", description="The SDK model the handler's EventBatch carries",
                             json_schema_extra={"example": "CommandCompleted"})
    depth: int = Field(0, description="The deepest handler depth among the events",
                       json_schema_extra={"example": 0})
    schemas: Dict[str, Any] = Field(default_factory=dict,
                                    description="Declared event kind -> its JSON schema, checked before the handler runs")


@motet.command(
    description=(
        "Run one batch of events through a bundle's event handler. Sent by the platform's event delivery; "
        "routed to the bundle's worker and run as the handler's principal."
    ),
    timeout_seconds=120,
)
def event_handler_invoke(data: EventHandlerInvokeData, motet: Any = None) -> Dict[str, Any]:
    """Run the batch through its handler on this worker."""
    from motet.core.bundles.event_handlers import run_handler

    motet.metadata["event_depth"] = int(data.depth or 0) + 1
    return run_handler(motet, data)


__all__ = ["EventHandlerInvokeData", "event_handler_invoke"]
