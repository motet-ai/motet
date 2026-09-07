"""
Motet - Taskiq App

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-07

Description:
    Command-transport broker. Every ``motet.do`` / ``join`` / ``apply``
    enqueue is a Taskiq kick onto ``worker.{worker_id}`` (or a shared
    queue). Workers consume Valkey streams. Product wait stays Motet
    ``cmd:outcome`` + BLPOP, not Taskiq result backend. Sync kick waits
    yield the Taskiq loop on a command portal; ``join`` / ``apply`` /
    ``dispatch`` issue N ``kiq``s in one kick-loop gather.

Dependencies:
    - taskiq: Async broker, middleware, scheduler, worker CLI
    - taskiq-redis: RedisStreamBroker (Valkey-compatible Redis protocol)
    - motet.core.constants: PROCESS_COMMAND_TASK name
    - motet.core.workers.sync_portal: portal yield while a kick XADD runs

Usage:
    from motet.core.workers.taskiq_app import broker, enqueue_process_command

    task_id = enqueue_process_command(command_data, queue_name="worker.cloud_worker1")

    # Worker:
    #   taskiq worker motet.core.workers.taskiq_app:broker --workers 1 --max-async-tasks 1000
    # Scheduler:
    #   taskiq scheduler motet.core.workers.taskiq_app:scheduler

Notes:
    - taskiq-valkey is not on PyPI; taskiq-redis talks Redis protocol to Valkey
    - Kick uses the ``queue_name`` label; listen adds ``worker.{id}`` at worker startup
    - Sync kicks run on a dedicated publisher loop so FastAPI / ``run_async_safe``
      cannot close the Redis connection pool after the first enqueue
    - On a command portal the kick wait is ``asyncio.wrap_future`` via
      ``portal_await``; off-portal stays ``Future.result()``
    - Listen broker and kick broker are separate instances (worker listen stays put)
    - Do not convert the SDK to ``await motet.do`` here
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import socket
import ssl
import uuid
from typing import Any, Awaitable, Dict, List, Optional, Tuple, TypeVar
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import structlog
from taskiq import TaskiqEvents, TaskiqScheduler, TaskiqState
from taskiq.abc.middleware import TaskiqMiddleware
from taskiq.message import TaskiqMessage
from taskiq.result import TaskiqResult
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_redis import RedisStreamBroker

from motet.core.constants import DEFAULT_REDIS_URL, PROCESS_COMMAND_TASK
from motet.core.workers.concurrency_primitives import (
    WorkerEvent,
    WorkerLock,
    WorkerThread,
)

logger = structlog.get_logger(__name__)

SHARED_QUEUE_NAMES: tuple[str, ...] = (
    "default",
    "worker_management",
    "event_delivery",
    "command_processing",
)

_T = TypeVar("_T")

_transport_task_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "motet_transport_task_id", default=""
)
_kick_loop: Optional[asyncio.AbstractEventLoop] = None
_kick_loop_ready = WorkerEvent()
_kick_loop_lock = WorkerLock()
_kick_loop_started: bool = False
_kick_broker: Optional[RedisStreamBroker] = None
_kick_broker_started: bool = False
_kick_broker_start_lock: Optional[asyncio.Lock] = None


def current_transport_task_id() -> str:
    """Taskiq task id for the in-flight command (ADR-0131 waiter id)."""
    return _transport_task_id.get()


def resolve_broker_url() -> str:
    """Broker URL without ssl_cert_reqs query (redis-py from_url rejects CERT_NONE)."""
    return broker_connect_args()[0]


def broker_connect_args() -> Tuple[str, Dict[str, Any]]:
    """URL plus redis-py SSL kwargs for ``RedisStreamBroker``.

    Compose may ship ``MOTET_REDIS_URL=rediss://...?ssl_cert_reqs=CERT_NONE``.
    taskiq-redis passes that string into redis-py, which only accepts
    ``ssl.CERT_*`` or ``none`` / ``optional`` / ``required``.
    """
    raw = (
        os.getenv("MOTET_TASKIQ_BROKER_URL")
        or os.getenv("MOTET_REDIS_URL")
        or DEFAULT_REDIS_URL
    )
    parsed = urlparse(raw)
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if k.lower() != "ssl_cert_reqs"]
    clean = urlunparse(parsed._replace(query=urlencode(query)))
    kwargs: Dict[str, Any] = {}
    if clean.startswith("rediss://"):
        cert_reqs = (os.getenv("MOTET_REDIS_SSL_CERT_REQS") or "none").upper()
        if cert_reqs in ("NONE", "CERT_NONE"):
            kwargs["ssl_cert_reqs"] = ssl.CERT_NONE
            kwargs["ssl_check_hostname"] = False
        elif cert_reqs in ("OPTIONAL", "CERT_OPTIONAL"):
            kwargs["ssl_cert_reqs"] = ssl.CERT_OPTIONAL
        elif cert_reqs in ("REQUIRED", "CERT_REQUIRED"):
            kwargs["ssl_cert_reqs"] = ssl.CERT_REQUIRED
        ca_path = os.getenv("MOTET_REDIS_CA_CERT")
        if ca_path:
            kwargs["ssl_ca_certs"] = ca_path
    return clean, kwargs


class TransportTaskIdMiddleware(TaskiqMiddleware):
    """Expose Taskiq ``task_id`` to sync command bodies and wake waiters."""

    async def pre_execute(self, message: TaskiqMessage) -> TaskiqMessage:
        _transport_task_id.set(message.task_id)
        return message

    async def post_execute(
        self, message: TaskiqMessage, result: TaskiqResult[Any]
    ) -> None:
        # Continuation: a suspended slice ends without an outcome on purpose.
        # The resume slice reuses this waiter id; the slice that completes
        # the command persists and wakes. Synthesizing a failure here would
        # wake the parked parent with a bogus error.
        return_value = getattr(result, "return_value", None)
        if (
            isinstance(return_value, dict)
            and return_value.get("status") == "suspended"
        ):
            logger.debug(
                "command_result_wake_skipped_suspended_slice",
                task_id=message.task_id,
                command_id=return_value.get("command_id"),
                resume_epoch=return_value.get("resume_epoch"),
            )
            return
        self._wake(message, state="SUCCESS" if not result.is_err else "FAILURE")

    async def on_error(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
        exception: BaseException,
    ) -> None:
        self._wake(message, state="FAILURE")

    def _wake(self, message: TaskiqMessage, *, state: str) -> None:
        if message.task_name != PROCESS_COMMAND_TASK:
            return
        try:
            from motet.core.workers.command_tasks import (
                _command_identity_from_process_args,
                _persist_missing_wait_outcome,
            )

            identity = _command_identity_from_process_args(message.args)
            if identity is None:
                logger.warning(
                    "command_result_wake_skipped_no_identity",
                    task_id=message.task_id,
                    state=state,
                )
                return
            _persist_missing_wait_outcome(
                identity=identity,
                waiter_id=message.task_id,
                state=state,
            )
        except Exception as e:
            logger.warning(
                "command_result_wake_signal_failed",
                task_id=message.task_id,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )


def _build_broker() -> RedisStreamBroker:
    consumer_name = (
        os.environ.get("MOTET_WORKER_ID") or socket.gethostname() or "motet"
    )
    url, ssl_kwargs = broker_connect_args()
    built = RedisStreamBroker(
        url=url,
        queue_name="command_processing",
        consumer_group_name="motet",
        consumer_name=str(consumer_name),
        **ssl_kwargs,
    )
    built.add_middlewares(TransportTaskIdMiddleware())
    return built


broker = _build_broker()
scheduler = TaskiqScheduler(broker=broker, sources=[LabelScheduleSource(broker)])


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def _on_worker_startup(_state: TaskiqState) -> None:
    """Bind per-worker stream + shared queues, then run Motet worker boot."""
    os.environ.setdefault("MOTET_WORKER_POOL", "asyncio")
    from motet.core.workers.worker_utils import get_worker_id

    worker_id = get_worker_id()
    broker.queue_name = f"worker.{worker_id}"
    broker.additional_streams = {name: ">" for name in SHARED_QUEUE_NAMES}
    await broker._declare_consumer_group()

    from motet.core.workers.worker_boot import (
        cleanup_redis_on_worker_startup,
        initialize_worker_unified,
    )

    cleanup_redis_on_worker_startup()
    initialize_worker_unified()
    from motet.core.workers.loop_watchdog import start_loop_watchdog
    from motet.core.workers.sync_portal import bundle_thread_pool_size

    await start_loop_watchdog()
    logger.info(
        "taskiq_worker_startup",
        worker_id=worker_id,
        listen_queue=broker.queue_name,
        shared_queues=list(SHARED_QUEUE_NAMES),
        bundle_thread_pool=bundle_thread_pool_size(),
    )


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def _on_worker_shutdown(_state: TaskiqState) -> None:
    from motet.core.workers.parent_coordinator import shutdown_parent_coordination
    from motet.core.workers.worker_utils import get_worker_id

    worker_id = get_worker_id()
    from motet.core.workers.loop_watchdog import stop_loop_watchdog

    stop_loop_watchdog()
    shutdown_parent_coordination(worker_id)
    logger.info("taskiq_worker_shutdown", worker_id=worker_id)


def _kick_loop_main() -> None:
    """Long-lived loop for publisher XADD. Must not be closed between kicks."""
    global _kick_loop, _kick_broker_start_lock
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _kick_loop = loop
    _kick_broker_start_lock = asyncio.Lock()
    _kick_loop_ready.set()
    loop.run_forever()


def _ensure_kick_loop() -> asyncio.AbstractEventLoop:
    """Start the publisher thread once; reuse it for every sync kick."""
    global _kick_loop_started
    with _kick_loop_lock:
        if not _kick_loop_started:
            _kick_loop_started = True
            WorkerThread(target=_kick_loop_main, daemon=True).start()
    if not _kick_loop_ready.wait(timeout=10):
        raise RuntimeError("Taskiq publisher loop failed to start")
    if _kick_loop is None:
        raise RuntimeError("Taskiq publisher loop started without an event loop")
    return _kick_loop


def _run_on_kick_loop(coro: Awaitable[_T], *, timeout: float = 30.0) -> _T:
    """Await ``coro`` on the publisher loop from sync callers.

    On a command portal the wait is ``asyncio.wrap_future`` so the Taskiq
    loop keeps running other parked commands. Off-portal stays
    ``Future.result()``. A timed-out waiter does not abort an in-flight
    XADD (same as ``Future.result`` timeout).
    """
    from motet.core.workers.sync_portal import has_command_portal, portal_await

    loop = _ensure_kick_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)  # type: ignore[arg-type]
    if has_command_portal():
        async def _wait() -> _T:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)

        return portal_await(_wait())
    return future.result(timeout=timeout)


def _get_kick_broker() -> RedisStreamBroker:
    """Publisher-only broker so worker listen pools stay on the Taskiq loop."""
    global _kick_broker
    if _kick_broker is None:
        _kick_broker = _build_broker()
    return _kick_broker


async def ensure_kick_broker_started() -> None:
    """Idempotent startup for the publisher broker (API, nested ``motet.do``).

    A kick-loop gather of first-ever ``kiq``s can race the started flag
    (the first ``await startup()`` yields). The lock is created on the
    kick loop; callers on another loop (API) start without it.
    """
    global _kick_broker_started
    if _kick_broker_started:
        return
    lock = _kick_broker_start_lock
    if lock is not None:
        async with lock:
            if _kick_broker_started:
                return
            await _get_kick_broker().startup()
            _kick_broker_started = True
        return
    await _get_kick_broker().startup()
    _kick_broker_started = True


async def kick_process_command(
    command_data: str,
    *,
    queue_name: str,
    task_id: str,
) -> None:
    """Async kick of ``imf.commands.process`` onto ``queue_name``."""
    from motet.core.workers.command_tasks import process_distributed_command

    await ensure_kick_broker_started()
    try:
        await (
            process_distributed_command.kicker()
            .with_broker(_get_kick_broker())
            .with_task_id(task_id)
            .with_labels(queue_name=queue_name)
            .kiq(command_data)
        )
    except Exception as e:
        cause = e.__cause__ or e.__context__
        logger.error(
            "taskiq_kick_failed",
            queue_name=queue_name,
            task_id=task_id,
            error=str(e),
            cause=str(cause) if cause else None,
            cause_type=type(cause).__name__ if cause else None,
            exc_info=True,
        )
        raise


def enqueue_process_command(
    command_data: str,
    *,
    queue_name: str,
    task_id: Optional[str] = None,
) -> str:
    """Sync kick used by communicator / gather / dispatch. Returns waiter id."""
    waiter_id = (task_id or "").strip() or str(uuid.uuid4())
    _run_on_kick_loop(
        kick_process_command(
            command_data, queue_name=queue_name, task_id=waiter_id
        )
    )
    return waiter_id


def enqueue_named_task(
    task: Any,
    *args: Any,
    queue_name: str,
    task_id: Optional[str] = None,
    **kwargs: Any,
) -> str:
    """Sync kick for named schedule / worker-management tasks."""
    waiter_id = (task_id or "").strip() or str(uuid.uuid4())

    async def _kick() -> None:
        await ensure_kick_broker_started()
        kicker = (
            task.kicker()
            .with_broker(_get_kick_broker())
            .with_task_id(waiter_id)
            .with_labels(queue_name=queue_name)
        )
        await kicker.kiq(*args, **kwargs)

    _run_on_kick_loop(_kick())
    return waiter_id


def enqueue_process_commands(jobs: List[Dict[str, str]]) -> List[str]:
    """Fan-out ``imf.commands.process`` without a parked group. Returns waiter ids.

    One kick-loop hop runs N ``kiq``s concurrently. Empty ``jobs`` is a
    no-op and does not start the publisher loop.
    """
    prepared: List[Tuple[str, str, str]] = []
    for job in jobs:
        waiter_id = (job.get("task_id") or "").strip() or str(uuid.uuid4())
        prepared.append(
            (
                job["command_data"],
                job.get("queue_name") or "command_processing",
                waiter_id,
            )
        )

    async def _all() -> None:
        await asyncio.gather(
            *[
                kick_process_command(data, queue_name=queue, task_id=wid)
                for data, queue, wid in prepared
            ]
        )

    if prepared:
        _run_on_kick_loop(_all())
    return [wid for _, _, wid in prepared]


def _register_tasks() -> None:
    """Import task modules so ``@broker.task`` registers with this broker."""
    from motet.core.workers import command_tasks as _command_tasks  # noqa: F401
    from motet.core.workers import schedule_tasks as _schedule_tasks  # noqa: F401
    from motet.core.workers import worker_tasks as _worker_tasks  # noqa: F401


_register_tasks()
