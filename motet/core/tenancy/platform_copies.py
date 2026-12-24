"""
Motet - Copies of platform data in every tenant

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    A tenant's seats read no platform key. The platform data they need
    besides the roster's platform group is copied into every tenant: the
    workflows the platform publishes to every tenant (``platform:user_wf:*``
    to ``{tenant}:platform_catalog:user_wf:*``), the preview relay's
    announcement (``platform:preview_relay``), and the discovery catalog blob
    (``motet:fd_blob:data`` and its version ``motet:fd_blob:current`` to
    ``{tenant}:fd_blob`` and ``{tenant}:fd_blob:version``). Each copied
    family names a version key, whose value changes with every write to the
    family. The writer of a platform key calls ``copy_platform_keys`` right
    after its write, a newly provisioned tenant gets every copy
    (``seed_tenant``), the platform's catalog projection pass refreshes any
    tenant whose copy of a version key differs (``reconcile_copies``), and
    a tenant seat reads ``read_key(platform_key)``, which names its own copy.

Dependencies:
    - motet.core.distributed.redis_manager: the binary sync client (a DUMP is bytes)
    - motet.core.distributed.tenant_keys: tenant keys and the platform tenant
    - motet.core.tenancy.tenant_projection: for_each_tenant (the fleet's tenants)
    - motet.core.distributed.tenant_valkey_sleep: ``sweeping``, ``awake_only``, ``skipped_tenant``
    - motet.core.workers.worker_assignment: whether this process is a tenant's seat

Usage:
    from motet.core.tenancy.platform_copies import copy_platform_keys, read_key, seed_tenant

    copy_platform_keys(["platform:preview_relay"])            # after the platform write
    seed_tenant("acme")                                       # at provision
    client.hgetall(read_key("platform:preview_relay"))        # a seat reads its tenant's copy

Notes:
    - A copy is DUMP and RESTORE REPLACE with the key's remaining TTL, so
      every type copies as it is; a platform key that is gone deletes the
      copies. One tenant's copies are written in one transaction, a
      family's version key last, so a copy whose version matches is whole.
    - Seeding a prefix family also deletes the tenant's copies of keys the
      platform no longer has (a lost delete).
    - Reads (DUMP) and writes (RESTORE) go through one client today: the
      platform keys and the tenants' keys are in one Valkey. With a Valkey
      per tenant, the DUMPs read the platform's and each tenant's
      transaction goes to its own.
    - Model profiles are not copied: a seat loads its own tenant's profile,
      never the platform tenant's.
    - Writing the copies is platform upkeep, never a tenant's work, so it
      wakes no tenant whatever calls it (the preview relay announces itself
      at its start; a command that publishes a workflow runs as one
      tenant's work). ``copy_platform_keys``
      writes in ``sweeping()``: the tenants in the asleep set are left out
      and one that answers ``ASLEEP`` (asleep since the set was read, or a
      set that could not be read) is skipped. The gateway, not the set,
      decides, so a wrong set wakes no one. The catalog pass's
      ``reconcile_copies`` brings a skipped tenant's copies up to date once
      it is awake.
    - A gateway carries only the key families its own code declares. While
      a deploy runs, a seat host's gateway can be on the build before the
      platform's and answer ``NOPERM`` for a family that build lacks. That
      is one family in one tenant: ``reconcile_copies`` leaves it for its
      next pass, refreshes the tenant's other families and goes on to the
      next tenant, and ``copy_platform_keys`` skips the tenant. Each logs
      one ``platform_copies_refused`` warning that names the tenants and
      families, on every pass until the gateway accepts them. Any other
      failure stops the pass and is raised.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import tenant_key

logger = structlog.get_logger(__name__)

_SERVICE = "platform_copies"


@dataclass(frozen=True)
class CopiedFamily:
    """Platform keys a tenant holds copies of: each key (or prefix, ending ``:``) and the tenant key it maps to."""

    name: str
    keys: Mapping[str, str]
    version_key: str

    def copy_logical(self, platform_key: str) -> Optional[str]:
        """The tenant logical key ``platform_key``'s copy is under, or None when it is not this family's."""
        for source, target in self.keys.items():
            if platform_key == source:
                return target
            if source.endswith(":") and platform_key.startswith(source):
                return target + platform_key[len(source):]
        return None

    @property
    def prefixes(self) -> List[Tuple[str, str]]:
        return [(source, target) for source, target in self.keys.items() if source.endswith(":")]


COPIED_FAMILIES: Tuple[CopiedFamily, ...] = (
    CopiedFamily("user_wf", {"platform:user_wf:": "platform_catalog:user_wf:"}, "platform:user_wf:rev"),
    CopiedFamily("preview_relay", {"platform:preview_relay": "platform_catalog:preview_relay"},
                 "platform:preview_relay"),
    CopiedFamily("fd_blob", {"motet:fd_blob:data": "fd_blob", "motet:fd_blob:current": "fd_blob:version"},
                 "motet:fd_blob:current"),
    CopiedFamily("docs_index", {"motet:docs_index:data": "docs_index", "motet:docs_index:current": "docs_index:version"},
                 "motet:docs_index:current"),
)
_BY_NAME = {family.name: family for family in COPIED_FAMILIES}


def is_refused(exc: BaseException) -> bool:
    """Whether ``exc`` is a gateway's refusal to carry a key (``NOPERM``): its build declares no such family."""
    from redis.exceptions import NoPermissionError

    return isinstance(exc, NoPermissionError)


def _client(redis: Any = None) -> Any:
    if redis is not None:
        return redis
    from motet.core.distributed.redis_manager import get_sync_binary_redis_client

    return get_sync_binary_redis_client(_SERVICE)


def family_of(platform_key: str) -> Optional[CopiedFamily]:
    return next((f for f in COPIED_FAMILIES if f.copy_logical(platform_key) is not None), None)


def is_copied(platform_key: str) -> bool:
    return family_of(platform_key) is not None


def copy_key(tenant_id: str, platform_key: str) -> str:
    """``platform:user_wf:x`` -> ``{tenant}:platform_catalog:user_wf:x``; ``motet:fd_blob:data`` -> ``{tenant}:fd_blob``."""
    family = family_of(platform_key)
    if family is None:
        raise ValueError(f"{platform_key!r} is not platform data a tenant holds a copy of")
    return tenant_key(tenant_id, str(family.copy_logical(platform_key)))


def read_key(platform_key: str) -> str:
    """The key this process reads for ``platform_key``: a tenant seat's own copy, else the platform key."""
    from motet.core.workers.worker_assignment import assigned_product_tenant_id, serves_whole_fleet

    tenant = None if serves_whole_fleet() else assigned_product_tenant_id()
    return copy_key(tenant, platform_key) if tenant else platform_key


def _version_last(keys: Iterable[str]) -> List[str]:
    """``keys`` once each, every family's version key after the family's other keys."""
    versions = {f.version_key for f in COPIED_FAMILIES}
    unique = list(dict.fromkeys(keys))
    return [k for k in unique if k not in versions] + [k for k in unique if k in versions]


def _dump(client: Any, keys: List[str]) -> List[Tuple[str, Optional[bytes], int]]:
    """``(key, DUMP or None, remaining TTL ms)`` for each key, in one round trip."""
    pipe = client.pipeline(transaction=False)
    for key in keys:
        pipe.dump(key)
        pipe.pttl(key)
    replies = pipe.execute()
    out = []
    for i, key in enumerate(keys):
        dumped, ttl = replies[2 * i], replies[2 * i + 1]
        out.append((key, dumped, max(int(ttl or 0), 0) if dumped is not None else 0))
    return out


def _write_tenant(client: Any, tenant_id: str, dumps: List[Tuple[str, Optional[bytes], int]],
                  stale: Iterable[str] = ()) -> int:
    """One tenant's copies in one transaction: stale copies deleted, then each key in order (versions last).

    Returns the copies written (a key the platform no longer has deletes its copy and is not counted).
    """
    pipe = client.pipeline(transaction=True)
    stale_keys = list(stale)
    if stale_keys:
        pipe.delete(*stale_keys)
    for key, dumped, ttl_ms in dumps:
        target = copy_key(tenant_id, key)
        if dumped is None:
            pipe.delete(target)
        else:
            pipe.restore(target, ttl_ms, dumped, replace=True)
    pipe.execute()
    return sum(1 for _key, dumped, _ttl in dumps if dumped is not None)


def copy_platform_keys(platform_keys: Iterable[str], *, redis: Any = None,
                       tenant_ids: Optional[Iterable[str]] = None) -> int:
    """Write each platform key's current value (or its absence) into every awake tenant's copy; the copies written.

    Wakes no tenant, in any context: a sleeping tenant is skipped and its
    copies are brought up to date by ``reconcile_copies`` after its wake.
    So is a tenant whose gateway refuses the keys, once its gateway
    carries them.
    """
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant, sweeping
    from motet.core.tenancy.tenant_projection import for_each_tenant

    client = _client(redis)
    dumps = _dump(client, _version_last(platform_keys))
    written = 0
    skipped: List[str] = []
    refused: List[str] = []
    with sweeping():
        tenants = awake_only(tenant_ids) if tenant_ids is not None else list(for_each_tenant(client))
        for tenant in tenants:
            try:
                written += _write_tenant(client, tenant, dumps)
            except Exception as exc:
                if is_refused(exc):
                    refused.append(tenant)
                elif skipped_tenant(exc, what="platform_copies", tenant_id=tenant):
                    skipped.append(tenant)
                else:
                    raise
    if refused:
        families = sorted({f.name for f in (family_of(key) for key, _dumped, _ttl in dumps) if f is not None})
        _warn_refused({tenant: families for tenant in refused}, what="write")
    logger.info("platform_copies_written", keys=len(dumps), tenants=len(tenants), written=written,
                skipped_asleep=len(skipped), refused=len(refused))
    return written


def _warn_refused(refused: Mapping[str, List[str]], *, what: str) -> None:
    """One warning for the tenants whose gateway refused a family's keys: their copies wait for the next pass."""
    logger.warning("platform_copies_refused", what=what, tenants=len(refused),
                   families=sorted({name for names in refused.values() for name in names}),
                   sample=sorted(refused)[:5],
                   hint="a seat host's gateway is on a build without these key families; "
                        "the catalog pass retries every pass")


def _family_keys(client: Any, family: CopiedFamily) -> List[str]:
    """The platform keys of ``family`` that exist now."""
    keys: List[str] = []
    for source in family.keys:
        if source.endswith(":"):
            keys.extend(_text(k) for k in client.scan_iter(match=f"{source}*", count=500))
        elif client.exists(source):
            keys.append(source)
    return keys


def _stale_copies(client: Any, tenant_id: str, family: CopiedFamily, present: Iterable[str]) -> List[str]:
    """A tenant's copies of ``family`` whose platform key is gone (a single key gone is deleted by its own copy)."""
    wanted = {copy_key(tenant_id, key) for key in present}
    stale: List[str] = []
    for _source, target in family.prefixes:
        pattern = tenant_key(tenant_id, target) + "*"
        stale.extend(k for k in (_text(r) for r in client.scan_iter(match=pattern, count=500)) if k not in wanted)
    return stale


def seed_tenant(tenant_id: str, *, redis: Any = None, families: Optional[Iterable[str]] = None) -> int:
    """Make one tenant's copies of ``families`` (names; default all) whole: every key the platform has, none it lacks."""
    client = _client(redis)
    chosen = [_BY_NAME[name] for name in families] if families is not None else list(COPIED_FAMILIES)
    keys: List[str] = []
    stale: List[str] = []
    for family in chosen:
        present = _family_keys(client, family)
        keys.extend(present)
        stale.extend(_stale_copies(client, tenant_id, family, present))
        if family.version_key not in present:
            keys.append(family.version_key)  # gone: its copy is deleted, last
    return _write_tenant(client, tenant_id, _dump(client, _version_last(keys)), stale)


def _held_versions(client: Any, tenant_id: str) -> Tuple[Dict[str, Optional[bytes]], List[str]]:
    """``(each family's version as the tenant holds it, the families its gateway refused)``, in one round trip.

    Each family is read on its own: a refused one is named and the others
    are still answered. Any other error reply is raised.
    """
    pipe = client.pipeline(transaction=False)
    for family in COPIED_FAMILIES:
        pipe.dump(copy_key(tenant_id, family.version_key))
    held: Dict[str, Optional[bytes]] = {}
    refused: List[str] = []
    for family, reply in zip(COPIED_FAMILIES, pipe.execute(raise_on_error=False)):
        if not isinstance(reply, BaseException):
            held[family.name] = reply
        elif is_refused(reply):
            refused.append(family.name)
        else:
            raise reply
    return held, refused


def reconcile_copies(*, redis: Any = None) -> Dict[str, Any]:
    """Make whole every awake tenant copy whose version differs from the platform's (a tenant provisioned before,
    a lost write, a tenant that slept through a write). Wakes no tenant, in any context.

    ``refused`` names, by tenant, the families its gateway would not carry
    (a gateway on a build without them): they wait for a later pass, and
    neither the tenant's other families nor the other tenants wait with
    them.
    """
    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant, sweeping
    from motet.core.tenancy.tenant_projection import for_each_tenant

    client = _client(redis)
    versions = {family.name: dumped for (_key, dumped, _ttl), family
                in zip(_dump(client, [f.version_key for f in COPIED_FAMILIES]), COPIED_FAMILIES)}
    refreshed: Dict[str, List[str]] = {}
    refused: Dict[str, List[str]] = {}
    with sweeping():
        for tenant in for_each_tenant(client):
            try:
                held, unknown = _held_versions(client, tenant)
                if unknown:
                    refused[tenant] = unknown
                behind = [name for name, copy in held.items() if copy != versions[name]]
                if behind:
                    seed_tenant(tenant, redis=client, families=behind)
                    refreshed[tenant] = behind
            except Exception as exc:
                if not skipped_tenant(exc, what="platform_copies_reconcile", tenant_id=tenant):
                    raise
    if refused:
        _warn_refused(refused, what="reconcile")
    return {"refreshed": refreshed, "refused": refused}


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)


__all__ = ["COPIED_FAMILIES", "CopiedFamily", "copy_key", "copy_platform_keys", "family_of", "is_copied", "is_refused",
           "read_key", "reconcile_copies", "seed_tenant"]
