"""
Motet - Turn Phase Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The distributed commands that surround an agent turn, each a phase the turn
    passes through:

        prepare_context    assemble context via the provider pipeline
        finalize_turn      persist the canonical transcript, then enqueue the
                           turn's background memory work
        page_context       manage-app page context (``MANAGE_PAGE_READS``
                           maps a Manage route, ``activity/runs``, to the read
                           that describes it)

    These are separate distributed commands rather than inline steps so each can
    be routed, retried, observed, and called on its own — `resume_agent_turn`
    calls `finalize_turn` directly, for instance, without replaying a turn.

    Forced mode and the turn gate live in ``turn/gate.py``
    (``resolve_turn_mode``).

    The turn that drives them is `agent_turn` in this package's `agent_turn.py`.
    Implements unified task-level streaming: every command in a task
    writes to the same `task:{task_id}:response` stream.

Dependencies:
    - motet.core.commands: @motet.command, capabilities, payload models

Usage:
    from motet.core.orchestration.turn.phases import prepare_context
    from motet.core.commands.command_data_classes import PrepareContextData

    # Prepare context (decorator-based API)
    context_command = prepare_context(
        data=PrepareContextData(messages=[Message(role="user", content="Hello")]),
        task_id="task_123", conversation_id="conv_123",
    )
    context = await context_command.execute()

Notes:
    - Uses the composition helpers (`motet.maybe`, `motet.dispatch`).
    - This module owns the single `get_motet_context` binding for the turn
      package. `agent_turn.py` resolves the context *through* this module rather
      than importing it from the decorator directly, so patching
      `turn.phases.get_motet_context` in a test affects the whole turn path.
      That indirection is the reason it looks redundant; keep it.
    - The suspension gate is not here — it lives with the turn itself
      (`turn/outcome.py` classifies, `agent_turn.py` acts on the result).
"""


from typing import Any, Dict
import structlog

from motet import motet
from motet.core.commands.decorator import get_motet_context  # noqa: F401  (re-exported for turn.py/tests)
from motet.core.commands.command_data_classes import (
    FinalizeTurnData,
    PageContextData,
    PrepareContextData,
)
from motet.core.commands.open_to import OpenTo

logger = structlog.get_logger(__name__)


def _extract_analysis_metadata(analysis_data: Any) -> Dict[str, Any]:
    """Normalize conversation_analysis output into the declared result shape.

    Does not choose a turn mode. Routing uses ``turn_gate`` on the last
    user message.
    """
    from motet.core.orchestration.turn.hook_models import (
        analysis_as_dict,
        parse_analysis_result,
    )

    parsed = parse_analysis_result(analysis_data)
    return analysis_as_dict(parsed)


# ==================== DECORATOR-BASED COMMANDS (NEW) ====================

@motet.command(
    open_to=OpenTo.AUTHORS,
    description="Prepare model context for a turn: assemble messages, memories, artifacts, and provider-pipeline context before inference.",
    # Room for the earlier-turns summary's calls to the extraction model (at most two a turn).
    timeout_seconds=120,
)
def prepare_context(data: PrepareContextData) -> Dict[str, Any]:
    """
    Prepare context for turn execution through the ADR-0109 provider pipeline.

    The distributed command remains the execution and audit boundary. Ordered
    providers handle conversation history replay, memory recall, artifact
    content parts, and token budgeting before the command serializes the final
    prepared messages.
    
    Args:
        data: Context preparation configuration
        motet: Motet context for resource access
        
    Returns:
        Dict with prepared messages and context info
    """
    motet = get_motet_context()
    
    # Import logger for structured logging
    import structlog
    logger = structlog.get_logger(__name__)

    # Issue #139: authorize before replaying conversation history into the prompt.
    # Binds like agent_turn (which normally claims first) so a standalone call on
    # a fresh id is not a false denial; a foreign-owned id is rejected either way.
    from motet.core.conversations.ownership import authorize_motet_conversation_access

    authorize_motet_conversation_access(motet, bind_if_unclaimed=True)

    from motet.core.orchestration.context import run_context_pipeline

    state = run_context_pipeline(data=data, motet=motet, logger=logger)
    logger.info(
        "prepare_context_timings",
        **state.timings,
        conversation_id=motet.conversation_id,
        message_count=len(state.messages),
        history_messages=state.context_info.get("conversation_history_retrieved", 0),
    )

    return {
        "prepared_messages": [
            msg.__dict__ if hasattr(msg, "__dict__") else msg
            for msg in state.messages
        ],
        "context_info": state.context_info,
    }




@motet.command(
    open_to=OpenTo.AUTHORS,
    description="Finalize a completed turn: persist conversation transcript, update memory, and close turn bookkeeping.",
    timeout_seconds=30,
)
def finalize_turn(data: FinalizeTurnData) -> Dict[str, Any]:
    """
    Finalize turn execution (conversation storage, memory updates).
    
    Stores the canonical conversation_transcript (impl-070) for this turn so
    prepare_context and conversation_get can replay history. Records
    ``agent_id`` on the final assistant message and transcript memory metadata
    when resolvable (ADR-0083). The transcript row (the user's message and the
    reply) is written inline on this worker, with ``core.memory_store``'s
    checks and no command round trip. With ``update_memory`` ``after_turn``
    then dispatches one ``core.memory_after_turn`` (no store round trip;
    ``motet.dispatch`` routes and enqueues it here, no wait), which indexes the turn's exchange
    for conversation search, dispatches background fact extraction and
    schedules the conversation's summary, under the organization's memory
    policy.
    
    Args:
        data: Turn finalization configuration
        motet: Motet context for resource access
        
    Returns:
        Dict with storage results; nothing is stored for a turn sent without
        a conversation_id
    """

    motet = get_motet_context()

    # Also holds a "conversation_error" string on failure.
    results: Dict[str, Any] = {
        "conversation_stored": False,
        "items_stored": 0,
        "canonical_transcript_stored": False,
    }

    # Issue #139: authorize before writing transcript rows into a conversation.
    from motet.core.conversations.ownership import authorize_motet_conversation_access

    authorize_motet_conversation_access(motet, bind_if_unclaimed=True)
    
    # A turn sent without a conversation_id belongs to none: there is no history to keep it in.
    if not motet.conversation_id:
        logger.debug("finalize_turn_no_conversation", task_id=motet.task_id)
        return results

    # Store conversation (canonical transcript only)
    if data.store_conversation and hasattr(motet.memory, "store"):
        try:
            from motet.core.conversations.transcript_storage import store_turn_transcript

            store_result = store_turn_transcript(
                motet,
                data.messages,
                data.assistant_response,
                agent_id=data.agent_id,
                root_turn=data.root_turn,
                root_agent_id=data.root_agent_id,
                transcript_sequence=data.transcript_sequence,
                pending_action_carry=data.pending_action_carry,
                assistant_metadata=data.assistant_metadata,
                thinking_text=data.thinking_text,
                thinking_ms=data.thinking_ms,
                model_calls=data.model_calls,
                tool_summaries=data.tool_summaries,
                media=data.media,
                cost_usd=data.cost_usd,
                history_sent=data.history_sent,
                spawn_children=data.spawn_children,
                # A turn that called no tool has no tool invocation to attach: skip reading the conversation for them.
                include_tool_invocations=bool(data.tool_summaries),
            )
            results.update(store_result)
            if store_result.get("canonical_transcript_error"):
                motet.add_warning(f"The turn's transcript was not stored: {store_result['canonical_transcript_error']}")
        except Exception as e:
            logger.error("finalize_turn_transcript_store_failed", conversation_id=motet.conversation_id,
                         task_id=motet.task_id, error=str(e), error_type=type(e).__name__, exc_info=True)
            results["conversation_error"] = str(e)
            motet.add_warning(f"The turn's transcript was not stored: {e}")
    
    # Background memory: one core.memory_after_turn is dispatched, never awaited.
    if data.update_memory and data.store_conversation:
        from motet.core.commands.builtin.memory_extraction import after_turn

        results["memory_background"] = after_turn(
            motet, messages=list(data.messages or []), agent_id=data.agent_id, root_turn=data.root_turn,
            tool_summaries=data.tool_summaries, assistant_response=data.assistant_response,
        )

    return results


#: Manage's route (without its leading slash) to the ``motet_admin.*`` read
#: that describes it, grouped as Manage's navigation groups them. The panel is
#: shown to platform operators only; a page with no read here sends its raw
#: page state.
MANAGE_PAGE_READS: Dict[str, str] = {
    # Infrastructure (operator)
    "infrastructure/seats": "motet_admin.get_worker_summary",
    "infrastructure/hosts": "motet_admin.get_worker_summary",
    "infrastructure/snapshots": "motet_admin.get_worker_summary",
    "infrastructure/workspaces": "motet_admin.get_worker_summary",
    # Activity
    "activity/runs": "motet_admin.get_task_history",
    "task-flow": "motet_admin.get_task_history",
    "activity/audit": "motet_admin.get_task_history",
    # Automations
    "automations/schedules": "motet_admin.get_schedule_summary",
    # Tools and skills
    "tools/bundles": "motet_admin.get_deploy_summary",
    "tools/mcp-servers": "motet_admin.get_mcp_status",
    # Data
    "data/conversations": "motet_admin.get_conversation_summary",
    # Credentials
    "credentials": "motet_admin.get_vault_summary",
    # Cost
    "cost": "motet_admin.get_cost_summary",
    "cost/compute": "motet_admin.get_cost_summary",
    "cost/calls": "motet_admin.get_cost_summary",
    "cost/budgets": "motet_admin.get_cost_summary",
}


@motet.command(
    open_to=OpenTo.AUTHORS,
    description="Resolve manage-app page context into a compact system message for UI-aware agent turns.",
    timeout_seconds=30,
)
def page_context(data: PageContextData) -> Dict[str, Any]:
    """
    Resolve manage-app page context into a compact system message.

    Maps `current_page` (a Manage route) to a read-only `motet_admin.*` tool
    through `MANAGE_PAGE_READS` and returns additive
    context-injection payload (`system_messages`, optional `context_patch`).
    """
    import json

    motet = get_motet_context()
    context = dict(data.context or {})
    page_ctx = context.get("page_context") or {}
    if not isinstance(page_ctx, dict):
        page_ctx = {"raw": str(page_ctx)}

    current_page = str(page_ctx.get("current_page") or "unknown").strip().strip("/").lower()

    tool_name = MANAGE_PAGE_READS.get(current_page)
    if not tool_name:
        payload = json.dumps(page_ctx, ensure_ascii=True, default=str)
        return {
            "system_messages": [f"Current page context:\n{payload}"],
            "context_patch": {"page_context_source": "raw"},
        }

    result = motet.tools.execute(
        tool_name,
        {},
        role=getattr(motet, "role", None),
    )
    if not isinstance(result, dict) or result.get("status") != "success":
        error_text = result.get("error", "unavailable") if isinstance(result, dict) else "unavailable"
        return {
            "system_messages": [f"Current page context ({current_page}): unavailable ({error_text})"],
            "context_patch": {"page_context_source": tool_name, "page_context_error": str(error_text)},
        }

    rendered = json.dumps(result.get("result"), ensure_ascii=True, default=str)
    if len(rendered) > 4096:
        rendered = rendered[:4080] + "... (truncated)"
    return {
        "system_messages": [f"Current page context ({current_page}) from {tool_name}:\n{rendered}"],
        "context_patch": {"page_context_source": tool_name},
    }




__all__ = [
    # Decorator-based functions (ADR-0030)
    "prepare_context",
    "finalize_turn",
    "page_context",
    "MANAGE_PAGE_READS",
    # Data classes
    "PrepareContextData",
    "FinalizeTurnData",
    "PageContextData",
]

# Decorator-based commands auto-register themselves via @motet.command
