"""
Motet - Vault Cache Observer

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Event-driven eviction of this process's in-process vault copies. The
    vault client keeps credentials in memory for five minutes and evicts
    only on its own process's writes; a write elsewhere reaches this
    process only as an event:

    - ``vault.credential_changed`` (every vault store and delete, published
      by ``DistributedVaultService`` on the row's tenant channel, the
      platform channel for a platform row): every principal's entry for the
      credential id goes, and for a tenant KEK (``encryption:tenant:{tid}``
      or a kept version ``:v{n}``) the encryption service's KEK cache for that tenant,
      and for the grant signing key the grant key ring. OAuth tokens are
      vault rows like any other: a callback, a refresh and a revoke all
      write through the vault service and publish this event.

    ``hears_vault_changes`` tells the vault client whether this process
    hears a row's event at all; it keeps a read in memory only then.
    ``on_events_missed`` drops the copies of a tenant (or all) whose events
    this process may not have heard.

Dependencies:
    - motet.core.workers: Observer, EventFilter, Event, register_event_observer
    - motet.core.workers.event_observer_manager: the channels this process subscribes to
    - motet.core.security.vault_client: the process's cache (``VaultClient``,
      or ``HttpVaultClient`` on a seat or device; both have
      ``evict_credential``)

Usage:
    # start_event_observers() registers it in every process that consumes the bus
    from motet.core.security.vault_cache_observer import register_vault_cache_observer
    register_vault_cache_observer()

Notes:
    - ``start_event_observers`` (API, workers, seats, at start
      and on a wake) registers the observer, so every process that consumes
      the event bus evicts its own cache.
    - Registration is idempotent; a seat's snapshot keeps the registered
      observer and restores it on wake.
    - A tenant's provider key row (``provider:{p}``) also drops the SDK
      clients built with its old key (``async_sdk.evict_clients_of``).
    - A process that subscribes to the platform channel only (the platform
      worker) does not hear a tenant row's event, so ``hears_vault_changes``
      answers False for it and its vault client does not keep tenant rows.
    - The API (a fleet listener) subscribes a tenant's channel when its
      vault client first asks to keep one of that tenant's rows
      (``EventObserverManager.hears_tenant``), and keeps rows of that tenant
      once the subscription is confirmed. When events may have been missed
      (a lost connection, a tenant left after ten idle minutes) the
      manager calls ``on_events_missed``, which drops that tenant's copies
      (or every copy).
    - Every eviction on another process's change bumps a change counter
      first: the row's tenant's (the event's ``tenant_id``, its home), or
      the global one for a platform row or a drop of every copy. A read
      keeps its row only if the counters of its home that it noted before
      the read are unchanged (``store_unless_changed``), so a row changed,
      or a tenant dropped, while the read ran is not kept, and another
      tenant's change does not stop it. Tenants share 1,024 counters by
      hash, so memory stays bounded.
"""

import structlog
from typing import Callable, List, Optional, Tuple

from ..workers import Observer, EventFilter, Event, register_event_observer
from ..workers.concurrency_primitives import WorkerLock
from .tenant_key_versions import kek_tenant
from .vault_record import VAULT_CHANGED_EVENT

logger = structlog.get_logger(__name__)

# A row whose home the reader cannot name (a tenantless read the locator may
# send to any tenant): only a process hearing every channel may keep it.
UNKNOWN_HOME = "\x00unknown"


# Change counters, bumped before every eviction this process makes on
# another's change: a tenant's when a row of that tenant changed or its events
# may have been missed; the global one for a platform row's change or when any
# channel's events may have been missed; the total on every bump. A read
# notes the counters of its row's home before it starts and keeps its row
# only if they have not moved (``store_unless_changed``), so a row changed or
# a tenant dropped while the read ran is never kept, and a change in one
# tenant does not stop another tenant's reads from being kept.
# Tenants share a fixed set of counters (by hash): memory stays bounded and no
# counter ever goes back to a value a read noted; two tenants sharing one only
# stop each other's overlapping reads from being kept.
_TENANT_EPOCH_SLOTS = 1024
_tenant_epochs: List[int] = [0] * _TENANT_EPOCH_SLOTS
_global_epoch = 0
_total_epoch = 0
_epoch_lock = WorkerLock()

ChangeEpoch = Tuple[int, ...]


def change_epoch(home: Optional[str]) -> ChangeEpoch:
    """The counters a read of a row in ``home`` notes (None: a platform row; ``UNKNOWN_HOME``: any tenant's)."""
    if home == UNKNOWN_HOME:
        return (_total_epoch,)
    if home is None:
        return (_global_epoch,)
    return (_global_epoch, _tenant_epochs[_epoch_slot(home)])


def _epoch_slot(tenant_id: str) -> int:
    return hash(tenant_id) % _TENANT_EPOCH_SLOTS


def _bump_change_epoch(tenant_id: Optional[str] = None) -> None:
    """A change in ``tenant_id``'s rows (None: a platform row, or any channel's) is about to be evicted."""
    global _global_epoch, _total_epoch
    with _epoch_lock:
        if tenant_id:
            _tenant_epochs[_epoch_slot(tenant_id)] += 1
        else:
            _global_epoch += 1
        _total_epoch += 1


def store_unless_changed(home: Optional[str], epoch: ChangeEpoch, store: Callable[[], None]) -> bool:
    """Run ``store`` (keep a read's row) only if no eviction for ``home`` began since ``epoch``; whether it ran.

    Checked and stored under the lock every bump takes, and each bump
    precedes its eviction: a row stored first is evicted after, and a bump
    first stops the store.
    """
    with _epoch_lock:
        if change_epoch(home) != epoch:
            return False
        store()
        return True


def hears_vault_changes(tenant_id: Optional[str]) -> bool:
    """True when this process hears ``vault.credential_changed`` for a row of ``tenant_id``.

    None means a platform row (the platform channel). The observer must be
    registered with the current event observer manager (a manager rebuilt
    after a snapshot holds it only once ``start_event_observers`` ran again),
    and the manager subscribed to that channel (``hears_tenant``). A fleet
    listener on a stack with tenant Valkeys (the API) hears a tenant with
    its own Valkey only once that tenant's channel subscription is
    confirmed; asking here is what subscribes it, so the read that asks is
    not kept and a later one is.
    """
    if _vault_cache_observer is None:
        return False
    try:
        from motet.core.workers.event_observer_manager import get_event_observer_manager

        manager = get_event_observer_manager()
        if _vault_cache_observer not in manager.observers:
            return False  # a manager rebuilt after a snapshot that has not registered it again
        if tenant_id == UNKNOWN_HOME:
            return manager.hears_tenant(None, unknown_home=True)
        return manager.hears_tenant(tenant_id)
    except Exception as exc:
        logger.warning("vault_change_channels_unknown", error=str(exc), error_type=type(exc).__name__)
        return False


class VaultCacheObserver(Observer):
    """Drops this process's in-process vault copies when a row changes anywhere (``vault.credential_changed``)."""
    
    def __init__(self):
        """Initialize the vault cache observer."""
        super().__init__(name="vault_cache")
        logger.info("🗑️ VaultCacheObserver initialized")
    
    def get_event_filter(self) -> EventFilter:
        """``vault.credential_changed``, which every vault store and delete publishes (OAuth writes included)."""
        return EventFilter(event_types={VAULT_CHANGED_EVENT}, tags=set())
    
    def on_event(self, event: Event) -> None:
        """Evict the changed row's copies."""
        try:
            data = event.data if hasattr(event, 'data') else {}
            credential_id = str((data or {}).get("credential_id") or "")
            self._drop_credential(credential_id, (data or {}).get("tenant_id"))
            self._drop_provider_clients(credential_id, (data or {}).get("tenant_id"))
        except Exception as e:
            logger.error(
                f"❌ VaultCacheObserver error: {e}",
                exc_info=True
            )
    
    def on_events_missed(self, tenant_id: Optional[str]) -> None:
        """This process may have missed change events: of ``tenant_id``'s channel, or of any (None).

        Its copies of those rows go, so a change it did not hear is never
        served from memory.
        """
        from .vault_client import existing_vault_client

        _bump_change_epoch(tenant_id)
        # A key rotation it did not hear: the key row is read again, not kept for the rest of its cache bound.
        self._drop_key_rows(tenant_id)
        client = existing_vault_client()
        if client is None:
            return  # no client made here: nothing is kept
        evict_tenant = getattr(client, "evict_tenant", None)
        if tenant_id is not None and evict_tenant is not None:
            removed = evict_tenant(tenant_id)
        else:
            client.clear_cache()
            removed = -1
        logger.info("vault_change_events_missed", tenant_id=tenant_id, entries=removed)

    @staticmethod
    def _drop_key_rows(tenant_id: Optional[str]) -> None:
        """Drop this process's cached key rows of ``tenant_id`` (None: of every tenant), if it has a key service."""
        from . import encryption_service

        service = encryption_service._encryption_service
        if service is not None:
            service.clear_key_cache(tenant_id)

    @staticmethod
    def _drop_provider_clients(credential_id: str, tenant_id: object) -> None:
        """A tenant's provider key changed: drop the SDK clients built with its old key."""
        from motet_sdk.vault_ids import is_provider_credential

        if not tenant_id or not is_provider_credential(credential_id):
            return
        from motet.core.models.adapters.async_sdk import evict_clients_of

        provider = credential_id.split(":", 2)[1]
        evict_clients_of(f"{tenant_id}:{provider}")

    def _drop_credential(self, credential_id: str, tenant_id: object = None) -> None:
        """Drop this process's copies of one vault row after it changed anywhere (``tenant_id``: its home)."""
        if not credential_id:
            logger.warning("vault_change_event_without_credential_id")
            return
        from .vault_client import get_vault_client

        _bump_change_epoch(str(tenant_id) if tenant_id else None)
        removed = get_vault_client().evict_credential(credential_id)
        key_tenant = kek_tenant(credential_id)
        if key_tenant:
            self._drop_key_rows(key_tenant)
        from .user_grant_keys import USER_GRANT_KEY_CREDENTIAL_ID, reset_grant_key_cache

        if credential_id == USER_GRANT_KEY_CREDENTIAL_ID:
            reset_grant_key_cache()
        logger.info("vault_change_evicted", credential_id=credential_id, entries=removed)


# Singleton instance
_vault_cache_observer: Optional[VaultCacheObserver] = None


def register_vault_cache_observer() -> VaultCacheObserver:
    """
    Register the vault cache observer with the event system.
    
    ``start_event_observers`` calls it in every process that consumes the
    event bus.
    
    Returns:
        The registered observer
    """
    global _vault_cache_observer

    if _vault_cache_observer is None:
        _vault_cache_observer = VaultCacheObserver()
    # The manager ignores an observer it already holds; a new manager gets it again.
    register_event_observer(_vault_cache_observer)
    return _vault_cache_observer

