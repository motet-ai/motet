"""
Motet - Privacy API: the notice, retention, and deleting a person's data

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    What a member is told about who can see their data in their current
    organization and project, for Chat Explorer's Files and Memory panels
    and for an application's own UI:

    GET /api/v1/privacy/notice   the organization's admin data access
                                 (with_reason or off), the project's file
                                 sharing (members, admins or off), and the
                                 sentences a panel shows for each

    For the organization's admins:

    GET  /api/v1/privacy/retention                    how long each kind
                                                      of record is kept
    POST /api/v1/privacy/people/{id}/delete-all       delete all of one
                                                      person's files,
                                                      conversations, facts
                                                      and the project's
                                                      own accounts, and
                                                      redact their id on
                                                      the project's Audit
                                                      rows, with a reason

Dependencies:
    - motet.core.tenancy.tenant_registry: the setting and the project's file sharing
    - ..shared.auth / ..shared.identity: the caller and their project

Usage:
    curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/privacy/notice"

Notes:
    - Any signed-in member reads their own organization's notice; nothing
      in it is another person's data.
    - The sentences are the product's wording; a client shows them as
      given rather than writing its own.
"""

from __future__ import annotations

import asyncio
from typing import Dict, List, Optional, Tuple

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from ....core.tenancy.admin_data_access import AdminDataAccess
from ....core.tenancy.project_sharing import ProjectSharing
from ....core.types import Principal
from ..shared.auth import get_current_principal
from ..shared.identity import get_principal_context
from ..shared.scope import ManageAppScope, admin_project_scope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/privacy", tags=["privacy"])

ADMIN_ACCESS_TEXT: Dict[AdminDataAccess, str] = {
    AdminDataAccess.WITH_REASON: (
        "Your organization's admins can search and open your files and conversations and read your memories, "
        "inside a case or with a reason. Each time is recorded."
    ),
    AdminDataAccess.OFF: "Your organization's admins cannot open your files or conversations or read your memories.",
}
#: The short label a panel shows for each setting; the sentence is its tooltip.
ADMIN_ACCESS_LABEL: Dict[AdminDataAccess, str] = {
    AdminDataAccess.WITH_REASON: "Admins: with a reason",
    AdminDataAccess.OFF: "Admins: no access",
}
FILE_SHARING_LABEL: Dict[ProjectSharing, str] = {
    ProjectSharing.MEMBERS: "Private until shared",
    ProjectSharing.ADMINS: "Private; admins share",
    ProjectSharing.OFF: "Private",
}
FILE_SHARING_TEXT: Dict[ProjectSharing, str] = {
    ProjectSharing.MEMBERS: "Your files are private until you share one with the project.",
    ProjectSharing.ADMINS: "Your files are private. Only an admin can share a file with the project.",
    ProjectSharing.OFF: "Your files are private. Files are not shared in this project.",
}


class NoticeTag(BaseModel):
    """One part of the notice as a short label a panel shows, with the sentence it stands for."""

    key: str = Field(..., description="Which part: file_sharing, admin_access, tools_off, approval, record, review, "
                                      "checks or provider_tools", json_schema_extra={"example": "admin_access"})
    label: str = Field(..., description="The short label", json_schema_extra={"example": "Admins: with a reason"})
    text: str = Field(..., description="The full sentence the label stands for")


class PrivacyNotice(BaseModel):
    """Who can see a member's data in their organization and project."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="The project", json_schema_extra={"example": "default"})
    admin_data_access: str = Field(..., description="with_reason or off", json_schema_extra={"example": "with_reason"})
    file_sharing: str = Field(..., description="members, admins or off", json_schema_extra={"example": "members"})
    admin_access_text: str = Field(..., description="What the member is told about admins and their data")
    file_sharing_text: str = Field(..., description="What the member is told about their files")
    oversight_text: Optional[str] = Field(
        None, description="What the member is told about the oversight here: tools turned off, tools needing "
                          "approval and who sees those calls, whether the organization keeps a record of the "
                          "agents' actions and whether reviewers read it; null when none applies")
    tags: List[NoticeTag] = Field(
        default_factory=list, description="Every part as a short label with its sentence, in order: file sharing, "
                                          "admin access, then each oversight part that applies")


def _notice(tenant_id: str, project_id: str) -> PrivacyNotice:
    from ....core.tenancy.tenant_registry import TenantRegistry

    registry = TenantRegistry()
    setting = registry.get_tenant(tenant_id).admin_data_access
    sharing = registry.get_project(tenant_id, project_id).file_sharing
    from ....core.oversight.tool_policy import oversight_notice

    oversight = oversight_notice(tenant_id, project_id)
    tags = [NoticeTag(key="file_sharing", label=FILE_SHARING_LABEL[sharing], text=FILE_SHARING_TEXT[sharing]),
            NoticeTag(key="admin_access", label=ADMIN_ACCESS_LABEL[setting], text=ADMIN_ACCESS_TEXT[setting])]
    tags += [NoticeTag(key=key, label=label, text=text) for key, label, text in oversight.tags]
    return PrivacyNotice(tenant_id=tenant_id, project_id=project_id, admin_data_access=setting.value,
                         file_sharing=sharing.value, admin_access_text=ADMIN_ACCESS_TEXT[setting],
                         file_sharing_text=FILE_SHARING_TEXT[sharing], oversight_text=oversight.text, tags=tags)


@router.get(
    "/notice",
    response_model=PrivacyNotice,
    summary="Who can see my data",
    responses={200: {"description": "The notice for the caller's organization and project"},
               503: {"description": "The catalog could not be read"}},
)
async def get_privacy_notice(principal: Principal = Depends(get_current_principal)) -> PrivacyNotice:
    """The caller's organization's admin data access and project's file sharing, with the sentences to show."""
    project_id, tenant_id, _principal_id = get_principal_context(principal)
    try:
        return await asyncio.to_thread(_notice, tenant_id, project_id)
    except Exception as exc:
        logger.error("privacy_notice_unavailable", tenant_id=tenant_id, project_id=project_id, error=str(exc),
                     error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The privacy notice cannot be read right now")


class RetentionItem(BaseModel):
    """How long one kind of record is kept, and where that is set."""

    store: str = Field(..., description="What is kept", json_schema_extra={"example": "transcript_records"})
    label: str = Field(..., description="In words", json_schema_extra={"example": "Conversation search records"})
    days: Optional[int] = Field(None, description="Days kept; null means kept until deleted")
    set_by: str = Field(..., description="Who sets it and where", json_schema_extra={"example": "memory policy"})
    min_days: Optional[int] = Field(default=None, description="The fewest days the organization's admin may set here; null "
                                                      "when it is not set on this page", json_schema_extra={"example": 30})
    max_days: Optional[int] = Field(default=None, description="The most days the organization's admin may set here (the "
                                                      "platform's maximum)", json_schema_extra={"example": 730})
    default_days: Optional[int] = Field(default=None, description="The platform's default, kept when the organization sets "
                                                          "none", json_schema_extra={"example": 365})
    own_days: Optional[int] = Field(default=None, description="The organization's own setting; null when it keeps the "
                                                      "platform's default", json_schema_extra={"example": 180})


class RetentionResponse(BaseModel):
    """Every period the organization's data is kept for, in one place."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="The project the memory policy was resolved for")
    items: List[RetentionItem] = Field(default_factory=list, description="One row per kind of record")


def _workspace_retire_days() -> Optional[int]:
    """Days an idle workspace is kept after its release; None when the platform keeps them (a TTL of 0)."""
    from ....core.distributed.tenant_idle import workspace_retire_ttl_seconds

    ttl = int(workspace_retire_ttl_seconds())
    return max(1, round(ttl / 86400)) if ttl > 0 else None


def _retention(tenant_id: str, project_id: str) -> RetentionResponse:
    from ....core.audit.retention import cost_retention_days
    from ....core.distributed.seats.own_workspaces import DEFAULT_RETIRE_AFTER_DAYS
    from ....core.memory.policy import resolve_memory_policy
    from ....core.observability.seat_logs import effective_seat_log_retention_days
    from ....core.tenancy.tenant_domains import (
        MIN_AUDIT_RETENTION_DAYS,
        TenantDomainRegistry,
        effective_audit_retention_days,
        max_audit_retention_days,
        platform_audit_retention_days,
    )

    policy = resolve_memory_policy(tenant_id, project_id=project_id, agent_id=None)
    domain = TenantDomainRegistry().get_domain(tenant_id)
    search_days = policy.search_retention_days
    return RetentionResponse(tenant_id=tenant_id, project_id=project_id, items=[
        RetentionItem(store="transcript_records", label="Conversation search records (what was said, for search)",
                      days=search_days or None, set_by="the organization's memory policy"),
        RetentionItem(store="facts", label="Memory facts", days=policy.retention_days,
                      set_by="the organization's memory policy: older facts are deleted within 6 hours, standing "
                             "instructions kept (kept until forgotten when unset)"),
        RetentionItem(store="files", label="Files people upload", days=None,
                      set_by="the person or an admin deleting them (kept until deleted)"),
        RetentionItem(store="chat_files", label="Files from chats (tool results, screenshots, generated images)",
                      days=None, set_by="the person deleting them, one at a time, all at once, or with the chat "
                                       "they came from (kept until deleted)"),
        RetentionItem(store="workspaces", label="Workspaces (the files an agent or a skill made where it ran code)",
                      days=_workspace_retire_days(),
                      set_by="deleted with the conversation; one left idle is retired this many days after it was "
                             "last used (the platform)"),
        RetentionItem(store="own_workspaces",
                      label="Your own workspaces (files and packages kept beyond one chat, in the chats you attach "
                            "them to)",
                      days=DEFAULT_RETIRE_AFTER_DAYS,
                      set_by="the person: deleted when they delete it, or once unused this many days (their "
                             "setting, 90 by default, at most the organization's maximum); deleting a chat only "
                             "detaches it"),
        RetentionItem(store="activity_record", label="Activity record (what a case's diagnostics recorded)",
                      days=7, set_by="kept 7 days after the diagnostics part that recorded it ends; deleted with "
                                     "the conversation or the person's data"),
        RetentionItem(store="seat_logs", label="Seat logs", days=effective_seat_log_retention_days(domain),
                      set_by="the platform, per organization"),
        RetentionItem(store="audit_record", label="Audit record", days=effective_audit_retention_days(domain),
                      set_by=f"the organization's admin, {MIN_AUDIT_RETENTION_DAYS} to {max_audit_retention_days()} "
                             f"days (the platform's {platform_audit_retention_days()} when unset); older rows are "
                             "deleted",
                      min_days=MIN_AUDIT_RETENTION_DAYS, max_days=max_audit_retention_days(),
                      default_days=platform_audit_retention_days(),
                      own_days=(domain.audit_retention_days or None) if domain is not None else None),
        RetentionItem(store="cost_history", label="Cost and usage history", days=cost_retention_days(),
                      set_by="the platform"),
    ])


@router.get(
    "/retention",
    response_model=RetentionResponse,
    summary="How long the organization's data is kept",
    responses={200: {"description": "One row per kind of record"}, 403: {"description": "Needs an admin"},
               503: {"description": "A setting could not be read"}},
)
async def get_retention(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> RetentionResponse:
    """For the organization's admins: how long each kind of record is kept and who sets it. Each store keeps
    enforcing its own retention; this is the one place to read them together."""
    tenant_id, project_id = admin_project_scope(principal, scope)
    try:
        return await asyncio.to_thread(_retention, tenant_id, project_id)
    except Exception as exc:
        logger.error("retention_unavailable", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The retention settings cannot be read right now")


PERSON_DATA_DELETED = "api.person_data_deleted"


class PersonDataDeleteRequest(BaseModel):
    """Delete all of one person's data in the project: files, conversations, memory facts and accounts, as chosen."""

    reason: str = Field(..., min_length=5, max_length=500, description="Why, kept on the Audit row",
                        json_schema_extra={"example": "Account closed, HR ticket 91"})
    files: bool = Field(default=True, description="Delete every file and artifact they stored in the project")
    conversations: bool = Field(default=True, description="Delete every conversation they had in the project")
    facts: bool = Field(default=True, description="Forget every memory fact about them in the project")
    accounts: bool = Field(default=True, description="Remove each of their Lockbox entries that is this project's "
                                                     "own (a sign-in is revoked at its service where it can be), "
                                                     "with the uses it served. An entry of theirs that serves every "
                                                     "project stays")
    audit: bool = Field(default=True, description="Replace their id on the project's Audit rows written so far, as "
                                                  "the actor and as the person acted on, with a one-way stand-in")

    @model_validator(mode="after")
    def _something(self) -> "PersonDataDeleteRequest":
        if not (self.files or self.conversations or self.facts or self.accounts or self.audit):
            raise ValueError("Choose at least one of files, conversations, facts, accounts and audit")
        return self


class PersonDataDeleteResponse(BaseModel):
    """What was deleted."""

    person_id: str = Field(..., description="Whose data")
    files_deleted: int = Field(default=0, description="Artifacts deleted")
    files_failed: int = Field(default=0, description="Artifacts that could not be deleted")
    conversations_deleted: int = Field(default=0, description="Conversations deleted (with their isolated descendants)")
    conversations_failed: int = Field(default=0, description="Conversations that could not be deleted")
    facts_deleted: int = Field(default=0, description="Memory facts forgotten")
    accounts_removed: int = Field(default=0, description="Lockbox entries of the project's own removed")
    accounts_failed: int = Field(default=0, description="Lockbox entries that could not be removed")
    audit_redacted: bool = Field(default=False, description="Their id is being replaced on the project's Audit rows "
                                                            "(false when not asked, or when it could not be started: "
                                                            "run the delete again)")
    redacted_id: str = Field(default="", description="The stand-in their Audit rows carry once redacted",
                             json_schema_extra={"example": "redacted-3f1c9a0b7e2d4c6a8b1e0f9d2c3b4a5e"})


def _record_person_delete(principal: Principal, *, tenant_id: str, project_id: str, person_id: str,
                          body: PersonDataDeleteRequest) -> None:
    """The deletion's Audit row, written strictly before anything is deleted."""
    import uuid
    from datetime import datetime, timezone

    from ....core.audit.events import record_api_action

    what = ", ".join(k for k in ("files", "conversations", "facts", "accounts", "audit") if getattr(body, k))
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": PERSON_DATA_DELETED, "tenant_id": tenant_id,
        "project_id": project_id, "principal_id": principal.id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "subject_id": person_id, "access_basis": "reason", "item_ref": f"person:{person_id}",
        "detail": f"{' '.join(body.reason.split())} (deleted: {what})",
    }, strict=True)


async def _remove_person_accounts(tenant_id: str, project_id: str, person_id: str) -> Tuple[int, int]:
    """Remove each Lockbox entry of the person that is the project's own: ``(removed, failed)``.

    A sign-in is revoked at its service where it can be; the uses the entry served are forgotten with it.
    """
    from ....core.security.lockbox import get_lockbox
    from .lockbox import lockbox_services

    lockbox = get_lockbox()
    removed = failed = 0
    for entry in sorted(await asyncio.to_thread(lockbox_services, tenant_id)):
        try:
            removed += bool(await lockbox.remove(entry, tenant_id, person_id, project=project_id))
        except Exception as exc:  # one entry's failure does not stop the others; it is counted
            failed += 1
            logger.warning("person_account_remove_failed", tenant_id=tenant_id, person_id=person_id, entry=entry,
                           error=str(exc), error_type=type(exc).__name__)
    return removed, failed


@router.post(
    "/people/{person_id}/delete-all",
    response_model=PersonDataDeleteResponse,
    summary="Delete all of a person's data in the project and redact their Audit rows (admins, with a reason, recorded)",
    responses={200: {"description": "What was deleted"}, 403: {"description": "Needs an admin"},
               503: {"description": "The Audit row could not be written; nothing was deleted"}},
)
async def delete_person_data(
    person_id: str,
    body: PersonDataDeleteRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> PersonDataDeleteResponse:
    """For the organization's admins, under either setting (removing someone's data does not read it): delete
    every file, conversation and memory fact of one person in the project, remove the Lockbox entries of theirs
    that are the project's own, and replace their id on the project's Audit rows with a one-way stand-in, as chosen. An access row (``api.person_data_deleted``, basis reason) is
    written first; nothing is shown of what is deleted."""
    from ....core.artifacts import get_artifact_store
    from ....core.artifacts.deletion import delete_principal_artifacts
    from ....core.conversations.registry import list_project_conversations_sync
    from .conversations import _clear_as
    from .memories import forget_all_person_facts

    tenant_id, project_id = admin_project_scope(principal, scope)
    try:
        await asyncio.to_thread(_record_person_delete, principal, tenant_id=tenant_id, project_id=project_id,
                                person_id=person_id, body=body)
    except Exception as exc:
        logger.error("person_data_delete_unrecorded", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing was deleted")
    out = PersonDataDeleteResponse(person_id=person_id)
    if body.files:
        out.files_deleted, out.files_failed = await asyncio.to_thread(
            delete_principal_artifacts, get_artifact_store(), tenant_id=tenant_id, project_id=project_id,
            principal_id=person_id)
    if body.conversations:
        rows, _more = await asyncio.to_thread(list_project_conversations_sync, project_id, tenant_id,
                                              owner_id=person_id, limit=None)
        for row in [r for r in rows if not r.get("parent_conversation_id")]:
            try:
                await _clear_as(str(row["id"]), project_id=project_id, tenant_id=tenant_id, principal_id=person_id,
                                operation=PERSON_DATA_DELETED)
                out.conversations_deleted += 1
            except Exception as exc:  # one conversation's failure does not stop the others; it is counted
                out.conversations_failed += 1
                logger.warning("person_conversation_delete_failed", tenant_id=tenant_id, person_id=person_id,
                               conversation_id=row.get("id"), error=str(exc), error_type=type(exc).__name__)
    if body.conversations:
        # What agents did for them (the activity record), with their conversations.
        from ....core.activity.record import forget as forget_activity

        try:
            await asyncio.to_thread(forget_activity, tenant_id, principal_id=person_id, project_id=project_id)
        except Exception as exc:
            logger.error("person_activity_delete_failed", tenant_id=tenant_id, person_id=person_id, error=str(exc),
                         error_type=type(exc).__name__)
            out.conversations_failed += 1
    if body.facts:
        out.facts_deleted = await forget_all_person_facts(principal, tenant_id=tenant_id, project_id=project_id,
                                                          person_id=person_id)
    if body.accounts:
        out.accounts_removed, out.accounts_failed = await _remove_person_accounts(tenant_id, project_id, person_id)
    if body.audit:
        # Last, so the rows this deletion wrote (its own access row among them) are redacted too.
        from ....core.audit.events import redact_principal

        try:
            out.redacted_id = await asyncio.to_thread(redact_principal, tenant_id, project_id, person_id)
            out.audit_redacted = True
        except Exception as exc:
            logger.error("person_audit_redaction_failed", tenant_id=tenant_id, project_id=project_id,
                         person_id=person_id, error=str(exc), error_type=type(exc).__name__)
    logger.info("person_data_deleted", tenant_id=tenant_id, project_id=project_id, person_id=person_id,
                files=out.files_deleted, conversations=out.conversations_deleted, facts=out.facts_deleted,
                accounts=out.accounts_removed, audit_redacted=out.audit_redacted)
    return out


__all__ = ["router"]
