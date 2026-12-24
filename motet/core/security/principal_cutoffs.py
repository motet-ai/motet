"""
Motet - Principal cut-offs: who the API refuses, whatever credential they hold

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A token cannot be taken back once it is issued, and one an
    organization's own identity provider signed was not issued by Motet at
    all. This module is the record the API's authentication reads instead
    (``catalog.principal_cutoffs``, one row per organization and
    principal):

    - ``disabled``: every credential of the principal is refused;
    - ``revoked_before``: a token issued before that moment is refused.
      Signing a person out everywhere sets it, and so does enabling a
      disabled person, so nothing they held while disabled works again.
      A row that is not disabled is dropped once no token that old can
      still be alive (``CUTOFF_KEEP_SECONDS``).

    ``disable_person``, ``enable_person`` and ``sign_out_person`` are what
    the API's routes call. The first two change the user-grant store (no
    new command, no credential resolved, at once) and this record
    together. ``token_refusal`` is the read: one row by its key, through a
    per-process cache of ``CUTOFF_CACHE_SECONDS`` per person.

Dependencies:
    - motet.core.records: the catalog pool
    - motet.core.security.user_grant_revocations: the organization's
      disabled set, which user grants are checked against
    - motet.core.security.identity_providers: the longest life a
      provider's token may have

Usage:
    from motet.core.security.principal_cutoffs import (
        disable_person, enable_person, sign_out_person, token_refusal,
    )

    disable_person("acme", "user-1", actor="admin-1")
    token_refusal("acme", "user-1", issued_at=claims["iat"])   # "disabled"
    enable_person("acme", "user-1", actor="admin-1")
    token_refusal("acme", "user-1", issued_at=claims["iat"])   # "revoked"
    sign_out_person("acme", "user-2", actor="admin-1")         # user-2's tokens: "revoked"

Notes:
    - The record is Postgres, read with the catalog login, so the check
      needs nothing of the organization's own Valkey and wakes no sleeping
      one.
    - The API checks every principal it authenticates with a token against
      it (``auth._cut_off_failure``): the stack's own sign-in, an
      organization's identity provider and a service account. A credential
      with no issue time (a service account's) is refused only while its
      principal is disabled.
    - The read is one row by primary key for each person, at most every
      ``CUTOFF_CACHE_SECONDS`` in each process, so its cost follows who is
      using the API, not how many people an organization has disabled. The
      cache holds at most ``CUTOFF_CACHE_ENTRIES`` people.
    - ``disable_person`` writes the user-grant store first: if the record's
      write then fails the caller is told, and commands have already
      stopped. ``enable_person`` writes the record first, for the same
      reason: a half-made change leaves the person refused somewhere, never
      let in everywhere.
    - A read that fails raises: the caller answers 503, never "not cut off".
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.records.catalog import CatalogTable
from motet.core.records.slot import RecordSlot
from motet.core.security.identity_providers import MAX_TOKEN_SECONDS
from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

TABLE = "catalog.principal_cutoffs"
CUTOFF_CACHE_SECONDS = 5.0
#: People whose answer one process remembers; past it the expired answers go, then all of them.
CUTOFF_CACHE_ENTRIES = 20_000
#: How long a row that is not disabled is kept: the longest life of a provider's token, and an hour for clocks.
CUTOFF_KEEP_SECONDS = MAX_TOKEN_SECONDS + 3_600

REFUSAL_DISABLED = "disabled"
REFUSAL_REVOKED = "revoked"


@dataclass(frozen=True)
class Cutoff:
    """One principal's row: disabled or not, and the moment before which its tokens are refused."""

    disabled: bool
    revoked_before: Optional[float] = None  # epoch seconds


class PrincipalCutoffRecord:
    """What the API's routes and its authentication need from the record."""

    def cutoff(self, tenant_id: str, principal_id: str) -> Optional[Cutoff]: raise NotImplementedError
    def disable(self, tenant_id: str, principal_id: str, *, actor: str) -> None: raise NotImplementedError
    def enable(self, tenant_id: str, principal_id: str, *, actor: str) -> None: raise NotImplementedError
    def revoke(self, tenant_id: str, principal_id: str, *, actor: str) -> None: raise NotImplementedError


class PostgresPrincipalCutoffRecord(CatalogTable, PrincipalCutoffRecord):
    """``catalog.principal_cutoffs`` through the catalog login."""

    def cutoff(self, tenant_id: str, principal_id: str) -> Optional[Cutoff]:
        def _fn(cur: Any) -> Optional[Cutoff]:
            cur.execute(
                f"SELECT disabled, extract(epoch FROM revoked_before) FROM {TABLE} "
                "WHERE tenant_id = %s AND principal_id = %s",
                (tenant_id, principal_id),
            )
            rows = cur.fetchall()
            if not rows:
                return None
            disabled, revoked_before = rows[0]
            return Cutoff(disabled=bool(disabled),
                          revoked_before=None if revoked_before is None else float(revoked_before))

        return self.pool.run("principal_cutoff_read", _fn)

    def disable(self, tenant_id: str, principal_id: str, *, actor: str) -> None:
        self._write(
            "principal_cutoff_disable",
            f"INSERT INTO {TABLE} (tenant_id, principal_id, disabled, changed_by) VALUES (%s, %s, true, %s) "
            "ON CONFLICT (tenant_id, principal_id) DO UPDATE SET disabled = true, changed_at = now(), "
            "changed_by = EXCLUDED.changed_by",
            (tenant_id, principal_id, actor),
        )

    def enable(self, tenant_id: str, principal_id: str, *, actor: str) -> None:
        self._write(
            "principal_cutoff_enable",
            f"UPDATE {TABLE} SET disabled = false, revoked_before = now(), changed_at = now(), changed_by = %s "
            "WHERE tenant_id = %s AND principal_id = %s AND disabled",
            (actor, tenant_id, principal_id),
        )

    def revoke(self, tenant_id: str, principal_id: str, *, actor: str) -> None:
        self._write(
            "principal_cutoff_revoke",
            f"INSERT INTO {TABLE} (tenant_id, principal_id, disabled, revoked_before, changed_by) "
            "VALUES (%s, %s, false, now(), %s) "
            "ON CONFLICT (tenant_id, principal_id) DO UPDATE SET revoked_before = now(), changed_at = now(), "
            "changed_by = EXCLUDED.changed_by",
            (tenant_id, principal_id, actor),
        )

    def _write(self, op: str, sql: str, params: Tuple[Any, ...]) -> None:
        """One change, and in its transaction the rows no live token can still be older than are dropped."""
        def _fn(cur: Any) -> None:
            with cur.connection.transaction():
                cur.execute(
                    f"DELETE FROM {TABLE} WHERE NOT disabled AND revoked_before <= now() - make_interval(secs => %s)",
                    (CUTOFF_KEEP_SECONDS,),
                )
                cur.execute(sql, params)

        self.pool.run(op, _fn)


record_slot: RecordSlot[PrincipalCutoffRecord] = RecordSlot(PostgresPrincipalCutoffRecord)
get_principal_cutoff_record = record_slot.get
set_principal_cutoff_record = record_slot.set

_cache_lock = WorkerLock()
_cache: Dict[Tuple[str, str], Tuple[float, Optional[Cutoff]]] = {}


def person_cutoff(tenant_id: str, principal_id: str) -> Optional[Cutoff]:
    """The principal's row, read at most every ``CUTOFF_CACHE_SECONDS``; None when it has none.

    Raises whatever the record raises: a caller that authenticates with it
    answers 503, never "not cut off".
    """
    key = (normalize_tenant_id(tenant_id), principal_id)
    now = time.monotonic()
    hit = _cache.get(key)
    if hit is not None and now - hit[0] < CUTOFF_CACHE_SECONDS:
        return hit[1]
    cutoff = get_principal_cutoff_record().cutoff(*key)
    with _cache_lock:
        if len(_cache) >= CUTOFF_CACHE_ENTRIES and key not in _cache:
            for old in [k for k, (at, _) in _cache.items() if now - at >= CUTOFF_CACHE_SECONDS]:
                del _cache[old]
            if len(_cache) >= CUTOFF_CACHE_ENTRIES:
                _cache.clear()
        _cache[key] = (now, cutoff)
    return cutoff


def forget_cutoffs(tenant_id: Optional[str] = None, principal_id: Optional[str] = None) -> None:
    """Drop cached reads: one person's (the process that changed it), an organization's, or all (tests)."""
    with _cache_lock:
        if tenant_id is None:
            _cache.clear()
            return
        tenant = normalize_tenant_id(tenant_id)
        for key in [k for k in _cache if k[0] == tenant and principal_id in (None, k[1])]:
            del _cache[key]


def token_refusal(tenant_id: str, principal_id: str, *, issued_at: Optional[float]) -> Optional[str]:
    """Why a verified credential of ``principal_id`` is refused in ``tenant_id``, or None.

    ``REFUSAL_DISABLED`` while the principal is disabled; ``REFUSAL_REVOKED``
    for a token issued before the principal's ``revoked_before``
    (``issued_at`` is the token's ``iat``, the issuer's clock, in whole
    seconds). ``issued_at`` None is a credential with no issue time: only
    a disabled principal is refused with it.
    """
    cutoff = person_cutoff(tenant_id, principal_id)
    if cutoff is None:
        return None
    if cutoff.disabled:
        return REFUSAL_DISABLED
    if issued_at is None or cutoff.revoked_before is None:
        return None
    return REFUSAL_REVOKED if float(issued_at) < cutoff.revoked_before else None


def disable_person(tenant_id: str, principal_id: str, *, actor: str) -> bool:
    """Disable a principal for user grants and at the API; False when user grants had it disabled already."""
    from motet.core.security.user_grant_revocations import disable_principal

    tenant = normalize_tenant_id(tenant_id)
    changed = disable_principal(tenant, principal_id)
    get_principal_cutoff_record().disable(tenant, principal_id, actor=actor)
    forget_cutoffs(tenant, principal_id)
    logger.info("principal_cut_off", tenant_id=tenant, principal_id=principal_id, by=actor, changed=changed)
    return changed


def enable_person(tenant_id: str, principal_id: str, *, actor: str) -> bool:
    """Enable a principal again; False when user grants did not have it disabled.

    Tokens issued before this moment stay refused at the API.
    """
    from motet.core.security.user_grant_revocations import enable_principal

    tenant = normalize_tenant_id(tenant_id)
    get_principal_cutoff_record().enable(tenant, principal_id, actor=actor)
    forget_cutoffs(tenant, principal_id)
    changed = enable_principal(tenant, principal_id)
    logger.info("principal_let_back_in", tenant_id=tenant, principal_id=principal_id, by=actor, changed=changed)
    return changed


def sign_out_person(tenant_id: str, principal_id: str, *, actor: str) -> None:
    """Refuse every token of the principal issued before now; the principal stays enabled."""
    tenant = normalize_tenant_id(tenant_id)
    get_principal_cutoff_record().revoke(tenant, principal_id, actor=actor)
    forget_cutoffs(tenant, principal_id)
    logger.info("principal_signed_out", tenant_id=tenant, principal_id=principal_id, by=actor)


__all__ = [
    "CUTOFF_CACHE_ENTRIES", "CUTOFF_CACHE_SECONDS", "CUTOFF_KEEP_SECONDS", "Cutoff",
    "PostgresPrincipalCutoffRecord", "PrincipalCutoffRecord", "REFUSAL_DISABLED", "REFUSAL_REVOKED", "TABLE",
    "disable_person", "enable_person", "forget_cutoffs", "get_principal_cutoff_record", "person_cutoff",
    "record_slot", "set_principal_cutoff_record", "sign_out_person", "token_refusal",
]
