"""
Motet - Preview commands: wake a sleeping preview for its owner

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    ``core.preview_wake`` wakes the conversation workspace of one of the
    person's open previews: the "asleep" page's **Wake it**, through the
    previews API, as the conversation's owner. It sends the workspace a
    ``preview`` ``list`` request over the link, which ensures (wakes) the
    workspace; before the link server answers any request it starts again
    the processes marked ``restart: on_wake`` and dials the relay for every
    kept preview. The command then waits until the relay holds the
    preview's dial (the record reads ``live``) or the preview ends (its
    process did not come back). Nothing else wakes a preview's workspace.

Dependencies:
    - motet.core.previews.store: the record and its ``live`` flag
    - motet.core.execution.workspace_exec: the conversation workspace and its ``preview`` request
    - motet.core.execution.image_stacks: the ``code`` stack the conversation workspace runs on
    - motet.core.workers.concurrency_primitives: ``worker_sleep`` between looks at the record

Usage:
    data = await run_command_data(preview_wake, PreviewWakeData(preview_id="k3j2..."), project_id="default",
                                  tenant_id="acme", principal_id="u1")
    data["live"], data["state"]

Notes:
    - Only the record's owner wakes it; anyone else is refused, as is an
      ended preview.
    - ``live`` false with ``state`` open means the relay did not hear from
      the workspace within ``WAKE_WAIT_S``; the page still says asleep.
"""

from __future__ import annotations

import time
from typing import Any, Dict

import structlog
from pydantic import BaseModel, Field

from motet import motet
from motet.core.commands.decorator import MotetContext
from motet.core.commands.open_to import OpenTo
from motet.core.workers.concurrency_primitives import worker_sleep

logger = structlog.get_logger(__name__)

# How long a wake waits for the relay to hold the preview's dial again.
WAKE_WAIT_S = 30.0
WAKE_POLL_S = 0.25


class PreviewWakeData(BaseModel):
    """One of the person's previews to wake."""

    preview_id: str = Field(..., min_length=16, max_length=16, description="The preview whose workspace to wake")


@motet.command(
    open_to=OpenTo.MEMBERS,
    description=("Wake the conversation workspace of one of the person's open previews and wait until the preview "
                 "relay reaches it again (the preview's asleep page). Runs as the conversation's owner."),
    timeout_seconds=120,
)
def preview_wake(data: PreviewWakeData, motet: MotetContext) -> Dict[str, Any]:
    """Wake the preview's workspace with a link request; whether the relay holds its dial again."""
    from motet.core.execution.image_stacks import CODE_STACK, pinned_image_ref
    from motet.core.execution.workspace_exec import CONVERSATION, resolve_workspace, run_preview
    from motet.core.previews.store import PreviewStore

    store = PreviewStore()
    tenant_id = str(motet.tenant_id)
    record = store.get(tenant_id, data.preview_id)
    if record is None or record.owner_id != str(motet.principal_id or ""):
        raise PermissionError(f"no preview {data.preview_id} of yours")
    if not record.is_open:
        raise ValueError(f"preview {data.preview_id} ended: {record.public()['ended_because']}")
    workspace = resolve_workspace(
        CONVERSATION, kept=CONVERSATION, tenant_id=tenant_id, conversation_id=record.conversation_id,
        command_id=motet.command_id, image_stack=CODE_STACK, oci_image_ref=pinned_image_ref(CODE_STACK),
        principal_id=record.owner_id,
    )
    # The owner's wake: the processes that come back are sent the accounts they were started with.
    run_preview(workspace, {"action": "list"}, send_entries=True)
    deadline = time.monotonic() + WAKE_WAIT_S
    current: Any = record
    while time.monotonic() < deadline:
        current = store.get(tenant_id, data.preview_id)
        if current is None or not current.is_open or current.live:
            break
        worker_sleep(WAKE_POLL_S)
    state = current.state if current is not None else "ended"
    live = bool(current is not None and current.is_open and current.live)
    logger.info("preview_woken", tenant_id=tenant_id, preview_id=data.preview_id, live=live, state=state)
    return {"preview_id": data.preview_id, "live": live, "state": state,
            "ended_because": current.public()["ended_because"] if current is not None else ""}


__all__ = ["PreviewWakeData", "preview_wake"]
