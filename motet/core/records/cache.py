"""
Motet - Records: Valkey copies of Postgres rows (read-through)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Valkey copies of Postgres records, in two modes.

    **Read-through** (the vault, service accounts: every reader can reach
    the record). A row's
    Valkey copy is one or more keys (hashes or strings) plus a generation
    key. A writer changes the record, then ``invalidate`` increments the
    generation and deletes the copy in one transaction. A reader reads the
    copy; on a miss it reads the generation, loads the row from the record
    and calls ``fill``, which writes the copy only if the generation is
    still the one it read, so a read that raced a write never puts the old
    row back. A caller may fill a marker value of its own for "no such row"
    (the service-account locator does), so a lookup of a row the record does
    not hold is answered from Valkey until the backstop TTL or the next
    write.

    **Write-through** (tenant compute domains and the tenant index, the
    bundle registries: seats read them from Valkey and cannot fill a miss).
    After a write the writer projects the owner's keys with ``project``:
    a Lua script applies them only if the owner's revision moves forward
    (``{owner rev key}`` < the record's revision), so a slower writer never
    overwrites a newer projection. A projection whose keys are on two
    planes (a tenant's keys and its members of platform indexes) runs one
    script per plane, the owner's plane first, each guarded by a revision
    key on its own plane, so no script touches two planes and each refuses
    an older revision on its own. ``reconcile_projection`` (the platform
    worker's periodic job) re-projects owners whose Valkey revision is
    missing or behind on either plane, whenever a family's sentinel key is
    gone or every ``FULL_PASS_SECONDS``. The sentinel holds the time of the last full pass,
    so the interval holds across platform members, not per process.

Dependencies:
    - a redis-py-shaped client (``eval``, ``pipeline``, ``get``): the
      portal-aware facade from ``motet.core.distributed.redis_manager``
    - motet.core.workers.concurrency_primitives.worker_sleep: retry backoff

Usage:
    from motet.core.records.cache import CacheTarget, fill, invalidate_retrying
    seen = redis.get(gen_key)
    row = record.get(...)
    fill(redis, gen_key, seen, [CacheTarget(hash_key, fields), CacheTarget(locator_key, tenant)])
    ...
    if not invalidate_retrying(redis, gen_key, [hash_key, locator_key], label="service_account", what=ref):
        return False   # the record holds the write; report it failed

Notes:
    - Every filled key gets ``FILL_TTL_BACKSTOP_SECONDS`` (or a shorter
      ``ttl`` the caller passes): correctness comes from ``invalidate``;
      the backstop only ends a copy an invalidation could not reach.
    - Projected keys have no TTL: their readers cannot fill.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

import redis as redis_lib
import structlog

from motet.core.utils.redis_decode import redis_text
from motet.core.valkey_gateway.planes import PLATFORM_PLANE, Plane, plane_of
from motet.core.workers.concurrency_primitives import worker_sleep

logger = structlog.get_logger(__name__)

FILL_TTL_BACKSTOP_SECONDS = 3600
INVALIDATE_ATTEMPTS = 3
# A projection reconcile reads every owner's revision at most this often unless its sentinel is gone.
# The clock is the sentinel's own time stamp, so the limit holds across every platform member.
FULL_PASS_SECONDS = 120.0

# Writes a row's copy only if no writer has touched the row since the reader
# looked (its generation is unchanged).
# KEYS: generation, then each target key.
# ARGV: generation seen ("" for none), TTL seconds (0 for none), then per
#       target: kind ("h" hash or "s" string), the count of values, values
#       (a hash's field/value pairs, or the string).
FILL_SCRIPT = """
local seen = redis.call('GET', KEYS[1]) or ''
if seen ~= ARGV[1] then return 0 end
local ttl = tonumber(ARGV[2])
local i = 3
for k = 2, #KEYS do
  local kind = ARGV[i]
  local n = tonumber(ARGV[i + 1])
  i = i + 2
  redis.call('DEL', KEYS[k])
  if kind == 'h' then
    if n > 0 then redis.call('HSET', KEYS[k], unpack(ARGV, i, i + n - 1)) end
  else
    redis.call('SET', KEYS[k], ARGV[i])
  end
  i = i + n
  if ttl > 0 then redis.call('EXPIRE', KEYS[k], ttl) end
end
return 1
"""


# Applies an owner's projection only if its revision moves forward.
# KEYS: the owner's revision key, then each target key.
# ARGV: the new revision, then per target: kind, the count of values, values.
#   kinds: "h" replace a hash (no values: delete it), "d" delete,
#          "s" set a string, "+" add set members, "-" remove set members.
PROJECT_SCRIPT = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local rev = tonumber(ARGV[1])
if current >= rev then return 0 end
local i = 2
for k = 2, #KEYS do
  local kind = ARGV[i]
  local n = tonumber(ARGV[i + 1])
  i = i + 2
  if kind == 'h' then
    redis.call('DEL', KEYS[k])
    if n > 0 then redis.call('HSET', KEYS[k], unpack(ARGV, i, i + n - 1)) end
  elseif kind == 'd' then
    redis.call('DEL', KEYS[k])
  elseif kind == 's' then
    redis.call('SET', KEYS[k], ARGV[i])
  elseif kind == 'S' then
    redis.call('DEL', KEYS[k])
    if n > 0 then redis.call('SADD', KEYS[k], unpack(ARGV, i, i + n - 1)) end
  elseif kind == 'z' then
    redis.call('DEL', KEYS[k])
    if n > 0 then redis.call('ZADD', KEYS[k], unpack(ARGV, i, i + n - 1)) end
  elseif kind == '+' then
    redis.call('SADD', KEYS[k], unpack(ARGV, i, i + n - 1))
  elseif kind == '-' then
    redis.call('SREM', KEYS[k], unpack(ARGV, i, i + n - 1))
  elseif kind == 'f' then
    redis.call('HSET', KEYS[k], unpack(ARGV, i, i + n - 1))
  elseif kind == 'x' then
    redis.call('HDEL', KEYS[k], unpack(ARGV, i, i + n - 1))
  end
  i = i + n
end
redis.call('SET', KEYS[1], ARGV[1])
return 1
"""


@dataclass(frozen=True)
class ProjectionOp:
    """One key of an owner's projection: ``kind`` as in ``PROJECT_SCRIPT``, its values."""

    key: str
    kind: str
    values: Sequence[str] = ()

    @classmethod
    def hash(cls, key: str, fields: Optional[Dict[str, str]]) -> "ProjectionOp":
        """Replace the hash with ``fields``; None or empty deletes it."""
        pairs: List[str] = []
        for field, value in (fields or {}).items():
            pairs.extend((str(field), str(value)))
        return cls(key, "h", pairs)

    @classmethod
    def string(cls, key: str, value: Optional[str]) -> "ProjectionOp":
        """Set the string; None deletes it."""
        return cls(key, "d") if value is None else cls(key, "s", [value])

    @classmethod
    def members(cls, key: str, members: Iterable[str]) -> "ProjectionOp":
        """Replace the set with ``members``; none deletes it."""
        return cls(key, "S", sorted({str(m) for m in members}))

    @classmethod
    def scores(cls, key: str, scored: Dict[str, float]) -> "ProjectionOp":
        """Replace the sorted set with ``scored`` (member to score); empty deletes it."""
        pairs: List[str] = []
        for member, score in scored.items():
            pairs.extend((repr(float(score)), str(member)))
        return cls(key, "z", pairs)

    @classmethod
    def member(cls, key: str, member: str, present: bool) -> "ProjectionOp":
        """Add ``member`` to the set when ``present``, else remove it."""
        return cls(key, "+" if present else "-", [member])

    @classmethod
    def field(cls, key: str, field: str, value: Optional[str]) -> "ProjectionOp":
        """Set one field of a hash shared with other owners; None removes it."""
        return cls(key, "x", [field]) if value is None else cls(key, "f", [field, value])


def project(redis: Any, revision_key: str, revision: int, ops: Sequence[ProjectionOp], *,
            platform_revision_key: Optional[str] = None) -> bool:
    """Apply an owner's projection at ``revision``; False when Valkey already holds that revision or newer.

    Ops on the owner's plane (``revision_key``'s) run first, under
    ``revision_key``; ops on the platform plane of a tenant owner run in a
    second script under ``platform_revision_key``. True when either took.
    """
    keys = _revision_keys(revision_key, platform_revision_key)
    groups: Dict[Plane, List[ProjectionOp]] = {plane_of(key): [] for key in keys}
    for op in ops:
        plane = plane_of(op.key)
        if plane not in groups:
            raise ValueError(f"projection key {op.key!r} is on {plane}, which has no revision key")
        groups[plane].append(op)
    took = False
    for key in keys:
        took = _project_one(redis, key, revision, groups[plane_of(key)]) or took
    return took


def _revision_keys(revision_key: str, platform_revision_key: Optional[str]) -> List[str]:
    """The owner's revision key, then (a tenant owner with a platform part) its platform revision key."""
    if platform_revision_key is None or plane_of(revision_key) == PLATFORM_PLANE:
        return [revision_key]
    if plane_of(platform_revision_key) != PLATFORM_PLANE:
        raise ValueError(f"{platform_revision_key!r} is not a platform key")
    return [revision_key, platform_revision_key]


def _project_one(redis: Any, revision_key: str, revision: int, ops: Sequence[ProjectionOp]) -> bool:
    """One ``PROJECT_SCRIPT`` run: ``ops`` (all on ``revision_key``'s plane) at ``revision``."""
    args: List[str] = [str(int(revision))]
    for op in ops:
        args.extend((op.kind, str(len(op.values)), *(str(v) for v in op.values)))
    return bool(redis.eval(PROJECT_SCRIPT, 1 + len(ops), revision_key, *(op.key for op in ops), *args))


# The revision a sleeping tenant's key reads as: never behind, so a pass leaves it for the pass after its wake.
_NOT_READ_REVISION = 2**62


def _revisions_on_valkey(redis: Any, keys: Sequence[str]) -> Dict[str, int]:
    """Each key's projected revision (0 when missing), read one pipeline per plane.

    A key in the Valkey of a sleeping tenant whose work this is not is not
    read: it counts as current, and the first pass after the tenant wakes
    projects what it missed. So it is with one whose Valkey does not answer,
    and the first pass that reads it again.
    """
    from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken, skipped_tenant

    asleep = asleep_not_woken()
    by_plane: Dict[Plane, List[str]] = {}
    seen: Dict[str, int] = {}
    for key in keys:
        plane = plane_of(key)
        if plane.tenant_id and plane.tenant_id in asleep:
            seen[key] = _NOT_READ_REVISION
            continue
        by_plane.setdefault(plane, []).append(key)
    for plane, plane_keys in by_plane.items():
        try:
            pipe = redis.pipeline()
            for key in plane_keys:
                pipe.get(key)  # the first key picks the Valkey, and is refused if it does not answer
            values = pipe.execute(raise_on_error=False)
        except (redis_lib.exceptions.RedisError, OSError) as exc:
            values = [exc] * len(plane_keys)
        for key, value in zip(plane_keys, values):
            if isinstance(value, Exception):
                if not skipped_tenant(value, what="catalog_projection", tenant_id=plane.tenant_id or ""):
                    raise value
                seen[key] = _NOT_READ_REVISION
                continue
            seen[key] = int(redis_text(value)) if value is not None else 0
    return seen


def _sentinel_time(value: Any) -> float:
    """The wall-clock time a sentinel records; 0 (run a pass) when it is unreadable."""
    try:
        return float(redis_text(value))
    except (TypeError, ValueError):
        return 0.0


def _owners_with_valkeys(label: str, owners: List[Tuple[str, int]], revision_key: Callable[[str], str]
                         ) -> List[Tuple[str, int]]:
    """``owners`` without those whose projection is on a tenant plane with no Valkey (a tenant that no longer exists)."""
    from motet.core.distributed.plane_router import tenants_with_valkeys

    with_valkeys = tenants_with_valkeys()
    if with_valkeys is None:
        return owners
    kept: List[Tuple[str, int]] = []
    orphans: List[str] = []
    for owner, rev in owners:
        tenant = plane_of(revision_key(owner)).tenant_id
        if tenant and tenant not in with_valkeys:
            orphans.append(owner)
            continue
        kept.append((owner, rev))
    if orphans:
        logger.warning("catalog_projection_orphan_owners", family=label, owners=sorted(orphans),
                       note="the record names owners with no tenant Valkey; they are not projected")
    return kept


def reconcile_projection(
    redis: Any,
    *,
    label: str,
    sentinel_key: str,
    revisions: Callable[[], List[Tuple[str, int]]],
    revision_key: Callable[[str], str],
    rebuild: Callable[[str], bool],
    after: Optional[Callable[[Set[str]], Dict[str, Any]]] = None,
    force: bool = False,
    platform_revision_key: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """Rebuild every owner whose projected revision is missing or behind the record's.

    A no-op (one GET) unless ``sentinel_key`` is missing (Valkey was flushed
    or restored), ``FULL_PASS_SECONDS`` have passed since the last pass by
    any platform member (the sentinel holds that pass's wall-clock time), or
    ``force``. ``revisions`` lists (owner, record revision); ``rebuild(owner)``
    re-projects one owner and says whether Valkey took it; ``after`` gets the
    owners the record knows and returns extra report fields. An owner is
    behind when its ``revision_key`` (or, for a projection on two planes,
    its ``platform_revision_key``) holds less than the record's revision;
    the revisions are read one pipeline per plane.
    """
    sentinel = redis.get(sentinel_key)
    if not force and sentinel is not None and time.time() - _sentinel_time(sentinel) < FULL_PASS_SECONDS:
        return {"status": "skipped"}
    owners = _owners_with_valkeys(label, revisions(), revision_key)
    keys_of = {owner: _revision_keys(revision_key(owner),
                                     platform_revision_key(owner) if platform_revision_key else None)
               for owner, _rev in owners}
    seen = _revisions_on_valkey(redis, sorted({k for keys in keys_of.values() for k in keys}))
    rebuilt: List[str] = []
    for owner, rev in owners:
        if min(seen[k] for k in keys_of[owner]) < rev and rebuild(owner):
            rebuilt.append(owner)
    report: Dict[str, Any] = {"status": "ok", "owners": len(owners), "rebuilt": rebuilt,
                              "after_flush": sentinel is None}
    if after is not None:
        report.update(after({owner for owner, _rev in owners}))
    redis.set(sentinel_key, str(int(time.time())))
    if rebuilt or sentinel is None or any(v for k, v in report.items() if k not in ("status", "owners", "rebuilt",
                                                                                   "after_flush")):
        logger.info("catalog_projection_reconciled", family=label, **report)
    return report


@dataclass(frozen=True)
class CacheTarget:
    """One key of a row's copy: a hash (``dict`` of string fields) or a string."""

    key: str
    value: Union[Dict[str, str], str]


def _fill_args(seen: str, ttl: int, targets: Sequence[CacheTarget]) -> List[str]:
    args: List[str] = [seen, str(ttl)]
    for target in targets:
        if isinstance(target.value, dict):
            pairs: List[str] = []
            for field, value in target.value.items():
                pairs.extend((str(field), str(value)))
            args.extend(("h", str(len(pairs)), *pairs))
        else:
            args.extend(("s", "1", str(target.value)))
    return args


def fill(
    redis: Any,
    generation_key: str,
    seen: Any,
    targets: Sequence[CacheTarget],
    *,
    ttl: Optional[int] = None,
    label: str = "record",
) -> bool:
    """Write the copy unless the generation moved since ``seen`` was read; True when written.

    A failure is logged and swallowed: the reader still answers from the
    record, and the next read tries again.
    """
    if not targets:
        return False
    seen_text = redis_text(seen)
    seconds = FILL_TTL_BACKSTOP_SECONDS if ttl is None else max(1, min(int(ttl), FILL_TTL_BACKSTOP_SECONDS))
    try:
        return bool(redis.eval(FILL_SCRIPT, 1 + len(targets), generation_key,
                               *(t.key for t in targets), *_fill_args(seen_text, seconds, targets)))
    except Exception as exc:
        logger.warning("record_cache_fill_failed", record=label, generation_key=generation_key,
                       error=str(exc), error_type=type(exc).__name__)
        return False


def invalidate(redis: Any, generation_key: str, keys: Sequence[str]) -> None:
    """Move the generation and delete the copy in one transaction (raises on failure)."""
    pipe = redis.pipeline()
    pipe.incr(generation_key)
    if keys:
        pipe.delete(*keys)
    pipe.execute()


def invalidate_retrying(redis: Any, generation_key: str, keys: Sequence[str], *, label: str, what: str) -> bool:
    """``invalidate`` up to ``INVALIDATE_ATTEMPTS`` times; False when every attempt failed.

    The record already holds the write, so the caller reports the write as
    failed (it is retried) and the stale copy ends at its backstop TTL.
    """
    for attempt in range(1, INVALIDATE_ATTEMPTS + 1):
        try:
            invalidate(redis, generation_key, keys)
            return True
        except Exception as exc:
            logger.warning("record_invalidation_retry", record=label, row=what, attempt=attempt,
                           error=str(exc), error_type=type(exc).__name__)
            if attempt < INVALIDATE_ATTEMPTS:
                worker_sleep(0.2 * attempt)
    logger.error("record_invalidation_failed", record=label, row=what, backstop_seconds=FILL_TTL_BACKSTOP_SECONDS)
    return False


__all__ = [
    "CacheTarget",
    "FULL_PASS_SECONDS",
    "FILL_SCRIPT",
    "FILL_TTL_BACKSTOP_SECONDS",
    "INVALIDATE_ATTEMPTS",
    "PROJECT_SCRIPT",
    "ProjectionOp",
    "fill",
    "invalidate",
    "invalidate_retrying",
    "project",
    "reconcile_projection",
]
