"""
Motet - Conversation Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Distributed commands for conversation list, get, clear, and register.
    Used by the Conversations API (thin HTTP layer) and callable from CLI or other services.
    Tenant/principal come from MotetContext (set by API when invoking).
    conversation_get reads a page of the conversation's turns (newest page
    first, ``page_size`` turns, 50 unless set) from its turns index and
    returns ``next_cursor`` for the page before; a cursor no page returned
    raises ``ValueError``. The newest page also carries the messages of a turn
    that waits (``conversations.waiting_turns``).
    conversation_get raises ``RecordUnreadable`` when a stored transcript row
    does not decrypt (the API answers ``record_unreadable``) and re-raises
    any other history read failure; it never answers a failed read with an
    empty history. conversation_get returns the conversation's summary (``text``,
    ``sentences`` with the fact ids each states, ``summarized_at``) read
    from its one summary row, or None before the conversation has gone
    quiet, with summaries off, or after "don't remember this chat".
    conversation_clear also deletes
    isolated descendants of the conversation (spawn children and
    workflow conversation_scope children), found by merging the lineage children index
    with the registry's durable parent_conversation_id rows. A descendant
    no one owns (a workflow's isolated conversation) is cleared with it; one
    another principal owns is skipped.
    Clearing a conversation also deletes what it stored for its turns
    (offloaded tool arguments, tool results that are not files, and what was
    derived from them). The files it made (screenshots, generated images,
    files tools wrote) stay with the person's files unless ``delete_files``
    asks for them too; files uploaded in it always stay.
    It discards the workspaces of every conversation it deletes (the
    conversation workspace and each skill's, seat and volume) on the
    platform (``core.discard_conversation_workspaces``), and the MCP server
    seats started for them (an instance scoped to the conversation, running
    or hibernated, with its warm snapshot: a browser's pages, cookies and
    sessions). Their tombstones are written before anything is deleted, so
    no workspace is made for them again and a workspace discard that fails
    is logged and retried by the idle pass; an MCP server seat discard that
    fails is logged at error with the seat; a tombstone that cannot be
    written fails the delete.
    It also appends a tombstone for its activity record entries
    (``motet.core.activity.record.forget``), applied by the ingest after
    what was recorded before it.
    An id no one owns was never created: conversation_get answers it with
    ``found: false`` and empty history, conversation_clear and
    conversation_rename raise ``ConversationNotFound``.

Dependencies:
    - conversation_registry (sync): list_conversations_sync, register_or_touch_conversation_sync, remove_conversation_sync
    - motet.command / decorator: get_motet_context
    - command_data_classes: ListConversationsData, GetConversationData,
    StartConversationData, ClearConversationData, RegisterConversationData
    - motet.memory (MemoryManager.conversation_summary): the conversation's summary row
    - motet.core.artifacts.deletion (delete_conversation_artifacts): what a cleared conversation stored, and its files when asked
    - motet.core.distributed.seats.workspace_tombstones (mark_conversations_deleted): the deleted conversations' marks
    - motet.core.execution.workspace_seat_client (discard_conversation_workspaces): their workspaces and MCP server
      seats, on the platform

Usage:
    from motet.core.commands.builtin.conversation import conversations_list, conversation_get
    from motet.core.workers import global_invoker
    cmd = conversations_list(task_id="...", conversation_id="", data=ListConversationsData(), tenant_id="t1", principal_id="p1")
    result = global_invoker.execute_command(cmd)
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog

from motet import motet
from motet.core.commands.decorator import get_motet_context
from motet.core.commands.utils import require_context_identity
from motet.core.commands.command_data_classes import (
    ListConversationsData,
    GetConversationData,
    StartConversationData,
    ClearConversationData,
    RegisterConversationData,
    UpdateConversationTitleData,
)
from motet.core.commands.open_to import OpenTo
from motet.core.agents import resolve_agent_id
from motet.core.security.record_errors import RecordUnreadable
from motet.core.conversations.ownership import (
    ConversationAccessDenied,
    authorize_conversation_access_sync,
    delete_conversation_owner_sync,
    get_conversation_owner_sync,
    require_conversation_exists_sync,
)
from motet.core.conversations.lineage import (
    forget_conversation_lineage_sync,
    list_descendant_conversations_sync,
)
from motet.core.conversations.registry import (
    list_conversations_sync,
    list_descendant_conversations_from_registry_sync,
    register_or_touch_conversation_sync,
    remove_conversation_sync,
)

logger = structlog.get_logger(__name__)


def _require_conversation_identity(operation: str) -> tuple[str, str, str]:
    """Require project/tenant/principal identity from MotetContext for user-scoped operations."""
    motet = get_motet_context()
    project_id, tenant_id, principal_id = require_context_identity(
        motet,
        operation=operation,
        error_template="{field} is required for {operation}",
    )
    return project_id, tenant_id, principal_id


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="List conversations for the current user and tenant, for browsing or picking a chat history.",
    timeout_seconds=30,
)
def conversations_list(data: ListConversationsData) -> Dict[str, Any]:
    """
    List conversations for the principal in the tenant (from motet context).
    ADR-0083: filters by agent_id and optional surface_id; returns scope fields in each item.
    Returns list of {id, title, created_at, updated_at, agent_id?, surface_id?,
    turn_agent_id?, parent_conversation_id?} sorted by updated_at desc.
    """
    project_id, tenant_id, principal_id = _require_conversation_identity("conversations_list")
    # Resolve agent_id to qualified form so filter matches registry (ADR-0083); None/empty -> core.default.
    effective_agent_id = resolve_agent_id(data.agent_id)
    convs = list_conversations_sync(
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        limit=data.limit,
        agent_id=effective_agent_id,
        surface_id=data.surface_id,
    )
    return {"conversations": convs}


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Fetch one conversation's transcript and metadata by conversation id.",
    timeout_seconds=30,
)
def conversation_get(data: GetConversationData) -> Dict[str, Any]:
    """
    Get one conversation: a page of its history from canonical conversation_transcript
    memories (rendered as prepare_context replays them) plus memory count. The
    newest ``page_size`` turns without ``cursor``; with it, the turns before
    the page that returned it. ``next_cursor`` reads the page before this one,
    None at the conversation's start. A turn that waits for an approval or a
    client's tool has stored no row: its messages, and what the agent wrote
    before it stopped, are on the newest page from its checkpoint. Memory count is
    the conversation index size and does not decrypt payloads. ``counts.vector``
    stays 0 on this path (no Search).
    History items include attachments (artifact_id, content_type, etc.) when the
    message has media content_parts so the UI can display images and other artifacts.
    Assistant items may include thinking_text when provider reasoning was stored,
    tool_summaries (name, status, preview) when tools ran, cost_usd when
    the loop recorded a priced estimate, history_sent (how much of the
    conversation the model was sent), and spawn_children when this turn
    created isolated child conversations. Spawn cards include each child's
    thinking and tool summaries from the child transcript when the parent
    pointer omitted them. Isolated children include parent_conversation_id
    from the registry row. ``summary`` is the conversation's summary for its
    owner (``text``, ``sentences`` [{``text``, ``fact_ids``}],
    ``summarized_at``), or None when it has none; one row read by id.
    """
    motet = get_motet_context()
    project_id, tenant_id, principal_id = _require_conversation_identity("conversation_get")
    conversation_id = data.conversation_id
    # Issue #139: reject cross-principal transcript reads. Unclaimed ids that are
    # not in this principal's registry are treated as not-found (empty history)
    # so clients can probe freshly minted ids without a 403.
    try:
        authorize_conversation_access_sync(
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            conversation_id=conversation_id,
            bind_if_unclaimed=False,
        )
    except ConversationAccessDenied:
        if get_conversation_owner_sync(project_id, tenant_id, conversation_id) is None:
            return {
                "conversation_id": conversation_id,
                "found": False,
                "history": [],
                "next_cursor": None,
                "counts": {"memory": 0, "vector": 0},
                "summary": None,
            }
        raise

    hist: List[Dict[str, Any]] = []
    next_cursor = None

    if motet.memory:
        from motet.core.conversations.transcript_replay import (
            get_conversation_page, message_to_history_item, parse_page_cursor,
        )

        # A cursor no page returned is the caller's mistake, not a failed read.
        parse_page_cursor(data.cursor)
        try:
            from motet.core.conversations.children import hydrate_spawn_children
            from motet.core.conversations.waiting_turns import with_waiting_turns

            page, next_cursor = get_conversation_page(motet, conversation_id, cursor=data.cursor,
                                                      page_turns=data.page_size)
            if data.cursor is None:  # a turn that waits has stored no row yet
                page = with_waiting_turns(page, tenant_id=tenant_id, project_id=project_id,
                                          principal_id=principal_id, conversation_id=conversation_id)
            for created_at, msg in page:
                item = message_to_history_item(msg, created_at)
                if item is None:
                    continue
                kids = item.get("spawn_children")
                if kids:
                    item["spawn_children"] = hydrate_spawn_children(motet, kids)
                hist.append(item)
        except RecordUnreadable:
            # A stored row that does not decrypt fails the read; it is never empty history.
            raise
        except Exception as e:
            # Any other failure fails the read too: an empty history would show
            # the person a chat whose turns look deleted.
            logger.error("recall_conversation_failed", conversation_id=conversation_id, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            raise

    summary = motet.memory.conversation_summary(conversation_id, motet_context=motet) if motet.memory else None

    mem = {"memory": 0, "vector": 0}
    stack = motet.stack if motet else None
    if stack:
        try:
            # The tenant's own store: the stack's is a template whose prefix is no tenant's.
            store = _tenant_memory_store(stack, project_id=project_id, tenant_id=tenant_id)
            if store is not None:
                mem["memory"] = int(store.conversation_index_count(conversation_id))
        except Exception as e:
            logger.warning("count_memory_failed", conversation_id=conversation_id, error=str(e))
        # Vector tag listing SCANs the index. Skip it on the history GET path so
        # clicking a chat does not saturate Valkey while the thread is loading.

    turn_agent_id = None
    parent_conversation_id = None
    links: Dict[str, Any] = {"started_from": None, "started": []}
    try:
        from motet.core.conversations.registry import get_conversation_sync

        row = get_conversation_sync(project_id, tenant_id, principal_id, conversation_id)
        if isinstance(row, dict):
            turn_agent_id = str(row.get("turn_agent_id") or "").strip() or None
            parent_conversation_id = str(row.get("parent_conversation_id") or "").strip() or None
            links = _started_links(project_id, tenant_id, principal_id, row)
    except Exception as e:
        logger.warning("conversation_registry_lookup_failed", conversation_id=conversation_id, error=str(e))

    return {
        "conversation_id": conversation_id,
        "history": hist,
        "next_cursor": next_cursor,
        "counts": mem,
        "summary": summary,
        "turn_agent_id": turn_agent_id,
        "parent_conversation_id": parent_conversation_id,
        **links,
    }


@motet.command(
    open_to=OpenTo.MEMBERS,
    description=(
        "Create the conversation a new-chat card offers, or find the one it already created: same project and "
        "agent, recording the conversation it was started from."
    ),
    timeout_seconds=30,
)
def conversation_start(data: StartConversationData) -> Dict[str, Any]:
    """
    The person's click on a card ``core.start_conversation`` showed. One card
    creates one conversation; a second click answers with the first. In mode
    ``discuss`` the brief is the new conversation's first message, labelled as
    notes an agent wrote, and nothing runs. In mode ``do`` nothing is written:
    the caller sends the brief as the person's message.

    Returns ``conversation_id``, ``created`` and ``agent_id``, or ``refused``
    with why there is no conversation.
    """
    from motet.core.conversations.started import CannotStart, start_from

    motet = get_motet_context()
    project_id, tenant_id, principal_id = _require_conversation_identity("conversation_start")
    require_conversation_exists_sync(project_id, tenant_id, data.conversation_id)
    authorize_conversation_access_sync(project_id=project_id, tenant_id=tenant_id, principal_id=principal_id,
                                       conversation_id=data.conversation_id, bind_if_unclaimed=False)
    try:
        return start_from(motet, project_id=project_id, tenant_id=tenant_id, principal_id=principal_id,
                          original_id=data.conversation_id, offer_id=data.offer_id, title=data.title,
                          brief=data.brief, mode=data.mode)
    except CannotStart as exc:
        return {"refused": str(exc)}


def _started_links(project_id: str, tenant_id: str, principal_id: str,
                   row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Where a conversation was started from, and which conversations its cards created."""
    from motet.core.conversations.registry import get_conversation_sync
    from motet.core.conversations.started import started_chats

    origin_id = str((row or {}).get("started_from") or "")
    origin = None
    if origin_id:
        held = get_conversation_sync(project_id, tenant_id, principal_id, origin_id)
        origin = {"conversation_id": origin_id, "title": (held or {}).get("title"), "exists": held is not None}
    return {"started_from": origin, "started": started_chats(project_id, tenant_id, principal_id, row)}


def _tenant_memory_store(stack: Any, *, project_id: str, tenant_id: str) -> Any:
    """The tenant's Redis memory store (the stack's client and keys, the tenant's prefix), or None."""
    from motet.core.memory.redis_store import RedisStore

    mem = getattr(stack, "memory", None)
    if isinstance(mem, RedisStore):
        return RedisStore(redis_client=mem._r, project_id=project_id, tenant_id=tenant_id,
                          encryption_service=mem._encryption_service)
    from motet.core.distributed.redis_manager import get_redis_manager

    return RedisStore(redis_client=get_redis_manager().get_sync_binary_client("memory_store"),
                      project_id=project_id, tenant_id=tenant_id)


def _clear_one_conversation(
    motet: Any,
    *,
    project_id: str,
    tenant_id: str,
    principal_id: str,
    conversation_id: str,
    delete_files: bool = False,
) -> Dict[str, int]:
    """Registry, ownership, scoped memory/vector, the turns' stored artifacts (and, with ``delete_files``, the
    files the chat made), and lineage rows for one id. A shelved conversation is put back first, so its rows are
    deleted the one way (raises when it cannot be)."""
    from motet.core.conversations.shelf import is_shelved, unshelve
    from motet.core.distributed.redis_manager import get_portal_redis_client

    if is_shelved(get_portal_redis_client("conversation_shelf"), tenant_id, project_id, conversation_id):
        unshelve(tenant_id, project_id, principal_id, conversation_id)
    remove_conversation_sync(
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        conversation_id=conversation_id,
    )
    delete_conversation_owner_sync(project_id, tenant_id, conversation_id)

    cleared = {"memory": 0, "vector": 0, "artifacts": 0}
    try:
        from motet.core.artifacts import get_artifact_store
        from motet.core.artifacts.deletion import delete_conversation_artifacts

        cleared["artifacts"], failed = delete_conversation_artifacts(
            get_artifact_store(), tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
            conversation_id=conversation_id, files=delete_files,
        )
        if failed:
            logger.warning("clear_artifacts_incomplete", conversation_id=conversation_id, failed=failed)
    except Exception as e:
        logger.warning("clear_artifacts_failed", conversation_id=conversation_id, error=str(e))
    stack = motet.stack if motet else None
    if stack:
        try:
            store = _tenant_memory_store(stack, project_id=project_id, tenant_id=tenant_id)
            if store is not None:
                cleared["memory"] = store.clear_conversation(conversation_id)
        except Exception as e:
            logger.warning("clear_memory_failed", conversation_id=conversation_id, error=str(e))
        try:
            if getattr(stack, "vector", None):
                cleared["vector"] = stack.vector.clear_all(  # type: ignore[attr-defined]
                    tenant_id=tenant_id, conversation_id=conversation_id,
                )
        except Exception as e:
            logger.warning("clear_vector_failed", conversation_id=conversation_id, error=str(e))

    # The activity record's entries for it: a tombstone the ingest applies after what was written before.
    from motet.core.activity.record import forget as forget_activity

    forget_activity(tenant_id, conversation_id=conversation_id)
    forget_conversation_lineage_sync(tenant_id=tenant_id, conversation_id=conversation_id)
    return cleared


def _discard_workspaces(*, tenant_id: str, conversation_ids: List[str], identity: Dict[str, str]) -> Dict[str, int]:
    """Discard the deleted conversations' workspaces and MCP server seats; how many of each went.

    A failure is logged at error: a workspace's is left to the idle pass, an MCP server seat's names the seat.
    """
    from motet.core.execution.workspace_seat_client import discard_conversation_workspaces

    try:
        answer = discard_conversation_workspaces(tenant_id=tenant_id, conversation_ids=conversation_ids,
                                                 identity=identity)
    except Exception as exc:  # the tombstones are written: the idle pass discards what is left
        logger.error("clear_workspaces_failed", tenant_id=tenant_id, conversation_ids=conversation_ids,
                     error_type=type(exc).__name__, error=str(exc), exc_info=True)
        return {"workspaces": 0, "mcp_server_seats": 0}
    if answer.get("errors"):
        logger.error("clear_workspaces_incomplete", tenant_id=tenant_id, conversation_ids=conversation_ids,
                     errors=answer["errors"])
    return {"workspaces": len(answer.get("discarded") or []),
            "mcp_server_seats": len(answer.get("mcp_server_seats_discarded") or [])}


@motet.command(
    open_to=OpenTo.MEMBERS,
    description=(
        "Delete a conversation and its isolated descendants: remove registry "
        "rows, clear scoped memory and vector entries, delete the files the "
        "chat made (tool results, screenshots, generated images) and discard its "
        "workspaces with their files and its MCP server seats; uploads stay."
    ),
    timeout_seconds=150,
)
def conversation_clear(data: ClearConversationData) -> Dict[str, Any]:
    """
    Clear a conversation and isolated descendants (spawn children,
    workflow conversation_scope children). In-thread panelists share this id and
    go away with its scoped memory. Deleting a child does not delete
    its parent or siblings.
    """
    motet = get_motet_context()
    conversation_id = data.conversation_id
    project_id, tenant_id, principal_id = _require_conversation_identity("conversation_clear")

    # An id no one owns was never created: not found, not denied.
    require_conversation_exists_sync(project_id, tenant_id, conversation_id)
    # Issue #139: authorize before clear_by_tag (tenant-shared memory).
    authorize_conversation_access_sync(
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        conversation_id=conversation_id,
        bind_if_unclaimed=False,
    )

    # Merge the lineage index (fast, 30-day TTL) with the durable registry
    # parent pointers so children still cascade after the index expires.
    descendant_ids = sorted(
        set(
            list_descendant_conversations_sync(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
            )
        )
        | set(
            list_descendant_conversations_from_registry_sync(
                project_id,
                tenant_id,
                principal_id,
                conversation_id,
            )
        )
    )
    child_ids: List[str] = []
    for child_id in descendant_ids:
        # A child no one owns (a workflow run's or step's isolated
        # conversation) was minted under this conversation: it goes with it.
        if get_conversation_owner_sync(project_id, tenant_id, child_id) is None:
            child_ids.append(child_id)
            continue
        try:
            authorize_conversation_access_sync(
                project_id=project_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                conversation_id=child_id,
                bind_if_unclaimed=False,
            )
        except ConversationAccessDenied:
            logger.warning(
                "conversation_clear_child_skipped",
                conversation_id=conversation_id,
                child_conversation_id=child_id,
            )
            continue
        child_ids.append(child_id)

    # Before anything goes: a delete that left no mark would leave workspaces nothing retries.
    from motet.core.distributed.seats.workspace_tombstones import mark_conversations_deleted

    deleted_ids = [*child_ids, conversation_id]
    mark_conversations_deleted(tenant_id, deleted_ids)

    # Its queued messages go first, so none starts a turn in a conversation that is going away.
    from motet.core.conversations.inbox import ConversationInbox

    for deleted_id in deleted_ids:
        ConversationInbox(tenant_id, deleted_id).forget()

    cleared = {"memory": 0, "vector": 0, "artifacts": 0}
    for child_id in child_ids:
        part = _clear_one_conversation(
            motet,
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            conversation_id=child_id,
            delete_files=data.delete_files,
        )
        for name in cleared:
            cleared[name] += int(part.get(name) or 0)

    part = _clear_one_conversation(
        motet,
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        conversation_id=conversation_id,
        delete_files=data.delete_files,
    )
    for name in cleared:
        cleared[name] += int(part.get(name) or 0)
    cleared.update(_discard_workspaces(
        tenant_id=tenant_id, conversation_ids=deleted_ids,
        identity={"project_id": project_id, "principal_id": principal_id},
    ))

    return {
        "conversation_id": conversation_id,
        "cleared": cleared,
        "child_conversation_ids": child_ids,
    }


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Register or touch a conversation in the registry so it exists and updated_at is current.",
    timeout_seconds=15,
)
def conversation_register(data: RegisterConversationData) -> Dict[str, Any]:
    """
    Register or touch a conversation in the registry (ensure it exists, update updated_at).
    """
    project_id, tenant_id, principal_id = _require_conversation_identity("conversation_register")

    # Issue #139: do not let a foreign principal adopt another principal's id
    # into their registry list.
    authorize_conversation_access_sync(
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        conversation_id=data.conversation_id,
        bind_if_unclaimed=True,
    )

    register_or_touch_conversation_sync(
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        conversation_id=data.conversation_id,
        title=data.title,
        agent_id=data.agent_id,
        surface_id=data.surface_id,
    )
    return {"conversation_id": data.conversation_id, "registered": True}


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Rename a conversation by updating its display title in the registry.",
    timeout_seconds=15,
)
def conversation_rename(data: UpdateConversationTitleData) -> Dict[str, Any]:
    """
    Rename a conversation: update its display title in the registry.
    """
    project_id, tenant_id, principal_id = _require_conversation_identity("conversation_rename")

    require_conversation_exists_sync(project_id, tenant_id, data.conversation_id)
    authorize_conversation_access_sync(
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        conversation_id=data.conversation_id,
        bind_if_unclaimed=False,
    )

    register_or_touch_conversation_sync(
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        conversation_id=data.conversation_id,
        title=data.title or "New Chat",
    )
    return {"conversation_id": data.conversation_id, "title": data.title or "New Chat"}
