"""
Motet - Seat registry: one control-plane record per running seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The control plane's record of every Firecracker seat, whatever its role
    (worker, MCP server, workspace, bundle and the rest), and of the hosts they
    run on (vault note §6a). A record says which seat, what role, which
    tenant, which host, who owns it (a workspace's worker seat), what it was
    woken with (snapshot, size class, slots, link) and — only for a role
    with vault access — its lease: the hash and expiry of the opaque token
    the guest presents to ``/api/v1/vault/resolve`` instead of holding the
    platform vault master key.

    The registry owns intent and ownership; a host agent owns observed
    state (``GET /shelf``). ``reconcile`` compares the two, makes the
    registry true to the host, and keeps the leases of seats the host runs
    alive.

    Built for more than one host: records carry ``host_id``, a snapshot is
    the pair (host, id), a link is an address recorded for the owner, and
    nothing host-internal (slot numbers, namespace names) is identity.

    Lease lifecycle is the control plane's alone: issued on ensure, revoked
    on stop, hibernate and release, with a sliding expiry extended when the
    lease is used or the reconcile sees its seat running, and a hard cap.

    Every change to a seat record is a compare-and-swap on the JSON Valkey
    holds (``SeatRegistryStore.cas`` / ``cad``, a Lua script on Valkey): a
    writer reads the record, changes it and writes it back only if nothing
    else wrote in between, else reads again and reapplies (``_attempts``, the
    one retry loop; ``_update`` for a change to an existing record). Four
    processes write records (the platform's lifecycle, the API's, the
    gateway's and the device relay's lease slides), so a slide that lands
    after a stop cannot bring the record back, and a stop cannot delete a
    record a restart has just replaced.
    ``lease_renewal_due`` names running seats whose lease is dead or near
    the cap; the idle sweep cycles those tenants so a fresh start mints new
    leases. The host agent only carries the token.

Dependencies:
    - motet.core.distributed.redis_manager: sync Redis client (RedisSeatStore)
    - motet.core.distributed.tenant_keys: ``product_key`` for the ``motet:seats:`` family
    - motet.core.seat.roles: which roles have vault access
    - motet.core.distributed.seats.host_record: ``catalog.seat_hosts``, the hosts' durable record
    - motet.core.distributed.seats.snapshot_record: ``catalog.seat_snapshots``, the snapshot inventory
    - motet.core.distributed.seats.usage: the run start and stop entries seat metering reads

Usage:
    from motet.core.distributed.seats.registry import get_seat_registry
    registry = get_seat_registry()
    registry.record_start("core_ab12cd34", role="worker", tenant_id="acme", host_id="fc-host-1", slots=100)
    token = registry.issue_lease("core_ab12cd34")
    session = registry.verify_lease(token)  # SeatLeaseSession or None
    released = registry.record_discard("core_ab12cd34")  # ids of the seats it owned

Notes:
    - A released seat is ``hibernated`` (a version on the shelf) or ``stopped``
      (its named volume kept, no version); ``is_released`` names both, and
      every reader treats them alike.
    - The store is an interface: Valkey, the live copy every placement
      reads. A host row's durable fields (id, URL, state, fence, hardware)
      are also recorded in Postgres (``catalog.seat_hosts``) whenever they
      change, and the platform worker rebuilds Valkey's host rows from it
      (``host_record.rebuild_seat_hosts``). Each hibernated version is
      recorded in ``catalog.seat_snapshots`` (``snapshot_record``), from
      which the platform worker rebuilds hibernated records Valkey lost;
      running records and leases are Valkey only.
    - Each run (a seat serving one tenant from start or claim to stop)
      appends a start and a stop entry to its tenant's usage stream
      (``seats.usage``), which the audit ingest writes to
      ``audit.seat_usage``; an append that fails never fails the operation.
    - A registry failure never fails a seat operation in the callers that
      only record (phase 1); a caller that needs a lease fails closed.
    - A record's ``fields["shelf_key"]`` is its seat's wrapped shelf key
      and ``fields["volume_seal"]`` its volume's last sealed push generation
      (``shelf_keys``): ``reserve`` and ``record_start`` keep the ones the
      previous record held unless they are given them, so a re-start keeps
      its alias's key. Listings leave the key out (``public_dict``).
    - A ``stopped`` record names no disk: ``record_release(..., "stopped")``
      and ``mark_stopped`` drop ``fields["bundle_disk"]``. Its seat wakes
      from its role's golden, and the start names the disk it runs on (a
      workspace's: its stack's or bundle's current image) and records it
      again.
    - A workspace a person keeps awake has a mark beside its record
      (``keep_awake``, ``motet:seats:keep_awake:{seat_id}``: the time it
      ends, its conversation, choice and project, who started it and when;
      kept a day past its end, lapsed): the idle pass reads it to leave the
      workspace running without waking the tenant's Valkey, where the
      keep-awake's own record is (``seats.keep_awake``), and to end a lapsed
      one with its reason; the renewal holds a hold to it, and Manage lists
      from it. Beside it are the principal who started it
      (``keep_awake_by``), the set of kept-awake seats
      (``kept_awake_seats``), when the platform's renewal next looks at it
      (``keep_awake_renewal``: a time, never a hold or a value) and its last
      try (``keep_awake_tried``: when, the hold id, the expiry it sent, the
      tries in a row that did not renew), all dropped by ``end_keep_awake``
      and lapsing at its end.
      How a workspace's last keep-awake ended is kept beside it for a week
      (``note_keep_awake_ended``, ``motet:seats:keep_awake_ended:{seat_id}``)
      for its chat to show.
"""

from __future__ import annotations

import hashlib
import json
import os
from motet.core.utils.redis_decode import decode_bytes
from motet.core.utils.env import env_float, env_int
import re
import secrets
import time
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Tuple, TypeVar

import structlog

from motet.core.distributed.seats.backends import OUTCOME_HIBERNATED, OUTCOME_STOPPED
from motet.core.distributed.seats.roles import (  # noqa: F401  (the role facts, re-exported for the registry's callers)
    BUNDLE_SEAT_ROLE,
    DEVICE_BROKER_SEAT_ROLE,
    MEDIA_SEAT_ROLE,
    SHELF_KEY_FIELD,
    SIDE_SEAT_ROLES,
    TASKIQ_SEAT_ROLES,
    VOLUME_SEAL_FIELD,
    is_fresh_workspace,
    keeps_volume,
    role_spec,
    snapshot_alias,
    snapshot_version_stamp,
    volume_for,
    warm_snapshot_alias,
)
from motet.core.distributed.seats.usage import (
    STOP_CLAIMED, STOP_HIBERNATED, STOP_ORPHANED, STOP_RESTARTED, STOP_STOPPED, STOP_TERMINATED, WAKE_CLAIM, emit_start, emit_stop,
)
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

T = TypeVar("T")

SEATS_FAMILY = "seats"
LEASE_TOKEN_PREFIX = "sl_"

STATE_STARTING = "starting"  # reserved for a start in flight: its lease is already live (the guest uses it while waking)
STATE_RUNNING = "running"
STATE_HIBERNATED = OUTCOME_HIBERNATED  # its memory kept as a snapshot on the shelf
STATE_STOPPED = OUTCOME_STOPPED  # its compute gone, its named volume kept (a workspace, a tenant Valkey)
_LEASE_STATES = (STATE_STARTING, STATE_RUNNING)
# A released seat: nothing runs, the record stays so a later ensure wakes it.
RELEASED_STATES = (STATE_HIBERNATED, STATE_STOPPED)


def is_released(state: str) -> bool:
    """Whether a record in ``state`` is a released seat (``hibernated`` or ``stopped``): nothing of it runs."""
    return state in RELEASED_STATES

DEFAULT_HOST_ID = "fc-host-1"


def lease_idle_ttl_seconds() -> int:
    """Sliding expiry: a lease unused for this long is dead (default 1 h)."""
    return max(60, env_int("MOTET_SEAT_LEASE_IDLE_TTL_SECONDS", 3600))


def lease_hard_ttl_seconds() -> int:
    """Backstop: no lease outlives this, used or not (default 24 h)."""
    return max(lease_idle_ttl_seconds(), env_int("MOTET_SEAT_LEASE_HARD_TTL_SECONDS", 86400))


def lease_renew_margin_seconds() -> int:
    """How long before a lease's hard cap an idle tenant is cycled for fresh leases (default 1 h, at most a quarter of the cap)."""
    margin = env_int("MOTET_SEAT_LEASE_RENEW_MARGIN_SECONDS", 3600)
    return max(0, min(margin, lease_hard_ttl_seconds() // 4))


class SeatRegistryError(RuntimeError):
    """A registry operation that must not be silently ignored (e.g. a lease for a role without vault access)."""


class SeatRegistryConflict(SeatRegistryError):
    """A record changed under a writer more times than it would retry; the caller's change was not applied."""


#: How many times a change is reapplied over a record another writer changed in between.
CAS_ATTEMPTS = 5

# Compare-and-swap on a string key: write ARGV[2] only when the key holds ARGV[1] ("" means: does not exist).
CAS_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if ARGV[1] == '' then
  if current then return 0 end
elseif current ~= ARGV[1] then
  return 0
end
if ARGV[3] ~= '' then
  redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
else
  redis.call('SET', KEYS[1], ARGV[2])
end
return 1
"""
# Compare-and-delete: delete only when the key still holds ARGV[1].
CAD_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 1
end
return 0
"""
# Slide one seat's lease: only ``lease_expires_at`` changes, never past the hard cap, and only for a live
# lease whose hash is ARGV[1] on a starting or running seat. ARGV[2] is now, ARGV[3] the wanted expiry.
# The record's JSON is edited in place at its own ``"lease_hash": "<hash>", "lease_expires_at": ...`` (the
# order ``SeatRecord`` writes them in; the hash is hex, so no pattern character), so nothing else in it can
# change, a nested value named like the field included. 1: the lease is live (slid or not); 0: not.
EXTEND_LEASE_SCRIPT = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local rec = cjson.decode(raw)
if rec['lease_hash'] ~= ARGV[1] then return 0 end
if rec['state'] ~= 'running' and rec['state'] ~= 'starting' then return 0 end
local now = tonumber(ARGV[2])
local want = tonumber(ARGV[3])
local expires = tonumber(rec['lease_expires_at']) or 0
local hard = tonumber(rec['lease_hard_expires_at']) or 0
if now >= expires or now >= hard then return 0 end
if want > hard then want = hard end
if want <= expires then return 1 end
local anchor = '"lease_hash": "' .. ARGV[1] .. '", "lease_expires_at": '
local slid, n = string.gsub(raw, anchor .. '[%d%.eE%+%-]+', anchor .. string.format('%.6f', want), 1)
if n ~= 1 then return 0 end
redis.call('SET', KEYS[1], slid)
return 1
"""


def extend_lease_locally(raw: Optional[str], token_hash: str, now: float, want: float) -> Tuple[bool, Optional[str]]:
    """``EXTEND_LEASE_SCRIPT`` in Python (the in-memory store): (the lease is live, the record to write or None)."""
    if not raw:
        return False, None
    data = json.loads(raw)
    if data.get("lease_hash") != token_hash or data.get("state") not in _LEASE_STATES:
        return False, None
    expires, hard = float(data.get("lease_expires_at") or 0), float(data.get("lease_hard_expires_at") or 0)
    if now >= expires or now >= hard:
        return False, None
    want = min(want, hard)
    if want <= expires:
        return True, None
    return True, json.dumps({**data, "lease_expires_at": want})


def configured_hosts() -> List[Tuple[str, str]]:
    """``(host_id, agent_url)`` pairs the environment names, the default host first."""
    pairs: List[Tuple[str, str]] = []
    default_url = (os.environ.get("MOTET_LIFECYCLE_FC_BASE_URL") or "").strip().rstrip("/")
    if default_url:
        pairs.append(((os.environ.get("MOTET_FC_HOST_ID") or DEFAULT_HOST_ID).strip(), default_url))
    for entry in re.split(r"[,;]", os.environ.get("MOTET_LIFECYCLE_FC_HOSTS") or ""):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        host_id, _, url = entry.partition("=")
        host_id, url = host_id.strip(), url.strip().rstrip("/")
        if host_id and url and host_id not in {h for h, _ in pairs}:
            pairs.append((host_id, url))
    return pairs


HOST_STATE_ACTIVE = "active"
HOST_STATE_DRAINING = "draining"
# Set by the reconcile, never by an operator: the host stopped answering
# long enough that its running seats were retired and its tenants wake
# elsewhere. It takes no seats until it answers again and is fenced.
HOST_STATE_LOST = "lost"

# The address of the host a Docker seat backend registers itself as. No other
# backend can reach it, so under Firecracker it never answers.
DOCKER_HOST_URL = "docker://local"


def host_lost_after_seconds() -> float:
    """How long a host may stay silent before the reconcile declares it lost (MOTET_SEAT_HOST_LOST_AFTER_SECONDS, default 300)."""
    return max(60.0, env_float("MOTET_SEAT_HOST_LOST_AFTER_SECONDS", 300.0))


@dataclass(frozen=True)
class SeatHost:
    """A host that runs seats: named by the operator, refreshed from its own shelf.

    ``stamp`` is what the host's shelf reports about its images (per-role
    rootfs digests, guest overlay, Firecracker version,
    kernel); a warm snapshot restores only on a host with the same stamp.
    ``capacity`` is the host's admission report. Both are written by the
    reconcile from the host's observation. ``draining`` takes no new seats.
    ``hardware`` is what the host's agent reports it is made of (CPU model,
    CPUs, cores, memory, shelf disk, kernel). ``substrate`` is what runs its
    seats (``firecracker``; the fleet builds the host's backend by it) and
    ``offers`` what it has for seats that need it (``gpu``, ...), both what
    the host's shelf reports. The id, URL, state, fence and hardware are
    durable: ``catalog.seat_hosts`` records them (``host_record``) and
    Valkey's copy is rebuilt from it.
    """

    host_id: str
    agent_url: str
    state: str = HOST_STATE_ACTIVE
    substrate: str = "firecracker"
    offers: List[str] = field(default_factory=list)
    capacity: Dict[str, Any] = field(default_factory=dict)
    stamp: Dict[str, Any] = field(default_factory=dict)
    updated_at: float = 0.0
    # When the host first failed to answer, since it last did; 0 while it answers.
    silent_since: float = 0.0
    # Declared lost: when it answers again, every seat it runs that the
    # registry does not know is terminated before it takes seats again.
    fence: bool = False
    hardware: Dict[str, Any] = field(default_factory=dict)


def _durable(host: SeatHost) -> tuple:
    """The fields ``catalog.seat_hosts`` records; a change to any other field stays in Valkey."""
    return (host.agent_url, host.state, host.fence, dict(host.hardware))


@dataclass
class SeatRecord:
    """One seat: starting, running, or released (hibernated or stopped)."""

    seat_id: str
    role: str
    tenant_id: str
    host_id: str
    owner: str = ""  # the seat that owns this one (a workspace's worker seat); cascade follows this
    service_id: str = ""
    instance_key: str = ""
    snapshot_host: str = ""  # a snapshot is the pair (host, id), never a bare id
    snapshot_id: str = ""
    # The snapshot is in the bucket (the host's shelf reported it pushed, or
    # a move waited for the push): any host on the stamp can pull and
    # restore it, so a wake may go elsewhere than ``snapshot_host``.
    snapshot_pushed: bool = False
    link: Optional[Dict[str, Any]] = None  # where the owner reaches a workspace seat (never the secret)
    size_class: str = ""
    mem_mib: int = 0  # the memory the host committed to the seat (its size class), for metering
    slots: int = 0
    state: str = STATE_RUNNING
    created_at: float = 0.0
    updated_at: float = 0.0
    lease_hash: str = ""
    lease_expires_at: float = 0.0
    lease_hard_expires_at: float = 0.0
    # Bumped by every ensure (a start, or an idempotent "already running").
    # A release names the generation it was issued for; one that arrives
    # after a newer ensure is stale and must not stop the seat.
    generation: int = 0
    # When the seat's current run began serving its tenant (a start, or a
    # blank's claim): the key of its row in ``audit.seat_usage``.
    run_started_at: float = 0.0
    # How the current run began: ``warm`` (the seat's own snapshot), ``cold``
    # (a golden), ``claim`` (a blank claimed for the tenant); "" when the
    # host did not say.
    wake: str = ""
    # Role-specific identity the views need: a workspace seat's tuple
    # (conversation_id, bundle_id, skill_name, image_stack, volume_id, mode).
    fields: Dict[str, str] = field(default_factory=dict)

    @property
    def home_host(self) -> str:
        """The host a released seat wakes on first: its snapshot's, else the one it ran on."""
        return self.snapshot_host or self.host_id

    def public_dict(self) -> Dict[str, Any]:
        """The record without the lease hash or the wrapped shelf key (listing, reports)."""
        data = asdict(self)
        data.pop("lease_hash", None)
        data["has_lease"] = bool(self.lease_hash)
        data["fields"] = {k: v for k, v in (data.get("fields") or {}).items() if k != SHELF_KEY_FIELD}
        return data


@dataclass(frozen=True)
class SeatLeaseSession:
    """What a verified lease says about its bearer."""

    seat_id: str
    role: str
    tenant_id: str
    host_id: str
    # The bundle a bundle seat serves and that bundle's namespace (its record's ``fields``); "" otherwise.
    bundle_id: str = ""
    namespace: str = ""


#: A record's fields kept across a re-start of the seat.
_KEPT_FIELDS = (SHELF_KEY_FIELD, VOLUME_SEAL_FIELD)
#: What a ``stopped`` record no longer holds: the disk its last run bound. A stopped seat wakes from its role's
#: golden, and its start names the disk it runs on (a workspace's: its stack's or bundle's current image), so a
#: stopped record names no disk the runtime bucket's retention would have to keep.
_UNBOUND_WHEN_STOPPED = ("bundle_disk",)


def _set_stopped(record: "SeatRecord", fields: Optional[Dict[str, str]] = None) -> None:
    """Make ``record`` a ``stopped`` one: no snapshot, on its host, without the disk its last run bound; ``fields``
    adds what the backend keeps the seat by (a Docker container)."""
    record.state = STATE_STOPPED
    record.snapshot_id, record.snapshot_host, record.snapshot_pushed = "", record.host_id, False
    kept = {k: v for k, v in (record.fields or {}).items() if k not in _UNBOUND_WHEN_STOPPED}
    record.fields = {**kept, **{k: str(v) for k, v in (fields or {}).items()}}


def seat_fields(fields: Optional[Dict[str, Any]], previous: Optional["SeatRecord"] = None) -> Dict[str, str]:
    """A record's ``fields`` as the registry stores them: string keys and string values.

    ``previous``: the record being replaced; its wrapped shelf key and its
    volume's sealed generation stay unless ``fields`` brings them.
    """
    out = {str(k): str(v) for k, v in (fields or {}).items()}
    for name in _KEPT_FIELDS:
        kept = (previous.fields or {}).get(name) if previous is not None else None
        if kept and name not in out:
            out[name] = str(kept)
    return out


class SeatRegistryStore(Protocol):
    """The few operations the registry needs from its store."""

    def get(self, key: str) -> Optional[str]: ...
    def mget(self, keys: List[str]) -> List[Optional[str]]: ...
    def set(self, key: str, value: str, ttl_seconds: Optional[int] = None) -> None: ...
    def cas(self, key: str, expected: Optional[str], value: str, ttl_seconds: Optional[int] = None) -> bool:
        """Write ``value`` only while the key holds ``expected`` (None: only while it does not exist)."""
        ...
    def cad(self, key: str, expected: str) -> bool:
        """Delete the key only while it holds ``expected``."""
        ...
    def extend_lease(self, key: str, token_hash: str, now: float, until: float) -> bool:
        """Slide a record's lease to ``until`` (never past its hard cap; nothing else changes); whether it is live."""
        ...
    def delete(self, key: str) -> None: ...
    def sadd(self, key: str, member: str) -> None: ...
    def srem(self, key: str, member: str) -> None: ...
    def smembers(self, key: str) -> List[str]: ...
    def xadd(self, key: str, fields: Dict[str, str], maxlen: int) -> None: ...
    def xrevrange(self, key: str, count: int) -> List[Dict[str, str]]:
        """A stream's newest ``count`` entries, newest first, as their fields."""
        ...


class MemorySeatStore:
    """In-process store (tests, single-process tools). TTLs are honoured against ``time.time``."""

    def __init__(self) -> None:
        self._values: Dict[str, tuple] = {}
        self._sets: Dict[str, set] = {}
        self.streams: Dict[str, List[Dict[str, str]]] = {}

    def get(self, key: str) -> Optional[str]:
        item = self._values.get(key)
        if item is None:
            return None
        value, expires_at = item
        if expires_at and time.time() >= expires_at:
            self._values.pop(key, None)
            return None
        return value

    def mget(self, keys: List[str]) -> List[Optional[str]]:
        return [self.get(key) for key in keys]

    def set(self, key: str, value: str, ttl_seconds: Optional[int] = None) -> None:
        self._values[key] = (value, time.time() + ttl_seconds if ttl_seconds else 0.0)

    def cas(self, key: str, expected: Optional[str], value: str, ttl_seconds: Optional[int] = None) -> bool:
        if self.get(key) != expected:
            return False
        self.set(key, value, ttl_seconds)
        return True

    def extend_lease(self, key: str, token_hash: str, now: float, until: float) -> bool:
        live, slid = extend_lease_locally(self.get(key), token_hash, now, until)
        if slid is not None:
            self._values[key] = (slid, self._values[key][1])
        return live

    def cad(self, key: str, expected: str) -> bool:
        if self.get(key) != expected:
            return False
        self.delete(key)
        return True

    def delete(self, key: str) -> None:
        self._values.pop(key, None)

    def sadd(self, key: str, member: str) -> None:
        self._sets.setdefault(key, set()).add(member)

    def srem(self, key: str, member: str) -> None:
        self._sets.get(key, set()).discard(member)

    def smembers(self, key: str) -> List[str]:
        return sorted(self._sets.get(key, set()))

    def xadd(self, key: str, fields: Dict[str, str], maxlen: int) -> None:
        entries = self.streams.setdefault(key, [])
        entries.append(dict(fields))
        del entries[:-maxlen]

    def xrevrange(self, key: str, count: int) -> List[Dict[str, str]]:
        return [dict(e) for e in reversed(self.streams.get(key, [])[-count:])] if count > 0 else []


class RedisSeatStore:
    """The ``motet:seats:`` family on the platform Redis."""

    CLIENT_ID = "seat_registry"

    def _client(self) -> Any:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        return get_sync_redis_client(self.CLIENT_ID)

    def get(self, key: str) -> Optional[str]:
        return decode_bytes(self._client().get(key))

    def mget(self, keys: List[str]) -> List[Optional[str]]:
        return [decode_bytes(v) for v in self._client().mget(keys)] if keys else []

    def set(self, key: str, value: str, ttl_seconds: Optional[int] = None) -> None:
        if ttl_seconds:
            self._client().set(key, value, ex=int(ttl_seconds))
        else:
            self._client().set(key, value)

    def extend_lease(self, key: str, token_hash: str, now: float, until: float) -> bool:
        """``EXTEND_LEASE_SCRIPT``: the one seat-record write a lease check makes."""
        if not token_hash or any(c not in "0123456789abcdef" for c in token_hash):
            return False
        return bool(int(self._client().eval(EXTEND_LEASE_SCRIPT, 1, key, token_hash, repr(float(now)),
                                            repr(float(until))) or 0))

    def cas(self, key: str, expected: Optional[str], value: str, ttl_seconds: Optional[int] = None) -> bool:
        """One round trip on Valkey: the compare and the write run as one script."""
        return bool(int(self._client().eval(CAS_SCRIPT, 1, key, expected or "", value,
                                            str(int(ttl_seconds)) if ttl_seconds else "") or 0))

    def cad(self, key: str, expected: str) -> bool:
        return bool(int(self._client().eval(CAD_SCRIPT, 1, key, expected) or 0))

    def delete(self, key: str) -> None:
        self._client().delete(key)

    def sadd(self, key: str, member: str) -> None:
        self._client().sadd(key, member)

    def srem(self, key: str, member: str) -> None:
        self._client().srem(key, member)

    def smembers(self, key: str) -> List[str]:
        return sorted(filter(None, (decode_bytes(m) for m in self._client().smembers(key))))

    def xadd(self, key: str, fields: Dict[str, str], maxlen: int) -> None:
        self._client().xadd(key, fields, maxlen=maxlen, approximate=True)

    def xrevrange(self, key: str, count: int) -> List[Dict[str, str]]:
        rows = self._client().xrevrange(key, count=count) if count > 0 else []
        return [{str(decode_bytes(k)): str(decode_bytes(v)) for k, v in (fields or {}).items()} for _id, fields in rows]


def _key(*parts: str) -> str:
    from motet.core.distributed.tenant_keys import product_key

    return product_key(":".join((SEATS_FAMILY, *parts)))


#: How long a keep-awake mark is kept past its end, lapsed, for the idle pass to end it with its reason.
KEEP_AWAKE_LAPSED_KEEP_S = 24 * 3600


def _keep_awake_mark(raw: Any) -> Optional[Dict[str, Any]]:
    """A stored keep-awake mark: JSON with its end, conversation, choice, approver, project and start; None for
    anything else."""
    if raw is None:
        return None
    text = decode_bytes(raw) if isinstance(raw, bytes) else str(raw)
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    try:
        until = float(value.get("until"))
        approved_at = float(value.get("approved_at") or 0)
    except (TypeError, ValueError):
        return None
    return {"until": until, "conversation_id": str(value.get("conversation_id") or ""),
            "choice": str(value.get("choice") or ""), "by": str(value.get("by") or ""),
            "project_id": str(value.get("project_id") or ""), "approved_at": approved_at}


def record_key(seat_id: str) -> str:
    """The platform key of ``seat_id``'s record (a reader that batches it with other keys reads it directly)."""
    return _key("rec", seat_id)


def lease_hash(token: str) -> str:
    """What the registry stores for a lease (never the token): its SHA-256, hex."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def role_has_vault_access(role: str) -> bool:
    """Whether seats of ``role`` get a lease — a property of the role, never a list of names here."""
    from motet.core.seat.roles import ROLES

    seat_role = ROLES.get(role)
    return bool(seat_role is not None and seat_role.vault_access == "tenant")


def role_gets_lease(role: str) -> bool:
    """Whether a seat of ``role`` may hold a lease at all: one with vault access, or one that serves
    its own stream link (an MCP server seat: a lease the Valkey gateway alone accepts)."""
    if role_has_vault_access(role):
        return True
    from motet.core.seat.roles import ROLES

    seat_role = ROLES.get(role)
    return bool(seat_role is not None and seat_role.stream_link)


class SeatRegistry:
    """Seat and host records, leases, the owner cascade, and a report-only reconcile."""

    def __init__(self, store: Optional[SeatRegistryStore] = None, host_record: Any = None) -> None:
        self.store: SeatRegistryStore = store or RedisSeatStore()
        self._host_record = host_record

    # --- hosts ---

    def upsert_host(self, host: SeatHost, *, required: bool = False) -> SeatHost:
        """Write the host's row; a change to its durable fields is recorded in ``catalog.seat_hosts`` first.

        ``required``: an operator's write (the API, the deployer) fails when
        the record cannot take it. The registry's own writes (a host lost or
        unfenced, hardware or a configured URL seen) log and go on: the
        reconcile and the environment derive them again.
        """
        existing = self.get_host(host.host_id)
        if existing is None or _durable(existing) != _durable(host):
            self._record_host(host, required=required)
        self.store.set(_key("host", host.host_id), json.dumps(asdict(host)))
        self.store.sadd(_key("hosts"), host.host_id)
        return host

    def _record_host(self, host: SeatHost, *, required: bool) -> None:
        from motet.core.distributed.seats.host_record import SeatHostRow, get_seat_host_record
        from motet.core.records.catalog import CatalogUnavailable

        row = SeatHostRow(host_id=host.host_id, agent_url=host.agent_url, state=host.state, fence=host.fence,
                          hardware=dict(host.hardware))
        try:
            (self._host_record or get_seat_host_record()).put(row)
        except CatalogUnavailable:
            if required:
                raise
            logger.debug("seat_host_record_unavailable", host_id=host.host_id)
        except Exception as exc:
            if required:
                raise
            logger.warning("seat_host_record_write_failed", host_id=host.host_id, error=str(exc),
                           error_type=type(exc).__name__)

    def get_host(self, host_id: str) -> Optional[SeatHost]:
        raw = self.store.get(_key("host", host_id))
        return SeatHost(**json.loads(raw)) if raw else None

    def list_hosts(self) -> List[SeatHost]:
        """Every host row, by id: the set of ids, then every row in one read, whatever the number of hosts."""
        host_ids = sorted(self.store.smembers(_key("hosts")))
        if not host_ids:
            return []
        rows = self.store.mget([_key("host", host_id) for host_id in host_ids])
        return [SeatHost(**json.loads(raw)) for raw in rows if raw]

    def forget_host(self, host_id: str) -> bool:
        """Remove a host no seat record names; whether it was removed.

        The durable row goes first, and a record that cannot be reached
        raises with Valkey untouched: the other way round, the next rebuild
        would put the host back.
        """
        if self.get_host(host_id) is None or self.list(host_id=host_id):
            return False
        from motet.core.distributed.seats.host_record import get_seat_host_record

        (self._host_record or get_seat_host_record()).delete(host_id)
        self.store.srem(_key("hosts"), host_id)
        self.store.delete(_key("host", host_id))
        self.store.delete(_key("host", host_id, "observation"))
        logger.info("seat_host_forgotten", host_id=host_id)
        return True

    def ensure_configured_hosts(self) -> List[SeatHost]:
        """Write the rows the environment names and return them; a row's state and stamp survive.

        ``MOTET_LIFECYCLE_FC_BASE_URL`` with ``MOTET_FC_HOST_ID`` names one
        host as before; ``MOTET_LIFECYCLE_FC_HOSTS`` names more as
        ``id=url`` pairs separated by commas or semicolons. Rows added by
        the API stay; only a changed url rewrites a row.
        """
        out: List[SeatHost] = []
        for host_id, agent_url in configured_hosts():
            existing = self.get_host(host_id)
            if existing is not None and existing.agent_url == agent_url:
                out.append(existing)
                continue
            base = existing or SeatHost(host_id=host_id, agent_url=agent_url)
            out.append(self.upsert_host(replace(base, agent_url=agent_url)))
        return out

    def refresh_host(
        self,
        host_id: str,
        *,
        stamp: Optional[Dict[str, Any]] = None,
        capacity: Optional[Dict[str, Any]] = None,
        hardware: Optional[Dict[str, Any]] = None,
        substrate: Optional[str] = None,
        offers: Optional[Iterable[str]] = None,
    ) -> Optional[SeatHost]:
        """Record what the host's shelf reported about itself; None for an unknown host.

        Hardware, a substrate or offers the host reports differently are recorded; an empty report keeps what the row has.
        """
        host = self.get_host(host_id)
        if host is None:
            return None
        return self.upsert_host(
            replace(
                host,
                stamp=dict(stamp) if isinstance(stamp, dict) else host.stamp,
                capacity=dict(capacity) if isinstance(capacity, dict) else host.capacity,
                hardware=dict(hardware) if isinstance(hardware, dict) and hardware else host.hardware,
                substrate=str(substrate) if substrate else host.substrate,
                offers=sorted({str(o) for o in offers if o}) if offers is not None else host.offers,
                updated_at=time.time(),
            )
        )

    def note_host_silent(self, host_id: str, now: Optional[float] = None) -> Optional[SeatHost]:
        """The host did not answer: start its silence clock (kept if already running)."""
        host = self.get_host(host_id)
        if host is None or host.silent_since:
            return host
        return self.upsert_host(replace(host, silent_since=float(now if now is not None else time.time())))

    def note_host_answered(self, host_id: str) -> Optional[SeatHost]:
        """The host answered: its silence clock stops."""
        host = self.get_host(host_id)
        if host is None or not host.silent_since:
            return host
        return self.upsert_host(replace(host, silent_since=0.0))

    def lose_host(self, host_id: str) -> Dict[str, List[str]]:
        """Declare a silent host lost: its running seats are retired and it is fenced until it answers.

        Running and starting records on the host are retired (their leases
        die): a workspace's or tenant Valkey's stays as ``stopped``, the
        others go (``record_lost``). Released records (hibernated or stopped)
        stay, and one whose version is in the bucket wakes on another host. Returns the retired seat ids
        and the running seats elsewhere they owned, for the caller to stop.
        """
        host = self.get_host(host_id)
        if host is None:
            return {"retired": [], "owned_elsewhere": []}
        self.upsert_host(replace(host, state=HOST_STATE_LOST, fence=True, updated_at=time.time()))
        retired: List[str] = []
        owned: List[str] = []
        for record in self.list(host_id=host_id):
            if is_released(record.state):
                continue
            for seat_id in self.record_lost(record, stop=STOP_ORPHANED):
                other = self.get(seat_id)
                if other is not None and other.host_id != host_id:
                    owned.append(seat_id)
            retired.append(record.seat_id)
        logger.warning("seat_host_lost", host_id=host_id, retired=len(retired), owned_elsewhere=len(owned))
        return {"retired": sorted(retired), "owned_elsewhere": sorted(set(owned))}

    def unfence_host(self, host_id: str) -> Optional[SeatHost]:
        """A fenced host answered and its unknown seats were stopped: it takes seats again (a lost host goes back to active)."""
        host = self.get_host(host_id)
        if host is None:
            return None
        state = HOST_STATE_ACTIVE if host.state == HOST_STATE_LOST else host.state
        logger.info("seat_host_unfenced", host_id=host_id, state=state)
        return self.upsert_host(replace(host, state=state, fence=False, silent_since=0.0, updated_at=time.time()))

    def set_host_state(self, host_id: str, state: str) -> Optional[SeatHost]:
        """``active`` takes seats, ``draining`` takes none; None for an unknown host.

        A fenced host keeps its fence: it is lifted by the reconcile once
        the host answers and its unknown seats are stopped.
        """
        if state not in (HOST_STATE_ACTIVE, HOST_STATE_DRAINING):
            raise ValueError(f"host state must be active or draining, not {state!r}")
        host = self.get_host(host_id)
        if host is None:
            return None
        return self.upsert_host(replace(host, state=state, updated_at=time.time()), required=True)

    # --- seat records ---

    def get(self, seat_id: str) -> Optional[SeatRecord]:
        return self._load(seat_id)[1]

    def _load(self, seat_id: str) -> Tuple[Optional[str], Optional[SeatRecord]]:
        """The record and the JSON it was read from: what a write compares against."""
        raw = self.store.get(_key("rec", seat_id))
        return raw, (SeatRecord(**json.loads(raw)) if raw else None)

    def _put(self, record: SeatRecord, *, expected: Optional[str], previous: Optional[SeatRecord] = None) -> bool:
        """Write ``record`` only while its key still holds ``expected`` (None: no record); keep the index sets in step.

        ``previous`` is the record the write replaces, whose index entries no
        longer true (another tenant, host or owner) are dropped. False means
        another writer changed the record first: read again and reapply.
        """
        record.updated_at = time.time()
        if not self.store.cas(_key("rec", record.seat_id), expected, json.dumps(asdict(record))):
            return False
        if previous is not None:
            if previous.tenant_id != record.tenant_id:
                self.store.srem(_key("tenant", previous.tenant_id or "-"), record.seat_id)
            if previous.host_id != record.host_id:
                self.store.srem(_key("host", previous.host_id, "seats"), record.seat_id)
            if previous.owner and previous.owner != record.owner:
                self.store.srem(_key("owner", previous.owner), record.seat_id)
        self.store.sadd(_key("all"), record.seat_id)
        self.store.sadd(_key("tenant", record.tenant_id or "-"), record.seat_id)
        self.store.sadd(_key("host", record.host_id, "seats"), record.seat_id)
        if record.owner:
            self.store.sadd(_key("owner", record.owner), record.seat_id)
        return True

    def _update(self, seat_id: str, change: Callable[[SeatRecord], bool]
                ) -> Tuple[Optional[SeatRecord], Optional[SeatRecord], bool]:
        """Read the record, apply ``change`` (True: write it back) and write it under compare-and-swap.

        Returns ``(before, after, changed)``: ``before`` is the record as read,
        ``after`` the one written (the same object when ``change`` declined).
        Both are None for an unknown seat. Reapplied over a record another
        writer changed in between, ``CAS_ATTEMPTS`` times, then
        ``SeatRegistryConflict``. ``change`` must have no side effect of its
        own: it may run more than once.
        """
        def step(raw: Optional[str], record: Optional[SeatRecord]
                 ) -> Optional[Tuple[Optional[SeatRecord], Optional[SeatRecord], bool]]:
            if record is None:
                return None, None, False
            before = replace(record)
            if not change(record):
                return before, before, False
            return (before, record, True) if self._put(record, expected=raw, previous=before) else None

        return self._attempts(seat_id, "writes", step)

    def _attempts(self, seat_id: str, what: str, step: Callable[[Optional[str], Optional[SeatRecord]], Optional[T]]
                  ) -> T:
        """Run ``step(raw, record)`` over a fresh read until it answers (None: another writer got there first).

        ``CAS_ATTEMPTS`` tries, then ``SeatRegistryConflict``; ``what`` names
        the operation in the error.
        """
        for _attempt in range(CAS_ATTEMPTS):
            outcome = step(*self._load(seat_id))
            if outcome is not None:
                return outcome
            logger.info("seat_registry_write_retried", seat_id=seat_id, what=what)
        raise SeatRegistryConflict(f"seat {seat_id!r} changed under {CAS_ATTEMPTS} {what}; the change was not applied")

    def _drop_lease_key(self, record: Optional[SeatRecord]) -> None:
        """Delete the lease token's lookup key of a record whose lease ends (the record itself is the caller's)."""
        if record is not None and record.lease_hash:
            self.store.delete(_key("lease", record.lease_hash))

    def record_start(
        self,
        seat_id: str,
        *,
        role: str,
        tenant_id: str,
        host_id: str,
        owner: str = "",
        service_id: str = "",
        instance_key: str = "",
        snapshot_id: str = "",
        link: Optional[Dict[str, Any]] = None,
        size_class: str = "",
        mem_mib: int = 0,
        slots: int = 0,
        fields: Optional[Dict[str, str]] = None,
        wake: str = "",
        wake_seconds: Optional[float] = None,
    ) -> SeatRecord:
        """A seat is running: a new run opens (a usage start entry, ``wake`` and its seconds when known).

        A re-start of a known seat keeps its creation time and drops any old
        lease — except the lease ``reserve`` issued for this very start,
        which the guest is already using. A run the seat still had open is
        closed as restarted.
        """
        def step(raw: Optional[str], previous: Optional[SeatRecord]
                 ) -> Optional[Tuple[Optional[SeatRecord], SeatRecord, bool, float]]:
            reserved = previous is not None and previous.state == STATE_STARTING
            now = time.time()
            record = SeatRecord(
                seat_id=seat_id, role=role, tenant_id=tenant_id, host_id=host_id, owner=owner,
                service_id=service_id, instance_key=instance_key,
                snapshot_host=host_id if snapshot_id else "", snapshot_id=snapshot_id,
                link=dict(link) if link else None, size_class=size_class, mem_mib=int(mem_mib or 0), slots=int(slots or 0),
                state=STATE_RUNNING, created_at=previous.created_at if previous else now,
                generation=(previous.generation if previous else 0) + 1,
                run_started_at=now, wake=wake,
                fields=seat_fields(fields, previous),
            )
            if reserved and previous is not None:
                record.lease_hash = previous.lease_hash
                record.lease_expires_at = previous.lease_expires_at
                record.lease_hard_expires_at = previous.lease_hard_expires_at
            return (previous, record, reserved, now) if self._put(record, expected=raw, previous=previous) else None

        previous, record, reserved, now = self._attempts(seat_id, "starts", step)
        if previous is not None:
            if not reserved:
                self._drop_lease_key(previous)
            if previous.state == STATE_RUNNING and previous.run_started_at:
                emit_stop(self.store, previous, STOP_RESTARTED, stopped_at=now)
        logger.info("seat_registry_start", seat_id=seat_id, role=role, tenant_id=tenant_id, host_id=host_id, owner=owner or None)
        emit_start(self.store, record, wake=wake, wake_seconds=wake_seconds)
        return record

    def set_tenant(self, seat_id: str, tenant_id: str) -> Optional[SeatRecord]:
        """A running seat now serves ``tenant_id`` (a blank claimed without a restart); None if unknown.

        Routing takes a worker seat's tenant from this record, not from the
        worker's own roster row (``motet.core.distributed.worker_tenancy``).
        """
        tenant = normalize_tenant_id(tenant_id)
        now = time.time()

        def change(record: SeatRecord) -> bool:
            if record.tenant_id == tenant:
                return False
            record.tenant_id = tenant
            if record.state == STATE_RUNNING:
                record.run_started_at = now
                record.wake = WAKE_CLAIM
            return True

        before, record, changed = self._update(seat_id, change)
        if record is None or before is None or not changed:
            return record
        logger.info("seat_registry_tenant_set", seat_id=seat_id, previous=before.tenant_id or None, tenant_id=tenant)
        if before.state == STATE_RUNNING:
            if before.run_started_at:
                emit_stop(self.store, before, STOP_CLAIMED, stopped_at=now)  # the blank's run ends where the tenant's begins
            emit_start(self.store, record, wake=WAKE_CLAIM)
        return record

    def reserve(self, seat_id: str, *, role: str, tenant_id: str, host_id: str, owner: str = "",
                fields: Optional[Dict[str, str]] = None) -> Optional[str]:
        """Before a start: a ``starting`` record and, where the role has vault access, its lease.

        The lease has to exist before the seat does: the host puts it in the
        wake payload and the guest reads its tenant KEK with it while waking,
        before the start call returns. ``record_start`` confirms the record
        and keeps this lease; a failed start is a ``record_discard``. Returns
        the token, or None for a role without vault access. ``fields`` are
        on the record before the seat can present its lease (a bundle
        seat's ``bundle_id``, which the gateway's rules name).
        """
        from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, is_platform_tenant_id

        if is_platform_tenant_id(tenant_id):
            # ``platform`` is the control plane's own namespace (its key, its
            # system commands, its locks): no seat ever runs as it.
            raise ValueError(f"no seat is reserved for tenant {PLATFORM_TENANT_ID!r} (seat {seat_id})")
        def step(raw: Optional[str], previous: Optional[SeatRecord]) -> Optional[Tuple[Optional[SeatRecord]]]:
            record = SeatRecord(
                seat_id=seat_id, role=role, tenant_id=tenant_id, host_id=host_id, owner=owner,
                state=STATE_STARTING, created_at=previous.created_at if previous else time.time(),
                fields=seat_fields(fields, previous),
            )
            return (previous,) if self._put(record, expected=raw, previous=previous) else None

        (previous,) = self._attempts(seat_id, "reservations", step)
        self._drop_lease_key(previous)
        return self.issue_lease(seat_id) if role_has_vault_access(role) else None

    def record_first(self, seat_id: str, *, role: str, tenant_id: str, host_id: str, owner: str = "", service_id: str = "",
                     instance_key: str = "", fields: Optional[Dict[str, str]] = None) -> bool:
        """Before the first start of a seat that keeps a volume: a ``stopped`` record on the host the start goes to.

        A start whose answer is lost (the call timed out, the platform's
        process died) may have run and written the volume. The record is
        how that seat is found again: it names the host, the volume and the
        shelf key the host's upload is asked for under. ``record_start``
        makes it the running seat's. False when a record exists.
        """
        now = time.time()
        record = SeatRecord(seat_id=seat_id, role=role, tenant_id=tenant_id, host_id=host_id, owner=owner, service_id=service_id,
                            instance_key=instance_key, state=STATE_STOPPED, created_at=now, fields=seat_fields(fields))
        return self._put(record, expected=None)

    def set_shelf_key(self, seat_id: str, stored: str) -> bool:
        """Record a seat's wrapped shelf key (a running seat's re-ensure minted it); False for an unknown seat."""
        return self.set_fields(seat_id, {SHELF_KEY_FIELD: stored}) is not None

    def touch(self, seat_id: str) -> int:
        """An idempotent ensure found the seat already running: a new owner link, so a new generation."""
        def change(record: SeatRecord) -> bool:
            record.generation += 1
            return True

        _before, record, _changed = self._update(seat_id, change)
        return record.generation if record is not None else 0

    def superseded(self, seat_id: str, generation: int) -> bool:
        """True when a release issued for ``generation`` arrives after a newer ensure.

        Releases are kicked, not awaited, and queue behind the host's
        hibernate gate; on dev-ec2 one reached the agent after the seat had
        been handed to a new owner and hibernated it under them
        ("Connect call failed" to a seat reported running). 0 means the
        caller does not know its generation: never superseded.
        """
        if not generation:
            return False
        record = self.get(seat_id)
        return record is not None and record.state in _LEASE_STATES and record.generation > int(generation)

    def record_release(
        self, seat_id: str, outcome: str, *, snapshot_id: str = "", fields: Optional[Dict[str, str]] = None, stop: str = "",
        usage: Optional[Mapping[str, int]] = None,
    ) -> List[str]:
        """A seat was released and its record stays: ``hibernated`` (its memory on the shelf) or ``stopped`` (its volume kept).

        Its lease dies and a running seat's run closes. Hibernated, the record
        names the (host, snapshot) it comes back from; stopped, it names no
        snapshot (its volume is ``fields["volume_id"]``, a tenant Valkey's its
        seat id) and ``fields`` adds what the backend keeps it by (a Docker
        container). ``usage`` is what the run used (``usage.run_usage`` of
        the host's answer), carried on its stop entry. Returns the ids of the
        running seats it owned, for the caller to release: the cascade is
        this field, not a rule per role.
        """
        if outcome not in RELEASED_STATES:
            raise ValueError(f"a released record is {' or '.join(RELEASED_STATES)}, not {outcome!r}")
        return self._record_end(seat_id, outcome, snapshot_id=snapshot_id, fields=fields, stop=stop, usage=usage)

    def record_discard(self, seat_id: str, *, stop: str = "", usage: Optional[Mapping[str, int]] = None) -> List[str]:
        """A seat was discarded: its record goes, its lease dies and a running seat's run closes.

        ``stop`` names how the run ended when it was not the seat's own stop
        (``orphaned``: the host no longer runs it). Returns the ids of the
        running seats it owned, for the caller to release.
        """
        return self._record_end(seat_id, "", stop=stop, usage=usage)

    def record_lost(self, record: SeatRecord, *, stop: str = "") -> List[str]:
        """The host no longer runs ``record``'s seat, and nobody released it.

        Its record goes, unless its state is a volume: that is still on the
        host, so the record stays ``stopped`` there and the seat's next start
        finds it (a workspace made for one call has nothing to come back
        for). Returns the running seats it owned, as ``record_discard`` does.
        """
        if keeps_volume(record):
            return self.record_release(record.seat_id, STATE_STOPPED, stop=stop)
        return self.record_discard(record.seat_id, stop=stop)

    def _record_end(
        self, seat_id: str, state: str, *, snapshot_id: str = "", fields: Optional[Dict[str, str]] = None, stop: str = "",
        usage: Optional[Mapping[str, int]] = None,
    ) -> List[str]:
        """``record_release`` (``state`` a released state) or ``record_discard`` (``state`` empty)."""
        def step(raw: Optional[str], before: Optional[SeatRecord]
                 ) -> Optional[Tuple[Optional[SeatRecord], Optional[SeatRecord]]]:
            if before is None or raw is None:
                return (None, None)
            record = replace(before)
            record.lease_hash, record.lease_expires_at, record.lease_hard_expires_at = "", 0.0, 0.0
            if state == STATE_HIBERNATED:
                record.state = STATE_HIBERNATED
                if snapshot_id:
                    if snapshot_id != record.snapshot_id or record.snapshot_host != record.host_id:
                        record.snapshot_pushed = False  # a new version: not in the bucket until the host says so
                    record.snapshot_host, record.snapshot_id = record.host_id, snapshot_id
                record.link = None
                written = self._put(record, expected=raw, previous=before)
            elif state == STATE_STOPPED:
                # No snapshot: the seat wakes from its role's golden with its volume, on the volume's host.
                _set_stopped(record, fields)
                record.link = None
                written = self._put(record, expected=raw, previous=before)
            else:
                written = self.store.cad(_key("rec", seat_id), raw)
            return (before, record) if written else None

        before, record = self._attempts(seat_id, "stops", step)
        if before is None:
            return []
        if before.state == STATE_RUNNING and before.run_started_at:
            ended = {STATE_HIBERNATED: STOP_HIBERNATED, STATE_STOPPED: STOP_STOPPED}.get(state, "")
            emit_stop(self.store, before, stop or ended or STOP_TERMINATED, usage=usage)
        self._drop_lease_key(before)
        owned = [sid for sid in self.store.smembers(_key("owner", seat_id)) if (r := self.get(sid)) and r.state == STATE_RUNNING]
        if state == STATE_HIBERNATED:
            if snapshot_id:
                # The version's durable row (catalog.seat_snapshots); never fails the release.
                from motet.core.distributed.seats.snapshot_record import record_hibernated

                record_hibernated(record)
        elif not state:
            self.store.srem(_key("all"), seat_id)
            self.store.srem(_key("tenant", before.tenant_id or "-"), seat_id)
            self.store.srem(_key("host", before.host_id, "seats"), seat_id)
            if before.owner:
                self.store.srem(_key("owner", before.owner), seat_id)
        logger.info("seat_registry_released" if state else "seat_registry_discarded",
                    seat_id=seat_id, state=state or "discarded", owned=len(owned))
        return owned

    def restore_hibernated(self, record: SeatRecord) -> SeatRecord:
        """Write a hibernated record rebuilt from the snapshot inventory (Valkey lost it); no lease."""
        record.state = STATE_HIBERNATED
        record.lease_hash, record.lease_expires_at, record.lease_hard_expires_at = "", 0.0, 0.0
        if not self._put(record, expected=None):
            # A live write landed since the loss: it is newer than the inventory's copy and wins.
            live = self.get(record.seat_id)
            logger.info("seat_registry_restore_skipped_live", seat_id=record.seat_id,
                        state=getattr(live, "state", None))
            return live if live is not None else record
        logger.info("seat_registry_restored", seat_id=record.seat_id, tenant_id=record.tenant_id,
                    host_id=record.host_id, snapshot_id=record.snapshot_id)
        return record

    def add_missing_fields(self, seat_id: str, fields: Dict[str, str]) -> Optional[SeatRecord]:
        """Add each of ``fields`` the record does not hold yet (a field it holds is kept); None for an unknown seat."""
        def change(record: SeatRecord) -> bool:
            missing = {k: str(v) for k, v in fields.items() if v not in (None, "") and not record.fields.get(k)}
            if not missing:
                return False
            record.fields = {**record.fields, **missing}
            return True

        return self._update(seat_id, change)[1]

    def set_fields(self, seat_id: str, fields: Dict[str, str]) -> Optional[SeatRecord]:
        """Set each of ``fields`` on the record, replacing what it held under that name (an empty value is
        skipped); None for an unknown seat. Nothing is written when the record already holds them."""
        def change(record: SeatRecord) -> bool:
            new = {k: str(v) for k, v in fields.items() if v not in (None, "") and record.fields.get(k) != str(v)}
            if not new:
                return False
            record.fields = {**record.fields, **new}
            return True

        return self._update(seat_id, change)[1]

    def set_link(self, seat_id: str, link: Optional[Dict[str, Any]]) -> Optional[SeatRecord]:
        """Record where the owner reaches a linked seat (the secret is never stored)."""
        def change(record: SeatRecord) -> bool:
            record.link = {k: v for k, v in (link or {}).items() if k != "secret"} or None
            return True

        return self._update(seat_id, change)[1]

    def mark_stopped(self, seat_id: str, expected: str, *, fields: Optional[Dict[str, str]] = None) -> Optional[SeatRecord]:
        """A hibernated record that keeps no memory any more is ``stopped``: its host dropped the memory file ``expected``.

        Only a hibernated record still naming ``expected`` changes; None
        otherwise (it woke, or moved on to another version). Its next wake
        restores its role's golden with the volume. ``fields`` adds what the
        backend keeps the seat by (a Docker container).
        """
        def change(record: SeatRecord) -> bool:
            if record.state != STATE_HIBERNATED or record.snapshot_id != expected:
                return False
            _set_stopped(record, fields)
            return True

        _before, record, changed = self._update(seat_id, change)
        return record if changed else None

    def mark_snapshots_pushed(self, host_id: str, snapshot_ids: Iterable[str]) -> List[str]:
        """The host's shelf says these snapshots are in the bucket: its hibernated records naming them may wake anywhere."""
        pushed = {str(s) for s in snapshot_ids if s}
        marked: List[str] = []
        if not pushed:
            return marked
        def change(record: SeatRecord) -> bool:
            if record.state != STATE_HIBERNATED or record.snapshot_pushed or record.snapshot_id not in pushed:
                return False
            record.snapshot_pushed = True
            return True

        for listed in self.list(host_id=host_id, state=STATE_HIBERNATED):
            if listed.snapshot_pushed or listed.snapshot_id not in pushed:
                continue
            _before, _after, changed = self._update(listed.seat_id, change)
            if changed:
                marked.append(listed.seat_id)
        return marked

    def rehome(self, seat_id: str, host_id: str, *, pushed: Optional[bool] = None,
               fields: Optional[Mapping[str, str]] = None) -> Optional[SeatRecord]:
        """Name another host as where a released seat wakes: its next start goes there and pulls the version or volume.

        Only a released record moves, hibernated or stopped (a running seat is where it runs).
        ``pushed`` records that the version is in the bucket when the caller
        waited for the push; ``fields`` are set in the same write. None for an unknown or running seat.
        """
        def change(record: SeatRecord) -> bool:
            if not is_released(record.state):
                return False
            record.host_id = host_id
            record.snapshot_host = host_id if record.snapshot_id else ""
            if pushed is not None:
                record.snapshot_pushed = bool(pushed)
            record.fields = {**(record.fields or {}), **dict(fields or {})}
            return True

        _before, record, changed = self._update(seat_id, change)
        if record is None or not changed:
            return None
        logger.info("seat_registry_rehomed", seat_id=seat_id, host_id=host_id, snapshot_id=record.snapshot_id, pushed=record.snapshot_pushed)
        return record

    def list(self, *, tenant_id: Optional[str] = None, host_id: Optional[str] = None, role: Optional[str] = None,
             state: Optional[str] = None) -> List[SeatRecord]:
        if tenant_id is not None:
            ids: Iterable[str] = self.store.smembers(_key("tenant", tenant_id or "-"))
        elif host_id is not None:
            ids = self.store.smembers(_key("host", host_id, "seats"))
        else:
            ids = self.store.smembers(_key("all"))
        records = [r for r in (self.get(sid) for sid in ids) if r is not None]
        return [
            r for r in records
            if (host_id is None or r.host_id == host_id) and (role is None or r.role == role) and (state is None or r.state == state)
        ]

    def owned_by(self, owner_seat_id: str) -> List[SeatRecord]:
        return [r for r in (self.get(sid) for sid in self.store.smembers(_key("owner", owner_seat_id))) if r is not None]

    # --- host observation (ADR-0154 §10): what the host's /shelf said, cached by the reconcile ---

    # The lifecycle worker observes every host every few seconds
    # (MOTET_SEAT_OBSERVE_SECONDS); older than this is "unknown", never "missing".
    OBSERVATION_FRESH_SECONDS = 30.0

    def record_observation(self, host_id: str, observation: Dict[str, Any]) -> Dict[str, Any]:
        """Store a host's shelf summary (running seat ids, admission, ...) for the surfaces to read.

        The warm snapshot list is for the reconcile's inventory sync only: not cached.
        """
        data = {k: v for k, v in observation.items() if k != "warm_snapshots"}
        data.setdefault("observed_at", time.time())
        data["host_id"] = host_id
        self.store.set(_key("host", host_id, "observation"), json.dumps(data, default=str))
        return data

    def host_observation(self, host_id: str) -> Optional[Dict[str, Any]]:
        raw = self.store.get(_key("host", host_id, "observation"))
        try:
            return json.loads(raw) if raw else None
        except (TypeError, ValueError):
            return None

    def observed_state(self, record: SeatRecord, observation: Optional[Dict[str, Any]] = None, *, now: Optional[float] = None) -> str:
        """``running`` / ``missing`` / ``unknown`` for a seat the registry says is up; its state (``hibernated``, ``stopped``) for a released one."""
        if is_released(record.state):
            return record.state
        if observation is None:
            observation = self.host_observation(record.host_id)
        if not observation or observation.get("host_id") != record.host_id:
            return "unknown"
        observed_at = float(observation.get("observed_at") or 0.0)
        if (time.time() if now is None else now) - observed_at > self.OBSERVATION_FRESH_SECONDS:
            return "unknown"
        return STATE_RUNNING if record.seat_id in set(observation.get("running_seat_ids") or []) else "missing"

    # --- idle marker (ADR-0154 idle policy): when the sweep first saw a tenant quiet ---

    def idle_since(self, tenant_id: str) -> Optional[float]:
        raw = self.store.get(_key("idle_since", tenant_id))
        try:
            return float(raw) if raw else None
        except (TypeError, ValueError):
            return None

    def mark_idle(self, tenant_id: str, now: float) -> float:
        """Record ``now`` as the start of the quiet period unless one is already running; return the start."""
        since = self.idle_since(tenant_id)
        if since is not None and since <= now:
            return since
        self.store.set(_key("idle_since", tenant_id), repr(float(now)))
        return float(now)

    def clear_idle(self, tenant_id: str) -> None:
        self.store.delete(_key("idle_since", tenant_id))

    # --- the roll: since when a seat a deploy replaces has been waiting for its commands ---

    #: How long a wait's start is kept: past any wait, so a pass always finds the one it is in.
    ROLL_WAIT_TTL_SECONDS = 3600

    @staticmethod
    def _roll_wait_key(record: SeatRecord) -> str:
        """Of the seat's current run: a bundle seat started again under the same id begins a wait of its own."""
        return _key("roll_wait", record.seat_id, repr(float(record.run_started_at)))

    def begin_roll_wait(self, record: SeatRecord, now: float) -> float:
        """The start of the roll's wait for ``record``'s commands: ``now`` unless the wait already runs."""
        key = self._roll_wait_key(record)
        if self.store.cas(key, None, repr(float(now)), self.ROLL_WAIT_TTL_SECONDS):
            return float(now)
        return self.roll_waits([record]).get(record.seat_id, float(now))

    def roll_waits(self, records: Iterable[SeatRecord]) -> Dict[str, float]:
        """Those of ``records`` the roll is waiting for, each with when its wait began (one read)."""
        asked = list(records)
        return {record.seat_id: float(since)
                for record, since in zip(asked, self.store.mget([self._roll_wait_key(r) for r in asked])) if since}

    # --- holds: work no roster counts that keeps a tenant's seats up (a publish's listing in a seat) ---

    def hold_tenant(self, tenant_id: str, holder: str, ttl_seconds: int) -> None:
        """Keep ``tenant_id`` from the idle release while ``holder`` works; the hold lapses after ``ttl_seconds``."""
        self.store.set(_key("hold", tenant_id, holder), repr(time.time()), ttl_seconds=max(1, int(ttl_seconds)))
        self.store.sadd(_key("holds", tenant_id), holder)

    def release_hold(self, tenant_id: str, holder: str) -> None:
        self.store.delete(_key("hold", tenant_id, holder))
        self.store.srem(_key("holds", tenant_id), holder)

    def holds(self, tenant_id: str) -> List[str]:
        """The tenant's live holders; a lapsed one is dropped from the set."""
        live: List[str] = []
        for holder in sorted(self.store.smembers(_key("holds", tenant_id))):
            if self.store.get(_key("hold", tenant_id, holder)) is None:
                self.store.srem(_key("holds", tenant_id), holder)
            else:
                live.append(holder)
        return live

    # --- keep-awake: a workspace its person keeps running while the rest of its tenant is released ---

    def keep_awake(self, seat_id: str, until: float, *, now: Optional[float] = None, by: str = "",
                   conversation_id: str = "", choice: str = "", project_id: str = "") -> None:
        """Mark the workspace ``seat_id`` kept awake until ``until`` (epoch seconds) by the principal ``by``, with
        its conversation, its project and its choice.

        The mark is the platform's copy of a person's keep-awake
        (``seats.keep_awake``, whose record is in the tenant's Valkey): the
        idle pass reads it without waking that Valkey. It is in force until
        ``until``; it is kept ``KEEP_AWAKE_LAPSED_KEEP_S`` past that, lapsed,
        so the pass sees one reach its end and ends it with its reason
        (``keep_awake_marks``). It also keeps who started it and when
        (``by``, ``approved_at``) and the conversation's project, which the
        platform's renewal holds a hold to. ``by`` is also kept beside it
        until ``until`` (``keep_awake_by``), and the seat joins the set of
        kept-awake seats the renewal walks (``kept_awake_seats``); none of
        them is anything a seat writes.
        """
        at = time.time() if now is None else float(now)
        left = float(until) - at
        if left <= 0:
            self.end_keep_awake(seat_id)
            return
        ttl = max(1, int(left + 0.999))
        value = json.dumps({"until": float(until), "conversation_id": conversation_id, "choice": choice, "by": by,
                            "project_id": project_id, "approved_at": at})
        self.store.set(_key("keep_awake", seat_id), value, ttl_seconds=ttl + KEEP_AWAKE_LAPSED_KEEP_S)
        if by:
            self.store.set(_key("keep_awake_by", seat_id), str(by), ttl_seconds=ttl)
        else:
            self.store.delete(_key("keep_awake_by", seat_id))
        self.store.delete(_key("keep_awake_tried", seat_id))
        self.store.sadd(_key("keep_awake_seats"), seat_id)

    def end_keep_awake(self, seat_id: str) -> None:
        self.store.delete(_key("keep_awake", seat_id))
        self.store.delete(_key("keep_awake_by", seat_id))
        self.store.delete(_key("keep_awake_renew", seat_id))
        self.store.delete(_key("keep_awake_tried", seat_id))
        self.store.srem(_key("keep_awake_seats"), seat_id)

    def kept_awake_by(self, seat_id: str) -> str:
        """The principal whose keep-awake of ``seat_id`` is in force (as the API recorded it at its start); "" for
        none."""
        raw = self.store.get(_key("keep_awake_by", seat_id))
        return str(raw) if raw else ""

    def kept_awake_seats(self, *, now: Optional[float] = None) -> Dict[str, float]:
        """Every workspace seat kept awake now, to the time its mark lapses; lapsed ones leave the set."""
        ids = sorted(self.store.smembers(_key("keep_awake_seats")))
        live = self.kept_awake_until(ids, now=now)
        for seat_id in ids:
            if seat_id not in live:
                self.store.srem(_key("keep_awake_seats"), seat_id)
                self.store.delete(_key("keep_awake_renew", seat_id))
                self.store.delete(_key("keep_awake_tried", seat_id))
        return live

    def keep_awake_tried(self, seat_id: str, *, at: float, hold_id: str, sent_expires_at: float, until: float,
                         fails: int = 0) -> None:
        """The platform's renewal looked at ``seat_id`` at ``at`` (a wake, a read or a push): its last try, the hold
        it was for, after a push the seat took the expiry it sent (0 otherwise), and how many tries in a row did not
        renew. Kept until the mark lapses."""
        left = float(until) - float(at)
        if left <= 0:
            self.store.delete(_key("keep_awake_tried", seat_id))
            return
        value = json.dumps({"at": float(at), "hold_id": str(hold_id), "sent_expires_at": float(sent_expires_at),
                            "fails": int(fails)})
        self.store.set(_key("keep_awake_tried", seat_id), value, ttl_seconds=max(1, int(left + 0.999)))

    def keep_awake_last_tried(self, seat_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """Each of ``seat_ids``' last renewal try (``keep_awake_tried``), for those with one."""
        ids = list(seat_ids)
        if not ids:
            return {}
        found: Dict[str, Dict[str, Any]] = {}
        for seat_id, raw in zip(ids, self.store.mget([_key("keep_awake_tried", sid) for sid in ids])):
            try:
                value = json.loads(raw) if raw is not None else None
                if isinstance(value, dict):
                    found[seat_id] = {"at": float(value.get("at") or 0), "hold_id": str(value.get("hold_id") or ""),
                                      "sent_expires_at": float(value.get("sent_expires_at") or 0),
                                      "fails": int(value.get("fails") or 0)}
            except (TypeError, ValueError):
                continue
        return found

    def keep_awake_renewal(self, seat_id: str, due_at: float, *, until: float, now: Optional[float] = None) -> None:
        """When the platform's renewal next looks at the kept-awake ``seat_id`` (epoch seconds), kept until its
        mark lapses at ``until``: a time only, never what the hold is or reads."""
        left = float(until) - (time.time() if now is None else float(now))
        if left <= 0:
            self.store.delete(_key("keep_awake_renew", seat_id))
            return
        self.store.set(_key("keep_awake_renew", seat_id), repr(float(due_at)), ttl_seconds=max(1, int(left + 0.999)))

    def keep_awake_renewals(self, seat_ids: Iterable[str]) -> Dict[str, float]:
        """Each of ``seat_ids`` the renewal has a next time for (``keep_awake_renewal``)."""
        ids = list(seat_ids)
        if not ids:
            return {}
        found: Dict[str, float] = {}
        for seat_id, raw in zip(ids, self.store.mget([_key("keep_awake_renew", sid) for sid in ids])):
            try:
                if raw is not None:
                    found[seat_id] = float(raw)
            except (TypeError, ValueError):
                continue
        return found

    def keep_awake_marks(self, seat_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """Each of ``seat_ids`` that has a keep-awake mark, in force or lapsed: ``until``, ``conversation_id`` and
        ``choice`` (empty for a mark that does not name them)."""
        ids = list(seat_ids)
        if not ids:
            return {}
        found: Dict[str, Dict[str, Any]] = {}
        for seat_id, raw in zip(ids, self.store.mget([_key("keep_awake", sid) for sid in ids])):
            mark = _keep_awake_mark(raw)
            if mark is not None:
                found[seat_id] = mark
        return found

    def kept_awake_until(self, seat_ids: Iterable[str], *, now: Optional[float] = None) -> Dict[str, float]:
        """Each of ``seat_ids`` whose keep-awake mark is in force at ``now``, to the time it ends."""
        at = time.time() if now is None else float(now)
        return {seat_id: mark["until"] for seat_id, mark in self.keep_awake_marks(seat_ids).items()
                if mark["until"] > at}

    def note_keep_awake_ended(self, seat_id: str, note: Dict[str, Any], *, ttl_seconds: int) -> None:
        """Keep how the workspace's last keep-awake ended (``seats.keep_awake.Ending``), for its chat to show."""
        self.store.set(_key("keep_awake_ended", seat_id), json.dumps(note), ttl_seconds=max(1, int(ttl_seconds)))

    def keep_awake_endings(self, seat_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """How each of ``seat_ids``' last keep-awake ended, for those with one kept."""
        ids = list(seat_ids)
        if not ids:
            return {}
        found: Dict[str, Dict[str, Any]] = {}
        for seat_id, raw in zip(ids, self.store.mget([_key("keep_awake_ended", sid) for sid in ids])):
            try:
                note = json.loads(raw) if raw is not None else None
            except (TypeError, ValueError):
                continue
            if isinstance(note, dict):
                found[seat_id] = note
        return found

    def forget_keep_awake_ended(self, seat_id: str) -> None:
        self.store.delete(_key("keep_awake_ended", seat_id))

    # --- leases ---

    def issue_lease(self, seat_id: str) -> str:
        """A fresh opaque token for a running seat whose role may hold a lease (``role_gets_lease``); any earlier one dies.

        ``reserve`` issues one only to a role with vault access; a stream-link seat's is asked for here."""
        current = self.get(seat_id)
        if current is None or current.state not in _LEASE_STATES:
            raise SeatRegistryError(f"no running seat {seat_id!r} to lease")
        if not role_gets_lease(current.role):
            raise SeatRegistryError(f"role {current.role!r} has no vault access; seat {seat_id!r} gets no lease")
        token = f"{LEASE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        token_hash = lease_hash(token)
        now = time.time()
        # The lookup key first: a token whose record never took the hash verifies as nothing and expires.
        self.store.set(_key("lease", token_hash), seat_id, ttl_seconds=lease_hard_ttl_seconds())

        def change(record: SeatRecord) -> bool:
            if record.state not in _LEASE_STATES:
                raise SeatRegistryError(f"no running seat {seat_id!r} to lease")
            record.lease_hash = token_hash
            record.lease_expires_at = now + lease_idle_ttl_seconds()
            record.lease_hard_expires_at = now + lease_hard_ttl_seconds()
            return True

        before, record, _changed = self._update(seat_id, change)
        if record is None or before is None:
            self.store.delete(_key("lease", token_hash))
            raise SeatRegistryError(f"no running seat {seat_id!r} to lease")
        if before.lease_hash and before.lease_hash != token_hash:
            self.store.delete(_key("lease", before.lease_hash))
        logger.info("seat_lease_issued", seat_id=seat_id, role=record.role, tenant_id=record.tenant_id)
        return token

    def verify_lease(self, token: str) -> Optional[SeatLeaseSession]:
        """The bearer's seat, when the token is a live lease of a running seat. Extends the sliding expiry."""
        if not token or not token.startswith(LEASE_TOKEN_PREFIX):
            return None
        token_hash = lease_hash(token)
        seat_id = self.store.get(_key("lease", token_hash))
        if not seat_id:
            return None
        now = time.time()
        idle = lease_idle_ttl_seconds()

        def live(record: Optional[SeatRecord]) -> bool:
            return (
                record is not None
                and record.state in _LEASE_STATES
                and secrets.compare_digest(record.lease_hash or "", token_hash)
                and now < record.lease_expires_at
                and now < record.lease_hard_expires_at
            )

        _raw, record = self._load(seat_id)
        if not live(record):
            return None
        assert record is not None
        # Slide only once half the window is gone: a busy seat does not write on every read. The slide
        # changes the lease's expiry alone, in one script, so a check that races a stop, a claim or
        # another slide never writes anything else of the record over it.
        if record.lease_expires_at - now < idle / 2:
            if not self.store.extend_lease(_key("rec", seat_id), token_hash, now, now + idle):
                return None
            record = replace(record, lease_expires_at=min(now + idle, record.lease_hard_expires_at))
        fields = record.fields or {}
        return SeatLeaseSession(seat_id=record.seat_id, role=record.role, tenant_id=record.tenant_id, host_id=record.host_id,
                                bundle_id=str(fields.get("bundle_id") or ""), namespace=str(fields.get("namespace") or ""))

    def lease_renewal_due(self, tenant_id: str, *, now: Optional[float] = None) -> Dict[str, List[str]]:
        """A tenant's running seats whose lease cannot carry them much longer.

        ``dead``: the lease lapsed or passed its hard cap while the seat runs;
        every vault read the seat makes is refused, so it must be cycled now.
        ``expiring``: the hard cap is within ``lease_renew_margin_seconds``.
        A lease is renewed only by a fresh start, which mints a new one.
        """
        moment = time.time() if now is None else float(now)
        margin = lease_renew_margin_seconds()
        due: Dict[str, List[str]] = {"dead": [], "expiring": []}
        for record in self.list(tenant_id=tenant_id, state=STATE_RUNNING):
            if not record.lease_hash:
                continue
            if moment >= record.lease_expires_at or moment >= record.lease_hard_expires_at:
                due["dead"].append(record.seat_id)
            elif record.lease_hard_expires_at - moment <= margin:
                due["expiring"].append(record.seat_id)
        due["dead"].sort()
        due["expiring"].sort()
        return due

    def _extend_observed_leases(self, observed: set, running: List[SeatRecord], now: float) -> List[str]:
        """Slide the idle expiry of every live lease whose seat the host reports running.

        The idle window is for a lease whose seat is gone without a revoke;
        a seat the host runs is not that, used or not. A lease that already
        lapsed stays dead (the idle sweep cycles its seat); the hard cap holds.
        """
        idle = lease_idle_ttl_seconds()
        extended: List[str] = []
        for seen in running:
            if seen.seat_id not in observed or not seen.lease_hash:
                continue

            def change(record: SeatRecord, seen: SeatRecord = seen) -> bool:
                # Fresh: a stop may have landed since the list.
                if record.state != STATE_RUNNING or record.lease_hash != seen.lease_hash:
                    return False
                if now >= record.lease_expires_at or now >= record.lease_hard_expires_at:
                    return False
                if record.lease_expires_at - now >= idle / 2:
                    return False
                record.lease_expires_at = min(now + idle, record.lease_hard_expires_at)
                return True

            try:
                _before, _after, changed = self._update(seen.seat_id, change)
            except SeatRegistryConflict as exc:
                logger.warning("seat_lease_extend_conflict", seat_id=seen.seat_id, error=str(exc))
                continue
            if changed:
                extended.append(seen.seat_id)
        return sorted(extended)

    def _revoke_lease(self, seat_id: str) -> None:
        """End a record's lease: the hash and expiries cleared under compare-and-swap, then its lookup key."""
        def change(record: SeatRecord) -> bool:
            if not record.lease_hash:
                return False
            record.lease_hash, record.lease_expires_at, record.lease_hard_expires_at = "", 0.0, 0.0
            return True

        before, _after, changed = self._update(seat_id, change)
        if changed:
            self._drop_lease_key(before)

    # --- intent vs observation ---

    # A record newer than this may simply be ahead of the host's report.
    RECONCILE_GRACE_SECONDS = 120.0

    def _fresh_observations(self, now: Optional[float]) -> List[Tuple[Any, Dict[str, Any]]]:
        """``(host, observation)`` for each host not lost whose observation is fresh."""
        moment = time.time() if now is None else now
        fresh = []
        for host in self.list_hosts():
            if host.state == HOST_STATE_LOST:
                continue
            observation = self.host_observation(host.host_id)
            if observation and moment - float(observation.get("observed_at") or 0.0) <= self.OBSERVATION_FRESH_SECONDS:
                fresh.append((host, observation))
        return fresh

    def observed_roll_hosts(self, *, now: Optional[float] = None) -> Optional[Dict[str, Dict[str, Any]]]:
        """Hosts that report running seats on a build older than their own: those ids, and why the roll waits; None when no host has a fresh observation.

        A host re-baked by a deploy keeps the seats that were up through it
        (the agent adopts them); the roll replaces them
        (``motet.core.distributed.seats.roll``) once the host's goldens are
        cut from its new disks. ``waiting`` says why it may not yet: the
        host lists goldens not recut (a re-bake under way), or does not say.
        Empty when it may. A lost host is not counted.
        """
        fresh = self._fresh_observations(now)
        if not fresh:
            return None
        hosts: Dict[str, Dict[str, Any]] = {}
        for host, observation in fresh:
            ids = sorted(str(sid) for sid in observation.get("stale_seat_ids") or [] if sid)
            if not ids:
                continue
            goldens = observation.get("stale_goldens")
            waiting = ("the host does not report its goldens" if goldens is None
                       else f"goldens not recut yet: {', '.join(goldens)}" if goldens else "")
            hosts[host.host_id] = {"stale_seat_ids": ids, "waiting": waiting}
        return hosts

    def observed_running_ids(self, *, now: Optional[float] = None) -> Optional[set]:
        """Seat ids every host reported running, from fresh observations; None when no host has a fresh one.

        For routing: a roster row of a minted seat that no fresh observation
        lists is a ghost. Unknown stays unknown, never "nothing runs". A lost
        host's last observation is not counted: what it ran was retired. A
        seat whose record changed after its host's observation (started or
        reserved since) is not in it yet, and counts as running until the next.
        """
        fresh = self._fresh_observations(now)
        if not fresh:
            return None
        ids: set = set()
        for host, observation in fresh:
            observed_at = float(observation.get("observed_at") or 0.0)
            ids.update(str(sid) for sid in observation.get("running_seat_ids") or [])
            ids.update(
                r.seat_id for r in self.list(host_id=host.host_id)
                if r.state in (STATE_STARTING, STATE_RUNNING) and r.updated_at > observed_at
            )
        return ids

    def reconcile(
        self, host_id: str, running_seat_ids: Iterable[str], *, revoke_leases: bool = True, act: bool = False,
        snapshot_ids: Optional[Iterable[str]] = None, pushed_snapshot_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, List[str]]:
        """Compare this registry with what a host reports running.

        Reports drift. With ``act`` it also retires running records the host
        does not run and names the seats a retired record owned that the
        host still runs (``orphans``: the caller terminates those). Without
        it the one thing it acts on
        is leases: a seat the host runs has its live lease's idle expiry
        slid (``leases_extended``), and a seat the host does not run (an
        agent restart kills every seat without telling the control plane)
        must not keep a live one. Nobody holds that token, but nothing
        should be able to use it either.
        """
        observed = set(running_seat_ids)
        running = self.list(host_id=host_id, state=STATE_RUNNING)
        intended = {r.seat_id for r in running}
        report = {
            "missing_on_host": sorted(intended - observed),  # the registry says running; the host does not
            "unknown_to_registry": sorted(observed - intended),  # the host runs it; no record says why
            "leases_revoked": [],
        }
        if pushed_snapshot_ids is not None:
            marked = self.mark_snapshots_pushed(host_id, pushed_snapshot_ids)
            if marked:
                report["snapshots_pushed"] = sorted(marked)
        extended: List[str] = []
        if revoke_leases:
            now = time.time()
            extended = self._extend_observed_leases(observed, running, now)
            for record in running:
                if (
                    record.seat_id in observed
                    or not record.lease_hash
                    or now - record.updated_at < self.RECONCILE_GRACE_SECONDS
                ):
                    continue
                self._revoke_lease(record.seat_id)
                report["leases_revoked"].append(record.seat_id)
            report["leases_revoked"].sort()
        if act:
            # The registry owns intent (ADR-0154 §4): a running record the
            # host does not run, past the grace, is retired (``record_lost``;
            # its owned seats come back for the caller to release). A
            # hibernated record is not intent to run and is left alone.
            now = time.time()
            retired: List[str] = []
            orphans: set = set()
            for record in running:
                if record.seat_id in observed or now - record.updated_at < self.RECONCILE_GRACE_SECONDS:
                    continue
                orphans.update(sid for sid in self.record_lost(record, stop=STOP_ORPHANED) if sid in observed)
                retired.append(record.seat_id)
            report["retired"] = sorted(retired)
            report["orphans"] = sorted(orphans)
            # A reservation whose start timed out on the control-plane side:
            # the host settles it. Running there, the record becomes the seat's;
            # not running past the grace, the reservation and its lease go.
            promoted: List[str] = []
            abandoned: List[str] = []
            for record in self.list(host_id=host_id, state=STATE_STARTING):
                if now - record.updated_at < self.RECONCILE_GRACE_SECONDS:
                    continue
                if record.seat_id in observed:
                    def promote(current: SeatRecord) -> bool:
                        if current.state != STATE_STARTING:
                            return False
                        current.state = STATE_RUNNING
                        current.run_started_at = now
                        return True

                    _before, started, changed = self._update(record.seat_id, promote)
                    if not changed or started is None:
                        continue
                    emit_start(self.store, started)
                    promoted.append(record.seat_id)
                else:
                    self.record_lost(record)
                    abandoned.append(record.seat_id)
            if promoted:
                report["starting_promoted"] = sorted(promoted)
            if abandoned:
                report["starting_abandoned"] = sorted(abandoned)
            # A hibernated record is a promise to come back from a snapshot;
            # the host keeps one version per alias, so every release leaves
            # the previous record naming a snapshot that is gone. When the
            # observation lists the shelf, those records go (grace applies).
            # A record whose version is in the bucket may name a host that
            # has not pulled it yet (a move, a host that lost its shelf): it
            # stays while it is the newest of its alias, since the bucket
            # keeps that one and drops the rest as the host does. A role
            # whose state is its volume (a workspace) is not judged by its
            # snapshot: its record names the golden it last started from,
            # a deploy's recut removes that golden, and the wake restores
            # the current one with the volume. Retiring it here would orphan
            # the volume: a reset, the conversation's delete and the retire
            # TTL all find a workspace by its record.
            if snapshot_ids is not None:
                on_shelf = {str(sid) for sid in snapshot_ids}
                hibernated = self.list(host_id=host_id, state=STATE_HIBERNATED)
                newest: Dict[tuple, str] = {}
                for record in self.list(state=STATE_HIBERNATED):
                    key = _alias_key(record)
                    if key not in newest or _version_order(record) > _version_order(self.get(newest[key]) or record):
                        newest[key] = record.seat_id
                gone: List[str] = []
                for record in hibernated:
                    if not record.snapshot_id or record.snapshot_id in on_shelf:
                        continue
                    if _volume_state(record):
                        continue
                    if record.snapshot_pushed and newest.get(_alias_key(record)) == record.seat_id:
                        continue
                    if now - record.updated_at < self.RECONCILE_GRACE_SECONDS:
                        continue
                    self.record_discard(record.seat_id)
                    gone.append(record.seat_id)
                report["hibernated_retired"] = sorted(gone)
        if any(report.values()):
            logger.warning("seat_registry_drift", host_id=host_id, **report)
        if extended:
            report["leases_extended"] = extended  # upkeep, not drift
        return report

    def retire_hibernated_without_copy(
        self, shelves: Mapping[str, Iterable[str]], bucket: Iterable[str], *, now: Optional[float] = None,
    ) -> List[str]:
        """Retire the hibernated records whose version is on no answering host's shelf and not in the bucket.

        ``reconcile`` keeps a record whose version was pushed while it is the
        newest of its alias, because a host that lacks it pulls it from the
        bucket. A host that drops a version (it collected one cut from an
        older build) drops the bucket's copy too, and then nothing can
        restore it: the record goes, so the seat reads as gone and its next
        start is an ordinary one from the golden. ``shelves`` is
        {host_id: the snapshot ids on its shelf} for the hosts that answered
        this pass and ``bucket`` the version ids the bucket lists. A record
        whose host did not answer, one inside the grace, and a role whose
        state is its volume are left alone. The seat ids retired.
        """
        now = time.time() if now is None else now
        on_shelf = {host_id: {str(s) for s in ids} for host_id, ids in shelves.items()}
        held = set().union(*on_shelf.values()) | {str(s) for s in bucket}
        retired: List[str] = []
        for record in self.list(state=STATE_HIBERNATED):
            if not record.snapshot_id or record.snapshot_id in held or _volume_state(record):
                continue
            if record.home_host not in on_shelf:
                continue
            if now - record.updated_at < self.RECONCILE_GRACE_SECONDS:
                continue
            self.record_discard(record.seat_id)
            retired.append(record.seat_id)
        if retired:
            logger.warning("seat_registry_hibernated_without_copy_retired", seats=sorted(retired))
        return sorted(retired)


def _volume_state(record: SeatRecord) -> bool:
    """The record's role keeps its state in a volume, not a snapshot (``SeatRoleSpec.volume_state``)."""
    try:
        return role_spec(record.role).volume_state
    except ValueError:
        return False


def _alias_key(record: SeatRecord) -> tuple:
    """What the host's shelf alias is made of: records with one key share one version slot."""
    return (record.role, record.tenant_id, record.service_id, record.instance_key, record.fields.get("volume_id", ""))


def _version_order(record: SeatRecord) -> tuple:
    """Newest-first order of a record's version: the id's stamp, then when it was recorded."""
    return (snapshot_version_stamp(record.snapshot_id), record.updated_at)


_registry: Optional[SeatRegistry] = None


def get_seat_registry() -> SeatRegistry:
    global _registry
    if _registry is None:
        _registry = SeatRegistry()
    return _registry


def set_seat_registry(registry: Optional[SeatRegistry]) -> None:
    """Tests and tools: install (or clear) the process-wide registry."""
    global _registry
    _registry = registry


__all__ = [
    "DEFAULT_HOST_ID",
    "MemorySeatStore",
    "RedisSeatStore",
    "RELEASED_STATES",
    "STATE_HIBERNATED",
    "STATE_RUNNING",
    "STATE_STARTING",
    "STATE_STOPPED",
    "SeatHost",
    "SeatLeaseSession",
    "SeatRecord",
    "SeatRegistry",
    "SeatRegistryError",
    "get_seat_registry",
    "is_released",
    "lease_hash",
    "role_gets_lease",
    "role_has_vault_access",
    "set_seat_registry",
]


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    global _registry
    registry, _registry = _registry, None
    return registry is not None


register_snapshot_unsafe("seat_registry", _drop_for_snapshot)
