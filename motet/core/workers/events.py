"""
Motet - Event Bus

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    Event bus system for the Motet distributed framework.
    Provides distributed event publishing, subscription, and observer management.
    Tenant-attributed events publish to ``{tenant_id}:events:channel``.
    Events with no usable tenant use the platform channel
    ``motet:events:channel``. Every event leaves with an ``event_id`` and a
    ``provenance``: what command and bundle code publish is stamped by
    ``MotetContext.publish_event`` (``motet_sdk.events.stamp_provenance``);
    an event the runtime publishes without them gets a fresh id and
    ``publisher: core``. An event that can wake a bundle's event handler
    (``motet_sdk.event_catalog.is_triggerable``: a core catalog event, or a
    bundle's event in its own namespace) is also appended to the tenant's
    durable stream ``{tenant}:events:stream`` (capped at
    ``MOTET_EVENT_STREAM_MAXLEN``) in the same round trip as the PUBLISH;
    the platform's matching pass reads it.

Dependencies:
    - threading: Thread synchronization
    - json: JSON serialization
    - typing: Type hints and annotations
    - Redis: Distributed event storage (``portal_redis_call`` — publish awaits
      the async client on a command portal, sync client otherwise)

Usage:
    from motet.core.workers.events import EventBus, global_bus
    
    # Publish event
    await global_bus.publish(event)
    
    # Register observer
    global_bus.register_observer(observer)

Notes:
    - Tenant events publish to ``{tenant_id}:events:channel`` (issue #233)
    - Events with no usable tenant publish to ``motet:events:channel``
    - ``get_stats()`` reports the platform channel name only
    - Integrates with Redis pub/sub for distributed events
    - Publish is portal-aware: on a Taskiq command portal the PUBLISH (and
      the stream XADD) await the async client instead of blocking the
      worker loop
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
import os

import structlog

# Import observer classes directly
from .observers import Event
from ..distributed.redis_manager import get_sync_redis_client, portal_redis_call
from ..distributed.tenant_keys import event_bus_channel
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)


def _home_tenant() -> tuple:
    """(serves a single tenant, that tenant or None): a tenant's seats do."""
    from motet.core.workers.worker_assignment import roster_tenant, serves_whole_fleet

    if serves_whole_fleet():
        return False, None
    return True, roster_tenant()


def _triggerable_stream(event_dict: Dict[str, Any], tenant_id: Optional[str]) -> Optional[tuple]:
    """(stream key, maxlen, tenant) when the event can wake an event handler and has a usable tenant, else None."""
    from motet.core.distributed.tenant_keys import PLATFORM_OWN_TENANTS, is_usable_tenant_id

    tenant = normalize_tenant_id(tenant_id)
    # The platform's own tenants (the platform, the shared MCP discovery identity) have no handlers' stream.
    if not tenant or tenant in PLATFORM_OWN_TENANTS or not is_usable_tenant_id(tenant):
        return None
    from motet_sdk.event_catalog import is_triggerable

    if not is_triggerable(event_dict):
        return None
    from motet.core.event_handlers.keys import stream_key, stream_maxlen

    return stream_key(tenant), stream_maxlen(), tenant


class EventBus:
    """Modern event bus with sophisticated observer support and event filtering"""
    
    def __init__(self, *, durable_backend: Optional[str] = None, redis_url: Optional[str] = None) -> None:
        # Event tracking
        self._published: int = 0
        self._failures: int = 0

        # Event history and tracking
        self._event_history: List[Event] = []
        self._max_event_history = 1000
        
        # Redis pub/sub for event publishing
        self._durable_backend = durable_backend
        self._redis = None
        self._redis_channel = event_bus_channel(None)
        if durable_backend == "redis":
            try:
                # Always use the shared Redis manager so TLS / pool settings stay consistent
                self._redis = get_sync_redis_client("event_bus")
            except Exception as exc:
                logger.warning("event_bus_durable_init_failed", error=str(exc), error_type=type(exc).__name__)
                self._redis = None

    def publish(self, event: Dict[str, Any]) -> None:
        """Publish event to Redis pub/sub channel for observer consumption"""
        # Convert to Event object for processing
        event_obj = Event.from_dict(event) if isinstance(event, dict) else event
        if not event_obj.event_id:
            from motet_sdk.events import new_event_id

            event_obj.event_id = new_event_id()
        if not event_obj.provenance:
            event_obj.provenance = {"publisher": "core", "depth": 0}
        
        # Add to event history
        self._event_history.append(event_obj)
        if len(self._event_history) > self._max_event_history:
            self._event_history = self._event_history[-self._max_event_history:]
        
        # Publish to Redis pub/sub channel for observer consumption
        if self._redis is not None:
            try:
                event_dict = event_obj.to_dict()
                raw_data = event_dict.get("data")
                data: Dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                tenant_id = normalize_tenant_id(data.get("tenant_id")) or None
                single, home = _home_tenant()
                if single:
                    # A process that serves one tenant (a seat)
                    # speaks only on that tenant's channel,
                    # whatever tenant an event names (discovery-tenant
                    # included); a blank seat has none and stays silent.
                    if home is None:
                        return
                    tenant_id = home
                channel = event_bus_channel(tenant_id)
                payload = json.dumps(event_dict)
                stream = _triggerable_stream(event_dict, tenant_id)
                if stream is None:
                    portal_redis_call(
                        lambda c: c.publish(channel, payload),
                        client_id="event_bus",
                        sync_client=self._redis,
                    )
                else:
                    # A triggerable event also goes on the tenant's durable stream, for the
                    # platform's matching pass: one round trip, no MULTI (the gateway admits
                    # a seat's XADD on its own tenant's stream only).
                    stream_key, maxlen, tenant = stream

                    def _publish_and_append(c: Any) -> Any:
                        pipe = c.pipeline(transaction=False)
                        pipe.publish(channel, payload)
                        pipe.xadd(stream_key, {"tenant_id": tenant, "event": payload}, maxlen=maxlen,
                                  approximate=True)
                        return pipe.execute()

                    portal_redis_call(_publish_and_append, client_id="event_bus", sync_client=self._redis)
                logger.debug(
                    "event_bus_published",
                    event_type=event_obj.event_type,
                    channel=channel,
                    tenant_id=tenant_id,
                )

            except Exception as exc:
                self._failures += 1
                logger.warning(
                    "event_bus_publish_failed",
                    event_type=event_obj.event_type,
                    channel=self._redis_channel,
                    error=str(exc),
                    exc_info=True,
                )
                logger.warning("event_enqueue_failed", error=str(exc))
        else:
            logger.warning(
                "event_bus_redis_unavailable",
                event_type=event_obj.event_type,
            )
        
        self._published += 1
    
    def publish_event(self, event: Event) -> None:
        """Publish Event object directly"""
        self.publish(event.to_dict())

    def get_stats(self) -> Dict[str, Any]:
        """Get comprehensive statistics"""
        return {
            "events_published": self._published,
            "event_history_size": len(self._event_history),
            "max_event_history": self._max_event_history,
            "durable_backend": self._durable_backend,
            "redis_available": self._redis is not None,
            "redis_channel": self._redis_channel,
        }

    @property
    def published_count(self) -> int:
        """Get published count"""
        return self._published

    @property
    def failure_count(self) -> int:
        """Count of Redis publish failures (best-effort; publish still increments _published)."""
        return self._failures

    # Note: Observer management is now handled by EventObserverManager
    # Use register_event_observer() and unregister_event_observer() instead


_redis_url_env = os.getenv("MOTET_REDIS_URL") or os.getenv("MOTET_TRACE_REDIS_URL")
global_bus = EventBus(
    durable_backend=("redis" if _redis_url_env else None),
    redis_url=_redis_url_env,
)


__all__ = ["EventBus", "global_bus", "safe_publish"]

# Convenience helper: safe, best-effort publish that never raises
def safe_publish(event: Dict[str, Any]) -> None:
    """Publish using the global bus; swallow/log errors to avoid breaking call sites."""
    try:
        if event.get("kind") == "reasoning_step":
            logger.debug("safe_publish_start", event_kind="reasoning_step")
        # Direct sync call since global_bus.publish is now synchronous
        global_bus.publish(event)
        if event.get("kind") == "reasoning_step":
            logger.debug("safe_publish_success", event_kind="reasoning_step")
    except Exception as exc:
        if event.get("kind") == "reasoning_step":
            logger.warning(
                "safe_publish_failed",
                event_kind="reasoning_step",
                error=str(exc),
                exc_info=True,
            )



# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    """Close the bus's Redis client; a seat rebinds it after the wake."""
    client, global_bus._redis = global_bus._redis, None
    if client is None:
        return False
    try:
        client.close()
    except Exception as exc:
        logger.warning("event_bus_snapshot_close_failed", error=str(exc), error_type=type(exc).__name__)
    return True


register_snapshot_unsafe("event_bus", _drop_for_snapshot)
