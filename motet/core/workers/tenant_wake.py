"""
Motet - Wake a tenant's seats on demand

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03


Description:
    The wake side of the idle policy (``tenant_idle`` is the release side).
    Routing for a provisioned tenant is fail-closed: a command for a tenant
    with no ready seat gets "No workers passed filtering" and nothing is
    enqueued. The invoker treats that routing failure, for a product tenant
    whose compute domain is enforced, as demand: it dispatches
    ``core.ensure_tenant_seat`` to the lifecycle worker (under the platform
    tenant from a fleet process, under its own tenant from a seat), which
    blocks until a seat is ready and assigned, then drops the
    router's worker cache and dispatches the original command once more.
    The caller waits through the wake (seconds on Firecracker, a cold
    container start on Docker) instead of failing.

    Which seat wakes follows from the command's component (``seat_to_wake``,
    ``components.wake_kind``): a ``bundle:<id>`` command or tool call wakes
    that bundle's seat (``core.ensure_bundle_seat``), a ``core.media``
    command the tenant's media seat (``core.ensure_media_seat``), and
    ``core`` or ``mcp`` work the tenant's Core seat. A component no seat
    kind serves on demand (``platform``, ``core.device``, ``runtime``)
    wakes nothing.

    ``request_wake`` sends the same ensure without waiting (the invoker's
    ``send``), for a caller that holds work back and routes again later:
    the event handler delivery pass.

    What never wakes: a pinned dispatch (``target_worker_id``), platform and
    system tenants, the lifecycle commands themselves, and any failure that
    is not a routing failure.

Dependencies:
    - motet.core.tenancy.tenant_domains: ``tenant_domain_is_enforced`` and
      the reserved platform/system domain ids
    - motet.core.commands.builtin.tenancy: the ``core.ensure_tenant_seat``
      ``core.ensure_bundle_seat`` and ``core.ensure_media_seat`` factories and their data
    - motet.core.workers.components: the command's component and the seat kind that serves it
    - motet.core.workers.worker_utils / invoker_context: the lifecycle
      worker id and the identity context the wake is dispatched outside of
    - structlog: wake timing and outcome

Usage:
    from motet.core.workers.tenant_wake import SeatWake, request_wake, seat_to_wake, should_wake_for, wake_tenant
    seat = seat_to_wake(command)
    if seat and should_wake_for(tenant_id=tid, target_worker_id=None, error=err, command_type=ct):
        wake_tenant(tid, dispatch=invoker.execute_command, seat=seat)
    request_wake(tid, send=invoker.send, seat=SeatWake("bundle", "shop"))   # no wait

Notes:
    - MOTET_TENANT_WAKE_ON_DEMAND=0 turns the hook off (the routing failure
      surfaces unchanged). MOTET_TENANT_WAKE_TIMEOUT_SECONDS bounds one
      wake (default 180); the ensure itself waits for readiness on the
      lifecycle worker.
    - The wake is one attempt per dispatch; a lifecycle worker busy with
      the release that emptied the tenant is retried briefly. If the seat
      is still not routable afterwards the original error is raised.
    - An ensure that ran and answered an error envelope fails the wake
      (``WakeFailedError`` with the ensure's own error, which the invoker
      raises as ``tenant_wake_failed``), never a wake that "succeeded"
      with no seat.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator, NamedTuple, Optional

import structlog
from motet.core.utils.env import env_flag, env_int
from motet.core.workers.concurrency_primitives import worker_sleep
from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id

logger = structlog.get_logger(__name__)

WAKE_ENV = "MOTET_TENANT_WAKE_ON_DEMAND"
WAKE_TIMEOUT_ENV = "MOTET_TENANT_WAKE_TIMEOUT_SECONDS"
DEFAULT_WAKE_TIMEOUT_SECONDS = 180
# The wake is pinned at the lifecycle worker, and that worker may be busy for
# a few seconds with the very release that emptied the tenant (dev-ec2,
# 2026-09-22: a wake 0.1 s after a release died on its ReadinessFilter).
# Retry that one failure briefly instead of surfacing "no workers".
WAKE_DISPATCH_ATTEMPTS = 6
WAKE_DISPATCH_RETRY_SECONDS = 3.0

# What the executor says when routing, not execution, failed.
_ROUTING_FAILURE_MARKERS = ("No workers", "No suitable workers", "TenantDomainFilter")
# Commands that must never trigger a wake of the tenant they name: they are
# the wake, or they run on the lifecycle worker under a platform envelope.
_NEVER_WAKE_COMMAND_PREFIXES = ("core.ensure_", "core.release_", "core.claim_tenant_worker", "core.provision_tenant")


def wake_enabled() -> bool:
    return env_flag(WAKE_ENV, default=True)


def wake_timeout_seconds() -> int:
    return max(30, env_int(WAKE_TIMEOUT_ENV, DEFAULT_WAKE_TIMEOUT_SECONDS))


def is_routing_failure(error: str) -> bool:
    text = str(error or "")
    return any(marker in text for marker in _ROUTING_FAILURE_MARKERS)


def should_wake_for(*, tenant_id: str, target_worker_id: Any, error: str, command_type: str = "") -> bool:
    """Whether a failed dispatch is demand for a released tenant's seats."""
    if not wake_enabled() or target_worker_id:
        return False
    tid = normalize_tenant_id(tenant_id)
    if not tid:
        return False
    from motet.core.tenancy.tenant_domains import _RESERVED_DOMAIN_IDS, tenant_domain_is_enforced

    if tid in _RESERVED_DOMAIN_IDS:
        return False
    if str(command_type or "").startswith(_NEVER_WAKE_COMMAND_PREFIXES):
        return False
    if not is_routing_failure(error):
        return False
    return bool(tenant_domain_is_enforced(tid))


def _lifecycle_worker_was_busy(exc: BaseException) -> bool:
    """A pinned dispatch that the router refused because the lifecycle worker itself was not accepting."""
    text = str(exc)
    return "ReadinessFilter" in text or ("No workers" in text and "TenantDomainFilter" not in text)


class SeatWake(NamedTuple):
    """The seat a wake starts: a seat kind (``components.KIND_*``) and, for a bundle seat, its bundle."""

    kind: str
    bundle_id: Optional[str] = None

    def key(self) -> str:
        """A stable name for the seat within its tenant: ``core``, ``media``, ``device_broker`` or ``bundle:<id>``."""
        return f"{self.kind}:{self.bundle_id}" if self.bundle_id else self.kind


def seat_to_wake(command: Any) -> Optional[SeatWake]:
    """The seat ``command`` needs when nothing serves it (its component's ``wake_kind``), else None."""
    from motet.core.workers.components import KIND_BUNDLE, bundle_of_component, command_component, wake_kind

    try:
        command_type = str(command.get_command_type() or "")
    except Exception:
        return None
    # The command's tenant's catalog: the platform dispatches for every tenant.
    component = command_component(command, command_type)
    kind = wake_kind(component)
    if kind is None:
        return None
    if kind == KIND_BUNDLE:
        return SeatWake(KIND_BUNDLE, bundle_of_component(component))
    return SeatWake(kind)


def wake_command(tenant_id: str, *, seat: SeatWake) -> Any:
    """The seat ensure that wakes ``seat`` for ``tenant_id``, pinned at the lifecycle worker.

    ``core.ensure_tenant_seat`` for a Core seat, ``core.ensure_bundle_seat``
    for a bundle's, ``core.ensure_media_seat`` for the media seat,
    ``core.ensure_device_broker_seat`` for the device broker. Built
    outside any identity context: the wake is control-plane work, not
    tenant code composing a child. A fleet process (the API, a platform
    member, the scheduler) sends it under the platform tenant, so its
    command keys and wakes are the platform's while the tenant may be
    asleep; a seat's wake stays under the seat's own tenant.
    """
    from motet.core.commands.builtin.tenancy import (
        ensure_bundle_seat,
        ensure_device_broker_seat,
        ensure_media_seat,
        ensure_tenant_seat,
    )
    from motet.core.commands.command_data_classes import (
        EnsureBundleSeatData,
        EnsureDeviceBrokerSeatData,
        EnsureMediaSeatData,
        EnsureTenantSeatData,
    )
    from motet.core.workers.components import KIND_BUNDLE, KIND_CORE, KIND_DEVICE_BROKER, KIND_MEDIA
    from motet.core.workers.worker_assignment import assigned_product_tenant_id
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    ensures = {
        KIND_CORE: (ensure_tenant_seat, EnsureTenantSeatData),
        KIND_BUNDLE: (ensure_bundle_seat, EnsureBundleSeatData),
        KIND_MEDIA: (ensure_media_seat, EnsureMediaSeatData),
        KIND_DEVICE_BROKER: (ensure_device_broker_seat, EnsureDeviceBrokerSeatData),
    }
    if seat.kind not in ensures:
        raise ValueError(f"no seat ensure wakes a {seat.kind!r} seat")
    ensure, data_class = ensures[seat.kind]
    tid = normalize_tenant_id(tenant_id)
    timeout = wake_timeout_seconds()
    task_id = str(uuid.uuid4())
    sender_tenant = tid if assigned_product_tenant_id() else PLATFORM_TENANT_ID
    common = dict(task_id=task_id, conversation_id=f"tenant-wake-{task_id}", tenant_id=sender_tenant,
                  target_worker_id=PLATFORM_TARGET, timeout_seconds=timeout + 30)
    which = {"bundle_id": seat.bundle_id} if seat.kind == KIND_BUNDLE else {}
    with _outside_identity_context():
        return ensure(
            data=data_class(tenant_id=tid, timeout_seconds=timeout, requested_by="wake_on_demand", **which),
            **common,
        )


@contextmanager
def _outside_identity_context() -> Iterator[None]:
    """Clear the current identity context for the block and put it back after."""
    from motet.core.workers.invoker_context import (
        clear_current_identity_context,
        get_current_identity_context,
        set_current_identity_context,
    )

    saved = get_current_identity_context()
    clear_current_identity_context()
    try:
        yield
    finally:
        if saved is not None:
            set_current_identity_context(saved)


def wake_tenant(tenant_id: str, *, dispatch: Callable[[Any, str], Any], seat: SeatWake) -> Any:
    """Dispatch a seat ensure for ``tenant_id`` to the lifecycle worker and wait for it.

    ``dispatch(command, target_worker_id)`` is the invoker's execute_command;
    it returns when the ensure has returned, i.e. when the seat is ready.
    An ensure that ran and answered an error (its transport completed, its
    envelope did not) raises ``WakeFailedError`` with the ensure's own error.
    """
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    tid = normalize_tenant_id(tenant_id)
    command = wake_command(tid, seat=seat)
    logger.info("tenant_wake_on_demand", tenant_id=tid, seat=seat.key(),
                lifecycle_worker_id=PLATFORM_TARGET, timeout_seconds=wake_timeout_seconds())
    with _outside_identity_context():
        for attempt in range(1, WAKE_DISPATCH_ATTEMPTS + 1):
            try:
                outcome = dispatch(command, PLATFORM_TARGET)
                break
            except Exception as exc:
                if attempt == WAKE_DISPATCH_ATTEMPTS or not _lifecycle_worker_was_busy(exc):
                    raise
                logger.info("tenant_wake_lifecycle_worker_busy", tenant_id=tid, attempt=attempt, error=str(exc)[:160])
                worker_sleep(WAKE_DISPATCH_RETRY_SECONDS)
    failure = _ensure_error(outcome)
    if failure is not None:
        raise WakeFailedError(f"{command.get_command_type()} failed: {failure[1]}", error_type=failure[0])
    return outcome


class WakeFailedError(RuntimeError):
    """The seat ensure ran and answered an error; ``detail`` is that error, ``error_type`` its type."""

    def __init__(self, detail: str, *, error_type: Optional[str] = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.error_type = error_type


def _ensure_error(outcome: Any) -> Optional[tuple]:
    """``(type, message)`` when the ensure's envelope is an error, else None.

    The invoker answers the worker's transport (``{"status": "completed",
    "result": <envelope>}``); a dispatch that returns the envelope itself is
    read the same way.
    """
    if not isinstance(outcome, dict):
        return None
    envelope = outcome.get("result") if isinstance(outcome.get("result"), dict) else outcome
    if str(envelope.get("status") or "") != "error":
        return None
    error = envelope.get("error")
    if isinstance(error, dict):
        return (error.get("type") or None), str(error.get("message") or "the ensure failed")
    return None, str(error or "the ensure failed")


def request_wake(tenant_id: str, *, send: Callable[[Any, str], Any], seat: SeatWake) -> str:
    """Send a seat ensure for ``tenant_id`` to the lifecycle worker without waiting; its command id.

    ``send(command, target_worker_id)`` is the invoker's ``send``. The
    ensure runs on the platform's wake lane; the caller learns the seat is
    up by routing again later, not from this call.
    """
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    tid = normalize_tenant_id(tenant_id)
    command = wake_command(tid, seat=seat)
    logger.info("tenant_wake_requested", tenant_id=tid, seat=seat.key(), command_id=command.command_id)
    with _outside_identity_context():
        send(command, PLATFORM_TARGET)
    return str(command.command_id)


__all__ = [
    "DEFAULT_WAKE_TIMEOUT_SECONDS",
    "WakeFailedError",
    "request_wake",
    "wake_command",
    "SeatWake",
    "seat_to_wake",
    "WAKE_ENV",
    "WAKE_TIMEOUT_ENV",
    "is_routing_failure",
    "should_wake_for",
    "wake_enabled",
    "wake_tenant",
    "wake_timeout_seconds",
]
