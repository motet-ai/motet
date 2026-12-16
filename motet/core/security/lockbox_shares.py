"""
Motet - Lockbox shares: which service principals an organization's entry is used as

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    An organization's own Lockbox entry (``lockbox_org``) is used by two
    records, kept apart. A use says a consumer (``mcp:{server}``) may use
    the entry in one project; it lives with every other use record
    (``lockbox_uses``, with the organization as its principal). A share,
    kept here, says one principal may have the entry used as them in one
    project. The only principals an entry is shared with are service
    principals: the names an installed bundle declares under ``run_as`` in
    its manifest, which its schedules and event handlers run as. A share
    for any other name is refused, so a typo never waits for a later
    install to give it meaning.

    The records live in the organization's Valkey beside the use records:
    ``{tenant}:lockbox:shares``, one field per entry, project and principal,
    and as its value who made it (``by``), the bundle that declared the
    principal then (``bundle``), when (``since``) and, for the
    organization's own service, the generation it was made for
    (``generation``; ``shares_of`` returns it, and the organization's
    lockbox marks a share made for another one, or for none, as one to
    make again). The gateway gives
    worker seats read only and bundle seats nothing (the ``lockbox:``
    family), so consent is the admin's to give through the API.

    Beside them, ``{tenant}:lockbox:org_refused`` keeps each call a
    service principal made for an organization's entry that no share
    allowed (entry, project, principal and consumer, with when and the
    bundle): what the organization's lockbox shows its admin under "Needs
    you". Making the share clears it.

    ``{tenant}:lockbox:org_seats_end`` keeps, per entry, the moment every
    service principal's seat started with it stopped being wanted (its
    token replaced or removed, its share or use ended); the idle pass
    discards such seats started before it.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client
    - motet.core.distributed.tenant_keys: the organization's key
    - motet.core.bundles.run_as: which service principals the installed bundles declare

Usage:
    from motet.core.security import lockbox_shares as shares

    shares.set_share("acme", "github", "default", "triage/bot", bundle="triage", by="ada")
    shares.share("acme", "github", "default", "triage/bot")      # {"by", "bundle", "since"} or None
    shares.shares_of("acme", "github")    # [{"principal", "project_id", "bundle", "by", "since"}]
    shares.remove_share("acme", "github", "default", "triage/bot")
    shares.record_refusal("acme", "github", "default", "triage/bot", "mcp:github", bundle="triage")
    shares.forget_bundle("acme", "triage")       # its uninstall: every share its principals had
    shares.end_principal_seats("acme", "github") # service principals' seats started with it end
    shares.refusals("acme")               # [{"entry", "project_id", "principal", "consumer", "bundle", "at"}]

Notes:
    - Valkey only. A lost share means the work stops and an admin is
      asked again (``auth_required``), never that something acts unasked.
    - Reads and writes raise when Valkey cannot be reached.
    - The API writes shares. A refusal is written where the call is
      judged off a seat (the API answers a seat's state question), never by
      a seat itself: it cannot write here.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id, tenant_key

from .lockbox_uses import DEFAULT_PROJECT, FIELD_SEP, decode_record, store_client

logger = structlog.get_logger(__name__)

LOGICAL_KEY = "lockbox:shares"
REFUSED_KEY = "lockbox:org_refused"
#: When each organization entry's service-principal seats were last ended: ``{entry: epoch seconds}``.
SEATS_END_KEY = "lockbox:org_seats_end"
CLIENT_ID = "lockbox_shares"
_SEP = FIELD_SEP
#: The most refused calls kept per organization; the oldest go first.
MAX_REFUSALS = 200


class ShareRefused(ValueError):
    """A share that cannot be made: the principal is not one an installed bundle declares."""


def _client(redis: Optional[Any]) -> Any:
    return store_client(redis, CLIENT_ID)


def _named(tenant_id: Optional[str], *parts: Optional[str]) -> str:
    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        raise ValueError("tenant_id is required for a share")
    for value in parts:
        text = value or ""
        if not text.strip() or _SEP in text:
            raise ValueError("a share names an entry, a project and a principal")
    return tenant


_decode = decode_record


def declaring_bundle(tenant_id: str, principal: str, *, redis: Optional[Any] = None) -> str:
    """The installed bundle that declares ``principal`` under ``run_as``, or "" when none does."""
    from motet.core.bundles.run_as import installed_run_as, principal_declared

    for bundle, declared in sorted(installed_run_as(tenant_id, redis=redis).items()):
        if principal_declared(bundle, declared, principal):
            return bundle
    return ""


def set_share(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal: str, *, by: str,
              bundle: Optional[str] = None, generation: str = "", redis: Optional[Any] = None) -> Dict[str, Any]:
    """Share an organization's entry with ``principal`` in one project; the stored record.

    ``bundle`` is the installed bundle that declares the principal; left
    out, it is looked up. Raises ``ShareRefused`` when no installed bundle
    declares the principal, and clears the principal's refused calls for
    the entry in that project. ``generation`` is the organization's own
    service's (``ServiceStamp.generation``), kept so a share never holds for
    a service removed and made again under its id.
    """
    name = (principal or "").strip()
    tenant = _named(tenant_id, entry, project_id or DEFAULT_PROJECT, name)
    client = _client(redis)
    declaring = bundle if bundle is not None else declaring_bundle(tenant, name, redis=client)
    if not declaring:
        raise ShareRefused(f"No bundle installed here declares {name!r} under run_as, so nothing runs as it")
    field = _SEP.join((entry, project_id or DEFAULT_PROJECT, name))
    existing = _decode(client.hget(tenant_key(tenant, LOGICAL_KEY), field))
    record = {"by": by, "bundle": declaring, "since": float(existing.get("since") or time.time())}
    if generation:
        record["generation"] = generation
    client.hset(tenant_key(tenant, LOGICAL_KEY), field, json.dumps(record))
    clear_refusals(tenant, entry, principal=name, project_id=project_id, redis=client)
    logger.info("lockbox_share_set", tenant_id=tenant, entry=entry, project_id=project_id or DEFAULT_PROJECT,
                principal=name, bundle=declaring, by=by)
    return record


def share(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal: str, *,
          redis: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """The share of ``entry`` with ``principal`` in one project, or None. An unreadable record is None."""
    tenant = _named(tenant_id, entry, project_id or DEFAULT_PROJECT, principal)
    raw = _client(redis).hget(tenant_key(tenant, LOGICAL_KEY), _SEP.join((entry, project_id or DEFAULT_PROJECT,
                                                                           principal.strip())))
    found = None if raw is None else _decode(raw)
    return found or None


def remove_share(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal: str, *,
                 redis: Optional[Any] = None) -> bool:
    """Remove one share; True when there was one."""
    tenant = _named(tenant_id, entry, project_id or DEFAULT_PROJECT, principal)
    removed = bool(_client(redis).hdel(tenant_key(tenant, LOGICAL_KEY),
                                       _SEP.join((entry, project_id or DEFAULT_PROJECT, principal.strip()))))
    if removed:
        logger.info("lockbox_share_removed", tenant_id=tenant, entry=entry,
                    project_id=project_id or DEFAULT_PROJECT, principal=principal)
    return removed


def shares_of(tenant_id: Optional[str], entry: Optional[str] = None, *,
              redis: Optional[Any] = None) -> List[Dict[str, Any]]:
    """The shares of one entry (every entry for None), in every project: oldest first. ``generation`` is the
    organization's own service's a share was made for ("" when it names none)."""
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        raise ValueError("tenant_id is required to list shares")
    found: List[Dict[str, Any]] = []
    for field, value in (_client(redis).hgetall(tenant_key(tenant, LOGICAL_KEY)) or {}).items():
        parts = redis_text(field).split(_SEP)
        if len(parts) != 3 or (entry is not None and parts[0] != entry):
            continue
        record = _decode(value)
        found.append({"entry": parts[0], "project_id": parts[1], "principal": parts[2],
                      "bundle": str(record.get("bundle") or ""), "by": str(record.get("by") or ""),
                      "since": float(record.get("since") or 0), "generation": str(record.get("generation") or "")})
    return sorted(found, key=lambda s: (s["since"], s["project_id"], s["principal"]))


def forget(tenant_id: Optional[str], entry: str, *, projects: Optional[Iterable[str]] = None,
           redis: Optional[Any] = None) -> int:
    """Delete the shares of ``entry``: every one, or those in ``projects``. Returns how many."""
    from motet.core.utils.redis_decode import redis_text

    tenant = _named(tenant_id, entry)
    wanted = None if projects is None else {p or DEFAULT_PROJECT for p in projects}
    client = _client(redis)
    doomed = []
    for field in (client.hgetall(tenant_key(tenant, LOGICAL_KEY)) or {}):
        parts = redis_text(field).split(_SEP)
        if len(parts) == 3 and parts[0] == entry and (wanted is None or parts[1] in wanted):
            doomed.append(redis_text(field))
    if doomed:
        client.hdel(tenant_key(tenant, LOGICAL_KEY), *doomed)
        logger.info("lockbox_shares_forgotten", tenant_id=tenant, entry=entry, count=len(doomed))
    return len(doomed)


def forget_bundle(tenant_id: Optional[str], bundle: str, *, redis: Optional[Any] = None) -> int:
    """Delete every share made for a principal ``bundle`` declared (its uninstall). Returns how many."""
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant or not (bundle or "").strip():
        raise ValueError("tenant_id and bundle are required to forget a bundle's shares")
    client = _client(redis)
    key = tenant_key(tenant, LOGICAL_KEY)
    doomed = [redis_text(field) for field, value in (client.hgetall(key) or {}).items()
              if _decode(value).get("bundle") == bundle]
    if doomed:
        client.hdel(key, *doomed)
        for entry in sorted({field.split(_SEP)[0] for field in doomed}):
            end_principal_seats(tenant, entry, redis=client)
        logger.info("lockbox_bundle_shares_forgotten", tenant_id=tenant, bundle=bundle, count=len(doomed))
    return len(doomed)


# --------------------------------------------------------------------------- the seats of service principals


def end_principal_seats(tenant_id: Optional[str], entry: str, *, redis: Optional[Any] = None) -> float:
    """Record that every service principal's seat started with ``entry`` before now is no longer wanted: its token
    was replaced or removed, or its share or use ended. The idle pass discards such a seat; the moment recorded.
    A failure is logged and answered 0: the next call's state check still refuses what no longer holds."""
    try:
        tenant = _named(tenant_id, entry)
        moment = time.time()
        _client(redis).hset(tenant_key(tenant, SEATS_END_KEY), entry, repr(moment))
        return moment
    except Exception as exc:
        logger.error("lockbox_principal_seats_end_failed", tenant_id=tenant_id, entry=entry, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return 0.0


def principal_seats_ended_at(tenant_id: Optional[str], entry: str, *, redis: Optional[Any] = None) -> float:
    """When ``entry``'s service-principal seats were last ended (0 for never). Raises when Valkey cannot be read."""
    from motet.core.utils.redis_decode import redis_text

    tenant = _named(tenant_id, entry)
    raw = _client(redis).hget(tenant_key(tenant, SEATS_END_KEY), entry)
    try:
        return float(redis_text(raw)) if raw is not None else 0.0
    except ValueError:
        return 0.0


# --------------------------------------------------------------------------- refused calls


def record_refusal(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal: str, consumer: str,
                   *, bundle: str = "", redis: Optional[Any] = None) -> None:
    """Keep a service principal's call that no share allowed, for the admin's "Needs you". Never raises: a
    refusal that cannot be kept is logged, and the call is refused all the same."""
    try:
        tenant = _named(tenant_id, entry, project_id or DEFAULT_PROJECT, principal, consumer)
        client = _client(redis)
        key = tenant_key(tenant, REFUSED_KEY)
        field = _SEP.join((entry, project_id or DEFAULT_PROJECT, principal.strip(), consumer.strip()))
        client.hset(key, field, json.dumps({"at": time.time(), "bundle": bundle}))
        if int(client.hlen(key) or 0) > MAX_REFUSALS:
            oldest = sorted(refusals(tenant, redis=client), key=lambda r: r["at"])[: -MAX_REFUSALS]
            for gone in oldest:
                client.hdel(key, _SEP.join((gone["entry"], gone["project_id"], gone["principal"], gone["consumer"])))
        logger.info("lockbox_org_use_refused_recorded", tenant_id=tenant, entry=entry, principal=principal,
                    consumer=consumer, project_id=project_id or DEFAULT_PROJECT)
    except Exception as exc:
        logger.warning("lockbox_org_refusal_not_recorded", tenant_id=tenant_id, entry=entry, principal=principal,
                       error=str(exc), error_type=type(exc).__name__)


def refusals(tenant_id: Optional[str], *, redis: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Every refused call kept for the organization, newest first."""
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        raise ValueError("tenant_id is required to list refused calls")
    found: List[Dict[str, Any]] = []
    for field, value in (_client(redis).hgetall(tenant_key(tenant, REFUSED_KEY)) or {}).items():
        parts = redis_text(field).split(_SEP)
        if len(parts) != 4:
            continue
        record = _decode(value)
        found.append({"entry": parts[0], "project_id": parts[1], "principal": parts[2], "consumer": parts[3],
                      "bundle": str(record.get("bundle") or ""), "at": float(record.get("at") or 0)})
    return sorted(found, key=lambda r: -r["at"])


def clear_refusals(tenant_id: Optional[str], entry: str, *, principal: Optional[str] = None,
                   project_id: Optional[str] = None, redis: Optional[Any] = None) -> int:
    """Forget refused calls for ``entry``: all, or one principal's (in one project). Returns how many."""
    from motet.core.utils.redis_decode import redis_text

    tenant = _named(tenant_id, entry)
    client = _client(redis)
    doomed = []
    for field in (client.hgetall(tenant_key(tenant, REFUSED_KEY)) or {}):
        parts = redis_text(field).split(_SEP)
        if len(parts) != 4 or parts[0] != entry:
            continue
        if principal is not None and parts[2] != principal:
            continue
        if project_id is not None and parts[1] != (project_id or DEFAULT_PROJECT):
            continue
        doomed.append(redis_text(field))
    if doomed:
        client.hdel(tenant_key(tenant, REFUSED_KEY), *doomed)
    return len(doomed)


__all__ = [
    "LOGICAL_KEY", "MAX_REFUSALS", "REFUSED_KEY", "SEATS_END_KEY", "ShareRefused", "clear_refusals",
    "declaring_bundle", "end_principal_seats", "forget", "forget_bundle", "principal_seats_ended_at",
    "record_refusal", "refusals", "remove_share", "set_share", "share", "shares_of",
]
