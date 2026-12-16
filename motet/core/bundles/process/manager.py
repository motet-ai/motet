"""
Motet - Bundle process manager

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    The life of a bundle seat's bundle process. ``BundleProcess`` listens
    on the seat's session socket, starts the process through the backend's
    launcher (or waits for the bundle container's init to start it), takes
    its ``ready``, asks it to ``describe`` itself, and then:

    - **calls**: ``call()`` sends a command or tool call and serves the
      process's upcalls on the calling thread (the command's thread, with
      its context) until the reply comes. Past the call's deadline the call
      is answered as timed out, ``cancel`` is sent, and the abandoned thread
      is counted; when the count reaches
      ``MOTET_BUNDLE_PROCESS_HUNG_RESTART`` (default 8) the process is
      restarted and calls in flight fail with ``ProcessGone``.
    - **crash**: when the session closes and the process is gone, calls in
      flight fail with ``ProcessGone`` and a new process is started (the
      init restarts it on Docker; the runtime reconnects either way).
    - **hooks**: ``hooks(kind)`` runs the bundle's ``on_hibernate`` /
      ``on_wake`` hooks in the process; the lifecycle-hook runner
      (``lifecycle_hooks.register_hook_runner``) calls it.
    - **snapshots**: ``quiesce()`` has the process settle its heap and
      closes the session and the listener, so no established socket is in
      the snapshot; ``reopen()`` listens again on the wake and the process
      reconnects.
    - **hot deploy**: ``reload()`` asks the process to drain and exit, and
      takes the new process that comes up on the new code.

    One process per bundle per seat, in ``_processes``;
    ``load_bundle_process`` is what the seat's bundle load calls.

Dependencies:
    - motet.core.bundles.process.session / servicer / launcher
    - motet.core.distributed.snapshot_state: the quiesce registration
    - motet.core.bundles.lifecycle_hooks: the hook runner registration

Usage:
    from motet.core.bundles.process.manager import load_bundle_process, process_for
    described = load_bundle_process("hosted-demo", Path("/tmp/imf_bundles/hosted-demo"))
    process_for("hosted-demo").call("command", "hosted-demo.format_table", {"rows": []}, motet)

Notes:
    - With a launcher that gives the process no network (bwrap, the Docker
      pair) the manager serves its egress proxy (``egress.py``) beside the
      session socket, closes it at quiesce and stop, and opens it again
      with the listener. The proxy is held to the hosts the bundle's
      ``config/exec.yaml`` declares (``bundle_network``: ``network:`` with
      ``hosts`` or ``none``); a bundle that declares none, or ``open``,
      reaches any public host. The declaration is read again when a reload
      names another tree. A declaration that cannot be read leaves the
      process no network. With a launcher that leaves the process the
      seat's network (``plain``) nothing enforces a declared list, and the
      manager logs ``bundle_network_not_enforced``.
    - A Lockbox value the runtime served to the process
      (``motet.lockbox.use``) is kept out of everything the process sends
      back: the manager holds one ``ServedValues`` per process, the
      servicer remembers each value there and scrubs every upcall and
      notification with it, and ``_finish`` scrubs a call's result, its
      error text and its traceback. A ``log`` notification outside a call
      is scrubbed the same way. An exact copy is replaced with ``***``;
      the declared hosts bound what an encoded one can reach.
    - ``MOTET_BUNDLE_PROCESS_READY_SECONDS`` (default 60) bounds a start;
      a process the launcher started that exits first (an import error)
      fails the start or the reload at once, with its exit code and the
      ``import_failed`` line (or its last output) as the reason.
      ``MOTET_BUNDLE_PROCESS_READY_SECONDS`` also bounds a reload,
      ``MOTET_BUNDLE_PROCESS_HOOK_SECONDS`` a hook (default 5), and
      ``MOTET_BUNDLE_PROCESS_DRAIN_SECONDS`` (default 30) a reload's drain.
    - The process runs the host of the bundle's runtime (``bundle_runtime``,
      its ``config/exec.yaml`` ``runtime:``): the Python host, or for a Node
      runtime the TypeScript host of the bundle's own ``@motet/sdk``
      (``launcher.LaunchSpec``).
    - Once an upcall of a call answered Suspended, the call ends suspended
      whatever the process answers after (``_finish``): a body that caught
      the suspension still ends the slice.
    - One accept thread at a time takes the process's next connection. It
      decides to stop under the manager's lock, so a session that closes
      while it is still finishing the accept that opened it is taken up
      by that thread or by the next one, never by neither.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet_sdk.process import wire
from motet_sdk.process.served import ServedValues

from motet.core.bundles.process import launcher as _launcher
from motet.core.bundles.process.egress import EGRESS_SOCKET_NAME, EgressProxy
from motet.core.bundles.process.registration import remote_exception
from motet.core.bundles.process.servicer import CallServicer
from motet.core.bundles.process.session import (
    SOCKET_NAME,
    BundleSession,
    ReadyInfo,
    RemoteRequestError,
    SessionError,
    SessionListener,
)
from motet.core.utils.env import env_float, env_int

logger = structlog.get_logger(__name__)

ENV_READY_SECONDS = "MOTET_BUNDLE_PROCESS_READY_SECONDS"
ENV_HOOK_SECONDS = "MOTET_BUNDLE_PROCESS_HOOK_SECONDS"
ENV_DRAIN_SECONDS = "MOTET_BUNDLE_PROCESS_DRAIN_SECONDS"
ENV_HUNG_RESTART = "MOTET_BUNDLE_PROCESS_HUNG_RESTART"
DEFAULT_READY_S = 60.0
DEFAULT_HOOK_S = 5.0
DEFAULT_DRAIN_S = 30.0
DEFAULT_HUNG_RESTART = 8
DESCRIBE_TIMEOUT_S = 60.0
QUIESCE_TIMEOUT_S = 5.0
RESTART_BACKOFF_S = (0.5, 1.0, 2.0, 5.0, 10.0)
# How often a start or a reload checks that the process it launched is still alive while it waits for the connect.
EXIT_POLL_S = 0.25
# How long a dead process's output pump gets to drain what it read before the reason is quoted.
OUTPUT_DRAIN_S = 1.0


class BundleProcessError(RuntimeError):
    """The process could not be started, described or reached."""


class BundleCallTimeout(TimeoutError):
    """A call ran past its deadline; the runtime cancelled it."""


class BundleProcessGone(RuntimeError):
    """The process exited or its session closed while a call was in flight (retryable)."""

    recoverable = True


def bundle_runtime(bundle_dir: Path) -> str:
    """The runtime the bundle's ``config/exec.yaml`` names (``runtime:``), else the default.

    Read as written: lint and publish hold the value to the runtimes a release runs, so the launcher starts the
    host the version was published for.
    """
    import yaml

    from motet_sdk.bundle_build import EXEC_FILES
    from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, RUNTIME_KEY

    for name in EXEC_FILES:
        path = Path(bundle_dir) / name
        if not path.is_file():
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError, yaml.YAMLError) as exc:
            logger.warning("bundle_process_exec_unread", path=str(path), error=str(exc))
            return DEFAULT_RUNTIME
        value = loaded.get(RUNTIME_KEY) if isinstance(loaded, dict) else None
        return str(value).strip() if isinstance(value, str) and value.strip() else DEFAULT_RUNTIME
    return DEFAULT_RUNTIME


def bundle_network(bundle_dir: Path) -> Optional[Tuple[str, ...]]:
    """The hosts the bundle's code may reach, as its ``config/exec.yaml`` declares them (``network:``).

    None for no declaration or ``open`` (any public host), ``()`` for
    ``none``, the hosts for ``hosts``. A file or a declaration that cannot
    be read is no network: lint and publish refuse both, so one on a seat
    is not the version that was published.
    """
    import yaml

    from motet_sdk.bundle_build import EXEC_FILES
    from motet_sdk.exec_config import NETWORK_OPEN, declared_network

    for name in EXEC_FILES:
        path = Path(bundle_dir) / name
        if not path.is_file():
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError("config/exec is not a mapping")
            declared = declared_network(loaded)
        except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
            logger.error("bundle_process_network_unread", path=str(path), error=str(exc))
            return ()
        if declared is None or declared.mode == NETWORK_OPEN:
            return None
        return tuple(declared.hosts)
    return None


# The exception a bundle's code lets through when a person's Lockbox entry gave no value (``motet_sdk.lockbox``).
ENTRY_UNAVAILABLE = "LockboxEntryUnavailable"


class BundleProcess:
    """One bundle's process inside this seat."""

    def __init__(self, bundle_id: str, bundle_dir: Path, *, launcher: Optional[_launcher.Launcher] = None,
                 socket_path: str = "", slots: int = 0, packages: str = "") -> None:
        self.bundle_id = bundle_id
        self.bundle_dir = Path(bundle_dir)
        self.launcher = launcher or _launcher.launcher_for()
        self.socket_path = socket_path or os.path.join(_launcher.socket_dir(), SOCKET_NAME)
        self.slots = int(slots) if slots else env_int("MOTET_WORKER_CONCURRENCY", 8)
        self.packages = packages or os.environ.get(_launcher.ENV_PACKAGES) or ""
        self._lock = threading.RLock()
        self._listener: Optional[SessionListener] = None
        self._session: Optional[BundleSession] = None
        self._launched: Optional[_launcher.Launched] = None
        self._described: Optional[Dict[str, Any]] = None
        self._stopping = False
        self._quiesced = False
        self._hung = 0
        self._restarts = 0
        self._acceptor: Optional[threading.Thread] = None
        self._session_ready = threading.Condition(self._lock)
        self._egress: Optional[EgressProxy] = None
        # The Lockbox values served to this bundle's process: scrubbed from everything it sends back, in every
        # call (its code may keep one past the call that asked, and the next call may run as another person).
        self._served = ServedValues()
        # The tree whose declared network the proxy holds (``_network``); None until read, and after a reload.
        self._network_dir: Optional[Path] = None
        self._network_hosts: Optional[Tuple[str, ...]] = None
        self.stats: Dict[str, Any] = {"calls": 0, "timeouts": 0, "restarts": 0, "sessions": 0}

    # --- logging ---

    def _log(self, line: str) -> None:
        """The runtime's own line about the process (never the bundle's output) to the log and the seat console."""
        logger.info("bundle_process", bundle_id=self.bundle_id, line=line)
        try:
            from motet.core.seat.entry import _log as seat_log
        except ImportError:
            return  # off a seat: the structured log is the console
        seat_log(f"BUNDLE_PROCESS bundle={self.bundle_id} {line}")

    # --- the listener and the process ---

    def _spec(self) -> _launcher.LaunchSpec:
        return _launcher.LaunchSpec(bundle_id=self.bundle_id, bundle_dir=str(self.bundle_dir), socket_path=self.socket_path,
                                    slots=self.slots, packages=self.packages, runtime=bundle_runtime(self.bundle_dir))

    def _ensure_listener(self) -> SessionListener:
        if self._listener is None or self._listener.closed:
            self._listener = SessionListener(self.socket_path)
        self._ensure_egress()
        return self._listener

    def _ensure_egress(self) -> None:
        """The process's only route out, beside its session socket, when the launcher gives it no network."""
        hosts, changed = self._network()
        if not getattr(self.launcher, "network_isolated", False):
            if changed and hosts is not None:
                # The process keeps the seat's own network: nothing here can hold it to the list.
                logger.warning("bundle_network_not_enforced", bundle_id=self.bundle_id, launcher=self.launcher.name,
                               hosts=list(hosts))
            return
        if self._egress is None:
            path = os.path.join(os.path.dirname(self.socket_path), EGRESS_SOCKET_NAME)
            self._egress = EgressProxy(path, bundle_id=self.bundle_id, hosts=hosts)
        elif changed:
            self._egress.hosts = hosts  # read per connection: the next one is held to the new tree's list
        if changed and hosts is not None:
            logger.info("bundle_network_listed", bundle_id=self.bundle_id, hosts=list(hosts))
        if not self._egress.listening:
            self._egress.start()

    def _network(self) -> Tuple[Optional[Tuple[str, ...]], bool]:
        """(the hosts the tree at ``bundle_dir`` declares, whether this call read them): once per tree and reload."""
        if self._network_dir == self.bundle_dir:
            return self._network_hosts, False
        self._network_hosts, self._network_dir = bundle_network(self.bundle_dir), self.bundle_dir
        return self._network_hosts, True

    def _close_egress(self) -> None:
        if self._egress is not None:
            self._egress.close()

    def _launch(self) -> None:
        launched = self.launcher.start(self._spec(), log=self._log)
        self._launched = launched
        if launched is not None:
            self._log(f"started pid={launched.pid} launcher={self.launcher.name}")
        else:
            self._log(f"waiting for the bundle container's process launcher={self.launcher.name}")

    def _on_process_log(self, params: Dict[str, Any]) -> None:
        """A ``log`` notification from the process: the runtime's log line, with any served value replaced."""
        fields = self._served.scrub({k: v for k, v in params.items() if k != "call"})
        logger.info("bundle_process_log", bundle_id=self.bundle_id, **fields)

    def _runtime_info(self) -> Dict[str, Any]:
        info: Dict[str, Any] = {"worker_id": os.environ.get("MOTET_WORKER_ID", "")}
        try:
            from motet import __version__

            info["version"] = __version__
        except Exception:
            pass
        return info

    def _on_session_closed(self, session: BundleSession) -> None:
        with self._lock:
            if self._session is not session:
                return  # replaced already (a restart, a reload, a quiesce): nothing to do
            self._session = None
        if self._stopping or self._quiesced:
            return
        self._log("session ended; waiting for the process to connect again")
        self._start_acceptor()

    def _accept(self, timeout: float) -> Optional[BundleSession]:
        listener = self._ensure_listener()
        session = listener.accept(timeout=timeout, runtime=self._runtime_info(), on_closed=self._on_session_closed)
        if session is None:
            return None
        session.on_log = self._on_process_log
        with self._session_ready:
            old = self._session
            self._session = session
            self._described = None
            self.stats["sessions"] += 1
            self._session_ready.notify_all()
        if old is not None and not old.closed:
            old.close()
        self._log(f"session pid={session.ready.pid} sdk={session.ready.sdk.get('name')}/{session.ready.sdk.get('version')} "
                  f"slots={session.ready.slots} language={session.ready.language or '-'}")
        return session

    def _start_acceptor(self) -> None:
        """Take the next connection in the background: a reconnect after a crash or a Docker restart.

        An accept thread that is still running is left to take it: it decides
        to stop only under ``_lock`` and clears ``_acceptor`` as it does, so a
        session that closes while that thread is finishing an accept is seen
        by it, and never falls between it and a new one.
        """
        with self._lock:
            if self._acceptor is not None and self._acceptor.is_alive():
                return
            self._acceptor = threading.Thread(target=self._accept_loop, daemon=True, name=f"bundle-accept-{self.bundle_id}")
            self._acceptor.start()

    def _accept_loop(self) -> None:
        attempt = 0
        while True:
            with self._lock:
                if self._stopping or self._quiesced or (self._session is not None and not self._session.closed):
                    if self._acceptor is threading.current_thread():
                        self._acceptor = None  # under the lock, so _start_acceptor starts the next one
                    return
            if self.launcher.owns_process:
                launched = self._launched
                if launched is None or not launched.alive():
                    code = launched.exit_code() if launched is not None else None
                    delay = RESTART_BACKOFF_S[min(attempt, len(RESTART_BACKOFF_S) - 1)]
                    tail: List[str] = []
                    if launched is not None:
                        launched.drain_output(OUTPUT_DRAIN_S)
                        tail = list(launched.stderr_tail)
                    from motet.core.seat import tenant_log

                    summary = tenant_log.emit_process_exit(f"bundle process {self.bundle_id}", code, tail)
                    self._log(f"{summary}; starting again in {delay}s")
                    time.sleep(delay)
                    if self._stopping or self._quiesced:
                        return
                    attempt += 1
                    self._restarts += 1
                    self.stats["restarts"] += 1
                    try:
                        self._launch()
                    except Exception as exc:
                        # The type only: a start failure's message carries the bundle's output.
                        self._log(f"start failed: {type(exc).__name__}")
                        continue
            try:
                self._accept(timeout=5.0)  # the loop's check decides whether the session it took is still open
            except OSError as exc:
                self._log(f"accept failed: {exc}")
                time.sleep(1.0)

    def _accept_launched(self, timeout: float) -> Optional[BundleSession]:
        """The launched process's connection within ``timeout``; None as soon as that process has exited.

        A process this launcher started that dies before it connects (an
        import error, a missing package) is not waited for. Without a
        process of its own (the Docker pair's init starts it) the wait is
        the whole ``timeout``.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            session = self._accept(timeout=min(EXIT_POLL_S, remaining))
            if session is not None:
                return session
            launched = self._launched
            if launched is not None and not launched.alive():
                return None

    def _not_connected(self, what: str, timeout: float) -> BundleProcessError:
        """Why the launched process did not connect: it exited (with its output's reason) or the wait ran out."""
        launched = self._launched
        code = launched.exit_code() if launched is not None else None
        if launched is not None and code is not None:
            launched.drain_output(OUTPUT_DRAIN_S)
        lines = list(launched.stderr_tail) if launched is not None else []
        reason = [line for line in lines if "import_failed" in line][-1:] or lines[-5:]
        tail = "; ".join(reason)
        if code is not None:
            message = f"bundle process for '{self.bundle_id}' exited with code {code} before it connected{what}"
        else:
            message = f"bundle process for '{self.bundle_id}' did not connect within {timeout:.0f}s{what}"
        return BundleProcessError(message + (f": {tail}" if tail else ""))

    def start(self, *, timeout: Optional[float] = None) -> ReadyInfo:
        """Listen, start the process and take its ready; raises when it does not come or exits first."""
        timeout = env_float(ENV_READY_SECONDS, DEFAULT_READY_S) if timeout is None else timeout
        with self._lock:
            self._stopping = False
            self._quiesced = False
            self._ensure_listener()
            self._launch()
        session = self._accept_launched(timeout)
        if session is None:
            error = self._not_connected("", timeout)
            self.stop()
            raise error
        return session.ready

    def session(self, *, wait: float = 0.0) -> BundleSession:
        """The live session, waiting up to ``wait`` seconds for one; raises when there is none."""
        deadline = time.monotonic() + max(0.0, wait)
        with self._session_ready:
            while True:
                session = self._session
                if session is not None and not session.closed:
                    return session
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BundleProcessGone(f"the bundle process for '{self.bundle_id}' is not connected")
                self._session_ready.wait(min(remaining, 0.25))

    # --- requests ---

    def describe(self) -> Dict[str, Any]:
        with self._lock:
            if self._described is not None:
                return dict(self._described)
        session = self.session(wait=5.0)
        try:
            described = session.request("describe", {}, timeout=DESCRIBE_TIMEOUT_S)
        except RemoteRequestError as exc:
            raise BundleProcessError(f"describe failed: {exc}") from exc
        except SessionError as exc:
            raise BundleProcessError(f"describe failed: {exc}") from exc
        with self._lock:
            self._described = dict(described)
        return dict(described)

    def hooks(self, kind: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        timeout = env_float(ENV_HOOK_SECONDS, DEFAULT_HOOK_S) if timeout is None else timeout
        session = self.session(wait=2.0)
        report = session.request("hook", {"kind": kind, "timeout_seconds": timeout}, timeout=timeout + 5.0)
        return dict(report or {})

    def ping(self, timeout: float = 5.0) -> bool:
        try:
            return bool(self.session().request("ping", {}, timeout=timeout).get("pong"))
        except (SessionError, BundleProcessGone):
            return False

    # --- calls ---

    def call(self, kind: str, name: str, data: Dict[str, Any], motet: Any, *, deadline_seconds: Optional[float] = None) -> Any:
        """Run a command or tool in the process; serve its upcalls here; return what it answered."""
        if deadline_seconds is None:
            remaining = getattr(motet, "_remaining_timeout_seconds", None)
            try:
                deadline_seconds = float(remaining()) if callable(remaining) and remaining() is not None else None
            except Exception:
                deadline_seconds = None
        session = self.session(wait=min(deadline_seconds or 30.0, 30.0))
        call_id = uuid.uuid4().hex
        q = session.open_call(call_id)
        # The seat serves this bundle a person's entry only while its proxy holds the process to a host list.
        servicer = CallServicer(motet, session, call_id, served=self._served,
                                hosts_enforced=self._egress is not None and self._egress.hosts is not None)
        context = {
            "task_id": str(getattr(motet, "task_id", "") or ""),
            "command_id": str(getattr(motet, "command_id", "") or ""),
            "conversation_id": str(getattr(motet, "conversation_id", "") or ""),
            "tenant_id": str(getattr(motet, "tenant_id", "") or ""),
            "principal_id": str(getattr(motet, "principal_id", "") or ""),
            "project_id": str(getattr(motet, "project_id", "") or ""),
            "bundle_id": self.bundle_id,
            "metadata": _plain(getattr(motet, "metadata", None) or {}),
            "stream_key": str(getattr(motet, "stream_key", "") or ""),
        }
        params: Dict[str, Any] = {"call": call_id, "kind": kind, "name": name, "data": dict(data or {}),
                                  "context": context, "deadline_seconds": deadline_seconds,
                                  "replaying": bool(getattr(motet, "replaying", False))}
        self.stats["calls"] += 1
        started = time.monotonic()
        deadline = started + deadline_seconds if deadline_seconds else None
        try:
            session.request_for_call(call_id, "call", params)
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    self._abandon(session, call_id, "deadline")
                    raise BundleCallTimeout(f"{name} ran past its {deadline_seconds:.0f}s deadline in the bundle process")
                try:
                    kind_, message = q.get(timeout=remaining)
                except queue.Empty:
                    continue
                if kind_ == "upcall":
                    servicer.serve(message)
                elif kind_ == "notify":
                    servicer.notify(message)
                elif kind_ == "gone":
                    raise BundleProcessGone(str((message.get("error") or {}).get("message") or "the bundle process is gone"))
                elif kind_ == "reply":
                    return self._finish(message, servicer, name, kind)
        finally:
            servicer.close()
            session.close_call(call_id)

    def _finish(self, message: Dict[str, Any], servicer: CallServicer, name: str, kind: str = "") -> Any:
        # An upcall of this call answered Suspended: the slice ends here whatever the process answered, so a
        # body that caught the suspension (a TypeScript catch can) and returned still suspends.
        if servicer.suspended is not None:
            raise servicer.suspended
        if "error" not in message:
            result = message.get("result")
            # A value served to the process is never part of what a call answers.
            return self._served.scrub(result.get("data") if isinstance(result, dict) else result)
        error = message["error"]
        error_name = wire.error_name(error)
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        details = dict((data or {}).get("details") or {})
        if error_name == wire.E_NOT_FOUND:
            raise remote_exception("UnknownCommandType", self._served.scrub_text(str(error.get("message") or name)))
        if error_name in (wire.E_CANCELLED, wire.E_PROCESS_GONE):
            raise BundleProcessGone(self._served.scrub_text(str(error.get("message") or error_name)))
        remote_type = str(details.get("exception") or error_name.rsplit(".", 1)[-1])
        message_text = self._served.scrub_text(str(details.get("message") or error.get("message") or remote_type))
        if kind == "tool" and remote_type == ENTRY_UNAVAILABLE:
            # The tool let the person's entry state propagate: the answer is the card that fixes it, built
            # from what the API said of the entry (the servicer kept it), not from the exception's text.
            answer = servicer.auth_required(name)
            if answer is not None:
                return answer
        raise remote_exception(remote_type, message_text,
                               self._served.scrub_text(str((data or {}).get("traceback") or "")))

    def _abandon(self, session: BundleSession, call_id: str, reason: str) -> None:
        self.stats["timeouts"] += 1
        try:
            session.notify("cancel", {"call": call_id, "reason": reason})
        except SessionError:
            pass
        with self._lock:
            self._hung += 1
            hung = self._hung
        limit = env_int(ENV_HUNG_RESTART, DEFAULT_HUNG_RESTART)
        self._log(f"call abandoned reason={reason} hung={hung} limit={limit}")
        if limit > 0 and hung >= limit:
            self.restart(f"{hung} abandoned calls")

    # --- lifecycle ---

    def restart(self, reason: str) -> None:
        """Replace the process: calls in flight fail with ProcessGone."""
        self._log(f"restart reason={reason}")
        with self._lock:
            self._hung = 0
            self.stats["restarts"] += 1
            session, self._session = self._session, None
            launched, self._launched = self._launched, None
            self._described = None
        if session is not None:
            session.close()
        if launched is not None:
            launched.stop()
        if self.launcher.owns_process:
            self._launch()
        self._start_acceptor()

    def quiesce(self) -> bool:
        """Before a snapshot: settle the process's heap, then close the session and the listener."""
        with self._lock:
            session, self._session = self._session, None
            listener, self._listener = self._listener, None
            self._quiesced = True
        if session is not None:
            try:
                report = session.request("quiesce", {}, timeout=QUIESCE_TIMEOUT_S)
                self._log(f"quiesced frozen={report.get('frozen')} collected={report.get('collected')}")
            except (SessionError, RemoteRequestError) as exc:
                self._log(f"quiesce request failed: {exc}")
            session.close()
        if listener is not None:
            listener.close()
        self._close_egress()  # no tunnel survives into the snapshot
        return session is not None or listener is not None

    def reopen(self, *, timeout: float = 30.0) -> bool:
        """After a wake: listen again and take the process's reconnect (or a new process)."""
        with self._lock:
            self._quiesced = False
            live = self._session is not None and not self._session.closed
            self._ensure_listener()
        if live:
            return True
        if self.launcher.owns_process and (self._launched is None or not self._launched.alive()):
            self._launch()
        session = self._accept(timeout=timeout)
        if session is None:
            self._log(f"no reconnect within {timeout:.0f}s; keeping the listener open")
            self._start_acceptor()
            return False
        return True

    def reload(self, bundle_dir: Optional[Path] = None, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Ask the process to drain and exit; take the process that comes up on the new code; describe it."""
        timeout = env_float(ENV_READY_SECONDS, DEFAULT_READY_S) if timeout is None else timeout
        drain = env_float(ENV_DRAIN_SECONDS, DEFAULT_DRAIN_S)
        if bundle_dir is not None:
            self.bundle_dir = Path(bundle_dir)
        with self._lock:
            session, self._session = self._session, None
            launched = self._launched
            self._described = None
            self._network_dir = None  # the new code's declared network is read before its process connects
            self._quiesced = True  # keep the acceptor from racing the swap
        if session is not None and not session.closed:
            try:
                answer = session.request("reload", {"drain_seconds": drain}, timeout=10.0)
                self._log(f"reload draining calls_in_flight={answer.get('calls_in_flight')}")
            except (SessionError, RemoteRequestError) as exc:
                self._log(f"reload request failed: {exc}; replacing the process")
            if self.launcher.owns_process and launched is not None:
                if launched.wait(drain + 5.0) is None:
                    launched.stop()
            else:
                session.close()
        elif self.launcher.owns_process and launched is not None:
            launched.stop()
        with self._lock:
            self._quiesced = False
            self._launched = None
            self._ensure_listener()
        if self.launcher.owns_process:
            self._launch()
        new = self._accept_launched(timeout)
        if new is None:
            raise self._not_connected(" after reload", timeout)
        return self.describe()

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            session, self._session = self._session, None
            listener, self._listener = self._listener, None
            launched, self._launched = self._launched, None
        if session is not None:
            session.close()
        if listener is not None:
            listener.close()
        self._close_egress()
        if launched is not None:
            launched.stop()
        self._log("stopped")

    def report(self) -> Dict[str, Any]:
        session = self._session
        pid = session.ready.pid if session is not None else None
        return {
            "bundle_id": self.bundle_id,
            "connected": session is not None and not session.closed,
            "pid": pid,
            "sdk": dict(session.ready.sdk) if session is not None else None,
            "slots": self.slots,
            "launcher": self.launcher.name,
            "hung": self._hung,
            "rss_mib": resident_tree_mib(self._launched.pid) if self._launched is not None else resident_mib(pid),
            **self.stats,
        }


def resident_tree_mib(pid: Optional[int]) -> Optional[float]:
    """The resident set of a process and its descendants in MiB (a sandboxed process sits under its bubblewrap)."""
    if not pid:
        return None
    parents: Dict[int, int] = {}
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/stat", "r", encoding="utf-8") as fh:
                    parents[int(entry)] = int(fh.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        return resident_mib(pid)
    members = {int(pid)}
    grown = True
    while grown:
        grown = False
        for child, parent in parents.items():
            if parent in members and child not in members:
                members.add(child)
                grown = True
    total = 0.0
    seen = False
    for member in members:
        rss = resident_mib(member)
        if rss is not None:
            total += rss
            seen = True
    return round(total, 1) if seen else None


def resident_mib(pid: Optional[int]) -> Optional[float]:
    """A process's resident set in MiB from ``/proc`` (None where there is no /proc or no such process)."""
    if not pid:
        return None
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _plain(value: Any) -> Any:
    """Metadata as JSON: what a call frame may carry."""
    import json

    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return {}


# --- the seat's processes ---

_processes: Dict[str, BundleProcess] = {}
_registry_lock = threading.Lock()


def process_for(bundle_id: str) -> BundleProcess:
    process = _processes.get(bundle_id)
    if process is None:
        raise BundleProcessGone(f"no bundle process for '{bundle_id}' on this worker")
    return process


def processes() -> List[BundleProcess]:
    return list(_processes.values())


def load_bundle_process(bundle_id: str, bundle_dir: Path, *, slots: int = 0) -> Dict[str, Any]:
    """Start (or reload) the bundle's process on the tree at ``bundle_dir``; return its describe."""
    with _registry_lock:
        process = _processes.get(bundle_id)
        if process is None:
            process = BundleProcess(bundle_id, bundle_dir, slots=slots)
            _processes[bundle_id] = process
            try:
                process.start()
                if not process.launcher.owns_process:
                    # The container's init started the process before this
                    # runtime unpacked the tree: what it imported is stale or
                    # empty. A reload brings up one on the tree as it is now.
                    process._log("reloading the process the init started before the tree was written")
                    return process.reload(bundle_dir)
                return process.describe()
            except Exception:
                _processes.pop(bundle_id, None)
                process.stop()
                raise
    return process.reload(bundle_dir)


def stop_bundle_process(bundle_id: str) -> bool:
    with _registry_lock:
        process = _processes.pop(bundle_id, None)
    if process is None:
        return False
    process.stop()
    return True


def run_process_hooks(kind: str, timeout: Optional[float] = None) -> Dict[str, Any]:
    """Every process's hooks of ``kind``; names are ``<bundle>:<function>``. Never raises."""
    report: Dict[str, Any] = {"ran": [], "failed": {}, "timed_out": []}
    for process in processes():
        try:
            answer = process.hooks(kind, timeout)
        except Exception as exc:
            report["failed"][f"{process.bundle_id}:hooks"] = f"{type(exc).__name__}: {exc}"
            continue
        report["ran"] += [f"{process.bundle_id}:{n}" for n in answer.get("ran") or []]
        report["timed_out"] += [f"{process.bundle_id}:{n}" for n in answer.get("timed_out") or []]
        for name, error in (answer.get("failed") or {}).items():
            report["failed"][f"{process.bundle_id}:{name}"] = error
    return report


def quiesce_all() -> bool:
    """The snapshot reset: no session and no listener may be in the snapshot."""
    dropped = False
    for process in processes():
        dropped = process.quiesce() or dropped
    return dropped


def reopen_all(timeout: float = 30.0) -> Dict[str, bool]:
    """After a wake: every process listens again and takes its reconnect."""
    return {process.bundle_id: process.reopen(timeout=timeout) for process in processes()}


def reset_for_tests() -> None:
    for bundle_id in list(_processes):
        stop_bundle_process(bundle_id)


def _install() -> None:
    from motet.core.bundles.lifecycle_hooks import register_hook_runner
    from motet.core.distributed.snapshot_state import register_snapshot_unsafe

    register_hook_runner(run_process_hooks)
    register_snapshot_unsafe("bundle_process", quiesce_all)


_install()


__all__ = [
    "BundleCallTimeout",
    "BundleProcess",
    "BundleProcessError",
    "BundleProcessGone",
    "load_bundle_process",
    "process_for",
    "processes",
    "quiesce_all",
    "reopen_all",
    "reset_for_tests",
    "resident_mib",
    "resident_tree_mib",
    "run_process_hooks",
    "stop_bundle_process",
]
