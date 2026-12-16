"""
Motet SDK - The bundle process host: serve a bundle's code to its seat, or describe it.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    ``python -m motet_sdk.process.host serve`` imports the bundle once (its
    ``commands/*.py`` and ``tools/*.py`` under the bundle's namespace, so
    ``@motet.command`` registers ``<bundle>.<name>``), connects to the seat's
    session socket, sends ``ready``, and serves calls on a thread pool sized to
    the seat's slots. Each call runs the author's function with a
    ``RemoteMotetContext`` whose helpers are upcalls the runtime answers: a
    command (its data validated into its data class), a tool (its parameters
    validated by its ``schema=`` model before the function runs; a mismatch is
    a ``ToolInputError`` naming the fields), or an event handler (``kind:
    handler``, whose data is the batch: the events are validated into the
    handler's ``EventBatch[T]``). When the function returns or raises, the
    context's held live output (``motet.tool_output``) is sent before the
    reply, so a tool's card shows all of it. A call the runtime cancelled
    (``cancel``: its deadline passed or its caller gave up) gets no reply: the
    runtime has answered it already. A call any of whose upcalls answered
    ``Suspended`` is answered ``Suspended`` whatever the body did with that
    error, so a body that catches it still ends the slice.
    Lifecycle hooks (``hook``), ``describe``, ``quiesce`` and ``reload`` are
    served too. When the session closes (the seat quiesced for a snapshot, or
    the runtime restarted) the host fails what was pending and reconnects when
    the socket listens again, without re-importing the bundle.

    ``python -m motet_sdk.process.host describe`` imports the bundle and prints
    its descriptors as JSON: publish runs it inside the built bundle image, so a
    package's catalog is complete before any seat wakes.

    Exit codes: 0 stopped, 3 the bundle failed to import, 75 ``reload`` (a new
    process starts on the new code), 4 the socket never answered.

    Usage:
        python -m motet_sdk.process.host serve --socket /run/motet/session.sock \
            --bundle /bundle/hosted-demo --bundle-id hosted-demo --slots 8
        python -m motet_sdk.process.host describe --bundle ./hosted-demo
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import importlib.util
import inspect
import json
import os
import signal
import socket
import sys
import threading
import time
import traceback
import types
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from motet_sdk import _version, motet_namespace
from motet_sdk.command import bound_context
from motet_sdk.process import wire
from motet_sdk.bundle_types import declared_namespace
from motet_sdk.process.errors import CallCancelled, CallSuspended, ProcessGone, error_from_exception, exception_for_error
from motet_sdk.process.interface import interface, validate_params
from motet_sdk.process.remote_context import RemoteMotetContext, _jsonable

SDK_NAME = "motet-sdk-python"
EXIT_STOPPED = 0
EXIT_IMPORT_FAILED = 3
EXIT_NO_SOCKET = 4
EXIT_RELOAD = 75
DEFAULT_SLOTS = 8
CONNECT_TIMEOUT_S = 60.0
RECONNECT_MAX_BACKOFF_S = 1.0
DEFAULT_DRAIN_S = 30.0
HOOK_TIMEOUT_S = 5.0
_SECTIONS = ("commands", "tools")
ENV_SOCKET = "MOTET_BUNDLE_SOCKET"
ENV_BUNDLE_DIR = "MOTET_BUNDLE_DIR"
ENV_BUNDLE_ID = "MOTET_WORKER_BUNDLE_ID"
ENV_SLOTS = "MOTET_BUNDLE_SLOTS"
ENV_PACKAGES = "MOTET_BUNDLE_PACKAGES"
# A line the bundle's own code wrote (print, logging, a traceback), tagged
# with its stream and the call it ran under; the runtime that launched the
# process turns it into a line of the tenant's seat logs.
OUTPUT_MARKER = "MOTET_BUNDLE_OUT "


def _log(event: str, **fields: Any) -> None:
    """One line on stderr about the process itself: the launcher or the container log keeps it."""
    parts = " ".join(f"{k}={json.dumps(v, default=str)}" for k, v in fields.items())
    print(f"BUNDLE_PROCESS {event} {parts}".rstrip(), file=sys.__stderr__, flush=True)


class TaggedOutput:
    """``sys.stdout`` / ``sys.stderr`` for bundle code: each line goes out as one tagged JSON line.

    Lines are buffered per thread, so two calls running at once never
    interleave inside a line, and each is tagged with the command id of the
    call bound on its thread (none outside a call).
    """

    def __init__(self, target: Any, stream: str) -> None:
        self._target = target
        self._stream = stream
        self._local = threading.local()

    def _buffer(self) -> List[str]:
        buf = getattr(self._local, "buf", None)
        if buf is None:
            buf = self._local.buf = []
        return buf

    def write(self, text: str) -> int:
        if not text:
            return 0
        buf = self._buffer()
        buf.append(str(text))
        joined = "".join(buf)
        if "\n" in joined:
            *lines, rest = joined.split("\n")
            buf[:] = [rest] if rest else []
            for line in lines:
                self._emit(line)
        return len(text)

    def flush(self) -> None:
        buf = self._buffer()
        if buf:
            line = "".join(buf)
            buf[:] = []
            if line:
                self._emit(line)
        try:
            self._target.flush()
        except Exception:
            pass

    def _emit(self, line: str) -> None:
        from motet_sdk.command import get_motet_context

        context = get_motet_context()
        command_id = str(getattr(context, "command_id", "") or "") if context is not None else ""
        entry: Dict[str, Any] = {"stream": self._stream, "line": line}
        if command_id:
            entry["command_id"] = command_id
        try:
            self._target.write(OUTPUT_MARKER + json.dumps(entry, ensure_ascii=False) + "\n")
            self._target.flush()
        except Exception:
            pass

    def isatty(self) -> bool:
        return False

    @property
    def encoding(self) -> str:
        return "utf-8"


def tag_output() -> None:
    """Route the bundle's ``print`` and logging through ``TaggedOutput`` (``serve`` only)."""
    sys.stdout = TaggedOutput(sys.__stderr__, "stdout")
    sys.stderr = TaggedOutput(sys.__stderr__, "stderr")


# --- importing the bundle ---


@dataclass
class ImportReport:
    bundle_id: str
    bundle_dir: Path
    namespace: str = ""
    modules: List[str] = field(default_factory=list)


def _manifest(bundle_dir: Path) -> Dict[str, Any]:
    for name in ("manifest.yaml", "manifest.yml"):
        path = bundle_dir / name
        if path.is_file():
            try:
                import yaml

                return dict(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
            except ImportError:  # pragma: no cover - pyyaml is an SDK dependency
                return {}
    return {}


def _ensure_package(name: str, path: Path) -> None:
    module = sys.modules.get(name)
    if module is None:
        module = types.ModuleType(name)
        sys.modules[name] = module
    module.__path__ = [str(path)]  # type: ignore[attr-defined]
    module.__package__ = name


def import_bundle(bundle_dir: Path, bundle_id: str = "", *, packages: Optional[str] = None) -> ImportReport:
    """Import the bundle's command and tool modules under ``bundle.<id>.<section>`` with the bundle active."""
    bundle_dir = Path(bundle_dir).resolve()
    if not bundle_dir.is_dir():
        raise FileNotFoundError(f"bundle directory {bundle_dir} does not exist")
    if packages and os.path.isdir(packages) and packages not in sys.path:
        sys.path.append(packages)
    manifest = _manifest(bundle_dir)
    bundle_id = (bundle_id or str(manifest.get("name") or bundle_dir.name)).strip().lower()
    namespace = declared_namespace(manifest)
    if not namespace:
        raise ValueError(f"the manifest in {bundle_dir} names no namespace")
    report = ImportReport(bundle_id=bundle_id, bundle_dir=bundle_dir, namespace=namespace)
    order = [str(s) for s in (manifest.get("load_order") or list(_SECTIONS))]
    sections = [s for s in order if s in _SECTIONS] + [s for s in _SECTIONS if s not in order]
    _ensure_package("bundle", bundle_dir.parent)
    _ensure_package(f"bundle.{bundle_id}", bundle_dir)
    with motet_namespace.active_namespace(namespace):
        for section in sections:
            folder = bundle_dir / section
            if not folder.is_dir():
                continue
            package = f"bundle.{bundle_id}.{section}"
            _ensure_package(package, folder)
            for path in sorted(folder.glob("*.py")):
                if path.name.startswith("_"):
                    continue
                name = f"{package}.{path.stem}"
                spec = importlib.util.spec_from_file_location(name, path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"cannot load {path}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[name] = module
                spec.loader.exec_module(module)
                report.modules.append(name)
    return report


# --- descriptors ---


def _schema_of(model: Any) -> Dict[str, Any]:
    if isinstance(model, dict):
        return dict(model)
    if isinstance(model, type) and hasattr(model, "model_json_schema"):
        try:
            return dict(model.model_json_schema())
        except Exception as exc:
            _log("schema_failed", model=getattr(model, "__name__", str(model)), error=str(exc))
    return {}


def describe(bundle_id: str, namespace: str) -> Dict[str, Any]:
    """The bundle's command and tool descriptors (its names under ``namespace``), and its hooks, as the
    ``describe`` reply."""
    prefix = f"{namespace}."
    commands = []
    for name, spec in sorted(motet_namespace.registered_commands().items()):
        if not name.startswith(prefix):
            continue
        commands.append({
            "kind": "command",
            "name": name,
            "description": spec.description,
            "schema": _schema_of(spec.data_class),
            "timeout_seconds": spec.timeout_seconds,
            "priority": spec.priority,
            "resumable": spec.resumable,
            "streaming_enabled": spec.streaming_enabled,
            "stream_key": spec.stream_key,
            "activity": spec.activity,
            "scope_keys": ["*:*:*:*"],
        })
    tools = []
    for name, spec in sorted(motet_namespace.registered_tools().items()):
        if not name.startswith(prefix):
            continue
        options = dict(spec.options)
        row: Dict[str, Any] = {
            "kind": "tool",
            "name": name,
            "description": spec.description,
            "schema": _schema_of(spec.schema),
            "category": spec.category,
            "keywords": [str(k) for k in (options.get("keywords") or [])],
            "presentation": dict(options.get("presentation") or {}),
            "timeout_seconds": options.get("default_timeout_seconds"),
            "scope_keys": ["*:*:*:*"],
        }
        if options.get("priority") is not None:
            row["priority"] = int(options["priority"])
        if "expose_to_agents" in options:
            row["expose_to_agents"] = bool(options["expose_to_agents"])
        tools.append(row)
    hooks = motet_namespace.recorded_lifecycle_hooks()
    return {
        "bundle_id": bundle_id,
        "namespace": namespace,
        "sdk": {"name": SDK_NAME, "version": _version.get_version()},
        "protocol": {"name": wire.PROTOCOL_NAME, "version": wire.PROTOCOL_VERSION, "interface": interface().version},
        "commands": commands,
        "tools": tools,
        "handlers": [spec.descriptor() for name, spec in sorted(motet_namespace.registered_handlers().items())
                     if name.startswith(prefix)],
        "hooks": {kind: [getattr(fn, "__qualname__", repr(fn)) for fn in fns] for kind, fns in hooks.items()},
    }


def _event_batch(handler: Any, data: Dict[str, Any]) -> Any:
    """The handler's ``EventBatch[T]`` from a delivered batch (the events validated against ``T``)."""
    from motet_sdk import event_catalog

    model = handler.event_model
    if not (isinstance(model, type) and issubclass(model, event_catalog.MotetEvent)):
        model = getattr(event_catalog, str(data.get("event_model") or ""), None) or event_catalog.MotetEvent
    return event_catalog.EventBatch.validate(
        model, list(data.get("events") or []), handler_id=str(data.get("handler_id") or ""),
        handler=str(data.get("handler") or ""), attempt=int(data.get("attempt") or 1),
    )


def _run_hooks(kind: str, timeout: float) -> Dict[str, Any]:
    """Run the recorded hooks of ``kind``, each on its own thread under ``timeout``; never raises."""
    report: Dict[str, Any] = {"ran": [], "failed": {}, "timed_out": []}
    started = time.monotonic()
    for fn in motet_namespace.recorded_lifecycle_hooks().get(kind, []):
        name = getattr(fn, "__qualname__", repr(fn))
        outcome: Dict[str, str] = {}

        def _target(fn: Callable[[], Any] = fn, outcome: Dict[str, str] = outcome) -> None:
            try:
                result = fn()
                if inspect.isawaitable(result):
                    asyncio.run(_await(result))
            except BaseException as exc:
                outcome["error"] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(target=_target, daemon=True, name=f"hook-{kind}")
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            report["timed_out"].append(name)
        elif "error" in outcome:
            report["failed"][name] = outcome["error"]
        else:
            report["ran"].append(name)
    report["seconds"] = round(time.monotonic() - started, 3)
    return report


async def _await(awaitable: Any) -> Any:
    return await awaitable


# --- the session ---


@dataclass
class _Pending:
    future: Future
    call: str
    method: str
    on_part: Optional[Callable[[Any, bool], None]] = None
    parts: int = 0


@dataclass
class _Call:
    context: RemoteMotetContext
    epoch: int
    started: float
    cancelled: bool = False  # the runtime sent ``cancel``: the call gets no reply
    suspended: bool = False  # an upcall answered ``Suspended``: the call's answer is ``Suspended``


class Host:
    """One bundle process: the imported bundle, its thread pool and its session with the runtime."""

    def __init__(self, bundle_id: str, socket_path: str, *, slots: int = DEFAULT_SLOTS, namespace: str = "") -> None:
        self.bundle_id = bundle_id
        self.namespace = namespace
        self.socket_path = socket_path
        self.slots = max(1, int(slots))
        self._sock: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 0
        self._pending: Dict[int, _Pending] = {}
        self._calls: Dict[str, _Call] = {}
        self._epoch = 0
        self._stopping = False
        self._draining = False
        self._exit_code = EXIT_STOPPED
        self._executor = ThreadPoolExecutor(max_workers=self.slots, thread_name_prefix="bundle-call")
        self._connected = threading.Event()

    # --- sending ---

    def _send(self, message: Dict[str, Any]) -> None:
        with self._send_lock:
            sock = self._sock
            if sock is None:
                raise ProcessGone(wire.E_PROCESS_GONE, "no session")
            sock.sendall(wire.encode_frame(message))

    def _reply(self, request_id: Any, result: Any, epoch: int) -> None:
        if epoch != self._epoch:
            return  # the session that asked is gone; the runtime failed the call already
        try:
            self._send(wire.result_reply(request_id, result))
        except (OSError, ProcessGone) as exc:
            _log("reply_dropped", id=request_id, error=str(exc))

    # --- Session protocol for RemoteMotetContext ---

    def _register(self, call: str, method: str, on_part: Optional[Callable[[Any, bool], None]] = None) -> Tuple[int, _Pending]:
        with self._state_lock:
            self._next_id += 1
            pending = _Pending(Future(), call, method, on_part)
            self._pending[self._next_id] = pending
            return self._next_id, pending

    def _wait(self, request_id: int, pending: _Pending) -> Any:
        reply = pending.future.result()
        if isinstance(reply, dict) and "error" in reply:
            if wire.error_name(reply["error"]) == wire.E_SUSPENDED:
                with self._state_lock:
                    state = self._calls.get(pending.call)
                    if state is not None:
                        state.suspended = True
            raise exception_for_error(reply["error"], method=pending.method)
        return reply.get("result") if isinstance(reply, dict) else reply

    def upcall(self, call: str, method: str, params: Dict[str, Any]) -> Any:
        payload = {"call": call, **params}
        request_id, pending = self._register(call, method)
        try:
            self._send(wire.request(method, payload, request_id))
        except (OSError, ProcessGone) as exc:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise ProcessGone(wire.E_PROCESS_GONE, f"session closed while sending {method}: {exc}") from exc
        return self._wait(request_id, pending)

    def upcall_stream(self, call: str, method: str, params: Dict[str, Any], on_part: Callable[[Any, bool], None]) -> Any:
        payload = {"call": call, **params}
        request_id, pending = self._register(call, method, on_part)
        try:
            self._send(wire.request(method, payload, request_id))
        except (OSError, ProcessGone) as exc:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise ProcessGone(wire.E_PROCESS_GONE, f"session closed while sending {method}: {exc}") from exc
        return self._wait(request_id, pending)

    def notify(self, call: str, method: str, params: Dict[str, Any]) -> None:
        payload = {"call": call, **params} if call else dict(params)
        try:
            self._send(wire.notification(method, payload))
        except (OSError, ProcessGone):
            pass

    # --- receiving ---

    def _on_reply(self, message: Dict[str, Any]) -> None:
        request_id = message.get("id")
        with self._state_lock:
            pending = self._pending.get(request_id)
            if pending is None:
                return
            if not message.get("more"):
                self._pending.pop(request_id, None)
        if pending.parts == 0:
            pending.parts = 1
            pending.future.set_result(message)
            return
        pending.parts += 1
        if pending.on_part is not None:
            try:
                pending.on_part(message.get("result"), not message.get("more"))
            except Exception as exc:
                _log("stream_part_failed", method=pending.method, error=str(exc))
        if message.get("more") and pending.parts % wire.ACK_EVERY == 0:
            try:
                self._send(wire.notification("more.ack", {"id": request_id, "received": pending.parts}))
            except (OSError, ProcessGone):
                pass

    def _on_notification(self, message: Dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "cancel":
            self._cancel(str(params.get("call") or ""), str(params.get("reason") or "cancelled"))
        # more.ack: this host streams no replies, so nothing to release.

    def _cancel(self, call: str, reason: str) -> None:
        with self._state_lock:
            state = self._calls.get(call)
            waiting = [p for p in self._pending.values() if p.call == call]
            self._pending = {k: v for k, v in self._pending.items() if v.call != call}
        if state is not None:
            state.cancelled = True
            state.context._cancel()
        for pending in waiting:
            if not pending.future.done():
                pending.future.set_result(wire.error_reply(0, wire.E_CANCELLED, reason))

    def _on_request(self, message: Dict[str, Any], epoch: int) -> None:
        method = str(message.get("method") or "")
        request_id = message.get("id")
        params = message.get("params") or {}
        problems = validate_params(method, params)
        if problems:
            self._reply_error(request_id, wire.E_PROTOCOL, f"{method}: {'; '.join(problems[:5])}", epoch,
                              code=-32602 if method in interface().methods else -32601)
            return
        if method == "call":
            if self._draining:
                self._reply_error(request_id, wire.E_PROCESS_GONE, "the bundle process is reloading", epoch)
                return
            self._executor.submit(self._run_call, request_id, params, epoch)
        elif method == "describe":
            self._reply(request_id, describe(self.bundle_id, self.namespace), epoch)
        elif method == "hook":
            threading.Thread(
                target=lambda: self._reply(request_id, _run_hooks(str(params["kind"]), float(params.get("timeout_seconds") or HOOK_TIMEOUT_S)), epoch),
                daemon=True, name="bundle-hook",
            ).start()
        elif method == "quiesce":
            gc.unfreeze()
            collected = gc.collect()
            gc.freeze()
            self._reply(request_id, {"settled": True, "frozen": gc.get_freeze_count(), "collected": int(collected)}, epoch)
        elif method == "reload":
            with self._state_lock:
                in_flight = len(self._calls)
            self._draining = True
            self._reply(request_id, {"draining": True, "calls_in_flight": in_flight}, epoch)
            threading.Thread(target=self._drain_and_exit, args=(float(params.get("drain_seconds") or DEFAULT_DRAIN_S),),
                             daemon=True, name="bundle-drain").start()
        elif method == "ping":
            self._reply(request_id, {"pong": True}, epoch)
        else:
            self._reply_error(request_id, wire.E_PROTOCOL, f"method {method!r} is not served here", epoch, code=-32601)

    def _reply_error(self, request_id: Any, name: str, message: str, epoch: int, *,
                     details: Optional[Dict[str, Any]] = None, tb: Optional[str] = None, code: Optional[int] = None) -> None:
        if epoch != self._epoch:
            return
        try:
            self._send(wire.error_reply(request_id, name, message, details=details, traceback=tb, code=code))
        except (OSError, ProcessGone) as exc:
            _log("reply_dropped", id=request_id, error=str(exc))

    def _drain_and_exit(self, drain_seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, drain_seconds)
        while time.monotonic() < deadline:
            with self._state_lock:
                if not self._calls:
                    break
            time.sleep(0.05)
        self._exit_code = EXIT_RELOAD
        self._stopping = True
        self._close_socket()

    # --- running a call ---

    def _invoke(self, kind: str, name: str, data: Any, context: RemoteMotetContext) -> Any:
        if kind == "command":
            spec = motet_namespace.registered_commands().get(name)
            if spec is None:
                raise LookupError(f"no command {name!r} in bundle {self.bundle_id!r}")
            payload: Any = data
            if spec.data_class is not None and hasattr(spec.data_class, "model_validate"):
                payload = spec.data_class.model_validate(data if isinstance(data, dict) else {})
            result = spec.function(payload, context) if spec.takes_context else spec.function(payload)
        elif kind == "tool":
            tool = motet_namespace.registered_tools().get(name)
            if tool is None:
                raise LookupError(f"no tool {name!r} in bundle {self.bundle_id!r}")
            result = tool.function(tool.checked_params(data))
        elif kind == "handler":
            handler = motet_namespace.registered_handlers().get(name)
            if handler is None:
                raise LookupError(f"no event handler {name!r} in bundle {self.bundle_id!r}")
            result = handler.function(_event_batch(handler, data if isinstance(data, dict) else {}), context)
            result = None if not inspect.isawaitable(result) else result
        else:
            raise ValueError(f"unknown call kind {kind!r}")
        if inspect.isawaitable(result):
            result = asyncio.run(_await(result))
        return result

    def _run_call(self, request_id: Any, params: Dict[str, Any], epoch: int) -> None:
        call = str(params["call"])
        context = RemoteMotetContext(self, call, dict(params.get("context") or {}))
        state = _Call(context, epoch, time.monotonic())
        with self._state_lock:
            self._calls[call] = state

        def answer_error(name: str, message: str, **extra: Any) -> None:
            with self._state_lock:
                cancelled, suspended = state.cancelled, state.suspended
            if cancelled:
                return  # the runtime answered the call when it cancelled it
            if suspended:
                name, message, extra = wire.E_SUSPENDED, "the body suspended", {}
            self._reply_error(request_id, name, message, epoch, **extra)

        try:
            with bound_context(context):
                try:
                    try:
                        value = self._invoke(str(params["kind"]), str(params["name"]), params.get("data"), context)
                    finally:
                        context.flush_tool_output()  # held live output goes out before the reply
                except CallSuspended:
                    answer_error(wire.E_SUSPENDED, "the body suspended")
                    return
                except CallCancelled as exc:
                    answer_error(wire.E_CANCELLED, exc.message)
                    return
                except LookupError as exc:
                    answer_error(wire.E_NOT_FOUND, str(exc))
                    return
                except BaseException as exc:
                    name, message, details, tb = error_from_exception(exc)
                    answer_error(name, message, details=details, tb=tb)
                    return
            with self._state_lock:
                cancelled, suspended = state.cancelled, state.suspended
            if cancelled:
                return  # the runtime answered the call when it cancelled it
            if suspended:
                # An upcall answered Suspended and the body carried on: the slice still ends here.
                self._reply_error(request_id, wire.E_SUSPENDED, "the body suspended", epoch)
                return
            try:
                self._reply(request_id, {"data": _jsonable(value)}, epoch)
            except Exception as exc:
                name, message, details, tb = error_from_exception(exc)
                self._reply_error(request_id, name, f"the result could not be sent: {message}", epoch, details=details, tb=tb)
        finally:
            with self._state_lock:
                self._calls.pop(call, None)

    # --- the connection ---

    def _close_socket(self) -> None:
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _fail_pending(self, reason: str) -> None:
        with self._state_lock:
            pending = list(self._pending.values())
            self._pending.clear()
            calls = list(self._calls.values())
        for item in pending:
            if not item.future.done():
                item.future.set_result(wire.error_reply(0, wire.E_PROCESS_GONE, reason))
        for state in calls:
            state.context._cancel()

    def _connect(self, timeout: float) -> Optional[socket.socket]:
        deadline = time.monotonic() + timeout
        delay = 0.05
        while not self._stopping:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(self.socket_path)
                return sock
            except OSError:
                sock.close()
                if time.monotonic() >= deadline:
                    return None
                time.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_BACKOFF_S)
        return None

    def _ready(self, sock: socket.socket) -> bool:
        with self._state_lock:
            self._next_id += 1
            request_id = self._next_id
            pending = _Pending(Future(), "", "ready")
            self._pending[request_id] = pending
        spec = interface()
        payload = {
            "protocol": {"name": wire.PROTOCOL_NAME, "version": wire.PROTOCOL_VERSION},
            "interface": {"version": spec.version, "sha256": spec.sha256},
            "sdk": {"name": SDK_NAME, "version": _version.get_version()},
            "bundle_id": self.bundle_id,
            "pid": os.getpid(),
            "slots": self.slots,
            "language": "python",
        }
        sock.sendall(wire.encode_frame(wire.request("ready", payload, request_id)))
        message = wire.read_frame(sock)
        if message is None:
            # The runtime closed the connection without answering: its listener was closing (a quiesce
            # for a snapshot) when this reconnect landed. Not a refusal: connect again.
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise OSError("the runtime closed the connection before answering ready")
        if message.get("id") != request_id:
            _log("ready_refused", reply=message)
            return False
        if "error" in message:
            _log("ready_refused", error=message["error"])
            return False
        with self._state_lock:
            self._pending.pop(request_id, None)
        return True

    def serve(self, *, connect_timeout: float = CONNECT_TIMEOUT_S) -> int:
        """Connect, say ``ready`` and serve until stopped; reconnect when the session closes."""
        first = True
        while not self._stopping:
            sock = self._connect(connect_timeout if first else float("inf"))
            if sock is None:
                _log("no_socket", path=self.socket_path, seconds=connect_timeout)
                return EXIT_NO_SOCKET
            try:
                if not self._ready(sock):
                    sock.close()
                    return EXIT_NO_SOCKET
            except (OSError, wire.FrameError) as exc:
                _log("ready_failed", error=str(exc))
                sock.close()
                time.sleep(0.2)
                continue
            self._epoch += 1
            self._sock = sock
            self._connected.set()
            _log("session_open", epoch=self._epoch, socket=self.socket_path, slots=self.slots, pid=os.getpid(),
                 first=first)
            first = False
            self._read_loop(sock, self._epoch)
            self._connected.clear()
            self._sock = None
            self._fail_pending("the session closed")
            if not self._stopping:
                _log("session_closed", epoch=self._epoch, reconnecting=True)
        return self._exit_code

    def _read_loop(self, sock: socket.socket, epoch: int) -> None:
        while not self._stopping:
            try:
                message = wire.read_frame(sock)
            except (OSError, wire.FrameError) as exc:
                _log("read_failed", error=str(exc))
                break
            if message is None:
                break
            try:
                if wire.is_reply(message):
                    self._on_reply(message)
                elif wire.is_request(message):
                    self._on_request(message, epoch)
                elif wire.is_notification(message):
                    self._on_notification(message)
            except Exception as exc:  # a bad frame must not end the session
                _log("frame_failed", error=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc())
        self._close_socket()

    def stop(self, exit_code: int = EXIT_STOPPED) -> None:
        self._exit_code = exit_code
        self._stopping = True
        self._close_socket()


# --- entry point ---


def _arguments(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="motet_sdk.process.host", description="The bundle process.")
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("serve", "describe"):
        p = sub.add_parser(mode)
        p.add_argument("--bundle", default=os.environ.get(ENV_BUNDLE_DIR, ""), help="the bundle's directory")
        p.add_argument("--bundle-id", default=os.environ.get(ENV_BUNDLE_ID, ""), help="the bundle's slug")
        p.add_argument("--packages", default=os.environ.get(ENV_PACKAGES, ""), help="the bundle's packages prefix")
        if mode == "serve":
            p.add_argument("--socket", default=os.environ.get(ENV_SOCKET, ""), help="the session socket path")
            p.add_argument("--slots", type=int, default=int(os.environ.get(ENV_SLOTS) or DEFAULT_SLOTS))
            p.add_argument("--connect-timeout", type=float, default=CONNECT_TIMEOUT_S)
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _arguments(argv)
    if not args.bundle:
        _log("no_bundle_dir")
        return 2
    if args.mode != "describe":
        # The process has no network of its own; HTTP(S) goes out through the runtime.
        from motet_sdk.process.egress import start_from_environment

        forwarder = start_from_environment()
        if forwarder is not None:
            _log("egress", address=f"{forwarder.address[0]}:{forwarder.address[1]}", socket=forwarder.unix_path)
        tag_output()
    try:
        report = import_bundle(Path(args.bundle), args.bundle_id, packages=args.packages or None)
    except BaseException as exc:
        _log("import_failed", bundle=args.bundle, error=f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return EXIT_IMPORT_FAILED
    if args.mode == "describe":
        payload = describe(report.bundle_id, report.namespace)
        payload["modules"] = list(report.modules)
        sys.stdout.write(json.dumps(payload, default=str) + "\n")
        sys.stdout.flush()
        return 0
    if not args.socket:
        _log("no_socket_path")
        return 2
    host = Host(report.bundle_id, args.socket, slots=args.slots, namespace=report.namespace)
    _log("imported", bundle=report.bundle_id, modules=len(report.modules),
         commands=len([n for n in motet_namespace.registered_commands() if n.startswith(report.namespace + ".")]),
         tools=len([n for n in motet_namespace.registered_tools() if n.startswith(report.namespace + ".")]))

    def _stop(signum: int, _frame: Any) -> None:
        _log("signal", signum=signum)
        host.stop(EXIT_STOPPED)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):  # not the main thread, or unsupported
            pass
    return host.serve(connect_timeout=float(args.connect_timeout))


if __name__ == "__main__":
    raise SystemExit(main())
