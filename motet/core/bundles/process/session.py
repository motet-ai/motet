"""
Motet - Bundle process session (runtime side)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    The runtime's end of the JSON-RPC session with a bundle process. The
    runtime listens on a Unix socket (``SessionListener``); the bundle
    process connects and sends ``ready``, which the listener answers after
    checking the protocol and interface versions. Each accepted connection
    is a ``BundleSession``: one reader thread routes replies to the
    runtime's pending requests and routes every upcall to the queue of the
    call it names, where the thread running that call serves it (so an
    upcall runs with the command's context, on the command's thread, in
    order). A streamed reply (``events.observe``) is a ``ReplyStream`` the
    runtime writes parts into under the window the bundle acknowledges.

    When the connection closes, every pending request fails with
    ``ProcessGone`` and every open call is told; the manager decides
    whether to restart the process or wait for it to reconnect.

Dependencies:
    - motet_sdk.process.wire: framing and message shapes
    - motet_sdk.process.interface: the version the runtime serves and the
      validator for upcall params
    - motet.core.workers.concurrency_primitives: locks and threads

Usage:
    listener = SessionListener(socket_path)
    session = listener.accept(timeout=30.0)          # after the process connected and said ready
    queue = session.open_call(call_id)
    session.request("describe", {}, timeout=10.0)

Notes:
    - Request ids are the runtime's own counter; the bundle numbers its
      upcalls separately, so a reply is matched by direction and id.
    - The socket file is mode 0666 in a 0711 directory: on Docker the bundle
      container connects as an unprivileged user.
    - ``ready`` accepts any interface version in ``served_interface_versions()``
      and the session speaks the one the process named: a TypeScript bundle
      carries its own SDK, so the runtime keeps serving every version an
      installed package speaks. Today that list is the description's one
      version.
"""

from __future__ import annotations

import os
import queue
import socket
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

import structlog

from motet_sdk.process import wire
from motet_sdk.process.interface import interface, validate_params

logger = structlog.get_logger(__name__)

SOCKET_NAME = "session.sock"
ACCEPT_POLL_S = 0.2
READY_TIMEOUT_S = 10.0

# Runtime>bundle requests whose replies the runtime waits for by id.
_REQUESTS_TO_BUNDLE = frozenset(interface().names(direction="runtime>bundle", kind="request"))


def served_interface_versions() -> Tuple[int, ...]:
    """The interface versions ``ready`` accepts: every version an installed package may speak.

    A version leaves this list only when no installed package speaks it
    (the package listing's ``bundle_process.protocol`` records which).
    """
    return (interface().version,)


class SessionError(RuntimeError):
    """The session could not be used: refused ready, closed, or a bad frame."""


class RemoteRequestError(SessionError):
    """The bundle process answered a runtime request with an error."""

    def __init__(self, method: str, error: Dict[str, Any]) -> None:
        self.method = method
        self.error = dict(error or {})
        self.name = wire.error_name(self.error)
        data = self.error.get("data") if isinstance(self.error.get("data"), dict) else {}
        self.details = dict((data or {}).get("details") or {})
        self.traceback = str((data or {}).get("traceback") or "") or None
        super().__init__(f"{method}: {self.error.get('message') or self.name}")


@dataclass
class ReplyStream:
    """A streamed reply the runtime writes: parts under a window the receiver acknowledges."""

    session: "BundleSession"
    request_id: Any
    window: int = wire.STREAM_WINDOW
    sent: int = 0
    acked: int = 0
    dropped: int = 0
    closed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def send(self, result: Any) -> bool:
        """One part; False when the window is full and the part was dropped."""
        with self._lock:
            if self.closed:
                return False
            if self.sent - self.acked >= self.window:
                self.dropped += 1
                return False
            self.sent += 1
        try:
            self.session.send(wire.result_reply(self.request_id, result, more=True))
        except SessionError:
            return False
        return True

    def ack(self, received: int) -> None:
        with self._lock:
            self.acked = max(self.acked, int(received))

    def close(self, result: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
            final = dict(result or {})
            final.setdefault("closed", True)
            final["dropped"] = self.dropped
        self.session._streams.pop(self.request_id, None)
        try:
            self.session.send(wire.result_reply(self.request_id, final))
        except SessionError:
            pass


@dataclass
class ReadyInfo:
    """What the bundle process said in ``ready``."""

    bundle_id: str
    pid: int
    slots: int
    sdk: Dict[str, Any]
    protocol_version: int
    interface_version: int
    language: str = ""


class BundleSession:
    """One accepted connection from a bundle process."""

    def __init__(self, sock: socket.socket, ready: ReadyInfo, *, on_closed: Optional[Callable[["BundleSession"], None]] = None) -> None:
        self._sock = sock
        self.ready = ready
        self.opened_at = time.monotonic()
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 0
        self._pending: Dict[int, Future] = {}
        self._request_call: Dict[int, str] = {}
        self._calls: Dict[str, "queue.Queue[Tuple[str, Any]]"] = {}
        self._streams: Dict[Any, ReplyStream] = {}
        self._closed = False
        self._on_closed = on_closed
        self.on_log: Optional[Callable[[Dict[str, Any]], None]] = None
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name=f"bundle-session-{ready.bundle_id}")
        self._reader.start()

    # --- sending ---

    @property
    def closed(self) -> bool:
        return self._closed

    def send(self, message: Dict[str, Any]) -> None:
        with self._send_lock:
            if self._closed:
                raise SessionError("the session is closed")
            try:
                self._sock.sendall(wire.encode_frame(message))
            except OSError as exc:
                raise SessionError(f"send failed: {exc}") from exc

    def notify(self, method: str, params: Dict[str, Any]) -> None:
        self.send(wire.notification(method, params))

    def request(self, method: str, params: Dict[str, Any], *, timeout: Optional[float]) -> Any:
        """Send a runtime>bundle request and wait for its reply; raises on error, timeout or close."""
        with self._state_lock:
            self._next_id += 1
            request_id = self._next_id
            future: Future = Future()
            self._pending[request_id] = future
        try:
            self.send(wire.request(method, params, request_id))
        except SessionError:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise
        try:
            reply = future.result(timeout=timeout)
        except TimeoutError:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise SessionError(f"{method}: no reply within {timeout}s") from None
        if isinstance(reply, dict) and "error" in reply:
            raise RemoteRequestError(method, reply["error"])
        return reply.get("result") if isinstance(reply, dict) else reply

    def request_for_call(self, call_id: str, method: str, params: Dict[str, Any]) -> int:
        """Send a request whose reply goes to ``call_id``'s queue as ``("reply", message)``."""
        with self._state_lock:
            self._next_id += 1
            request_id = self._next_id
            self._request_call[request_id] = call_id
        try:
            self.send(wire.request(method, params, request_id))
        except SessionError:
            with self._state_lock:
                self._request_call.pop(request_id, None)
            raise
        return request_id

    def reply(self, request_id: Any, result: Any) -> None:
        self.send(wire.result_reply(request_id, result))

    def reply_error(self, request_id: Any, name: str, message: str, *, details: Optional[Dict[str, Any]] = None,
                    traceback: Optional[str] = None, code: Optional[int] = None) -> None:
        self.send(wire.error_reply(request_id, name, message, details=details, traceback=traceback, code=code))

    def stream(self, request_id: Any, *, window: int = wire.STREAM_WINDOW) -> ReplyStream:
        stream = ReplyStream(self, request_id, window=max(1, min(int(window or wire.STREAM_WINDOW), 1024)))
        self._streams[request_id] = stream
        return stream

    # --- calls ---

    def open_call(self, call_id: str) -> "queue.Queue[Tuple[str, Any]]":
        q: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        with self._state_lock:
            self._calls[call_id] = q
        return q

    def close_call(self, call_id: str) -> None:
        with self._state_lock:
            self._calls.pop(call_id, None)
            self._request_call = {k: v for k, v in self._request_call.items() if v != call_id}

    # --- receiving ---

    def _route_reply(self, message: Dict[str, Any]) -> None:
        request_id = message.get("id")
        with self._state_lock:
            call_id = self._request_call.pop(request_id, None)
            if call_id is not None:
                q = self._calls.get(call_id)
            else:
                q = None
                future = self._pending.pop(request_id, None)
        if call_id is not None:
            if q is not None:
                q.put(("reply", message))
            return
        if future is not None and not future.done():
            future.set_result(message)

    def _route_request(self, message: Dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        request_id = message.get("id")
        if method == "ready":
            self.reply_error(request_id, wire.E_PROTOCOL, "ready was already answered on this session")
            return
        problems = validate_params(method, params)
        if problems:
            self.reply_error(request_id, wire.E_PROTOCOL, f"{method}: {'; '.join(problems[:5])}",
                             code=-32602 if method in interface().methods else -32601)
            return
        call_id = str(params.get("call") or "")
        with self._state_lock:
            q = self._calls.get(call_id)
        if q is None:
            # An upcall for a call the runtime has closed (answered, timed out, cancelled).
            self.reply_error(request_id, wire.E_CANCELLED, f"call {call_id!r} is not open")
            logger.warning("bundle_process_upcall_for_closed_call", bundle_id=self.ready.bundle_id, method=method,
                           call=call_id)
            return
        q.put(("upcall", message))

    def _route_notification(self, message: Dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "more.ack":
            stream = self._streams.get(params.get("id"))
            if stream is not None:
                stream.ack(int(params.get("received") or 0))
            return
        if method == "log":
            if self.on_log is not None:
                self.on_log(params)
            else:
                logger.info("bundle_process_log", bundle_id=self.ready.bundle_id, **{k: v for k, v in params.items() if k != "call"})
            return
        problems = validate_params(method, params)
        if problems:
            logger.warning("bundle_process_bad_notification", bundle_id=self.ready.bundle_id, method=method,
                           problems=problems[:5])
            return
        call_id = str(params.get("call") or "")
        with self._state_lock:
            q = self._calls.get(call_id)
        if q is None:
            logger.debug("bundle_process_notification_for_closed_call", bundle_id=self.ready.bundle_id, method=method,
                         call=call_id)
            return
        q.put(("notify", message))

    def _read_loop(self) -> None:
        reason = "closed"
        while True:
            try:
                message = wire.read_frame(self._sock)
            except (OSError, wire.FrameError) as exc:
                reason = f"{type(exc).__name__}: {exc}"
                break
            if message is None:
                break
            try:
                if wire.is_reply(message):
                    self._route_reply(message)
                elif wire.is_request(message):
                    self._route_request(message)
                elif wire.is_notification(message):
                    self._route_notification(message)
            except SessionError:
                break
            except Exception as exc:  # one bad frame must not end the session
                logger.warning("bundle_process_frame_failed", bundle_id=self.ready.bundle_id,
                               error=f"{type(exc).__name__}: {exc}", exc_info=True)
        self._finish(reason)

    def _finish(self, reason: str) -> None:
        with self._send_lock:
            already = self._closed
            self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass
        with self._state_lock:
            pending = list(self._pending.values())
            self._pending.clear()
            queues = list(self._calls.values())
            self._request_call.clear()
            streams = list(self._streams.values())
            self._streams.clear()
        gone = wire.error_reply(0, wire.E_PROCESS_GONE, f"the bundle process session ended ({reason})")
        for future in pending:
            if not future.done():
                future.set_result(gone)
        for q in queues:
            q.put(("gone", gone))
        for stream in streams:
            stream.closed = True
        if not already:
            logger.info("bundle_process_session_closed", bundle_id=self.ready.bundle_id, reason=reason,
                        open_calls=len(queues))
            if self._on_closed is not None:
                try:
                    self._on_closed(self)
                except Exception as exc:
                    logger.warning("bundle_process_session_on_closed_failed", error=str(exc))

    def close(self) -> None:
        """Close from the runtime's side (a quiesce, a restart)."""
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._finish("closed by the runtime")


class SessionListener:
    """The runtime's listening socket: accepts a bundle process and answers its ``ready``."""

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path
        directory = os.path.dirname(socket_path) or "."
        os.makedirs(directory, exist_ok=True)
        try:
            os.chmod(directory, 0o711)
        except OSError:
            pass
        if os.path.exists(socket_path):
            os.unlink(socket_path)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(socket_path)
        os.chmod(socket_path, 0o666)
        self._sock.listen(4)
        self._sock.settimeout(ACCEPT_POLL_S)
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @staticmethod
    def _negotiate(conn: socket.socket, *, ready_timeout: float, runtime: Dict[str, Any]) -> ReadyInfo:
        conn.settimeout(ready_timeout)
        message = wire.read_frame(conn)
        if message is None or not wire.is_request(message) or message.get("method") != "ready":
            raise SessionError("the bundle process did not send ready first")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        problems = validate_params("ready", params)
        spec = interface()
        request_id = message.get("id")
        if problems:
            conn.sendall(wire.encode_frame(wire.error_reply(request_id, wire.E_PROTOCOL, f"ready: {'; '.join(problems[:5])}")))
            raise SessionError(f"ready refused: {'; '.join(problems[:5])}")
        protocol = params["protocol"]
        version = int(protocol.get("version") or 0)
        wanted_interface = int(params["interface"].get("version") or 0)
        served = served_interface_versions()
        if protocol.get("name") != wire.PROTOCOL_NAME or version != wire.PROTOCOL_VERSION or wanted_interface not in served:
            listed = ", ".join(str(v) for v in served)
            reason = (f"this runtime serves {wire.PROTOCOL_NAME} v{wire.PROTOCOL_VERSION} (interface {listed}); "
                      f"the bundle process speaks {protocol.get('name')} v{version} (interface {wanted_interface})")
            conn.sendall(wire.encode_frame(wire.error_reply(request_id, wire.E_PROTOCOL, reason,
                                                            details={"served_protocol_version": wire.PROTOCOL_VERSION,
                                                                     "served_interface_version": spec.version,
                                                                     "served_interface_versions": list(served)})))
            raise SessionError(f"ready refused: {reason}")
        info = ReadyInfo(
            bundle_id=str(params["bundle_id"]),
            pid=int(params["pid"]),
            slots=int(params["slots"]),
            sdk=dict(params["sdk"]),
            protocol_version=version,
            interface_version=wanted_interface,
            language=str(params.get("language") or ""),
        )
        conn.sendall(wire.encode_frame(wire.result_reply(request_id, {
            "accepted": True, "protocol_version": wire.PROTOCOL_VERSION, "interface_version": wanted_interface,
            "runtime": dict(runtime),
        })))
        conn.settimeout(None)
        return info

    def accept(self, *, timeout: float, ready_timeout: float = READY_TIMEOUT_S, runtime: Optional[Dict[str, Any]] = None,
               on_closed: Optional[Callable[[BundleSession], None]] = None) -> Optional[BundleSession]:
        """The next bundle process that connects and says ready within ``timeout``; None when none did.

        A connection whose ready is refused is closed and the wait goes on.
        """
        deadline = time.monotonic() + timeout
        while not self._closed:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._sock.settimeout(min(ACCEPT_POLL_S, remaining))
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._closed:
                    return None
                raise
            try:
                info = self._negotiate(conn, ready_timeout=ready_timeout, runtime=runtime or {})
            except (SessionError, OSError, wire.FrameError) as exc:
                logger.warning("bundle_process_ready_refused", socket=self.socket_path, error=str(exc))
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            return BundleSession(conn, info, on_closed=on_closed)
        return None

    def close(self) -> None:
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass
        try:
            os.unlink(self.socket_path)
        except OSError:
            pass


__all__ = [
    "BundleSession",
    "ReadyInfo",
    "RemoteRequestError",
    "ReplyStream",
    "SOCKET_NAME",
    "SessionError",
    "SessionListener",
]
