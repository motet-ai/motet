"""
Motet - Tool Execution Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    Comprehensive tool command system for the Motet distributed framework.
    Provides unified distributed commands for tool operations:
    - tool_execution(): Execute any tool (built-in, MCP, memory, custom)
    - tool_list(): List all available tools from worker registry
    - tool_discovery: Embedding-only tool candidate discovery

    Includes MCP credential retrieval and error handling.

    Uses the decorator-based command pattern with tool_execution, tool_list,
    and tool_discovery decorated functions.

    Oversized tool arguments are offloaded to ArtifactKind.TOOL_ARGUMENTS
    so transcript replay can restore unmodified JSON for provider tool-call round-trips.

    A large result, a tool's error result included, is stored whole as a
    tool artifact marked ``stored_as: tool_result``. One whose JSON is
    longer than ``tool_result_inline_max_chars`` then crosses the queue as a
    view: the head and tail of its text, with the view's record (lengths and
    the artifact's id, which ``core.artifact_read`` pages from) beside the
    result under ``result_view``, never inside the tool's payload. A result
    whose store was tried and failed crosses whole when it is within the
    store's size limit.

    An agent's own call (one with a ``tool_call_id``) of an MCP tool that
    acts with a person's app sign-in carries ``reach_note`` beside the
    result: where that sign-in reaches (``motet.core.tools.sign_in_reach``).

Dependencies:
    - uuid: Unique identifier generation
    - json: Data serialization and tool parameters
    - typing: Type hints and annotations
    - Distributed command system (decorator pattern)
    - ToolDiscoveryService (embedding search via FunctionDiscoveryVectorStore)
    - MotetContext for resource access

Usage:
    # Decorator pattern
    from motet.core.commands.builtin.tool import (
        tool_execution, tool_list, tool_discovery,
        ToolExecutionData, ToolListData, ToolDiscoveryData
    )
    
    # Execute tool via motet.do() (within another decorated command) - automatic unwrapping
    data = ToolExecutionData(tool_name="web_search", parameters={"query": "AI"})
    result = motet.do(tool_execution, data=data)
    
    # List tools via motet.do() - automatic unwrapping
    list_data = ToolListData()
    tools = motet.do(tool_list, data=list_data)
    
    # Discover tools via motet.do() - automatic unwrapping
    discovery_data = ToolDiscoveryData(content="search weather", max_tools=3)
    candidates = motet.do(tool_discovery, data=discovery_data)
    
    # Execute via global invoker (outside decorated commands)
    from motet.core.workers import global_invoker
    command = tool_execution(task_id="task123", conversation_id="conv456", data=data)
    result = await asyncio.to_thread(global_invoker.execute_command, command)
    
    # Create command and run via invoker
    command = tool_execution(data=ToolExecutionData(tool_name="web_search", parameters={"query": "AI"}), task_id="...", conversation_id="...")
    result = await asyncio.to_thread(global_invoker.execute_command, command)

Notes:
    - Supports execution of built-in tools (web_search, http_get, file_read, etc.)
    - Includes MCP tool execution (mcp.server_id.tool_name format)
    - Supports memory tools (memory_store, memory_recall, memory_forget)
    - Includes MCP credential retrieval from vault
    - An MCP call to a server that acts as each caller (``auth.from: person``,
      or an ``oauth2`` server's sign-in) uses the caller's lockbox entry. When
      the lockbox says this server cannot use it now, the call is answered
      with ``auth_required`` and the state (``needs_connection``,
      ``needs_consent``, ``needs_reconnect``, ``not_a_person``), the chat's
      card for Connect, Allow or Reconnect. The state is asked of the lockbox
      (``Lockbox.state``; a seat asks the API), which answers nothing secret,
      so no token reaches the worker. A reply that says the credential is dead
      marks the entry as needing reconnect and is answered the same way; a
      reply about a missing permission stands as the tool's answer for a token
      entry. An instance that is not started for the caller's entry is
      answered with the state too. The server's ``auth`` is read for the call's
      tenant, from its installed servers, which the seats running agent turns
      can read. A row that does not decrypt answers ``needs_reconnect`` (the
      new entry replaces it); a vault that cannot be read raises
      ``VaultUnavailable``, so an outage never sends the user to sign in.
    - An MCP tool the organization's review of its server does not offer
      (not reviewed and turned on, or turned off) is answered as a tool
      error before any of that: the caller's entry is not asked about, no
      credential is read and no seat is started
      (``stream_link_client.review_refusal``, ``gallery.not_offered_answer``)
    - Includes tool result formatting and observation
    - Supports error handling and retries
    - A tool missing from the registry because this worker failed to load its bundle
      raises ``BundleLoadFailedError`` with the load's reason, not "not found in registry"
    - Routes by its tool's component (motet.core.workers.components)
    - Uses pool-agnostic concurrency primitives for worker-pool compatibility
    - Per-execution conversation/task/schedule fields stay on MotetContext;
      tool_execution does not write them onto the process MotetStack
    - In-band MCP image parts and screenshot fields are offloaded to a tool
      artifact before the JSON observation is stored or clipped
    - presentation.drop_arguments is stripped before the tool runs (schema export hides the same names from the model)
    - Before the tool runs, the organization's tool policy and machine
      checks read the call (a denied call, one lacking its approval, or one
      a check under block stops is refused); an untrusted tool's result is
      checked for instructions aimed at the agent and, under block, replaced
      by a note saying it was withheld (``motet.core.oversight``)
    - Client stream frames: ``tool_execution_started`` (with ``label``, the
      tool's ``presentation.activity``, when it has one, and ``workflow_id`` /
      ``workflow_step_id`` when the call is a workflow step's own, and
      ``background`` when the agent does not wait for it), then
      ``tool_execution_completed`` (status ``success``, ``auth_required``, or
      ``error`` for an error result such as MCP ``isError``) or
      ``tool_execution_failed`` when the tool raised. A failure frame carries
      ``code``, a fixed ``error`` message, ``retryable`` and ``error_ref``
      (this command's id), never the error text; the text stays in the log,
      the ToolInvocation record and the agent's observation.
    - The call's outcome is decided once, right after the tool runs:
      ``success``, ``auth_required``, or ``error`` (the tool raised, or
      returned an error result: MCP ``isError`` or ``status: "error"``) with
      the code ``tool_failure`` gives. The ToolInvocation status, the stream
      frame and the agent loop's tool result entry all take it from there.
      It is returned under ``tool_outcome``; when the tool raised, the
      exception carries it into the error envelope's details.
    - ``tool_result_payload`` is the tool's own output from a response;
      ``core.tool_call`` and hosted bundle tool proxies return it.
    - A call runs as a principal in a tenant's project: ``tool_execution``
      refuses one without ``tenant_id``, ``project_id`` or ``principal_id``
      before the tool runs. The ToolInvocation record (``started``, then the
      outcome) is stored under that identity in the call's conversation; a
      call outside a conversation writes none. A write that fails leaves the
      result standing and is reported by ``_record_tool_invocation``: the
      ``tool_invocation_persist_failed`` error log, one envelope warning
      (``TOOL_INVOCATION_NOT_SAVED``) and a tenant seat-log line.
"""


import json
import time
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4
from datetime import datetime, timezone
from types import SimpleNamespace

from motet import motet
from motet.core.commands.decorator import get_motet_context, MotetContext
from motet.core.commands.command_data_classes import CreateArtifactData, ToolExecutionData, ToolListData, ToolDiscoveryData
from motet.core.tools.distributed_discovery import ToolCandidate, ToolDiscoveryService
from motet.core.tools.tool_transcripts import ToolInvocation, ToolInvocationStatus
from motet.core.types import Message
import structlog

logger = structlog.get_logger(__name__)

from motet.core.commands.public_errors import tool_failure
from motet.core.security.record_errors import VaultUnavailable
from motet.core.commands.utils import require_context_identity
from motet.core.commands.open_to import OpenTo
from motet.core.tools.result_formatting import (
    RESULT_VIEW_KEY,
    TOOL_OUTCOME_KEY,
    HISTORY_ERROR_CHARS,
    HISTORY_RESULT_CHARS,
    format_tool_result_preview,
    whole_result_text,
    result_view,
    tool_result_payload,
)
from motet.core.tools.sign_in_reach import REACH_NOTE_KEY, reach_note
from motet.core.tools.tool_output import running_tool_call
from motet.log_safety import content_shape


#: Metadata on the artifact that holds a call's whole result as JSON. ``core.artifact_read`` renders that
#: one as the loop rendered the observation; other tool artifacts (a file a tool wrote, a cleared output) are read as files.
STORED_AS_KEY = "stored_as"
STORED_AS_TOOL_RESULT = "tool_result"


def _error_result_text(result_value: Any) -> Optional[str]:
    """The error text when a tool returned an error result instead of raising, else None.

    An MCP result with ``isError`` and a ``status: "error"`` dict are error
    results; the model still reads them as the observation.
    """
    if not isinstance(result_value, dict):
        return None
    if result_value.get("isError") is not True and result_value.get("status") != "error":
        return None
    return format_tool_result_preview("", result_value, max_chars=HISTORY_ERROR_CHARS) or "error result"


def _failed_outcome(failure: Any) -> Dict[str, Any]:
    """The recorded outcome of a failed call: status and the failure's public code."""
    return {"status": "error", "code": failure.code.value}


def _carry_outcome(error: BaseException, outcome: Dict[str, Any]) -> None:
    """Put the outcome on the exception; the error envelope copies it into ``details``."""
    try:
        setattr(error, TOOL_OUTCOME_KEY, outcome)
    except AttributeError:
        logger.warning("tool_outcome_not_attached", error_type=type(error).__name__)


def _stream_tool_failed(
    motet: Any,
    *,
    tool_name: str,
    tool_call_id: str,
    failure: Any,
    duration_ms: int,
    stream_key: Optional[str],
) -> None:
    """Stream ``tool_execution_failed``: a client-safe failure, never the exception text.

    ``error_ref`` is this command's id, which finds the full error in the
    worker log (``tool_execution_failed``), the seat log and Audit.
    """
    event_data = {
        "tool_name": tool_name,
        "tool_call_id": tool_call_id,
        "status": "error",
        "error": failure.message,
        "code": failure.code.value,
        "retryable": failure.retryable,
        "retry_after_seconds": failure.retry_after_seconds,
        "error_ref": getattr(motet, "command_id", None),
        "duration_ms": duration_ms,
    }
    motet.stream_event(
        "tool_execution_failed",
        stream_key=stream_key,
        data=json.dumps(event_data),
    )


_SENSITIVE_TOOL_NAME_PATTERNS = (
    "oauth",
    "auth",
    "lockbox",
    "download",
    "token",
    "credential",
    "secret",
)


def _tool_declines_offload(tool_info: Any) -> bool:
    """True when the tool registered ``presentation.offload_result=False``.

    A window over an artifact that already exists (``core.artifact_read``)
    or a page of the registry (``core.tools_list``) is not a new artifact;
    storing it would only hand the model a pointer back to what it just read.
    """
    from motet.core.tools.presentation import offload_result_from_presentation

    presentation = getattr(tool_info, "presentation", None)
    return not offload_result_from_presentation(presentation)


def _tool_artifact_denied(*, cfg: Any, tool_name: str) -> bool:
    """True when denylist or sensitive-name heuristics block artifact storage."""
    deny_raw = getattr(cfg, "tool_artifact_denylist", None)
    if deny_raw:
        deny = {t.strip() for t in str(deny_raw).split(",") if t.strip()}
        if tool_name in deny:
            return True
    tool_lower = tool_name.lower()
    return any(pattern in tool_lower for pattern in _SENSITIVE_TOOL_NAME_PATTERNS)


def tool_output_may_be_stored(tool_name: str, cfg: Any = None) -> bool:
    """True when a tool's output may be kept in the artifact store at all.

    The agentic loop asks this of an output the tool command did not store,
    so that an output it later clears from a long turn's prompt can be saved
    then: artifact storage on, the tool not on the denylist and, unless the
    allowlist names it, not matching the sensitive-name patterns (OAuth,
    auth, Lockbox, downloads, tokens, credentials, secrets).
    """
    if cfg is None:
        from motet.core.config import get_config

        cfg = get_config()
    if not bool(getattr(cfg, "store_tool_artifacts", False)):
        return False
    deny_raw = getattr(cfg, "tool_artifact_denylist", None)
    if deny_raw and tool_name in {t.strip() for t in str(deny_raw).split(",") if t.strip()}:
        return False
    allow_raw = getattr(cfg, "tool_artifact_allowlist", None)
    if allow_raw and tool_name in {t.strip() for t in str(allow_raw).split(",") if t.strip()}:
        return True
    return not _tool_artifact_denied(cfg=cfg, tool_name=tool_name)


def _should_store_tool_artifact(
    *,
    stack: Any,
    tool_name: str,
    tool_info: Any,
) -> bool:
    """
    Determine if we should store raw tool payload as ToolArtifact (ADR-0061).
    
    Policy:
    - The tool's own ``presentation.offload_result=False`` wins over every
      config knob: its result is not an artifact
    - Global flag: Config.store_tool_artifacts (off by default)
    - Per-tool allowlist/denylist: Config.tool_artifact_allowlist / denylist.
      The allowlist names the tools whose every result is stored: empty
      (the default) names none, ``*`` names every tool, and with no
      allowlist at all (None) every tool is a candidate
    - Default deny for sensitive classes (OAuth, auth endpoints, downloads, binary)
    """
    if _tool_declines_offload(tool_info):
        return False
    cfg = getattr(stack, "config", None)
    if not bool(getattr(cfg, "store_tool_artifacts", False)):
        return False

    deny_raw = getattr(cfg, "tool_artifact_denylist", None)
    if deny_raw:
        deny = {t.strip() for t in str(deny_raw).split(",") if t.strip()}
        if tool_name in deny:
            return False

    # None: no allowlist. A list: only its tools ("*" names every tool). The empty list names none.
    allow_raw = getattr(cfg, "tool_artifact_allowlist", None)
    allowlisted = False
    if allow_raw is not None:
        allow = {t.strip() for t in str(allow_raw).split(",") if t.strip()}
        if "*" not in allow:
            if tool_name not in allow:
                return False
            allowlisted = True

    # Explicit allowlist should override default sensitive-pattern deny.
    if not allowlisted and _tool_artifact_denied(cfg=cfg, tool_name=tool_name):
        return False

    return True


def _should_store_oversized_tool_result(
    *,
    stack: Any,
    tool_name: str,
    result_size_bytes: int,
    tool_info: Any = None,
) -> bool:
    """Store oversized non-sensitive results so history can stay clipped.

    Complements the allowlist: large ``core.device_file_read`` / ``core.device_shell`` payloads are
    offloaded even when not explicitly allowlisted (ADR-0061 cost control).
    Caller passes the serialized result size so the payload is serialized once.
    A tool that registered ``presentation.offload_result=False`` is never
    offloaded: its result is a window over something that already exists and
    its observation is delivered whole.
    """
    if _tool_declines_offload(tool_info):
        return False
    cfg = getattr(stack, "config", None)
    if not bool(getattr(cfg, "store_tool_artifacts", False)):
        return False
    if _tool_artifact_denied(cfg=cfg, tool_name=tool_name):
        return False
    min_bytes = int(getattr(cfg, "tool_result_artifact_min_bytes", 8192) or 8192)
    if min_bytes <= 0:
        return False
    return result_size_bytes >= min_bytes


TOOL_INVOCATION_IDENTITY = ("tenant_id", "project_id", "principal_id")
TOOL_INVOCATION_NOT_SAVED = (
    "This tool call's record was not saved; the conversation's history and replay will not show it."
)


def _persist_tool_invocation(
    *,
    stack: Any,
    motet: MotetContext,
    invocation: Any,  # ToolInvocation - imported locally to avoid circular imports
) -> None:
    """
    Persist ToolInvocation metadata to MemoryManager (ADR-0061).

    Stores as MemoryItem(type="tool_invocation") with structured metadata
    for schema-correct transcript reconstruction. The record is an episode
    of its conversation (history and replay read it there), so a call
    outside a conversation (an event handler's batch, a schedule fired
    without one) writes none; the command's Audit row records it. Raises
    when the record cannot be written; ``_record_tool_invocation`` reports
    the failure.
    """
    conversation_id = invocation.conversation_id or getattr(motet, "conversation_id", None)
    if not conversation_id:
        logger.debug(
            "tool_invocation_not_recorded",
            reason="no_conversation",
            tool_name=invocation.tool_name,
            tool_call_id=invocation.tool_call_id,
            command_id=getattr(motet, "command_id", None),
        )
        return

    memory_manager = getattr(motet, "memory", None) or getattr(stack, "memory_manager", None)
    if not memory_manager:
        raise RuntimeError("Memory manager not available")

    from motet.core.types import MemoryScopeType

    # Create human-readable content summary for quick inspection
    status_str = invocation.status.value if hasattr(invocation.status, 'value') else str(invocation.status)
    content = f"Executed tool '{invocation.tool_name}': {status_str}"
    if invocation.error_summary:
        content += f" ({invocation.error_summary[:100]})"

    # ToolInvocation records are updated over time (STARTED -> SUCCESS/ERROR/AUTH_REQUIRED).
    # Memory storage is append-only unless we supply a stable item_id; without one,
    # retries would leave several records per tool_call_id and duplicate tool
    # transcript messages on replay. Upsert by a stable key.
    tool_invocation_item_id = f"tool_invocation:{conversation_id}:{invocation.tool_call_id}"

    store_result = memory_manager.store_memory(
        content=content,
        type="tool_invocation",
        metadata=invocation.model_dump(mode='json', exclude_none=True),
        item_id=tool_invocation_item_id,
        scope=MemoryScopeType.CONVERSATION,
        motet_context=motet,
    )

    logger.debug(
        "tool_invocation_stored",
        tool_name=invocation.tool_name,
        tool_call_id=invocation.tool_call_id,
        status=status_str,
        conversation_id=motet.conversation_id,
        task_id=motet.task_id,
        stored_id=store_result.get("id") if isinstance(store_result, dict) else None,
    )


def _note_history_result(invocation: Any, result_value: Any, *, stack: Any, data: Any) -> None:
    """Record what later turns' history can say of the result: all of it, or that it is cut.

    A tool whose output may not be stored keeps its preview: nothing more of
    its result goes into the history.
    """
    from motet.core.tools.presentation import dispatch_target_name

    failed = invocation.status == ToolInvocationStatus.ERROR
    whole = whole_result_text(result_value, max_chars=HISTORY_ERROR_CHARS if failed else HISTORY_RESULT_CHARS)
    invocation.result_cut = whole is None
    subject = dispatch_target_name(data.tool_name, data.parameters)
    if whole is None and subject == "core.spawn_agents" and isinstance(result_value, dict):
        # A preview spends itself on the task text, and a later turn needs the ids to ask a sub-agent for more.
        # The tool's envelope, or core.tool_call's around it: the innermost payload holds the rows.
        payload = result_value
        while isinstance(payload.get("result"), dict):
            payload = payload["result"]
        rows = payload.get("results") or payload.get("started") or []
        ids = [row.get("child_conversation_id") or row.get("conversation_id") for row in rows if isinstance(row, dict)]
        invocation.sub_agent_ids = [str(cid) for cid in ids if cid] or None
        invocation.artifact_id = invocation.artifact_id or payload.get("artifact_id")
    if not _tool_artifact_denied(cfg=getattr(stack, "config", None), tool_name=subject):
        invocation.result_whole = whole


def record_awaited_result(motet: MotetContext, *, tool_call_id: str, result: Dict[str, Any]) -> None:
    """Put the result a call got after its turn waited for an approval into the call's record.

    The record was written when the wait began, and later turns' history is built from it. The turn has the
    result already, so a record that cannot be read or written is logged and the turn goes on.
    """
    if not getattr(motet, "memory", None):
        return
    try:
        _rewrite_awaited_record(motet, tool_call_id=tool_call_id, result=result)
    except Exception as exc:
        logger.warning("awaited_tool_result_not_recorded", tool_call_id=tool_call_id,
                       conversation_id=getattr(motet, "conversation_id", None), error=str(exc),
                       error_type=type(exc).__name__, exc_info=True)


def _rewrite_awaited_record(motet: MotetContext, *, tool_call_id: str, result: Dict[str, Any]) -> None:
    """``record_awaited_result``'s read, change and write of the call's record."""
    rows = motet.memory.recall_conversation(
        conversation_id=getattr(motet, "conversation_id", None), types=["tool_invocation"], limit=500)
    found = next((row.metadata for row in rows or [] if (row.metadata or {}).get("tool_call_id") == tool_call_id), None)
    if found is None:
        logger.warning("awaited_tool_result_has_no_record", tool_call_id=tool_call_id,
                       conversation_id=getattr(motet, "conversation_id", None))
        return
    invocation = ToolInvocation.model_validate(found)
    error_text = _error_result_text(result)
    invocation.status = ToolInvocationStatus.SUCCESS if error_text is None else ToolInvocationStatus.ERROR
    invocation.error_summary = error_text[:500] if error_text else None
    invocation.completed_at = datetime.now(timezone.utc)
    call = SimpleNamespace(tool_name=invocation.tool_name, parameters=json.loads(invocation.arguments_json or "{}"))
    invocation.artifact_id, _, _ = _store_checked(
        stack=motet.stack, motet=motet, data=call, exec_result=result, tool_call_id=tool_call_id)
    invocation.preview_observation = format_tool_result_preview(
        invocation.tool_name, result, max_chars=HISTORY_RESULT_CHARS)
    _note_history_result(invocation, result, stack=motet.stack, data=call)
    _record_tool_invocation(stack=motet.stack, motet=motet, invocation=invocation)


def _record_tool_invocation(
    *,
    stack: Any,
    motet: MotetContext,
    invocation: Any,
) -> None:
    """Persist ``invocation``; a write that fails is reported, never dropped.

    The tool's call stands (its effect may already have happened, and failing
    it would invite a retry that repeats the effect). The failure is logged as
    ``tool_invocation_persist_failed`` with the call's ids, attached to the
    command envelope as a warning, and written to the tenant's seat log.
    """
    try:
        _persist_tool_invocation(stack=stack, motet=motet, invocation=invocation)
    except Exception as e:
        status = getattr(invocation.status, "value", invocation.status)
        command_id = getattr(motet, "command_id", None)
        logger.error(
            "tool_invocation_persist_failed",
            tool_name=invocation.tool_name,
            tool_call_id=invocation.tool_call_id,
            status=str(status),
            command_id=command_id,
            task_id=getattr(motet, "task_id", None),
            conversation_id=getattr(motet, "conversation_id", None),
            tenant_id=getattr(motet, "tenant_id", None),
            project_id=getattr(motet, "project_id", None),
            principal_id=getattr(motet, "principal_id", None),
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        try:
            if TOOL_INVOCATION_NOT_SAVED not in (getattr(motet, "_warnings", None) or []):
                motet.add_warning(TOOL_INVOCATION_NOT_SAVED)
        except Exception as warn_err:
            logger.warning("tool_invocation_persist_warning_failed", tool_call_id=invocation.tool_call_id,
                           error=str(warn_err))
        try:
            from motet.core.seat import tenant_log

            tenant_log.emit(
                f"tool {invocation.tool_name} record not saved ({status}): {type(e).__name__}",
                source="runtime", stream="stderr", command_id=command_id,
            )
        except Exception as log_err:
            logger.warning("tool_invocation_persist_tenant_log_failed", tool_call_id=invocation.tool_call_id,
                           error=str(log_err))


def _store_tool_artifact(
    *,
    stack: Any,
    motet: MotetContext,
    raw_result: Dict[str, Any],
    tool_name: str,
    tool_call_id: str,
    content_type: str = "application/json",
    serialized_result: Optional[str] = None,
    trigger_derivations: bool = True,
) -> Optional[str]:
    """
    Store raw tool payload as ToolArtifact (policy-gated - ADR-0061).

    ``serialized_result`` lets callers reuse the JSON string computed for the
    oversized-size check instead of serializing twice. Oversized (non-allowlisted)
    offloads disable derivations. A stored result that is not a file (the
    JSON a large result is kept as) is deleted with its conversation; a file
    or an image a tool made is the person's until they delete it.

    Returns:
        artifact_id if stored, None if not stored (policy denied)
    """
    try:
        from motet.core.commands.builtin.artifacts import create_artifact

        serialized = (
            serialized_result
            if serialized_result is not None
            else json.dumps(raw_result, default=str, ensure_ascii=False)
        )
        payload = serialized.encode("utf-8")
        metadata = {
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "status": raw_result.get("status"),
            "conversation_id": motet.conversation_id,
            STORED_AS_KEY: STORED_AS_TOOL_RESULT,
        }
        artifact_result = motet.do(
            create_artifact,
            data=CreateArtifactData(
                payload=payload,
                content_type=content_type,
                kind="tool_artifact",
                filename=f"{tool_name.replace('.', '_')}.json",
                conversation_id=motet.conversation_id,
                metadata=metadata,
                trigger_derivations=trigger_derivations,
                include_text_derivation_for_json=trigger_derivations,
            ),
        )
        artifact_id = str(artifact_result.get("artifact_id") or "") if isinstance(artifact_result, dict) else ""
        
        logger.debug(
            "tool_artifact_stored",
            artifact_id=artifact_id,
            content_type=content_type,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tenant_id=motet.tenant_id,
            principal_id=motet.principal_id,
        )
        
        return artifact_id or None
    except Exception as e:
        logger.warning("tool_artifact_store_failed", error=str(e))
        return None


def _carried_result(
    response: Dict[str, Any],
    *,
    serialized_result: Optional[str],
    artifact_id: Optional[str],
    max_chars: int,
    tool_name: str,
    store_failed: bool = False,
    store_max_bytes: int = 0,
) -> Dict[str, Any]:
    """The response as it crosses the queue: a result longer than ``max_chars`` becomes its view.

    The view replaces ``result`` and its record goes beside it under
    ``RESULT_VIEW_KEY``; a key of that name a tool put on the response is
    dropped first. ``max_chars`` of 0 carries every result whole. A result
    whose store was tried and failed (``store_failed``) crosses whole when
    it is within ``store_max_bytes``: the call succeeded, and no failure of
    ours turns it into a part. A payload that is not a dict has no view and
    crosses whole.
    """
    response.pop(RESULT_VIEW_KEY, None)
    if serialized_result is None or max_chars <= 0 or len(serialized_result) <= max_chars:
        return response
    payload = tool_result_payload(response)
    if payload is response or not isinstance(payload, dict):
        logger.warning("tool_result_not_viewable", tool_name=tool_name, result_chars=len(serialized_result),
                       payload_type=type(payload).__name__)
        return response
    if store_failed and not artifact_id and len(serialized_result.encode("utf-8")) <= store_max_bytes:
        logger.warning("tool_result_carried_whole_after_store_failure", tool_name=tool_name,
                       result_chars=len(serialized_result), max_chars=max_chars)
        return response
    view, record = result_view(payload, max_chars=max_chars, artifact_id=artifact_id)
    logger.info("tool_result_carried_as_view", tool_name=tool_name, result_chars=len(serialized_result),
                max_chars=max_chars, stored=bool(artifact_id))
    return {**response, "result": view, RESULT_VIEW_KEY: record}


def _store_result(
    *, stack: Any, motet: MotetContext, data: Any, exec_result: Any, tool_call_id: str,
) -> Tuple[Optional[str], Optional[str], bool]:
    """Store the call's payload under the storage rules; (artifact id, the payload's JSON, a store that failed).

    The JSON is the payload serialized once, for the size checks, the
    stored copy and the inline limit; it keeps non-ASCII text as written,
    so its length is the text's. A call through the dispatcher is stored,
    or not, by the target's rules: its name for the deny list and the
    sensitive heuristics, its registration for ``offload_result``.
    """
    from motet.core.tools.presentation import dispatch_target_name

    payload = tool_result_payload(exec_result)
    if not isinstance(payload, dict) or not payload:
        return None, None, False
    offload_subject = dispatch_target_name(data.tool_name, data.parameters)
    tool_info = None
    try:
        tool_registry = getattr(stack, "tool_registry", None)
        tool_info = tool_registry.get(offload_subject) if tool_registry is not None else None
    except Exception as lookup_err:
        logger.warning("tool_execution_offload_lookup_failed", tool_name=offload_subject,
                       error=str(lookup_err), error_type=type(lookup_err).__name__)
    from motet.core.tools.observation_media import offload_inband_observation_images

    offload_inband_observation_images(payload, tool_name=data.tool_name)
    try:
        serialized = json.dumps(payload, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return None, None, False
    allowlisted = _should_store_tool_artifact(stack=stack, tool_name=offload_subject, tool_info=tool_info)
    oversized = not allowlisted and _should_store_oversized_tool_result(
        stack=stack, tool_name=offload_subject, result_size_bytes=len(serialized.encode("utf-8")), tool_info=tool_info,
    )
    if not (allowlisted or oversized):
        return None, serialized, False
    # Oversized offloads skip derivations; a JSON result is the turn's data
    # and is deleted with the conversation. The stored copy is the payload's
    # JSON whatever ``content_type`` the payload itself names (a fetched page's).
    artifact_id = _store_tool_artifact(
        stack=stack, motet=motet, raw_result=payload, tool_name=data.tool_name, tool_call_id=tool_call_id,
        serialized_result=serialized, trigger_derivations=not oversized,
    )
    return artifact_id, serialized, artifact_id is None


def _store_checked(**kwargs: Any) -> Tuple[Optional[str], Optional[str], bool]:
    """``_store_result``; an error in it is logged and counts as a store that failed."""
    try:
        return _store_result(**kwargs)
    except Exception as e:
        logger.warning("tool_artifact_store_wrapper_failed", tool_name=kwargs["data"].tool_name, error=str(e),
                       error_type=type(e).__name__)
        return None, None, True


def _store_tool_arguments_artifact(
    *,
    motet: MotetContext,
    full_arguments_json: str,
    tool_name: str,
    tool_call_id: str,
    arguments_hash: str,
) -> Optional[str]:
    """
    Store full unmodified tool-call arguments for provider replay (ADR-0061).

    Not gated by result-artifact allowlists. Derivations are disabled.
    """
    try:
        from motet.core.commands.builtin.artifacts import create_artifact

        payload = full_arguments_json.encode("utf-8")
        metadata = {
            "role": "tool_arguments",
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "arguments_hash": arguments_hash,
            "conversation_id": motet.conversation_id,
            "bytes": len(payload),
        }
        artifact_result = motet.do(
            create_artifact,
            data=CreateArtifactData(
                payload=payload,
                content_type="application/json",
                kind="tool_arguments",
                filename=f"{tool_name.replace('.', '_')}.arguments.json",
                conversation_id=motet.conversation_id,
                metadata=metadata,
                ttl_seconds=None,
                trigger_derivations=False,
                include_text_derivation_for_json=False,
            ),
        )
        artifact_id = str(artifact_result.get("artifact_id") or "") if isinstance(artifact_result, dict) else ""
        logger.info(
            "tool_arguments_artifact_stored",
            artifact_id=artifact_id or None,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            arguments_hash=arguments_hash,
            bytes=len(payload),
            tenant_id=motet.tenant_id,
            conversation_id=motet.conversation_id,
        )
        return artifact_id or None
    except Exception as e:
        logger.error(
            "tool_arguments_artifact_store_failed",
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        return None


# Config classes have been replaced by CommandData classes in command_data_classes.py


# ============================================================================
# DECORATED COMMANDS (New Pattern - ADR-0030)
# ============================================================================

def _extract_result_media(result_value: Any) -> Optional[List[Dict[str, Any]]]:
    """Extract artifact-backed media parts from a tool result (ADR-0113).

    Tools that produce media (e.g. ``core.image_generation``) return a ``media`` list of
    serialized MediaPart dicts, each carrying an ``artifact_id``. Returns the subset that
    carries an ``artifact_id`` (so it can be persisted on the ToolInvocation and resurfaced
    on transcript replay), or ``None`` when the result has no artifact-backed media.
    """
    if not isinstance(result_value, dict):
        return None
    parts = result_value.get("media")
    if not isinstance(parts, list):
        return None
    media = [
        part
        for part in parts
        if isinstance(part, dict) and part.get("artifact_id")
    ]
    return media or None


class ToolPolicyRefused(PermissionError):
    """The organization's tool policy refused the call (denied, or needs an approval it does not have)."""


def enforce_tool_policy(motet: Any, tool_name: str, parameters: Dict[str, Any]) -> None:
    """Raise ``ToolPolicyRefused`` when the tenant's tool policy denies the call or it lacks the approval it needs.

    A tool with a call policy (``motet.core.oversight.call_policy``, e.g.
    ``core.device_shell``) is refused here only when the tool itself is
    denied: it holds each call to its own rules, and checks the approval,
    where it runs. A tool that asks the person (``call_gate.asks_person``)
    runs only with their approval of these arguments in this task, and
    never in a schedule's fire, where nobody is there to ask.
    """
    from motet.core.audit.events import note_approval
    from motet.core.distributed.task_control import fire_of
    from motet.core.oversight.approvals import DENIED, NEEDS_APPROVAL, NEEDS_PERSON, approval_for_task
    from motet.core.oversight.call_gate import asks_person
    from motet.core.oversight.call_policy import call_policy
    from motet.core.oversight.oversight_agent import oversight_agent_id
    from motet.core.oversight.tool_policy import Effect, effect_for_call, tenant_rules

    tenant_id = getattr(motet, "tenant_id", None)
    project_id, agent_id = getattr(motet, "project_id", None), oversight_agent_id(motet)
    rules = tenant_rules(tenant_id)
    effect = effect_for_call(rules, tool_name, tenant_id=tenant_id, project_id=project_id, agent_id=agent_id)
    if effect is Effect.DENY:
        logger.info("tool_policy_denied", tenant_id=tenant_id, tool_name=tool_name)
        raise ToolPolicyRefused(DENIED.format(tool=tool_name))
    if call_policy(tool_name) is not None:
        return
    asked = asks_person(tool_name, rules, params=parameters or {}, project_id=project_id, agent_id=agent_id)
    if not asked and effect is not Effect.APPROVE:
        return
    approval_id = None if asked and fire_of(motet) else approval_for_task(
        tenant_id, getattr(motet, "task_id", None), tool_name, parameters or {})
    if approval_id is None:
        logger.info("tool_policy_needs_approval", tenant_id=tenant_id, tool_name=tool_name, person=asked)
        raise ToolPolicyRefused((NEEDS_PERSON if asked else NEEDS_APPROVAL).format(tool=tool_name))
    note_approval(approval_id)


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Execute a registered tool by name with parameters (built-in, bundle, or MCP), returning the tool observation.",
    timeout_seconds=300,
    # Journal armed so long-wait tools (core.spawn_agents) can suspend=True
    # on their child barrier. Tools that never pass suspend=True never suspend.
    resumable=True,
)
def tool_execution(data: ToolExecutionData) -> Dict[str, Any]:
    """
    Execute a tool through the distributed system (ADR-0061: Tool Invocation Transcripts).
    
    Supports:
    - Built-in tools (web_search, http_get, file_read, etc.)
    - MCP tools (mcp.server_id.tool_name format)
    - Memory tools (memory_store, memory_recall, memory_forget)
    - Custom tools registered in tool registry
    
    Automatically handles:
    - MCP credential retrieval from vault
    - Tool result formatting
    - Error handling and retries
    - ToolInvocation persistence (before and after execution) - ADR-0061
    - ToolArtifact storage (policy-gated) - ADR-0061
    
    Routing:
    - The command is its tool's component (``components.tool_component``):
      ``core`` for most built-ins, ``core.device`` for the host-bound tools,
      ``mcp`` for ``mcp.*``, ``bundle:<id>`` for a bundle's tools
    
    Args:
        data: ToolExecutionData with tool_name, parameters, tool_call_id, and optional batching metadata
        motet: MotetContext for resource access
    
    Returns:
        Dict with tool execution result
    """
    
    motet = get_motet_context()
    started_at = time.time()

    tool_call_id = data.tool_call_id or f"call_{uuid4().hex}"  # Used for started/completed/error events
    invocation = None  # Track invocation object for exception handler
    invocation_obj = None  # Track invocation object for exception handler (alias for clarity)
    stack = None  # Track stack for exception handler
    
    # Initialize variables used in success path to avoid UnboundLocalError
    exec_result = None
    completed_at = None
    execution_duration_ms = None
    final_status = None
    error_summary = None
    artifact_id = None
    serialized_result: Optional[str] = None
    store_failed = False
    # Flag set to True once ToolInvocation and stream events are finalized, so
    # the outer except handler knows not to double-process on re-raise.
    _invocation_finalized = False

    try:
        # A tool runs as a principal in a tenant's project, and its
        # ToolInvocation record (history, Audit) is stored under that identity.
        # A call without one is refused before anything runs.
        require_context_identity(
            motet,
            operation="core.tool_execution",
            fields=TOOL_INVOCATION_IDENTITY,
            error_template=(
                "{operation} requires {field}: a tool runs as a principal in a tenant's project, "
                "and its record is stored under that identity"
            ),
        )

        # The organization's tool policy: a denied tool never runs, one needing
        # approval runs only with these very arguments approved for this task.
        enforce_tool_policy(motet, data.tool_name, data.parameters)
        # The organization's machine checks on what the call sends (a check under block refuses it).
        from motet.core.oversight.checks import check_tool_call, check_tool_result

        check_tool_call(motet, data.tool_name, data.parameters)

        # Get stack from motet
        stack = motet.stack
        if not stack:
            raise ValueError("Stack not available in motet context")
        
        # Prepare arguments JSON (ADR-0061): keep memory capped; offload full JSON
        # to ArtifactKind.TOOL_ARGUMENTS so provider replay stays unmodified/valid.
        from motet.core.tools.arguments_offload import plan_arguments_storage

        cfg = getattr(stack, "config", None)
        max_args_bytes = int(getattr(cfg, "tool_invocation_arguments_max_bytes", 8192) or 8192) if cfg else 8192

        full_arguments_json = json.dumps(data.parameters)
        arguments_json, arguments_hash, needs_artifact, arguments_truncated = plan_arguments_storage(
            full_arguments_json,
            max_args_bytes,
        )
        arguments_artifact_id: Optional[str] = None
        replaying = bool(getattr(motet, "replaying", False))
        if needs_artifact and not replaying:
            arguments_artifact_id = _store_tool_arguments_artifact(
                motet=motet,
                full_arguments_json=full_arguments_json,
                tool_name=data.tool_name,
                tool_call_id=tool_call_id,
                arguments_hash=arguments_hash,
            )
            if not arguments_artifact_id:
                raise RuntimeError(
                    "Failed to store oversized tool arguments artifact; "
                    "refusing to persist truncated/invalid arguments for provider replay"
                )
        
        # Determine provider type
        provider = "mcp" if data.tool_name.startswith("mcp.") else "builtin"
        
        # Create ToolInvocation record (status=started) - ADR-0061
        # Models imported at top level
        
        invocation = ToolInvocation(
            tool_name=data.tool_name,
            tool_call_id=tool_call_id,
            provider=provider,
            arguments_json=arguments_json,
            arguments_hash=arguments_hash,
            arguments_truncated=arguments_truncated,
            arguments_artifact_id=arguments_artifact_id,
            tool_call_group_id=data.tool_call_group_id,
            tool_call_index=data.tool_call_index,
            status=ToolInvocationStatus.STARTED,
            started_at=datetime.now(timezone.utc),
            task_id=motet.task_id,
            command_id=getattr(motet, "command_id", None),
            parent_command_id=getattr(motet, "parent_command_id", None),
            conversation_id=motet.conversation_id,
            tenant_id=motet.tenant_id,
            principal_id=motet.principal_id,
            project_id=motet.project_id,
        )
        
        # Persist ToolInvocation before execution (status=started) - ADR-0061.
        # Skip on journal replay: this line re-runs on every resume slice.
        if not replaying:
            _record_tool_invocation(stack=stack, motet=motet, invocation=invocation)
        
        # Store invocation object for exception handler
        invocation_obj = invocation
        
        # Stream tool_execution_started event for real-time UI updates
        # Use explicit stream_key from data if provided (from agentic_loop)
        # Use data=json.dumps(...) pattern for consistency with other events
        try:
            stream_key = data.stream_key if data.stream_key else None
            event_data: Dict[str, Any] = {
                "tool_name": data.tool_name,
                "tool_call_id": tool_call_id,
            }
            from motet.core.tools.presentation import tool_activity_label

            label = tool_activity_label(getattr(stack, "tool_registry", None), data.tool_name, data.parameters)
            if label:
                event_data["label"] = label  # the row's plain words; clients show the name without one
            from motet.core.workflow.executor_steps import step_of_workflow

            step = step_of_workflow(motet)
            if step:
                # The call is a workflow step's: the step's own row already says what ran.
                event_data["workflow_id"] = step["workflow_id"]
                event_data["workflow_step_id"] = step["step_id"]
            if data.background:
                event_data["background"] = True  # the agent went on; the row ends when the call does
            motet.stream_event(
                "tool_execution_started",
                stream_key=stream_key,
                data=json.dumps(event_data),
            )
            tool_use_kind = "mcp" if data.tool_name.startswith("mcp.") else "motet"
            motet.stream_event(
                "tool_use",
                kind=tool_use_kind,
                tool_name=data.tool_name,
                tool_call_id=tool_call_id,
                status="started",
                stream_key=stream_key,
            )
        except Exception as stream_err:
            logger.warning("tool_execution_stream_started_failed", tool_name=data.tool_name,
                           error=str(stream_err), error_type=type(stream_err).__name__)
        
        try:
            from motet.core.tools.presentation import (
                apply_drop_arguments,
                drop_arguments_from_presentation,
            )

            drop_tool = None
            try:
                tool_registry = getattr(stack, "tool_registry", None)
                drop_tool = tool_registry.get(data.tool_name) if tool_registry is not None else None
            except Exception as lookup_err:
                logger.warning("tool_execution_presentation_lookup_failed", tool_name=data.tool_name,
                               error=str(lookup_err), error_type=type(lookup_err).__name__)
                drop_tool = None
            drop_names = drop_arguments_from_presentation(
                getattr(drop_tool, "presentation", None)
            )
            if drop_names:
                stripped = apply_drop_arguments(data.parameters, drop_names)
                dropped = [
                    name
                    for name in drop_names
                    if isinstance(data.parameters, dict) and name in data.parameters
                ]
                if dropped:
                    logger.info(
                        "tool_execution_drop_arguments",
                        tool_name=data.tool_name,
                        dropped=dropped,
                    )
                data.parameters = stripped
        except Exception as drop_err:
            logger.warning(
                "tool_execution_drop_arguments_failed",
                tool_name=data.tool_name,
                error=str(drop_err),
                error_type=type(drop_err).__name__,
            )

        logger.info(
            "tool_execution_parameters",
            tool_name=data.tool_name,
            parameters=content_shape(data.parameters),
        )
        
        # Execute tool
        exec_error = None
        try:
            # The call is marked while it runs, so a tool's live output (tool_output) names it.
            with running_tool_call(data.tool_name, tool_call_id, data.stream_key or None):
                # Check if this is an MCP tool that should use Motet MCP
                if data.tool_name.startswith('mcp.'):
                    exec_result = _execute_mcp_tool(data, motet)
                else:
                    exec_result = _execute_regular_tool(data, motet, stack)
        except Exception as e:
            # Recorded as the call's failure below, then re-raised for the decorator.
            logger.warning("tool_execution_raised", tool_name=data.tool_name, error_type=type(e).__name__)
            exec_error = e
            exec_result = {
                "error": str(e),
                "error_type": type(e).__name__,
            }
        if exec_error is None and isinstance(exec_result, dict):
            # An untrusted tool's result is checked for instructions aimed at the agent; under block the
            # agent reads why it was withheld instead.
            withheld = check_tool_result(motet, data.tool_name, exec_result.get("result", exec_result))
            if withheld is not None:
                exec_result = {"result": withheld}
        
        # Decide the call's outcome once: the ToolInvocation status, the
        # stream frame and the loop's tool result entry all read it.
        completed_at = datetime.now(timezone.utc)
        execution_duration_ms = int((time.time() - started_at) * 1000)
        result_value = exec_result.get("result", exec_result) if isinstance(exec_result, dict) else None
        error_text = None if exec_error else _error_result_text(result_value)
        failure = None

        if exec_error:
            final_status = ToolInvocationStatus.ERROR
            error_summary = str(exec_error)[:500]  # Cap error summary
            artifact_id = None
            failure = tool_failure(data.tool_name, exec_error)
            outcome = _failed_outcome(failure)
        elif isinstance(exec_result, dict) and exec_result.get("auth_required"):
            final_status = ToolInvocationStatus.AUTH_REQUIRED
            error_summary = None
            artifact_id = None
            outcome = {"status": "auth_required"}
        elif error_text is not None:
            final_status = ToolInvocationStatus.ERROR
            error_summary = error_text[:500]
            failure = tool_failure(data.tool_name, error_text)
            outcome = _failed_outcome(failure)
            # An error result is the model's observation too: a large one is stored and bounded like any other.
            artifact_id, serialized_result, store_failed = _store_checked(
                stack=stack, motet=motet, data=data, exec_result=exec_result, tool_call_id=tool_call_id)
        else:
            outcome = {"status": "success"}
            final_status = ToolInvocationStatus.SUCCESS
            error_summary = None
            
            # Store the payload if policy allows (allowlisted, or oversized so history stays clipped).
            artifact_id, serialized_result, store_failed = _store_checked(
                stack=stack, motet=motet, data=data, exec_result=exec_result, tool_call_id=tool_call_id)
        
        # Update ToolInvocation after execution (status, artifact_id, execution_duration_ms) - ADR-0061
        if invocation_obj:
            invocation_obj.status = final_status
            invocation_obj.completed_at = completed_at
            invocation_obj.execution_duration_ms = execution_duration_ms
            invocation_obj.error_summary = error_summary
            invocation_obj.artifact_id = artifact_id

            # Add preview observation for UI/debugging (capped, properly formatted)
            if isinstance(exec_result, dict):
                preview = format_tool_result_preview(data.tool_name, result_value, max_chars=HISTORY_RESULT_CHARS)
                invocation_obj.preview_observation = preview
                if not exec_error and final_status != ToolInvocationStatus.AUTH_REQUIRED:
                    _note_history_result(invocation_obj, result_value, stack=stack, data=data)
                # ADR-0113: capture artifact-backed media (e.g. generated images) the
                # tool produced so the transcript can resurface it on history replay.
                invocation_obj.result_media = _extract_result_media(result_value)

            _record_tool_invocation(stack=stack, motet=motet, invocation=invocation_obj)
        
        # Stream the client frame: tool_execution_failed when the tool raised,
        # else tool_execution_completed. Client frames never carry the error
        # text; the agent reads it in the observation, the log keeps it.
        try:
            stream_key = data.stream_key if data.stream_key else None
            frame_status = outcome["status"]
            if exec_error is not None:
                _stream_tool_failed(
                    motet,
                    tool_name=data.tool_name,
                    tool_call_id=tool_call_id,
                    failure=failure,
                    duration_ms=execution_duration_ms,
                    stream_key=stream_key,
                )
            else:
                preview = ""
                if failure is None and isinstance(exec_result, dict):
                    preview = format_tool_result_preview(data.tool_name, result_value, max_chars=200)
                event_data = {
                    "tool_name": data.tool_name,
                    "tool_call_id": tool_call_id,
                    "status": frame_status,
                    "duration_ms": execution_duration_ms,
                    "preview": preview,
                }
                if failure is not None:
                    event_data["error"] = failure.message
                    event_data["code"] = failure.code.value
                    event_data["retryable"] = failure.retryable
                    event_data["retry_after_seconds"] = failure.retry_after_seconds
                    event_data["error_ref"] = getattr(motet, "command_id", None)
                    logger.warning(
                        "tool_execution_error_result",
                        tool_name=data.tool_name,
                        tool_call_id=tool_call_id,
                        error_ref=getattr(motet, "command_id", None),
                        error=error_text,
                    )
                motet.stream_event(
                    "tool_execution_completed",
                    stream_key=stream_key,
                    data=json.dumps(event_data),
                )
            tool_use_kind = "mcp" if data.tool_name.startswith("mcp.") else "motet"
            motet.stream_event(
                "tool_use",
                kind=tool_use_kind,
                tool_name=data.tool_name,
                tool_call_id=tool_call_id,
                status=frame_status,
                stream_key=stream_key,
            )
        except Exception as stream_err:
            logger.warning("tool_execution_stream_completed_failed", tool_name=data.tool_name,
                           error=str(stream_err), error_type=type(stream_err).__name__)

        # Mark finalized so the outer except handler skips double-processing.
        _invocation_finalized = True

        # Re-raise tool execution errors so the decorator emits a proper ADR-0029
        # status:"error" response.  motet.do()/motet.join() then surface it as a
        # CommandExecutionError via the existing "_error" path, making error handling
        # uniform for every caller without any caller-side boilerplate.
        if exec_error:
            _carry_outcome(exec_error, outcome)
            raise exec_error

        response = dict(exec_result) if isinstance(exec_result, dict) else {"result": exec_result}
        response = _carried_result(
            response,
            serialized_result=serialized_result,
            artifact_id=artifact_id,
            max_chars=int(getattr(getattr(stack, "config", None), "tool_result_inline_max_chars", 0) or 0),
            tool_name=data.tool_name,
            store_failed=store_failed,
            store_max_bytes=int(getattr(getattr(stack, "config", None), "artifact_store_max_bytes", 0) or 0),
        )
        # artifact_id lets the agent loop point a clipped observation at the
        # full TOOL_ARTIFACT payload (cost control / ADR-0061).
        if artifact_id:
            response["artifact_id"] = artifact_id
        response["duration_ms"] = execution_duration_ms
        response[TOOL_OUTCOME_KEY] = outcome
        # Only Motet sets the note. An error result gets it too: a repository the app was not given is "not found".
        response.pop(REACH_NOTE_KEY, None)
        # A call that has only started has no answer yet: the note comes with its result.
        from motet.core.reasoning.react.loop_results import background_start

        if (data.tool_call_id and final_status != ToolInvocationStatus.AUTH_REQUIRED
                and background_start(response.get("result")) is None):
            note = reach_note(data.tool_name, data.parameters, motet)
            if note:
                response[REACH_NOTE_KEY] = note
        return response

    except Exception as e:
        # Update ToolInvocation to error status if we have an invocation object.
        # Skip if _invocation_finalized is True - that means exec_error was re-raised
        # after cleanup was already done above and we must not double-process.
        if not _invocation_finalized and invocation_obj and stack:
            invocation_obj.status = ToolInvocationStatus.ERROR
            invocation_obj.completed_at = datetime.now(timezone.utc)
            invocation_obj.execution_duration_ms = int((time.time() - started_at) * 1000)
            invocation_obj.error_summary = str(e)[:500]
            _record_tool_invocation(stack=stack, motet=motet, invocation=invocation_obj)
        
        # error_ref on the client frame is this command's id: it finds this line.
        logger.error("tool_execution_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                    tool_name=data.tool_name,
                    tool_call_id=tool_call_id,
                    error_ref=getattr(motet, "command_id", None),
                    parameters=content_shape(data.parameters),
                    task_id=motet.task_id,
                    exc_info=True)

        # Only emit stream events if cleanup wasn't already done above; the
        # finalized path already streamed tool_execution_failed and carries
        # its outcome.
        if not _invocation_finalized:
            failure = tool_failure(data.tool_name, e)
            _carry_outcome(e, _failed_outcome(failure))
            try:
                stream_key = data.stream_key if data.stream_key else None
                _stream_tool_failed(
                    motet,
                    tool_name=data.tool_name,
                    tool_call_id=tool_call_id,
                    failure=failure,
                    duration_ms=int((time.time() - started_at) * 1000),
                    stream_key=stream_key,
                )
                tool_use_kind = "mcp" if data.tool_name.startswith("mcp.") else "motet"
                motet.stream_event(
                    "tool_use",
                    kind=tool_use_kind,
                    tool_name=data.tool_name,
                    tool_call_id=tool_call_id,
                    status="error",
                    stream_key=stream_key,
                )
            except Exception as stream_err:
                # Best effort: the error below is what the caller sees.
                logger.warning("tool_execution_stream_error_failed", error=str(stream_err),
                               error_type=type(stream_err).__name__)

        # Raise to let decorator handle error response wrapping
        raise


#: An MCP call's time limit when its server's ``server.yaml`` names none.
MCP_DEFAULT_CALL_TIMEOUT_SECONDS = 30.0


def _get_mcp_tool_timeout(tool_name: str, service_id: str, motet: MotetContext) -> float:
    """The time limit of an MCP tool call: its server's ``call_timeout_seconds``, else 30 s.

    The server's installed ``server.yaml`` decides, for a tool workers registered and for one only a person's
    own server lists alike.
    """
    from motet.core.bundles.mcp_installs import installed_mcp_service

    try:
        entry = installed_mcp_service(motet.tenant_id, service_id) or {}
        svc_timeout = (entry.get("config") or {}).get("call_timeout_seconds")
    except Exception as e:
        logger.warning("tool_execution_server_timeout_lookup_failed", service_id=service_id, error=str(e),
                       error_type=type(e).__name__)
        svc_timeout = None
    if svc_timeout:
        logger.debug("tool_execution_using_service_timeout", tool_name=tool_name, service_id=service_id,
                     timeout=svc_timeout)
        return float(svc_timeout)
    logger.debug("tool_execution_using_default_timeout", tool_name=tool_name,
                 timeout=MCP_DEFAULT_CALL_TIMEOUT_SECONDS)
    return MCP_DEFAULT_CALL_TIMEOUT_SECONDS


def _execute_mcp_tool_via_motet(data: ToolExecutionData, motet: MotetContext) -> Dict[str, Any]:
    """
    Execute MCP tool using MotetMCPClient (Option 3.5 - Simplified, Synchronous).
    
    Includes credential checking (ADR-0057) - if OAuth credentials are missing,
    returns auth_required status instead of executing the tool.
    """
    logger.info("tool_execution_using_motet_mcp_client",
               tool_name=data.tool_name)
    
    # Parse MCP tool name: mcp.service_id.tool_name
    parts = data.tool_name.split('.', 2)
    if len(parts) != 3 or parts[0] != 'mcp':
        raise ValueError(f"Invalid MCP tool name format: {data.tool_name}")
    
    service_id = parts[1]
    tool_name = parts[2]
    
    logger.debug("tool_execution_mcp_parsed",
                service_id=service_id,
                tool_name=tool_name)
    
    # The install's review first: a tool it does not offer is answered here, before the caller's entry is
    # asked about, a credential is read or a seat is started. The server's seat holds it to the same review.
    from motet.core.mcp.stream_link_client import review_refusal

    refusal = review_refusal(str(motet.tenant_id or ""), service_id, tool_name)
    if refusal is not None:
        from motet.core.mcp.gallery import not_offered_answer

        logger.info("tool_execution_mcp_tool_not_offered", tool_name=data.tool_name, service_id=service_id,
                    tenant_id=motet.tenant_id)
        return not_offered_answer(data.tool_name, refusal)

    # Check service credentials before execution (ADR-0057)
    logger.debug("tool_execution_checking_auth",
                tool_name=data.tool_name,
                service_id=service_id,
                principal_id=motet.principal_id or "None",
                tenant_id=motet.tenant_id or "None",
                project_id=motet.project_id or "None",
                task_id=motet.task_id,
                conversation_id=motet.conversation_id)
    auth_result, entry_revision = _entry_for_call(service_id, motet)
    if auth_result:
        logger.warning("tool_execution_auth_required",
                        tool_name=data.tool_name,
                        service_id=service_id,
                        principal_id=motet.principal_id or "None",
                        tenant_id=motet.tenant_id or "None",
                        project_id=motet.project_id or "None",
                        reason="Token lookup failed - check if principal_id/tenant_id are set correctly")
        return auth_result
    
    params = dict(data.parameters or {})

    # The server's own time limit (its server.yaml), else the MCP default.
    timeout_seconds = _get_mcp_tool_timeout(data.tool_name, service_id, motet)
    
    # Use MotetMCPClient.call_tool() - synchronous, replaces 300+ lines of manual Redis code
    from motet.core.mcp.client import get_motet_mcp_client
    
    motet_mcp_client = get_motet_mcp_client()
    
    try:
        # Call tool through MotetMCPClient with context (synchronous for workers)
        result = motet_mcp_client.call_tool(
            service_id=service_id,
            tool_name=tool_name,
            params=params,
            conversation_id=motet.conversation_id,
            task_id=motet.task_id,
            tenant_id=motet.tenant_id,
            principal_id=motet.principal_id,  # Required for USER visibility services like google_workspace
            project_id=motet.project_id,  # Required for PROJECT visibility services
            timeout_seconds=int(timeout_seconds),
            # The entry this seat checked: an instance built from another revision does not serve the call.
            entry_revision=entry_revision or None,
        )
        
        logger.info("tool_execution_motet_mcp_success",
                   tool_name=data.tool_name)
        
        # Check if MCP server returned an auth error in its response (ADR-0057)
        auth_error_result = _check_mcp_result_for_auth_error(result, service_id, motet,
                                                             entry_revision=entry_revision)
        if auth_error_result:
            return auth_error_result
        
        # Return result (decorator will wrap in ADR-0029 format)
        return {
            'tool_name': data.tool_name,
            'result': result,
            'executed': True,
            'execution_method': 'motet_mcp_client'
        }
        
    except Exception as e:
        logger.error("tool_execution_motet_mcp_failed",
                    error=str(e),
                    tool_name=data.tool_name,
                    exc_info=True)
        refused_reply = _dead_credential_in_error(e, service_id, motet, entry_revision=entry_revision)
        if refused_reply is not None:
            return refused_reply
        # No instance is started for an entry it may not use (a use switched off or a
        # token that died since this seat last asked): answer the state, not its error.
        refused = _auth_required_after_failure(service_id, motet)
        if refused is not None:
            return refused
        # Re-raise to let decorator handle error response
        raise


def _check_mcp_service_auth(service_id: str, motet: MotetContext) -> Optional[Dict[str, Any]]:
    """Whether an MCP call needs the caller's own account first: None to go ahead, else an ``auth_required``
    answer (``_entry_for_call`` without the revision)."""
    return _entry_for_call(service_id, motet)[0]


def _entry_for_call(service_id: str, motet: MotetContext) -> "tuple[Optional[Dict[str, Any]], str]":
    """
    Whether an MCP call needs the caller's own account first: (None to go ahead, else an ``auth_required``
    answer; the revision of the entry the call may use, "" when the server acts as no person).

    The revision goes with the call (``MCPRequestMessage.entry_revision``),
    so it is served only by an instance started from that entry.

    A server that acts as each caller (``person_entry``: ``auth.from:
    person``, or an ``oauth2`` server's sign-in) uses that person's lockbox
    entry. The lockbox says whether this server could use it now
    (``Lockbox.state``, which a seat asks the API: the state and nothing
    secret, so no token reaches a worker seat). Any state but ``connected``
    is answered with ``auth_required`` and the state: the caller connects,
    allows or reconnects. A server that acts as no person is not checked.

    A vault that cannot be read raises (``VaultUnavailable``): an outage
    never sends a person to sign in again.
    """
    try:
        # The tenant's installed server answers (a seat reads its tenant's installs, never the platform's).
        from motet.core.security.vault_mcp_integration import get_service_auth_config, person_entry

        auth_config = get_service_auth_config(service_id, motet.tenant_id)
        entry = person_entry(service_id, auth_config)
        if not entry:
            return None, ""  # no auth, or a key the organization set: not the caller's to give
        state = _person_entry_state(service_id, entry, motet)
        if state is None or state.state == "connected":
            return None, str(getattr(state, "revision", "") or "")
        logger.info("mcp_service_auth_required", service_id=service_id, entry=entry, state=state.state,
                    reason=state.reason, principal_id=motet.principal_id, tenant_id=motet.tenant_id,
                    project_id=motet.project_id)
        return _auth_required(service_id, auth_config or {}, entry, state.state, reason=state.reason), ""
    except VaultUnavailable:
        # Never "no entry" and never "go ahead": the call fails as an outage.
        logger.error("mcp_service_auth_check_vault_unavailable", service_id=service_id)
        raise
    except Exception as e:
        # The entry is read again when the instance is started, which refuses what it may not use.
        logger.warning("mcp_service_auth_check_failed", service_id=service_id, error=str(e),
                       error_type=type(e).__name__)
        return None, ""


def _dead_credential_in_error(error: BaseException, service_id: str, motet: MotetContext, *,
                              entry_revision: str = "") -> Optional[Dict[str, Any]]:
    """A call the server answered with an error that says the credential is dead: the reconnect answer, else None.

    A remote server answers a dead token as a JSON-RPC error (its bridge's
    ``the server answered 401 ...``), not as a tool result. The entry is
    marked exactly as a refused result's is. Any other error is the call's
    own failure.
    """
    from motet.core.mcp.client import MCPToolError

    if not isinstance(error, MCPToolError) or not any(p in str(error).lower() for p in _DEAD_CREDENTIAL_PATTERNS):
        return None
    return _check_mcp_result_for_auth_error(
        {"isError": True, "content": [{"type": "text", "text": str(error)}]}, service_id, motet,
        entry_revision=entry_revision)


def _auth_required_after_failure(service_id: str, motet: MotetContext) -> Optional[Dict[str, Any]]:
    """After a failed call: the ``auth_required`` answer when the caller's entry cannot be used now, else None.

    Asks the lockbox afresh (this seat's kept state is dropped first).
    Never raises: the call's own failure is what is reported otherwise.
    """
    try:
        from motet.core.security.lockbox import entry_vault_id, get_lockbox
        from motet.core.security.vault_mcp_integration import get_service_auth_config, person_entry

        auth_config = get_service_auth_config(service_id, motet.tenant_id)
        entry = person_entry(service_id, auth_config)
        if not entry or not motet.tenant_id or not motet.principal_id:
            return None
        vault = get_lockbox().vault
        for project in (motet.project_id or "default", None):
            vault.evict_credential(entry_vault_id(entry, motet.tenant_id, motet.principal_id, project))
        state = _person_entry_state(service_id, entry, motet)
        if state is None or state.state == "connected":
            return None
        return _auth_required(service_id, auth_config or {}, entry, state.state, reason=state.reason)
    except Exception as exc:
        logger.warning("mcp_auth_state_after_failure_unknown", service_id=service_id, error=str(exc),
                       error_type=type(exc).__name__)
        return None


def _person_entry_state(service_id: str, entry: str, motet: MotetContext) -> Any:
    """What the lockbox says about the caller's entry for this server (``Lockbox.state``)."""
    from motet.core.security.lockbox import get_lockbox
    from motet.core.security.lockbox_uses import mcp_consumer
    from motet.core.utils.async_helpers import run_async_safe

    return run_async_safe(get_lockbox().state(entry, motet.tenant_id, motet.project_id, motet.principal_id,
                                              mcp_consumer(service_id)))


def _auth_required(service_id: str, auth_config: Dict[str, Any], entry: str, state: str, *, reason: str = "",
                   original_error: str = "") -> Dict[str, Any]:
    """The ``auth_required`` answer for one state of the caller's entry: what is missing and the one action that fixes it.

    ``kind`` says how the entry is made (``sign_in`` or ``token``).
    ``authorization_endpoint`` starts a sign-in, ``entry_endpoint`` takes a
    token and ``allow_endpoint`` allows this server in the caller's project.
    """
    from motet.core.security.lockbox_uses import mcp_consumer

    from motet.core.commands.context import get_motet_context_optional
    from motet.core.security.lockbox import sign_in_provider

    motet = get_motet_context_optional()
    display_name = _service_display_name(service_id, auth_config, entry, getattr(motet, "tenant_id", None))
    sign_in = str(auth_config.get("type") or "") == "oauth2"
    # Who the entry signs in with is its service's: its definition's, or a remote server's own record.
    signs_in_with = (sign_in_provider(entry, getattr(motet, "tenant_id", None)) if sign_in else None) or {}
    provider = signs_in_with.get("provider") or auth_config.get("provider", service_id)
    auth_url = signs_in_with.get("auth_url") or None
    if state == "needs_consent":
        message = f"{display_name} is connected. Allow this tool to use it in this project to continue."
    elif state == "needs_reconnect":
        message = f"{display_name} needs reconnecting: it stopped working. Reconnect it to continue."
    elif state == "not_a_person":
        message = f"{display_name} acts as the person who calls it, and this call runs as no person."
    elif sign_in:
        message = f"{display_name} requires authorization to continue."
    else:
        message = (f"{display_name} needs a token of your own to continue. Connect it from this prompt or "
                   f"in your lockbox, then try again.")
    from motet.core.commands.builtin.auth_handler import auth_card_fields

    # The card's fields are filled by the one function every later hop uses, so the frame carries what is said here.
    card = auth_card_fields({
        'service_id': service_id, 'display_name': display_name, 'message': message, 'state': state,
        'entry': entry, 'kind': "sign_in" if sign_in else "token", 'consumer': mcp_consumer(service_id),
        'reason': reason, 'required_scopes': list(signs_in_with.get("scopes") or []),
    })
    # No top-level 'status' key: the decorator would return it as it is, unwrapped.
    answer: Dict[str, Any] = {
        'tool_name': f"mcp.{service_id}.*",
        'auth_required': True,
        'provider': provider,
        **card,
        'auth_url': auth_url,
        'executed': False,
        'execution_method': 'auth_required',
    }
    if not reason:
        del answer['reason']
    if original_error:
        answer['original_error'] = original_error[:500]
    return answer


def _service_display_name(service_id: str, auth_config: Optional[Dict[str, Any]], entry: str = "",
                          tenant_id: Optional[str] = None) -> str:
    """The name a connect prompt shows: the title of the service definition of the entry the server uses (the one
    name the Lockbox, the card and the Services page show for it), else the server's ``auth.display_name``, else
    ``service_id`` title-cased."""
    from motet.core.security.lockbox_services import service_definition

    template = service_definition(entry, tenant_id) if entry else None
    if template is not None:
        return template.title
    if auth_config and auth_config.get("display_name"):
        return str(auth_config["display_name"])
    return service_id.replace("_", " ").replace("-", " ").title()


def _check_mcp_result_for_auth_error(
    result: Any,
    service_id: str,
    motet: MotetContext,
    *,
    entry_revision: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Check if MCP server returned an authentication error in its response (ADR-0057).
    
    MCP servers may return auth errors in their response content even if the
    tool call technically succeeded. This function detects these errors and
    converts them to auth_required responses.
    
    Common auth error patterns:
    - Google Workspace: "Authentication error occurred for {session_id}"
    - GitHub: "Bad credentials" or "401 Unauthorized"
    - Slack: "invalid_auth" or "not_authed"
    
    Args:
        result: MCP tool result (may have content array with error messages)
        service_id: MCP service identifier
        motet: MotetContext for context info
        
    Returns:
        None if no auth error detected
        Dict with auth_required status if auth error found
    """
    if not result:
        return None
    
    # Check for isError flag in result
    is_error = False
    error_text = ""
    
    if isinstance(result, dict):
        is_error = result.get("isError", False)
        
        # Extract error text from content array
        content = result.get("content", [])
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text", "")
                    if text:
                        error_text = text
                        break
        elif isinstance(content, str):
            error_text = content
    
    if not is_error or not error_text:
        return None
    
    # Check for auth-related error patterns
    auth_error_patterns = [
        # Google Workspace patterns
        "authentication error",
        "please try running `start_google_auth`",
        "reauthenticate",
        "token has been expired or revoked",
        "invalid_grant",
        "unauthorized",
        # GitHub patterns
        "bad credentials",
        "401 unauthorized",
        "requires authentication",
        # Slack patterns
        "invalid_auth",
        "not_authed",
        "token_revoked",
        # Generic patterns
        "access denied",
        "permission denied",
        "auth failed",
        "authentication failed",
        "authorization failed",
    ]
    
    error_lower = error_text.lower()
    is_auth_error = any(pattern in error_lower for pattern in (*auth_error_patterns, *_DEAD_CREDENTIAL_PATTERNS))
    
    if not is_auth_error:
        return None
    
    logger.info("mcp_result_auth_error_detected",
               service_id=service_id,
               error_text=error_text[:200])
    
    from motet.core.security.vault_mcp_integration import get_service_auth_config, person_entry

    auth_config = get_service_auth_config(service_id, motet.tenant_id) or {}
    entry = person_entry(service_id, auth_config)
    if not entry:
        return None  # the server acts as no person: there is nothing for the caller to reconnect
    dead = any(pattern in error_lower for pattern in _DEAD_CREDENTIAL_PATTERNS)
    sign_in = str(auth_config.get("type") or "") == "oauth2"
    if not dead and not sign_in:
        # A refusal that is the token's reach, not its life (a 403, a missing permission): the reply stands.
        return None
    if dead and not _mark_entry_refused(service_id, entry, motet, entry_revision=entry_revision):
        # The entry is no longer the one this call was sent with: the reply is about the old one, so the
        # current one is not marked and the caller is not told to reconnect.
        name = _service_display_name(service_id, auth_config, entry, motet.tenant_id)
        return {
            'tool_name': f"mcp.{service_id}.*",
            'result': {"isError": True, "content": [{"type": "text", "text": (
                f"{name}'s entry in the Lockbox changed while this call ran, so the answer came from the entry "
                f"as it was before. Call the tool again.")}]},
            'executed': True,
            'execution_method': 'motet_mcp_client',
        }
    return _auth_required(service_id, auth_config, entry, "needs_reconnect", reason="validation_failed",
                          original_error=error_text)


# A server's reply that says the credential itself is dead (not that it lacks a permission).
_DEAD_CREDENTIAL_PATTERNS = (
    "bad credentials", "401 unauthorized", "requires authentication", "token has been expired or revoked",
    "invalid_grant", "invalid_auth", "not_authed", "token_revoked", "authentication error", "reauthenticate",
    "the server answered 401",  # a remote server's HTTP refusal, as its bridge words it
)


def _mark_entry_refused(service_id: str, entry: str, motet: MotetContext, *, entry_revision: str = "") -> bool:
    """Mark the caller's entry as needing reconnect after its server's reply refused the credential.

    The mark goes in the organization's reconnect index for the entry the
    project uses (its own, or the one for every project), and this seat's
    kept state for it is dropped, so the next call is answered Reconnect.
    Never raises: the call is answered ``auth_required`` either way.

    False, and nothing is marked, when the entry is no longer the one the
    call was sent with (``entry_revision``, asked afresh): the reply was
    about the entry as it was, and says nothing of the current one.
    """
    try:
        from motet.core.security import connection_health
        from motet.core.security.lockbox import entry_vault_id, get_lockbox

        vault = get_lockbox().vault

        def _drop_kept_state() -> None:
            for project in (motet.project_id or "default", None):
                vault.evict_credential(entry_vault_id(entry, motet.tenant_id, motet.principal_id, project))

        _drop_kept_state()  # ask afresh: the entry may have changed since this seat last asked
        state = _person_entry_state(service_id, entry, motet)
        current = str(getattr(state, "revision", "") or "")
        if entry_revision and current and current != entry_revision:
            logger.info("mcp_entry_not_marked_entry_changed", service_id=service_id, entry=entry,
                        state=getattr(state, "state", ""), principal_id=motet.principal_id,
                        tenant_id=motet.tenant_id)
            return False
        segment = getattr(state, "segment", "") or ""
        if not segment:
            return True
        connection_health.mark_needs_reconnect(motet.tenant_id, entry, segment, motet.principal_id,
                                               reason=connection_health.REASON_VALIDATION_FAILED)
        _drop_kept_state()
        logger.info("mcp_entry_marked_after_refused_reply", service_id=service_id, entry=entry, segment=segment,
                    principal_id=motet.principal_id, tenant_id=motet.tenant_id)
    except Exception as exc:
        logger.warning("mcp_entry_mark_failed", service_id=service_id, entry=entry, error=str(exc),
                       error_type=type(exc).__name__)
    return True


def _execute_mcp_tool(data: ToolExecutionData, motet: MotetContext) -> Dict[str, Any]:
    """An MCP tool's call; a server the organization has not installed is answered as such (nothing was sent)."""
    from motet.core.mcp.client import ServerNotInstalled

    try:
        return _execute_mcp_tool_via_motet(data, motet)
    except ServerNotInstalled:
        from motet.core.mcp.gallery import disabled_answer, not_installed_answer

        if _server_is_disabled(data.tool_name, getattr(motet, "tenant_id", None)):
            logger.info("tool_execution_mcp_server_disabled", tool_name=data.tool_name)
            return disabled_answer(data.tool_name)
        logger.info("tool_execution_mcp_server_not_installed", tool_name=data.tool_name)
        return not_installed_answer(data.tool_name, getattr(motet, "tenant_id", None))


def _server_is_disabled(tool_name: str, tenant_id: Optional[str]) -> bool:
    """Whether the tool's server is one the organization's admin turned off (a disabled server is not offered as
    installed). A read that fails answers False: the call is then answered as not installed."""
    from motet.core.mcp.server_control import disabled_servers

    parts = str(tool_name or "").split(".", 2)
    try:
        return len(parts) > 1 and parts[1] in disabled_servers(tenant_id)
    except Exception as exc:
        logger.warning("tool_execution_disabled_servers_unread", tool_name=tool_name, tenant_id=tenant_id,
                       error=str(exc), error_type=type(exc).__name__)
        return False


def _execute_regular_tool(data: ToolExecutionData, motet: MotetContext, stack: Any) -> Dict[str, Any]:
    """Execute tool using the traditional tool registry approach."""
    try:
        tool_registry = getattr(stack, 'tool_registry', None)
        if not tool_registry:
            raise ValueError("Tool registry not available in stack")
        
        logger.debug("tool_execution_registry_info",
                    registry_tool_count=len(tool_registry.list_items()),
                    tool_name=data.tool_name)
        
        # Get the tool from registry
        tool_info = tool_registry.get(data.tool_name)
        if not tool_info:
            from motet.core.bundles.bundle_reload import load_failure_error

            # A tool of a bundle this worker failed to load: the caller gets the load's reason.
            failed = load_failure_error(data.tool_name, "core.tool_execution")
            if failed is not None:
                logger.error("tool_bundle_load_failed", tool_name=data.tool_name, bundle_id=failed.bundle_id,
                             bundle_version=failed.bundle_version, worker_id=failed.worker_id, reason=failed.reason)
                raise failed
            available_tools = list(tool_registry.list_items().keys())
            raise ValueError(f"Tool '{data.tool_name}' not found in registry. Available: {available_tools[:10]}...")
        
        # Per-execution identity stays on MotetContext (task-local).
        # Do not setattr conversation/task/schedule fields onto this
        # process-wide stack — concurrent tool_execution commands share it.
        from motet.core.tools.registry import set_runtime_stack
        set_runtime_stack(stack)
        
        # Execute the tool directly through the registry
        logger.info("tool_execution_executing_regular_tool",
                   tool_name=data.tool_name,
                   parameters=content_shape(data.parameters),
                   project_id=motet.project_id,
                   tenant_id=motet.tenant_id,
                   conversation_id=motet.conversation_id)
        
        try:
            result = tool_registry._execute_tool_only(
                name=data.tool_name,
                params=data.parameters,
            )
        finally:
            set_runtime_stack(None)
        
        logger.info("tool_execution_regular_tool_success",
                   tool_name=data.tool_name)
        
        # Return result (decorator will wrap in ADR-0029 format)
        return {
            'tool_name': data.tool_name,
            'result': result,
            'executed': True
        }
        
    except Exception as e:
        logger.error("tool_execution_regular_tool_failed",
                    error=str(e),
                    tool_name=data.tool_name,
                    exc_info=True)
        raise


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="List tools available on this worker from the tool registry, with names, categories, and descriptions.",
    timeout_seconds=30,
)
def tool_list(data: ToolListData) -> Dict[str, Any]:
    """
    List all available tools from the worker's tool registry.
    
    This ensures tool listing happens in the worker process that has access
    to the shared memory tool registry with all registered tools (including MCP tools).
    
    Args:
        data: ToolListData (empty, no parameters needed)
        motet: MotetContext for resource access
    
    Returns:
        Dict with list of all available tools and their metadata
    """

    motet = get_motet_context()

    try:
        stack = motet.stack
        if not stack:
            raise ValueError("Stack not available in motet context")
        
        # Get the worker's tool registry (should have all tools including MCP)
        tool_registry = getattr(stack, 'tool_registry', None)
        if not tool_registry:
            raise ValueError("Tool registry not available in stack")
        
        logger.info("tool_list_registry_info",
                   registry_tool_count=len(tool_registry.list_items()))
        
        # Get all tools from the registry
        all_tools = tool_registry.list_items()
        
        # Convert tools to serializable format
        serialized_tools = []
        for tool_name, tool_info in all_tools.items():
            # Handle schema serialization - convert Pydantic models to dicts
            schema = None
            if hasattr(tool_info, 'tool_schema') and tool_info.tool_schema is not None:
                try:
                    # If it's a Pydantic model, convert to dict
                    if hasattr(tool_info.tool_schema, 'model_dump'):
                        # Pydantic model class - create an instance and convert to dict
                        try:
                            # Try to create an instance with empty parameters
                            instance = tool_info.tool_schema()
                            schema = instance.model_dump(mode='json')
                        except (TypeError, ValueError):
                            # If that fails, try to get the schema from the model
                            if hasattr(tool_info.tool_schema, 'model_json_schema'):
                                schema = tool_info.tool_schema.model_json_schema()
                            else:
                                schema = None
                    elif hasattr(tool_info.tool_schema, 'dict'):
                        schema = tool_info.tool_schema.dict()
                    elif isinstance(tool_info.tool_schema, dict):
                        schema = tool_info.tool_schema
                    else:
                        # Try to convert to dict using json.dumps/json.loads
                        schema = json.loads(json.dumps(tool_info.tool_schema, default=str))
                except Exception as e:
                    logger.warning("tool_list_schema_serialization_failed",
                                  tool_name=tool_name,
                                  error=str(e))
                    schema = None
            
            tool_data = {
                'name': tool_name,
                'description': tool_info.description if hasattr(tool_info, 'description') else '',
                'schema': schema,
                'category': tool_info.category if hasattr(tool_info, 'category') else 'unknown',
                'keywords': tool_info.keywords if hasattr(tool_info, 'keywords') else [],
                'data_types': tool_info.data_types if hasattr(tool_info, 'data_types') else [],
                'priority': tool_info.priority if hasattr(tool_info, 'priority') else 10,
                'cost_class': tool_info.cost_class if hasattr(tool_info, 'cost_class') else 'medium'
            }
            serialized_tools.append(tool_data)
        
        logger.info("tool_list_success",
                   total_tools=len(serialized_tools))
        
        return {
            'tools': serialized_tools,
            'total_tools': len(serialized_tools)
        }
        
    except Exception as e:
        logger.error("tool_list_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                    exc_info=True)
        raise


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Semantically discover relevant tools for a natural-language query using hybrid embedding and keyword search.",
    timeout_seconds=30,
)
def tool_discovery(data: ToolDiscoveryData) -> Dict[str, Any]:
    """
    Discover relevant tools for a query via embedding search (ADR-0051 / ADR-0074).

    Runs on a worker that holds the tool registry and FunctionDiscoveryVectorStore.
    Returns ranked ToolCandidate payloads only — no native function-calling path.

    Args:
        data: ToolDiscoveryData with content, context_type, max_tools, etc.

    Returns:
        Dict with serializable candidates, registry_tool_count, and discovery_context.
        Registered as core.tool_discovery / tool_discovery.
    """

    motet = get_motet_context()

    try:
        stack = motet.stack
        if not stack:
            raise ValueError("Stack not available in motet context")

        # Worker registry (built-in + MCP tools) for optional candidate enrichment
        tool_registry = getattr(stack, 'tool_registry', None)
        if not tool_registry:
            raise ValueError("Tool registry not available in stack")

        logger.info("tool_discovery_starting",
                   registry_tool_count=len(tool_registry.list_items()),
                   content=content_shape(data.content),
                   max_tools=data.max_tools)

        # Normalize history for the vector store (BaseCommandData may already yield Messages)
        conversation_messages: List[Message] = []
        if data.conversation_history:
            for msg_data in data.conversation_history:
                if isinstance(msg_data, Message):
                    conversation_messages.append(msg_data)
                elif isinstance(msg_data, dict):
                    conversation_messages.append(Message(
                        role=msg_data.get('role', 'user'),
                        content=msg_data.get('content', '')
                    ))

        function_discovery_store = getattr(motet, 'function_discovery_store', None)
        discovery_service = ToolDiscoveryService(
            tool_registry=tool_registry,
            function_discovery_store=function_discovery_store,
        )

        candidates: List[ToolCandidate] = discovery_service.discover_tools(
            content=data.content,
            context_type=data.context_type,
            max_tools=data.max_tools,
            conversation_history=conversation_messages or None,
        )

        logger.info("tool_discovery_completed",
                   candidates_found=len(candidates),
                   content=content_shape(data.content),
                   discovery_method="embedding")

        # Convert candidates to serializable format (omit full RegisteredTool objects)
        serialized_candidates: List[Dict[str, Any]] = []
        for candidate in candidates:
            candidate_data: Dict[str, Any] = {
                'name': candidate.name,
                'parameters': candidate.parameters,
                'confidence': candidate.confidence,
                'reasoning': candidate.reasoning,
                'discovery_method': candidate.discovery_method,
                'tool_info': None,
            }

            if candidate.tool_info is not None:
                candidate_data['tool_info'] = {
                    'name': getattr(candidate.tool_info, 'name', candidate.name),
                    'description': getattr(candidate.tool_info, 'description', ''),
                    'category': getattr(candidate.tool_info, 'category', None),
                }

            serialized_candidates.append(candidate_data)

        context_value = (
            data.context_type.value
            if hasattr(data.context_type, 'value')
            else str(data.context_type)
        )

        return {
            'candidates': serialized_candidates,
            'registry_tool_count': len(tool_registry.list_items()),
            'discovery_context': context_value,
            'discovery_method': 'embedding',
        }

    except Exception as e:
        logger.error("tool_discovery_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                    content=content_shape(data.content),
                    exc_info=True)
        raise



__all__ = [
    # Decorated commands (ADR-0030)
    "tool_execution",
    "tool_list",
    "tool_discovery",
    # Data classes
    "ToolExecutionData",
    "ToolListData",
    "ToolDiscoveryData",
]
