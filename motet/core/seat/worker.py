"""
Motet - Worker seat runtime: the Taskiq listen / hibernate / resume cycle

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15


Description:
    A worker seat is a Firecracker seat whose guest carries a Taskiq worker
    identity (``MOTET_WORKER_ID`` == the seat id). ``motet.core.seat.entry``
    boots the guest and dispatches here for the worker role; this module
    owns everything that only a worker does: broker binding, listen groups,
    the listen-until-hibernate loop, the tenant MCP watcher, retire and
    quiesce. A device broker seat's broker runs on the listen loop: started
    before the seat takes work and stopped before the loop closes
    (``motet.core.seat.device_broker``).

    ``_run_worker`` binds the broker and event bus to the injected
    endpoints (lazily: nothing connects), builds the worker context
    without touching Valkey, runs the wake's reconnect path against a
    loopback RESP server (``redis_warmup``: the client code's first run is
    paid before the cut), quiesces (the golden marker) and waits for the
    wake payload; the golden holds no Valkey credential. From then
    on each ``_listen_cycle`` reconnects, advertises the assignment,
    listens until ``hibernate.json``, stops the MCP watcher, retires the
    seat's readiness rows, quiesces and scrubs wake secrets for a
    tenant-colored snapshot, then waits for the next resume. Once a woken
    seat listens it adopts its tenant's discovery catalog as published now
    (a notice sent while it was parked never reached it) and restarts the
    MCP watcher, on a background thread. Every quiesce
    ends by collecting and freezing the Python heap, so a collection in the
    restored process does not walk (and fault in) the snapshot's objects.

Dependencies:
    - motet.core.seat.entry: broker / bus / memory rebinds (the memory
      store and the memory vector store, rebuilt on every wake), resume wait,
      secret scrub, hibernate arming and the loop watchdog
    - motet.core.workers.taskiq_app: the broker whose ``queue_name`` becomes
      ``worker.{worker_id}`` beside the shared queues
    - motet.core.distributed.snapshot_state: every registered
      snapshot-unsafe singleton dropped at quiesce
    - motet.core.seat.heap: the heap settled before each snapshot marker,
      and the ``GC_PAUSE`` console line
    - motet.core.workers.mcp_watcher / event_observer_manager /
      parent_coordinator: stopped before and restarted after a snapshot
    - taskiq_dependencies: the receiver graph prewarmed before the snapshot
    - motet.core.workers.own_work: the count of running commands the
      hibernate's finishing wait reads, and the mark that lets routing
      offer the leaving seat its own children

Usage:
    Dispatched by ``motet.core.seat.roles.WORKER`` (identity role ``""``):
    ``_worker_preload()`` in the golden, then ``_run_worker(identity)``.

Notes:
    - Markers: ``QUIESCED sockets_closed`` (golden), ``taskiq_worker_startup``
      (serving), ``TENANT_QUIESCED sockets_closed`` (after a claim).
    - ``HEAP_SETTLED`` is printed before ``QUIESCED sockets_closed``; the
      marker stays the last line of a quiesce. Both quiesce markers wait
      (bounded) for the queued console to write them before they are posted.
    - The listen consumer group starts at ``"0"`` so a command XADDed
      before XGROUP CREATE is still delivered; shared queues hit BUSYGROUP
      and are untouched. Groups are declared after the wake, never in the
      golden.
    - Connection-shaped listen errors (including ``BaseExceptionGroup``
      leaves) re-listen with backoff; anything else re-raises.
    - On ``hibernate.json`` the seat keeps listening until no command runs
      in it (``own_work``), so what its own commands send while it leaves
      routing runs here (routing offers a leaving seat its own children);
      then it stops listening and the receiver drains.
    - ``MOTET_FC_DRAIN_TIMEOUT`` bounds the whole drain on hibernate (the
      finishing wait and the receiver's drain together); a command still
      pending after it gets a failed outcome
      ("hibernated before the command finished") and is acknowledged, so its
      caller stops waiting and the stream never re-runs it.
    - A bundle seat loads its bundle after the first resume reconnect from
      the golden: it starts the bundle process and registers what it
      describes. After that, each wake listens on the session socket again
      and the process reconnects (``reopen_all``); the loaded bundles'
      ``on_wake`` hooks run after the resume reconnect, before the seat
      advertises and listens; ``on_hibernate`` hooks run when listening
      stops, before sockets close (``motet.core.bundles.lifecycle_hooks``).
      The session and its listener close with the other sockets at quiesce
      (a ``snapshot_state`` reset), after the process settled its heap.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, List

from motet.core.seat import entry as _entry  # noqa: F401  (module handle for tests)
from motet.core.seat.entry import (
    _DEFAULT_DRAIN_TIMEOUT_S,
    _LISTEN_RETRY_MAX_BACKOFF_S,
    _LISTEN_RETRY_RESET_AFTER_S,
    _arm_hibernate,
    _arm_loop_watchdog,
    _attach_memory_vector_store,
    _quiesce_summary,
    drop_page_cache_for_snapshot,
    _log,
    _mark,
    _new_post_restore_loop,
    _rebind_broker,
    _rebind_event_bus,
    _rebind_context_redis,
    _rebind_memory_store,
    _redacted,
    _restore_event_observers,
    _scrub_wake_secrets,
    _wait_resume,
)
from motet.core.seat.heap import arm_gc_pause_log, settle_heap_for_snapshot
from motet.core.utils.env import env_flag, env_float, env_int
from motet.core.workers import own_work
from motet.core.workers.concurrency_primitives import WorkerEvent


_saved_observers: List[Any] = []
# One event per observer thread started since the last quiesce, set once the
# thread has started its consumer (or failed to).
_observers_started: List[WorkerEvent] = []
# The longest a quiesce waits for the observer thread to start its consumer
# before the drop (after it, ``wait_dropped_consumer_closed`` has its own bound).
OBSERVER_START_WAIT_S = 1.2

# The hibernate's finishing wait: how often it reads the count of running
# commands, and how long the count stays at zero before listening stops.
_OWN_WORK_POLL_S = 0.05
_OWN_WORK_QUIET_S = 0.25


def _bind_listen_broker(worker_id: str) -> None:
    """Point the Taskiq broker at this seat and deliver from stream start.

    Group start ``"0"``, not the ``"$"`` default: a command XADDed to the
    seat's fresh stream before XGROUP CREATE must still be delivered (a
    ``"$"`` group silently skips it and the router waits out the full
    command timeout). Existing groups (shared queues) hit BUSYGROUP and
    are untouched.
    """
    from motet.core.workers.taskiq_app import broker, own_stream_name, shared_streams_for_this_worker

    broker.queue_name = own_stream_name(worker_id)
    # A seat (blank or claimed) reads only its own stream.
    broker.additional_streams = shared_streams_for_this_worker()
    broker.consumer_id = "0"


def _prewarm_receiver() -> None:
    """Run Taskiq Receiver inspect/graph work before the snapshot."""
    import inspect
    from typing import get_type_hints

    from taskiq_dependencies import DependencyGraph

    from motet.core.workers.taskiq_app import broker

    t0 = time.perf_counter()
    for task in broker.get_all_tasks().values():
        inspect.signature(task.original_func)
        get_type_hints(task.original_func)
        DependencyGraph(task.original_func)
    _log(f"RECEIVER_PREWARM seconds={time.perf_counter() - t0:.3f}")


def _boot_worker_graph() -> None:
    """Build the in-process worker context before the cut, touching no Valkey.

    The golden has no Valkey credential (through the gateway it could not
    authenticate), and its roster row, stream groups and threads would be
    for a throwaway id anyway: the seat registers, declares its groups and
    starts its threads after the wake, under its own id.
    """
    from motet.core.workers.worker_boot import warm_worker_unified

    warm_worker_unified()
    _prewarm_receiver()
    _prewarm_bundle_sync()
    _log("WORKER_GRAPH_READY")


def _prewarm_bundle_sync() -> None:
    """Import what the claim's bundle sync runs, before the snapshot, so a wake does not pay the imports."""
    t0 = time.perf_counter()
    import motet.core.bundles.bundle_registry  # noqa: F401
    import motet.core.bundles.hosted_proxies  # noqa: F401
    import motet.core.bundles.lifecycle_hooks  # noqa: F401
    import motet.core.bundles.registry_views  # noqa: F401
    import motet.core.bundles.tenant_proxies  # noqa: F401
    import motet.core.workers.worker_assignment  # noqa: F401

    _log(f"BUNDLE_SYNC_PREWARM seconds={time.perf_counter() - t0:.3f}")


def _warm_wake_path() -> None:
    """Run the wake's reconnect and stream-group declare against a loopback server.

    The golden sends nothing to Valkey, but the client code the wake runs
    builds one-time state on its first run; run here, that cost is paid
    before the cut instead of on the user's wait. The quiesce that follows
    drops every client this built (see ``redis_warmup``).
    """
    from motet.core.seat.redis_warmup import warm_redis_paths
    from motet.core.utils.async_helpers import run_async_safe
    from motet.core.workers.taskiq_app import broker
    from motet.core.workers.worker_utils import get_worker_id

    def _run() -> None:
        from motet.core.distributed.snapshot_state import reset_snapshot_unsafe

        # Clients built earlier hold the golden's (gateway) URL: drop them all
        # so every one the run builds points at the loopback.
        reset_snapshot_unsafe()
        _reconnect_after_resume()
        _bind_listen_broker(get_worker_id())
        run_async_safe(broker._declare_consumer_group())

    warm_redis_paths(_run, log=_log)


def _quiesce_sockets() -> None:
    """Close every socket and drop every registered snapshot-unsafe singleton.

    MotetStack and the worker context stay. The pools, clients and minted
    identities go through ``snapshot_state`` (each owning module registers
    its reset), so the next listen loop cannot reuse a TLS transport bound
    to the previous uvloop, dispatch into a dead socket, or share a minted
    id with a clone. The event observers come back on the wake.

    The heap is settled last (``settle_heap_for_snapshot``): a restored
    guest faults its memory in page by page, and a full collection over an
    unfrozen heap touches all of it with every thread stopped.
    """
    global _saved_observers
    from motet.core.distributed.snapshot_state import live_thread_names, reset_snapshot_unsafe
    from motet.core.workers.event_observer_manager import take_saved_observers, wait_dropped_consumer_closed
    from motet.core.workers.parent_coordinator import shutdown_parent_coordination
    from motet.core.workers.worker_utils import get_worker_id

    shutdown_parent_coordination(get_worker_id())
    # An observer thread still starting would open its pub/sub socket after
    # the drop: let it finish starting, so the drop stops a consumer that exists.
    while _observers_started:
        if not _observers_started.pop().wait(OBSERVER_START_WAIT_S):
            _log(f"OBSERVERS_START_TIMEOUT seconds={OBSERVER_START_WAIT_S:g}")
    dropped = reset_snapshot_unsafe()
    _saved_observers = take_saved_observers()
    _log(f"SNAPSHOT_UNSAFE_DROPPED {','.join(dropped) or '-'}")

    # The drop interrupted the observer's consumer; it closes its pub/sub
    # socket on its own loop. Wait for that, not for a fixed time.
    t0 = time.monotonic()
    closed = wait_dropped_consumer_closed()
    _log(f"{'OBSERVERS_CLOSED' if closed else 'OBSERVERS_CLOSE_TIMEOUT'} seconds={time.monotonic() - t0:.3f}")
    # A thread that touched Valkey during that wait reopened a client: drop it
    # again, so no socket reaches the snapshot, and name the threads.
    again = reset_snapshot_unsafe()
    if again:
        _log(f"SNAPSHOT_UNSAFE_REDROPPED {','.join(again)} threads={','.join(live_thread_names())}")
    settle_heap_for_snapshot(_log)
    drop_page_cache_for_snapshot()
    _mark("QUIESCED sockets_closed", snapshot=True)


def _start_observers_background() -> None:
    """Pub/sub is not on the command-listen path; do not block wake for it."""
    import asyncio
    import threading

    from motet.core.workers.event_observer_manager import start_event_observers

    started = WorkerEvent()
    _observers_started.append(started)

    def _run() -> None:
        try:
            _restore_event_observers(_saved_observers)
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(start_event_observers())
        finally:
            started.set()
        loop.run_forever()

    threading.Thread(
        target=_run, daemon=True, name=f"EventConsumer-{os.getpid()}"
    ).start()


def _reconnect_after_resume() -> None:
    """Rebuild Redis clients and parent threads. Context cache stays."""
    from motet.core.workers.parent_coordinator import resume_parent_coordination
    from motet.core.workers.worker_utils import get_worker_id

    t0 = time.perf_counter()
    _rebind_broker()
    _log(f"RECONNECT_BROKER seconds={time.perf_counter() - t0:.3f}")
    t1 = time.perf_counter()
    _rebind_event_bus()
    from motet.core.workers import events

    if events.global_bus._redis is not None:
        events.global_bus._redis.ping()
    _log(f"RECONNECT_REDIS seconds={time.perf_counter() - t1:.3f}")
    t2 = time.perf_counter()
    resume_parent_coordination(get_worker_id(), start_threads=False)
    _log(f"RECONNECT_PARENT seconds={time.perf_counter() - t2:.3f}")
    _rebind_memory_store()
    _attach_memory_vector_store()
    _rebind_context_redis()
    _log(f"RECONNECTED seconds={time.perf_counter() - t0:.3f}")


def _stop_mcp_for_snapshot() -> None:
    """Stop the MCP watcher so the snapshot has no live pubsub socket."""
    try:
        from motet.core.workers.mcp_watcher import stop_mcp_watcher

        stop_mcp_watcher()
        _log("MCP_WATCHER_STOPPED")
    except Exception as exc:
        _log(f"MCP_WATCHER_STOP_WARN {type(exc).__name__}: {exc}")
    # The MCP client (it mints its id once per process: two clones of one
    # snapshot shared a consumer group on dev-ec2) and the dispatch clients
    # go with the other snapshot-unsafe singletons in ``_quiesce_sockets``.


def _restart_mcp_after_resume() -> None:
    """Start the tenant MCP watcher again after a claimed-seat restore."""
    if not env_flag("MOTET_MCP_ENABLED"):
        return
    try:
        from motet.core.workers.worker_assignment import is_blank_pool_worker

        if is_blank_pool_worker():
            return
    except Exception:
        return
    from motet.core.workers.mcp_watcher import ensure_mcp_watcher_started
    from motet.core.workers.tasks import _worker_context_cache
    from motet.core.workers.worker_utils import get_worker_id

    ctx = _worker_context_cache.get(os.getpid()) or {}
    tool_registry = ctx.get("tool_registry")
    if tool_registry is None:
        _log("MCP_RESTART_SKIP no_tool_registry")
        return
    ensure_mcp_watcher_started(get_worker_id(), tool_registry)
    _log("MCP_WATCHER_RESTARTED")


def _adopt_catalog_after_wake() -> None:
    """Adopt the tenant's discovery catalog as published now.

    A ``discovery`` notice sent while the seat was parked never reached it,
    so the catalog it snapshotted may be stale (a bundle deployed meanwhile).
    One GET and a digest when nothing changed.
    """
    try:
        from motet.core.workers.tasks import reconcile_function_discovery
        from motet.core.workers.worker_utils import get_worker_id

        stats = reconcile_function_discovery(get_worker_id())
        _log(f"CATALOG_ADOPTED_AFTER_WAKE outcome={(stats or {}).get('outcome', 'no_store')}")
    except Exception as exc:
        _log(f"CATALOG_ADOPT_WARN {type(exc).__name__}: {exc}")


def _after_listening() -> None:
    """Background work once the seat takes commands: its catalog as published now, then the MCP watcher."""
    _adopt_catalog_after_wake()
    _restart_mcp_after_resume()


def _drain_timeout_s() -> float:
    """Seconds a hibernate waits for the seat's work: the finishing wait and the receiver's drain together."""
    value = env_float("MOTET_FC_DRAIN_TIMEOUT", _DEFAULT_DRAIN_TIMEOUT_S)
    return value if value > 0 else _DEFAULT_DRAIN_TIMEOUT_S


async def _finish_own_work_then_stop(
    hibernate_seen: Any, shutdown_event: Any, current: List[Any], budget_s: float,
) -> None:
    """After the host asks for a hibernate, keep listening until no command runs here, then stop listening.

    The seat has left routing, so what still reaches its stream is mostly
    what its own commands send (``WorkerRouter._own_leaving_seat``); while
    it listens they run here instead of waiting on a wake. Once the count
    of running commands has stayed at zero for ``_OWN_WORK_QUIET_S`` (a
    command that sent a child without waiting may have ended just before
    the child is read), listening stops. The receiver's own drain gets what
    is left of the budget, so the whole drain stays within
    ``MOTET_FC_DRAIN_TIMEOUT``. A seat with nothing running stops at once.
    Listening stops even when the wait itself fails, so the seat is still
    snapshotted rather than killed at the host's quiesce timeout.
    """
    import asyncio

    await hibernate_seen.wait()
    started = time.monotonic()
    deadline = started + budget_s
    try:
        running = own_work.running_commands()
        if running:
            _log(f"FINISHING_OWN_WORK running={running} budget_s={budget_s:g}")
            quiet_since = None
            while time.monotonic() < deadline:
                await asyncio.sleep(_OWN_WORK_POLL_S)
                now = time.monotonic()
                if own_work.running_commands():
                    quiet_since = None
                elif quiet_since is None:
                    quiet_since = now
                elif now - quiet_since >= _OWN_WORK_QUIET_S:
                    break
            _log(f"FINISHED_OWN_WORK seconds={time.monotonic() - started:.2f} running={own_work.running_commands()}")
        current[0].wait_tasks_timeout = max(deadline - time.monotonic(), 0.0)
    except Exception as exc:
        _log(f"FINISHING_OWN_WORK_FAILED {type(exc).__name__}: {exc}")
    finally:
        shutdown_event.set()


def _listen_error_is_transient(exc: BaseException) -> bool:
    """True when a listen crash is a network problem worth re-listening on.

    Taskiq's receiver runs prefetch and workers in a TaskGroup, so a Redis
    read/connect timeout surfaces as ``BaseExceptionGroup``. A group is
    transient when every leaf is a connection-shaped error (sibling
    ``CancelledError`` from TaskGroup teardown is ignored) and at least one
    network error is present. Anything else — a real bug — re-raises.
    """
    import asyncio

    import redis.exceptions as rex

    if isinstance(exc, BaseExceptionGroup):
        leaves = [
            e for e in exc.exceptions if not isinstance(e, asyncio.CancelledError)
        ]
        return bool(leaves) and all(_listen_error_is_transient(e) for e in leaves)
    return isinstance(
        exc,
        (rex.ConnectionError, rex.TimeoutError, ConnectionError, TimeoutError, OSError),
    )


def _listen_until_hibernate(on_listening: Any = None) -> None:
    """Listen until hibernate.json; return so the host can snapshot.

    ``on_listening`` runs on a daemon thread once the consumer groups are
    declared — after the seat can accept commands, so background work (MCP
    watcher catch-up) cannot delay listen-ready. Same ordering rule as the
    claim path, which starts the watcher last.

    The listen loop comes from ``_new_post_restore_loop`` (stdlib unless
    ``MOTET_FC_USE_UVLOOP=1``).

    Redis connection loss does not end the process: a transient listen
    crash rebuilds the receiver and listens again with capped backoff
    (see ``_listen_error_is_transient``). Hibernate always wins — once
    the host serves ``hibernate.json`` the loop returns for snapshot.
    """
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from taskiq.receiver import Receiver

    from motet.core.seat import device_broker
    from motet.core.workers.parent_coordinator import start_parent_coordination_threads
    from motet.core.workers.taskiq_app import SHARED_QUEUE_NAMES, broker
    from motet.core.workers.worker_utils import get_worker_id

    slots = env_int("MOTET_WORKER_CONCURRENCY", 64)
    from motet.core.workers.sync_portal import reset_bundle_thread_pool_if_resized

    reset_bundle_thread_pool_if_resized()  # a warm restore may wake with another slot count
    worker_id = get_worker_id()
    _log(
        f"EXEC_TASKIQ worker_id={os.environ['MOTET_WORKER_ID']} "
        f"redis={_redacted(os.environ['MOTET_REDIS_URL'])} slots={slots} "
        f"drain_timeout_s={_drain_timeout_s():g}"
    )
    t0 = time.perf_counter()
    broker.is_worker_process = True
    _log("EXEC_TASKIQ_BROKER_FLAGS")
    _bind_listen_broker(worker_id)
    _log("EXEC_TASKIQ_STREAMS")
    loop = _new_post_restore_loop()
    _arm_loop_watchdog(loop)
    _log("EXEC_TASKIQ_LOOP_CREATED")
    asyncio.set_event_loop(loop)
    _log(f"LISTEN_LOOP seconds={time.perf_counter() - t0:.3f}")

    async def _listen() -> None:
        shutdown_event = asyncio.Event()
        hibernate_seen = asyncio.Event()
        t1 = time.perf_counter()
        executor = ThreadPoolExecutor()

        drain_timeout = _drain_timeout_s()

        def _new_receiver() -> Receiver:
            # Bounded drain: hibernate must not wait forever on a stuck
            # command, or the host's quiesce timeout fires and the seat is
            # terminated (no snapshot) instead of shelved.
            return Receiver(
                broker=broker,
                executor=executor,
                max_async_tasks=slots,
                run_startup=False,
                wait_tasks_timeout=drain_timeout,
            )

        receiver = _new_receiver()
        current = [receiver]
        _log(f"LISTEN_RECEIVER seconds={time.perf_counter() - t1:.3f}")
        # A device broker seat links its devices on this loop before it takes work.
        await device_broker.start_on_listen()
        _mark(
            "taskiq_worker_startup "
            f"worker_id={worker_id} "
            f"listen_queue={broker.queue_name} "
            f"shared_queues={list(SHARED_QUEUE_NAMES)} "
            f"bundle_thread_pool={slots}"
        )
        _log("LISTEN_BEGIN")
        # Consumer groups must exist before the heartbeat threads publish the
        # seat into the roster: the moment the seat looks ready the router may
        # pin a command here, and an XADD that lands before XGROUP CREATE "$"
        # is never delivered (round-2 lab claim timeout). Group start "0"
        # (set with queue_name above) covers writers that raced even earlier.
        await broker._declare_consumer_group()
        _log(f"LISTEN_GROUPS_READY queue={broker.queue_name}")
        start_parent_coordination_threads(worker_id)
        _start_observers_background()
        if on_listening is not None:
            threading.Thread(
                target=on_listening, daemon=True, name="fc-post-listen"
            ).start()
        own_work.finish_own_work_on_leave()
        _arm_hibernate(hibernate_seen, loop)
        finishing = asyncio.ensure_future(
            _finish_own_work_then_stop(hibernate_seen, shutdown_event, current, drain_timeout)
        )
        try:
            attempt = 0
            while True:
                listen_started = time.monotonic()
                try:
                    await receiver.listen(shutdown_event)
                    _log("LISTEN_STOPPED")
                    return
                except BaseException as exc:
                    if shutdown_event.is_set():
                        # Hibernate raced the crash; snapshot anyway.
                        _log(
                            f"LISTEN_STOPPED_AFTER_ERROR "
                            f"{type(exc).__name__}: {exc}"
                        )
                        return
                    if not _listen_error_is_transient(exc):
                        raise
                    if time.monotonic() - listen_started > _LISTEN_RETRY_RESET_AFTER_S:
                        attempt = 0
                    attempt += 1
                    delay = min(2.0 * attempt, _LISTEN_RETRY_MAX_BACKOFF_S)
                    _log(
                        f"LISTEN_RETRY attempt={attempt} delay_s={delay:.1f} "
                        f"{type(exc).__name__}: {exc}"
                    )
                    await asyncio.sleep(delay)
                    if shutdown_event.is_set():
                        _log("LISTEN_STOPPED source=hibernate_during_retry")
                        return
                    receiver = _new_receiver()
                    current[0] = receiver
        finally:
            finishing.cancel()
            await device_broker.stop_before_snapshot()

    _log("START_TASKIQ_INPROCESS")
    loop.run_until_complete(_listen())
    loop.close()


def _advertise_assignment() -> None:
    """Write process assignment onto the readiness hash after a tenant restore."""
    from motet.core.distributed.worker_readiness import get_readiness_service
    from motet.core.workers.worker_assignment import get_worker_assignment
    from motet.core.workers.worker_utils import get_worker_id

    assignment = get_worker_assignment()
    worker_id = get_worker_id()
    if assignment in (None, "unassigned", "platform"):
        _log(f"ASSIGNMENT_SKIP worker_id={worker_id} assignment={assignment}")
        return
    ok = get_readiness_service().update_worker_assignment(worker_id, assignment)
    _log(
        f"ASSIGNMENT_ADVERTISED worker_id={worker_id} tenant_id={assignment} "
        f"updated={ok}"
    )


def _retire_seat() -> None:
    """Remove this seat's roster rows before snapshot.

    A frozen seat must not look routable: without this the registration
    stays ready/assigned until staleness reaping and the router can pin
    commands to a worker that is snapshotted away. Wake re-mints the
    registration from the live context (same path a clone seat uses).
    """
    from motet.core.distributed.worker_readiness import get_readiness_service
    from motet.core.workers.worker_utils import get_worker_id

    worker_id = get_worker_id()
    try:
        get_readiness_service().remove_worker(worker_id)
        _log(f"SEAT_RETIRED worker_id={worker_id}")
    except Exception as exc:
        _log(f"SEAT_RETIRE_WARN {type(exc).__name__}: {exc}")


def _fail_abandoned_commands() -> None:
    """Fail and acknowledge the commands the hibernate drain gave up on, so no caller waits them out.

    Left pending, a seat that wakes under the same id would have the
    stream's idle reclaim run them again long after their callers gave up.
    """
    from motet.core.distributed.command_reclaim import fail_delivered_commands
    from motet.core.workers.taskiq_app import broker
    from motet.core.workers.worker_utils import get_worker_id

    worker_id = get_worker_id()
    try:
        failed = fail_delivered_commands(worker_id, consumer_name=str(broker.consumer_name),
                                         reason="worker {worker_id} hibernated before the command finished")
        if failed:
            _log(f"ABANDONED_COMMANDS_FAILED worker_id={worker_id} count={len(failed)}")
    except Exception as exc:
        _log(f"ABANDONED_COMMANDS_WARN {type(exc).__name__}: {exc}")


def _run_bundle_hooks(kind: str) -> None:
    """The loaded bundles' lifecycle hooks; bounded and best effort, never raises."""
    try:
        from motet.core.bundles.lifecycle_hooks import run_bundle_hooks

        report = run_bundle_hooks(kind)
        if report.get("ran") or report.get("failed") or report.get("timed_out"):
            _log(f"BUNDLE_HOOKS kind={kind} ran={len(report['ran'])} failed={len(report['failed'])} "
                 f"timed_out={len(report['timed_out'])} seconds={report['seconds']}")
    except Exception as exc:
        _log(f"BUNDLE_HOOKS_WARN kind={kind} {type(exc).__name__}: {exc}")


# The hosted bundle this seat has loaded (a bundle seat keeps it across warm snapshots).
_loaded_bundle: str = ""


def _process_footprint() -> str:
    """The runtime's and the bundle process's resident sets, for the seat log."""
    from motet.core.bundles.process.manager import processes, resident_mib

    parts = [f"runtime_rss_mib={resident_mib(os.getpid())}"]
    for process in processes():
        report = process.report()
        parts.append(f"bundle_pid={report.get('pid')} bundle_rss_mib={report.get('rss_mib')} launcher={report.get('launcher')}")
    return " ".join(parts)


def _wake_bundles() -> None:
    """Converge on the tenant's installs (one read when nothing moved), then run the on_wake hooks."""
    global _loaded_bundle
    from motet.core.bundles.hosting import worker_bundle_id

    bundle_id = worker_bundle_id()
    try:
        from motet.core.bundles.bundle_reload import start_bundle_sync, sync_installs

        if bundle_id and _loaded_bundle:
            # The bundle process kept its imports across the snapshot; it
            # reconnects once the session socket listens again.
            from motet.core.bundles.process.manager import reopen_all

            reopened = reopen_all()
            _log(f"BUNDLE_PROCESS_REOPENED {','.join(f'{b}={int(ok)}' for b, ok in reopened.items()) or '-'}")
        # The hooks run inside the sync (reason "resume"), loaded or not.
        synced = sync_installs("resume", only_if_changed=True)
        start_bundle_sync()
        if bundle_id and bundle_id != _loaded_bundle:
            _loaded_bundle = bundle_id
            _log(f"BUNDLE_SEAT_LOADED bundle={bundle_id} loaded={synced.get('loaded')} {_process_footprint()}")
    except Exception as exc:
        _log(f"BUNDLE_SYNC_WARN bundle={bundle_id or '-'} {type(exc).__name__}: {exc}")
        _run_bundle_hooks("on_wake")


def _listen_cycle() -> None:
    """Reconnect, listen, and optionally hibernate for a tenant snapshot."""
    _reconnect_after_resume()
    # Before the seat takes work: the loaded bundles reopen what they closed
    # (a bundle seat's first wake from the golden loads its bundle instead).
    _wake_bundles()
    _advertise_assignment()
    # The catalog adopt and the watcher restart run after the consumer groups
    # are declared: background work must not contend with listen-ready (same
    # rule as the claim path, which starts the watcher last).
    _listen_until_hibernate(on_listening=_after_listening)
    _fail_abandoned_commands()
    # Sockets are still open: the loaded bundles close theirs and drop secrets.
    _run_bundle_hooks("on_hibernate")
    _stop_mcp_for_snapshot()
    _retire_seat()
    _quiesce_sockets()
    _scrub_wake_secrets()
    drop_page_cache_for_snapshot()
    _mark(f"TENANT_QUIESCED sockets_closed {_quiesce_summary()}", snapshot=True)
    _wait_resume()


def _run_worker(ident: dict) -> int:
    """The worker seat runtime after identity is applied (seat protocol obligations 2-4).

    Bind the broker and event bus to the injected endpoints, build the
    worker context without touching Valkey, quiesce (the golden marker),
    wait for the wake payload, then listen until each hibernate.
    """
    arm_gc_pause_log(_log)
    # Boot helpers are looked up on the entry module at call time (tests
    # patch them there).
    observers = _entry._reset_redis_singletons()
    _entry._rebind_broker()
    _entry._rebind_event_bus()
    _entry._restore_event_observers(observers)
    _entry._attach_embedding_client()
    _boot_worker_graph()
    _warm_wake_path()
    # Nothing to retire: the golden never registered with Valkey.
    _quiesce_sockets()
    _entry._wait_resume()
    while True:
        _listen_cycle()

