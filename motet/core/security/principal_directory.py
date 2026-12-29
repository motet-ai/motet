"""
Motet - Principal directory: who a principal id is, per tenant

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The audit and cost records name a person by principal id (the identity
    provider's subject). ``catalog.principals`` keeps, per tenant, the
    display name, email and roles the last time the API authenticated that
    principal, and what kind of principal it is (``person``,
    ``service_account``, ``api_key`` or ``header``), so Manage can show a
    person instead of a UUID, find one by name or email, and list an
    organization's people.

    - ``note_seen(principal)`` is called by the API's authentication
      dependency. It writes at most once every ``NOTE_INTERVAL_SECONDS``
      per principal in this process, and at once when the name, email,
      roles or kind changed, on a thread off the request.
    - ``PrincipalDirectory.lookup`` resolves the ids on a page;
      ``PrincipalDirectory.search`` finds people by name, email or id.
      Both read one tenant, or every tenant for a platform admin.
    - ``PrincipalDirectory.people`` lists one tenant's members (kind
      ``person``, signed in by the stack's own sign-in) by name (else
      email, else id), for Organization › People.
    - A person one of the organization's identity providers signed in has
      a row that names the provider (``provider``) and no email; ``lookup``
      and ``search`` find them, ``people`` leaves them out.
    - ``PrincipalDirectory.provider_people`` lists the people one identity
      provider signed in, most recently seen first, a page at a time, and
      ``provider_people_count`` counts them.

Dependencies:
    - motet.core.records.catalog: the catalog pool (``MOTET_CATALOG_DATABASE_URL``)
    - motet.core.workers.concurrency_primitives: ``WorkerLock`` for the write throttle

Usage:
    from motet.core.security.principal_directory import get_principal_directory, note_seen
    note_seen(principal)                       # from the API's auth dependency
    names = get_principal_directory().lookup(["acme"], ["2e42ed13-…"])
    names["2e42ed13-…"].email                  # "admin@acme.localhost"
    people = get_principal_directory().search(["acme"], "acme", limit=20)
    members = get_principal_directory().people("acme")   # [PrincipalEntry(..., roles=("tenant-admin",), kind="person")]
    page = get_principal_directory().provider_people("acme", "portal", limit=50)
    older = get_principal_directory().provider_people("acme", "portal", before=(page[-1].last_seen_at, page[-1].principal_id))

Notes:
    - Only processes with ``MOTET_CATALOG_DATABASE_URL`` record anyone (the
      API); elsewhere ``note_seen`` does nothing.
    - A principal the API has not authenticated since the directory began
      has no row; callers show the id. So someone added in the identity
      provider who has not signed in yet is not among ``people``.
    - Roles are the ones the principal's token carried after scoping
      (``scope_roles``): a role changed in the identity provider shows at
      the person's next sign-in or token refresh.
    - An empty name or email from the identity provider does not erase a
      known one.
    - Deleting a tenant deletes its rows (``tenant_purge``).
    - A provider's people are read through the partial index
      ``principals_provider_seen`` (tenant, provider, last seen), so a page
      costs the same however many people the provider has.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

import structlog

from motet.core.records.catalog import CATALOG_DATABASE_URL_ENV, CatalogTable
from motet.core.records.slot import RecordSlot
from motet.core.workers.concurrency_primitives import WorkerLock
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

TABLE = "catalog.principals"
NOTE_INTERVAL_SECONDS = 300.0
MAX_LOOKUP_IDS = 500
MAX_SEARCH_RESULTS = 100
MAX_PEOPLE = 1000
MAX_PROVIDER_PEOPLE_PAGE = 200
PERSON = "person"
_RECENT_MAX = 10_000

_UPSERT_SQL = (
    f"INSERT INTO {TABLE} (tenant_id, principal_id, display_name, email, roles, kind, provider) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (tenant_id, principal_id) DO UPDATE SET "
    f"display_name = CASE WHEN EXCLUDED.display_name <> '' THEN EXCLUDED.display_name ELSE {TABLE}.display_name END, "
    f"email = CASE WHEN EXCLUDED.email <> '' THEN EXCLUDED.email ELSE {TABLE}.email END, "
    "roles = EXCLUDED.roles, kind = EXCLUDED.kind, provider = EXCLUDED.provider, last_seen_at = now()"
)
_COLUMNS = "tenant_id, principal_id, display_name, email, last_seen_at, roles, kind, first_seen_at, provider"


@dataclass(frozen=True)
class PrincipalEntry:
    """What the directory knows about one principal in one tenant."""

    tenant_id: str
    principal_id: str
    display_name: str = ""
    email: str = ""
    last_seen_at: Optional[datetime] = None
    roles: Tuple[str, ...] = ()
    kind: str = PERSON
    first_seen_at: Optional[datetime] = None
    #: The organization's identity provider that signed the person in; empty for the stack's own sign-in.
    provider: str = ""


class PrincipalNote(NamedTuple):
    """One write to the directory: who authenticated, as what, with which roles."""

    tenant_id: str
    principal_id: str
    display_name: str
    email: str
    roles: Tuple[str, ...] = ()
    kind: str = PERSON
    provider: str = ""


def principal_label(principal: Any) -> Tuple[str, str]:
    """(display name, email) for an authenticated principal, from its fields or its token's claims."""
    claims = getattr(principal, "claims", None) or {}
    name = (getattr(principal, "display_name", None) or claims.get("name") or "").strip()
    if not name:
        name = f"{claims.get('given_name') or ''} {claims.get('family_name') or ''}".strip()
    if not name:
        name = str(claims.get("preferred_username") or "").strip()
    email = str(getattr(principal, "email", None) or claims.get("email") or "").strip()
    return name, email


def principal_kind(principal: Any) -> str:
    """``person`` for an identity-provider sign-in, else the kind its claims name (``service_account``, …)."""
    claims = getattr(principal, "claims", None) or {}
    return str(claims.get("type") or PERSON)


def _row(values: Sequence[Any]) -> PrincipalEntry:
    tenant_id, principal_id, display_name, email, last_seen_at, roles, kind, first_seen_at, provider = values
    return PrincipalEntry(tenant_id=str(tenant_id), principal_id=str(principal_id), display_name=display_name or "",
                          email=email or "", last_seen_at=last_seen_at, roles=tuple(roles or ()),
                          kind=kind or PERSON, first_seen_at=first_seen_at, provider=provider or "")


def _like(text: str) -> str:
    """``text`` as a case-insensitive substring pattern, its LIKE wildcards escaped."""
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class PrincipalDirectory:
    """What the API needs from the directory."""

    def note(self, note: PrincipalNote) -> None:
        raise NotImplementedError

    def lookup(self, tenant_ids: Optional[Sequence[str]], principal_ids: Iterable[str]) -> Dict[str, PrincipalEntry]:
        raise NotImplementedError

    def search(self, tenant_ids: Optional[Sequence[str]], query: str, *, limit: int = 20) -> List[PrincipalEntry]:
        raise NotImplementedError

    def people(self, tenant_id: str, *, limit: int = MAX_PEOPLE) -> List[PrincipalEntry]:
        raise NotImplementedError

    def provider_people(self, tenant_id: str, provider: str, *, limit: int = 50,
                        before: Optional[Tuple[datetime, str]] = None) -> List[PrincipalEntry]:
        raise NotImplementedError

    def provider_people_count(self, tenant_id: str, provider: str) -> int:
        raise NotImplementedError


class PostgresPrincipalDirectory(CatalogTable, PrincipalDirectory):
    """``catalog.principals`` through the catalog login."""

    def note(self, note: PrincipalNote) -> None:
        params = (note.tenant_id, note.principal_id, note.display_name, note.email, list(note.roles), note.kind,
                  note.provider)
        self.pool.run("principal_note", lambda cur: cur.execute(_UPSERT_SQL, params))

    def lookup(self, tenant_ids: Optional[Sequence[str]], principal_ids: Iterable[str]) -> Dict[str, PrincipalEntry]:
        """Each known id's entry; ``tenant_ids`` None reads every tenant (the most recently seen entry wins)."""
        ids = sorted({str(i) for i in principal_ids if i})[:MAX_LOOKUP_IDS]
        if not ids or tenant_ids is not None and not tenant_ids:
            return {}

        def _fn(cur: Any) -> Dict[str, PrincipalEntry]:
            clause, params = ("", [ids]) if tenant_ids is None else (" AND tenant_id = ANY(%s)", [ids, list(tenant_ids)])
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE} WHERE principal_id = ANY(%s){clause} "
                        "ORDER BY last_seen_at ASC", params)
            # Ascending, so a later row (seen more recently) replaces an earlier one.
            return {entry.principal_id: entry for entry in map(_row, cur.fetchall())}

        return self.pool.run("principal_lookup", _fn)

    def search(self, tenant_ids: Optional[Sequence[str]], query: str, *, limit: int = 20) -> List[PrincipalEntry]:
        """People whose name or email contains ``query`` (any case), or whose id is ``query``; most recent first."""
        if tenant_ids is not None and not tenant_ids:
            return []
        text = (query or "").strip()
        clauses: List[str] = []
        params: List[Any] = []
        if tenant_ids is not None:
            clauses.append("tenant_id = ANY(%s)")
            params.append(list(tenant_ids))
        if text:
            clauses.append("(principal_id = %s OR lower(display_name) LIKE %s OR lower(email) LIKE %s)")
            params.extend([text, _like(text), _like(text)])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), MAX_SEARCH_RESULTS)))

        def _fn(cur: Any) -> List[PrincipalEntry]:
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE}{where} ORDER BY last_seen_at DESC LIMIT %s", params)
            return [_row(values) for values in cur.fetchall()]

        return self.pool.run("principal_search", _fn)

    def people(self, tenant_id: str, *, limit: int = MAX_PEOPLE) -> List[PrincipalEntry]:
        """The tenant's members (kind ``person``, signed in by the stack's own sign-in) by the name they show under
        (else email, else id); at most ``limit``. The people an identity provider of the organization signed in
        are not members and are not listed."""
        params = [tenant_id, PERSON, max(1, min(int(limit), MAX_PEOPLE))]

        def _fn(cur: Any) -> List[PrincipalEntry]:
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE} WHERE tenant_id = %s AND kind = %s AND provider = '' "
                        "ORDER BY lower(COALESCE(NULLIF(display_name, ''), NULLIF(email, ''), principal_id)), principal_id "
                        "LIMIT %s", params)
            return [_row(values) for values in cur.fetchall()]

        return self.pool.run("principal_people", _fn)

    def provider_people(self, tenant_id: str, provider: str, *, limit: int = 50,
                        before: Optional[Tuple[datetime, str]] = None) -> List[PrincipalEntry]:
        """The people ``provider`` signed in to the tenant, most recently seen first; at most ``limit``.

        ``before`` is the (last seen, id) of the last entry of the previous page: the page starts after it.
        """
        if not provider:
            return []
        clause = ""
        params: List[Any] = [tenant_id, provider]
        if before is not None:
            clause = " AND (last_seen_at, principal_id) < (%s, %s)"
            params.extend([before[0], before[1]])
        params.append(max(1, min(int(limit), MAX_PROVIDER_PEOPLE_PAGE)))

        def _fn(cur: Any) -> List[PrincipalEntry]:
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE} WHERE tenant_id = %s AND provider = %s{clause} "
                        "ORDER BY last_seen_at DESC, principal_id DESC LIMIT %s", params)
            return [_row(values) for values in cur.fetchall()]

        return self.pool.run("principal_provider_people", _fn)

    def provider_people_count(self, tenant_id: str, provider: str) -> int:
        """How many people ``provider`` has signed in to the tenant."""
        if not provider:
            return 0

        def _fn(cur: Any) -> int:
            cur.execute(f"SELECT count(*) FROM {TABLE} WHERE tenant_id = %s AND provider = %s", [tenant_id, provider])
            row = cur.fetchone()
            return int(row[0]) if row else 0

        return self.pool.run("principal_provider_people_count", _fn)


directory_slot: RecordSlot[PrincipalDirectory] = RecordSlot(PostgresPrincipalDirectory)
get_principal_directory = directory_slot.get
set_principal_directory = directory_slot.set

# (tenant, principal) -> (what was written, when) in this process.
_recent: Dict[Tuple[str, str], Tuple[PrincipalNote, float]] = {}
_recent_lock = WorkerLock()


def directory_enabled() -> bool:
    """Whether this process may write the directory (it holds the catalog URL)."""
    return bool((os.environ.get(CATALOG_DATABASE_URL_ENV) or "").strip())


def due_note(principal: Any, *, now: Optional[float] = None) -> Optional[PrincipalNote]:
    """What to write for ``principal`` now, else None; claims the slot when due."""
    tenant_id = normalize_tenant_id(getattr(principal, "tenant_id", None))
    principal_id = str(getattr(principal, "id", None) or "").strip()
    if not tenant_id or not principal_id:
        return None
    name, email = principal_label(principal)
    roles = tuple(sorted({str(r) for r in getattr(principal, "roles", None) or [] if r}))
    from motet.core.security.provider_principals import principal_provider

    note = PrincipalNote(tenant_id, principal_id, name, email, roles, principal_kind(principal),
                         principal_provider(principal) or "")
    moment = time.monotonic() if now is None else now
    key = (tenant_id, principal_id)
    with _recent_lock:
        seen = _recent.get(key)
        if seen and seen[0] == note and moment - seen[1] < NOTE_INTERVAL_SECONDS:
            return None
        if len(_recent) >= _RECENT_MAX:
            _recent.clear()
        _recent[key] = (note, moment)
    return note


def _forget(key: Tuple[str, str]) -> None:
    with _recent_lock:
        _recent.pop(key, None)


def write_note(note: PrincipalNote, directory: Optional[PrincipalDirectory] = None) -> bool:
    """Write one due note; False (logged, and retried on the principal's next request) when it fails."""
    try:
        (directory or get_principal_directory()).note(note)
        return True
    except Exception as exc:
        _forget((note.tenant_id, note.principal_id))
        logger.warning("principal_directory_note_failed", tenant_id=note.tenant_id, principal_id=note.principal_id,
                       error=str(exc), error_type=type(exc).__name__)
        return False


def note_seen(principal: Any) -> None:
    """Record ``principal`` in the directory off the caller's thread when due; never raises."""
    if not directory_enabled():
        return
    try:
        note = due_note(principal)
        if note is None:
            return
        import asyncio

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            write_note(note)
            return
        loop.run_in_executor(None, write_note, note)
    except Exception as exc:
        logger.warning("principal_directory_note_skipped", error=str(exc), error_type=type(exc).__name__)


def reset_recent() -> None:
    """Forget what this process wrote (tests)."""
    with _recent_lock:
        _recent.clear()


__all__ = [
    "MAX_LOOKUP_IDS", "MAX_PEOPLE", "MAX_PROVIDER_PEOPLE_PAGE", "NOTE_INTERVAL_SECONDS", "PERSON", "PostgresPrincipalDirectory",
    "PrincipalDirectory", "PrincipalEntry", "PrincipalNote", "TABLE", "directory_enabled", "due_note",
    "get_principal_directory", "note_seen", "principal_kind", "principal_label", "reset_recent",
    "set_principal_directory", "write_note",
]
