"""
Motet - Firecracker Guest Entry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    Guest entry for hibernated Firecracker worker seats. The golden image
    pre-imports Motet, constructs MotetStack, takes identity over HTTP
    from the host agent, builds the worker context, then closes Redis/HTTP
    sockets and waits for resume. The host snapshots that quiesced process.
    After restore, this process sets the guest clock from resume
    ``unix_time``, applies ``worker_id``, wake secrets (the seat's
    vault lease, an optional GitHub token), network fields from resume
    (``redis_url`` and sibling Compose endpoints from the host agent),
    and the lifecycle seat stamp from resume (clone seats), opens new
    sockets on the existing pools, and starts Taskiq listen in-process
    so wake is reconnect + listen. After a claim, ``hibernate.json``
    stops listen and the MCP watcher, retires the seat's readiness rows,
    closes sockets, and waits for resume again so the host can snapshot a
    tenant-colored seat. The identity's ``role`` picks the seat's runtime
    (``motet.core.seat.roles``); this module is the worker's, and holds the
    boot steps every role shares.

Dependencies:
    - stdlib HTTP poll for identity and resume (no Redis in the snapshot)
    - taskiq + motet importable after preload

Usage:
    PYTHONPATH=/app /opt/motet/runtime/bin/python -u \\
        -m motet.core.seat.entry

Notes:
    - A life whose wake payload names ``marker_key`` (a workspace seat's)
      signs every marker under it (``sign_marker``: ``n=<counter>
      mac=<HMAC-SHA256>``), on the console and the slot channel alike; the
      host takes that seat's markers only signed. The key is held in this
      module only, never in a child's environment.
    - ``main`` stubs Taskiq's admin middleware before anything imports Taskiq
      (``motet.core.workers.taskiq_slim``), so ``aiohttp`` stays out of a seat
    - Snapshot while this process is blocked after QUIESCED. The resume
      poll's fetch timeout starts at 20 ms and doubles only on a timeout,
      so a fetch the snapshot froze mid-flight costs a restore 20 ms
    - Identity, resume, and hibernate are served over HTTP from the host
      agent's per-slot identity server (MOTET_IDENTITY_URL / _RESUME_URL /
      _HIBERNATE_URL)
    - Identity and resume carry ``unix_time``; this process sets the
      guest clock so heartbeats match the control plane
    - Identity and resume both name ``seat_id``, which becomes
      ``MOTET_SEAT_ID``; a payload without one fails the seat before
      anything is applied. Resume may carry ``worker_id`` so two restores
      of one golden register as different seats before reconnect
    - Resume carries wake-only secrets (the seat's vault lease, an
      optional GitHub token). Apply them before reconnect so vault reads
      and decrypt work. No model provider key rides a wake: the seat
      resolves the platform's over ``/resolve`` when its tenant's
      provider policy allows it. The quiesce scrub drops them from the env,
      the vault clients and the warm stack config, and raises
      ``WakeSecretsNotScrubbed`` (field names only) when one is still held,
      so no snapshot is cut with a secret in it.
    - A worker or bundle seat's resume carries ``seat_config``
      (``motet.core.seat_config``): the platform's ``artifact_rag_*``
      settings, its image stack pins and, when it issues seats artifact
      credentials, its artifact store settings with
      ``artifact_store_s3_credential_source=seat_lease``; each wake applies
      them to the process env and (Config fields only) the warm stack config.
    - Redis listen uses a 120s socket timeout by default and retries
      Taskiq listen on Redis timeouts. A fatal exit retires the roster
      row so a dead seat is not still ``ready``.
    - Consumer groups are declared (from stream start "0") before the
      heartbeat threads make the seat routable, so a command dispatched
      the moment the seat looks ready is still delivered
    - Wake points the worker context's ``redis`` client and its
      ``observer_manager`` at the wake's Redis manager and observer manager
      (``_rebind_context_redis``): the snapshot reset dropped both
    - Wake rebuilds the stack memory store as a RedisStore from live env
      (identity Redis URL + vault key), so conversation history reads and
      writes hit shared Valkey instead of a bake-time in-process store
    - Wake also installs the long-term memory vector store
      (``_attach_memory_vector_store``) over the wake's Valkey and embedding
      service and turns vector memory on, so a semantic
      ``core.memory_recall`` and the ``core.memory_vector_index`` follow-on
      run on the seat. The store is built on its first use, not on the wake
      path (``_LazyMemoryVectorStore``, ``MEMORY_VECTOR_ATTACHED`` when
      built); the snapshot reset ``memory_vector_store`` drops it before
      every quiesce
    - The golden builds the worker graph's embedding service from its
      identity's endpoint; a wake that names another endpoint retargets that
      service in place (``WAKE_EMBEDDING prev=… next=…``), so the worker
      context, the discovery store and the commands all call the wake's
      address. The artifact store is rebuilt from env after each quiesce,
      so its endpoint needs only the env the wake sets.
    - A seat with a volume (``SeatRole.has_volume``) syncs its disks as
      soon as it sees ``hibernate.json``, before its quiesce begins. Once
      quiesced it answers each newer request (``_await_wake``): a hibernate
      whose memory file could not be written leaves the guest running and
      quiesced, and the host's next stop waits for its marker again.
    - ``hibernate.json`` ends listen so a claimed guest can be
      snapshotted without live Redis or MCP pubsub
    - Blank-pool env is applied here so the guest is never routable
      until a later claim
    - ``main`` applies the guest's process defaults (io_uring off, the
      queued console, plain console logging, Redis-backed memory, turn and
      workflow waits that suspend) before
      preload; importing the module leaves the process environment and
      logging untouched
    - Under the seat's systemd unit, stdout and stderr are a queue a writer
      thread drains to the console (``motet.core.seat.console``), so no
      thread waits on the serial port. ``_log`` lines are never dropped for
      the queue's cap. A marker the host snapshots on (``snapshot=True``)
      waits up to ``MOTET_FC_SNAPSHOT_CONSOLE_WAIT_S`` (2 s) for the queue
      to empty before it is posted
    - With no ``MOTET_LOG_LEVEL`` the seat logs at DEBUG without
      ``PER_OPERATION_DEBUG_EVENTS`` (envelope crypto, registry entries,
      the health tick); an explicit ``MOTET_LOG_LEVEL`` prints every event
      at that level. A wake's ``log_level`` (the host's
      ``MOTET_FC_GUEST_LOG_LEVEL``) moves the console's level for that life
      (``set_console_level``), before anything else of the wake is applied
    - Do not exec Taskiq: its process manager would spawn a child and
      discard the preloaded modules
    - A seat with no golden and no host agent (a Docker MCP server seat)
      boots from a one-shot wake: ``MOTET_SEAT_WAKE`` holds
      ``{"identity": {...}, "resume": {...}}``, read once and taken out of
      the process environment. The linked role then listens for its one
      life with no golden marker and no hibernate wait; its release removes
      the container.
    - ``run_golden_cycle`` is the loop of the linked roles (MCP server and
      workspace seats): golden marker, resume, listen, hibernate, quiesce,
      guest TCP flush (``flush_guest_tcp``), quiesce marker, repeat.
    - Every quiesce marker ends with ``_quiesce_summary``: the guest's
      memory breakdown (``cached_mib=…`` and the rest) and this run's usage
      (``peak_mib``, the bundle process cgroup's peak or the largest
      process's ``VmHWM``; ``oom_kills`` since the last quiesce); the host
      reports both with the version it writes, and the platform records the
      usage on the run's ``audit.seat_usage`` row
    - The guests boot ``init_on_free=1``, so pages they free are zeros the
      host leaves out of a version; ``drop_page_cache_for_snapshot`` runs
      before every quiesce marker and drops the page cache only when
      ``MOTET_FC_DROP_CACHE_AT_QUIESCE=1``
    - Post-restore listen/serve uses the stdlib event loop. uvloop
      constructor hang after snapshot is a libuv issue (nested KVM);
      the Redis-future-on-wrong-loop bug is separate and already
      fixed by declaring groups on the listen loop. Opt in with
      MOTET_FC_USE_UVLOOP=1 to re-validate on real KVM.
    - A boot failure prints ``FC_WORKER_FAIL <error> at=<innermost frame>``;
      for a source with NUL bytes it adds ``nul_sources=`` (the ``.py``
      files on the import path that read back with NULs in this guest).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from motet.core.distributed.snapshot_state import register_snapshot_unsafe
from motet.core.seat import console as seat_console
from motet.core.utils.env import env_flag, env_float

IDENTITY_URL = os.environ.get(
    "MOTET_IDENTITY_URL", "http://192.168.127.1:16380/identity.json"
)
RESUME_URL = os.environ.get(
    "MOTET_RESUME_URL", "http://192.168.127.1:16380/resume.json"
)
HIBERNATE_URL = os.environ.get(
    "MOTET_HIBERNATE_URL", "http://192.168.127.1:16380/hibernate.json"
)
# Where a protocol marker is reported besides the console: the same per-slot
# server, so an override of the identity URL moves it too.
MARKER_URL = os.environ.get("MOTET_MARKER_URL", IDENTITY_URL.rsplit("/", 1)[0] + "/marker")
# A one-shot wake (a Docker seat, which has no golden and no host agent): the
# identity and the resume payload as one JSON object, ``{"identity": {...},
# "resume": {...}}``, read once at boot. The resume rides on the identity
# under ONE_SHOT_KEY to ``run_golden_cycle``: ``python -m`` runs this file as
# ``__main__`` and a role imports it again, so a module global would not
# reach the loop.
WAKE_ENV = "MOTET_SEAT_WAKE"
ONE_SHOT_KEY = "one_shot_resume"
POLL_S = 0.01
# Socket timeout of one identity / resume fetch. The host snapshots a guest
# while it polls, so a restore can resume a fetch that was in flight at the
# snapshot; its TCP state is gone and it sits out the rest of its timeout
# before the next poll (dev-ovh: about 4% of goldens added 0.2 s to every
# restore). The slot server answers on the link in about a millisecond, so a
# fetch starts at the floor; each timeout in a row doubles it up to the cap,
# so a host too busy to answer that fast still gets through, and any answer
# (the 404 before the payload is written too) drops it back to the floor.
POLL_TIMEOUT_MIN_S = 0.02
POLL_TIMEOUT_MAX_S = 1.0
# Where the guest's resolvers go when the host names them (``dns`` in the
# identity and wake payloads): the host's own, so the seat's egress policy
# (ADR-0154 §11) and the guest agree by construction, and no query leaves
# the VPC. The image's baked resolv.conf is the fallback.
RESOLV_CONF = Path("/etc/resolv.conf")
# hibernate.json is polled for the seat's whole life (one request per
# second per seat against the host's per-slot identity server); identity /
# resume waits are short and stay at POLL_S so wake latency does not pay.
HIBERNATE_POLL_S = 1.0
# XREADGROUP plus a Valkey search/RDB writer pause needs well above
# redis-py's 5s default or listen dies and the roster stays ready.
_DEFAULT_REDIS_SOCKET_TIMEOUT_S = "120"
# Transient Redis outages must not kill the seat: re-listen with capped
# backoff instead of exiting (the shelf would keep showing it running).
_LISTEN_RETRY_MAX_BACKOFF_S = 30.0
# A crash this long after listen started counts as a fresh outage, not a
# retry storm, so the backoff resets.
_LISTEN_RETRY_RESET_AFTER_S = 60.0
# Hibernate drain bound: once hibernate.json is served, in-flight commands
# get this long to finish before the receiver stops waiting on them. The
# host's MOTET_FC_HOST_QUIESCE_TIMEOUT must exceed it (plus retire/quiesce
# time) or the seat is torn down instead of snapshotted.
_DEFAULT_DRAIN_TIMEOUT_S = 60.0
# How long a marker the host snapshots on waits for the queued console to
# empty, so this run's console ends with it; a wedged console costs no more.
SNAPSHOT_CONSOLE_WAIT_S = env_float("MOTET_FC_SNAPSHOT_CONSOLE_WAIT_S", 2.0)

_warm_stack: Any = None
# The worker graph's embedding service (_attach_embedding_client); a wake retargets it.
_embedding_service: Any = None


def _configure_seat_process() -> None:
    """Process-wide guest defaults, applied by ``main`` before preload.

    Importing this module changes nothing: the role runtimes and unit
    tests import it, and a module-level env write would leak into every
    process that does (a test session would run with Redis memory and
    console logging). Existing env values win (``setdefault``).
    """
    # libuv io_uring completion rings do not survive Firecracker snapshots.
    # Set before preload imports uvloop so an opt-in uvloop uses epoll.
    os.environ.setdefault("UV_USE_IO_URING", "0")

    # stdout is a journald stream copied to the serial console (~87 KB/s).
    # A write that waits there holds the logger's lock and with it every
    # thread that logs; the queued console takes the line and returns.
    # Before logging is configured, so its handlers write into the queue.
    seat_console.install_seat_console()

    # structlog left unconfigured renders exceptions with Rich (source
    # context, highlighting, every frame's locals) on the logging thread; one
    # such render held a seat's loop for 76 s on the lab guest. Plain
    # tracebacks, same console fields. MOTET_LOG_LEVEL overrides; DEBUG keeps
    # the bootstrap timing lines the console diagnostics rely on, without the
    # debug lines written once per encrypt, registry entry or health tick.
    from motet.core.observability.logging import PER_OPERATION_DEBUG_EVENTS, setup_console_logging

    level = os.environ.get("MOTET_LOG_LEVEL")
    setup_console_logging(level or "DEBUG", quiet_events=() if level else PER_OPERATION_DEBUG_EVENTS)

    # Conversation memory must live in Redis, not the guest process: the seat
    # hibernates (process-local history would vanish) and Chat Explorer reads
    # history through whichever worker serves conversation_get. Same values
    # as the Compose worker services. Set before the stack warms at preload.
    os.environ.setdefault("MOTET_ENABLE_MEMORY", "true")
    os.environ.setdefault("MOTET_MEMORY_BACKEND", "redis")
    os.environ.setdefault("MOTET_ENABLE_VECTOR_MEMORY", "true")
    os.environ.setdefault("MOTET_MEMORY_AGENT_SCOPE_MODE", "prefer")

    # A turn's or a workflow's long wait releases the seat's slot and resumes
    # in a later slice, as on the Compose workers and a deployed host's
    # workers; parked, every wait would hold a slot for the child's whole run.
    os.environ.setdefault("MOTET_TURN_SUSPEND_WAITS", "1")
    os.environ.setdefault("MOTET_WORKFLOW_SUSPEND_WAITS", "1")


def _log(msg: str) -> None:
    seat_console.write_line(msg)


def _nul_sources(limit: int = 5, budget_s: float = 20.0) -> list:
    """``.py`` files on the import path that read back with NUL bytes, as this guest sees them."""
    found: list = []
    deadline = time.monotonic() + budget_s
    for root in [p for p in sys.path if p and os.path.isdir(p)]:
        for directory, _dirs, files in os.walk(root):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(directory, name)
                try:
                    with open(path, "rb") as handle:
                        if b"\x00" in handle.read():
                            found.append(path)
                except OSError:
                    continue
                if len(found) >= limit or time.monotonic() > deadline:
                    return found
    return found


def _failure_site(exc: BaseException) -> str:
    """Where a boot failure happened, for the marker.

    The innermost frame of the traceback (importlib leaves its own frames
    out), and, for a source with NUL bytes (which raises with no filename),
    the ``.py`` files on the import path that read back with NULs in this
    guest: its view of the disk, which a scan of the image from the host
    does not see.
    """
    parts = []
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    if tb is not None:
        parts.append(f"at={tb.tb_frame.f_code.co_filename}:{tb.tb_lineno}")
    if "null bytes" in str(exc):
        parts.append("nul_sources=" + (",".join(_nul_sources()) or "none"))
    return (" " + " ".join(parts)) if parts else ""


# This life's marker key (the wake payload's ``marker_key``, a workspace seat's): every marker is signed under it, so
# the host takes no line a process of the seat posted to the marker endpoint. "" signs nothing (the golden's marker,
# a role the host gives no key). Held here only: never in a child's environment.
_MARKER_KEY = [""]
_MARKER_COUNTER = [0]


def set_marker_key(key: str) -> None:
    """Sign this life's markers under ``key`` (empty: unsigned); the counter starts again."""
    _MARKER_KEY[0] = str(key or "")
    _MARKER_COUNTER[0] = 0


def sign_marker(msg: str, key: str, counter: int) -> str:
    """``msg`` with ``n=<counter> mac=<hmac>``: SHA-256 HMAC under ``key`` over ``<counter>|<msg>``, 32 hex digits.

    The host's ``motet_firecracker.vm_support._marker_verified`` checks the
    same (a test keeps the two equal).
    """
    import hashlib
    import hmac

    mac = hmac.new(key.encode("utf-8"), f"{counter}|{msg}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{msg} n={counter} mac={mac}"


def _mark(msg: str, *, snapshot: bool = False) -> None:
    """A protocol marker: printed on the console and reported on the slot channel.

    The host reads markers from the serial console, but a VM paused mid-write
    restores with its console wedged: the guest runs and serves and never
    prints again (dev-ec2, twice; the second time a healthy seat was timed
    out at 180 s and killed). The slot channel is the per-slot HTTP server the
    guest already polls for its wake payload; a marker posted there reaches
    the host whatever the console does. The console line still comes first,
    and a failed post is not an error: a guest with no host (tests, the lab
    shell) just prints.

    ``snapshot``: the host snapshots this guest on the marker. Wait, at most
    ``SNAPSHOT_CONSOLE_WAIT_S``, until the queued console has written it, so
    the lines before it are not printed after the restore instead.

    With this life's marker key (``set_marker_key``) the line is signed
    (``sign_marker``), on the console and on the slot channel alike.
    """
    if _MARKER_KEY[0]:
        _MARKER_COUNTER[0] += 1
        msg = sign_marker(msg, _MARKER_KEY[0], _MARKER_COUNTER[0])
    _log(msg)
    if snapshot:
        seat_console.drain(SNAPSHOT_CONSOLE_WAIT_S)
    try:
        req = urllib.request.Request(
            MARKER_URL, data=msg.encode(), method="POST", headers={"Content-Type": "text/plain"}
        )
        with urllib.request.urlopen(req, timeout=1.0):
            pass
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass


def _preload_motet() -> None:
    """Import the Motet worker graph without opening Redis or Taskiq sockets."""
    t0 = time.perf_counter()
    _log("PRELOAD_START")
    import motet.core.workers.taskiq_app  # noqa: F401
    import motet.core.workers.command_invoker  # noqa: F401
    import motet.core.orchestration.orchestrator  # noqa: F401
    import motet.core.workers.worker_boot  # noqa: F401
    import motet.core.workers.worker_initialization  # noqa: F401
    import motet.core.workers.tasks  # noqa: F401
    import motet.core.stack  # noqa: F401
    import motet.core.config  # noqa: F401
    import motet.core.embedding  # noqa: F401
    import motet.core.tools.registry  # noqa: F401
    import taskiq.receiver  # noqa: F401
    import taskiq.receiver.receiver  # noqa: F401
    import taskiq.cli.worker.run  # noqa: F401
    import taskiq.cli.worker.args  # noqa: F401
    try:
        import uvloop  # noqa: F401
    except ImportError:
        # Compose workers ship uvloop; a slimmer pack (platform-worker) does not.
        # Listen uses the stdlib loop unless MOTET_FC_USE_UVLOOP=1.
        pass
    import taskiq_dependencies  # noqa: F401
    from motet.core.workers import loop_watchdog  # noqa: F401
    from motet.core.workers.sync_portal import bundle_thread_pool_size  # noqa: F401
    from motet.core.config import get_config

    get_config()
    loop_watchdog._threshold_seconds()
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()
    elapsed = time.perf_counter() - t0
    _log(f"PRELOADED seconds={elapsed:.3f}")


def _warm_motet_stack() -> None:
    """Construct MotetStack in-process with no Redis or embedding sockets."""
    global _warm_stack
    t0 = time.perf_counter()
    from motet.core.config import own_config
    from motet.core.stack import MotetStack
    from motet.core.workers.tasks import adopt_prewarmed_worker_graph

    os.environ.setdefault("MOTET_WORKER_POOL", "asyncio")
    os.environ.setdefault("MOTET_WORKER_BLANK_POOL", "1")
    os.environ.setdefault("MOTET_MCP_ENABLED", "false")

    config = own_config()
    config.enable_vector_memory = False
    config.memory_backend = "inmemory"
    _warm_stack = MotetStack(config=config)
    adopt_prewarmed_worker_graph(_warm_stack)
    _log(f"STACK_WARMED seconds={time.perf_counter() - t0:.3f}")


def _timed_out(exc: BaseException) -> bool:
    """A fetch that got no answer in its timeout (connect or read), not one the host refused or 404'd."""
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


def _poll_json(url: str, *, label: str) -> dict:
    _log(label)
    timeout = POLL_TIMEOUT_MIN_S
    while True:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                data: dict = json.loads(resp.read().decode())
            return data
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            timeout = min(timeout * 2, POLL_TIMEOUT_MAX_S) if _timed_out(exc) else POLL_TIMEOUT_MIN_S
            time.sleep(POLL_S)


def _apply_wall_clock(payload: dict, *, source: str) -> None:
    """Set guest time from the host payload so heartbeats use control-plane time."""
    raw = payload.get("unix_time")
    if raw is None:
        _log(f"CLOCK_SKIP source={source} missing_unix_time")
        return
    try:
        target = float(raw)
    except (TypeError, ValueError):
        _log(f"CLOCK_SKIP source={source} invalid={raw!r}")
        return
    if target <= 0:
        _log(f"CLOCK_SKIP source={source} unix_time={target}")
        return
    now = time.time()
    skew = target - now
    if abs(skew) < 0.5:
        _log(f"CLOCK_OK source={source} skew_s={skew:.3f}")
        return
    try:
        import ctypes
        import ctypes.util

        class Timeval(ctypes.Structure):
            _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]

        libc_name = ctypes.util.find_library("c")
        libc = ctypes.CDLL(libc_name, use_errno=True) if libc_name else ctypes.CDLL(None)
        tv = Timeval()
        tv.tv_sec = int(target)
        tv.tv_usec = int((target % 1.0) * 1_000_000)
        rc = libc.settimeofday(ctypes.byref(tv), None)
        if rc != 0:
            _log(f"CLOCK_FAIL source={source} errno={ctypes.get_errno()}")
            return
    except Exception as exc:
        _log(f"CLOCK_FAIL source={source} {type(exc).__name__}: {exc}")
        return
    _log(f"CLOCK_SET source={source} skew_s={skew:.3f} unix_time={target:.3f}")


def _read_one_shot_wake() -> Optional[dict]:
    """The one-shot wake in ``MOTET_SEAT_WAKE``, taken out of this process's environment; None when there is none.

    A payload that is not ``{"identity": {...}, "resume": {...}}`` fails the
    seat: a Docker seat with a broken wake must not wait for a host that
    will never answer.
    """
    raw = os.environ.pop(WAKE_ENV, "")
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{WAKE_ENV} is not JSON: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("identity"), dict) \
            or not isinstance(payload.get("resume"), dict):
        raise RuntimeError(f'{WAKE_ENV} must be {{"identity": {{...}}, "resume": {{...}}}}')
    return payload


def _wait_identity() -> dict:
    one_shot = _read_one_shot_wake()
    if one_shot is not None:
        data: dict = {**one_shot["identity"], ONE_SHOT_KEY: one_shot["resume"]}
        _log(f"IDENTITY_SEEN source=env seat_id={data.get('seat_id')} role={data.get('role')}")
        return data
    data = _poll_json(IDENTITY_URL, label="GOLDEN_READY waiting_for_identity")
    _log(f"IDENTITY_SEEN source=http worker_id={data.get('worker_id')}")
    _apply_wall_clock(data, source="identity")
    return data
# Secrets a wake may carry into the environment. No model provider key: a
# seat resolves the platform's over /resolve when its tenant's policy allows it.
_RESUME_ENV_SECRETS = (
    # GitHub MCP child (catalog auth.env_var). Vault-backed when the tenant
    # vault holds github_personal_token; the resume payload covers hosts that
    # supply it by env.
    ("github_personal_access_token", ("GITHUB_PERSONAL_ACCESS_TOKEN",)),
)


def _apply_wake_secrets(payload: dict) -> None:
    """Apply resume-only secrets so vault decrypt and model calls work."""
    vault_set = False
    # The host must never pass this on, and a guest must never honour it: it
    # mints a random master key and writes unreadable ciphertext instead of failing.
    os.environ.pop("MOTET_ALLOW_EPHEMERAL_MASTER_KEY", None)
    # A seat never holds the platform's vault key, whatever its image or golden set.
    os.environ.pop("MOTET_VAULT_MASTER_KEY", None)
    if payload.get("vault_auth_token") and payload.get("vault_resolve_url"):
        # This seat reads the vault through the API, as its tenant.
        os.environ["MOTET_VAULT_RESOLVE_URL"] = str(payload["vault_resolve_url"])
        os.environ["MOTET_VAULT_AUTH_TOKEN"] = str(payload["vault_auth_token"])
        os.environ["MOTET_VAULT_ENABLED"] = str(payload.get("vault_enabled") or "true")
        vault_set = True
        _reset_vault_singletons()
    # User grants: the mode on every wake (a snapshot keeps the env it was cut
    # with, so no mode means off), and the public keys this seat verifies
    # with, replaced each wake so a seat restored after a rotation has the new ones.
    os.environ["MOTET_USER_GRANT_MODE"] = str(payload.get("user_grant_mode") or "off")
    if payload.get("user_grant_jwks"):
        os.environ["MOTET_USER_GRANT_JWKS"] = json.dumps(payload["user_grant_jwks"])
    env_secrets: List[str] = []
    for payload_key, env_names in _RESUME_ENV_SECRETS:
        raw = payload.get(payload_key)
        if raw is None or str(raw).strip() == "":
            continue
        value = str(raw)
        for name in env_names:
            os.environ[name] = value
        env_secrets.append(payload_key)
        if _warm_stack is not None:
            config = getattr(_warm_stack, "config", None)
            if config is not None and hasattr(config, payload_key):
                setattr(config, payload_key, value)
    vault_how = "lease" if os.environ.get("MOTET_VAULT_AUTH_TOKEN") and vault_set else ("yes" if vault_set else "no")
    _log(
        f"WAKE_SECRETS vault={vault_how} "
        f"env_secrets={','.join(env_secrets) or '-'}"
    )


def _reset_vault_singletons() -> None:
    """Drop everything that cached a vault client, a lease or what one fetched.

    A golden warms the stack before any wake payload exists, so the
    encryption service built then is pinned to cloud mode; each of these
    rebuilds on next use from the environment the wake just set. At quiesce
    the same list keeps a lease, and credentials read with it, out of a warm
    snapshot.
    """
    import sys

    for module_name, attr in (
        ("motet.core.security.vault_client", "_vault_client"),
        ("motet.core.security.encryption_service", "_encryption_service"),
        ("motet.core.security.vault_mcp_integration", "_vault_mcp_integration"),
    ):
        module = sys.modules.get(module_name)
        if module is not None and hasattr(module, attr):
            setattr(module, attr, None)
    http_mod = sys.modules.get("motet.core.security.seat_vault_client")
    if http_mod is not None:
        http_mod.reset_http_vault_cache()


class WakeSecretsNotScrubbed(RuntimeError):
    """A wake-only secret is still held after the scrub: the seat must not be snapshotted."""


def _clear_config_secret(config: Any, key: str) -> bool:
    """Set ``config.<key>`` to None; whether it holds nothing afterwards.

    Assignment validation (``validate_assignment``) may refuse None for a
    typed field, so a refused assignment is retried past the model's
    ``__setattr__``. Only the exception's type is logged: a validation
    error repeats the value it refused, which here is the secret.
    """
    try:
        setattr(config, key, None)
    except Exception as exc:
        _log(f"WAKE_SECRET_SCRUB_RETRY key={key} error_type={type(exc).__name__}")
        try:
            object.__setattr__(config, key, None)
        except Exception as again:
            _log(f"WAKE_SECRET_SCRUB_REFUSED key={key} error_type={type(again).__name__}")
            return False
    return getattr(config, key, None) is None


def _scrub_wake_secrets() -> None:
    """Drop every wake-only secret before a snapshot (ADR-0152 point 6).

    A tenant's snapshots must hold no vault lease or
    env secret: the next resume re-applies them from its own payload. Clears the
    process env, the warm stack config, and the cached vault client.

    Raises ``WakeSecretsNotScrubbed`` (naming the fields, never their
    values) when a secret is still on the warm stack config afterwards. It
    is raised before the quiesce marker, so the process fails
    (``FC_WORKER_FAIL``), the host ends its hibernate at once and
    terminates the seat without a snapshot, and the version it last wrote
    stays the one the next wake restores.
    """
    cleared: List[str] = []
    kept: List[str] = []
    for name in ("MOTET_VAULT_MASTER_KEY", "MOTET_VAULT_ENABLED", "MOTET_VAULT_AUTH_TOKEN", "MOTET_VAULT_RESOLVE_URL"):
        if os.environ.pop(name, None) is not None:
            cleared.append(name)
    _reset_vault_singletons()
    for payload_key, env_names in _RESUME_ENV_SECRETS:
        for name in env_names:
            if os.environ.pop(name, None) is not None:
                cleared.append(name)
        if _warm_stack is not None:
            config = getattr(_warm_stack, "config", None)
            if config is not None and hasattr(config, payload_key):
                if not _clear_config_secret(config, payload_key):
                    kept.append(f"config.{payload_key}")
    if kept:
        _log(f"WAKE_SECRETS_SCRUB_FAILED kept={','.join(kept)} cleared={len(cleared)}")
        raise WakeSecretsNotScrubbed(f"wake secrets still held after the scrub ({', '.join(kept)}); the seat is not snapshotted")
    try:
        from motet.core.security import vault_client as vault_mod

        vault_mod._vault_client = None
    except Exception as exc:
        _log(f"VAULT_CLIENT_RESET_WARN {type(exc).__name__}: {exc}")
    _log(f"WAKE_SECRETS_SCRUBBED cleared={len(cleared)}")


def _apply_dns(payload: dict) -> None:
    """Write the resolvers the host named, if any (best effort, logged)."""
    servers = payload.get("dns")
    if not isinstance(servers, (list, tuple)) or not servers:
        return
    text = "".join(f"nameserver {str(s).strip()}\n" for s in servers if str(s).strip())
    try:
        RESOLV_CONF.write_text(text)
        _log(f"DNS_APPLIED nameservers={','.join(str(s) for s in servers)}")
    except OSError as exc:
        _log(f"DNS_SKIP error={exc}")


def _redacted(url: str) -> str:
    """``url`` with its password shown as ``***`` (a seat's lease rides in the gateway URL).

    Stdlib only, as the rest of this module's imports: the same rule as
    ``redis_manager.redacted_url``.
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url or "")
    if not parts.password:
        return url or ""
    userinfo, host = parts.netloc.rsplit("@", 1)
    return urlunsplit(parts._replace(netloc=f"{userinfo.split(':', 1)[0]}:***@{host}"))


def _apply_wake_network(payload: dict) -> None:
    """Point reconnect at the host's current Compose endpoints.

    Goldens bake ``MOTET_REDIS_URL`` (and sibling URLs) into process
    env at quiesce. Resume carries the host agent's current
    ``MOTET_FC_GUEST_*`` endpoints so reconnect targets live Compose;
    apply it before ``_reconnect_after_resume``.
    """
    _apply_dns(payload)
    redis_url = payload.get("redis_url")
    if redis_url is not None and str(redis_url).strip() != "":
        url = str(redis_url).strip()
        prev = os.environ.get("MOTET_REDIS_URL", "")
        os.environ["MOTET_REDIS_URL"] = url
        os.environ["MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL"] = url
        if payload.get("redis_ssl_cert_reqs"):
            os.environ["MOTET_REDIS_SSL_CERT_REQS"] = str(
                payload["redis_ssl_cert_reqs"]
            )
        elif url.startswith("rediss://"):
            os.environ.setdefault("MOTET_REDIS_SSL_CERT_REQS", "NONE")
        if payload.get("redis_socket_timeout"):
            os.environ["MOTET_REDIS_SOCKET_TIMEOUT"] = str(
                payload["redis_socket_timeout"]
            )
        if _warm_stack is not None:
            config = getattr(_warm_stack, "config", None)
            if config is not None and hasattr(config, "redis_url"):
                config.redis_url = url
        _log(
            f"WAKE_REDIS prev={_redacted(prev) or '-'} next={_redacted(url)}"
            if prev != url
            else f"WAKE_REDIS url={_redacted(url)}"
        )
    if payload.get("embedding_endpoint"):
        os.environ["MOTET_EMBEDDING_TOPOLOGY"] = "sibling"
        os.environ["MOTET_EMBEDDING_ENDPOINT"] = str(payload["embedding_endpoint"])
        if _warm_stack is not None:
            config = getattr(_warm_stack, "config", None)
            if config is not None:
                if hasattr(config, "embedding_topology"):
                    config.embedding_topology = "sibling"
                if hasattr(config, "embedding_endpoint"):
                    config.embedding_endpoint = str(payload["embedding_endpoint"])
        _retarget_embedding_client(str(payload["embedding_endpoint"]))
    if payload.get("postgres_url"):
        _log("RESUME_POSTGRES_URL_IGNORED seats hold no database credentials")
    if payload.get("artifact_s3_endpoint"):
        os.environ["MOTET_ARTIFACT_STORE_BACKEND"] = "s3"
        os.environ["MOTET_ARTIFACT_STORE_S3_ENDPOINT_URL"] = str(
            payload["artifact_s3_endpoint"]
        )


def _apply_wake_concurrency(payload: dict) -> None:
    """A worker seat's task slots come from the tenant it wakes for (ADR-0151 ``slots_per_worker``).

    The golden's identity bakes one default for every tenant; the wake
    payload carries the tenant's own. The listen path, the bundle thread
    pool and the roster all read ``MOTET_WORKER_CONCURRENCY`` after the wake.
    """
    raw = payload.get("concurrency")
    try:
        slots = int(raw) if raw is not None and str(raw).strip() != "" else 0
    except (TypeError, ValueError):
        slots = 0
    if slots > 0:
        os.environ["MOTET_WORKER_CONCURRENCY"] = str(slots)
        _log(f"SEAT_CONCURRENCY slots={slots} source=resume")
    _size_valkey_pool()


# A command that waits on Valkey (an MCP call for its server's answer, a parked child) holds one connection for
# the wait, and the worker's own reads and writes need some beside them.
VALKEY_POOL_PER_SLOT = 2
VALKEY_POOL_HEADROOM = 32


def valkey_pool_for(slots: int) -> int:
    """The Valkey command pool a worker seat with ``slots`` task slots needs: never fewer connections than slots."""
    return max(1, int(slots)) * VALKEY_POOL_PER_SLOT + VALKEY_POOL_HEADROOM


def _size_valkey_pool() -> None:
    """Size the seat's Valkey command pool from its task slots, on every wake.

    The golden's identity bakes one pool size; the tenant's slot count
    arrives with the wake. A pool smaller than the slots fails the calls
    past it with "Too many connections" once that many wait at the same
    time. A larger pool the identity set is kept.
    """
    from motet.core.utils.env import env_int

    slots = env_int("MOTET_WORKER_CONCURRENCY", 64)
    wanted = max(env_int("MOTET_REDIS_MAX_CONNECTIONS", 0), valkey_pool_for(slots))
    os.environ["MOTET_REDIS_MAX_CONNECTIONS"] = str(wanted)
    _log(f"SEAT_VALKEY_POOL connections={wanted} slots={slots}")


def _env_text(value: Any) -> str:
    """A setting's value as the environment spells it (``true``/``false`` for booleans)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _apply_wake_seat_config(payload: dict) -> None:
    """The control plane's seat settings (``seat_config``), on every wake.

    The golden is cut with none of them, so without this a seat runs with
    artifact RAG off and no artifact store whatever the platform runs with.
    Each field (``motet.core.seat_config``: the ``artifact_rag_*`` settings,
    the image stack pins and, when the platform issues seats artifact
    credentials, its ``artifact_store_*`` settings without keys) goes to the process
    environment (read at the next ``get_config()``) and to the warm stack's
    config (read through ``motet.stack.config``); ``None`` unsets it. A wake
    that carries none leaves the seat as it was; a name a seat may not take,
    or a value the config refuses, is logged and skipped. With lease
    credentials any object-store keys the environment holds are dropped, so
    the transport asks the API for the tenant's own.
    """
    settings = payload.get("seat_config")
    if not isinstance(settings, dict) or not settings:
        return
    from motet.core.seat_config import (
        SEAT_CONFIG_SECRET_FIELDS,
        SEAT_ENV_FAMILIES,
        SEAT_LEASE_CREDENTIALS,
        is_seat_config_field,
        is_seat_env_field,
    )

    config = getattr(_warm_stack, "config", None) if _warm_stack is not None else None
    # The platform sends every image stack pin it holds; one a restored seat
    # kept from an earlier life and was not sent this time is gone.
    for env_name in [key for key in os.environ if key.startswith(SEAT_ENV_FAMILIES)]:
        if env_name[len("MOTET_"):].lower() not in settings:
            os.environ.pop(env_name)
    applied: List[str] = []
    for name, value in settings.items():
        name = str(name)
        if not is_seat_config_field(name):
            _log(f"SEAT_CONFIG_SKIP field={name}")
            continue
        if config is not None and not is_seat_env_field(name):
            try:
                setattr(config, name, value)
            except (ValueError, TypeError, AttributeError) as exc:  # a value the config refuses (pydantic's ValidationError is a ValueError)
                _log(f"SEAT_CONFIG_SKIP field={name} {type(exc).__name__}")
                continue
        env_name = f"MOTET_{name.upper()}"
        if value is None:
            os.environ.pop(env_name, None)
        else:
            os.environ[env_name] = _env_text(value)
        applied.append(name)
    lease_credentials = settings.get("artifact_store_s3_credential_source") == SEAT_LEASE_CREDENTIALS
    if lease_credentials:
        for name in SEAT_CONFIG_SECRET_FIELDS:
            os.environ.pop(f"MOTET_{name.upper()}", None)
            if config is not None and getattr(config, name, None) is not None:
                setattr(config, name, None)
    _log(
        f"SEAT_CONFIG_SET rag={os.environ.get('MOTET_ARTIFACT_RAG_ENABLED', '-')} "
        f"artifact_store={os.environ.get('MOTET_ARTIFACT_STORE_BACKEND', '-')} "
        f"credentials={'lease' if lease_credentials else '-'} fields={len(applied)}"
    )


def _apply_lifecycle_stamps(payload: dict) -> tuple:
    """Where this life runs (backend, shelf, snapshot, slot) into the environment; every role takes them.

    The seat's tenant log (``tenant_log``) is on only in a Firecracker
    seat, which it reads from ``MOTET_SEAT_LIFECYCLE_BACKEND``.
    """
    backend = str(payload.get("lifecycle_backend") or "").strip()
    if backend:
        os.environ["MOTET_SEAT_LIFECYCLE_BACKEND"] = backend
    shelf = str(payload.get("lifecycle_shelf") or "").strip()
    if shelf:
        os.environ["MOTET_SEAT_LIFECYCLE_SHELF"] = shelf
    snapshot_id = str(payload.get("lifecycle_snapshot_id") or "").strip()
    if snapshot_id:
        os.environ["MOTET_SEAT_LIFECYCLE_SNAPSHOT_ID"] = snapshot_id
    slot = payload.get("lifecycle_slot")
    if slot is not None and str(slot).strip() != "":
        os.environ["MOTET_SEAT_LIFECYCLE_SLOT"] = str(slot)
    return backend, shelf, snapshot_id, slot


def _apply_wake_log_level(payload: dict) -> None:
    """The console level the host set for this life (the wake's ``log_level``); none keeps the golden's."""
    level = str(payload.get("log_level") or "").strip().upper()
    if not level:
        return
    from motet.core.observability.logging import set_console_level

    set_console_level(level)
    os.environ["MOTET_LOG_LEVEL"] = level
    _log(f"CONSOLE_LEVEL level={level}")


def _apply_seat(payload: dict) -> None:
    """Bind this restore to its seat (and, for a worker seat, its worker id).

    ``seat_id`` names the slot's occupant on the host and is stamped on every
    wake; a resume without one raises before anything is applied (a
    restored snapshot would otherwise keep the id it was cut under).
    ``worker_id`` is present only in a worker seat's resume. Lifecycle
    stamps apply to every seat.
    """
    seat_id = str(payload.get("seat_id") or "").strip()
    if not seat_id:
        raise RuntimeError("the resume names no seat_id: the host stamps one on every wake")
    _apply_wake_log_level(payload)
    _apply_wake_secrets(payload)
    _apply_wake_network(payload)
    os.environ["MOTET_SEAT_ID"] = seat_id
    worker_raw = str(payload.get("worker_id") or "").strip()
    worker_id = "-"
    if worker_raw:
        from motet.core.workers.worker_utils import role_prefixed

        os.environ["MOTET_WORKER_ID"] = worker_raw
        _apply_wake_concurrency(payload)
        _apply_wake_seat_config(payload)
        worker_id = role_prefixed(worker_raw)
        try:
            from motet.core.workers.tasks import _worker_context_cache

            ctx = _worker_context_cache.get(os.getpid())
            if isinstance(ctx, dict):
                ctx["worker_id"] = worker_id
        except Exception as exc:
            _log(f"SEAT_CACHE_WARN {type(exc).__name__}: {exc}")
    backend, shelf, snapshot_id, slot = _apply_lifecycle_stamps(payload)
    _log(
        f"SEAT_SET seat_id={seat_id or '-'} worker_id={worker_raw or '-'} prefixed={worker_id} "
        f"backend={backend or '-'} shelf={shelf or '-'} "
        f"snapshot={snapshot_id or '-'} slot={slot if slot is not None else '-'}"
    )
    if payload.get("bundle_id"):
        # A hosted bundle's seat: its bundle, tenant and packages disk come with each wake.
        from motet.core.seat.bundle import apply_bundle_wake

        apply_bundle_wake(payload)
    kind = str(payload.get("worker_kind") or "")
    if kind:
        # A media or device broker seat: its kind and tenant come with each wake.
        from motet.core.workers.components import KIND_DEVICE_BROKER

        if kind == KIND_DEVICE_BROKER:
            from motet.core.seat.device_broker import apply_device_broker_wake

            apply_device_broker_wake(payload)
        else:
            from motet.core.seat.media import apply_media_wake

            apply_media_wake(payload)


def _wait_resume() -> dict:
    data = _poll_json(RESUME_URL, label="QUIESCED waiting_for_resume")
    _apply_wall_clock(data, source="resume")
    _apply_seat(data)
    _log(
        "RESUME_SEEN source=http "
        f"worker_id={os.environ.get('MOTET_WORKER_ID')}"
    )
    return data


def _apply_identity(ident: dict) -> None:
    """Connection endpoints for every seat; worker identity for worker seats only.

    Every guest gets ``MOTET_SEAT_ID``; a worker seat also gets
    ``MOTET_WORKER_ID``.
    """
    seat_id = str(ident.get("seat_id") or "").strip()
    if not seat_id:
        raise RuntimeError("the identity names no seat_id: the host stamps one on every seat")
    _apply_dns(ident)
    worker_id = str(ident.get("worker_id") or "").strip()
    redis_url = str(ident.get("redis_url") or "").strip()
    os.environ["MOTET_SEAT_ID"] = seat_id
    if worker_id:
        os.environ["MOTET_WORKER_ID"] = worker_id
    else:
        os.environ.pop("MOTET_WORKER_ID", None)
    if redis_url:
        os.environ["MOTET_REDIS_URL"] = redis_url
        os.environ["MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL"] = redis_url
    else:
        # MCP server and workspace seats reach nothing of the platform:
        # nothing baked into the image may point them at Valkey either.
        for name in ("MOTET_REDIS_URL", "MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL", "MOTET_REDIS_SSL_CERT_REQS"):
            os.environ.pop(name, None)
        _log("IDENTITY_NO_REDIS role has no platform endpoints")
    if ident.get("redis_ssl_cert_reqs"):
        os.environ["MOTET_REDIS_SSL_CERT_REQS"] = str(ident["redis_ssl_cert_reqs"])
    elif redis_url.startswith("rediss://"):
        os.environ["MOTET_REDIS_SSL_CERT_REQS"] = "NONE"
    os.environ["MOTET_REDIS_SOCKET_TIMEOUT"] = str(
        ident.get("redis_socket_timeout") or _DEFAULT_REDIS_SOCKET_TIMEOUT_S
    )
    os.environ["MOTET_VALKEY_CLIENT"] = "redis"
    os.environ["MOTET_WORKER_BLANK_POOL"] = "1"
    os.environ["MOTET_WORKER_POOL"] = "asyncio"
    os.environ["MOTET_WORKER_INPROCESS"] = "1"
    os.environ["MOTET_WORKER_CONCURRENCY"] = str(ident.get("concurrency") or "64")
    os.environ["MOTET_REDIS_MAX_CONNECTIONS"] = str(
        ident.get("redis_max_connections") or "96"
    )
    os.environ["MOTET_REDIS_PUBSUB_MAX_CONNECTIONS"] = str(
        ident.get("redis_pubsub_max_connections") or "8"
    )
    os.environ["MOTET_MCP_ENABLED"] = "false"
    if ident.get("drain_timeout"):
        os.environ["MOTET_FC_DRAIN_TIMEOUT"] = str(ident["drain_timeout"])
    os.environ.pop("MOTET_WORKER_ASSIGNED_TENANT_ID", None)
    # identity.json is served to golden boots and is captured by every
    # snapshot: it never carries secrets. The vault lease and the env
    # secrets ride resume.json only (_apply_wake_secrets).

    if ident.get("embedding_endpoint"):
        os.environ["MOTET_EMBEDDING_TOPOLOGY"] = "sibling"
        os.environ["MOTET_EMBEDDING_ENDPOINT"] = str(ident["embedding_endpoint"])
    if ident.get("postgres_url"):
        _log("IDENTITY_POSTGRES_URL_IGNORED seats hold no database credentials")
    if ident.get("artifact_s3_endpoint"):
        os.environ["MOTET_ARTIFACT_STORE_BACKEND"] = "s3"
        os.environ["MOTET_ARTIFACT_STORE_S3_ENDPOINT_URL"] = str(
            ident["artifact_s3_endpoint"]
        )
        os.environ["MOTET_ARTIFACT_STORE_S3_BUCKET"] = str(
            ident.get("artifact_s3_bucket") or "motet-artifacts"
        )
        # Credentials come from the host agent's identity fields
        # (MOTET_FC_GUEST_ARTIFACT_S3_ACCESS_KEY_ID / _SECRET_ACCESS_KEY);
        # nothing is hardcoded in the guest.
        for ident_key, env_name in (
            ("artifact_s3_access_key_id", "MOTET_ARTIFACT_STORE_S3_ACCESS_KEY_ID"),
            ("artifact_s3_secret_access_key", "MOTET_ARTIFACT_STORE_S3_SECRET_ACCESS_KEY"),
        ):
            value = ident.get(ident_key)
            if value is not None and str(value).strip() != "":
                os.environ[env_name] = str(value)
            else:
                os.environ.pop(env_name, None)
        os.environ["MOTET_ARTIFACT_STORE_S3_FORCE_PATH_STYLE"] = "true"
        os.environ["MOTET_ARTIFACT_STORE_S3_USE_SSL"] = "false"
        os.environ["MOTET_ARTIFACT_STORE_S3_REGION"] = "us-east-1"

    if _warm_stack is not None and redis_url:
        config = _warm_stack.config
        config.redis_url = redis_url
        if ident.get("embedding_endpoint"):
            config.embedding_topology = "sibling"
            config.embedding_endpoint = str(ident["embedding_endpoint"])


def _attach_embedding_client() -> None:
    """Build the sibling embedding client without a /model_info probe.

    The service is kept in ``_embedding_service`` so a wake can retarget it
    (``_retarget_embedding_client``).
    """
    global _embedding_service
    from motet.core.embedding import create_embedding_service
    from motet.core.workers.tasks import adopt_prewarmed_worker_graph

    endpoint = os.environ.get("MOTET_EMBEDDING_ENDPOINT")
    if not endpoint or _warm_stack is None:
        return
    service = create_embedding_service(
        default_model=_warm_stack.config.embedding_model,
        topology="sibling",
        endpoint=endpoint,
        request_timeout_seconds=_warm_stack.config.embedding_request_timeout_seconds,
        max_attempts=_warm_stack.config.embedding_request_max_attempts,
        retry_backoff_seconds=_warm_stack.config.embedding_retry_backoff_seconds,
        circuit_breaker_failure_threshold=(
            _warm_stack.config.embedding_circuit_breaker_failure_threshold
        ),
        circuit_breaker_recovery_timeout_seconds=(
            _warm_stack.config.embedding_circuit_breaker_recovery_timeout_seconds
        ),
        max_batch_size=_warm_stack.config.embedding_request_max_batch,
        batch_timeout_seconds=_warm_stack.config.embedding_batch_timeout_seconds,
    )
    adopt_prewarmed_worker_graph(_warm_stack, embedding_service=service)
    _embedding_service = service


def _retarget_embedding_client(endpoint: str) -> None:
    """Point the golden's embedding service at the wake's endpoint.

    The worker context, the function-discovery store and the commands hold
    the service object or its bound ``embed``, so swapping its HTTP client in
    place moves every one of them. The golden's endpoint is the host that cut
    it; a seat woken on another host, or after the platform's address
    changed, must not call it. A seat with no service (an MCP server) has
    nothing to move.
    """
    service = _embedding_service
    if service is None:
        return
    prev = getattr(service, "endpoint", None)
    try:
        moved = service.retarget(endpoint)
    except ValueError as exc:
        _log(f"WAKE_EMBEDDING_SKIP {exc}")
        return
    if moved:
        _log(f"WAKE_EMBEDDING prev={prev or '-'} next={service.endpoint}")


def _reset_redis_singletons() -> list:
    """Drop every registered snapshot-unsafe singleton (ADR-0154 obligation 4).

    At the golden warm-up these are localhost pools created while warming
    MotetStack before identity; at a quiesce they are whatever the seat
    built since its wake. Each owning module registers its own reset
    (``snapshot_state``); what was actually held is logged. Returns the
    event observers the reset took out, for the wake to re-register.
    """
    from motet.core.distributed.snapshot_state import reset_snapshot_unsafe
    from motet.core.workers.event_observer_manager import take_saved_observers

    dropped = reset_snapshot_unsafe()
    _log(f"SNAPSHOT_UNSAFE_DROPPED {','.join(dropped) or '-'}")
    return take_saved_observers()


def _restore_event_observers(observers: list) -> None:
    from motet.core.workers.event_observer_manager import register_event_observer

    for observer in observers:
        register_event_observer(observer)


def _rebind_broker() -> None:
    """Point the preloaded broker at Compose Valkey without dropping tasks."""
    from redis.asyncio.connection import BlockingConnectionPool

    from motet.core.workers.taskiq_app import broker, broker_connect_args

    if broker.connection_pool is None:
        url, ssl_kwargs = broker_connect_args()
        broker.connection_pool = BlockingConnectionPool.from_url(
            url=url,
            max_connections=None,
            **ssl_kwargs,
        )
    broker.consumer_name = os.environ.get("MOTET_WORKER_ID") or "motet"


def _rebind_event_bus() -> None:
    """Attach durable Redis to the EventBus created before identity existed."""
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import event_bus_channel
    from motet.core.workers import events

    bus = events.global_bus
    bus._durable_backend = "redis"
    bus._redis_channel = event_bus_channel(None)
    bus._redis = get_sync_redis_client("event_bus")


def _rebind_context_redis() -> None:
    """Point the worker context's Redis holders at this wake's endpoint and lease.

    Every command context is handed ``ctx["redis"]`` (stream events, off-loop
    Redis in bundle commands). It was built in the golden against the
    cutting host's gateway; a seat restored on another host that kept it
    would reach for that host's gateway, which its egress refuses (a bundle
    seat on dev-seat-2 lost 20 s per stream event, 2026-09-28).

    ``ctx["observer_manager"]`` (``motet.observer_manager``,
    ``motet.observe_events``) is the process's event observer manager. The
    snapshot reset stops it and drops it; the wake's observers start on a
    new one. The context gets that one, so a command's observer is
    delivered to after a wake.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.workers.tasks import _worker_context_cache

    ctx = _worker_context_cache.get(os.getpid())
    if not isinstance(ctx, dict):
        return
    if "redis" in ctx:
        ctx["redis"] = get_sync_redis_client()
        _log("CONTEXT_REDIS_REBOUND")
    if ctx.get("observer_manager") is not None:
        from motet.core.workers.event_observer_manager import get_event_observer_manager

        ctx["observer_manager"] = get_event_observer_manager()
        _log("CONTEXT_OBSERVER_MANAGER_REBOUND")


def _rebind_memory_store() -> None:
    """Rebuild the stack's memory store from post-identity env.

    The golden's store is built at bake — before the seat has a Redis URL or
    a vault lease — so whatever it holds (an in-memory fallback, a
    localhost-pool client, a keyless encryption service) silently reads and
    writes nothing shared. Chat Explorer history lives in Valkey; the seat
    must serve it from there. MemoryManager resolves ``stack.memory`` per
    call, so swapping the store here is enough.
    """
    from motet.core.distributed.redis_manager import get_redis_manager
    from motet.core.memory.redis_store import RedisStore
    from motet.core.stack import _STACK_MEMORY_TEMPLATE_TENANT

    if (os.environ.get("MOTET_MEMORY_BACKEND") or "").strip().lower() != "redis":
        _log("MEMORY_REBIND_SKIP backend=not_redis")
        return
    stacks = _seat_stacks()
    if not stacks:
        _log("MEMORY_REBIND_SKIP no_stack")
        return
    client = get_redis_manager().get_sync_binary_client("memory_store")
    store = RedisStore(
        redis_client=client,
        project_id="default",
        tenant_id=_STACK_MEMORY_TEMPLATE_TENANT,
    )
    for stack in stacks.values():
        old = type(getattr(stack, "memory", None)).__name__
        stack.memory = store
        _log(f"MEMORY_STORE_REBOUND old={old} new=RedisStore")


def _seat_stacks() -> dict:
    """The stacks this seat serves commands with: the worker context's and the golden's.

    Reads the worker module only when it is loaded: a seat of another role
    has no worker graph (and its image may not have Taskiq).
    """
    tasks = sys.modules.get("motet.core.workers.tasks")
    cache = getattr(tasks, "_worker_context_cache", None) or {}
    ctx = cache.get(os.getpid()) or {}
    return {id(s): s for s in (ctx.get("stack"), _warm_stack) if s is not None}


class _LazyMemoryVectorStore:
    """The seat's memory vector store for one wake, built on its first use.

    Built on the wake path it added about half a second to a worker wake on
    dev-ovh (1.90 to 2.48 s); the first memory call (a recall, a search, a
    vector index) builds it instead and every later call reuses it. ``MEMORY_VECTOR_ATTACHED`` is logged when it is built. Two first
    calls at once may both build; each store is complete and the last one
    is kept.
    """

    def __init__(self, config: Any, service: Any, stack_count: int) -> None:
        self._config = config
        self._service = service
        self._stack_count = stack_count
        self._store: Any = None

    def _built(self) -> Any:
        store = self._store
        if store is None:
            from motet.core.stack import build_memory_vector_store

            store = build_memory_vector_store(
                self._config,
                embedding_fn=self._service.embed,
                query_embedding_fn=self._service.embed_query,
                embedding_dim=self._service.get_embedding_dimension(),
            )
            self._store = store
            _log(f"MEMORY_VECTOR_ATTACHED dim={store._dim} stacks={self._stack_count}")
        return store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._built(), name)


def _attach_memory_vector_store() -> None:
    """Give the seat's stacks the long-term memory vector store for this wake.

    The golden warms its stack with vector memory off: at bake there is no
    Valkey URL and no embedding endpoint. Without a store a seat cannot run
    a semantic ``core.memory_recall`` (Manage's memory search) and never
    queues ``core.memory_vector_index`` after a store, so its tenant's index
    stays empty. Each wake installs a ``_LazyMemoryVectorStore`` over the
    wake's Valkey and the retargeted embedding service (no I/O here: the
    store is built on first use); ``_drop_memory_vector_store`` takes it out
    before every snapshot. The store creates no index (a seat never does).
    """
    if not env_flag("MOTET_ENABLE_VECTOR_MEMORY"):
        _log("MEMORY_VECTOR_OFF reason=disabled")
        return
    service = _embedding_service
    if service is None:
        _log("MEMORY_VECTOR_OFF reason=no_embedding_service")
        return
    stacks = _seat_stacks()
    if not stacks:
        _log("MEMORY_VECTOR_OFF reason=no_stack")
        return
    config = next(iter(stacks.values())).config
    store = _LazyMemoryVectorStore(config, service, len(stacks))
    for stack in stacks.values():
        stack.vector = store
        stack.config.enable_vector_memory = True


def _drop_memory_vector_store() -> bool:
    """Snapshot reset: the store holds a client bound to this wake's Valkey identity."""
    dropped = False
    for stack in _seat_stacks().values():
        if getattr(stack, "vector", None) is not None:
            stack.vector = None
            dropped = True
    return dropped


register_snapshot_unsafe("memory_vector_store", _drop_memory_vector_store)


def _arm_hibernate(shutdown_event: Any, loop: Any, *, sync_first: bool = False) -> Dict[str, Any]:
    """End Taskiq listen when the host serves hibernate.json; returns the request, filled in when it is seen.

    ``sync_first`` (a seat with a volume): write the guest's disks as soon
    as the request is seen, from this thread. The host ends the VM of a seat
    whose quiesce does not finish in time, and what was written before the
    request is on the volume whatever held the quiesce up.
    """
    request: Dict[str, Any] = {}

    def _run() -> None:
        while True:
            try:
                with urllib.request.urlopen(HIBERNATE_URL, timeout=0.2) as resp:
                    request.update(json.loads(resp.read().decode()))
                _log("HIBERNATE_SEEN source=http")
                if sync_first:
                    os.sync()
                loop.call_soon_threadsafe(shutdown_event.set)
                return
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
                time.sleep(HIBERNATE_POLL_S)

    threading.Thread(
        target=_run, daemon=True, name="fc-hibernate-watch"
    ).start()
    return request


def _await_wake(label: str, *, answered: Dict[str, Any], quiesce_again: Optional[Callable[[], None]] = None) -> dict:
    """The next wake payload; until it comes, ``quiesce_again`` answers every hibernate request after ``answered``.

    A hibernate that fails once the guest has quiesced (the host could not
    write its memory file) leaves this guest running and quiesced, and a
    tenant Valkey in it still takes writes. The host's next stop or
    hibernate of the seat serves a new ``hibernate.json`` (another
    ``unix_time``) and waits for the marker again: ``quiesce_again`` writes
    the guest's disks and posts it. It runs on a thread, so the wake poll
    stays as fast as it is alone. A restored guest finds no request: the
    host clears it before a start.
    """
    if quiesce_again is None:
        return _poll_json(RESUME_URL, label=label)
    done = threading.Event()

    def _run() -> None:
        last = answered.get("unix_time")
        while not done.wait(HIBERNATE_POLL_S):
            try:
                with urllib.request.urlopen(HIBERNATE_URL, timeout=0.2) as resp:
                    asked = json.loads(resp.read().decode()).get("unix_time")
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
                continue  # nothing served, or no answer: look again
            if asked == last or done.is_set():
                continue
            last = asked
            _log("HIBERNATE_SEEN source=http again=yes")
            quiesce_again()

    threading.Thread(target=_run, daemon=True, name="fc-hibernate-again").start()
    try:
        return _poll_json(RESUME_URL, label=label)
    finally:
        done.set()


# The guest's side of the host link; sockets to it are the seat's own.
_HOST_GATEWAY = os.environ.get("MOTET_FC_GUEST_HOST_IP", "192.168.127.1")


def _meminfo_mib(field: str) -> int:
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key == field:
                    return int(rest.split()[0]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return -1


_DROP_CACHES_PATH = "/proc/sys/vm/drop_caches"


def drop_page_cache_for_snapshot() -> int:
    """With ``MOTET_FC_DROP_CACHE_AT_QUIESCE=1``, drop the guest's page cache before a quiesce marker.

    Returns the MiB it freed (-1 when it could not, 0 when off). The cache
    is the largest part of a version's memory file; with the guest booted
    ``init_on_free=1`` the freed pages are zeros the host leaves out of the
    file, so a version is smaller and a cold burst reads less. Off by
    default: every single wake then reads back from its disks what the drop
    took out (0.2-1 s on dev, a bundle seat's the most). Dirty pages are
    written to the guest's own disk first (``sync``), since only clean pages
    can be dropped.
    """
    if not env_flag("MOTET_FC_DROP_CACHE_AT_QUIESCE", False):
        return 0
    t0 = time.monotonic()
    before = _meminfo_mib("Cached")
    try:
        os.sync()
        with open(_DROP_CACHES_PATH, "w") as fh:
            fh.write("1\n")
    except OSError as exc:
        _log(f"PAGE_CACHE_DROP_FAILED {type(exc).__name__}: {exc}")
        return -1
    after = _meminfo_mib("Cached")
    freed = max(before - after, 0) if before >= 0 and after >= 0 else -1
    _log(f"PAGE_CACHE_DROPPED cached_mib_before={before} cached_mib_after={after} seconds={time.monotonic() - t0:.2f}")
    return freed


def flush_guest_tcp(gateway: str = _HOST_GATEWAY) -> int:
    """Destroy every established TCP socket in the guest that is not to the host gateway.

    A child's keep-alive connection frozen into a warm snapshot comes back
    with no NAT state behind it, and the child retransmits into nothing
    (github-mcp-server on dev-ec2 hung its first call after a warm
    restore). Resetting it before the snapshot makes the child reconnect
    on its next use. ``ss -K`` (INET_DIAG_DESTROY; the firecracker-ci guest
    kernel has it) resets the socket locally, so the owning process sees
    ECONNRESET on its next read or write. Returns the number destroyed; -1
    when ``ss`` could not run (logged, not fatal: the snapshot is still
    coherent, the child's next call may just take a TCP timeout to notice).
    """
    import subprocess

    try:
        result = subprocess.run(
            ["ss", "-K", "-H", "-t", "-n", "state", "established", "not", "dst", f"{gateway}/32"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _log(f"GUEST_TCP_FLUSH_FAILED error={type(exc).__name__}: {exc}")
        return -1
    killed = [ln for ln in result.stdout.splitlines() if ln.strip()]
    if result.returncode != 0:
        _log(f"GUEST_TCP_FLUSH_FAILED rc={result.returncode} err={result.stderr.strip()[:160]!r}")
        return -1
    _log(f"GUEST_TCP_FLUSHED killed={len(killed)}")
    return len(killed)


def run_golden_cycle(server: Any, role: Any, ident: dict, *, on_wake: Optional[Any] = None) -> int:
    """The loop of a linked role; never returns.

    ``server`` holds the life's ``secret`` and has ``listen`` and
    ``quiesce``: a ``motet.core.seat.link.LinkServer`` (the workspace seat),
    or the MCP server seat's, which serves a stream link and no socket.

    Golden marker, then for each life: take the resume payload, set the
    link secret, run ``on_wake(resume)`` (which returns extra ``SEAT_SET``
    fields), listen, wait for hibernate, quiesce the server, flush the
    guest's outbound TCP, print the quiesce marker with the server's
    suffix, wait for the next resume (a volume role answers a newer
    hibernate request meanwhile, ``_await_wake``), and flush the outbound TCP again
    (a child's connections from before the snapshot have no NAT state). The markers are the role's
    (``motet.core.seat.roles``), the contract with the host.
    """
    import asyncio

    waiting = f"{role.quiesce_marker.split()[0]} waiting_for_resume"
    one_shot = ident.get(ONE_SHOT_KEY)
    if one_shot is None:
        _mark(f"{role.golden_marker} waiting_for_resume", snapshot=True)
        resume = _poll_json(RESUME_URL, label=waiting)
    else:
        # No golden and no host to snapshot it: this life is the only one.
        resume = one_shot
        _log(f"RESUME_SEEN source=env role={role.name}")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    while True:
        server.secret = str(resume.get("link_secret") or "")
        set_marker_key(str(resume.get("marker_key") or ""))
        # A restored guest's clock stands where the snapshot left it (an MCP
        # child checking a token's expiry, a workspace command's date, and the
        # tenant log's times read it); every resume carries the host's time.
        _apply_wall_clock(resume, source="resume")
        # Linked roles skip _apply_seat (their secrets ride the link), but
        # the lifecycle stamps are theirs too: the tenant log reads them.
        _apply_lifecycle_stamps(resume)
        extra = on_wake(resume) if on_wake is not None else ""
        _log(f"SEAT_SET seat_id={resume.get('seat_id') or ident.get('seat_id')} role={role.name}{extra or ''}")
        loop.run_until_complete(server.listen())
        if one_shot is not None:
            # A one-shot seat is never hibernated: its release removes it.
            loop.run_forever()
            return 0
        hibernate = asyncio.Event()
        request = _arm_hibernate(hibernate, loop, sync_first=role.has_volume)
        loop.run_until_complete(hibernate.wait())
        suffix = loop.run_until_complete(server.quiesce())
        flush_guest_tcp()
        drop_page_cache_for_snapshot()

        def _mark_quiesced(suffix: str = suffix) -> None:
            _mark(" ".join(part for part in (role.quiesce_marker, suffix, _quiesce_summary()) if part), snapshot=True)

        def _quiesce_again() -> None:
            # The server admits nothing and its processes are frozen since the quiesce: the disks are all there is.
            os.sync()
            _mark_quiesced()

        _mark_quiesced()
        resume = _await_wake(waiting, answered=request, quiesce_again=_quiesce_again if role.has_volume else None)
        _log(f"RESUME_SEEN source=http role={role.name}")
        # A child may have reconnected between the flush and the snapshot;
        # whatever it holds now has no NAT state behind it. Reset it before
        # the owner attaches, so it errors at once instead of hanging.
        flush_guest_tcp()


def _use_uvloop_after_restore() -> bool:
    return env_flag("MOTET_FC_USE_UVLOOP")


def _new_post_restore_loop() -> Any:
    """Event loop for work after a Firecracker snapshot restore.

    Default is the stdlib loop. Two uvloop issues showed up in the lab
    and they are different:

    * Wrong loop: ``run_async_safe`` plus a new uvloop left Redis
      futures attached to the previous loop. Groups are declared on
      the listen loop itself — that is the usage fix.
    * Constructor hang: ``uvloop.new_event_loop()`` itself blocked
      indefinitely after restore on nested KVM (libuv loop init,
      likely io_uring / timerfd after the guest clock jump). The
      stdlib constructor does not hang.

    Opt in with ``MOTET_FC_USE_UVLOOP=1`` to re-validate on real KVM.
    ``UV_USE_IO_URING=0`` is set at import so a uvloop attempt uses
    epoll. Observer threads always use the stdlib loop.
    """
    import asyncio

    if _use_uvloop_after_restore():
        import uvloop

        _log("LISTEN_LOOP_BACKEND uvloop")
        return uvloop.new_event_loop()
    _log("LISTEN_LOOP_BACKEND stdlib")
    return asyncio.new_event_loop()
LOOP_WATCHDOG_STALL_S = env_float("MOTET_FC_LOOP_WATCHDOG_STALL_S", 5.0)


_GUEST_MEM_FIELDS = (
    "MemTotal", "MemFree", "MemAvailable", "Cached", "Buffers", "AnonPages", "Shmem", "Slab", "SwapFree",
)


def _guest_mem_summary() -> str:
    """The guest's memory breakdown from /proc/meminfo in MiB (``memfree_mib=…``).

    Printed on a loop stall and on every quiesce marker: the host reads it
    from the marker line, so a version's size can be set against what the
    guest held (its page cache, its heap) when it was written.
    """
    try:
        fields = {}
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in _GUEST_MEM_FIELDS:
                    fields[key] = int(rest.split()[0]) // 1024
        return " ".join(f"{k.lower()}_mib={v}" for k, v in sorted(fields.items()))
    except (OSError, ValueError, IndexError):
        return "meminfo=unavailable"


# The bundle process's cgroup (``motet.core.bundles.process.launcher``): its own peak and OOM count.
BUNDLE_CGROUP = "/sys/fs/cgroup/motet-bundle"
# The OOM kill count at the last quiesce; it lives in guest memory, so a
# restored version carries the count its run started from.
OOM_BASELINE_PATH = "/run/motet/oom_kills_at_quiesce"
VMSTAT_PATH = "/proc/vmstat"


def _read_int(path: str, key: str = "") -> Optional[int]:
    """The integer in ``path``, or on its line starting ``key``; None when unreadable."""
    try:
        with open(path) as fh:
            for line in fh:
                parts = line.split()
                if not key and parts:
                    return int(parts[0])
                if key and len(parts) >= 2 and parts[0] == key:
                    return int(parts[1])
    except (OSError, ValueError):
        return None
    return None


def _largest_process_peak_kib() -> int:
    """The largest ``VmHWM`` of any process in the guest, in KiB (an MCP server's child, a worker)."""
    peak = 0
    try:
        pids = [pid for pid in os.listdir("/proc") if pid.isdigit()]
    except OSError:
        return 0
    for pid in pids:
        peak = max(peak, _read_int(f"/proc/{pid}/status", "VmHWM:") or 0)
    return peak


def _seat_usage_summary() -> str:
    """``peak_mib=N oom_kills=M`` for the quiesce marker: what this seat's run used.

    Peak: the bundle process's cgroup ``memory.peak`` on a bundle seat, else
    the largest process ``VmHWM``; both count from the process's start, so a
    warm run's peak includes the runs restored before it. OOM kills: the
    bundle cgroup's ``memory.events`` ``oom_kill``, else the guest's
    ``/proc/vmstat`` ``oom_kill``, less the count at the last quiesce, so
    the number is this run's. Never raises: an unreadable value is left out.
    """
    parts = []
    peak_bytes = _read_int(os.path.join(BUNDLE_CGROUP, "memory.peak"))
    peak_mib = peak_bytes // (1 << 20) if peak_bytes is not None else _largest_process_peak_kib() // 1024
    if peak_mib > 0:
        parts.append(f"peak_mib={peak_mib}")
    total = _read_int(os.path.join(BUNDLE_CGROUP, "memory.events"), "oom_kill")
    if total is None:
        total = _read_int(VMSTAT_PATH, "oom_kill")
    if total is not None:
        baseline = _read_int(OOM_BASELINE_PATH) or 0
        parts.append(f"oom_kills={max(total - baseline, 0)}")
        try:
            os.makedirs(os.path.dirname(OOM_BASELINE_PATH), exist_ok=True)
            with open(OOM_BASELINE_PATH, "w") as fh:
                fh.write(str(total))
        except OSError as exc:
            _log(f"OOM_BASELINE_UNWRITTEN error={exc}")
    return " ".join(parts)


def _quiesce_summary() -> str:
    """What a quiesce marker carries after its role's words: the guest's memory and this run's usage."""
    return " ".join(part for part in (_guest_mem_summary(), _seat_usage_summary()) if part)


def _format_thread_stack(frame: Any, limit: int = 20) -> str:
    """Innermost-first ``file:line:func`` chain for a sampled frame."""
    import traceback

    entries = traceback.extract_stack(frame)[-limit:]
    return " < ".join(
        f"{os.path.basename(fs.filename)}:{fs.lineno}:{fs.name}" for fs in reversed(entries)
    )


def _arm_loop_watchdog(loop: Any, stall_seconds: float = LOOP_WATCHDOG_STALL_S) -> Any:
    """Log ``LOOP_STALL`` with the loop thread's stack when the loop stops ticking.

    A heartbeat task bumps a timestamp every ``stall_seconds / 4``; a daemon
    thread samples it and, once the running loop has been silent for
    ``stall_seconds``, logs the loop thread's Python stack (innermost first)
    plus /proc/meminfo, repeats every ``stall_seconds`` while the stall
    lasts, and logs ``LOOP_STALL_END`` with the total once the loop ticks
    again. Synchronous work on the loop thread (a slow fork, a sync Redis
    wait, a Rich traceback render) shows up here by name. A loop that is
    not running (between run_until_complete calls) is not a stall.
    MOTET_FC_LOOP_WATCHDOG=0 disables it. Returns the heartbeat task.
    """
    import asyncio

    if not env_flag("MOTET_FC_LOOP_WATCHDOG", default=True):
        return None
    state = {"beat": time.monotonic(), "thread_id": threading.get_ident()}
    interval = max(stall_seconds / 4, 0.05)

    async def _heartbeat() -> None:
        state["thread_id"] = threading.get_ident()
        while True:
            state["beat"] = time.monotonic()
            await asyncio.sleep(interval)

    def _watch() -> None:
        stalled_since = None
        next_report = 0.0
        while not loop.is_closed():
            time.sleep(interval)
            if not loop.is_running():
                state["beat"] = time.monotonic()
                stalled_since = None
                continue
            silent = time.monotonic() - state["beat"]
            if silent < stall_seconds:
                if stalled_since is not None:
                    _log(f"LOOP_STALL_END seconds={time.monotonic() - stalled_since:.1f}")
                    stalled_since = None
                continue
            if stalled_since is None:
                stalled_since = state["beat"]
                next_report = 0.0
            if time.monotonic() < next_report:
                continue
            next_report = time.monotonic() + stall_seconds
            frame = sys._current_frames().get(int(state["thread_id"]))
            stack = _format_thread_stack(frame) if frame is not None else "no-frame"
            _log(f"LOOP_STALL seconds={silent:.1f} {_guest_mem_summary()} stack={stack}")

    task = loop.create_task(_heartbeat())
    threading.Thread(target=_watch, daemon=True, name="fc-loop-watchdog").start()
    return task


def main() -> int:
    """Boot the guest, read its role, run exactly one seat runtime (ADR-0153).

    The role (``motet.core.seat.roles``) decides what to preload and what
    to run: the guest's disk is its role's, so the worker graph can only be
    imported on a seat whose image holds it. The
    host writes the identity before the VM boots, so reading it first
    costs nothing.
    """
    from motet.core.workers.taskiq_slim import stub_taskiq_admin_middleware

    stub_taskiq_admin_middleware()
    _configure_seat_process()
    from motet.core.seat.roles import role_for_identity

    ident = _wait_identity()
    role = role_for_identity(ident.get("role"))
    role.preload()
    _apply_identity(ident)
    return role.run(ident)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        _log(f"FC_WORKER_FAIL {type(exc).__name__}: {exc}{_failure_site(exc)}")
        raise
