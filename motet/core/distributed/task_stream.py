"""
Motet - Task stream end frame (``task_end``): the last entry a task's root writes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Every command writes its events to its task's response stream
    (``{tenant}:task:{task_id}:response``). When a root command finishes,
    the worker writes the stream's last entry, ``task_end``: ``status``
    (``completed``, ``failed``, ``cancelled``, ``paused``), ``task_id``, and
    the result or the public error. That is what lets a client watch a
    task to its end from outside a chat turn. Who owns the stream is the
    task's live row (``task_control``), kept for the stream's hour after
    the task ends.

    The worker states the status where it knows it: ``failed`` from
    ``_answer_error`` (a refusal or a raise) and ``cancelled`` from the
    cancel gate. A root that returned normally is classified once, by
    ``classify_result``: an error envelope is ``failed`` (``cancelled`` when
    its code says so), a workflow's suspend is ``paused`` with its run id,
    anything else ``completed``. A result larger than
    ``END_RESULT_CAP_BYTES`` is left out (``result_truncated``)
    for ``GET /api/v1/tasks/{task_id}/result``, and its stored outcome is
    kept as long as the stream. An agent turn writes its own ``end`` (and
    ``suspended``), so a turn's root gets none from here, and a resumable
    slice that suspended has not finished. ``terminal_events`` names the
    frames that end a given task's stream, so a reader of a workflow's
    stream does not stop at a child turn's ``end``.

Dependencies:
    - motet.core.distributed.tenant_keys: task_response_stream, the stream TTL
    - motet.core.distributed.redis_manager: the portal-aware Valkey client
    - motet.core.distributed.redis_command_data_manager: a result stored apart
    - motet.core.security.encrypted_stream_codec / aad_helpers: the same
      encrypted entry ``stream_event`` writes
    - motet.core.commands.public_errors: the error fields of a failed end
    - motet.core.distributed.task_control: the cancelled marker

Usage:
    from motet.core.distributed.task_stream import COMPLETED, FAILED, classify_result, end_payload, write_task_end

    status, error_type, error_message = classify_result(result)        # a root that returned
    write_task_end(command, status, result=result)                       # the worker, at the end
    write_task_end(command, FAILED, error_type="ValueError", error_message="bad input")
    body = end_payload(task_id, *classify_result(outcome), result=outcome, cap_bytes=None)  # the result route

Notes:
    - Writes are best-effort and logged: a lost ``task_end`` costs a reader,
      never the command.
    - ``task_end`` is encrypted like every other entry (``_envelope``),
      with the stream's plaintext routing fields.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import TASK_RESPONSE_STREAM_TTL_SECONDS, command_key, task_response_stream

logger = structlog.get_logger(__name__)

END_EVENT = "task_end"
END_RESULT_CAP_BYTES = 256 * 1024
STREAM_MAXLEN = 10000
# Roots that write their own end (and suspended) frames.
TURN_COMMAND_TYPES = frozenset({"core.agent_turn", "core.resume_agent_turn"})
TURN_TERMINAL_EVENTS = frozenset({"end", "suspended"})


def terminal_events(command_type: Optional[str]) -> frozenset:
    """The frames that end the stream of a task whose root is ``command_type``.

    A task's own last frame is ``task_end``; a turn's stream ends with the
    turn's ``end`` or ``suspended`` instead. A child turn inside a
    workflow writes its ``end`` onto the same stream, which is why a
    workflow's stream never ends on ``end``.
    """
    if command_type in TURN_COMMAND_TYPES:
        return TURN_TERMINAL_EVENTS
    return frozenset({END_EVENT})

COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
PAUSED = "paused"

Classified = Tuple[str, Optional[str], Optional[str]]  # status, error type, error message


def _client() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client("task_stream")


def _inner(result: Any) -> Any:
    """The command's response envelope inside the worker's outcome wrapper, when wrapped."""
    if isinstance(result, dict) and result.get("status") == "completed" and isinstance(result.get("result"), dict):
        return result["result"]
    return result


def _data(envelope: Any) -> Any:
    """A completed envelope's ``data``; the envelope itself when it has none."""
    return envelope.get("data") if isinstance(envelope, dict) and "data" in envelope else envelope


def classify_result(result: Any) -> Classified:
    """What a root that returned ``result`` ended as: the status, and the error type and message when it failed.

    ``result`` is the command's envelope, the worker's outcome around it,
    or the worker's error outcome (``error`` a string).
    """
    from motet.core.commands.public_errors import envelope_error
    from motet.core.distributed.task_control import TASK_CANCELLED_CODE

    envelope = _inner(result)
    if isinstance(envelope, dict) and envelope.get("status") == "error":
        if isinstance(envelope.get("error"), str):
            return FAILED, envelope.get("error_type"), envelope["error"]
        error = envelope.get("error") if isinstance(envelope.get("error"), dict) else {}
        details = error.get("details") if isinstance(error.get("details"), dict) else {}
        if details.get("code") == TASK_CANCELLED_CODE:
            return CANCELLED, None, None
        failure = envelope_error(envelope) or (None, "Command execution failed")
        return FAILED, failure[0], failure[1]
    data = _data(envelope)
    if isinstance(data, dict) and data.get("suspended") is True and data.get("workflow_run_id"):
        return PAUSED, None, None
    return COMPLETED, None, None


def end_payload(
    task_id: str,
    status: str,
    error_type: Optional[str] = None,
    error_message: Optional[str] = None,
    *,
    result: Any = None,
    cap_bytes: Optional[int] = END_RESULT_CAP_BYTES,
) -> Dict[str, Any]:
    """The ``task_end`` frame's fields for a task that ended as ``status`` (``cap_bytes`` None keeps any result)."""
    from motet.core.commands.public_errors import PublicErrorCode, command_failed_error, public_error

    payload: Dict[str, Any] = {"status": status, "task_id": task_id}
    if status == FAILED:
        return {**payload, **command_failed_error(error_type, error_message).sse_body()}
    if status == CANCELLED:
        return {**payload, **public_error(PublicErrorCode.CANCELLED).sse_body()}
    data = _data(_inner(result))
    if status == PAUSED:
        return {**payload, "workflow_run_id": data.get("workflow_run_id"), "suspend_reason": data.get("suspend_reason")}
    try:
        size = len(json.dumps(data, default=str))
    except (TypeError, ValueError):
        size = (cap_bytes or 0) + 1
    if cap_bytes is not None and size > cap_bytes:
        payload["result_truncated"] = True
    else:
        payload["result"] = data
    return payload


def _sealed_entry(event: str, payload: Dict[str, Any], *, tenant_id: str, project_id: str, task_id: str,
                  command_id: str, agent_id: str = "") -> Dict[str, Any]:
    """One record of a task's stream: its routing fields, and ``payload`` sealed for this stream and event."""
    from motet.core.security.aad_helpers import compute_command_stream_aad
    from motet.core.security.encrypted_stream_codec import encode_encrypted_message_data
    from motet.core.security.encryption_contexts import EncryptionContext

    routing = {"event": event, "timestamp": time.time(), "command_id": command_id, "task_id": task_id,
               "tenant_id": tenant_id, "project_id": project_id}
    return encode_encrypted_message_data(
        message_data=payload, tenant_id=tenant_id, project_id=project_id,
        context=EncryptionContext.COMMAND_STREAM.value,
        include_plaintext={**routing, "agent_id": agent_id} if agent_id else routing,
        aad=compute_command_stream_aad(stream_key=task_response_stream(tenant_id, task_id), event=event,
                                       task_id=task_id, command_id=command_id, tenant_id=tenant_id,
                                       project_id=project_id),
    )


def write_stream_event(event: str, payload: Dict[str, Any], *, tenant_id: str, project_id: str, task_id: str,
                       command_id: str, agent_id: str = "") -> None:
    """Write one event onto a running task's stream from outside its commands (the API)."""
    stream_key, project = task_response_stream(tenant_id, task_id), project_id or "default"
    pipe = _client().pipeline()
    pipe.xadd(stream_key, _sealed_entry(event, payload, tenant_id=tenant_id, project_id=project, task_id=task_id,
                                        command_id=command_id, agent_id=agent_id), maxlen=STREAM_MAXLEN)
    pipe.expire(stream_key, TASK_RESPONSE_STREAM_TTL_SECONDS)
    pipe.execute()


def write_task_end(
    command: Any,
    status: str,
    *,
    result: Any = None,
    error_type: Optional[str] = None,
    error_message: Optional[str] = None,
) -> None:
    """Write ``task_end`` for ``command`` when it is a task's root and not an agent turn (best-effort)."""
    ctx = getattr(command, "distributed_context", None)
    task_id = str(getattr(ctx, "task_id", "") or "")
    if not task_id or getattr(ctx, "parent_command_id", None):
        return
    command_type = command.get_command_type() if hasattr(command, "get_command_type") else ""
    if command_type in TURN_COMMAND_TYPES:
        return
    tenant_id = str(getattr(ctx, "tenant_id", "") or "")
    project_id = str(getattr(ctx, "project_id", "") or "") or "default"
    command_id = str(getattr(command, "command_id", "") or "")
    try:
        payload = end_payload(task_id, status, error_type, error_message, result=result)
        stream_key = task_response_stream(tenant_id, task_id)
        fields = _sealed_entry(END_EVENT, payload, tenant_id=tenant_id, project_id=project_id, task_id=task_id,
                               command_id=command_id)
        pipe = _client().pipeline()
        pipe.xadd(stream_key, fields, maxlen=STREAM_MAXLEN)
        pipe.expire(stream_key, TASK_RESPONSE_STREAM_TTL_SECONDS)
        if payload.get("result_truncated"):
            # The result route reads the stored outcome for as long as the stream says to.
            pipe.expire(command_key(tenant_id, "outcome", command_id), TASK_RESPONSE_STREAM_TTL_SECONDS)
        pipe.execute()
        logger.info("task_end_written", task_id=task_id, command_type=command_type, status=status)
    except Exception as exc:
        logger.warning("task_end_write_failed", task_id=task_id, command_type=command_type, error=str(exc),
                       error_type=type(exc).__name__)


__all__ = [
    "CANCELLED",
    "COMPLETED",
    "END_EVENT",
    "END_RESULT_CAP_BYTES",
    "FAILED",
    "PAUSED",
    "TURN_COMMAND_TYPES",
    "TURN_TERMINAL_EVENTS",
    "classify_result",
    "end_payload",
    "terminal_events",
    "write_stream_event",
    "write_task_end",
]
