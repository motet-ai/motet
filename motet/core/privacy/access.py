"""
Motet - The one check on reading a person's content, and its access row

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    Every read of a person's content (a file, their memory facts, a
    conversation) asks one
    question here: may this reader read this item, and on what basis?
    ``content_access`` answers with an ``Access`` naming the basis, or
    raises ``AccessRefused`` naming why not. No surface decides on its own.

    The bases, in the order they are weighed:
    - ``owner``: the item is the reader's own.
    - ``project_share``: the owner shared it with the project the reader
      is acting in (files).
    - ``case``: an open case's access part (a ``case_access`` grant) that
      covers the item, held by an admin, while the organization's
      ``admin_data_access`` is ``with_reason``.
    - ``support_share``: the person shared it with support (whatever the
      setting; it is the person's own consent).
    - ``approval`` / ``review``: an approver's or reviewer's grant over the
      item (approvals under any setting, reviews under ``with_reason``).
    - ``reason``: an admin gave a reason (5 to 500 characters) for this one
      read, under ``with_reason``.

    The first two are ordinary reads (``ordinary_access``). Every read but
    the owner's writes one access row (``record_access``) before anything is
    returned: reader, basis, grant, whose content, which item, the reason.
    The bases after the first two are exceptions to privacy
    (``EXCEPTIONAL_BASES``): Manage's "Access to people's data" shows those;
    a project share's row is file activity, kept for security review and
    the file's owner.

Dependencies:
    - motet.core.privacy.grants: ``Grant`` and whether one covers an item
    - motet.core.tenancy.admin_data_access: the organization's setting
    - motet.core.audit.events: the access row (an API action, written strictly)

Usage:
    from motet.core.privacy.access import Item, ItemKind, Reader, content_access, record_access

    item = Item(ItemKind.FILE, artifact_id, owner_id=owner, tenant_id="acme", project_id="default")
    reader = Reader(principal_id=admin_id, project_id="default", admin=True)
    access = content_access(reader, item, setting=setting, grants=grants, reason="Ticket 4411")
    record_access(access, reader, item, action="api.file_view")

Notes:
    - Pure: the caller loads the setting and the reader's grants
      (``motet.interfaces.api.shared.content_access`` does, for the API).
    - Agents, tools and bundles read through ``ordinary_access`` only: no
      tool, command or upcall reads another person's private items.
    - A grant held by someone who is no longer an admin gives no case read;
      a support share, approval or review does not need the admin role.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, FrozenSet, Optional, Sequence

import structlog

from motet.core.privacy.grants import Grant, GrantKind
from motet.core.tenancy.admin_data_access import AdminDataAccess

logger = structlog.get_logger(__name__)

#: A reason given for a single read: at least this many characters (whitespace trimmed) ...
REASON_MIN_CHARS = 5
#: ... and at most this many.
REASON_MAX_CHARS = 500


class AccessBasis(str, Enum):
    """What allows a read of a person's content."""

    OWNER = "owner"
    PROJECT_SHARE = "project_share"
    CASE = "case"
    SUPPORT_SHARE = "support_share"
    APPROVAL = "approval"
    REVIEW = "review"
    REASON = "reason"


#: The bases that are exceptions to privacy: what "Access to people's data" shows.
EXCEPTIONAL_BASES: FrozenSet[AccessBasis] = frozenset(set(AccessBasis) - {AccessBasis.OWNER, AccessBasis.PROJECT_SHARE})


class ItemKind(str, Enum):
    """What kind of a person's content an item is."""

    FILE = "file"
    MEMORY = "memory"
    CONVERSATION = "conversation"
    #: What a person's command produced: the output its code wrote (seat log content lines).
    COMMAND = "command"
    #: An agent's action for a person: a call waiting for approval (its tool and arguments), or an
    #: action record entry (a tool call's arguments and result, a turn's message and reply).
    ACTION = "action"


class RefusalWhy(str, Enum):
    """Why a read was refused."""

    #: Not the reader's, not shared with them, and they are not an admin: answer as if it does not exist.
    NOT_YOURS = "not_yours"
    #: The organization's ``admin_data_access`` is ``off``.
    ADMIN_ACCESS_OFF = "admin_access_off"
    #: An admin read under ``with_reason`` needs an open case or a reason of 5 to 500 characters.
    REASON_NEEDED = "reason_needed"


@dataclass(frozen=True)
class Item:
    """One item of a person's content. ``item_id`` is the file's id, or the person's id for their facts."""

    kind: ItemKind
    item_id: str
    owner_id: str
    tenant_id: str
    project_id: str
    #: Shared with its project by its owner (files).
    shared: bool = False
    agent_id: Optional[str] = None

    @property
    def ref(self) -> str:
        return f"{self.kind.value}:{self.item_id}"


@dataclass(frozen=True)
class Reader:
    """Who is reading, in which project, and whether they are an admin of the item's organization (or staff)."""

    principal_id: str
    project_id: Optional[str]
    admin: bool = False


@dataclass(frozen=True)
class Access:
    """A read the check allowed: its basis, the grant it stands on, the reason given."""

    basis: AccessBasis
    grant_id: Optional[str] = None
    reason: str = ""

    @property
    def exceptional(self) -> bool:
        return self.basis in EXCEPTIONAL_BASES

    @property
    def recorded(self) -> bool:
        """Every read but the owner's writes an access row."""
        return self.basis is not AccessBasis.OWNER


class AccessRefused(Exception):
    """A read the check refused, and why."""

    def __init__(self, why: RefusalWhy, message: str) -> None:
        super().__init__(message)
        self.why = why
        self.message = message


# Which grants can open which kinds of item, and the basis each gives. A
# reviewer or approver reads the agent's actions, never a person's files or facts.
# A support share names its items (``conversation:<id>@<turn>``, ``file:<id>``):
# it opens those turns and files to the admin who picked it up, never the rest.
# An approver opens the action waiting for them (its tool and arguments), nothing else; a
# reviewer opens the action record entries in their project or agent.
_GRANT_BASES: Dict[ItemKind, Dict[GrantKind, AccessBasis]] = {
    ItemKind.FILE: {GrantKind.CASE_ACCESS: AccessBasis.CASE, GrantKind.SUPPORT_SHARE: AccessBasis.SUPPORT_SHARE},
    ItemKind.MEMORY: {GrantKind.CASE_ACCESS: AccessBasis.CASE},
    ItemKind.CONVERSATION: {GrantKind.CASE_ACCESS: AccessBasis.CASE, GrantKind.SUPPORT_SHARE: AccessBasis.SUPPORT_SHARE},
    ItemKind.COMMAND: {GrantKind.CASE_ACCESS: AccessBasis.CASE},
    ItemKind.ACTION: {GrantKind.APPROVER: AccessBasis.APPROVAL, GrantKind.REVIEWER: AccessBasis.REVIEW,
                      GrantKind.CASE_ACCESS: AccessBasis.CASE},
}

# The bases an organization set to ``off`` still allows.
_ALLOWED_WHEN_OFF: FrozenSet[AccessBasis] = frozenset({AccessBasis.SUPPORT_SHARE, AccessBasis.APPROVAL})
# The bases only an admin of the organization stands on.
_ADMIN_BASES: FrozenSet[AccessBasis] = frozenset({AccessBasis.CASE, AccessBasis.REASON})


def ordinary_access(reader: Reader, item: Item) -> Optional[Access]:
    """The reader's own item, or one its owner shared with the project they act in; None otherwise."""
    if reader.principal_id and reader.principal_id == item.owner_id:
        return Access(AccessBasis.OWNER)
    if item.shared and reader.project_id == item.project_id:
        return Access(AccessBasis.PROJECT_SHARE)
    return None


def _reason_text(reason: Optional[str]) -> str:
    return " ".join((reason or "").split())


def content_access(reader: Reader, item: Item, *, setting: AdminDataAccess, grants: Sequence[Grant] = (),
                   reason: Optional[str] = None, now: Optional[datetime] = None) -> Access:
    """The basis on which ``reader`` may read ``item``; raises ``AccessRefused`` naming why not.

    ``grants`` are the reader's grants (any; only active ones covering the
    item count). ``reason`` is a single read's reason, used only when no
    grant applies.
    """
    ordinary = ordinary_access(reader, item)
    if ordinary is not None:
        return ordinary
    moment = now or datetime.now(timezone.utc)
    bases = _GRANT_BASES.get(item.kind, {})
    off = setting is AdminDataAccess.OFF
    for grant in grants:
        basis = bases.get(grant.kind)
        if basis is None or grant.holder_id != reader.principal_id or not grant.covers(item, now=moment):
            continue
        if basis in _ADMIN_BASES and not reader.admin:
            continue
        if off and basis not in _ALLOWED_WHEN_OFF:
            continue
        # A support share's reason is the person's message: their words, never an access row's detail.
        reason = "" if basis is AccessBasis.SUPPORT_SHARE else grant.reason
        return Access(basis, grant_id=grant.grant_id, reason=reason)
    if not reader.admin:
        raise AccessRefused(RefusalWhy.NOT_YOURS, "Not found")
    if off:
        raise AccessRefused(RefusalWhy.ADMIN_ACCESS_OFF,
                            "This organization's admin data access is off: only the person reads their own data")
    text = _reason_text(reason)
    if not REASON_MIN_CHARS <= len(text) <= REASON_MAX_CHARS:
        raise AccessRefused(
            RefusalWhy.REASON_NEEDED,
            f"Reading another person's data needs an open case or a reason of {REASON_MIN_CHARS} to "
            f"{REASON_MAX_CHARS} characters",
        )
    return Access(AccessBasis.REASON, reason=text)


def record_access(access: Access, reader: Reader, item: Item, *, action: str) -> None:
    """Write the access row of a read by anyone but the owner before it happens; nothing for the owner's.

    ``action`` is the row's type (``api.file_view``, ``api.file_download``,
    ``api.memory_view``, ...). Raises when the row cannot be appended, so the
    caller returns nothing (503).
    """
    if not access.recorded:
        return
    from motet.core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()),
        "command_type": action,
        "tenant_id": item.tenant_id,
        "project_id": item.project_id,
        "principal_id": reader.principal_id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "detail": access.reason,
        "subject_id": item.owner_id,
        "access_basis": access.basis.value,
        "grant_id": access.grant_id or "",
        "item_ref": item.ref,
    }, strict=True)
    logger.info("content_access_recorded", action=action, tenant_id=item.tenant_id, project_id=item.project_id,
                reader_id=reader.principal_id, subject_id=item.owner_id, basis=access.basis.value,
                grant_id=access.grant_id, item_ref=item.ref)


__all__ = [
    "Access", "AccessBasis", "AccessRefused", "EXCEPTIONAL_BASES", "Item", "ItemKind", "REASON_MAX_CHARS",
    "REASON_MIN_CHARS", "Reader", "RefusalWhy", "content_access", "ordinary_access", "record_access",
]
