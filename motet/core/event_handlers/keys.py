"""
Motet - Event handlers: keys and settings

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    The Valkey keys of event delivery to bundle event handlers, all in the
    tenant's keyspace, and the settings that bound it. Seats append to the
    event stream only (the Valkey gateway admits ``XADD`` on their own
    tenant's stream); everything under ``handlers:`` is the platform's.

    =========================================  ==========================================================
    Key                                        What it holds
    =========================================  ==========================================================
    ``{T}:events:stream``                      every triggerable event, appended by the publishing worker
    ``{T}:handlers:control``                   hash, handler id -> its control (paused, first seen,
                                               removed); durable through the change log
    ``{T}:handlers:queue:{id}:{project}``      list of one project's matched events waiting for a batch
    ``{T}:handlers:projects:{id}``             set of the projects whose queue holds events
    ``{T}:handlers:turn:{id}``                 the project whose queue gave the handler's last batch
    ``{T}:handlers:inflight:{id}``             hash, batch id -> a batch sent, settled from its stored outcome
    ``{T}:handlers:retry:{id}``                sorted set of failed batches, by when they are tried again
    ``{T}:handlers:dead:{id}``                 hash, batch id -> a batch that used its tries; durable
    ``{T}:handlers:seen:{id}``                 sorted set of the stream entries queued on the handler, by
                                               when; an entry re-read after a crash is not queued again
    ``{T}:handlers:stats:{id}``                hash of counters and the last delivery
    ``{T}:handlers:stats``                     hash of the tenant's counters (dropped past depth, ...)
    ``{T}:handlers:rate:{what}:{name}:{min}``  per-minute counters for the publish and invocation rates
    ``{T}:handlers:waking:{seat}``             set while delivery waits for a seat it asked to wake
    =========================================  ==========================================================

Dependencies:
    - motet.core.distributed.tenant_keys: tenant_key
    - motet.core.utils.env: env_int

Usage:
    from motet.core.event_handlers import keys
    keys.stream_key("acme")              # "acme:events:stream"
    keys.queue_key("acme", "shop:review", "sales")   # "acme:handlers:queue:shop:review:sales"

Notes:
    - Settings are read at call time, so a test or an operator's
      environment change takes effect on the next pass.
    - A queue key is never parsed: the projects with waiting events are
      read from ``handlers:projects:{id}`` (a handler id holds a colon).
"""

from __future__ import annotations

from typing import List

from motet.core.distributed.tenant_keys import tenant_key
from motet.core.utils.env import env_int

STREAM_LOGICAL = "events:stream"
HANDLERS_PREFIX = "handlers:"
CONTROL_LOGICAL = "handlers:control"
CHANGE_FAMILY = "handlers"
MATCH_GROUP = "event-match"


def stream_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, STREAM_LOGICAL)


def control_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, CONTROL_LOGICAL)


def queue_key(tenant_id: str, handler_id: str, project_id: str) -> str:
    """One project's queue of matched events for the handler."""
    return tenant_key(tenant_id, f"handlers:queue:{handler_id}:{project_id}")


def projects_key(tenant_id: str, handler_id: str) -> str:
    """The set of projects whose queue for the handler holds events."""
    return tenant_key(tenant_id, f"handlers:projects:{handler_id}")


def turn_key(tenant_id: str, handler_id: str) -> str:
    """The project whose queue gave the handler's last batch; the next batch is taken after it."""
    return tenant_key(tenant_id, f"handlers:turn:{handler_id}")


def inflight_key(tenant_id: str, handler_id: str) -> str:
    return tenant_key(tenant_id, f"handlers:inflight:{handler_id}")


def retry_key(tenant_id: str, handler_id: str) -> str:
    return tenant_key(tenant_id, f"handlers:retry:{handler_id}")


def dead_logical(handler_id: str) -> str:
    return f"handlers:dead:{handler_id}"


def dead_key(tenant_id: str, handler_id: str) -> str:
    return tenant_key(tenant_id, dead_logical(handler_id))


def seen_key(tenant_id: str, handler_id: str) -> str:
    return tenant_key(tenant_id, f"handlers:seen:{handler_id}")


def stats_key(tenant_id: str, handler_id: str) -> str:
    return tenant_key(tenant_id, f"handlers:stats:{handler_id}")


def waking_key(tenant_id: str, seat: str) -> str:
    """Set while delivery has asked for a seat (``SeatWake.key()``, e.g. ``bundle:shop``) to wake."""
    return tenant_key(tenant_id, f"{HANDLERS_PREFIX}waking:{seat}")


def tenant_stats_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, "handlers:stats")


def rate_key(tenant_id: str, what: str, name: str, minute: int) -> str:
    return tenant_key(tenant_id, f"handlers:rate:{what}:{name}:{int(minute)}")


# --- settings ---


def stream_maxlen() -> int:
    """How many entries a tenant's event stream keeps (approximate)."""
    return max(100, env_int("MOTET_EVENT_STREAM_MAXLEN", 20_000))


def max_depth() -> int:
    """Events deeper than this many handlers are dropped and counted."""
    return max(0, env_int("MOTET_EVENT_MAX_DEPTH", 3))


def publish_per_minute() -> int:
    """How many events one bundle's code may publish a minute before matching waits."""
    return max(1, env_int("MOTET_EVENT_PUBLISH_PER_MINUTE", 600))


def invoke_per_minute() -> int:
    """How many times one handler is invoked a minute before its events wait."""
    return max(1, env_int("MOTET_EVENT_INVOKE_PER_MINUTE", 60))


def seen_retention_seconds() -> int:
    """How long a handler remembers the stream entries it queued, so a re-read entry is queued once."""
    return max(60, env_int("MOTET_EVENT_SEEN_RETENTION_SECONDS", 3600))


def attempts() -> int:
    """How many tries a batch gets before it goes to the dead letter."""
    return max(1, env_int("MOTET_EVENT_HANDLER_ATTEMPTS", 3))


def retry_delays() -> List[float]:
    """The waits before the second, third, ... try (``MOTET_EVENT_RETRY_SECONDS``, default 30,120)."""
    import os

    raw = (os.getenv("MOTET_EVENT_RETRY_SECONDS") or "30,120").split(",")
    delays = []
    for part in raw:
        try:
            delays.append(max(0.0, float(part.strip())))
        except ValueError:
            continue
    return delays or [30.0, 120.0]


def retry_delay(attempt: int) -> float:
    """The wait after try ``attempt`` failed (the last delay repeats)."""
    delays = retry_delays()
    return delays[min(max(attempt, 1), len(delays)) - 1]


def handler_timeout_seconds() -> int:
    """How long one handler invocation may run."""
    return max(5, env_int("MOTET_EVENT_HANDLER_TIMEOUT_SECONDS", 120))


def queue_max() -> int:
    """How many matched events one project's queue for a handler holds waiting; older ones are dropped."""
    return max(10, env_int("MOTET_EVENT_QUEUE_MAX", 10_000))


def removed_retention_days() -> int:
    """How many days a removed handler's counters and dead letter are kept after it leaves the tenant."""
    return max(0, env_int("MOTET_EVENT_REMOVED_RETENTION_DAYS", 30))


def dead_letter_max() -> int:
    """How many dead batches a handler keeps."""
    return max(1, env_int("MOTET_EVENT_DEAD_LETTER_MAX", 1_000))


def deliveries_per_pass() -> int:
    """How many deliveries one match pass starts at most (they take the platform's control lane)."""
    return max(1, env_int("MOTET_EVENT_DELIVERIES_PER_PASS", 32))


def match_per_tenant() -> int:
    """How many stream entries one pass reads for one tenant."""
    return max(1, env_int("MOTET_EVENT_MATCH_PER_TENANT", 5_000))


__all__ = [
    "HANDLERS_PREFIX",
    "CHANGE_FAMILY",
    "CONTROL_LOGICAL",
    "MATCH_GROUP",
    "STREAM_LOGICAL",
    "attempts",
    "control_key",
    "dead_key",
    "dead_letter_max",
    "dead_logical",
    "deliveries_per_pass",
    "handler_timeout_seconds",
    "inflight_key",
    "invoke_per_minute",
    "match_per_tenant",
    "max_depth",
    "projects_key",
    "publish_per_minute",
    "queue_key",
    "queue_max",
    "rate_key",
    "removed_retention_days",
    "retry_delay",
    "retry_delays",
    "retry_key",
    "stats_key",
    "stream_key",
    "stream_maxlen",
    "tenant_stats_key",
    "turn_key",
]
