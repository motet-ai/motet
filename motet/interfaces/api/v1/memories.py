"""
Motet - Memories API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    The memories API: facts and the memory policy. Long-term memory is
    facts, and every route here reads or writes facts, the policy or a
    conversation's extraction switch; there is no route over raw memory
    rows.

    Facts: a person reads and changes their own facts in their
    project (``GET/POST /facts``, ``PATCH/DELETE /facts/{id}``) and turns
    fact extraction off for a conversation
    (``PUT /conversations/{id}/extraction``), for Chat Explorer's Memory
    panel. A tenant admin (a platform admin for any tenant) sees each
    person's facts as counts and metadata (``GET /facts/summary``,
    ``GET /facts/people/{id}``) and reads their text only through the
    audited View (``POST /facts/people/{id}/view``) or export, forgets them
    (``POST /facts/people/{id}/forget``), and writes the project's own facts
    (``/facts/project``), for Manage › Memory. A bundle with ``memory:
    project_write`` writes project facts too (source ``bundle``); an admin
    approves or rejects those waiting for review
    (``POST /facts/project/{id}/approve`` / ``reject``) and forgets every
    fact of one bundle (``POST /facts/project/forget-bundle``). Fact routes run the memory
    manager in the API process; a fact written here is indexed on a worker
    before the response. ``GET /facts`` also lists the project's facts
    (owner ``organization``), and held facts (status ``held``) that
    contradict a current fact until the person confirms or forgets them;
    each current instruction says whether every chat applies it
    (``every_turn``: applied, over the limit, unconfirmed, or off).

    Search: ``GET /facts/search`` finds the caller's facts and the project's
    by meaning and ``GET /conversations/search`` passages from the caller's
    own conversations (what the person and the agent said, with dates);
    both run their command on a worker.

    Policy: a tenant admin reads and replaces the organization's memory
    policy (``GET/PUT /policy``): memory and extraction switches, the
    extraction model and monthly budget, sensitive categories kept,
    summaries, and per-project and per-agent overrides.

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core: Memory system and MotetStack
    - motet.interfaces.api.shared.memory_facts: fact views, identity, the admin actions' names
    - motet.interfaces.api.shared.content_access: the access check on a person's facts and its row

Usage:
    from motet.interfaces.api.v1.memories import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Approving or rejecting a bundle's project fact, and forgetting a
      bundle's facts, writes an Audit row (``memory.project_fact_approved``
      / ``_rejected`` / ``memory.project_facts_forgotten``: the bundle, the
      fact's kind and subject, never its text) first
    - A View, export or admin forget of another person's facts goes through
      the access check: an open case that covers them, or a reason of 5 to
      500 characters, while the organization's ``admin_data_access`` is
      ``with_reason`` (403 under ``off``, where the per-person metadata
      listing is refused too and the summary's counts are all an admin sees). It writes an access row (``api.memory_view`` /
      ``api.memory_export`` / ``api.memory_forget``: admin, person, basis,
      case, reason) before it reads or deletes; when the row cannot be
      written the request fails (503)
    - Forgetting a fact (person or admin) also forgets the facts it
      superseded and their vectors (``cascaded``)
    - Admin routes take the Manage scope (``tenant_id`` / ``project_id``
      query parameters) and need a tenant admin of that tenant
    - A person's fact is written to them: the memory manager turns
      third-person text around before it is stored
"""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Union, cast
from fastapi import APIRouter, HTTPException, Body, Query, Depends
from pydantic import BaseModel, Field
import structlog

from ..shared import (
    apply_principal_to_config,
    attach_principal_to_stack,
    get_current_principal,
    get_principal_context,
)
from ..shared.auth import (
    require_tenant_admin,
)
from ..shared.memory_facts import (
    MEMORY_EXPORT_ACTION,
    MEMORY_FORGET_ACTION,
    MEMORY_VIEW_ACTION,
    FactMetaView,
    FactView,
    fact_meta_view,
    fact_view,
    memory_identity,
)
from ..shared.content_access import admin_access_off_http, authorize_content_read
from ..shared.models import PrincipalLabel
from ..shared.scope import ManageAppScope, admin_project_scope, get_manage_app_scope
from ....core.memory.manager import MemoryManager
from ....core.privacy.access import Item, ItemKind
from ....core.stack import MotetStack
from ....core.config import Config, own_config
from ....core.types import FactKind, FactSource, MemoryScopeType, Principal
from ....core.memory.policy import MemoryPolicyDocument, ResolvedMemoryPolicy

#: What a person or admin reads when the memory store is not reachable from the API.
MEMORY_UNAVAILABLE = "Memory isn't available right now. Try again in a moment."

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/memories", tags=["memories"])


def _config_for_principal(principal: Principal) -> Config:
    cfg = own_config()
    apply_principal_to_config(cfg, principal)
    return cfg


def _stack_for_principal(principal: Principal) -> tuple[Config, MotetStack]:
    cfg = _config_for_principal(principal)
    stack = MotetStack(cfg)
    attach_principal_to_stack(stack, principal)
    return cfg, stack


# ---------------------------------------------------------------------------
# Facts: a person's own (Chat Explorer) and an organization's (Manage)
# ---------------------------------------------------------------------------


class FactListResponse(BaseModel):
    """Facts with their text, newest first."""

    facts: List[FactView] = Field(..., description="Facts, newest first")
    count: int = Field(..., description="Facts returned", json_schema_extra={"example": 3})
    tenant_id: str = Field(..., description="Tenant the facts are in", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="Project the facts are in", json_schema_extra={"example": "default"})
    principal_id: Optional[str] = Field(None, description="Whose facts they are; absent for project facts")


class FactMetaListResponse(BaseModel):
    """A person's facts without their text, newest first."""

    facts: List[FactMetaView] = Field(..., description="Facts without text, newest first")
    count: int = Field(..., description="Facts returned", json_schema_extra={"example": 3})
    tenant_id: str = Field(..., description="Tenant the facts are in", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="Project the facts are in", json_schema_extra={"example": "default"})
    principal_id: str = Field(..., description="Whose facts they are")


class FactCreateRequest(BaseModel):
    """A fact the person (or, for a project fact, an admin) writes directly."""

    text: str = Field(..., min_length=1, max_length=2000, description="The fact, one sentence",
                      json_schema_extra={"example": "I'm vegetarian"})
    kind: FactKind = Field(FactKind.KNOWLEDGE, description="preference, profile, instruction, plan, event or knowledge",
                           json_schema_extra={"example": "preference"})
    subject: Optional[str] = Field(None, max_length=200, description=(
        "What it is about ('diet', 'home city'); a current fact with the same subject is superseded"),
        json_schema_extra={"example": "diet"})
    entities: List[str] = Field(default_factory=list, description="Names it mentions", json_schema_extra={"example": []})
    pinned: Optional[bool] = Field(None, description=(
        "Inject into every turn, whatever is asked (an explicit pin); omitted, a profile fact or a "
        "safety_critical one is pinned"),
        json_schema_extra={"example": False})
    safety_critical: bool = Field(False, description=(
        "An allergy or intolerance, or a dietary restriction kept for a health or religious reason: pinned, and "
        "injected before other pinned facts"), json_schema_extra={"example": False})


class FactUpdateRequest(BaseModel):
    """A change to one of the person's current facts."""

    text: Optional[str] = Field(None, min_length=1, max_length=2000, description=(
        "New text: stored as a new fact the person stated, which supersedes this one (the response's id is the new one)"),
        json_schema_extra={"example": "I eat fish now"})
    kind: Optional[FactKind] = Field(None, description="New kind")
    subject: Optional[str] = Field(None, max_length=200, description="New subject ('' clears it)")
    entities: Optional[List[str]] = Field(None, description="New entity names")
    pinned: Optional[bool] = Field(None, description="Pin into every turn, or unpin")
    confirm: bool = Field(False, description="The person confirms an inferred fact: its source becomes user_confirmed")


class FactWriteResponse(BaseModel):
    """The fact a write produced, and what it superseded."""

    fact: FactView = Field(..., description="The fact as stored (the existing one when the text was already current)")
    superseded: List[Dict[str, Any]] = Field(default_factory=list, description=(
        "Facts it superseded: id and text of each"), json_schema_extra={"example": [{"id": "f-1", "content": "I eat meat"}]})
    duplicate_of: Optional[str] = Field(None, description="Set when the text was already a current fact: its id")


class FactForgetResponse(BaseModel):
    """What a forget deleted."""

    deleted: int = Field(..., description="Facts deleted, the cascade included", json_schema_extra={"example": 2})
    ids: List[str] = Field(default_factory=list, description="Ids deleted (at most 50)")
    vector_deleted: int = Field(0, description="Vector rows deleted")
    cascaded: List[Dict[str, Any]] = Field(default_factory=list, description=(
        "Older facts the forgotten ones had superseded, deleted with them: id and text"))


class AdminFactForgetResponse(BaseModel):
    """What an admin's forget of a person's facts deleted (no text)."""

    deleted: int = Field(..., description="Facts deleted, the cascade included", json_schema_extra={"example": 4})
    ids: List[str] = Field(default_factory=list, description="Ids deleted (at most 50)")
    vector_deleted: int = Field(0, description="Vector rows deleted")
    cascaded: int = Field(0, description="Older facts deleted with them")


class FactGroupSummary(BaseModel):
    """Counts of one person's (or the project's) facts; no text."""

    total: int = Field(..., description="Facts", json_schema_extra={"example": 12})
    current: int = Field(..., description="Facts in use (not superseded, not held)", json_schema_extra={"example": 10})
    held: int = Field(0, description="Facts held for the person's review because they contradict a current fact",
                      json_schema_extra={"example": 1})
    superseded: int = Field(..., description="Facts a newer one replaced", json_schema_extra={"example": 2})
    kinds: Dict[str, int] = Field(default_factory=dict, description="Count by kind",
                                  json_schema_extra={"example": {"preference": 4, "profile": 3}})
    sources: Dict[str, int] = Field(default_factory=dict, description="Count by source",
                                    json_schema_extra={"example": {"user_stated": 9, "inferred": 3}})
    first_at: Optional[str] = Field(None, description="Oldest fact's time (ISO 8601)")
    last_at: Optional[str] = Field(None, description="Newest fact's time (ISO 8601)")


class PersonFactSummary(FactGroupSummary):
    """Counts of one person's facts in the project."""

    principal_id: str = Field(..., description="Whose facts these are")


class FactSummaryResponse(BaseModel):
    """The project's facts counted per person and for the project, without any text."""

    tenant_id: str = Field(..., description="Tenant counted", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="Project counted", json_schema_extra={"example": "default"})
    people: List[PersonFactSummary] = Field(..., description="One row per person with facts, most facts first")
    project: FactGroupSummary = Field(..., description="The project's own facts (written by admins)")
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict, description="Name and email of each person listed that the directory knows")
    truncated: bool = Field(False, description="True when the project holds more facts than were counted (the newest are)")


class FactViewRequest(BaseModel):
    """An admin's View of a person's fact text: inside an open case that covers them, or with a reason."""

    reason: Optional[str] = Field(None, max_length=500, description=(
        "Why the admin reads this person's facts (5 to 500 characters), kept on the access row; not needed "
        "inside an open case that covers the person"),
        json_schema_extra={"example": "Support ticket 4411: the user asked what is stored about them"})
    fact_ids: Optional[List[str]] = Field(None, description="Only these facts; omitted, all of the person's facts")
    include_superseded: bool = Field(True, description="Include facts a newer one replaced")


class FactExportResponse(BaseModel):
    """A person's facts exported for their own request (recorded in Audit)."""

    tenant_id: str = Field(..., description="Tenant", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="Project", json_schema_extra={"example": "default"})
    principal_id: str = Field(..., description="Whose facts these are")
    exported_at: datetime = Field(..., description="When the export was made")
    facts: List[FactView] = Field(..., description="Every fact, superseded ones included, newest first")


class AdminFactForgetRequest(BaseModel):
    """An admin forgets some or all of a person's facts: inside a case or with a reason (recorded in Audit)."""

    fact_ids: Optional[List[str]] = Field(None, description="The facts to forget; omitted with all=true, every one")
    all: bool = Field(False, description="Forget every fact of the person in the project")
    reason: Optional[str] = Field(None, max_length=500, description="Why (5 to 500 characters), kept on the "
                                  "access row; not needed inside an open case that covers the person",
                                  json_schema_extra={"example": "The user asked to be forgotten"})


class ConversationExtractionRequest(BaseModel):
    """Turn fact extraction on or off for one conversation ("don't remember this chat")."""

    enabled: bool = Field(..., description="False: no facts are extracted from this conversation",
                          json_schema_extra={"example": False})
    agent_id: Optional[str] = Field(None, description="The chat's agent, to list a new chat before its first "
                                                      "turn under it", json_schema_extra={"example": "core.default"})
    surface_id: Optional[str] = Field(None, description="The chat's surface, for a new chat",
                                      json_schema_extra={"example": "demo_chat"})
    title: Optional[str] = Field(None, description="The new chat's title (default 'New Chat')")


class ConversationExtractionResponse(BaseModel):
    """A conversation's fact extraction setting."""

    conversation_id: str = Field(..., description="Conversation", json_schema_extra={"example": "conv-123"})
    memory_extraction: bool = Field(..., description="False after \"don't remember this chat\"")


_FACT_ERROR_RESPONSES: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Not signed in"},
    403: {"description": "Not an admin of the tenant, or the tenant is not the caller's"},
    404: {"description": "No such fact, person or project in scope"},
    500: {"description": "Stored data could not be read (record_unreadable) or the store failed"},
    503: {"description": "The Audit row of a View, export or forget could not be written; nothing happened"},
}


def _person_identity(principal: Principal) -> SimpleNamespace:
    project_id, tenant_id, principal_id = get_principal_context(principal)
    return memory_identity(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)


def _fact_manager(principal: Principal) -> MemoryManager:
    _, stack = _stack_for_principal(principal)
    manager = getattr(stack, "memory_manager", None)
    if manager is None or getattr(stack, "memory", None) is None:
        raise HTTPException(status_code=503, detail=MEMORY_UNAVAILABLE)
    return cast(MemoryManager, manager)


def _admin_identity(principal: Principal, scope: ManageAppScope) -> SimpleNamespace:
    """The tenant and project an admin acts in (403 unless a tenant admin there), as the admin."""
    tenant_id, project_id = admin_project_scope(principal, scope)
    return memory_identity(tenant_id=tenant_id, project_id=project_id,
                           principal_id=get_principal_context(principal)[2])


async def forget_all_person_facts(principal: Principal, *, tenant_id: str, project_id: str, person_id: str) -> int:
    """Forget every fact of ``person_id`` in the project as an admin (the caller has recorded the action);
    how many were deleted."""
    identity = memory_identity(tenant_id=tenant_id, project_id=project_id,
                               principal_id=get_principal_context(principal)[2])
    manager = _fact_manager(principal)
    rows = await asyncio.to_thread(manager.list_facts, motet_context=identity, principal_id=person_id)
    if not rows:
        return 0
    result = await asyncio.to_thread(manager.operator_forget, memory_ids=[r.id for r in rows], motet_context=identity)
    return int(result.get("deleted") or 0)


async def _refuse_listing_when_off(tenant_id: str) -> None:
    """403 when the organization's admin data access is off: admins see per-person counts only."""
    from ....core.tenancy.admin_data_access import AdminDataAccess
    from ....core.tenancy.tenant_registry import TenantRegistry

    setting = await asyncio.to_thread(lambda: TenantRegistry().get_tenant(tenant_id).admin_data_access)
    if setting is AdminDataAccess.OFF:
        raise admin_access_off_http("This organization's admin data access is off: admins see each person's "
                                    "counts only")


def _person_facts(identity: SimpleNamespace, person_id: str) -> Item:
    """A person's facts in the project, as the access check's item."""
    return Item(ItemKind.MEMORY, person_id, owner_id=person_id, tenant_id=identity.tenant_id,
                project_id=identity.project_id)


def _fact_write_response(manager: MemoryManager, identity: SimpleNamespace, result: Dict[str, Any],
                         *, project_fact: bool = False) -> FactWriteResponse:
    if project_fact:
        row = next((f for f in manager.list_project_facts(motet_context=identity) if f.id == result["id"]), None)
    else:
        row = manager.get_fact(result["id"], motet_context=identity)
    if row is None:
        raise HTTPException(status_code=500, detail="The fact was written but cannot be read back")
    return FactWriteResponse(fact=fact_view(row), superseded=list(result.get("superseded") or []),
                             duplicate_of=result.get("duplicate_of"))


@router.get(
    "/facts",
    summary="List my facts",
    description=(
        "The caller's facts in their current project, newest first, with source, status and dates, then the "
        "project's facts (owner 'organization', written by an admin or by a bundle named in bundle_id; the agent "
        "uses them too): Chat Explorer's Memory panel. Superseded facts are included unless "
        "include_superseded=false; held facts (status 'held') contradict a current fact and wait for the caller "
        "to confirm or forget them. Project facts waiting for an admin's review are not listed. A current "
        "instruction carries every_turn: whether every chat applies it."
    ),
    response_model=FactListResponse,
    responses={200: {"description": "The caller's facts"}, **_FACT_ERROR_RESPONSES},
)
async def list_my_facts(
    include_superseded: bool = Query(True, description="Include facts a newer one replaced"),
    include_project: bool = Query(True, description="Include the project's facts an admin wrote (owner "
                                                    "'organization'), which the agent also uses"),
    principal: Principal = Depends(get_current_principal),
) -> FactListResponse:
    """List the authenticated person's facts in their project, then the project's own facts."""
    identity = _person_identity(principal)
    manager = _fact_manager(principal)
    rows = await asyncio.to_thread(manager.list_facts, motet_context=identity, include_superseded=include_superseded)
    if include_project:
        project_rows = await asyncio.to_thread(manager.list_project_facts, motet_context=identity,
                                               include_superseded=include_superseded)
        # A project fact held for an admin's review is not the project's yet.
        rows = [*rows, *(r for r in project_rows if not (r.fact is not None and r.fact.held))]
    states = await asyncio.to_thread(manager.instruction_states, rows, motet_context=identity)
    return FactListResponse(facts=[fact_view(r, every_turn=states.get(r.id)) for r in rows], count=len(rows),
                            tenant_id=identity.tenant_id, project_id=identity.project_id,
                            principal_id=identity.principal_id)


@router.post(
    "/facts",
    summary="Remember a fact",
    description=(
        "Store a fact the caller states (source user_stated) in their project, indexed for recall before the "
        "response. A current fact with the same subject is superseded; text that is already a current fact "
        "stores nothing new (duplicate_of)."
    ),
    response_model=FactWriteResponse,
    responses={200: {"description": "The stored fact"}, **_FACT_ERROR_RESPONSES},
)
async def create_my_fact(
    body: FactCreateRequest = Body(...),
    principal: Principal = Depends(get_current_principal),
) -> FactWriteResponse:
    """Store a fact the authenticated person states."""
    identity = _person_identity(principal)
    manager = _fact_manager(principal)
    result = await asyncio.to_thread(
        manager.store_memory, content=body.text.strip(), type="fact", long_term=True,
        scope=MemoryScopeType.PRINCIPAL, motet_context=identity, source=FactSource.USER_STATED, kind=body.kind,
        subject=body.subject, entities=body.entities, pinned=body.pinned, safety_critical=body.safety_critical,
        created_by="api.memories",
    )
    return await asyncio.to_thread(_fact_write_response, manager, identity, result)


class FactSearchHit(BaseModel):
    """One fact found by a search, with its score."""

    fact: FactView = Field(..., description="The fact")
    score: float = Field(..., description="Fused score: cosine similarity and keyword coverage, 0 to 1",
                         json_schema_extra={"example": 0.62})


class FactSearchResponse(BaseModel):
    """The caller's facts and the project's that match a query by meaning, best first."""

    query: str = Field(..., description="The query searched", json_schema_extra={"example": "what do I eat?"})
    hits: List[FactSearchHit] = Field(..., description="Facts found, best first")
    count: int = Field(..., description="Facts returned", json_schema_extra={"example": 2})


class ConversationPassage(BaseModel):
    """A sentence of an exchange, labelled with who said it."""

    speaker: str = Field(..., description="'you' (the person), 'agent', or 'summary' (the conversation's summary)",
                         json_schema_extra={"example": "agent"})
    text: str = Field(..., description="The passage", json_schema_extra={"example": "Let's take the blue boat."})


class ConversationSearchResult(BaseModel):
    """One exchange (or a conversation's summary) that answers the query."""

    memory_id: str = Field(..., description="The exchange or summary row it came from")
    conversation_id: str = Field(..., description="The conversation it was said in",
                                 json_schema_extra={"example": "conv-123"})
    title: Optional[str] = Field(None, description="The conversation's title")
    at: str = Field(..., description="When it was said (ISO 8601, UTC)")
    date: str = Field(..., description="The day it was said (YYYY-MM-DD)", json_schema_extra={"example": "2026-10-05"})
    passages: List[ConversationPassage] = Field(..., description="What the person and the agent said, best sentence each")
    score: float = Field(..., description="Fused score: similarity, keyword and name overlap, 0 to 1")
    via: List[str] = Field(default_factory=list, description=(
        "How it was found: exchange, summary, fact, term, recent, or older (the detailed search over shelved "
        "conversations)"))


class ConversationOlderSearch(BaseModel):
    """Whether the detailed search over the caller's shelved conversations (no turn for 30 days) ran."""

    available: bool = Field(..., description="The caller has shelved conversations in the project",
                            json_schema_extra={"example": True})
    searched: bool = Field(..., description="The detailed search ran for this query",
                           json_schema_extra={"example": False})
    refused: Optional[str] = Field(None, description=(
        "Why it did not run when asked for: person (one is already running for the caller), organization (four "
        "are running in the organization) or hourly (thirty this hour); try again shortly"),
        json_schema_extra={"example": None})
    scanned: Optional[int] = Field(None, description="Shelved exchanges compared with the query",
                                   json_schema_extra={"example": 1840})
    capped: Optional[bool] = Field(None, description="Older exchanges past the newest 20,000 were not read",
                                   json_schema_extra={"example": False})


class ConversationSearchResponse(BaseModel):
    """Passages from the caller's own conversations in the project, best first."""

    query: str = Field(..., description="The query searched")
    results: List[ConversationSearchResult] = Field(..., description="Passages found, best first")
    count: int = Field(..., description="Results returned", json_schema_extra={"example": 1})
    date_range: Optional[Dict[str, Optional[str]]] = Field(None, description=(
        "The time window the query's date words named (phrase, start, end), when it named one"))
    older: Optional[ConversationOlderSearch] = Field(None, description=(
        "The detailed search over shelved conversations: whether there are any, and whether it ran"))


async def _run_memory_command(principal: Principal, command_fn: Any, data: Any) -> Dict[str, Any]:
    """Run a memory command on a worker as the caller and return its data; 503 when it cannot answer."""
    from ....core.distributed.search_errors import SearchIndexNotProvisioned
    from ..shared.run_as import CommandRunFailed, run_command_data

    project_id, tenant_id, principal_id = get_principal_context(principal)
    try:
        return await run_command_data(command_fn, data, project_id=project_id, tenant_id=tenant_id,
                                      principal_id=principal_id)
    except CommandRunFailed as failed:
        err = failed.error
        logger.error("memory_search_command_failed", command=getattr(command_fn, "__name__", "?"),
                     tenant_id=tenant_id, error=str(failed),
                     index_missing=isinstance(err, dict) and err.get("type") == SearchIndexNotProvisioned.__name__)
        raise HTTPException(status_code=503, detail=MEMORY_UNAVAILABLE)


@router.get(
    "/facts/search",
    summary="Search my facts",
    description=(
        "The caller's facts and the project's facts that match a query by meaning and keyword coverage, best "
        "first. Current facts only unless include_superseded. Runs on a worker (the query is embedded there)."
    ),
    response_model=FactSearchResponse,
    responses={200: {"description": "Facts found"}, **_FACT_ERROR_RESPONSES},
)
async def search_my_facts(
    q: str = Query(..., min_length=1, max_length=1000, description="What to find, in natural language"),
    limit: int = Query(10, ge=1, le=50, description="Maximum facts to return"),
    include_superseded: bool = Query(False, description="Include facts a newer one replaced"),
    principal: Principal = Depends(get_current_principal),
) -> FactSearchResponse:
    """Search the authenticated person's facts and the project's by meaning."""
    from ....core.commands.builtin.memory import memory_recall
    from ....core.commands.command_data_classes import MemoryRecallData
    from ....core.types import MemoryItem

    data = await _run_memory_command(principal, memory_recall, MemoryRecallData(
        query=q, limit=limit, include_superseded=include_superseded))
    hits = []
    for raw in data.get("items") or []:
        item = MemoryItem.model_validate(raw)
        if item.fact is None:
            continue
        meta = item.metadata or {}
        hits.append(FactSearchHit(fact=fact_view(item), score=round(float(meta.get("hybrid_score") or 0.0), 3)))
    return FactSearchResponse(query=q, hits=hits, count=len(hits))


@router.get(
    "/conversations/search",
    summary="Search my conversations",
    description=(
        "Passages from the caller's own conversations in the project that answer a query: what the person and "
        "the agent said, with the date and the conversation. Date words in the query ('last week', 'in August') "
        "filter by when it was said. Conversations marked \"don't remember this chat\" are never searched. "
        "Conversations with no turn for 30 days are shelved: include_older compares every exchange of the caller's "
        "shelved conversations with the query (a few seconds, one at a time per person), and that detailed search "
        "also runs on its own when nothing else matches."
    ),
    response_model=ConversationSearchResponse,
    responses={200: {"description": "Passages found"}, **_FACT_ERROR_RESPONSES},
)
async def search_my_conversations(
    q: str = Query(..., min_length=1, max_length=1000, description="What to find, in natural language"),
    limit: int = Query(5, ge=1, le=20, description="Maximum passages to return"),
    include_older: bool = Query(False, description="Also run the detailed search over shelved conversations"),
    principal: Principal = Depends(get_current_principal),
) -> ConversationSearchResponse:
    """Search the authenticated person's own conversations."""
    from ....core.commands.builtin.memory import conversation_search
    from ....core.commands.command_data_classes import ConversationSearchData

    data = await _run_memory_command(principal, conversation_search, ConversationSearchData(
        query=q, limit=limit, include_current=True, include_older=include_older))
    results = [ConversationSearchResult.model_validate(r) for r in data.get("results") or []]
    older = data.get("older")
    return ConversationSearchResponse(query=q, results=results, count=len(results), date_range=data.get("date_range"),
                                      older=ConversationOlderSearch.model_validate(older) if older else None)


@router.patch(
    "/facts/{fact_id}",
    summary="Edit my fact",
    description=(
        "Change one of the caller's current facts. New text is a new fact the caller stated that supersedes "
        "this one (the old one is kept as superseded); kind, subject, entities, pinned and confirm change it "
        "in place. A superseded fact cannot be edited (400)."
    ),
    response_model=FactWriteResponse,
    responses={200: {"description": "The fact after the change"}, 400: {"description": "Superseded fact"},
               **_FACT_ERROR_RESPONSES},
)
async def update_my_fact(
    fact_id: str,
    body: FactUpdateRequest = Body(...),
    principal: Principal = Depends(get_current_principal),
) -> FactWriteResponse:
    """Edit one of the authenticated person's facts."""
    identity = _person_identity(principal)
    manager = _fact_manager(principal)
    try:
        result = await asyncio.to_thread(
            manager.update_fact, fact_id, motet_context=identity, text=body.text, kind=body.kind,
            subject=body.subject, entities=body.entities, pinned=body.pinned, confirm=body.confirm,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No fact {fact_id} of yours in this project")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return await asyncio.to_thread(_fact_write_response, manager, identity, result)


@router.delete(
    "/facts/{fact_id}",
    summary="Forget my fact",
    description=(
        "Forget one of the caller's facts: the fact, its vector row and the older facts it superseded "
        "(cascaded). The conversation it was learned in stays."
    ),
    response_model=FactForgetResponse,
    responses={200: {"description": "What was deleted"}, **_FACT_ERROR_RESPONSES},
)
async def forget_my_fact(
    fact_id: str,
    principal: Principal = Depends(get_current_principal),
) -> FactForgetResponse:
    """Forget one of the authenticated person's facts, with the facts it superseded."""
    identity = _person_identity(principal)
    manager = _fact_manager(principal)
    if await asyncio.to_thread(manager.get_fact, fact_id, motet_context=identity) is None:
        raise HTTPException(status_code=404, detail=f"No fact {fact_id} of yours in this project")
    result = await asyncio.to_thread(manager.forget, memory_ids=[fact_id], motet_context=identity)
    return FactForgetResponse(deleted=int(result.get("deleted") or 0), ids=list(result.get("ids") or []),
                              vector_deleted=int(result.get("vector_deleted") or 0),
                              cascaded=list(result.get("cascaded") or []))


@router.put(
    "/conversations/{conversation_id}/extraction",
    summary="Don't remember this chat",
    description=(
        "Turn fact extraction off (enabled=false) or back on for one of the caller's conversations, including a "
        "new chat before its first message (it is claimed for the caller and listed). Background extraction, "
        "the conversation's summary and its indexing for conversation search skip a conversation that has it "
        "off, and turning it off deletes the conversation's search rows; facts stored with core.memory_store are "
        "unaffected. 404 for another person's conversation."
    ),
    response_model=ConversationExtractionResponse,
    responses={200: {"description": "The setting"}, **_FACT_ERROR_RESPONSES},
)
async def set_conversation_extraction(
    conversation_id: str,
    body: ConversationExtractionRequest = Body(...),
    principal: Principal = Depends(get_current_principal),
) -> ConversationExtractionResponse:
    """Set "don't remember this chat" on one of the authenticated person's conversations, new ones included."""
    from ....core.conversations.ownership import ConversationAccessDenied, authorize_conversation_access_sync
    from ....core.conversations.registry import set_memory_extraction_sync

    project_id, tenant_id, principal_id = get_principal_context(principal)
    try:
        # A chat that has not had its first turn is claimed for the caller here, as its first turn would.
        await asyncio.to_thread(authorize_conversation_access_sync, project_id=project_id, tenant_id=tenant_id,
                                principal_id=principal_id, conversation_id=conversation_id, bind_if_unclaimed=True)
    except ConversationAccessDenied:
        raise HTTPException(status_code=404, detail=f"No conversation {conversation_id} of yours in this project")
    await asyncio.to_thread(set_memory_extraction_sync, project_id, tenant_id, principal_id, conversation_id,
                            body.enabled, create=True, agent_id=body.agent_id, surface_id=body.surface_id,
                            title=body.title)
    if not body.enabled:
        await asyncio.to_thread(_drop_due_summary, tenant_id, project_id, principal_id, conversation_id)
        manager = _fact_manager(principal)
        await asyncio.to_thread(manager.clear_conversation_search_rows, conversation_id=conversation_id,
                                motet_context=_person_identity(principal))
    return ConversationExtractionResponse(conversation_id=conversation_id, memory_extraction=body.enabled)


def _drop_due_summary(tenant_id: str, project_id: str, principal_id: str, conversation_id: str) -> None:
    """A chat the person asked not to remember is not summarized either."""
    from ....core.distributed.redis_manager import get_sync_redis_client
    from ....core.memory.summaries import forget_conversation

    try:
        forget_conversation(get_sync_redis_client("memory_summaries"), tenant_id, project_id=project_id,
                            principal_id=principal_id, conversation_id=conversation_id)
    except Exception as exc:
        # The summary command checks the switch again before it writes anything.
        logger.warning("memory_due_summary_not_dropped", conversation_id=conversation_id, tenant_id=tenant_id,
                       error=str(exc), error_type=type(exc).__name__)


class MemoryPolicyResponse(BaseModel):
    """An organization's memory policy and what it resolves to for one project and agent."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    policy: MemoryPolicyDocument = Field(..., description="The stored policy; unset fields inherit or default")
    project_id: Optional[str] = Field(None, description="Project the effective policy is for",
                                      json_schema_extra={"example": "default"})
    agent_id: Optional[str] = Field(None, description="Agent the effective policy is for",
                                    json_schema_extra={"example": "core.default"})
    effective: ResolvedMemoryPolicy = Field(..., description="What memory does for that project and agent")


def _policy_response(tenant_id: str, doc: Optional[MemoryPolicyDocument], project_id: Optional[str],
                     agent_id: Optional[str]) -> MemoryPolicyResponse:
    from ....core.memory.policy import resolve_for_agent

    # An agent this process does not know (a bundle's, loaded on workers) is previewed as a chat agent.
    qualified, effective = resolve_for_agent(doc, project_id=project_id, agent_id=agent_id,
                                             unknown_agent_extracts=True)
    return MemoryPolicyResponse(tenant_id=tenant_id, policy=doc or MemoryPolicyDocument(), project_id=project_id,
                                agent_id=qualified, effective=effective)


@router.get(
    "/policy",
    summary="Memory policy (Manage)",
    description=(
        "For a tenant admin (a platform admin for any tenant): the organization's memory policy (memory and "
        "extraction switches, the extraction model and monthly budget, sensitive categories kept, summaries, the "
        "conversation history size and ceiling in tokens, and per-project and per-agent overrides), and what it "
        "resolves to for project_id and agent_id. Without "
        "agent_id, or for an agent the API does not load (a bundle's), the effective policy is a chat agent's."
    ),
    response_model=MemoryPolicyResponse,
    responses={200: {"description": "The policy"}, **_FACT_ERROR_RESPONSES},
)
async def get_memory_policy(
    project_id: Optional[str] = Query(None, description="Project for the effective policy (default: the scope's)"),
    agent_id: Optional[str] = Query(None, description="Agent for the effective policy (qualified id or alias)"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> MemoryPolicyResponse:
    """Read the organization's memory policy."""
    from ....core.memory.policy import get_memory_policy_record

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    doc = await asyncio.to_thread(get_memory_policy_record().get, tenant_id)
    own_project, _tenant, _pid = get_principal_context(principal)
    return _policy_response(tenant_id, doc, project_id or scope.project_id or own_project, agent_id)


@router.put(
    "/policy",
    summary="Set the memory policy (Manage)",
    description=(
        "For a tenant admin: replace the organization's memory policy. extraction=false or memory=false at the "
        "top level turns it off in every project; projects[...] and agents[...] (and projects[...].agents[...]) "
        "override memory, extraction, kinds, retention_days, history_tokens (the history size a turn sends when the "
        "agent sets none) and history_tokens_max (the ceiling no agent's size passes), the most specific first. "
        "An empty policy goes "
        "back to the defaults (extraction on for chat agents, Claude Haiku 5.5, no sensitive categories kept). "
        "The change is an Audit row (api.memory_policy_set) written first; 503 when it cannot be."
    ),
    response_model=MemoryPolicyResponse,
    responses={200: {"description": "The stored policy"}, 422: {"description": "Invalid policy"},
               **_FACT_ERROR_RESPONSES},
)
async def put_memory_policy(
    body: MemoryPolicyDocument = Body(...),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> MemoryPolicyResponse:
    """Replace the organization's memory policy."""
    from ....core.memory.policy import write_memory_policy

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    if body.extraction_model is not None:
        from ....core.models.registry import get_model_spec

        if get_model_spec(body.extraction_model.provider, body.extraction_model.model_name,
                          tenant_id=tenant_id) is None:
            raise HTTPException(status_code=422, detail=f"Unknown model {body.extraction_model.model_name!r}")
    try:
        stored = await asyncio.to_thread(write_memory_policy, tenant_id, body, actor=str(principal.id))
    except Exception as exc:
        logger.error("memory_policy_write_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The memory policy could not be saved; nothing changed")
    own_project, _tenant, _pid = get_principal_context(principal)
    return _policy_response(tenant_id, stored, scope.project_id or own_project, None)


@router.get(
    "/facts/summary",
    summary="Memory facts per person (Manage)",
    description=(
        "For a tenant admin (a platform admin for any tenant): the project's facts counted per person and for "
        "the project, by kind, source and status, with first and last dates. No fact text; reading it is the "
        "View action."
    ),
    response_model=FactSummaryResponse,
    responses={200: {"description": "Counts"}, **_FACT_ERROR_RESPONSES},
)
async def facts_summary(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FactSummaryResponse:
    """Count the project's facts per person and for the project, without text."""
    from ..shared.principals import resolve_principals

    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    summary = await asyncio.to_thread(manager.facts_summary, motet_context=identity)
    people = sorted(
        (PersonFactSummary(principal_id=pid, **group) for pid, group in summary["people"].items()),
        key=lambda p: (-p.total, p.principal_id),
    )
    names = await resolve_principals([identity.tenant_id], (p.principal_id for p in people))
    return FactSummaryResponse(tenant_id=identity.tenant_id, project_id=identity.project_id, people=people,
                               project=FactGroupSummary(**summary["project"]), principals=names,
                               truncated=bool(summary["truncated"]))


@router.get(
    "/facts/people/{principal_id}",
    summary="A person's facts without text (Manage)",
    description=(
        "For a tenant admin: one person's facts in the project with kind, source, status and dates, newest "
        "first. No text, subject or entities; reading those is the View action. When the organization's "
        "admin data access is off, refused (403): admins see the summary's counts only."
    ),
    response_model=FactMetaListResponse,
    responses={200: {"description": "The person's facts without text"}, **_FACT_ERROR_RESPONSES},
)
async def person_facts_meta(
    principal_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FactMetaListResponse:
    """List a person's facts without their text; refused when the organization's setting is off."""
    identity = _admin_identity(principal, scope)
    await _refuse_listing_when_off(identity.tenant_id)
    manager = _fact_manager(principal)
    rows = await asyncio.to_thread(manager.list_facts, motet_context=identity, principal_id=principal_id)
    return FactMetaListResponse(facts=[fact_meta_view(r) for r in rows], count=len(rows), tenant_id=identity.tenant_id,
                                project_id=identity.project_id, principal_id=principal_id)


@router.post(
    "/facts/people/{principal_id}/view",
    summary="View a person's facts (Manage, audited)",
    description=(
        "For a tenant admin: read one person's fact text for this request, inside an open case that covers "
        "them or with a reason, while the organization's admin data access is with_reason (403 when it is "
        "off). Writes an access row (api.memory_view: the admin, the person, the basis and case, the reason) "
        "before reading; if it cannot be written the request fails and nothing is read."
    ),
    response_model=FactListResponse,
    responses={200: {"description": "The person's facts with text"}, **_FACT_ERROR_RESPONSES},
)
async def view_person_facts(
    principal_id: str,
    body: FactViewRequest = Body(...),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FactListResponse:
    """Read a person's facts through the access check, its access row written first."""
    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    await authorize_content_read(principal, _person_facts(identity, principal_id), action=MEMORY_VIEW_ACTION,
                                 reason=body.reason)
    rows = await asyncio.to_thread(manager.list_facts, motet_context=identity, principal_id=principal_id,
                                   include_superseded=body.include_superseded)
    if body.fact_ids is not None:
        wanted = set(body.fact_ids)
        rows = [r for r in rows if r.id in wanted]
    return FactListResponse(facts=[fact_view(r) for r in rows], count=len(rows), tenant_id=identity.tenant_id,
                            project_id=identity.project_id, principal_id=principal_id)


@router.post(
    "/facts/people/{principal_id}/export",
    summary="Export a person's facts (Manage, audited)",
    description=(
        "For a tenant admin, for the person's own request: every fact of the person in the project with its "
        "text and history. Under the same rule as the View; writes an access row (api.memory_export, with the "
        "reason) before reading."
    ),
    response_model=FactExportResponse,
    responses={200: {"description": "The export"}, **_FACT_ERROR_RESPONSES},
)
async def export_person_facts(
    principal_id: str,
    body: FactViewRequest = Body(...),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FactExportResponse:
    """Export a person's facts through the access check, its access row written first."""
    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    await authorize_content_read(principal, _person_facts(identity, principal_id), action=MEMORY_EXPORT_ACTION,
                                 reason=body.reason)
    rows = await asyncio.to_thread(manager.list_facts, motet_context=identity, principal_id=principal_id)
    from datetime import timezone as _tz

    return FactExportResponse(tenant_id=identity.tenant_id, project_id=identity.project_id,
                              principal_id=principal_id, exported_at=datetime.now(_tz.utc),
                              facts=[fact_view(r) for r in rows])


@router.post(
    "/facts/people/{principal_id}/forget",
    summary="Forget a person's facts (Manage, audited)",
    description=(
        "For a tenant admin: forget some (fact_ids) or all (all=true) of one person's facts in the project, "
        "with the facts they superseded and their vectors, with a reason. Under the same rule as the View; "
        "writes an access row (api.memory_forget) first. "
        "The response names ids and counts, never text."
    ),
    response_model=AdminFactForgetResponse,
    responses={200: {"description": "What was deleted"}, 400: {"description": "Neither fact_ids nor all"},
               **_FACT_ERROR_RESPONSES},
)
async def forget_person_facts(
    principal_id: str,
    body: AdminFactForgetRequest = Body(...),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> AdminFactForgetResponse:
    """Forget a person's facts as a tenant admin."""
    if not body.all and not body.fact_ids:
        raise HTTPException(status_code=400, detail="Name fact_ids, or set all=true")
    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    rows = await asyncio.to_thread(manager.list_facts, motet_context=identity, principal_id=principal_id)
    owned = {r.id for r in rows}
    targets = sorted(owned) if body.all else [fid for fid in dict.fromkeys(body.fact_ids or []) if fid in owned]
    if not targets:
        return AdminFactForgetResponse(deleted=0, ids=[], vector_deleted=0, cascaded=0)
    await authorize_content_read(principal, _person_facts(identity, principal_id), action=MEMORY_FORGET_ACTION,
                                 reason=body.reason)
    result = await asyncio.to_thread(manager.operator_forget, memory_ids=targets, motet_context=identity)
    return AdminFactForgetResponse(deleted=int(result.get("deleted") or 0), ids=list(result.get("ids") or []),
                                   vector_deleted=int(result.get("vector_deleted") or 0),
                                   cascaded=len(result.get("cascaded") or []))


@router.get(
    "/facts/project",
    summary="Project facts (Manage)",
    description=(
        "For a tenant admin: the project's own facts, which every person's turns in the project receive: an "
        "admin's (source admin, labelled 'project' and taken as true) and a bundle's (source bundle, labelled "
        "'from <bundle>, project'). A bundle's fact waiting for review has status 'held' and review true. "
        "Readable without the View action."
    ),
    response_model=FactListResponse,
    responses={200: {"description": "The project's facts"}, **_FACT_ERROR_RESPONSES},
)
async def list_project_facts(
    include_superseded: bool = Query(True, description="Include facts a newer one replaced"),
    bundle_id: Optional[str] = Query(None, description="Only the project facts this bundle wrote",
                                     json_schema_extra={"example": "acme-crm"}),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FactListResponse:
    """List the project's facts, optionally those of one bundle."""
    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    rows = await asyncio.to_thread(manager.list_project_facts, motet_context=identity,
                                   include_superseded=include_superseded)
    if bundle_id:
        rows = [r for r in rows if r.fact is not None and r.fact.bundle_id == bundle_id]
    return FactListResponse(facts=[fact_view(r) for r in rows], count=len(rows), tenant_id=identity.tenant_id,
                            project_id=identity.project_id, principal_id=None)


@router.post(
    "/facts/project",
    summary="Write a project fact (Manage)",
    description=(
        "For a tenant admin: a fact about the organization or project (source admin, global scope), injected "
        "as true into every person's turns in the project. A current project fact with the same subject is "
        "superseded, a bundle's included."
    ),
    response_model=FactWriteResponse,
    responses={200: {"description": "The stored project fact"}, **_FACT_ERROR_RESPONSES},
)
async def create_project_fact(
    body: FactCreateRequest = Body(...),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FactWriteResponse:
    """Write a project fact as a tenant admin."""
    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    result = await asyncio.to_thread(
        manager.store_memory, content=body.text.strip(), type="fact", long_term=True,
        scope=MemoryScopeType.GLOBAL, motet_context=identity, source=FactSource.ADMIN, kind=body.kind,
        subject=body.subject, entities=body.entities, pinned=body.pinned, safety_critical=body.safety_critical,
        created_by="api.memories.project",
    )
    return await asyncio.to_thread(_fact_write_response, manager, identity, result, project_fact=True)


@router.delete(
    "/facts/project/{fact_id}",
    summary="Forget a project fact (Manage)",
    description="For a tenant admin: forget one project fact, with the project facts it superseded.",
    response_model=FactForgetResponse,
    responses={200: {"description": "What was deleted"}, **_FACT_ERROR_RESPONSES},
)
async def forget_project_fact(
    fact_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FactForgetResponse:
    """Forget one project fact as a tenant admin."""
    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    rows = await asyncio.to_thread(manager.list_project_facts, motet_context=identity)
    if fact_id not in {r.id for r in rows}:
        raise HTTPException(status_code=404, detail=f"No project fact {fact_id} in this project")
    result = await asyncio.to_thread(manager.operator_forget, memory_ids=[fact_id], motet_context=identity)
    return FactForgetResponse(deleted=int(result.get("deleted") or 0), ids=list(result.get("ids") or []),
                              vector_deleted=int(result.get("vector_deleted") or 0),
                              cascaded=list(result.get("cascaded") or []))


class ProjectFactReviewRequest(BaseModel):
    """An admin's approval or rejection of a bundle's project fact."""

    reason: str = Field(default="", max_length=500, description="Why, kept on the Audit row (optional)",
                        json_schema_extra={"example": "Matches the finance calendar"})


class ProjectFactReviewResponse(BaseModel):
    """What an approval or rejection did."""

    id: str = Field(..., description="The fact reviewed", json_schema_extra={"example": "8f1c2d3e-…"})
    status: str = Field(..., description="'current' after an approval, 'rejected' (deleted) after a rejection",
                        json_schema_extra={"example": "current"})
    superseded: List[str] = Field(default_factory=list, description="Ids of the facts an approved fact replaced")


class BundleFactsForgetRequest(BaseModel):
    """Forget every project fact one bundle wrote in the project."""

    bundle_id: str = Field(..., min_length=1, max_length=200, description="The bundle (its manifest name)",
                           json_schema_extra={"example": "acme-crm"})


async def _review_target(manager: MemoryManager, identity: SimpleNamespace, fact_id: str) -> Any:
    row = await asyncio.to_thread(manager.held_bundle_project_fact, fact_id, motet_context=identity)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No project fact {fact_id} waiting for review in this project")
    return row


async def _record_project_fact(action: str, identity: SimpleNamespace, *, bundle_id: str, fact_id: str = "",
                               kind: str = "", subject: str = "", state: str = "",
                               count: Optional[int] = None) -> None:
    """The Audit row of an admin's action on a bundle's project facts, or 503 before anything changes."""
    from ....core.audit.events import record_project_fact_action

    try:
        await asyncio.to_thread(record_project_fact_action, action, tenant_id=identity.tenant_id,
                                project_id=identity.project_id, actor_id=identity.principal_id,
                                bundle_id=bundle_id, fact_id=fact_id, kind=kind, subject=subject, state=state,
                                count=count)
    except Exception as exc:
        logger.error("memory_admin_audit_unavailable", action=action, tenant_id=identity.tenant_id,
                     error=str(exc), error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing was changed")


@router.post(
    "/facts/project/{fact_id}/approve",
    summary="Approve a bundle's project fact (Manage)",
    description=(
        "For a tenant admin: a bundle's project fact waiting for review becomes current and reaches every "
        "person's turns, labelled with the bundle. It replaces the current facts it conflicted with and the "
        "bundle's own fact with the same subject. Writes an Audit row (memory.project_fact_approved: bundle, "
        "kind, subject; never text) first."
    ),
    response_model=ProjectFactReviewResponse,
    responses={200: {"description": "The fact is current"}, **_FACT_ERROR_RESPONSES},
)
async def approve_project_fact(
    fact_id: str,
    body: ProjectFactReviewRequest = Body(default_factory=ProjectFactReviewRequest),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> ProjectFactReviewResponse:
    """Approve a held bundle project fact as a tenant admin."""
    from ....core.audit.events import MEMORY_PROJECT_FACT_APPROVED

    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    row = await _review_target(manager, identity, fact_id)
    record = row.fact
    await _record_project_fact(MEMORY_PROJECT_FACT_APPROVED, identity, bundle_id=str(record.bundle_id or ""),
                               fact_id=fact_id, kind=record.kind.value, subject=record.subject or "",
                               state="current")
    try:
        result = await asyncio.to_thread(manager.approve_project_fact, fact_id, motet_context=identity)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return ProjectFactReviewResponse(id=fact_id, status="current",
                                     superseded=[s["id"] for s in result.get("superseded") or []])


@router.post(
    "/facts/project/{fact_id}/reject",
    summary="Reject a bundle's project fact (Manage)",
    description=(
        "For a tenant admin: a bundle's project fact waiting for review is deleted, with its vector; no person "
        "ever received it. Writes an Audit row (memory.project_fact_rejected: bundle, kind, subject; never "
        "text) first."
    ),
    response_model=ProjectFactReviewResponse,
    responses={200: {"description": "The fact is deleted"}, **_FACT_ERROR_RESPONSES},
)
async def reject_project_fact(
    fact_id: str,
    body: ProjectFactReviewRequest = Body(default_factory=ProjectFactReviewRequest),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> ProjectFactReviewResponse:
    """Reject a held bundle project fact as a tenant admin."""
    from ....core.audit.events import MEMORY_PROJECT_FACT_REJECTED

    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    row = await _review_target(manager, identity, fact_id)
    record = row.fact
    await _record_project_fact(MEMORY_PROJECT_FACT_REJECTED, identity, bundle_id=str(record.bundle_id or ""),
                               fact_id=fact_id, kind=record.kind.value, subject=record.subject or "",
                               state="rejected")
    try:
        await asyncio.to_thread(manager.reject_project_fact, fact_id, motet_context=identity)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return ProjectFactReviewResponse(id=fact_id, status="rejected")


@router.post(
    "/facts/project/forget-bundle",
    summary="Forget a bundle's project facts (Manage)",
    description=(
        "For a tenant admin: forget every project fact one bundle wrote in the project (current, held and "
        "superseded), with their vectors. Writes an Audit row (memory.project_facts_forgotten: the bundle and "
        "the count) first. Uninstalling a bundle keeps its facts until this is done."
    ),
    response_model=AdminFactForgetResponse,
    responses={200: {"description": "What was deleted"}, **_FACT_ERROR_RESPONSES},
)
async def forget_bundle_project_facts(
    body: BundleFactsForgetRequest = Body(...),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> AdminFactForgetResponse:
    """Forget every project fact a bundle wrote, as a tenant admin."""
    from ....core.audit.events import MEMORY_PROJECT_FACTS_FORGOTTEN

    identity = _admin_identity(principal, scope)
    manager = _fact_manager(principal)
    rows = await asyncio.to_thread(manager.list_project_facts, motet_context=identity)
    count = sum(1 for r in rows if r.fact is not None and r.fact.bundle_id == body.bundle_id)
    if not count:
        return AdminFactForgetResponse(deleted=0, ids=[], vector_deleted=0, cascaded=0)
    await _record_project_fact(MEMORY_PROJECT_FACTS_FORGOTTEN, identity, bundle_id=body.bundle_id, count=count)
    result = await asyncio.to_thread(manager.forget_project_facts_of_bundle, body.bundle_id, motet_context=identity)
    return AdminFactForgetResponse(deleted=int(result.get("deleted") or 0), ids=list(result.get("ids") or []),
                                   vector_deleted=int(result.get("vector_deleted") or 0),
                                   cascaded=len(result.get("cascaded") or []))
