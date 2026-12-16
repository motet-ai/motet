"""
Motet - Memory facts over HTTP: response models, identity and the admin actions' names

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    What the memories API's fact routes share: the models a fact is
    returned as (``FactView`` with its text for its owner or an audited
    View; ``FactMetaView`` without it for an admin's default view), the
    identity a route acts as in the memory manager (with a dispatcher that
    runs ``core.memory_vector_index`` on a worker, so a fact written over
    HTTP is indexed before the response), and the names of an admin's
    View, export and forget of a person's facts (their access rows' type).

Dependencies:
    - pydantic: response models
    - motet.core.types: MemoryItem, FactKind, FactSource
    - motet.core.workers: ``global_invoker`` (the vector index command)

Usage:
    from motet.interfaces.api.shared.memory_facts import FactView, fact_view, memory_identity

    identity = memory_identity(tenant_id="acme", project_id="default", principal_id="u1")
    facts = [fact_view(item) for item in manager.list_facts(motet_context=identity)]

Notes:
    - ``FactView`` uses the field names of the SDK's public ``Fact``
      (``motet_sdk.models``: text, kind, subject, source, owner, status,
      conflicts_with, valid_from, valid_to, superseded_by), so Chat
      Explorer, Manage, ``motet memories`` and bundles read one
      vocabulary; the writing bundle is ``bundle_id`` here and ``bundle``
      on the SDK's ``Fact``. It adds what the panel and an admin see
      (pinned, pinned_explicitly, safety_critical, confidence, sensitivity, evidence, writer,
      review), and ``every_turn`` on an instruction in the person's own
      list: whether every chat applies it (``MemoryManager.instruction_states``).
    - ``FactMetaView`` never carries a fact's text, subject or entities:
      they are the fact's content. Kind, source, status and dates are what
      an admin sees without a View.
    - A bundle's project fact (source ``bundle``) carries ``bundle_id``
      and, while it waits for an admin, ``review`` and status ``held``.
    - An admin's View, export or forget goes through the access check
      (``motet.interfaces.api.shared.content_access``), whose access row
      names the admin, the person (``subject_id``), the basis and the
      reason; never a fact's text.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, List, Optional, cast

from pydantic import BaseModel, Field

from ....core.memory.facts import InstructionState, fact_state
from ....core.types import FactKind, FactSource, MemoryItem

MEMORY_VIEW_ACTION = "api.memory_view"
MEMORY_EXPORT_ACTION = "api.memory_export"
MEMORY_FORGET_ACTION = "api.memory_forget"


class FactEvidenceView(BaseModel):
    """Where a fact was learned."""

    conversation_id: Optional[str] = Field(None, description="Conversation the fact was learned in",
                                           json_schema_extra={"example": "conv-123"})
    turn_id: Optional[str] = Field(None, description="Turn (task id) the fact was learned in")


class FactMetaView(BaseModel):
    """A fact without its text: what an admin sees of a person's facts before a View."""

    id: str = Field(..., description="Fact id", json_schema_extra={"example": "8f1c2d3e-…"})
    principal_id: Optional[str] = Field(None, description="Whose fact it is (none for a project fact)")
    scope: str = Field(..., description="'principal' for a person's fact, 'global' for a project fact",
                       json_schema_extra={"example": "principal"})
    kind: FactKind = Field(..., description="preference, profile, instruction, plan, event or knowledge")
    source: FactSource = Field(..., description="user_stated, user_confirmed, admin, tool_result, inferred, or "
                                                "bundle (a project fact a bundle wrote; bundle_id names it)")
    status: str = Field(..., description="'current'; 'held' when it contradicts a current fact and waits for the "
                                         "person (or, for a project fact, an admin) to resolve it, or when a "
                                         "bundle's project fact waits for an admin's approval; 'superseded' when "
                                         "a newer fact replaced it",
                        json_schema_extra={"example": "current"})
    review: bool = Field(False, description="A bundle's project fact waiting for an admin to approve or reject it")
    bundle_id: Optional[str] = Field(None, description="The bundle that wrote this project fact (source bundle)",
                                     json_schema_extra={"example": "acme-crm"})
    pinned: bool = Field(False, description="Injected into every turn")
    pinned_explicitly: bool = Field(False, description=(
        "Pinned because a person or an admin asked; false for an automatic pin (a stated or admin profile fact)"))
    safety_critical: bool = Field(False, description=(
        "An allergy, or a dietary restriction kept for a health or religious reason; injected before other pinned "
        "facts"))
    confidence: float = Field(..., description="How sure the writer was, 0 to 1", json_schema_extra={"example": 1.0})
    sensitivity: str = Field("normal", description="'normal' or 'sensitive'")
    sensitive_category: Optional[str] = Field(None, description="health, financial_account, government_id or "
                                                                "credential, for a sensitive fact the organization keeps")
    conflicts_with: List[str] = Field(default_factory=list, description="Ids of the current facts a held fact "
                                                                        "contradicts")
    owner: str = Field("you", description="'you' for the person's own fact, 'organization' for a project fact "
                                          "(an admin's, or a bundle's: see bundle_id)",
                       json_schema_extra={"example": "you"})
    created_at: datetime = Field(..., description="When the fact was stored")
    valid_from: datetime = Field(..., description="When the fact became true")
    valid_to: Optional[datetime] = Field(None, description="When it stopped being true (superseded)")
    updated_at: Optional[datetime] = Field(None, description="Last change to its fields")
    superseded_by: Optional[str] = Field(None, description="Id of the fact that replaced it")
    supersedes: List[str] = Field(default_factory=list, description="Ids of the facts it replaced")
    created_by: str = Field("", description="What wrote it (a tool, command, route or migration)",
                            json_schema_extra={"example": "core.memory_store"})
    evidence: Optional[FactEvidenceView] = Field(None, description="Where it was learned")


class FactView(FactMetaView):
    """A fact with its text, for its owner (Chat Explorer) or an admin's audited View."""

    text: str = Field(..., description="The fact, one sentence", json_schema_extra={"example": "You live in Lisbon"})
    subject: Optional[str] = Field(None, description="What it is about, normalized; a newer fact with the same "
                                                     "subject supersedes it", json_schema_extra={"example": "home city"})
    entities: List[str] = Field(default_factory=list, description="Normalized names it mentions",
                                json_schema_extra={"example": ["lisbon"]})
    every_turn: Optional[InstructionState] = Field(None, description=(
        "For a current instruction in the person's own list: 'applied' (every chat gets it), 'over_limit' (more "
        "instructions than a chat holds; the newest are applied), 'unconfirmed' (applied once the person "
        "confirms it) or 'off' (the organization's memory settings keep no instructions here). Not set for "
        "other facts"), json_schema_extra={"example": "applied"})


def fact_meta_view(item: MemoryItem) -> FactMetaView:
    """``item`` (a fact row) without its text."""
    record = item.fact
    if record is None:
        raise ValueError(f"memory {item.id} is not a fact")
    evidence = None
    if record.evidence is not None and (record.evidence.conversation_id or record.evidence.turn_id):
        evidence = FactEvidenceView(conversation_id=record.evidence.conversation_id, turn_id=record.evidence.turn_id)
    return FactMetaView(
        id=item.id,
        principal_id=item.principal_id if item.scope_type == "principal" else None,
        scope=str(item.scope_type or "principal"),
        kind=record.kind,
        source=record.source,
        status=fact_state(record),
        pinned=record.pinned,
        pinned_explicitly=record.pinned_explicitly,
        safety_critical=record.safety_critical,
        confidence=record.confidence,
        sensitivity=record.sensitivity.value,
        sensitive_category=record.sensitive_category.value if record.sensitive_category else None,
        conflicts_with=list(record.conflicts_with),
        review=record.pending_review,
        bundle_id=record.bundle_id,
        owner="organization" if item.scope_type == "global" else "you",
        created_at=item.created_at,
        valid_from=record.valid_from,
        valid_to=record.valid_to,
        updated_at=record.updated_at,
        superseded_by=record.superseded_by,
        supersedes=list(record.supersedes),
        created_by=record.created_by,
        evidence=evidence,
    )


def fact_view(item: MemoryItem, *, every_turn: Optional[InstructionState] = None) -> FactView:
    """``item`` (a fact row) with its text; ``every_turn`` marks an instruction (``instruction_states``)."""
    meta = fact_meta_view(item)
    record = item.fact
    assert record is not None
    return FactView(**meta.model_dump(), text=item.content, subject=record.subject, entities=list(record.entities),
                    every_turn=every_turn)


def memory_identity(*, tenant_id: str, project_id: str, principal_id: str,
                    conversation_id: Optional[str] = None) -> SimpleNamespace:
    """The identity a fact route acts as in the memory manager, with a dispatcher for vector indexing.

    ``dispatch`` runs each ``(command, data)`` on a worker and waits, so a
    fact written over HTTP is in the vector index when the route answers.
    A failure raises (the store fails loudly).
    """
    identity = SimpleNamespace(
        tenant_id=normalize_tenant_id(tenant_id),
        project_id=str(project_id).strip(),
        principal_id=str(principal_id).strip(),
        conversation_id=conversation_id,
        task_id="",
    )

    def _dispatch(pairs: List[Any]) -> List[str]:
        from ....core.workers import global_invoker

        global_invoker.initialize()
        ids: List[str] = []
        for command_fn, data in pairs:
            factory = cast(Callable[..., Any], command_fn)
            command = factory(
                task_id=str(uuid.uuid4()), conversation_id="", data=data,
                project_id=identity.project_id, tenant_id=identity.tenant_id, principal_id=identity.principal_id,
            )
            result = global_invoker.execute_command(command)
            payload = result.get("result") if isinstance(result, dict) and result.get("status") == "completed" else result
            if isinstance(payload, dict) and payload.get("status") == "error":
                err = payload.get("error") or {}
                raise RuntimeError(err.get("message") if isinstance(err, dict) else str(err))
            ids.append(str(getattr(command, "command_id", "")))
        return ids

    identity.dispatch = _dispatch
    return identity


__all__ = [
    "FactEvidenceView",
    "FactMetaView",
    "FactView",
    "MEMORY_EXPORT_ACTION",
    "MEMORY_FORGET_ACTION",
    "MEMORY_VIEW_ACTION",
    "fact_meta_view",
    "fact_view",
    "memory_identity",
]
