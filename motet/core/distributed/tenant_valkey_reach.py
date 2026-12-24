"""
Motet - Tenant Valkey reach: an organization whose Valkey does not answer holds up no one else

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    A platform process works through every tenant in turn: the roster
    publish, the event matcher, the idle sweep, the catalog projections and
    the other jobs. When one tenant's Valkey does not answer (its host is
    down, its gateway is, its guest died), a plain read of it waits out the
    client's timeouts and retries, 20 s to two minutes, then raises. This
    module makes that read fail at once and says when a pass may go on
    without the tenant.

    **Failing at once** (``require``, called by ``PlaneRouter.url_of`` for
    every key of a tenant whose work this is not): the address the
    tenant's Valkey is reached at (its host's gateway) takes a TCP
    connection within ``PROBE_TIMEOUT_S``, or the read raises
    ``TenantValkeyUnreachable`` without being sent. One verdict serves
    every tenant behind that address, for a few seconds.

    **Going on without the tenant** (``unreachable``, asked by
    ``tenant_valkey_sleep.skipped_tenant``): a failed read is the tenant's
    Valkey not answering when ``require`` refused it, or when a ``PING``
    sent now gets no answer either. A tenant found silent that way (its
    gateway is up and its Valkey is not) is refused by ``require`` too,
    until a ``PING`` is answered. A failure of a tenant whose Valkey
    answers is a failure of the pass, as before.

    A tenant's own work (``tenant_valkey_sleep.waking``) is never refused
    here: it waits on its own Valkey and reports its own error.

    An unreachable tenant is not a sleeping one. A sleeping tenant runs no
    worker; an unreachable one may, so nothing may be removed because it
    could not be read.

Dependencies:
    - redis: the ``PING`` and the error the refusal is a kind of
    - motet.core.distributed.plane_router: the URL of a tenant's Valkey
    - motet.core.distributed.tenant_valkey_sleep: whose work this is
    - motet.core.workers.concurrency_primitives: one probe of an address at a time

Usage:
    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant

    for tenant_id in tenants:
        try:
            read(tenant_id)
        except Exception as exc:
            if not skipped_tenant(exc, what="my_pass", tenant_id=tenant_id):
                raise

Notes:
    - Verdicts are this process's own. Nothing is probed until a pass reads
      a tenant, and an async client only reads the verdicts it finds: a
      probe would block its event loop.
    - A guest that hangs with its gateway up is found by the read that
      waits for it; the passes after that one are refused at once.
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Tuple
from urllib.parse import urlsplit

import redis
import structlog

from motet.core.valkey_gateway.planes import tenant_segment

logger = structlog.get_logger(__name__)

#: How long a probe waits: long enough for one lost packet to be sent again.
PROBE_TIMEOUT_S = 2.0
#: How long an address that answered is not asked again: short, since a read sent to one that died since waits out
#: the client's timeouts, and asking takes under a millisecond.
ANSWERS_SECONDS = 1.0
#: How long one that did not is not asked again: at least this, and this many times what asking took, so a
#: gateway that restarts (it refuses at once) is found again as it comes up, and a dead host costs little.
SILENT_SECONDS = 0.5
SILENT_PER_PROBE = 5.0
#: A pass that runs every few seconds names a tenant it leaves out this often.
SKIP_LOG_SECONDS = 60.0


class TenantValkeyUnreachable(redis.exceptions.ConnectionError):
    """A tenant's Valkey does not answer: this read, which is not the tenant's own work, was not sent to it."""


@dataclass
class _Verdict:
    """Whether an address or a tenant's Valkey answered, and until when that stands."""

    answers: bool
    until: float


_VERDICTS: Dict[str, _Verdict] = {}
_LOCKS: Dict[str, Any] = {}
_SKIPS_LOGGED: Dict[Tuple[str, str], float] = {}


def _address(url: str) -> Tuple[str, int]:
    parts = urlsplit(url)
    return parts.hostname or "localhost", parts.port or 6379


def _connects(url: str) -> bool:
    try:
        socket.create_connection(_address(url), timeout=PROBE_TIMEOUT_S).close()
        return True
    except OSError:
        return False


def ping(url: str, timeout_s: float = PROBE_TIMEOUT_S) -> None:
    """One ``PING`` to the Valkey at ``url``, never sent again; raises when it is not answered within ``timeout_s``."""
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    client = redis.Redis.from_url(url, socket_timeout=timeout_s, socket_connect_timeout=timeout_s,
                                  retry=Retry(NoBackoff(), 0))
    try:
        client.ping()
    finally:
        client.close()


def _pings(url: str) -> bool:
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

    try:
        ping(url)
        return True
    except (redis.exceptions.RedisError, OSError) as exc:
        return is_asleep_error(exc)  # its gateway answers for it


def _judge(name: str, probe: Callable[[], bool], **facts: Any) -> bool:
    """``name``'s verdict, probed again when the last one ran out. One thread probes; the others wait for it, or go by
    the last verdict when that was silence."""
    held = _VERDICTS.get(name)
    if held is not None and time.monotonic() < held.until:
        return held.answers
    from motet.core.workers.concurrency_primitives import WorkerLock  # at use: the workers package imports the router

    lock = _LOCKS.setdefault(name, WorkerLock())
    if not lock.acquire(blocking=held is None or held.answers):
        return False
    try:
        now_held = _VERDICTS.get(name)
        if now_held is not None and time.monotonic() < now_held.until:
            return now_held.answers
        began = time.monotonic()
        answers = probe()
        _record(name, answers, took=time.monotonic() - began, **facts)
        return answers
    finally:
        lock.release()


def _record(name: str, answers: bool, *, took: float, **facts: Any) -> None:
    held = _VERDICTS.get(name)
    stands = ANSWERS_SECONDS if answers else max(SILENT_SECONDS, SILENT_PER_PROBE * took)
    _VERDICTS[name] = _Verdict(answers, time.monotonic() + stands)
    if not answers and (held is None or held.answers):
        logger.warning("tenant_valkey_unreachable", **facts,
                       note="passes over every tenant go on without the tenants behind it")
    elif answers and held is not None and not held.answers:
        logger.info("tenant_valkey_reachable_again", **facts)


def _address_name(url: str) -> str:
    host, port = _address(url)
    return f"{host}:{port}"


def _checked(tenant_id: str) -> bool:
    """Whether reads of ``tenant_id`` made here are checked: a tenant plane this process finds by the map, for work
    that is not the tenant's. A test instance is not, nor a seat (its one URL is its gateway's), nor a gateway (it
    resolves its own guests)."""
    from motet.core.distributed import plane_router
    from motet.core.distributed.tenant_valkey_sleep import wakes_for

    return bool(tenant_segment(tenant_id)) and plane_router.finds_tenants_by_map() and not wakes_for(tenant_id)


def address_answers(url: str) -> bool:
    """Whether the address of ``url`` takes connections (its verdict, or a probe)."""
    address = _address_name(url)
    return _judge(address, lambda: _connects(url), address=address)


def require(tenant_id: str, url: str, *, probe: bool = True) -> None:
    """Raise ``TenantValkeyUnreachable`` when ``tenant_id``'s Valkey, at ``url``, is known or found not to answer.

    ``probe=False`` (an async client) goes by the verdicts that stand.
    """
    if not _checked(tenant_id):
        return
    address, tenant = _address_name(url), f"tenant:{tenant_id}"
    if probe:
        up = address_answers(url)
        if up and tenant in _VERDICTS:  # found silent behind a gateway that answers: asked until it does
            up = _judge(tenant, lambda: _pings(url), tenant_id=tenant_id, address=address)
            if up:
                _VERDICTS.pop(tenant, None)
    else:
        up = not (_stands_silent(address) or _stands_silent(tenant))
    if not up:
        raise TenantValkeyUnreachable(f"tenant {tenant_id!r}'s Valkey at {address} does not answer")


def _stands_silent(name: str) -> bool:
    held = _VERDICTS.get(name)
    return held is not None and not held.answers and time.monotonic() < held.until


def unreachable(exc: BaseException, tenant_id: str) -> bool:
    """Whether ``exc``, from a read of ``tenant_id``, is its Valkey not answering, for work that is not the tenant's.

    A read ``require`` refused is. For any other error the Valkey is asked
    now: one that answers makes ``exc`` a failure to report. False where
    reads are not checked (``_checked``) and when the Valkey's address
    cannot be read.
    """
    from motet.core.distributed import plane_router
    from motet.core.distributed.tenant_valkey_sleep import sweeping

    if not _checked(tenant_id):
        return False
    if isinstance(exc, TenantValkeyUnreachable):
        return True
    try:
        with sweeping():
            url = plane_router.tenant_valkey_url(tenant_id)
    except Exception as unread:
        logger.warning("tenant_valkey_address_unread", tenant_id=tenant_id, error=str(unread),
                       error_type=type(unread).__name__)
        return False
    began = time.monotonic()
    if _pings(url):
        return False
    _record(f"tenant:{tenant_id}", False, took=time.monotonic() - began, tenant_id=tenant_id,
            address=_address_name(url))
    return True


def log_skip(what: str, tenant_id: str, exc: BaseException) -> None:
    """Say that the pass ``what`` left ``tenant_id`` out, at most every ``SKIP_LOG_SECONDS`` for the two."""
    now = time.monotonic()
    if now - _SKIPS_LOGGED.get((what, tenant_id), -SKIP_LOG_SECONDS) < SKIP_LOG_SECONDS:
        return
    _SKIPS_LOGGED[(what, tenant_id)] = now
    logger.warning("tenant_pass_skipped_unreachable", what=what, tenant_id=tenant_id, error=str(exc)[:200])


def forget() -> None:
    """Drop every verdict of this process (tests)."""
    _VERDICTS.clear()
    _LOCKS.clear()
    _SKIPS_LOGGED.clear()


__all__ = ["TenantValkeyUnreachable", "address_answers", "forget", "log_skip", "ping", "require", "unreachable"]
