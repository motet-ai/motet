"""
Motet - Commands: the next message's turn, started by the platform for a tenant's seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    A message that arrived while a turn was ending, or that the person
    queued, runs as a turn of its own. The turn that releases the
    conversation hands its marker to that turn, but a seat cannot sign the
    user grant a new root command carries. So the seat asks the platform
    worker: ``core.conversation_turn_start`` reads the message the marker
    was handed over with, checks that its sender may still use the
    organization and is inside their spend limits, reads the roles they hold
    now from the identity provider, signs a grant and starts
    ``core.agent_turn``.

    The turn's stream opens with a ``steer_taken`` frame that holds the
    message, so a client that follows the turn shows what it answers.

    A turn that may not start gives its message back to the front of the
    conversation's queue, held for the person, with the reason.

Dependencies:
    - motet.core.conversations.inbox: the message, and where it goes back to
    - motet.core.orchestration.scheduling.owner_roles: the sender's current roles
    - motet.core.security.user_grant_dispatch: the turn's grant
    - motet.core.cost.budget_enforcer: the spend limits

Usage:
    ask_platform(conversation_turn_start, StartConversationTurnData(conversation_id="conv-1", loop_id=loop,
                                                                    turn_task_id=task), tenant_id="acme", ...)

Notes:
    - The command is in ``PLATFORM_COMMANDS`` and the routing filter's
      ``SEAT_REQUEST_COMMANDS``. A seat may only start a turn for the
      person its own command runs as.
    - The turn's command id is the loop id the marker already names, so the
      turn finds the conversation its own.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import structlog
from pydantic import Field

from motet import motet
from motet.core.commands.base_command_data import BaseCommandData

logger = structlog.get_logger(__name__)

#: What a message's stored settings may put on the turn's metadata; roles are read, never stored.
_STAMPS = ("surface_id", "memory_agent_scope_mode", "memory_tools_starting", "mentions")


class StartConversationTurnData(BaseCommandData):
    """The turn a released conversation was handed to."""

    conversation_id: str = Field(..., min_length=1, description="The conversation",
                                 json_schema_extra={"example": "c0ffee00-1111-2222-3333-444455556666"})
    loop_id: str = Field(..., min_length=1, description="The loop that holds the conversation's marker",
                         json_schema_extra={"example": "7b0c1f0e-1111-2222-3333-444455556666"})
    turn_task_id: str = Field(..., min_length=1, description="The task the turn runs as",
                              json_schema_extra={"example": "0a4d7c52-1111-2222-3333-444455556666"})


class TurnRefused(PermissionError):
    """The message's sender may not run a turn now."""


def _message_turn(tenant_id: str, conversation_id: str, loop_id: str, task_id: str, message: Dict[str, Any]) -> Any:
    """The root ``core.agent_turn`` command for ``message``, with its sender's current roles and a grant."""
    from motet.core.commands.command_data_classes import AgentTurnData
    from motet.core.cost.budget_enforcer import EnforcementAction, budget_refusal_message, get_budget_enforcer
    from motet.core.orchestration.scheduling.owner_roles import NotAMember, owner_roles
    from motet.core.orchestration.turn import agent_turn, asks
    from motet.core.security.user_grant_check import replace_roles
    from motet.core.security.user_grant_dispatch import grant_expected, mint_for, user_grant_mode
    from motet.core.types import Message

    principal_id, settings = str(message["principal_id"]), dict(message.get("turn") or {})
    spend = get_budget_enforcer().check_budget(tenant_id, principal_id=principal_id)
    if spend.action is EnforcementAction.BLOCK:
        raise TurnRefused(budget_refusal_message(str(spend.limit_type), float(spend.limit_usd or 0)))
    try:
        roles = owner_roles(tenant_id, principal_id)
    except NotAMember as exc:
        raise TurnRefused(str(exc)) from exc
    stamps = dict(settings.get("stamps") or {})
    text = str(message.get("text") or "")
    named = message.get("mentions") or []
    if named:
        # The words as they stand now (the person may have edited them while they waited).
        stamps["mentions"] = [{"conversation_id": m["conversation_id"], "text": text} for m in named]
        text = asks.with_mention_note(text, [{"id": m["conversation_id"], "title": m.get("title")} for m in named])
    command = agent_turn(
        data=AgentTurnData(
            agent_id=message.get("agent_id") or None,
            messages=[Message(role="user", content=text,
                              attachments=message.get("attachments") or None)],
            context=settings.get("context"), overrides=settings.get("overrides"),
            output_contract=settings.get("output_contract"),
        ),
        command_id=loop_id, task_id=task_id, conversation_id=conversation_id, tenant_id=tenant_id,
        principal_id=principal_id, project_id=str(message.get("project_id") or "") or "default", cancel_scopes=[],
        metadata={key: stamps[key] for key in _STAMPS if stamps.get(key) is not None},
    )
    context = command.distributed_context
    # A turn of its own: neither the command that released the conversation nor its grant is above it.
    context.parent_command_id = None
    context.user_grant = None
    replace_roles(command, roles)
    if not mint_for(command) and grant_expected(tenant_id, principal_id) and user_grant_mode(tenant_id) == "enforce":
        raise TurnRefused(f"{principal_id} may not run a turn in {tenant_id} now")
    return command


def _show_message(command: Any, message: Dict[str, Any]) -> None:
    """Open the turn's stream with the message it answers: no client sent it with the request that reads the stream."""
    from motet.core.distributed.task_stream import write_stream_event
    from motet.core.orchestration.turn.turn_inbox import message_frame

    context = command.distributed_context
    try:
        write_stream_event("steer_taken", {"conversation_id": context.conversation_id,
                                           "messages": [message_frame(message)]}, tenant_id=context.tenant_id,
                           project_id=context.project_id, task_id=context.task_id, command_id=command.command_id,
                           agent_id=str(message.get("agent_id") or ""))
    except Exception as exc:
        # The turn runs all the same; a client that follows it reads the message in the history.
        logger.warning("conversation_turn_message_not_shown", task_id=context.task_id,
                       message_id=message["message_id"], error=str(exc), error_type=type(exc).__name__)


def start_conversation_turn(box: Any, loop_id: str, task_id: str, *, principal_id: Optional[str] = None) -> bool:
    """Start the turn ``box``'s marker was handed to; False when it may not run (its message is back in the queue).

    ``principal_id`` is the person the asking seat's command runs as: a message of anyone else is refused.
    """
    from motet.core.distributed.task_control import register_live_task
    from motet.core.workers.command_invoker import new_global_invoker

    message = box.start_message(loop_id)
    if message is None:
        return False
    if principal_id is not None and str(message["principal_id"]) != principal_id:
        raise PermissionError("A seat starts a conversation's next turn only for the person its command runs as")
    try:
        command = _message_turn(box.tenant_id, box.conversation_id, loop_id, task_id, message)
    except TurnRefused as exc:
        logger.warning("conversation_turn_refused", tenant_id=box.tenant_id, conversation_id=box.conversation_id,
                       message_id=message["message_id"], reason=str(exc))
        box.give_back(loop_id, "refused")
        return False
    context = command.distributed_context
    _show_message(command, message)
    register_live_task(task_id, tenant_id=context.tenant_id, project_id=context.project_id,
                       principal_id=context.principal_id, conversation_id=context.conversation_id,
                       command_type=str(command.get_command_type()), root_command_id=command.command_id,
                       status="starting")
    new_global_invoker.initialize()
    new_global_invoker.start(command)
    logger.info("conversation_turn_started", tenant_id=box.tenant_id, conversation_id=box.conversation_id,
                task_id=task_id, message_id=message["message_id"])
    return True


@motet.command(
    description=("Start the turn of a message that waited in the caller's conversation, once the turn before it has "
                 "ended. Runs on the platform worker for the asking seat's tenant."),
    timeout_seconds=30,
)
def conversation_turn_start(data: StartConversationTurnData, motet: Any = None) -> Dict[str, Any]:
    """``started``: False when the person may not run a turn now; their message waits in the queue."""
    from motet.core.conversations.inbox import ConversationInbox
    from motet.core.tenancy.caller import require_platform_or_seat_of

    tenant_id = str(getattr(motet, "tenant_id", None) or "")
    require_platform_or_seat_of(motet, "core.conversation_turn_start", tenant_id)
    started = start_conversation_turn(ConversationInbox(tenant_id, data.conversation_id), data.loop_id,
                                      data.turn_task_id, principal_id=str(getattr(motet, "principal_id", None) or ""))
    return {"started": started}


__all__ = ["StartConversationTurnData", "TurnRefused", "conversation_turn_start", "start_conversation_turn"]
