"""
Motet - Commands: shelved conversations, served by the platform for a tenant's seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    A seat cannot reach Postgres, where a shelved conversation's rows are
    (``records.kv``). These commands run on the platform worker for the
    tenant that asks (``require_platform_or_seat_of``), in the caller's
    project:

    - ``core.conversation_unshelve``: put the conversation back into the
      tenant's Valkey (a turn in it, or deleting it, asks first);
    - ``core.conversation_shelf_page``: a page of its transcript rows;
    - ``core.conversation_shelf_search``: the exchanges of shelved
      conversations nearest a query vector;
    - ``core.conversation_older_search``: the detailed search, every
      shelved exchange of the asking person in the project (the newest
      ``OLDER_SCAN_CAP``) compared with a query vector.

    Rows come back sealed, as Valkey held them; the seat opens them.

Dependencies:
    - motet.core.records.conversation_shelf: the reads and the restore
    - motet.core.audit.ingest: ``audit_database_url`` (the record's login)
    - motet.core.distributed.redis_manager: a client that returns bytes

Usage:
    from motet.core.conversations import shelf
    shelf.unshelve("acme", "default", "ada", conversation_id)   # sends core.conversation_unshelve

Notes:
    - Every command is in ``PLATFORM_COMMANDS`` and the routing filter's
      ``SEAT_REQUEST_COMMANDS``.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from typing import Any, Dict, Iterator

from motet import motet
from motet.core.commands.command_data_classes import (
    ConversationOlderSearchData,
    ConversationShelfData,
    ConversationShelfPageData,
    ConversationShelfSearchData,
)

#: The detailed search reads at most this many of a person's newest shelved exchange vectors.
OLDER_SCAN_CAP = 20_000


def _caller(motet_ctx: Any, command: str) -> tuple:
    from motet.core.tenancy.caller import require_platform_or_seat_of

    tenant_id = str(getattr(motet_ctx, "tenant_id", None) or "")
    project_id = str(getattr(motet_ctx, "project_id", None) or "") or "default"
    require_platform_or_seat_of(motet_ctx, command, tenant_id)
    return tenant_id, project_id


@contextmanager
def _record() -> Iterator[Any]:
    import psycopg

    from motet.core.audit.ingest import audit_database_url

    url = audit_database_url()
    if not url:
        raise RuntimeError("no audit database on this worker: a shelved conversation cannot be read")
    with psycopg.connect(url, autocommit=True) as conn:
        yield conn


def _binary_redis() -> Any:
    from motet.core.distributed.redis_manager import get_redis_manager

    return get_redis_manager().get_sync_binary_client("conversation_shelf")


@motet.command(
    description=("Put one of the caller's shelved conversations back into its tenant's Valkey from Postgres. Runs on "
                 "the platform worker for the asking seat's tenant; a turn in a shelved conversation sends it first."),
    timeout_seconds=60,
)
def conversation_unshelve(data: ConversationShelfData, motet: Any = None) -> Dict[str, Any]:
    """The rows written back (``restored``) and those Valkey already held (``present``)."""
    from motet.core.records.conversation_shelf import restore_conversation

    tenant_id, project_id = _caller(motet, "core.conversation_unshelve")
    with _record() as conn:
        return restore_conversation(_binary_redis(), conn, tenant_id, project_id, data.conversation_id)


@motet.command(
    description=("Read a page of a shelved conversation's transcript rows from Postgres, sealed, oldest first. Runs "
                 "on the platform worker for the asking seat's tenant, which opens the rows."),
    timeout_seconds=30,
)
def conversation_shelf_page(data: ConversationShelfPageData, motet: Any = None) -> Dict[str, Any]:
    """``rows`` (key, value, b64) and ``more`` when older rows remain."""
    from motet.core.records.conversation_shelf import shelved_page

    tenant_id, project_id = _caller(motet, "core.conversation_shelf_page")
    with _record() as conn:
        return shelved_page(conn, tenant_id, project_id, data.conversation_id, before=data.before, count=data.count)


@motet.command(
    description=("Score the exchanges of shelved conversations against a query vector from Postgres and return the "
                 "best of each, sealed, with their cosine similarities. Runs on the platform worker for the asking "
                 "seat's tenant."),
    timeout_seconds=30,
)
def conversation_shelf_search(data: ConversationShelfSearchData, motet: Any = None) -> Dict[str, Any]:
    """``rows`` (key, value, b64) best first and their ``similarities``."""
    from motet.core.records.conversation_shelf import shelved_exchanges

    tenant_id, project_id = _caller(motet, "core.conversation_shelf_search")
    with _record() as conn:
        return shelved_exchanges(conn, tenant_id, project_id, data.conversation_ids,
                                 base64.b64decode(data.query_vector), per_conversation=data.per_conversation)


@motet.command(
    description=("Compare every shelved exchange of the asking person in this project (the newest 20,000 at most) "
                 "with a query vector from Postgres and return the best, sealed, with their cosine similarities. "
                 "Runs on the platform worker for the asking seat's tenant; nothing is written."),
    timeout_seconds=60,
)
def conversation_older_search(data: ConversationOlderSearchData, motet: Any = None) -> Dict[str, Any]:
    """``rows`` (key, value, b64) best first, their ``similarities``, and ``scanned``, ``skipped``, ``capped``."""
    from motet.core.records.conversation_shelf import older_exchanges

    tenant_id, project_id = _caller(motet, "core.conversation_older_search")
    principal_id = str(getattr(motet, "principal_id", None) or "")
    if not principal_id:
        raise PermissionError("core.conversation_older_search searches one person's conversations: no principal")
    with _record() as conn:
        return older_exchanges(conn, tenant_id, project_id, principal_id, base64.b64decode(data.query_vector),
                               limit=data.limit, cap=OLDER_SCAN_CAP, at_from=data.at_from, at_to=data.at_to)


__all__ = ["OLDER_SCAN_CAP", "conversation_older_search", "conversation_shelf_page", "conversation_shelf_search",
           "conversation_unshelve"]
