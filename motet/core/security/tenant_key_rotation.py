"""
Motet - Rotating an organization's key: routine and emergency

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A platform admin rotates an organization's (tenant's) key with
    ``POST /api/v1/tenants/{tenant_id}/key/rotate`` or ``motet tenants
    rotate-key``; the platform worker runs ``core.rotate_tenant_key``, which
    calls ``rotate_tenant_key`` here.

    **Routine** (nothing goes offline): a new key is made and written as the
    current row, after the key it replaces is kept as
    ``encryption:tenant:{tid}:v{n}`` (``tenant_key_versions``). The vault
    announces the change on the tenant's channel and on the platform
    channel, so the API and the platform workers drop their cached rows at
    once; any other process (a seat) reads the row again within the cache
    bound (``MOTET_TENANT_KEY_CACHE_SECONDS``, one hour). New record keys
    are wrapped under the new key from each process's next read of it;
    stored records stay under the version that wrapped them, every version
    stays readable. Search and workspace authorities stay on the derivation
    version.

    **Emergency** (an outage of that organization): the same, and the
    derivation version moves to the new key. In order:

    1. What would refuse it is looked at before any seat is released: a
       migrator holding the tenant's migration lease.
    2. Its Valkey is woken if it slept.
    3. Under the tenant's seat lock every seat is released (running turns
       end; kept-awake workspaces too). Workspaces are stopped, not
       hibernated, and a hibernated workspace's memory file is dropped: a
       managed process holds the workspace authority it started with, so
       none resumes from memory. A seat that does not release, or a
       memory file not dropped, refuses the rotation; nothing is written.
    4. Still under the seat lock, and under the migration lease: the
       tenant's migration stamp is cleared, the pending row
       ``tenant_key_rekey`` is recorded and the key rows are written with
       ``rekey_from`` naming the version left. The pending row comes
       first, so a rotation cut short after its rows leaves a step that
       runs; the lease keeps a catch-up from clearing that row before the
       rows exist.
    5. The tenant's catch-up runs the re-key step alone
       (``motet.core.retrieval.rekey``) under the migration lease. A seat
       that starts meanwhile finds the stamp gone and runs the step itself
       or waits for the lease at its wake (``at_wake``), so no seat of a
       tenant that sleeps reads search half moved.
    6. A Valkey that slept is put back to sleep.

    A tenant whose last emergency rotation left its step unfinished
    (``rekey_from`` set) gets no new key from another: the same sequence
    finishes the step (``RotationResult.resumed``).

Dependencies:
    - motet.core.security.encryption_service: the key rows, the vault service, the caches
    - motet.core.security.tenant_key_versions: row names and fields
    - motet.core.distributed.redis_manager: the rotation lock
    - motet.core.distributed.tenant_idle: release under the tenant's seat lock
    - motet.core.data_migrations: the stamp, the pending row and the tenant catch-up

Usage:
    from motet.core.security.tenant_key_rotation import rotate_tenant_key

    result = rotate_tenant_key("acme", reason="yearly")                     # routine
    result = rotate_tenant_key("acme", emergency=True, reason="leak 1234")  # emergency

Notes:
    - Cloud mode only (the platform); a seat cannot rotate.
    - One rotation of a tenant at a time (``lock:platform:tenant_key_rotation:{tid}``).
    - A routine rotation is refused while an emergency rotation's re-key
      step has not finished. A tenant that sleeps has the step run again
      by its next wake or the catch-up pass; where tenants do not sleep
      (``MOTET_TENANT_VALKEY_SLEEP`` off) no wake runs it and seats start
      with search part moved, so an emergency rotation run again is the
      way to finish it.
    - ``RotationResult.rekey_unfinished`` says why the step is not done:
      it failed here (``rekey_failed``), or a wake holding the lease is
      running it.
    - The reason is logged (``tenant_key_rotation_started``); it is not on
      the tenant's Audit record.
    - A second run after a failure finishes the first: a kept version row
      that already holds the key being replaced is reused; a different one
      refuses.
    - No key version is ever deleted: a leaked old version opens what it
      wrapped.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import structlog
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from motet.core.distributed.tenant_keys import normalize_tenant_id, scoped_lock_key
from motet.core.security.tenant_key_versions import (
    KeyRow,
    current_credential_id,
    decode_key,
    encode_key,
    version_credential_id,
)

logger = structlog.get_logger(__name__)

LOCK_TTL_SECONDS = 120
ROTATION_LOCK_PREFIX = scoped_lock_key(None, "tenant_key_rotation:")


class RotationRefused(RuntimeError):
    """The rotation was not made: another runs, a re-key step is unfinished, or a kept row conflicts."""


@dataclass
class RotationResult:
    """What one rotation did."""

    tenant_id: str
    emergency: bool
    previous_version: int
    version: int
    derivation_version: int
    seconds: float = 0.0
    # Emergency only: the seats released, and the catch-up that ran the re-key step. ``resumed``: no key was
    # made, this run finished the step an earlier emergency rotation left. ``rekey_unfinished``: why the step
    # is not done (it failed, or a wake that holds the lease is running it); None when it is.
    released: Optional[Dict[str, Any]] = None
    resumed: bool = False
    rekey_ran: List[str] = field(default_factory=list)
    rekey_left: List[str] = field(default_factory=list)
    rekey_unfinished: Optional[str] = None
    rekey_failed: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _service(encryption_service: Any) -> Any:
    if encryption_service is None:
        from motet.core.security.encryption_service import get_encryption_service

        encryption_service = get_encryption_service()
    if not encryption_service.holds_the_vault:
        raise RotationRefused("a tenant key is rotated on the platform, not on a seat")
    return encryption_service


def _locked(tenant_id: str) -> Any:
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    lock = acquire_distributed_lock_sync(client_id="tenant_key_rotation",
                                         lock_key=f"{ROTATION_LOCK_PREFIX}{tenant_id}", ttl_seconds=LOCK_TTL_SECONDS)
    if lock is None:
        raise RotationRefused(f"another rotation of tenant {tenant_id}'s key is running")
    return lock


def _keep_version(service: Any, tenant_id: str, row: KeyRow) -> None:
    """Keep the key being replaced as ``:v{n}``; a row already holding that key is reused, another refuses."""
    credential_id = version_credential_id(tenant_id, row.version)
    if service.store_key_row(credential_id, tenant_id, {"key": encode_key(row.key), "version": row.version},
                             if_absent=True, description=f"Encryption key version {row.version} of tenant {tenant_id}"):
        return
    existing = service.fetch_key_row(credential_id, tenant_id)
    if existing is None or decode_key(existing.get("key"), credential_id) != row.key:
        raise RotationRefused(f"{credential_id} already holds another key; nothing was rotated")


def write_rotation(tenant_id: str, *, emergency: bool, encryption_service: Any = None) -> Tuple[KeyRow, KeyRow]:
    """Make a new key and write the rows: ``(replaced row, new row)``.

    The replaced key is kept as a version before the current row changes,
    so no moment exists where a wrap names a key no row holds.
    """
    service = _service(encryption_service)
    tid = normalize_tenant_id(tenant_id)
    lock = _locked(tid)
    try:
        row = service.tenant_key_row(tid, fresh=True)
        if row.rekey_from is not None:
            raise _unfinished(tid, row)
        _keep_version(service, tid, row)
        versions = dict(row.versions)
        versions[row.version] = row.fingerprint
        version = row.version + 1
        new = KeyRow(key=AESGCM.generate_key(bit_length=256), version=version,
                     derivation_version=version if emergency else row.derivation_version, versions=versions,
                     rekey_from=row.derivation_version if emergency else None)
        if not service.store_key_row(current_credential_id(tid), tid, new.to_data(), if_absent=False,
                                     description=f"Encryption key for tenant {tid} (AES-256-GCM), version {version}"):
            raise RuntimeError(f"tenant {tid}: the new key row was not stored; the old key stays current")
        service.clear_key_cache(tid)
        if service.tenant_key_row(tid, fresh=True).fingerprint != new.fingerprint:
            raise RuntimeError(f"tenant {tid}: the key row read back is not the key just written")
        logger.info("tenant_key_rotated", tenant_id=tid, emergency=emergency, previous_version=row.version,
                    version=new.version, derivation_version=new.derivation_version, rekey_from=new.rekey_from)
        return row, new
    finally:
        lock.release_sync()


def finish_rekey(tenant_id: str, target_version: int, *, encryption_service: Any = None) -> bool:
    """The re-key step moved everything to ``target_version``: drop ``rekey_from``; False when there was none."""
    service = _service(encryption_service)
    tid = normalize_tenant_id(tenant_id)
    lock = _locked(tid)
    try:
        row = service.tenant_key_row(tid, fresh=True)
        if row.rekey_from is None:
            return False
        if row.derivation_version != target_version:
            raise RotationRefused(f"tenant {tid}: the derivation version is {row.derivation_version}, "
                                  f"not {target_version}; the re-key step moved to a version no longer current")
        done = KeyRow(key=row.key, version=row.version, derivation_version=row.derivation_version,
                      versions=dict(row.versions))
        if not service.store_key_row(current_credential_id(tid), tid, done.to_data(), if_absent=False,
                                     description=f"Encryption key for tenant {tid} (AES-256-GCM), version {row.version}"):
            raise RuntimeError(f"tenant {tid}: the key row was not stored after its re-key step")
        service.clear_key_cache(tid)
        logger.info("tenant_rekey_recorded", tenant_id=tid, derivation_version=target_version)
        return True
    finally:
        lock.release_sync()


def _clear_stamp(tenant_id: str) -> None:
    from motet.core.data_migrations.tenant_level import clear_stamp
    from motet.core.distributed.redis_manager import get_sync_redis_client

    clear_stamp(get_sync_redis_client("data_migrations"), tenant_id)


def _unfinished(tid: str, row: KeyRow) -> RotationRefused:
    return RotationRefused(f"tenant {tid}: the re-key step of an emergency rotation has not finished (version "
                           f"{row.rekey_from} to {row.derivation_version}); an emergency rotation finishes it")


def _lease_held(tid: str) -> RotationRefused:
    return RotationRefused(f"tenant {tid}: a catch-up of its stored data holds its migration lease; nothing was "
                           "rotated")


def _emergency(tid: str, reason: str, service: Any, record: Any) -> RotationResult:
    """Release the tenant, write the pending re-key and the rows under its seat lock, then run the re-key step.

    A tenant whose last emergency rotation left its step unfinished gets no new key: the same sequence finishes
    that step (``resumed``). It is the one way to finish it where tenants do not sleep and no wake runs it.
    """
    from motet.core.data_migrations.catch_up import catch_up_tenant, resleep, take_lease
    from motet.core.data_migrations.runner import REKEY_ID, stack_context
    from motet.core.distributed.tenant_idle import SeatsNotReleased, release_and_run
    from motet.core.distributed.tenant_valkey_sleep import valkey_asleep, wake, wake_cause, waking

    if record is None:
        from motet.core.data_migrations.record import PostgresDataMigrationRecord

        record = PostgresDataMigrationRecord()
    # What would refuse the rotation is looked at before any seat is released: a refusal costs the tenant nothing.
    # The same checks under the seat lock are the ones that count.
    resume = service.tenant_key_row(tid, fresh=True).rekey_from is not None
    probe = take_lease(tid)
    if probe is None:
        raise _lease_held(tid)
    probe.release_sync()
    asleep = valkey_asleep(tid)

    def _under_seat_lock() -> Tuple[KeyRow, KeyRow]:
        lease = take_lease(tid)
        if lease is None:
            raise _lease_held(tid)
        try:
            # A wake by use reads the stamp first: with it gone it reads the pending row and runs or waits for the
            # step. The pending row comes before the rows: cut short between the two, the step runs and finds
            # nothing to move; the other order would leave ``rekey_from`` set with no step to clear it.
            _clear_stamp(tid)
            record.add_pending(REKEY_ID, [tid])
            if resume:
                current = service.tenant_key_row(tid, fresh=True)
                return current, current
            return write_rotation(tid, emergency=True, encryption_service=service)
        finally:
            lease.release_sync()

    with waking(tid), wake_cause("tenant_key_rotation"):
        if asleep:
            wake(tid)
        try:
            # A seat still running would read and write search while it moves: nothing is rotated then.
            # No workspace keeps its memory: a managed process would resume trusting the old authority.
            released, (old, new) = release_and_run(tid, _under_seat_lock, reason=f"key rotation: {reason}",
                                                   all_released=True, workspace_memory=False)
        except SeatsNotReleased as exc:
            raise RotationRefused(f"{exc}; nothing was rotated") from exc
    # The step alone: the tenant's other pending rows wait for its wake or the catch-up pass, outside this outage.
    caught = catch_up_tenant(stack_context(), record, tid, only=[REKEY_ID])
    result = RotationResult(tenant_id=tid, emergency=True, previous_version=old.version, version=new.version,
                            derivation_version=new.derivation_version, released=released, resumed=resume,
                            rekey_ran=list(caught.ran), rekey_left=list(caught.left))
    if caught.failure is not None:
        result.rekey_unfinished = f"{caught.failure.migration_id}: {caught.failure.reason}"
        result.rekey_failed = True
    elif caught.skipped:
        result.rekey_unfinished = f"not run here: {caught.skipped} (a wake running it holds the lease)"
    if asleep:
        resleep(tid)
    return result


def rotate_tenant_key(tenant_id: str, *, emergency: bool = False, reason: str = "", encryption_service: Any = None,
                      record: Any = None) -> RotationResult:
    """Rotate the tenant's key: routine (no outage) or emergency (search and workspaces move; an outage)."""
    service = _service(encryption_service)
    tid = normalize_tenant_id(tenant_id)
    if not tid:
        raise ValueError("a tenant is required")
    started = time.monotonic()
    logger.info("tenant_key_rotation_started", tenant_id=tid, emergency=emergency, reason=reason)
    if emergency:
        result = _emergency(tid, reason, service, record)
    else:
        old, new = write_rotation(tid, emergency=False, encryption_service=service)
        result = RotationResult(tenant_id=tid, emergency=False, previous_version=old.version, version=new.version,
                                derivation_version=new.derivation_version)
    result.seconds = round(time.monotonic() - started, 3)
    log = logger.error if result.rekey_failed else logger.info
    log("tenant_key_rotation_finished", **result.as_dict())
    return result


__all__ = ["RotationRefused", "RotationResult", "finish_rekey", "rotate_tenant_key", "write_rotation"]
