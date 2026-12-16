"""
Motet - Bundle event handlers on a worker

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    How a worker runs a bundle's event handler (``@motet.on``) when the
    platform delivers it a batch (``core.event_handler_invoke``). A
    bundle's handlers live in its bundle process: the seat's runtime sends
    a ``call`` of kind ``handler`` with the batch, and the process builds
    the ``EventBatch`` and runs the function. The router sends the invoke
    to the bundle's seat; a worker without the bundle's process refuses it.

    ``run_handler`` runs the handler as the bundle's code
    (``running_bundle_tool``), so every helper and child command it uses is
    checked against the bundle's permissions, under the invoke command's
    context: its principal is the handler's ``run_as``, and its
    metadata carries the handler depth (``event_depth``) every event it
    publishes and command it runs inherit. A batch is validated against
    the declared events' JSON schemas before it is sent; one that fails is
    refused, so the batch fails and goes the retry way.

Dependencies:
    - motet_sdk.event_matching: declared-event schema checks
    - motet.core.commands.context.state: running_bundle_tool
    - motet.core.bundles.process.manager: the bundle's process on this seat

Usage:
    from motet.core.bundles.event_handlers import run_handler

    run_handler(motet, data)   # in core.event_handler_invoke
"""

from __future__ import annotations

from typing import Any, Dict, List

import structlog
from motet_sdk.bundle_types import declared_namespace

logger = structlog.get_logger(__name__)


def validate_declared(events: List[Dict[str, Any]], schemas: Dict[str, Any]) -> None:
    """Refuse a batch carrying a declared event that does not satisfy its JSON schema."""
    from motet_sdk.event_matching import declared_event_problems

    for event in events:
        problems = declared_event_problems(event, schemas)
        if problems:
            raise ValueError(
                f"event {event.get('event_id')!r} of kind {event.get('kind')!r} does not match its declared "
                f"schema: {'; '.join(problems[:5])}"
            )


def _bundle_process(bundle_id: str) -> Any:
    from motet.core.bundles.process import manager

    return manager._processes.get(bundle_id)


def run_handler(motet: Any, data: Any) -> Dict[str, Any]:
    """Run the handler ``data`` names in its bundle's process on this seat, with ``data.events`` as its batch."""
    from motet.core.commands.context.state import running_bundle_tool

    bundle_id, name = str(data.bundle_id), str(data.handler)
    events = [dict(e) for e in data.events or []]
    validate_declared(events, dict(data.schemas or {}))
    process = _bundle_process(bundle_id)
    if process is None:
        raise LookupError(f"no bundle process for {bundle_id} on this worker to run its handler {name}")
    payload = {"events": events, "handler_id": data.handler_id, "handler": name,
               "attempt": int(data.attempt or 1), "event_model": data.event_model}
    namespace = declared_namespace(process.describe())
    with running_bundle_tool(bundle_id, namespace):
        process.call("handler", f"{namespace}.{name}", payload, motet)
    return {"handler": f"{bundle_id}:{name}", "events": len(events), "where": "bundle_process"}


__all__ = ["run_handler", "validate_declared"]
