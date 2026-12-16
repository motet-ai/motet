"""
Motet - Activity frames: what a turn is doing, for labelled commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    A command declared ``@motet.command(activity="Calling the model")``
    shows as one row in a client's activity view while it runs. The
    runtime's command wrapper writes an ``activity`` event to the stream the
    turn's frames go to: ``running`` when the body first starts, then
    ``done`` or ``failed`` when it returns or raises (never on a resumed
    slice, never when it suspends). Chat and the task route send it as an
    ``activity`` frame. A running row can be updated with a ``detail``
    (the model call names the tool whose arguments it is writing). A model
    call notes the model it resolved (``note_activity_model``), and every
    row it writes after that, ``done`` or ``failed`` too, carries ``model``.

    The body travels as JSON in ``data``: ``activity_id`` (the command's
    id), ``label``, ``status``, ``source`` (``motet`` or a bundle's id),
    ``round`` (the loop round on the command's metadata) when there is one,
    ``detail``, ``model`` (a model call's model, once known), ``duration_ms``, and on ``failed`` the public failure
    (``code``, ``error``, ``retryable``, ``retry_after_seconds``,
    ``error_ref``), never the exception's text.

Dependencies:
    - motet.core.distributed.tenant_keys: the task's response stream, named-stream resolution
    - motet.core.commands.public_errors: the client-safe failure on ``failed``
    - motet.core.commands.distributed_types: the loop round on a command's metadata
    - motet_sdk.streams: the longest label, shared with the SDK's label check

Usage:
    from motet.core.commands.activity import write_activity

    write_activity(motet, label="Calling the model", status="running", stream_key=data.stream_key)
    write_activity(motet, label="Calling the model", status="running", detail="Preparing core.code_shell")
    write_activity(motet, label="Calling the model", status="done", duration_ms=1840)
    write_activity(motet, label="Calling the model", status="failed", duration_ms=90, error=exc)
    note_activity_model(motet, "Calling the model", "claude-haiku-5-5", stream_key=data.stream_key)

Notes:
    - The stream is the one the caller passes (the command's
      ``data.stream_key``), else the command's own, when that is a task
      response stream (the task's, or a child ``task:{id}:response:{loop_id}``
      the loop passed); otherwise the task's response stream.
      A stream a command names (``{tenant}:stream:…``) is never read by a
      client, so a row there would never be seen.
    - ``activity`` is one of ``stream_entries.RESERVED_EVENTS``: a bundle
      process cannot write one. Only the runtime writes it.
    - A write that fails is logged and the command goes on.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import structlog

from motet_sdk.streams import ACTIVITY_LABEL_MAX_CHARS

logger = structlog.get_logger(__name__)

#: Longest ``detail`` text (the longest label is ``motet_sdk.streams.ACTIVITY_LABEL_MAX_CHARS``).
DETAIL_MAX_CHARS = 120
#: The fixed message a failed row carries; the command's own error stays in the logs (``error_ref``).
FAILED_MESSAGE = "This step failed."
ACTIVITY_STATUSES = ("running", "done", "failed")


def _clip(text: Any, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def activity_stream_key(motet: Any, stream_key: Optional[str] = None) -> str:
    """The stream an activity row goes to.

    ``stream_key`` is the stream the caller asked the command to write
    (``data.stream_key``); without one, the command's own. Either is used
    when it is a task response stream; otherwise the task's.
    """
    from motet.core.distributed.tenant_keys import (
        is_task_response_stream,
        task_response_stream,
        task_stream_key,
    )

    tenant_id = getattr(motet, "tenant_id", None)
    if isinstance(stream_key, str) and stream_key.strip():
        candidate = task_stream_key(tenant_id, stream_key)
    else:
        candidate = str(getattr(motet, "stream_key", "") or "")
    if candidate and is_task_response_stream(tenant_id, candidate):
        return candidate
    return task_response_stream(tenant_id, getattr(motet, "task_id", None) or "")


def loop_round(motet: Any) -> Optional[int]:
    """The loop round on the command's metadata (a row's ``round``), or None."""
    from motet.core.commands.distributed_types import AGENTIC_LOOP_ITERATION_META_KEY, parse_agentic_loop_iteration

    metadata = getattr(motet, "metadata", None)
    if not isinstance(metadata, dict):
        return None
    return parse_agentic_loop_iteration(metadata.get(AGENTIC_LOOP_ITERATION_META_KEY))


def note_activity_model(motet: Any, label: str, model: Any, *, stream_key: Optional[str] = None) -> None:
    """Put the model a running model call resolved on its row (``model``); its done or failed row keeps it."""
    name = str(model or "").strip()
    if not name:
        return
    motet._activity_model = name
    write_activity(motet, label=label, status="running", stream_key=stream_key)


def activity_model(motet: Any) -> Optional[str]:
    """The model the running command noted for its row (``note_activity_model``), or None."""
    return getattr(motet, "_activity_model", None)


def write_activity(
    motet: Any,
    *,
    label: str,
    status: str,
    source: str = "motet",
    stream_key: Optional[str] = None,
    detail: Optional[str] = None,
    duration_ms: Optional[float] = None,
    error: Any = None,
) -> None:
    """Write the command's ``activity`` row (``running``, ``done`` or ``failed``); never raises."""
    if status not in ACTIVITY_STATUSES or not label:
        return
    try:
        body: Dict[str, Any] = {
            "activity_id": getattr(motet, "command_id", None),
            "label": _clip(label, ACTIVITY_LABEL_MAX_CHARS),
            "status": status,
            "source": source or "motet",
        }
        row_round = loop_round(motet)
        if row_round is not None:
            body["round"] = row_round
        if detail:
            body["detail"] = _clip(detail, DETAIL_MAX_CHARS)
        model = activity_model(motet)
        if model:
            body["model"] = model
        if duration_ms is not None:
            body["duration_ms"] = int(duration_ms)
        if status == "failed":
            from motet.core.commands.public_errors import PublicErrorCode, stream_failure

            failure = stream_failure(error, code=PublicErrorCode.COMMAND_FAILED, message=FAILED_MESSAGE)
            body.update({
                "code": failure.code.value,
                "error": failure.message,
                "retryable": failure.retryable,
                "retry_after_seconds": failure.retry_after_seconds,
                "error_ref": getattr(motet, "command_id", None),
            })
        motet.stream_event("activity", stream_key=activity_stream_key(motet, stream_key), data=json.dumps(body))
    except Exception as exc:
        logger.warning("activity_write_failed", status=status, command_id=getattr(motet, "command_id", None),
                       error=str(exc), error_type=type(exc).__name__)


__all__ = ["ACTIVITY_STATUSES", "DETAIL_MAX_CHARS", "FAILED_MESSAGE",
           "activity_stream_key", "write_activity"]
