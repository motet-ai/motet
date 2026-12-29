"""
Motet - Device Context Provider

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The context pipeline stage that tells the model the person has a
    device connected and which device tools it offers. A turn's tool list
    is small and the model finds the rest by search, so without this line
    it has no reason to look for a tool that reads a clipboard or a file
    on the person's own machine. A turn whose person has a connected
    device that offers at least one device tool gets one system message
    before their latest message: the tools by name and how to call one. A
    person with no connected device gets no message.

Dependencies:
    - motet.core.devices.presence.visible_device_tools: the device tools the
      person's connected devices offer (the record a turn's search reads)
    - context.types: ContextPipelineState

Usage:
    state = DeviceContextProvider().apply(state, data=data, motet=motet, logger=logger)

Notes:
    - The message is Motet's authored text (``AUTHORED_PROMPT_KEY``) and
      ``cache_volatile``: it appears when a device connects and goes when
      it stops. Its source is ``device``, which the history budget keeps.
    - The tool names are quoted: each is a ``tool_name`` to pass to
      core.tool_call.
    - Presence is one or two Valkey reads a turn. A failed read is logged,
      recorded in ``context_info["device_error"]`` and adds no message; the
      turn runs, and search still decides what the person can call.
    - ``context_info["device_tools"]``: how many device tools the message names.
"""

from __future__ import annotations

import time
from typing import Any, Iterable

from .types import ContextPipelineState


def device_section(tool_names: Iterable[str]) -> str:
    """The message for a person whose connected device offers ``tool_names`` (canonical, ``core.device_*``)."""
    listed = ", ".join(f'"{name}"' for name in sorted(tool_names))
    return (
        "Device: the person has a device of their own connected (their computer), and you can act on it for them. "
        f"It offers these tools: {listed}. To use one, call core.tools_search with what you want to do to get its "
        "parameters, then core.tool_call with that tool_name. When the person asks about something on their "
        "device (a file, a program, their clipboard, a running process), use these tools; do not say you cannot "
        "reach their device before you have tried."
    )


def _system_message(content: str) -> Any:
    from motet.core.types import AUTHORED_PROMPT_KEY, Message

    return Message(role="system", content=content,
                   metadata={"source": "device", "cache_volatile": True, AUTHORED_PROMPT_KEY: True})


class DeviceContextProvider:
    """Says the person has a device connected and names the device tools it offers."""

    name = "device"

    def apply(self, state: ContextPipelineState, *, data: Any, motet: Any, logger: Any) -> ContextPipelineState:
        principal_id = str(getattr(motet, "principal_id", "") or "")
        tenant_id = str(getattr(motet, "tenant_id", "") or "")
        if not (principal_id and tenant_id):
            return state

        from motet.core.devices.presence import visible_device_tools

        t0 = time.perf_counter()
        try:
            tools = visible_device_tools(tenant_id, principal_id)
        except Exception as e:
            # The turn runs without the line; the failure is logged and recorded, not read as "no device".
            logger.warning("device_context_presence_failed", tenant_id=tenant_id,
                           conversation_id=getattr(motet, "conversation_id", None),
                           error=str(e), error_type=type(e).__name__, exc_info=True)
            state.context_info["device_error"] = str(e)
            return state
        state.context_info["device_tools"] = len(tools)
        state.timings["device_s"] = round(time.perf_counter() - t0, 3)
        if not tools:
            return state

        messages = list(state.messages)
        at = len(messages) - 1 if messages and getattr(messages[-1], "role", None) == "user" else len(messages)
        messages[at:at] = [_system_message(device_section(tools))]
        state.messages = messages
        return state
