"""
Motet - A parent turn waiting on its sub-agents' approvals

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    When a sub-agent (``core.spawn_agents``) calls a tool that needs
    approval, its own turn suspends on an approval checkpoint, and the
    fan-in suspends the parent turn on a checkpoint of its own that waits
    for it (``spawn_wait_id``). The other sub-agents run to the end first;
    their results are kept, sealed, in the wait record
    (``{tenant}:spawn_wait:{wait_id}``).

    An approver's decision resumes the sub-agent (``core.resume_subagent``).
    When it finishes, its result is kept, sealed, under its conversation
    (``{tenant}:spawn_wait:child:{child conversation}``), and it is marked
    done on the wait's state (``{tenant}:spawn_wait:{wait_id}:state``). The
    last waiting sub-agent to be marked resumes the parent turn
    (``core.resume_agent_turn``), which rebuilds the fan-in from every
    sub-agent's result and continues.

    Either side may finish first: a sub-agent decided while its siblings
    still run finishes before the parent has suspended. Each side writes
    its own record before looking for the other's (the parent links its
    waiting sub-agents, then looks for their results; a sub-agent writes its
    result, then looks for the link). A mark is set at most once
    (``HSETNX``, in one transaction with its change-log entry, so a
    restored wait holds every mark that was set); the count of marks is
    read from the marks themselves, and the resume is claimed by one more
    ``HSETNX``, so exactly one of them resumes the parent.

Dependencies:
    - motet.core.privacy.sealed_record: sub-agent results are content, sealed under the tenant's key
    - motet.core.orchestration.turn.runtime: resume_turn for the sub-agent
    - motet.core.distributed.redis_manager: the tenant's working set
    - motet.core.records.change_log: each record's change, beside the turn checkpoints (family ``turn``)

Usage:
    from motet.core.orchestration.turn.subagent_wait import record_child_result

    record_child_result(motet, child_conversation_id, loop_result)   # in core.resume_subagent

Notes:
    - The records live as long as an approval's checkpoint (26 hours), and
      are change-logged with that expiry, so a rebuilt Valkey still holds
      the wait a rebuilt parent checkpoint points at.
    - A sub-agent that needs a second approval suspends again in its own
      conversation; the parent keeps waiting on that conversation.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

import structlog
from pydantic import Field

from motet import motet
from motet.core.commands.base_command_data import BaseCommandData
from motet.core.distributed.tenant_keys import tenant_key
from motet.core.utils.redis_decode import redis_text
from motet.core.workers.observers import EventPriority

logger = structlog.get_logger(__name__)

TTL_SECONDS = 26 * 3600
FAMILY = "spawn_wait"
# The waits are change-logged beside the turn checkpoints they belong to.
CHANGE_FAMILY = "turn"


def _wait_logical(wait_id: str) -> str:
    return f"{FAMILY}:{wait_id}"


def _state_logical(wait_id: str) -> str:
    return f"{FAMILY}:{wait_id}:state"


def _child_logical(child_cid: str) -> str:
    return f"{FAMILY}:child:{child_cid}"


def _link_logical(child_cid: str) -> str:
    return f"{FAMILY}:parent_of:{child_cid}"


def wait_key(tenant_id: str, wait_id: str) -> str:
    return tenant_key(tenant_id, _wait_logical(wait_id))


def state_key(tenant_id: str, wait_id: str) -> str:
    return tenant_key(tenant_id, _state_logical(wait_id))


def child_key(tenant_id: str, child_cid: str) -> str:
    return tenant_key(tenant_id, _child_logical(child_cid))


def link_key(tenant_id: str, child_cid: str) -> str:
    return tenant_key(tenant_id, _link_logical(child_cid))


def _put_string(tenant_id: str, logical: str, value: str) -> None:
    """Write one of the wait's strings with its change, for the wait's life."""
    from motet.core.records import change_log

    pipe = _redis().pipeline()
    pipe.set(tenant_key(tenant_id, logical), value, ex=TTL_SECONDS)
    change_log.put_string(pipe, tenant_id, logical, value, family=CHANGE_FAMILY, expires_at=time.time() + TTL_SECONDS)
    pipe.execute()


def _set_once(client: Any, tenant_id: str, wait_id: str, field: str) -> bool:
    """``HSETNX`` one field of the wait's state hash and log it, in one transaction; True when this call set it.

    The change-log row carries the hash's own expiry (set when the sub-agents were linked), so a
    restore never outlives the wait.
    """
    from motet.core.records import change_log

    key = state_key(tenant_id, wait_id)
    remaining_ms = int(client.pttl(key) or -1)
    expires_at = time.time() + (remaining_ms / 1000.0 if remaining_ms > 0 else TTL_SECONDS)
    pipe = client.pipeline()
    pipe.hsetnx(key, field, "1")
    change_log.put_field(pipe, tenant_id, _state_logical(wait_id), field, "1", family=CHANGE_FAMILY,
                         expires_at=expires_at)
    return bool(pipe.execute()[0])


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client(FAMILY)


def _identity(motet: Any) -> Dict[str, str]:
    return {"tenant_id": str(getattr(motet, "tenant_id", "") or ""),
            "project_id": str(getattr(motet, "project_id", "") or "default"),
            "principal_id": str(getattr(motet, "principal_id", "") or "")}


def _seal(key: str, content: Dict[str, Any], ident: Dict[str, str]) -> str:
    from motet.core.privacy.sealed_record import SealedRecord

    stored = SealedRecord(public={}, content=content).seal(key=key, **ident)
    return json.dumps(stored["sealed"], separators=(",", ":"))


def _open(raw: Any, key: str, ident: Dict[str, str]) -> Optional[Dict[str, Any]]:
    from motet.core.privacy.sealed_record import open_content

    if raw is None:
        return None
    return open_content(json.loads(redis_text(raw)), key=key, **ident)


def _compact(raw: Any) -> Any:
    """A sub-agent's loop result without its message history (the fan-in reads its answer and its tools)."""
    if not isinstance(raw, dict):
        return raw
    return {k: v for k, v in raw.items() if k not in ("conversation_history", "messages")}


def waiting_child(raw: Any) -> Optional[Dict[str, Any]]:
    """The approval a sub-agent's result waits on, or None when it finished (or failed)."""
    if isinstance(raw, dict) and raw.get("suspended") and isinstance(raw.get("approval"), dict):
        return dict(raw["approval"])
    return None


def store_wait(motet: Any, *, state: Dict[str, Any]) -> str:
    """Seal what the fan-in has so far (tasks, finished results, which sub-agents wait); the wait's id."""
    ident = _identity(motet)
    wait_id = str(uuid.uuid4())
    key = wait_key(ident["tenant_id"], wait_id)
    finished = dict(state)
    finished["results"] = [_compact(r) for r in state.get("results") or []]
    _put_string(ident["tenant_id"], _wait_logical(wait_id), _seal(key, finished, ident))
    return wait_id


def load_wait(motet: Any, wait_id: str) -> Dict[str, Any]:
    """The wait's sealed state; raises when it is gone (expired) or does not open."""
    ident = _identity(motet)
    key = wait_key(ident["tenant_id"], wait_id)
    opened = _open(_redis().get(key), key, ident)
    if opened is None:
        raise ValueError(f"the sub-agent wait {wait_id} is gone (expired)")
    return opened


def _mark(tenant_id: str, wait_id: str, child_cid: str) -> bool:
    """Mark one sub-agent done; True for the one mark that completes the wait (and claims its resume)."""
    client = _redis()
    if not _set_once(client, tenant_id, wait_id, f"done:{child_cid}"):
        return False
    state = client.hgetall(state_key(tenant_id, wait_id)) or {}
    total = int(redis_text(state.get("total") or state.get(b"total") or 0) or 0)
    done = sum(1 for name in state if redis_text(name).startswith("done:"))
    if not (total and done >= total):
        return False
    return _set_once(client, tenant_id, wait_id, "resumed")


def link_children(motet: Any, *, wait_id: str, parent_checkpoint_id: str, child_cids: Sequence[str]) -> bool:
    """Link the waiting sub-agents to the parent's checkpoint; True when they had all finished already.

    The link is written before any result is looked for, so a sub-agent
    finishing now sees it (and marks itself) or left its result for us.
    """
    ident = _identity(motet)
    tenant_id = ident["tenant_id"]
    client = _redis()
    link = json.dumps({"wait_id": wait_id, "parent_checkpoint_id": parent_checkpoint_id,
                       "conversation_id": str(getattr(motet, "conversation_id", "") or ""), **ident})
    from motet.core.records import change_log

    expires_at = time.time() + TTL_SECONDS
    pipe = client.pipeline()
    pipe.hset(state_key(tenant_id, wait_id), mapping={"total": str(len(child_cids))})
    pipe.expire(state_key(tenant_id, wait_id), TTL_SECONDS)
    change_log.put_field(pipe, tenant_id, _state_logical(wait_id), "total", str(len(child_cids)),
                         family=CHANGE_FAMILY, expires_at=expires_at)
    for cid in child_cids:
        pipe.set(link_key(tenant_id, cid), link, ex=TTL_SECONDS)
        change_log.put_string(pipe, tenant_id, _link_logical(cid), link, family=CHANGE_FAMILY, expires_at=expires_at)
    pipe.execute()
    complete = False
    for cid in child_cids:
        if client.exists(child_key(tenant_id, cid)) and _mark(tenant_id, wait_id, cid):
            complete = True
    return complete


def record_child_result(motet: Any, child_cid: str, raw: Any) -> Optional[Dict[str, Any]]:
    """Keep a resumed sub-agent's result; the parent's link when this result completes the wait, else None."""
    ident = _identity(motet)
    tenant_id = ident["tenant_id"]
    client = _redis()
    key = child_key(tenant_id, child_cid)
    _put_string(tenant_id, _child_logical(child_cid), _seal(key, {"result": _compact(raw)}, ident))
    linked = client.get(link_key(tenant_id, child_cid))
    if linked is None:
        return None  # the parent has not suspended yet; it finds this result when it does
    link = json.loads(redis_text(linked))
    return link if _mark(tenant_id, str(link["wait_id"]), child_cid) else None


def child_results(motet: Any, child_cids: Sequence[str]) -> Dict[str, Any]:
    """The kept results of finished sub-agents, by conversation."""
    ident = _identity(motet)
    out: Dict[str, Any] = {}
    for cid in child_cids:
        key = child_key(ident["tenant_id"], cid)
        opened = _open(_redis().get(key), key, ident)
        if opened is not None:
            out[cid] = opened.get("result")
    return out


def resume_parent(link: Dict[str, Any]) -> str:
    """Start the parent turn's resume as its person (a new task); the task id."""
    from motet.core.distributed.task_control import register_live_task
    from motet.core.orchestration.turn.resume_agent_turn import ResumeAgentTurnData, resume_agent_turn
    from motet.core.workers.command_invoker import new_global_invoker

    task_id = str(uuid.uuid4())
    # A root command of its own, though built inside the sub-agent's resume: the parent turn is not
    # that command's child (it stores the person's message and has its own cancel scope).
    command = resume_agent_turn(
        task_id=task_id, conversation_id=link.get("conversation_id") or None, tenant_id=link["tenant_id"],
        principal_id=link["principal_id"], project_id=link.get("project_id") or "default",
        cancel_scopes=[], data=ResumeAgentTurnData(checkpoint_id=link["parent_checkpoint_id"]),
    )
    ctx = command.distributed_context
    ctx.parent_command_id = None  # the constructor fills a None from the running command
    register_live_task(task_id, tenant_id=link["tenant_id"], project_id=ctx.project_id, principal_id=ctx.principal_id,
                       conversation_id=ctx.conversation_id, command_type=str(command.get_command_type()),
                       root_command_id=command.command_id, status="starting")
    new_global_invoker.start(command)
    logger.info("subagent_wait_parent_resumed", tenant_id=link["tenant_id"], wait_id=link.get("wait_id"),
                parent_checkpoint_id=link["parent_checkpoint_id"], task_id=task_id)
    return task_id


class ResumeSubagentData(BaseCommandData):
    """Resume a sub-agent's turn after an approver's decision."""

    checkpoint_id: str = Field(..., description="The sub-agent's approval checkpoint")
    observations: List[Dict[str, Any]] = Field(default_factory=list,
                                               description="Refusals for the rejected calls, by tool_call_id")
    approval_id: Optional[str] = Field(None, description="The request the decision answered")
    parameter_overrides: Dict[str, Dict[str, Any]] = Field(default_factory=dict,
                                                           description="An approver's edited arguments, by tool_call_id")


@motet.command(
    description="Resume a sub-agent's turn after an approval decision; when the last waiting sub-agent finishes, resume its parent turn.",
    timeout_seconds=600,
    priority=EventPriority.HIGH,
    streaming_enabled=True,
)
def resume_subagent(data: ResumeSubagentData) -> Dict[str, Any]:
    """Re-enter the sub-agent's loop; keep its result for the parent, and resume the parent when it is the last."""
    from motet.core.commands.decorator import get_motet_context
    from motet.core.orchestration.turn.runtime import ResumeTurnData, resume_turn
    from motet.core.orchestration.turn.runtime.result import TurnResultKind, coerce_turn_result

    ctx = get_motet_context()
    result = coerce_turn_result(resume_turn(ResumeTurnData(
        checkpoint_id=data.checkpoint_id, observations=list(data.observations or []), approval_id=data.approval_id,
        parameter_overrides=dict(data.parameter_overrides or {}), orchestrated=True,
    )))
    payload = result.payload if isinstance(result.payload, dict) else {"final_response": str(result.payload or "")}
    if result.kind is TurnResultKind.SUSPENDED:
        logger.info("subagent_waiting_again", checkpoint_id=data.checkpoint_id)
        return {"suspended": True, "checkpoint_id": payload.get("checkpoint_id")}
    child_cid = str(getattr(ctx, "conversation_id", "") or "")
    link = record_child_result(ctx, child_cid, payload)
    resumed_task = resume_parent(link) if link is not None else None
    return {"suspended": False, "child_conversation_id": child_cid, "parent_resumed": bool(resumed_task),
            "parent_task_id": resumed_task}


__all__ = [
    "ResumeSubagentData", "child_results", "link_children", "load_wait", "record_child_result", "resume_parent",
    "resume_subagent", "store_wait", "waiting_child",
]
