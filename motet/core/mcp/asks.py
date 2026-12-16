"""
Motet - A server's question to the person during a tool call

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    An MCP server may ask the person something while one of its tools runs
    (``elicitation/create``). The server's seat hands the question to the
    worker that runs the call (an ``elicitation`` event on the instance's
    event stream); this module is what that worker and the API do with it.

    The worker (``open_ask``) writes the question as a record in the
    tenant's Valkey (``{tenant}:mcp:ask:{ask_id}``, the text sealed under
    the tenant's key) and puts it on the call's card as a ``tool_question``
    frame. The person answers through the API (``answer``), which checks
    the answer against the question's fields and writes it into the same
    record. The worker reads the record while it waits for the call
    (``answered``), sends the answer to the seat over the link, and closes
    the card's question (``close``).

    A question is asked only where a person is there to answer
    (``cannot_ask``): the call has a card, a person made it, the turn can
    wait for a person, and the organization has not turned questions off
    for the server. Otherwise the worker declines for them.

Dependencies:
    - motet.core.privacy.sealed_record: the question and the answer sealed under the tenant's key
    - motet.core.tools.tool_output: the running call and its card
    - motet.core.distributed.redis_manager: the tenant's Valkey client, portal-aware (it awaits the worker's
      loop inside a command)

Usage:
    why_not = cannot_ask(motet, "weather")
    ask = open_ask(motet, call, server_id="weather", event=event_data)   # the worker
    answer("acme", ask_id, principal_id="ada", action="accept", content={"city": "Boston"})  # the API
    told = answered(ask)        # {"action": "accept", "content": {...}} once the person answered

Notes:
    - The question is the server's text, shown as the server's words under
      the server's name. It is never given to the model.
    - A call whose question was declined for the person, or went unanswered,
      gets a line of Motet's own in its result saying so (``declined_note``,
      ``UNANSWERED_NOTE``), so the agent does not offer a retry that would
      end the same way.
    - Only the person whose call it is may answer, once, before the
      question expires (``ASK_WAIT_SECONDS`` after it was asked).
    - An answer holds only the fields the question named, each of the type
      it named; text is cut to ``ANSWER_TEXT_MAX`` characters.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import structlog

from motet.core.distributed.tenant_keys import tenant_key
from motet.core.mcp.stream_link import ASK_WAIT_SECONDS

logger = structlog.get_logger(__name__)

_CLIENT_ID = "mcp_asks"
ANSWER_TEXT_MAX = 2000
# A record outlives its question a little, so a late answer is told it came too late rather than "not found".
RECORD_TTL_SECONDS = int(ASK_WAIT_SECONDS) + 60
STATE_ASKED = "asked"
STATE_ANSWERED = "answered"


# What Motet adds to a call's result (the model reads it) when the server's question never got a person's answer:
# the server's own result only says it got none, and the agent would otherwise offer to call it again.
UNANSWERED_NOTE = ("Motet: this server asked the person a question during the call, and nobody answered within "
                   f"{int(ASK_WAIT_SECONDS)} seconds.")


def declined_note(why_not: str) -> str:
    """The note for a question that was declined for the person without being shown, with why."""
    return (f"Motet: this server asked the person a question during the call. It was not shown to them and was "
            f"declined for them, because {why_not}. Calling the tool again will be declined the same way.")


class AskError(Exception):
    """An answer that cannot be taken; ``code`` is ``not_found``, ``not_yours``, ``closed`` or ``invalid``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class OpenAsk:
    """A question a worker put to the person and waits on."""

    ask_id: str
    tenant_id: str
    project_id: str
    principal_id: str
    expires_at: float


def ask_key(tenant_id: str, ask_id: str) -> str:
    """The tenant's record of one question."""
    return tenant_key(tenant_id, f"mcp:ask:{ask_id}")


def _client(redis_client: Any = None) -> Any:
    if redis_client is not None:
        return redis_client
    # Portal-aware: a worker calls this inside a command, where a sync client would stall its loop.
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client(_CLIENT_ID)


def _seal(content: Dict[str, Any], *, key: str, tenant_id: str, project_id: str, principal_id: str) -> Any:
    from motet.core.privacy.sealed_record import SealedRecord

    return SealedRecord(public={}, content=content).seal(
        key=key, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)["sealed"]


def _open(sealed: Any, *, key: str, tenant_id: str, project_id: str, principal_id: str) -> Dict[str, Any]:
    from motet.core.privacy.sealed_record import open_content

    return open_content(sealed, key=key, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)


def cannot_ask(motet: Any, server_id: str) -> str:
    """Why the running call's person cannot be asked ("" when they can).

    They can when a person made the call, the turn is one that can wait
    for a person (not a schedule's run, not a client that runs its own
    tools), and the organization lets the server ask. The caller has
    already found the call's card (``stream_link_client.call_watch``).
    """
    from motet.core.bundles.mcp_installs import installed_mcp_service

    if not getattr(motet, "principal_id", None) or not getattr(motet, "tenant_id", None):
        return "no person made the call"
    context = getattr(getattr(motet, "_command", None), "distributed_context", None)
    metadata = getattr(context, "metadata", None) or {}
    if metadata.get("approvals_unavailable"):
        return "the client runs its own tools and cannot be asked"
    if getattr(context, "schedule_id", None):
        return "a schedule's run has nobody waiting"
    entry = installed_mcp_service(motet.tenant_id, server_id) or {}
    if entry.get("questions_off"):
        return "the organization turned this server's questions off"
    return ""


def open_ask(motet: Any, call: Any, *, server_id: str, event: Dict[str, Any], redis_client: Any = None) -> OpenAsk:
    """Put a server's question to the running call's person: the record, then the card's frame."""
    ask_id = str(event.get("ask_id") or "")
    tenant_id, project_id = str(motet.tenant_id), str(getattr(motet, "project_id", None) or "default")
    principal_id = str(motet.principal_id)
    expires_at = time.time() + ASK_WAIT_SECONDS
    key = ask_key(tenant_id, ask_id)
    question = {"message": str(event.get("message") or ""), "schema": event.get("schema") or {}}
    record = {
        "state": STATE_ASKED, "principal_id": principal_id, "project_id": project_id, "server_id": server_id,
        "tool_name": call.tool_name, "tool_call_id": call.tool_call_id, "expires_at": expires_at,
        "question": _seal(question, key=key, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id),
    }
    _client(redis_client).set(key, json.dumps(record), ex=RECORD_TTL_SECONDS)
    # The frame's fields are written out where it is sent: the stream reference's test reads them from here.
    motet.stream_event("tool_question", stream_key=call.stream_key, data=json.dumps({
        "tool_name": call.tool_name, "tool_call_id": call.tool_call_id, "ask_id": ask_id, "server_id": server_id,
        "message": question["message"], "schema": question["schema"], "expires_at": expires_at,
        "answer": f"/api/v1/mcp/asks/{ask_id}",
    }))
    logger.info("mcp_server_question_asked", server_id=server_id, tool_name=call.tool_name, ask_id=ask_id)
    return OpenAsk(ask_id=ask_id, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                   expires_at=expires_at)


def answered(ask: OpenAsk, *, redis_client: Any = None) -> Optional[Dict[str, Any]]:
    """The person's answer to ``ask`` (``{"action", "content"}``) once they gave one, else None."""
    raw = _client(redis_client).get(ask_key(ask.tenant_id, ask.ask_id))
    if not raw:
        return None
    record = json.loads(raw)
    if record.get("state") != STATE_ANSWERED:
        return None
    told = _open(record.get("answer"), key=ask_key(ask.tenant_id, ask.ask_id), tenant_id=ask.tenant_id,
                 project_id=ask.project_id, principal_id=ask.principal_id)
    return {"action": str(told.get("action") or "decline"), "content": dict(told.get("content") or {})}


def close(motet: Any, call: Any, ask: OpenAsk, action: str, *, redis_client: Any = None) -> None:
    """The question is over (answered, expired or its call ended): drop the record and close it on the card."""
    try:
        _client(redis_client).delete(ask_key(ask.tenant_id, ask.ask_id))
        motet.stream_event("tool_question", stream_key=call.stream_key, data=json.dumps({
            "tool_name": call.tool_name, "tool_call_id": call.tool_call_id, "ask_id": ask.ask_id,
            "closed": True, "action": action}))
    except Exception as exc:  # the call's answer is what matters; the record expires by itself
        logger.warning("mcp_server_question_not_closed", ask_id=ask.ask_id, error=str(exc),
                       error_type=type(exc).__name__)


def checked_content(schema: Any, content: Any) -> Dict[str, Any]:
    """An accepted answer's content, held to the question's fields; raises ``AskError('invalid')`` when it is not."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or not isinstance(content, dict):
        raise AskError("invalid", "the answer must be an object of the question's fields")
    unknown = sorted(set(content) - set(properties))
    if unknown:
        raise AskError("invalid", f"the question has no field {unknown[0]!r}")
    missing = sorted(name for name in (schema.get("required") or []) if name in properties and name not in content)
    if missing:
        raise AskError("invalid", f"the field {missing[0]!r} is required")
    checked: Dict[str, Any] = {}
    for name, value in content.items():
        kind = (properties[name] or {}).get("type")
        allowed = (properties[name] or {}).get("enum")
        if kind == "string" and isinstance(value, str):
            value = value[:ANSWER_TEXT_MAX]
        elif kind == "boolean" and isinstance(value, bool):
            pass
        elif kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
            pass
        elif kind == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            pass
        else:
            raise AskError("invalid", f"the field {name!r} must be a {kind}")
        if isinstance(allowed, list) and value not in allowed:
            raise AskError("invalid", f"the field {name!r} must be one of the question's choices")
        checked[name] = value
    return checked


def answer(tenant_id: str, ask_id: str, *, principal_id: str, action: str, content: Any = None,
           redis_client: Any = None) -> None:
    """Record the person's answer to a question (``accept`` with content, or ``decline``).

    Raises ``AskError``: ``not_found`` (no such question, or it expired),
    ``not_yours`` (another person's call), ``closed`` (already answered)
    or ``invalid`` (an action or content the question does not take).
    """
    if action not in ("accept", "decline"):
        raise AskError("invalid", "the action must be accept or decline")
    client = _client(redis_client)
    key = ask_key(tenant_id, ask_id)
    raw = client.get(key)
    if not raw:
        raise AskError("not_found", "the question is not there; it may have expired")
    record = json.loads(raw)
    if str(record.get("principal_id") or "") != str(principal_id):
        raise AskError("not_yours", "only the person whose call it is can answer")
    if record.get("state") != STATE_ASKED or float(record.get("expires_at") or 0) < time.time():
        raise AskError("closed", "the question is closed")
    project_id = str(record.get("project_id") or "default")
    told: Dict[str, Any] = {"action": action}
    if action == "accept":
        question = _open(record.get("question"), key=key, tenant_id=tenant_id, project_id=project_id,
                         principal_id=str(principal_id))
        told["content"] = checked_content(question.get("schema"), content if content is not None else {})
    record["state"] = STATE_ANSWERED
    record["answer"] = _seal(told, key=key, tenant_id=tenant_id, project_id=project_id,
                             principal_id=str(principal_id))
    client.set(key, json.dumps(record), ex=max(1, int(float(record.get("expires_at") or 0) - time.time()) + 60))
    logger.info("mcp_server_question_answered", ask_id=ask_id, action=action,
                server_id=record.get("server_id"))


__all__ = ["ANSWER_TEXT_MAX", "AskError", "OpenAsk", "answer", "answered", "ask_key", "cannot_ask",
           "UNANSWERED_NOTE", "checked_content", "close", "declined_note", "open_ask"]
