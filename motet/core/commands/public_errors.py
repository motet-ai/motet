"""
Motet - Public Errors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The error contract callers see. A failure that reaches a client (chat SSE
    ``error`` frames, non-streaming chat, the conversations, agents, artifact
    upload, command execute and SSO login APIs) carries a stable ``code``, a user-safe
    ``message`` and a retry hint (``retryable``, ``retry_after_seconds``).
    Internal detail — routing filter names, breaker state, worker ids, stack
    traces — stays in the logs.

    ``CommandDispatchError`` is what the invoker raises when a dispatched
    command does not return a result. Its ``code`` says why (no worker route,
    tenant waking, breaker open, timeout, cancelled, the command raised), and
    ``str()`` keeps the ``Command execution failed: …`` text that existing
    callers log and match. ``public_error_for`` turns that exception, or any
    other exception or message, into a ``PublicError``.

Dependencies:
    - pydantic: PublicError model
    - motet.core.conversations.ownership, motet.core.tenancy.tenant_status:
      the exceptions and marker texts classified (imported lazily)

Usage:
    from motet.core.commands.public_errors import (
        CommandDispatchError, DispatchErrorCode, PublicErrorCode, public_error_for,
    )

    try:
        global_invoker.execute_command(command)
    except Exception as exc:
        err = public_error_for(exc)
        logger.warning("dispatch_failed", code=err.code.value, error=str(exc))
        return JSONResponse(err.http_body(), status_code=err.http_status)

Notes:
    - ``DispatchErrorCode`` values travel on executor results as ``error_code``;
      ``PublicErrorCode`` values are what clients see.
    - ``project_not_found`` (404) answers a request whose project
      (``X-Project-Id``, the token's project claim, or ``default``) is not
      an active project of the caller's organization: missing and disabled
      are the same answer.
    - A turn its worker refused for its surface (not in the organization's
      catalog, or the agent may not be used there) answers
      ``invalid_request`` with the catalog's message, as the chat route
      does before it dispatches.
    - A chat request's prefilled tool call that the turn refused before
      anything ran (no such tool, not one of the agent's, arguments that do
      not fit) answers ``invalid_request`` with the refusal
      (``PREFILLED_REFUSED_PREFIX`` and the reason): the caller named the
      call, and needs the reason to fix it.
    - ``cancelled`` is not a failure for a chat turn (the stream ends with
      ``end`` and ``stop_reason: "cancelled"``); other callers get it as an
      error with HTTP 409.
    - ``record_unreadable`` (500) answers a request that met a stored record
      which is there but does not decrypt (``RecordUnreadable``, or its name
      in an error envelope's text). It is never ``not found``; the store and
      key are in the ``stored_record_unreadable`` log line.
    - ``tenant_wake_failed`` (the platform could not wake the tenant's seat)
      and a platform command the platform worker does not know answer
      ``unavailable``: the platform's fault, detail in the logs.
    - A bundle's command or tool on a worker whose load of that bundle failed
      answers ``command_failed`` with ``error_type`` ``BundleLoadFailedError``
      and the load's reason (the bundle's own import error, never a worker
      id), not ``command_not_found``.
    - ``model_key_needed`` carries the refusal of a model call no key may be
      used for: whose key is missing and where an admin adds one.
    - ``command_failed`` keeps the command's own exception type and message:
      that text is the command author's, and the caller needs it to fix the
      call. ``turn_failed`` and ``internal_error`` never carry internal text.
    - ``stream_failure`` builds the failure a chat stream frame carries for
      one tool call or workflow step (``tool_failed``, ``step_failed``, or a
      more specific code such as ``timeout``). Its message is fixed text,
      never the exception's: the agent sees the real error in its tool
      observation, and the frame's ``error_ref`` finds it in the logs.
      ``tool_failed_message`` is that fixed text for a tool; conversation
      history's tool summaries use it too. ``tool_failure`` is that failure
      for one tool call: its ``code`` is the code a call's recorded outcome
      carries.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class DispatchErrorCode(str, Enum):
    """Why a dispatched command returned no result (executor ``error_code``)."""

    NO_WORKER_ROUTE = "no_worker_route"
    TENANT_WAKING = "tenant_waking"
    TENANT_WAKE_FAILED = "tenant_wake_failed"
    CIRCUIT_OPEN = "circuit_open"
    COMMAND_TIMEOUT = "command_timeout"
    TASK_CANCELLED = "task_cancelled"
    WORKFLOW_CANCELLED = "workflow_cancelled"
    COMMAND_FAILED = "command_failed"
    COMMAND_RECLAIMED = "command_reclaimed"
    COMMUNICATION_ERROR = "communication_error"


CANCELLED_DISPATCH_CODES = frozenset(
    {DispatchErrorCode.TASK_CANCELLED.value, DispatchErrorCode.WORKFLOW_CANCELLED.value}
)


class PublicErrorCode(str, Enum):
    """Stable error codes clients branch on."""

    TENANT_WAKING = "tenant_waking"
    NO_WORKER_AVAILABLE = "no_worker_available"
    SERVICE_RECOVERING = "service_recovering"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    AGENT_NOT_FOUND = "agent_not_found"
    CONVERSATION_NOT_FOUND = "conversation_not_found"
    PROJECT_NOT_FOUND = "project_not_found"
    ACCESS_DENIED = "access_denied"
    TENANT_DISABLED = "tenant_disabled"
    COMMAND_FAILED = "command_failed"
    COMMAND_NOT_FOUND = "command_not_found"
    TURN_FAILED = "turn_failed"
    UNAVAILABLE = "unavailable"
    INTERNAL_ERROR = "internal_error"
    INVALID_REDIRECT_URI = "invalid_redirect_uri"
    INVALID_REQUEST = "invalid_request"
    TOOL_FAILED = "tool_failed"
    STEP_FAILED = "step_failed"
    RECORD_UNREADABLE = "record_unreadable"
    ADMIN_ACCESS_OFF = "admin_access_off"
    REASON_NEEDED = "reason_needed"
    ORGANIZATION_NOT_MEMBER = "organization_not_member"
    ORGANIZATION_REQUIRED = "organization_required"
    BUDGET_EXCEEDED = "budget_exceeded"
    MODEL_KEY_NEEDED = "model_key_needed"
    TURN_RUNNING = "turn_running"
    QUEUE_FULL = "queue_full"
    NOT_QUEUED = "not_queued"


# Seconds a client should wait before retrying. The breaker figure matches the
# executor's recovery timeout.
TENANT_WAKING_RETRY_SECONDS = 10
NO_WORKER_RETRY_SECONDS = 15
BREAKER_RETRY_SECONDS = 15
UNAVAILABLE_RETRY_SECONDS = 15


class PublicError(BaseModel):
    """A failure as a client sees it: code, user-safe message, retry hint."""

    code: PublicErrorCode = Field(..., description="Stable error code clients branch on")
    message: str = Field(..., description="User-safe message; never internal routing or stack detail")
    retryable: bool = Field(default=False, description="True when the same request may succeed if sent again")
    retry_after_seconds: Optional[int] = Field(
        default=None, description="Seconds to wait before retrying, when known"
    )
    http_status: int = Field(default=500, exclude=True, description="HTTP status for API responses")
    error_type: Optional[str] = Field(
        default=None, description="Exception type a command raised (command_failed only)"
    )
    task_id: Optional[str] = Field(
        default=None, description="The turn that runs in the conversation (turn_running only)"
    )

    def _body(self, message_field: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            message_field: self.message,
            "code": self.code.value,
            "retryable": self.retryable,
            "retry_after_seconds": self.retry_after_seconds,
        }
        if self.error_type:
            out["error_type"] = self.error_type
        if self.task_id:
            out["task_id"] = self.task_id
        return out

    def sse_body(self) -> Dict[str, Any]:
        """SSE ``error`` frame data: the message is ``error``."""
        return self._body("error")

    def http_body(self) -> Dict[str, Any]:
        """HTTP error JSON: the message is ``detail``, FastAPI's error field."""
        return self._body("detail")

    def http_headers(self) -> Dict[str, str]:
        """``Retry-After`` when the client should wait before retrying."""
        if self.retryable and self.retry_after_seconds:
            return {"Retry-After": str(int(self.retry_after_seconds))}
        return {}


class CommandDispatchError(RuntimeError):
    """A dispatched command returned no result; ``code`` says why.

    ``detail`` is the internal reason (for logs). ``error_type`` is the
    exception type the command raised when ``code`` is ``command_failed``.
    """

    def __init__(
        self,
        detail: str,
        *,
        code: Optional[str] = None,
        error_type: Optional[str] = None,
        command_type: Optional[str] = None,
    ) -> None:
        super().__init__(f"Command execution failed: {detail}")
        self.detail = detail
        self.code = code
        self.error_type = error_type
        self.command_type = command_type


_ROUTING_MARKERS = ("No workers", "No suitable workers", "TenantDomainFilter")
_UNKNOWN_AGENT = re.compile(r"Unknown agent:\s*'?([^'\s,;]+)'?")
_UNKNOWN_COMMAND = "Unknown command type"
# A turn refused for its surface (``motet.core.surfaces.agent_surface``), as text.
_SURFACE_REFUSED = re.compile(r"Agent \S+ is not allowed on surface \S+\.|Surface not found: [^\s,;'\"]+")
# A chat request's prefilled tool call the agent loop refused before anything ran, as text.
PREFILLED_REFUSED_PREFIX = "Prefilled tool call rejected: "
_PREFILLED_REFUSED = re.compile(re.escape(PREFILLED_REFUSED_PREFIX) + r"[^\n]+")
# RecordUnreadable as text, after it crossed a worker boundary in an error envelope.
_RECORD_UNREADABLE = "RecordUnreadable"
# A cancel reason is stored and streamed in clear, so it names the error's type only: the message can
# quote the command's input and stays in the sealed outcome.
_COMMAND_ERROR_REASON = re.compile(r"^command_error:\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")


def command_error_cancel_reason(exc: BaseException) -> str:
    """The cancel reason a command that raised ``exc`` writes for its own scope: its type, never its message."""
    return f"command_error: {type(exc).__name__}"


def command_error_from_cancel_reason(reason: Any) -> Optional[str]:
    """The error type when a cancel reason records a command that raised, else None."""
    match = _COMMAND_ERROR_REASON.match(str(reason or "").strip())
    return match.group(1) if match else None


def _make(code: PublicErrorCode, **kw: Any) -> PublicError:
    spec = _SPECS[code]
    fields = {**spec, **{k: v for k, v in kw.items() if v is not None}}
    return PublicError(code=code, **fields)


_SPECS: Dict[PublicErrorCode, Dict[str, Any]] = {
    PublicErrorCode.TENANT_WAKING: {
        "message": "Your workspace is starting up. Try again in a few seconds.",
        "retryable": True,
        "retry_after_seconds": TENANT_WAKING_RETRY_SECONDS,
        "http_status": 503,
    },
    PublicErrorCode.NO_WORKER_AVAILABLE: {
        "message": "No worker is available to handle this request right now. Try again shortly.",
        "retryable": True,
        "retry_after_seconds": NO_WORKER_RETRY_SECONDS,
        "http_status": 503,
    },
    PublicErrorCode.SERVICE_RECOVERING: {
        "message": "The service is recovering from recent errors. Try again shortly.",
        "retryable": True,
        "retry_after_seconds": BREAKER_RETRY_SECONDS,
        "http_status": 503,
    },
    PublicErrorCode.TIMEOUT: {
        "message": "The request took too long and was stopped. Try again.",
        "retryable": True,
        "http_status": 504,
    },
    PublicErrorCode.CANCELLED: {
        "message": "The request was cancelled.",
        "retryable": False,
        "http_status": 409,
    },
    PublicErrorCode.AGENT_NOT_FOUND: {
        "message": "Agent not found.",
        "retryable": False,
        "http_status": 404,
    },
    PublicErrorCode.CONVERSATION_NOT_FOUND: {
        "message": "Conversation not found.",
        "retryable": False,
        "http_status": 404,
    },
    PublicErrorCode.PROJECT_NOT_FOUND: {
        "message": "Project not found.",
        "retryable": False,
        "http_status": 404,
    },
    PublicErrorCode.ACCESS_DENIED: {
        "message": "Access denied.",
        "retryable": False,
        "http_status": 403,
    },
    PublicErrorCode.TENANT_DISABLED: {
        "message": "This workspace is disabled. Contact your administrator.",
        "retryable": False,
        "http_status": 403,
    },
    PublicErrorCode.COMMAND_FAILED: {
        "message": "The command failed.",
        "retryable": False,
        "http_status": 500,
    },
    PublicErrorCode.COMMAND_NOT_FOUND: {
        "message": "That command is not available on any worker for this tenant.",
        "retryable": False,
        "http_status": 404,
    },
    PublicErrorCode.TURN_FAILED: {
        "message": "The agent could not complete this turn. If it keeps happening, contact your administrator.",
        "retryable": False,
        "http_status": 500,
    },
    PublicErrorCode.UNAVAILABLE: {
        "message": "This service is temporarily unavailable. Try again shortly.",
        "retryable": True,
        "retry_after_seconds": UNAVAILABLE_RETRY_SECONDS,
        "http_status": 503,
    },
    PublicErrorCode.INVALID_REQUEST: {
        "message": "The request is not valid.",
        "retryable": False,
        "http_status": 400,
    },
    PublicErrorCode.INVALID_REDIRECT_URI: {
        "message": "redirect_uri must be a path on this server, such as /chat.",
        "retryable": False,
        "http_status": 400,
    },
    PublicErrorCode.INTERNAL_ERROR: {
        "message": "Something went wrong on our side. If it keeps happening, contact your administrator.",
        "retryable": False,
        "http_status": 500,
    },
    PublicErrorCode.TOOL_FAILED: {
        "message": "The tool failed.",
        "retryable": False,
        "http_status": 500,
    },
    PublicErrorCode.STEP_FAILED: {
        "message": "The workflow step failed.",
        "retryable": False,
        "http_status": 500,
    },
    PublicErrorCode.RECORD_UNREADABLE: {
        "message": "Stored data could not be read. Contact your administrator.",
        "retryable": False,
        "http_status": 500,
    },
    PublicErrorCode.ADMIN_ACCESS_OFF: {
        "message": "This organization's admin data access is off: only the person reads their own data.",
        "retryable": False,
        "http_status": 403,
    },
    PublicErrorCode.REASON_NEEDED: {
        "message": "Reading another person's data needs an open case or a reason of 5 to 500 characters.",
        "retryable": False,
        "http_status": 403,
    },
    PublicErrorCode.ORGANIZATION_NOT_MEMBER: {
        "message": "You are not a member of that organization.",
        "retryable": False,
        "http_status": 403,
    },
    PublicErrorCode.ORGANIZATION_REQUIRED: {
        "message": "You belong to more than one organization; choose one (X-Motet-Organization).",
        "retryable": False,
        "http_status": 400,
    },
    PublicErrorCode.BUDGET_EXCEEDED: {
        "message": "A spending limit in this organization is reached; an admin can raise it.",
        "retryable": False,
        "http_status": 429,
    },
    PublicErrorCode.MODEL_KEY_NEEDED: {
        "message": "No key is set for this model's provider. An admin can add one in Manage.",
        "retryable": False,
        "http_status": 409,
    },
    PublicErrorCode.TURN_RUNNING: {
        "message": "A turn is running in this conversation. Send this once it has ended.",
        "retryable": True,
        "http_status": 409,
    },
    PublicErrorCode.QUEUE_FULL: {
        "message": "This conversation's queue is full. Delete a queued message, or wait for one to run.",
        "retryable": False,
        "http_status": 409,
    },
    PublicErrorCode.NOT_QUEUED: {
        "message": "That message is no longer in the queue: its turn has started, or it was deleted.",
        "retryable": False,
        "http_status": 409,
    },
}


def public_error(code: PublicErrorCode, message: Optional[str] = None, **kw: Any) -> PublicError:
    """The standard error for ``code``, optionally with a more specific message."""
    return _make(code, message=message, **kw)


def _from_dispatch_code(code: str, exc: Optional[CommandDispatchError]) -> Optional[PublicError]:
    if code == DispatchErrorCode.TENANT_WAKING.value:
        return _make(PublicErrorCode.TENANT_WAKING)
    if code == DispatchErrorCode.NO_WORKER_ROUTE.value:
        return _make(PublicErrorCode.NO_WORKER_AVAILABLE)
    if code == DispatchErrorCode.CIRCUIT_OPEN.value:
        return _make(PublicErrorCode.SERVICE_RECOVERING)
    if code == DispatchErrorCode.COMMAND_TIMEOUT.value:
        return _make(PublicErrorCode.TIMEOUT)
    if code in CANCELLED_DISPATCH_CODES:
        return _make(PublicErrorCode.CANCELLED)
    if code == DispatchErrorCode.COMMAND_FAILED.value and exc is not None:
        # The communicator already wrote "<Type>: <message>".
        return _command_failed(exc.error_type, exc.detail)
    if code in (DispatchErrorCode.COMMUNICATION_ERROR.value, DispatchErrorCode.COMMAND_RECLAIMED.value):
        return _make(PublicErrorCode.NO_WORKER_AVAILABLE)
    return None


def _platform_fault(exc: CommandDispatchError) -> bool:
    """A failed tenant wake, or a platform command the platform worker does not know."""
    if exc.code == DispatchErrorCode.TENANT_WAKE_FAILED.value:
        return True
    if _UNKNOWN_COMMAND not in str(exc):
        return False
    from motet.core.workers.platform_commands import PLATFORM_COMMANDS

    return (exc.command_type or "") in PLATFORM_COMMANDS


def _command_failed(error_type: Optional[str], text: str) -> PublicError:
    etype = (error_type or "").strip() or None
    status = 422 if etype in ("ValidationError", "ValueError", "TypeError", "KeyError") else 500
    return _make(PublicErrorCode.COMMAND_FAILED, message=text.strip() or None, error_type=etype, http_status=status)


def command_failed_error(error_type: Optional[str], message: Optional[str]) -> PublicError:
    """A command raised: keep its exception type and message (the author's text)."""
    etype = (error_type or "").strip()
    msg = (message or "").strip()
    return _command_failed(etype, f"{etype}: {msg}" if etype and msg else (msg or etype))


def envelope_error(result: Any) -> Optional[tuple[Optional[str], str]]:
    """``(type, message)`` when a command result is an error envelope, else None.

    Reads both the command envelope (``{"status": "error", "error": {...}}``)
    and the invoker's wait-outcome wrapper around it
    (``{"status": "completed", "result": <envelope>}``).
    """
    if not isinstance(result, dict):
        return None
    inner = result.get("result")
    if result.get("status") == "completed" and isinstance(inner, dict):
        return envelope_error(inner)
    if result.get("status") != "error":
        return None
    err = result.get("error")
    if isinstance(err, dict):
        etype = str(err.get("type") or "") or None
        return etype, str(err.get("message") or etype or "Command execution failed")
    return None, str(err or "Command execution failed")


def public_error_for(
    exc_or_message: Any,
    *,
    default: PublicErrorCode = PublicErrorCode.INTERNAL_ERROR,
) -> PublicError:
    """Classify an exception or message into the error a client sees.

    ``default`` is used when nothing more specific matches (``turn_failed``
    for a chat turn, ``internal_error`` elsewhere).
    """
    from motet.core.conversations.ownership import (
        ACCESS_DENIED_MESSAGE,
        CONVERSATION_NOT_FOUND_MESSAGE,
        ConversationNotFound,
        is_conversation_access_denied,
    )
    from motet.core.tenancy.tenant_status import TenantDisabledError, TenantStatusUnreadable

    from motet.core.security.record_errors import RecordUnreadable

    exc = exc_or_message if isinstance(exc_or_message, BaseException) else None
    if isinstance(exc, PublicErrorException):
        return exc.error
    if isinstance(exc, RecordUnreadable) or _RECORD_UNREADABLE in str(exc_or_message or ""):
        # A stored record is there and does not open: an operator fault, never "not found".
        return _make(PublicErrorCode.RECORD_UNREADABLE)
    if isinstance(exc, CommandDispatchError) and _platform_fault(exc):
        # The platform could not wake the tenant's seat, or lacks one of its
        # own commands: an operator fault, not the caller's.
        return _make(PublicErrorCode.UNAVAILABLE)
    from motet.core.bundles.hosting import BUNDLE_LOAD_FAILED, BundleLoadFailedError

    if isinstance(exc, BundleLoadFailedError) or BUNDLE_LOAD_FAILED in str(exc_or_message or ""):
        # The command exists; its bundle did not load on the worker that got it, and the reason is the message.
        return _command_failed("BundleLoadFailedError", str(exc_or_message or ""))
    if _UNKNOWN_COMMAND in str(exc_or_message or ""):
        # The worker that got it has no such command (a task-layer failure).
        return _make(PublicErrorCode.COMMAND_NOT_FOUND)
    if isinstance(exc, CommandDispatchError) and exc.code:
        mapped = _from_dispatch_code(str(exc.code), exc)
        if mapped is not None:
            return mapped
    if isinstance(exc, ConversationNotFound):
        return _make(PublicErrorCode.CONVERSATION_NOT_FOUND)
    if isinstance(exc, TenantDisabledError):
        return _make(PublicErrorCode.TENANT_DISABLED)
    if isinstance(exc, TenantStatusUnreadable):
        return _make(PublicErrorCode.UNAVAILABLE)

    # Failures that crossed a worker boundary arrive as text (a command's
    # error envelope, an agent-loop failure, a child dispatch inside a turn).
    text = str(exc_or_message or "")
    from motet.core.cost.budget_enforcer import BUDGET_REFUSAL_RE

    refusal = BUDGET_REFUSAL_RE.search(text)
    if refusal:
        # A spending limit refused a model call: the limit's own message (which one, when it resets).
        return _make(PublicErrorCode.BUDGET_EXCEEDED, message=refusal.group(0))
    from motet.core.models.provider_keys import MODEL_KEY_REFUSAL_RE

    no_key = MODEL_KEY_REFUSAL_RE.search(text)
    if no_key:
        # No key a model call may use: the refusal's own message (whose key is missing, where an admin adds one).
        return _make(PublicErrorCode.MODEL_KEY_NEEDED, message=no_key.group(0))
    if is_conversation_access_denied(exc if exc is not None else text):
        return _make(PublicErrorCode.ACCESS_DENIED, message=ACCESS_DENIED_MESSAGE)
    if CONVERSATION_NOT_FOUND_MESSAGE in text:
        return _make(PublicErrorCode.CONVERSATION_NOT_FOUND)
    match = _UNKNOWN_AGENT.search(text)
    if match:
        return _make(PublicErrorCode.AGENT_NOT_FOUND, message=f"Agent '{match.group(1)}' was not found.")
    if "Role not authorized for agent" in text:
        return _make(PublicErrorCode.ACCESS_DENIED, message="You are not allowed to use this agent.")
    surface_refusal = _SURFACE_REFUSED.search(text)
    if surface_refusal:
        return _make(PublicErrorCode.INVALID_REQUEST, message=surface_refusal.group(0))
    prefilled_refusal = _PREFILLED_REFUSED.search(text)
    if prefilled_refusal:
        # The caller named the tool and its arguments: the reason is theirs to fix the call with.
        return _make(PublicErrorCode.INVALID_REQUEST, message=prefilled_refusal.group(0))
    if "is disabled" in text and "Tenant" in text:
        return _make(PublicErrorCode.TENANT_DISABLED)
    if "status could not be read" in text and "Tenant" in text:
        return _make(PublicErrorCode.UNAVAILABLE)
    if "Circuit breaker is open" in text:
        return _make(PublicErrorCode.SERVICE_RECOVERING)
    if any(marker in text for marker in _ROUTING_MARKERS):
        return _make(PublicErrorCode.NO_WORKER_AVAILABLE)
    lowered = text.lower()
    if "task cancelled" in lowered or "workflow cancelled" in lowered:
        return _make(PublicErrorCode.CANCELLED)
    if "timed out" in lowered or "time limit" in lowered:
        return _make(PublicErrorCode.TIMEOUT)
    return _make(default)


def tool_failed_message(tool_name: str) -> str:
    """The user-safe text for a failed tool call: what a client sees instead of the error."""
    return f"The tool '{tool_name}' failed."


def server_not_started_message(server_id: str) -> str:
    """The user-safe text for a tool call whose MCP server did not start; the reason is the admins' to read."""
    return f"The server '{server_id}' could not start. An admin of your organization can see why in Manage."


# Codes whose message would be the failure's own text, or a turn-level
# message that does not fit one tool call: a stream frame uses its own.
_STREAM_GENERIC_CODES = frozenset(
    {
        PublicErrorCode.COMMAND_FAILED,
        PublicErrorCode.TURN_FAILED,
        PublicErrorCode.INTERNAL_ERROR,
        PublicErrorCode.TOOL_FAILED,
        PublicErrorCode.STEP_FAILED,
    }
)


def stream_failure(
    exc_or_message: Any,
    *,
    code: PublicErrorCode,
    message: Optional[str] = None,
) -> PublicError:
    """The failure a client stream frame carries for one tool call or workflow step.

    A recognised cause keeps its code and message (``timeout``,
    ``no_worker_available``, ``cancelled`` ...). Anything else is ``code``
    with ``message``. The failure's own text is never the message: it can
    hold internal addresses, paths, SQL, or a third party's error body.
    """
    err = public_error_for(exc_or_message, default=code)
    if err.code in _STREAM_GENERIC_CODES:
        return _make(code, message=message)
    return err.model_copy(update={"error_type": None})


# What a seat answers a ``spawn`` whose server did not start: ``<server>`` + this + the reason
# (``seat/mcp_stream_link._handle`` words its answer with it).
SERVER_DID_NOT_START = " did not start: "


def tool_failure(tool_name: str, error: Any) -> PublicError:
    """The failure for one tool call: ``tool_failed`` or a recognised cause, with fixed text.

    ``core.tool_execution`` decides a call's outcome code with this, and the
    agent loop uses it for a call that never reported one. A call whose MCP
    server did not start says so, without the server's own error text.
    """
    message = tool_failed_message(tool_name)
    parts = tool_name.split(".")
    if len(parts) >= 3 and parts[0] == "mcp" and SERVER_DID_NOT_START in str(error):
        message = server_not_started_message(parts[1])
    return stream_failure(error, code=PublicErrorCode.TOOL_FAILED, message=message)


class PublicErrorException(Exception):
    """Raise to fail with a specific ``PublicError`` (the API renders its body and status)."""

    def __init__(self, error: PublicError) -> None:
        super().__init__(error.message)
        self.error = error


def is_cancellation(exc_or_message: Any) -> bool:
    """True when the failure is a cooperative cancel (a stop, not an error)."""
    if isinstance(exc_or_message, CommandDispatchError) and exc_or_message.code:
        return str(exc_or_message.code) in CANCELLED_DISPATCH_CODES
    return public_error_for(exc_or_message).code is PublicErrorCode.CANCELLED


__all__ = [
    "SERVER_DID_NOT_START",
    "BREAKER_RETRY_SECONDS",
    "CANCELLED_DISPATCH_CODES",
    "CommandDispatchError",
    "DispatchErrorCode",
    "PublicError",
    "PublicErrorCode",
    "PublicErrorException",
    "command_error_cancel_reason",
    "command_error_from_cancel_reason",
    "command_failed_error",
    "envelope_error",
    "is_cancellation",
    "public_error",
    "public_error_for",
    "stream_failure",
    "tool_failed_message",
    "tool_failure",
]
