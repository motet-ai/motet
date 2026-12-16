"""
Motet - Keep running offer: the card the agent shows when a job should go on while its person is away

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    The process tools' ``offer_keep_running`` action (``core.code_process``
    and ``core.skill_process``). A workspace pauses with its programs when
    the organization goes quiet; its person may keep it running instead.
    The agent never starts that: it asks, and this action puts the question
    in front of the person as a card in the thread ("This job pauses when
    you're away. Keep this workspace running?") with the choices 1 hour, 4
    hours, 8 hours and "Until it finishes", each held to the organization's
    cap, and one line on what it costs. The person's click keeps it running
    (``POST /api/v1/workspaces/conversations/{id}/keep-awake``, as them).

    The answer carries the card's fields under ``keep_awake_offer``; the
    agent loop finds them in the call's result (``find_offer``) and streams
    them as a ``keep_awake_offer`` frame, and the turn goes on. The model
    reads ``text``: that the person now sees the card, and that it cannot
    keep the workspace running itself.

    No card, the reason in words instead, when the organization does not
    let workspaces be kept running, when the workspace is kept running
    already, when no program runs in it, or when the chat's code runs in
    the person's own workspace (kept running from that workspace's chat
    only by the person, not from here).

Dependencies:
    - motet.core.distributed.seats.keep_awake: the organization's setting and cap, and the choices
    - motet.core.distributed.seats.registry: whether the workspace is kept running now (the platform's mark)
    - motet.core.distributed.seats.tenant: ``workspace_names``, the seat a workspace's key names
    - motet.core.execution.workspace_exec: ``run_process`` (``list``), the programs running in it now
    - motet.core.tools.name_hints: ``model_tool_name``, a tool named in the answer as the model's list shows it

Usage:
    from motet.core.tools.builtin.keep_running_offer import find_offer, offer

    answer = offer(target.workspace)         # {"keep_awake_offer": {...}, "text": ...} or {"text": ...}
    card = find_offer(tool_result)           # the loop: the card's fields in a call's result, or None

Notes:
    - The card names the workspace in the person's words ("The agent's own
      code", "Skill pdf"), never by its package.
    - A workspace with nothing running gets no card: a keep-awake ends as
      soon as no program runs, and the start would be refused.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

#: The key of the card's fields in the action's answer, and the frame the loop streams.
OFFER_KEY = "keep_awake_offer"

#: The card's question and its line on cost.
QUESTION = "This job pauses when you're away. Keep this workspace running?"
COST_NOTE = ("Only this workspace stays on while the rest of your organization sleeps; it counts toward your "
             "organization's seats like any running workspace.")


def _label(workspace: Any) -> str:
    """The workspace in the person's words."""
    return f"Skill {workspace.skill_name}" if workspace.skill_name else "The agent's own code"


def _utc(at: float) -> str:
    return time.strftime("%H:%M UTC", time.gmtime(at))


def _words(text: str) -> Dict[str, Any]:
    return {"offered": False, "text": text}


def _running(workspace: Any) -> List[str]:
    """The managed processes running in the workspace now, by name."""
    from motet.core.execution.workspace_exec import run_process

    answer = run_process(workspace, {"action": "list", "name": None})
    return [str(row.get("name")) for row in answer.get("processes") or []
            if isinstance(row, dict) and row.get("state") == "running" and row.get("name")]


def offer(workspace: Any) -> Dict[str, Any]:
    """The card that asks the person to keep ``workspace`` running, or the reason there is none, in words."""
    from motet.core.distributed.seats import keep_awake
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.tenant import workspace_names
    from motet.core.tenancy.tenant_domains import get_tenant_domain

    if getattr(workspace, "workspace_id", ""):
        return _words("This chat's code runs in the person's own workspace, which cannot be kept running from a "
                      "chat. Tell them the job pauses when the organization goes quiet and resumes when they are back.")
    tenant_id = workspace.tenant_id
    domain = get_tenant_domain(tenant_id)
    if not keep_awake.allowed(tenant_id, domain):
        from motet.core.tools.name_hints import model_tool_name

        return _words("This organization does not let workspaces be kept running (an admin can turn it on). Tell "
                      "the person the job pauses when the organization goes quiet and resumes when they are back; "
                      "for work that should run on a timetable, offer a schedule "
                      f"({model_tool_name('core.schedule_command')}).")
    seat_id = workspace_names(tenant_id=tenant_id, conversation_id=workspace.conversation_id,
                              bundle_id=workspace.bundle_id, skill_name=workspace.skill_name)["seat_id"]
    until = get_seat_registry().kept_awake_until([seat_id]).get(seat_id)
    if until:
        return _words(f"This workspace is already kept running, until {_utc(until)}. The person can stop it in the "
                      "chat's Workspace view; do not ask again.")
    running = _running(workspace)
    if not running:
        return _words("No program runs in this workspace, so there is nothing to keep running. Start the job with "
                      "action start first, then offer again if it should go on while the person is away.")
    cap = keep_awake.cap_seconds(tenant_id, domain)
    choices = {choice: cap if seconds is None else min(seconds, cap) for choice, seconds in keep_awake.CHOICES.items()}
    card = {"conversation_id": workspace.conversation_id, "bundle_id": workspace.bundle_id,
            "skill_name": workspace.skill_name, "workspace": _label(workspace), "running": running,
            "cap_seconds": cap, "choices": choices, "message": QUESTION, "cost_note": COST_NOTE}
    logger.info("keep_awake_offered", tenant_id=tenant_id, seat_id=seat_id, running=len(running), cap_s=cap)
    return {
        "offered": True, OFFER_KEY: card,
        "text": (f"The person now sees a card in the chat asking whether to keep this workspace running (1 hour, 4 "
                 f"hours, 8 hours or until it finishes, at most {keep_awake.hours_text(cap)}). Only their click keeps "
                 "it running; you cannot. Do not ask again this turn, and tell them they can also choose Keep running "
                 "in the chat's Workspace view."),
    }


def find_offer(result: Any) -> Optional[Dict[str, Any]]:
    """The card's fields in a tool call's result, wherever its envelope put them (top level, result, data, or a
    success envelope's result inside one), or None."""
    found: List[Any] = [result]
    for _ in range(2):
        found += [part.get(key) for part in list(found) if isinstance(part, dict) for key in ("result", "data")]
    for part in found:
        offer = part.get(OFFER_KEY) if isinstance(part, dict) else None
        if isinstance(offer, dict):
            return offer
    return None


__all__ = ["COST_NOTE", "OFFER_KEY", "QUESTION", "find_offer", "offer"]
