"""
Motet - Device commands: what the platform asks of a tenant's device broker seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``core.device_notify`` shows a desktop notice on one of a person's
    devices: the platform sends it when a command of theirs has waited for
    their approval and no client of theirs is showing the request
    (``motet.core.oversight.approvals.notify_unseen``). It runs on the
    tenant's device broker seat (component ``core.device``), which holds the
    device's link; only a platform process sends it.

Dependencies:
    - motet.core.devices.broker: the seat's links
    - motet.core.distributed.dispatch_stamp: a seat's stamp, which refuses the call
    - motet.core.utils.async_helpers: the broker's links live on the worker's loop

Usage:
    command = device_notify(tenant_id="acme", principal_id="alice", data=DeviceNotifyData(
        device_id="dev_1", title="Motet: a command waits for you", body="Open the conversation to decide."))

Notes:
    - A device that is not linked right now is reported (``shown: false``),
      not an error: the request still waits in the conversation.
"""

from __future__ import annotations

from typing import Any, Dict

import structlog
from pydantic import BaseModel, Field

from motet import motet
from motet.core.commands.decorator import MotetContext

logger = structlog.get_logger(__name__)


class DeviceNotifyData(BaseModel):
    """A desktop notice for one of the person's devices."""

    device_id: str = Field(..., min_length=1, description="The person's device to show it on")
    title: str = Field(..., min_length=1, max_length=200, description="The notice's title")
    body: str = Field(default="", max_length=1000, description="The notice's text")


@motet.command(
    description=("Show a desktop notice on one of the person's devices (a command of theirs waits for their "
                 "approval). Sent by the platform; runs on the tenant's device broker seat."),
    timeout_seconds=30,
)
def device_notify(data: DeviceNotifyData, motet: MotetContext) -> Dict[str, Any]:
    """Send the notice over the device's link; whether it was linked to receive it."""
    from motet.core.devices.broker import get_device_broker
    from motet.core.distributed.dispatch_stamp import current_stamp
    from motet.core.utils.async_helpers import run_async_safe

    stamp = current_stamp()
    if stamp is not None:
        raise PermissionError(f"core.device_notify is sent by the platform; seat {stamp.seat_id!r} cannot send it")
    principal_id = str(getattr(motet, "principal_id", "") or "")
    shown = run_async_safe(get_device_broker().notify(principal_id=principal_id, device_id=data.device_id,
                                                      title=data.title, body=data.body))
    logger.info("device_notice_sent" if shown else "device_notice_not_linked", device_id=data.device_id,
                principal_id=principal_id)
    return {"shown": shown}


__all__ = ["DeviceNotifyData", "device_notify"]
