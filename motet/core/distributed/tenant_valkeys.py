"""
Motet - Tenant Valkeys: where each tenant's own Valkey runs, and its password

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Every tenant has a Valkey of its own: one ``valkey`` seat with its AOF
    on a volume (the test stack alone points every tenant at one shared
    instance, ``MOTET_TENANT_VALKEY_TEST_INSTANCE``). This module is the
    platform's map of them and their passwords.

    The map is one platform key per tenant, ``motet:tenant:valkey:{T}``,
    holding only what the seat record does not: the size class the tenant
    needs (a record can be retired; the class must outlive it) and the
    password sealed under the stack's tenant Valkey key (``MOTET_TENANT_VALKEY_SEAL_KEY``, held by every
    process that reaches tenants' keys, the relays and scheduler included;
    not the vault's master key, which they never hold). The password's record is a platform-private
    vault row, ``platform:valkey:tenant:{T}``, minted at provisioning: one
    per tenant Valkey, never shared, never handed to a seat. Where the
    Valkey serves is its seat's record (``valkey_seat_id(T)``, a stable id):
    its host, the address its host's gateway reaches it at
    (``service_host``/``service_port``) and that gateway's own address
    (``gateway_*``: where the platform's processes reach the Valkey, on
    every host, logged in as ``fleet:<T>`` with its password). ``read_entry``
    reads the entry and the record in one ``MGET``.
    ``provision_tenant_valkey`` mints the password, starts or wakes the
    seat and writes the map entry; ``tenant_valkey_url`` is what a fleet
    process connects with.

Dependencies:
    - motet.core.distributed.redis_manager: the platform Valkey client (the map)
    - motet.core.security.vault_service: the password's vault row (in-process, where the master key is)
    - motet.core.distributed.seats.tenant: ``ensure_tenant_valkey_seat``
    - motet.core.distributed.seats.registry: the seat's record (host, service and gateway addresses)
    - motet.core.data_migrations.at_wake: the catch-up of a woken tenant's pending migrations

Usage:
    from motet.core.distributed.tenant_valkeys import provision_tenant_valkey, tenant_valkey_url

    entry = provision_tenant_valkey("acme")
    url = tenant_valkey_url("acme")   # redis://fleet%3Aacme:<password>@10.99.0.2:6390/0, or "" when unmapped

Notes:
    - ``provision_missing`` (the first step of the platform's catalog pass,
      ``imf.catalog.project``, every 15 s) maps a Valkey for each tenant the
      tenant record knows and the map does not name, and starts one again
      at its mapped class for a tenant whose Valkey seat has no record.
    - ``restart_lost_here`` (the platform worker's boot, before the
      operator's domain is ensured, and the operator's MCP publish for its
      tenants) starts again each mapped tenant's Valkey whose record says
      ``running`` while its seat backend runs no such seat, or that has no
      record: a stack brought down and up again keeps its volumes and its
      records, not its seat containers.
    - The fleet address is the host's gateway when its seats use one (the
      gateway checks the password against its hand-off and reaches only
      that tenant's Valkey), else ``local`` with no user (a stack whose
      platform reaches the slot network directly).
    - ``check_tenant_valkeys`` (the platform job ``imf.tenant_valkeys.check``,
      every five minutes) reads each Valkey's memory against ``maxmemory`` and
      its AOF against its volume; past ``STEP_UP_SOON`` (80%) it steps the
      Valkey up a class at its tenant's next idle moment, past
      ``STEP_UP_NOW`` (95%) at once (``step_up``: put to sleep, then started cold
      on the next class's golden with its volume grown), and a full largest
      class is an alarm (``tenant_valkey_full``).
    - ``check_tenant_valkeys_answer`` (the platform job
      ``imf.tenant_valkeys.answer``, every ``ANSWER_INTERVAL_S``) sends each
      Valkey whose record says it runs one ``PING``. One that does not
      answer on two passes in a row raises the
      ``tenant_valkey_not_answering`` alarm and is restarted on its volume
      (``restart_not_answering``), at most ``RESTARTS_PER_PASS`` a pass.
    - An entry that is there but cannot be read (or carries no password)
      raises ``TenantValkeyMapUnreadable``, and one whose seat has no record
      ``TenantValkeyNotRecorded``: the tenant is mapped, so its keys are
      refused rather than sent anywhere else.
    - ``tenant_valkey_url`` runs inside a routing client's call, on any
      thread or loop: it reads the entry with a direct client of its own
      (no portal) and opens the sealed password locally, so a lookup never
      waits on the vault. It caches each tenant's URL for
      ``URL_CACHE_SECONDS`` (5 s); a step-up or a wake on another host
      rewrites the seat's record, which the next lookup after the cache
      window reads.
    - Every start (a wake by any path, on every seat backend) runs the
      tenant's pending ``at_wake`` stored-data migrations after its fence and
      before it returns (``data_migrations.at_wake``); the fence's reads
      carry the tenant's migration stamp and the stack's generation, so a
      tenant with nothing pending costs no extra read. When they fail the
      Valkey is put to sleep again (its gateway holds the tenant's clients) and
      the start raises ``TenantWakeMigrationFailed``.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, Optional, Tuple
from urllib.parse import quote

import structlog

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id, product_key


logger = structlog.get_logger(__name__)

# The gateway's login for a platform process reaching one tenant's Valkey (``valkey_gateway.auth.FLEET_PREFIX``).
FLEET_USER_PREFIX = "fleet:"
# The same login for the platform's sweeps: it never wakes a sleeping Valkey (``tenant_valkey_sleep.sweeping``).
FLEET_NOWAKE_USER_PREFIX = "fleet-nowake:"
PASSWORD_CREDENTIAL_PREFIX = "platform:valkey:tenant:"
URL_CACHE_SECONDS = 5.0
# A tenant Valkey steps up a class at its tenant's next idle moment past
# STEP_UP_SOON of its room, and at once past STEP_UP_NOW (``check_tenant_valkeys``).
STEP_UP_SOON = 0.80
STEP_UP_NOW = 0.95
# The answer check (``check_tenant_valkeys_answer``): how often it asks every running Valkey, how long it waits for
# one, and how many silent ones a pass restarts.
ANSWER_INTERVAL_S = 30.0
ANSWER_TIMEOUT_S = 2.0
RESTARTS_PER_PASS = 3
# A silent Valkey's restart gives its guest this long to quiesce before its host stops it with the volume kept.
SILENT_QUIESCE_WAIT_S = 15.0


def map_key(tenant_id: str) -> str:
    return product_key(f"tenant:valkey:{normalize_tenant_id(tenant_id)}")


def password_credential_id(tenant_id: str) -> str:
    return f"{PASSWORD_CREDENTIAL_PREFIX}{normalize_tenant_id(tenant_id)}"


class TenantValkeyMapUnreadable(RuntimeError):
    """A tenant's map entry is there but cannot be read: its keys go nowhere rather than to another Valkey."""


class TenantValkeyNotRecorded(TenantValkeyMapUnreadable):
    """A tenant is mapped but its Valkey seat has no record: where it serves is unknown, so its keys go nowhere."""


# What the map entry holds: what the seat record does not (the password) or may lose (the class the tenant needs).
ENTRY_FIELDS = ("size_class", "password_sealed")


@dataclass(frozen=True)
class TenantValkey:
    """One tenant's Valkey: its map entry (class and sealed password) and where its seat's record says it serves."""

    tenant_id: str
    seat_id: str
    size_class: str
    # The password, sealed for this tenant under MOTET_TENANT_VALKEY_SEAL_KEY (``VaultEncryption``).
    password_sealed: str
    # From the seat record; empty when the seat has none (``recorded``).
    host_id: str = ""
    local_host: str = ""
    local_port: int = 0
    gateway_host: str = ""
    gateway_port: int = 0
    gateway_db: int = 0
    # The seat record's state (``running``, ``stopped``, ``hibernated``); empty when the seat has none.
    state: str = ""

    @property
    def recorded(self) -> bool:
        """Whether the seat's record says where the Valkey serves."""
        return bool(self.host_id and self.local_host and self.local_port)

    @property
    def fleet_address(self) -> Tuple[str, int]:
        """Where a platform process connects: its host's gateway when the host has one, else the slot's."""
        if self.gateway_host and self.gateway_port:
            return self.gateway_host, self.gateway_port
        return self.local_host, self.local_port

    def fleet_url(self, password: str, *, wakes: bool = True) -> str:
        """The URL a platform process reaches this Valkey at with ``password`` (``wakes=False``: a sweep's login)."""
        host, port = self.fleet_address
        if self.gateway_host and self.gateway_port:
            user = (FLEET_USER_PREFIX if wakes else FLEET_NOWAKE_USER_PREFIX) + self.tenant_id
            return f"redis://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{self.gateway_db}"
        return f"redis://:{quote(password, safe='')}@{host}:{port}/0"

    @classmethod
    def resolve(cls, tenant_id: str, raw_entry: Any, raw_record: Any) -> "TenantValkey":
        """The entry of ``tenant_id`` (its map JSON) with where its seat's record (JSON, or None) says it serves."""
        from motet.core.distributed.seats.roles import valkey_seat_id

        tid = normalize_tenant_id(tenant_id)
        try:
            data = json.loads(raw_entry)
            entry = cls(tenant_id=tid, seat_id=valkey_seat_id(tid), size_class=str(data["size_class"]),
                        password_sealed=str(data["password_sealed"]))
            if not raw_record:
                return entry
            record = json.loads(raw_record)
            fields = record.get("fields") or {}
            return replace(
                entry, host_id=str(record.get("host_id") or ""), state=str(record.get("state") or ""),
                local_host=str(fields.get("service_host") or ""),
                local_port=int(fields.get("service_port") or 0), gateway_host=str(fields.get("gateway_host") or ""),
                gateway_port=int(fields.get("gateway_port") or 0), gateway_db=int(fields.get("gateway_db") or 0))
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            logger.error("tenant_valkey_map_entry_unreadable", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)
            raise TenantValkeyMapUnreadable(f"tenant {tid!r}'s Valkey map entry cannot be read: {exc}") from exc

    def entry_json(self) -> str:
        """What the map stores for it."""
        return json.dumps({k: getattr(self, k) for k in ENTRY_FIELDS}, sort_keys=True)


_CLIENT: Dict[str, Any] = {}


def _platform() -> Any:
    """A direct client of the platform Valkey (no portal, no routing): the map is read inside other clients' calls."""
    client = _CLIENT.get("platform")
    if client is None:
        import redis

        from motet.core.distributed.plane_router import platform_valkey_url
        from motet.core.distributed.redis_manager import redis_ssl_params

        url = platform_valkey_url()
        client = _CLIENT["platform"] = redis.Redis.from_url(url, decode_responses=True, socket_timeout=5.0,
                                                             socket_connect_timeout=5.0, **redis_ssl_params(url))
    return client


_SEAL: Dict[str, Any] = {}


ENV_SEAL_KEY = "MOTET_TENANT_VALKEY_SEAL_KEY"


def _seal() -> Any:
    """The seal on the map's passwords (``MOTET_TENANT_VALKEY_SEAL_KEY``), built once per process.

    Its own key, not the vault's master key: every process that reaches
    tenants' keys holds it, the relays and the scheduler included, which
    never hold the master key. Raises when it is not set.
    """
    seal = _SEAL.get("seal")
    if seal is None:
        import os

        from motet.core.security.vault_service import VaultEncryption

        key = (os.environ.get(ENV_SEAL_KEY) or "").strip()
        if not key:
            raise RuntimeError(f"{ENV_SEAL_KEY} is not set: this process cannot open the tenant Valkey map's passwords")
        seal = _SEAL["seal"] = VaultEncryption(master_key=key)
    return seal


def _binding(tenant_id: str) -> str:
    """What a map password is sealed for: its tenant, so one tenant's entry copied to another's does not open."""
    return f"tenant.valkey.password:{normalize_tenant_id(tenant_id)}"


def read_entry(tenant_id: str, client: Any = None) -> Optional[TenantValkey]:
    """``tenant_id``'s Valkey (its map entry and its seat's record, one ``MGET``), or None when the map has none.

    ``TenantValkeyMapUnreadable`` when the entry or the record cannot be
    read; a seat with no record gives an entry that is not ``recorded``.
    """
    from motet.core.distributed.seats.registry import record_key
    from motet.core.distributed.seats.roles import valkey_seat_id

    tid = normalize_tenant_id(tenant_id)
    raw_entry, raw_record = (client or _platform()).mget([map_key(tid), record_key(valkey_seat_id(tid))])
    return TenantValkey.resolve(tid, raw_entry, raw_record) if raw_entry else None


def _forget_url(tenant_id: str) -> None:
    tid = normalize_tenant_id(tenant_id)
    for sweep in (False, True):
        _URLS.pop((tid, sweep), None)


def forget_tenant_valkey_url(tenant_id: str) -> None:
    """Drop this process's cached URL for ``tenant_id``, a miss included: another process just mapped its Valkey.

    A lookup caches what it found for ``URL_CACHE_SECONDS``, and "none
    mapped" is cached like any answer. A process that asked before the
    platform provisioned the tenant would be told "not provisioned" until
    the cache ran out.
    """
    _forget_url(tenant_id)


def write_entry(entry: TenantValkey, client: Any = None) -> None:
    """Store ``entry``'s class and sealed password (where it serves stays on its seat's record)."""
    (client or _platform()).set(map_key(entry.tenant_id), entry.entry_json())
    _forget_url(entry.tenant_id)


def drop_entry(tenant_id: str, client: Any = None) -> None:
    (client or _platform()).delete(map_key(tenant_id))
    _forget_url(tenant_id)


def _vault(vault: Any) -> Any:
    if vault is not None:
        return vault
    from motet.core.security.vault_service import DistributedVaultService

    return DistributedVaultService()


def read_password(tenant_id: str, vault: Any = None) -> str:
    """``tenant_id``'s Valkey password, "" when it has none yet."""
    row = _vault(vault).read_platform_row(password_credential_id(tenant_id))
    data = row[1] if row else None
    return str(data.get("password") or "") if isinstance(data, dict) else ""


def ensure_password(tenant_id: str, vault: Any = None) -> str:
    """``tenant_id``'s Valkey password, minted and stored once (two provisions at once keep the row the vault kept)."""
    from motet.core.security.vault_service import CredentialScope, CredentialType

    vault = _vault(vault)
    found = read_password(tenant_id, vault)
    if found:
        return found
    vault.store_credential(
        credential_id=password_credential_id(tenant_id), credential_data={"password": secrets.token_urlsafe(32)},
        credential_type=CredentialType.CUSTOM, scope=CredentialScope.GLOBAL,
        principal_id="", tenant_id=None, if_absent=True,
        description=f"Tenant {normalize_tenant_id(tenant_id)}'s Valkey password (the platform's alone)",
    )
    stored = read_password(tenant_id, vault)
    if not stored:
        raise RuntimeError(f"the vault did not store tenant {tenant_id!r}'s Valkey password")
    logger.info("tenant_valkey_password_minted", tenant_id=normalize_tenant_id(tenant_id))
    return stored


def provision_tenant_valkey(tenant_id: str, *, size_class: str = "", vault: Any = None) -> TenantValkey:
    """Start or wake ``tenant_id``'s Valkey with its password and write its map entry; raises when it does not start.

    Every start passes the fence (``advance_fence``): a Valkey that came up
    on a copy older than its last start is discarded and started again on a
    blank volume, never the bucket's copy (``discard_tenant_valkey_seat``).
    """
    from motet.core.distributed.seats.tenant import discard_tenant_valkey_seat

    tid = normalize_tenant_id(tenant_id)
    # How long each step took, in the order they run: what a slow wake, or wakes that will not overlap, is made of.
    steps: Dict[str, int] = {}
    mark = time.monotonic()

    def _took(step: str) -> None:
        nonlocal mark
        now = time.monotonic()
        steps[step] = steps.get(step, 0) + int((now - mark) * 1000)
        mark = now

    password = ensure_password(tid, vault)
    _took("password")
    entry = _start_and_map(tid, password, size_class)
    _took("start")
    levels: Dict[str, Any] = {}
    if advance_fence(tid, levels=levels) == "stale":
        _took("fence")
        discard_tenant_valkey_seat(tenant_id=tid)
        # Blank, never the bucket's copy: that copy is the one just refused.
        entry = _start_and_map(tid, password, entry.size_class, blank=True)
        _took("restart")
        levels = {}
        advance_fence(tid, fresh=True, levels=levels)
    _took("fence")
    from motet.core.distributed.tenant_valkey_sleep import mark_awake

    mark_awake(tid)
    _took("mark_awake")
    _catch_up_at_wake(tid, levels)
    _took("catch_up")
    logger.info("tenant_valkey_provisioned", tenant_id=tid, seat_id=entry.seat_id, host_id=entry.host_id,
                address="%s:%s" % entry.fleet_address, steps_ms=steps)
    return entry


def _catch_up_at_wake(tid: str, levels: Dict[str, Any]) -> None:
    """Run the woken tenant's pending ``at_wake`` migrations; on failure put it to sleep again and raise (fail closed)."""
    from motet.core.data_migrations.at_wake import TenantWakeMigrationFailed, catch_up_at_wake

    read = bool(levels.get("read"))
    try:
        catch_up_at_wake(tid, stamp=levels.get("stamp"), stack=levels.get("stack"), stack_fresh=read)
    except TenantWakeMigrationFailed:
        _sleep_unconverted(tid)
        raise


def _sleep_unconverted(tid: str) -> None:
    """Put a Valkey whose ``at_wake`` migrations failed back to sleep, so its gateway holds the tenant's clients."""
    from motet.core.distributed.seats.tenant import sleep_tenant_valkey_seat
    from motet.core.distributed.tenant_valkey_sleep import falling_asleep, mark_awake

    try:
        with falling_asleep(tid):  # marked first, with the sleep in flight so the hint's rebuild keeps the mark
            answer = sleep_tenant_valkey_seat(tenant_id=tid, force=True)
    except Exception as exc:
        logger.error("tenant_valkey_unconverted_sleep_failed", tenant_id=tid, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True,
                     note="its Valkey serves unconverted data; its seats still refuse to start")
        return
    if not answer.get("success"):
        mark_awake(tid)
        logger.error("tenant_valkey_unconverted_sleep_failed", tenant_id=tid,
                     error=answer.get("error") or answer.get("note"),
                     note="its Valkey serves unconverted data; its seats still refuse to start")
        return
    logger.warning("tenant_valkey_asleep_unconverted", tenant_id=tid, note="the next wake tries its migrations again")


def _tenant_client(tenant_id: str) -> Any:
    import redis

    return redis.Redis.from_url(tenant_valkey_url(tenant_id), socket_timeout=10.0, socket_connect_timeout=5.0,
                                decode_responses=True)


def advance_fence(tenant_id: str, *, fresh: bool = False, levels: Optional[Dict[str, Any]] = None) -> str:
    """Count this start in the tenant's Valkey, then on the platform; ``stale`` when the Valkey is behind.

    A copy of a tenant Valkey (its memory file and volume, pushed when it
    hibernates) holds the count of the start it was taken after. A start
    on an older copy (its host was lost, awake or asleep, before a newer
    copy reached the bucket) finds less than the platform's count: it would
    serve stale rows, and rows deleted since, as current, and its built
    marker would stop the rebuild. The caller discards it and starts the
    Valkey fresh (``fresh=True`` counts that start without a check); the
    restore gate at the next seat start rebuilds the tenant from its
    records. ``first`` for a Valkey's first count, else ``ok``. A count that
    cannot be read or written raises, and the wake fails: a copy nobody
    checked could be the older one. The Valkey is written first, so it is
    never behind for a count that stopped halfway.

    The same two reads carry the stack's migration generation (platform)
    and the tenant's migration stamp (its Valkey) into ``levels``
    (``stack``, ``stamp``, ``read``) for the start's migration catch-up.
    """
    from motet.core.data_migrations.tenant_level import STACK_KEY, tenant_level_key
    from motet.core.distributed.tenant_valkey_sleep import epoch_key, fence_key

    tid = normalize_tenant_id(tenant_id)
    try:
        raw_fence, stack = _platform().mget([fence_key(tid), STACK_KEY])
        fence = int(raw_fence or 0)
        client = _tenant_client(tid)
        try:
            pipe = client.pipeline(transaction=False)
            pipe.get(epoch_key(tid))
            pipe.get(tenant_level_key(tid))
            raw_epoch, stamp = pipe.execute()
            epoch = int(raw_epoch or 0)
            if levels is not None:
                levels.update(stack=stack, stamp=stamp, read=True)
            if fence and epoch < fence and not fresh:
                from motet.core.distributed.alarms import TENANT_VALKEY_STALE_COPY, raise_alarm

                raise_alarm(TENANT_VALKEY_STALE_COPY, tid, redis=_platform(), tenant_id=tid, epoch=epoch, fence=fence)
                return "stale"
            count = max(epoch, fence) + 1
            client.set(epoch_key(tid), str(count))
        finally:
            client.close()
        _platform().set(fence_key(tid), str(count))
    except Exception as exc:
        logger.error("tenant_valkey_fence_failed", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)
        raise RuntimeError(f"tenant {tid!r}'s Valkey could not be checked against its last start: {exc}") from exc
    return "first" if not fence else "ok"


def _start_and_map(tid: str, password: str, size_class: str, *, blank: bool = False) -> TenantValkey:
    """Start or wake the seat, then map it: its class and sealed password, written when either is new.

    ``blank`` starts it on an empty volume (the restart after the fence).
    """
    from motet.core.distributed.seats.roles import VALKEY_DEFAULT_CLASS, valkey_seat_id
    from motet.core.distributed.seats.tenant import ensure_tenant_valkey_seat

    if not size_class:
        # A start that names no class keeps the class the Valkey has; a new one gets the default.
        mapped = read_entry(tid)
        size_class = mapped.size_class if mapped is not None and mapped.size_class else VALKEY_DEFAULT_CLASS
    ensure_tenant_valkey_seat(tenant_id=tid, password=password, size_class=size_class, blank=blank)
    entry = read_entry(tid)
    if entry is None or entry.size_class != size_class or _open_password(entry) != password:
        write_entry(TenantValkey(tenant_id=tid, seat_id=valkey_seat_id(tid), size_class=size_class,
                                 password_sealed=_seal().encrypt_credential({"password": password}, _binding(tid))))
        entry = read_entry(tid)
    if entry is None or not entry.recorded:
        raise RuntimeError(f"tenant {tid!r}'s Valkey seat started but its record names no service address")
    return entry


def _open_password(entry: TenantValkey) -> str:
    """``entry``'s password, opened under the seal; "" when it holds none."""
    if not entry.password_sealed:
        return ""
    return str(_seal().decrypt_credential(entry.password_sealed, _binding(entry.tenant_id)).get("password") or "")


# (tenant, sweep) -> (url, read at); a mapped tenant's fleet URL. Short: a step-up
# moves the Valkey to another slot, and a stale address is refused (another
# tenant's Valkey there has another password) until the next read.
_URLS: Dict[Tuple[str, bool], Tuple[str, float]] = {}


def tenant_valkey_url(tenant_id: str, *, now: Optional[float] = None) -> str:
    """The URL a fleet process reaches ``tenant_id``'s own Valkey at, or "" when the tenant has none mapped.

    The login wakes a sleeping Valkey only inside that tenant's own work
    (``tenant_valkey_sleep.waking(tenant_id)``); anywhere else it is the
    login that does not.
    """
    from motet.core.distributed.tenant_valkey_sleep import wakes_for

    tid = normalize_tenant_id(tenant_id)
    now = time.monotonic() if now is None else now
    sweep = not wakes_for(tid)
    cached = _URLS.get((tid, sweep))
    if cached is not None and now - cached[1] < URL_CACHE_SECONDS:
        return cached[0]
    entry = read_entry(tid)
    url = ""
    if entry is not None:
        if not entry.recorded:
            logger.error("tenant_valkey_not_recorded", tenant_id=tid, seat_id=entry.seat_id)
            raise TenantValkeyNotRecorded(f"tenant {tid!r}'s Valkey seat {entry.seat_id} has no record")
        password = _open_password(entry)
        if not password:
            logger.error("tenant_valkey_password_missing", tenant_id=tid, seat_id=entry.seat_id)
            raise TenantValkeyMapUnreadable(f"tenant {tid!r}'s Valkey map entry has no password")
        url = entry.fleet_url(password, wakes=not sweep)
    _URLS[(tid, sweep)] = (url, now)
    return url


@dataclass(frozen=True)
class TenantValkeyUsage:
    """How full one tenant Valkey is: its memory against ``maxmemory``, its AOF against its volume's room."""

    used_bytes: int
    maxmemory_bytes: int
    aof_bytes: int
    volume_bytes: int

    @property
    def memory_ratio(self) -> float:
        return self.used_bytes / self.maxmemory_bytes if self.maxmemory_bytes else 0.0

    @property
    def disk_ratio(self) -> float:
        """The AOF against half the volume: a rewrite writes the new file beside the old one."""
        return self.aof_bytes / (self.volume_bytes / 2) if self.volume_bytes else 0.0

    @property
    def ratio(self) -> float:
        return max(self.memory_ratio, self.disk_ratio)


def read_usage(entry: TenantValkey) -> TenantValkeyUsage:
    """``entry``'s Valkey's fill now (``INFO memory`` and ``INFO persistence``, over the fleet address)."""
    import redis

    from motet.core.distributed.seats.roles import VALKEY_DEFAULT_CLASS, VALKEY_VOLUME_BYTES

    url = tenant_valkey_url(entry.tenant_id)
    if not url:
        raise RuntimeError(f"tenant {entry.tenant_id!r}'s Valkey has no URL")
    client = redis.Redis.from_url(url, socket_timeout=5.0, socket_connect_timeout=5.0)
    try:
        memory, persistence = client.info("memory"), client.info("persistence")
    finally:
        client.close()
    return TenantValkeyUsage(
        used_bytes=int(memory.get("used_memory") or 0), maxmemory_bytes=int(memory.get("maxmemory") or 0),
        aof_bytes=int(persistence.get("aof_current_size") or 0),
        volume_bytes=VALKEY_VOLUME_BYTES[entry.size_class or VALKEY_DEFAULT_CLASS],
    )


def next_class(size_class: str) -> str:
    """The class after ``size_class``; "" past the largest."""
    from motet.core.distributed.seats.roles import VALKEY_CLASSES

    index = VALKEY_CLASSES.index(size_class) if size_class in VALKEY_CLASSES else -1
    return VALKEY_CLASSES[index + 1] if 0 <= index < len(VALKEY_CLASSES) - 1 else ""


def step_up(tenant_id: str, *, reason: str) -> TenantValkey:
    """Move ``tenant_id``'s Valkey to the next class: put to sleep, then started cold on that class's golden.

    The sleep keeps the seat's record on its host, so the start restores
    there with the same volume, grown to the new class's size; Valkey
    reloads its AOF. Its clients reconnect after a few seconds. Raises past
    the largest class.

    The map entry names the new class before the sleep: the gateway asks
    for a wake as soon as its clients are closed, and that wake starts the
    class the entry names, so whichever start runs first starts the new
    class. A sleep that fails puts the old class back.
    """
    from motet.core.distributed.seats.tenant import sleep_tenant_valkey_seat

    tid = normalize_tenant_id(tenant_id)
    entry = read_entry(tid)
    if entry is None:
        raise RuntimeError(f"tenant {tid!r} has no Valkey of its own to step up")
    bigger = next_class(entry.size_class)
    if not bigger:
        raise RuntimeError(f"tenant {tid!r}'s Valkey is the largest class already ({entry.size_class})")
    write_entry(replace(entry, size_class=bigger))
    # A step-up cannot wait for its clients to finish: the gateway closes them, and they wait for the wake.
    slept = sleep_tenant_valkey_seat(tenant_id=tid, force=True)
    if not slept.get("success"):
        write_entry(entry)
        raise RuntimeError(f"tenant {tid!r}'s Valkey did not go to sleep for its step-up: {slept.get('error') or slept.get('note')}")
    stepped = provision_tenant_valkey(tid, size_class=bigger)
    logger.warning("tenant_valkey_stepped_up", tenant_id=tid, from_class=entry.size_class, to_class=stepped.size_class,
                   reason=reason, seat_id=stepped.seat_id, host_id=stepped.host_id)
    return stepped


def _idle(tenant_id: str) -> bool:
    """No seat of the tenant runs but its Valkey (its work is released): a step-up interrupts nobody."""
    from motet.core.distributed.seats.registry import STATE_RUNNING, STATE_STARTING, get_seat_registry
    from motet.core.distributed.seats.roles import VALKEY_SEAT_ROLE

    return not any(r.role != VALKEY_SEAT_ROLE and r.state in (STATE_RUNNING, STATE_STARTING)
                   for r in get_seat_registry().list(tenant_id=tenant_id))


def mapped_tenants(client: Any = None) -> list:
    """Every tenant the map names."""
    prefix = product_key("tenant:valkey:")
    return sorted(str(key)[len(prefix):] for key in (client or _platform()).scan_iter(match=f"{prefix}*", count=500))


def provision_missing(tenant_ids: Iterable[str]) -> Dict[str, Any]:
    """Start and map the Valkey of each tenant in ``tenant_ids`` that has none: no map entry, or no seat record.

    The platform's catalog pass runs it with every tenant the record knows,
    before anything projects into a tenant's Valkey: a tenant whose
    provisioning never mapped one (a stack's first start, a restored
    record) gets it here, and so does one whose Valkey seat lost its
    record, at the class its entry keeps. A test stack
    (``MOTET_TENANT_VALKEY_TEST_INSTANCE``) maps no one. A tenant that fails
    is logged and left for the next pass.
    """
    from motet.core.distributed.plane_router import test_instance_url

    report: Dict[str, Any] = {"provisioned": [], "errors": {}}
    if test_instance_url():
        return report
    for tid in sorted({normalize_tenant_id(t) for t in tenant_ids} - {"", PLATFORM_TENANT_ID}):
        try:
            entry = read_entry(tid)
            if entry is not None and entry.recorded:
                continue
            provision_tenant_valkey(tid, size_class=entry.size_class if entry is not None else "")
            report["provisioned"].append(tid)
        except Exception as exc:
            logger.error("tenant_valkey_provision_missing_failed", tenant_id=tid, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            report["errors"][tid] = f"{type(exc).__name__}: {exc}"
    return report


def restart_lost(running_seat_ids: Optional[Iterable[str]], tenant_ids: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Start again each mapped tenant's Valkey that its record says runs and its host does not, or that has no record.

    For the platform's boot and the operator's MCP publish, before they
    read a tenant's keys: a stack brought down and up again (its seat
    containers removed, its volumes kept) or a host whose agent restarted
    leaves Valkey records that say ``running``, and nothing else starts
    those (``provision_missing`` takes a recorded Valkey as there).
    ``running_seat_ids`` is what the seat backend runs now; None (it cannot
    say) starts only the unrecorded. ``tenant_ids`` limits it to those
    tenants (every mapped one when None). A released Valkey (asleep) stays
    asleep. A test stack maps no one. Two processes doing it at once start
    each Valkey once (its seat lock). A tenant that fails is logged and
    left for the catalog pass.
    """
    from motet.core.distributed.plane_router import test_instance_url
    from motet.core.distributed.seats.registry import STATE_RUNNING

    report: Dict[str, Any] = {"restarted": [], "errors": {}}
    if test_instance_url():
        return report
    running = None if running_seat_ids is None else set(running_seat_ids)
    wanted = None if tenant_ids is None else {normalize_tenant_id(t) for t in tenant_ids}
    for tid in mapped_tenants():
        if wanted is not None and tid not in wanted:
            continue
        if tid == PLATFORM_TENANT_ID:
            continue
        try:
            entry = read_entry(tid)
            if entry is None:
                continue
            gone = running is not None and entry.state == STATE_RUNNING and entry.seat_id not in running
            if entry.recorded and not gone:
                continue
            provision_tenant_valkey(tid, size_class=entry.size_class)
            report["restarted"].append(tid)
        except Exception as exc:
            logger.error("tenant_valkey_restart_lost_failed", tenant_id=tid, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            report["errors"][tid] = f"{type(exc).__name__}: {exc}"
    if report["restarted"] or report["errors"]:
        logger.info("tenant_valkeys_lost_restarted", restarted=report["restarted"], errors=report["errors"])
    return report


def restart_lost_here(tenant_ids: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """``restart_lost`` with what this process's seat backend runs now; a failure is logged, never raised."""
    try:
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service

        return restart_lost(get_lifecycle_service()._backend.running_seat_ids(), tenant_ids)
    except Exception as exc:
        logger.error("tenant_valkey_restart_lost_failed", tenant_id=None, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return {"restarted": [], "errors": {"": f"{type(exc).__name__}: {exc}"}}


def _not_answering(exc: BaseException) -> bool:
    """Whether a read of a mapped tenant's Valkey failed for want of an answer from it.

    Its gateway could not connect to it (its server died in the guest), the
    read timed out (its guest hangs), or its gateway no longer knows its
    password (its VM is gone and its hand-off with it). Not a Valkey that
    sleeps, and not one with no map entry or seat record (the catalog
    pass's ``provision_missing`` starts those).
    """
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

    return not is_asleep_error(exc) and not isinstance(exc, TenantValkeyMapUnreadable)


def restart_not_answering(tenant_id: str, *, reason: str) -> TenantValkey:
    """Stop ``tenant_id``'s Valkey seat with its volume kept and start it again, in its class, from its AOF.

    For a Valkey whose record says it runs and that does not answer: its
    server died in the guest and was not started again, its guest hangs, or
    its VM is gone. The forced sleep closes its gateway's clients, which
    wait for the wake. A guest that answers the sleep within
    ``SILENT_QUIESCE_WAIT_S`` is hibernated with its memory and resumes
    where it was; one that does not is stopped by its host with the volume
    kept; a VM already gone leaves its record
    stopped. Raises when the sleep or the start fails.
    """
    from motet.core.distributed.seats.tenant import sleep_tenant_valkey_seat

    tid = normalize_tenant_id(tenant_id)
    entry = read_entry(tid)
    if entry is None:
        raise RuntimeError(f"tenant {tid!r} has no Valkey of its own to restart")
    slept = sleep_tenant_valkey_seat(tenant_id=tid, force=True, quiesce_wait_seconds=SILENT_QUIESCE_WAIT_S)
    if not slept.get("success"):
        raise RuntimeError(f"tenant {tid!r}'s Valkey did not stop for its restart: {slept.get('error') or slept.get('note')}")
    restarted = provision_tenant_valkey(tid, size_class=entry.size_class)
    logger.warning("tenant_valkey_restarted_not_answering", tenant_id=tid, size_class=restarted.size_class, reason=reason,
                   seat_id=restarted.seat_id, host_id=restarted.host_id, stop=slept.get("note") or slept.get("outcome"))
    return restarted


def silent_key(tenant_id: str) -> str:
    """Where the answer check keeps that ``tenant_id``'s running Valkey did not answer its last pass (the platform plane)."""
    return product_key(f"tenant_valkey_silent:{normalize_tenant_id(tenant_id)}")


def ask(entry: TenantValkey) -> None:
    """One ``PING`` to ``entry``'s Valkey over its fleet address, waiting ``ANSWER_TIMEOUT_S``; raises when it does not answer."""
    from motet.core.distributed.tenant_valkey_reach import ping

    url = tenant_valkey_url(entry.tenant_id)
    if not url:
        raise RuntimeError(f"tenant {entry.tenant_id!r}'s Valkey has no URL")
    ping(url, ANSWER_TIMEOUT_S)


def check_tenant_valkeys_answer() -> Dict[str, Any]:
    """Ask every mapped tenant's running Valkey for an answer; one silent on two passes in a row is alarmed and restarted.

    The platform job ``imf.tenant_valkeys.answer`` (every
    ``ANSWER_INTERVAL_S``). A Valkey whose record says it runs and that
    does not answer (``_not_answering``) is noted (``silent_key``, kept
    for three intervals); found silent again by the next pass it raises
    the ``tenant_valkey_not_answering`` alarm and is restarted on its
    volume (``restart_not_answering``), at most ``RESTARTS_PER_PASS`` a
    pass: a host that is down makes every Valkey on it silent, and those
    wait for the host. A Valkey that sleeps, or whose record does not say
    running, is not asked.
    """
    from motet.core.distributed.alarms import TENANT_VALKEY_NOT_ANSWERING, raise_alarm
    from motet.core.distributed.seats.registry import STATE_RUNNING
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error, sweeping

    report: Dict[str, Any] = {"checked": 0, "not_running": 0, "silent": {}, "restarted": [], "restart_failed": {}, "errors": {}}
    platform = _platform()
    for tid in mapped_tenants(platform):
        entry: Optional[TenantValkey] = None
        try:
            entry = read_entry(tid, platform)
            if entry is None or entry.state != STATE_RUNNING:
                report["not_running"] += 1
                continue
            with sweeping():
                ask(entry)
            report["checked"] += 1
            platform.delete(silent_key(tid))
            continue
        except Exception as exc:
            if is_asleep_error(exc):
                report["not_running"] += 1
                continue
            error = f"{type(exc).__name__}: {exc}"
            if entry is None or not _not_answering(exc):
                logger.error("tenant_valkey_answer_unreadable", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)
                report["errors"][tid] = error
                continue
        # Silent now. The first pass to find it so only notes it; the next one acts.
        if platform.set(silent_key(tid), error, nx=True, ex=int(ANSWER_INTERVAL_S * 3)):
            logger.warning("tenant_valkey_silent", tenant_id=tid, seat_id=entry.seat_id, host_id=entry.host_id, error=error)
            report["silent"][tid] = error
            continue
        raise_alarm(TENANT_VALKEY_NOT_ANSWERING, tid, redis=platform, tenant_id=tid, seat_id=entry.seat_id,
                    host_id=entry.host_id, size_class=entry.size_class, error=error)
        if len(report["restarted"]) + len(report["restart_failed"]) >= RESTARTS_PER_PASS:
            logger.error("tenant_valkey_restart_deferred", tenant_id=tid, limit=RESTARTS_PER_PASS)
            report["silent"][tid] = error
            continue
        try:
            restart_not_answering(tid, reason=error)
            report["restarted"].append(tid)
            platform.delete(silent_key(tid))
        except Exception as exc:
            logger.error("tenant_valkey_restart_failed", tenant_id=tid, error=str(exc), error_type=type(exc).__name__, exc_info=True)
            report["restart_failed"][tid] = f"{type(exc).__name__}: {exc}"
    return report


def check_tenant_valkeys(*, step: bool = True) -> Dict[str, Any]:
    """Each mapped tenant's Valkey against its room: step up past ``STEP_UP_NOW``, or past ``STEP_UP_SOON`` when idle.

    A tenant Valkey past ``STEP_UP_SOON`` with work running waits for the
    next pass; one that is the largest class is an alarm, never a step. A
    Valkey that cannot be read is an error of the pass (the answer check,
    ``check_tenant_valkeys_answer``, restarts one that stopped answering).
    ``step=False`` reports without stepping.
    """
    from motet.core.distributed.tenant_valkey_sleep import sleep_enabled, sweeping, valkey_asleep

    report: Dict[str, Any] = {"checked": 0, "stepped": {}, "waiting": {}, "full": {}, "errors": {}, "asleep": []}
    for tid in mapped_tenants():
        try:
            if sleep_enabled() and valkey_asleep(tid):
                # A sleeping Valkey grows not at all; the check never wakes it.
                report["asleep"].append(tid)
                continue
            entry = read_entry(tid)
            if entry is None:
                continue
            with sweeping():
                usage = read_usage(entry)
        except Exception as exc:
            logger.error("tenant_valkey_usage_unreadable", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)
            report["errors"][tid] = f"{type(exc).__name__}: {exc}"
            continue
        report["checked"] += 1
        ratio = round(usage.ratio, 3)
        if ratio < STEP_UP_SOON:
            continue
        if not next_class(entry.size_class):
            logger.error("tenant_valkey_full", tenant_id=tid, size_class=entry.size_class, ratio=ratio,
                         memory_ratio=round(usage.memory_ratio, 3), disk_ratio=round(usage.disk_ratio, 3))
            report["full"][tid] = {"size_class": entry.size_class, "ratio": ratio}
            continue
        now = ratio >= STEP_UP_NOW
        if not step or not (now or _idle(tid)):
            logger.warning("tenant_valkey_filling", tenant_id=tid, size_class=entry.size_class, ratio=ratio,
                           memory_ratio=round(usage.memory_ratio, 3), disk_ratio=round(usage.disk_ratio, 3))
            report["waiting"][tid] = {"size_class": entry.size_class, "ratio": ratio}
            continue
        try:
            stepped = step_up(tid, reason=f"{'at once' if now else 'idle'}: {ratio:.0%} of its room")
            report["stepped"][tid] = {"from": entry.size_class, "to": stepped.size_class, "ratio": ratio}
        except Exception as exc:
            logger.error("tenant_valkey_step_up_failed", tenant_id=tid, size_class=entry.size_class, ratio=ratio,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            report["errors"][tid] = f"{type(exc).__name__}: {exc}"
    return report


__all__ = [
    "ENTRY_FIELDS", "STEP_UP_NOW", "STEP_UP_SOON", "TenantValkeyNotRecorded", "TenantValkeyUsage", "check_tenant_valkeys", "mapped_tenants", "next_class",
    "ANSWER_INTERVAL_S", "ask", "check_tenant_valkeys_answer", "read_usage", "restart_not_answering", "silent_key", "step_up",
    "ENV_SEAL_KEY", "PASSWORD_CREDENTIAL_PREFIX", "TenantValkey", "drop_entry", "ensure_password", "map_key",
    "password_credential_id", "provision_missing", "provision_tenant_valkey", "read_entry", "read_password",
    "restart_lost", "restart_lost_here",
    "tenant_valkey_url", "write_entry",
]
