"""
Motet SDK - The local runtime stand-in for a bundle process

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    ``LocalRuntime`` plays a seat's runtime for one bundle process, with no
    platform: it listens on the session socket, accepts the process's
    ``ready``, sends it ``call`` requests, and answers every upcall of the
    bundle process interface (``motet_sdk/process/interface_v1.json``) from
    local fakes:

    - ``state``: a JSON file per bundle (``.motet/state.json``), every
      scope; ``fresh=True`` starts empty and keeps the run's state in
      memory, leaving the file as it was.
    - memory, artifacts, conversations (the call's own), schedules and
      published events: in memory, recorded in the report. Memory is
      ``motet_sdk.testing.MemoryFacts`` (``rt.memory``), answering with the
      models the runtime returns: a store with a subject supersedes the
      current one, recall (newest first; a query is a substring match)
      leaves superseded facts out unless ``include_superseded``, forget by
      ``subject`` takes the current facts with that subject, and forget
      takes superseded facts along. The ``source`` and ``kind``
      vocabularies are checked by the interface. ``scope: project`` (after
      the manifest's ``memory: project_write``) writes and forgets the
      bundle's own project facts, held for review as the organization's
      default; ``rt.memory.approve(fact_id)`` plays the admin.
      Conversations are ``motet_sdk.testing.MemoryConversations`` over
      ``rt.conversations``: search is a substring match of the query over
      the ``messages`` (``{"role", "content", "at"}``) seeded there,
      returning ``ConversationSearchResult``, other conversations only
      unless ``include_current``; ``since`` / ``until`` filter on ``at``,
      date words are not read.
    - commands and tools of this bundle (``compose.*``, ``commands.run``,
      ``tools.execute``): run in the same process as further calls (a
      tool's parameters checked by its ``schema=`` model first, as a seat
      checks them); any
      other command, tool, agent or workflow is refused with the message a
      seat would give, unless a stub answers it (``stubs={name: answer}``).
    - models: a deterministic stub (``models="stub"``, the default), or the
      author's provider key from the environment (``models="key"``;
      refused when ``CI`` is set unless ``allow_ci_models``).
    - the vault: ``.motet/vault.json`` (values on this machine; the report
      says so). Its ``credentials`` hold values under the ids a seat
      reads: the bundle's own space as ``bundle:{bundle}:{name}`` (and
      ``bundle:{bundle}:user:local-user:{name}`` for ``scope="user"``,
      mapped by ``motet_sdk.bundle_credentials``), a declared secret as
      ``{"value": "..."}`` there, and shared tenant credentials under their
      own names; ``api_keys`` and ``bearer_tokens`` hold
      the shared values by service. A required secret that is missing
      raises ``BundleSecretMissing``. A platform credential, a tenant
      encryption key or a person's own entry (their sign-in, a token in
      their Lockbox; ``motet_sdk.vault_ids``) is refused whatever the
      manifest names, with the ``PermissionError`` a seat's
      ``motet.vault`` raises.
    - the Lockbox: ``motet.lockbox.use(entry)`` is answered from the vault
      file's ``lockbox`` section (or the ``lockbox`` argument), which
      stands for the one local person's entries. An entry is your own
      token for the service, ``{"github": {"value": "...", "account":
      "me"}}``, or a state to try your handling of it, ``{"github":
      "needs_consent"}`` (``needs_connection``, ``needs_consent``,
      ``needs_reconnect``, ``needs_scopes``, ``not_a_person``); an entry it
      does not hold answers ``needs_connection``. ``needs_scopes`` names
      the scopes the manifest's ``permissions.entries`` mapping lists as
      missing; an entry with ``"scopes": [...]`` (what your own sign-in
      holds) answers ``needs_scopes`` with the listed ones it lacks, as a
      seat does, and one without ``scopes`` is not checked. As on a seat, the manifest must name
      the entry under ``permissions.entries`` and ``config/exec.yaml``
      must declare the hosts the code reaches, or the call raises
      ``PermissionError``. A value served is replaced with ``***`` in
      whatever the process sends back (a result, an error, an upcall, an
      event, a log line), as a seat replaces it
      (``motet_sdk.process.served``).
    - published events go out as the call's tenant (``motet_sdk.events``):
      one naming another tenant is refused, as the seat's servicer refuses it,
      and a kind outside the bundle's namespace too; each is stamped with an
      ``event_id`` and the runtime's provenance.
    - stream writes follow the seat's rules (``motet_sdk.streams``): one of
      Motet's frame names or another task's response stream is refused, and
      ``ensure_stream``'s TTL is held to a minute through a day.

    ``emit(*events)`` plays the platform's event delivery for this one
    bundle: each event is stamped as the platform stamps it (an
    ``event_id``; ``provenance`` ``core`` unless the event names a
    publisher, project ``default`` unless it names one), and each of the
    bundle's event handlers (``@motet.on``) that the platform would
    subscribe (``motet_sdk.event_matching.handler_problems``) and whose
    kinds, ``where`` and observe scope match (``handler_matches``) is called
    once per project with that project's matching events as its batch, in
    that project (its ``scope="project"`` state is the project's), as its
    ``run_as`` principal (the bundle's name by default). It answers one
    ``RunResult`` per handler call. It is a
    single-bundle harness: other bundles' events are matched only as this
    bundle's ``depends_on`` and the declared kinds you pass allow.

    Every upcall is first judged by the seat's policy
    (``motet_sdk.permissions.upcall_refusal``) under the manifest's
    ``permissions`` block, so a refusal here is the refusal a seat gives.
    The process's HTTP(S) goes through the seat's egress proxy
    (``motet_sdk.process.egress_proxy``: public addresses only, and only
    the hosts the bundle's ``config/exec.yaml`` declares under ``network``
    when it declares any, as on a seat). Every
    message both ways is validated against the interface description; a
    violation is recorded and fails the report, so this is also the
    conformance harness for a bundle process in another language.

    Launchers: ``plain`` starts ``python -m motet_sdk.process.host serve``
    as a child of this interpreter (no sandbox), or for a ``node26`` bundle
    the TypeScript host of its own ``@motet/sdk`` (``node_modules``) on the
    PATH's Node; ``attach`` waits for a
    process started elsewhere (``motet bundle run`` starts the bundle
    container beside a container running this stand-in, as a Docker seat
    pairs its runtime and bundle containers: ``--network none``, ``nobody``,
    read-only, limits); ``in-process`` imports the bundle into this
    interpreter and runs each call with a context whose upcalls reach the
    same fakes without a socket (fast; nothing of the image or sandbox; a
    Python bundle only).

Dependencies:
    - motet_sdk.process: wire, interface, errors, remote context, host, egress proxy
    - motet_sdk.permissions: the policy a seat applies
    - motet_sdk.vault_ids: the vault ids a seat's ``motet.vault`` refuses
    - motet_sdk.bundle_credentials: the bundle's own space and its required secrets
    - motet_sdk.events: the tenant a published event goes out as
    - motet_sdk.testing: MemoryFacts and MemoryConversations, the memory and conversations
      stand-ins (shared with MockMotetContext)

Usage:
    from motet_sdk.testing import LocalRuntime

    with LocalRuntime("my-bundle", launcher="plain", fresh=True) as rt:
        run = rt.call("my-bundle.greet", {"name": "Ada"})
        run.data, run.upcalls, run.refusals, rt.report()["violations"]

    python -m motet_sdk.local_runtime serve --config /config/run.json   # the stand-in container

Notes:
    - The socket directory must be short: an AF_UNIX path is at most 108
      bytes (the default is a fresh directory under /tmp).
    - Nothing here talks to a platform; a pass says which checks ran
      against fakes, and a publish to a real stack stays the last check.
    - A reply that arrives after its request timed out (a call answered as
      timed out and sent ``cancel`` whose body still finished) is dropped,
      as a seat's session drops it. A reply to a request the stand-in never
      sent is a violation.
    - ``MOTET_LOCAL_BUNDLE_HOST`` (``plain`` launcher only) is the command
      that runs in place of ``python -m motet_sdk.process.host``; the
      ``serve`` arguments follow it, e.g.
      ``MOTET_LOCAL_BUNDLE_HOST="node motet-sdk/typescript/spike/src/host.ts"``.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from motet_sdk import permissions as policy
from motet_sdk._version import get_version
from motet_sdk.events import event_for_tenant, event_tenant_refusal, namespaced_kind, stamp_provenance
from motet_sdk.process import wire
from motet_sdk.process.served import ServedValues
from motet_sdk.process.interface import (
    DIRECTION_TO_BUNDLE,
    DIRECTION_TO_RUNTIME,
    KIND_NOTIFICATION,
    interface,
    validate_params,
    validate_result,
)
from motet_sdk.state_rules import state_key, state_payload
from motet_sdk.streams import ToolOutputBudget, bundle_stream_ttl, stream_refusal
from motet_sdk.bundle_runtimes import LANGUAGE_NODE, node_flags, runtime_language
from motet_sdk.bundle_types import declared_namespace
from motet_sdk.testing import MemoryConversations, MemoryFacts
from motet_sdk.bundle_credentials import (
    SCOPE_TENANT,
    BundleSecretMissing,
    bundle_credential_id,
    bundle_space_refusal,
    required_secret_names,
)
from motet_sdk.vault_ids import vault_credential_id, vault_platform_refusal

SOCKET_NAME = "session.sock"
# The plain launcher's bundle process command, in place of python -m motet_sdk.process.host.
ENV_LOCAL_BUNDLE_HOST = "MOTET_LOCAL_BUNDLE_HOST"
EGRESS_SOCKET_NAME = "egress.sock"
EGRESS_PORT = 18080
LAUNCHERS = ("plain", "attach", "in-process")
MODELS_STUB = "stub"
MODELS_KEY = "key"
DEFAULT_TIMEOUT_S = 120.0
TENANT = "local"
PRINCIPAL = "local-user"
# The project a call runs in unless an event it handles came from another (``emit``).
PROJECT = "default"
STATE_FILE = "state.json"
VAULT_FILE = "vault.json"
LOCAL_DIR = ".motet"
SCOPES = ("namespace", "project", "user", "conversation")
RUNTIME_NAME = "motet-sdk LocalRuntime"


class LocalRuntimeError(RuntimeError):
    """The stand-in could not start, the process did not connect, or the session broke."""


class CallError(RuntimeError):
    """The bundle's call answered with an error (``name`` is the named error, e.g. ``CallFailed``)."""

    def __init__(self, name: str, message: str, details: Optional[Dict[str, Any]] = None, tb: str = "") -> None:
        super().__init__(f"{name}: {message}")
        self.name = name
        self.message = message
        self.details = dict(details or {})
        self.traceback = tb


class _Refused(Exception):
    def __init__(self, area: str, reason: str) -> None:
        super().__init__(reason)
        self.area = area
        self.reason = reason


# schedules.* change upcalls -> the change each makes.
_SCHEDULE_CHANGES = {"schedules.suspend": "suspend", "schedules.resume": "resume",
                     "schedules.cancel": "cancel", "schedules.delete": "delete"}


class _Failed(Exception):
    """A helper's failure, answered under a named error."""

    def __init__(self, name: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.name = name
        self.message = message
        self.details = dict(details or {})


@dataclass
class Upcall:
    """One upcall the process made: what, for which call, and how it ended."""

    method: str
    call: str
    outcome: str  # ok | refused | failed | invalid
    seconds: float
    detail: str = ""


@dataclass
class RunResult:
    """One call's outcome."""

    name: str
    kind: str
    data: Any = None
    error: Optional[Dict[str, Any]] = None
    seconds: float = 0.0
    upcalls: List[Upcall] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def refusals(self) -> List[Upcall]:
        return [u for u in self.upcalls if u.outcome == "refused"]


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool, bytes)):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    return str(value)


# --- the fakes ---


class LocalState:
    """``motet.state`` in a JSON file: ``{scope: {qualifier: {key: {"value", "expires"}}}}``."""

    def __init__(self, path: Optional[Path], *, fresh: bool = False, initial: Optional[Dict[str, Any]] = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.data: Dict[str, Any] = {}
        if initial is not None and not fresh:
            self.data = copy.deepcopy(initial)
        elif path is not None and path.is_file() and not fresh:
            try:
                self.data = json.loads(path.read_text(encoding="utf-8")) or {}
            except (OSError, ValueError):
                self.data = {}

    def _bucket(self, scope: str, qualifier: str) -> Dict[str, Any]:
        return self.data.setdefault(scope, {}).setdefault(qualifier, {})

    def _live(self, entry: Optional[Dict[str, Any]]) -> bool:
        return entry is not None and (entry.get("expires") is None or float(entry["expires"]) > time.time())

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True, default=str), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, scope: str, qualifier: str, key: str) -> Any:
        with self._lock:
            entry = self._bucket(scope, qualifier).get(key)
            return entry["value"] if self._live(entry) else None

    def set(self, scope: str, qualifier: str, key: str, value: Any, *, ttl: Optional[float], if_absent: bool) -> bool:
        with self._lock:
            bucket = self._bucket(scope, qualifier)
            if if_absent and self._live(bucket.get(key)):
                return False
            bucket[key] = {"value": value, "expires": (time.time() + float(ttl)) if ttl else None}
            self._save()
            return True

    def delete(self, scope: str, qualifier: str, key: str) -> bool:
        with self._lock:
            existed = self._live(self._bucket(scope, qualifier).pop(key, None))
            self._save()
            return existed

    def keys(self, scope: str, qualifier: str, prefix: str) -> List[str]:
        with self._lock:
            bucket = self._bucket(scope, qualifier)
            return sorted(k for k, v in bucket.items() if k.startswith(prefix) and self._live(v))


def stub_completion(provider: str, model_name: str, messages: List[Any]) -> Dict[str, Any]:
    """The deterministic model stub: the same messages give the same answer, and it says it is a stub."""
    last = ""
    for message in reversed(messages or []):
        if isinstance(message, dict) and str(message.get("role") or "user") == "user":
            content = message.get("content")
            last = content if isinstance(content, str) else json.dumps(content, sort_keys=True, default=str)
            break
        if isinstance(message, str):
            last = message
            break
    digest = hashlib.sha256(json.dumps(_jsonable(messages), sort_keys=True).encode()).hexdigest()[:8]
    content = f"[stub {digest}] {last[:200]}"
    words = max(1, len(json.dumps(_jsonable(messages)).split()))
    return {"content": content, "model": f"stub:{model_name or 'model'}", "provider": provider or "stub",
            "model_name": model_name, "finish_reason": "stop", "prompt_tokens": words,
            "completion_tokens": len(content.split()), "total_tokens": words + len(content.split()), "stub": True}


def _key_completion(provider: str, model_name: str, messages: List[Any], kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """A real completion with the author's key from the environment (never stored)."""
    import urllib.request

    chat = [m for m in messages if isinstance(m, dict)]
    provider = (provider or "").lower()
    if provider == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            raise _Failed(wire.E_HELPER, "models=key needs ANTHROPIC_API_KEY in the environment")
        system = "\n".join(str(m.get("content")) for m in chat if m.get("role") == "system")
        body = {"model": model_name, "max_tokens": int(kwargs.get("max_tokens") or 1024),
                "messages": [{"role": m.get("role"), "content": m.get("content")} for m in chat if m.get("role") != "system"]}
        if system:
            body["system"] = system
        request = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                         headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                                  "content-type": "application/json"})
        with urllib.request.urlopen(request, timeout=120) as resp:
            answer = json.loads(resp.read().decode())
        text = "".join(part.get("text", "") for part in answer.get("content") or [] if part.get("type") == "text")
        usage = answer.get("usage") or {}
        return {"content": text, "model": f"anthropic:{model_name}", "provider": "anthropic", "model_name": model_name,
                "finish_reason": answer.get("stop_reason"), "prompt_tokens": usage.get("input_tokens"),
                "completion_tokens": usage.get("output_tokens"), "total_tokens": None}
    if provider in ("openai", ""):
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key:
            raise _Failed(wire.E_HELPER, "models=key needs OPENAI_API_KEY in the environment")
        body = {"model": model_name, "messages": [{"role": m.get("role"), "content": m.get("content")} for m in chat]}
        request = urllib.request.Request("https://api.openai.com/v1/chat/completions", data=json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {key}", "content-type": "application/json"})
        with urllib.request.urlopen(request, timeout=120) as resp:
            answer = json.loads(resp.read().decode())
        choice = (answer.get("choices") or [{}])[0]
        usage = answer.get("usage") or {}
        return {"content": (choice.get("message") or {}).get("content") or "", "model": f"openai:{model_name}",
                "provider": "openai", "model_name": model_name, "finish_reason": choice.get("finish_reason"),
                "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                "total_tokens": usage.get("total_tokens")}
    raise _Failed(wire.E_HELPER, f"models=key answers anthropic and openai; {provider!r} is not one of them")


# --- the session (runtime side, stdlib only) ---


class _Session:
    """One connected bundle process: a reader thread, the runtime's pending requests, upcalls served on a pool."""

    def __init__(self, conn: socket.socket, on_request: Callable[[Dict[str, Any]], None],
                 on_notification: Callable[[Dict[str, Any]], None], on_violation: Callable[[str], None]) -> None:
        self.conn = conn
        self._on_request = on_request
        self._on_notification = on_notification
        self._violation = on_violation
        self._send_lock = threading.Lock()
        self._pending: Dict[int, Future] = {}
        # Requests answered as timed out: a reply to one may still arrive and is dropped.
        self._expired: set = set()
        self._next = 0
        self._lock = threading.Lock()
        self.closed = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="local-runtime-upcall")
        self._reader = threading.Thread(target=self._read, daemon=True, name="local-runtime-reader")

    def start(self) -> None:
        self._reader.start()

    def send(self, message: Dict[str, Any]) -> None:
        _check_outgoing(message, self._violation)
        frame = wire.encode_frame(message)
        with self._send_lock:
            if self.closed.is_set():
                raise LocalRuntimeError("the session is closed")
            self.conn.sendall(frame)

    def request(self, method: str, params: Dict[str, Any], *, timeout: float) -> Dict[str, Any]:
        with self._lock:
            self._next += 1
            request_id = self._next
            future: Future = Future()
            self._pending[request_id] = future
        future.method = method  # type: ignore[attr-defined]
        self.send(wire.request(method, params, request_id))
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            with self._lock:
                self._expired.add(request_id)
            raise
        finally:
            with self._lock:
                self._pending.pop(request_id, None)

    def _read(self) -> None:
        try:
            while True:
                message = wire.read_frame(self.conn)
                if message is None:
                    break
                if wire.is_reply(message):
                    with self._lock:
                        future = self._pending.get(message.get("id"))
                        late = future is None and message.get("id") in self._expired
                        if late:
                            self._expired.discard(message.get("id"))
                    if late:
                        continue  # the request timed out; a seat drops the reply too
                    if future is None:
                        self._violation(f"a reply to request {message.get('id')!r}, which is not pending")
                        continue
                    method = getattr(future, "method", "")
                    if "result" in message:
                        for problem in validate_result(method, message.get("result")):
                            self._violation(f"{method} result from the bundle: {problem}")
                    future.set_result(message)
                elif wire.is_request(message):
                    self.pool.submit(self._on_request, message)
                elif wire.is_notification(message):
                    self._on_notification(message)
                else:
                    self._violation(f"a message that is neither request, notification nor reply: {sorted(message)}")
        except (OSError, wire.FrameError) as exc:
            if not self.closed.is_set():
                self._violation(f"the session broke: {exc}")
        finally:
            self.closed.set()
            with self._lock:
                pending, self._pending = list(self._pending.values()), {}
            for future in pending:
                if not future.done():
                    future.set_exception(LocalRuntimeError("the bundle process closed the session"))

    def close(self) -> None:
        self.closed.set()
        for how in (socket.SHUT_RDWR,):
            try:
                self.conn.shutdown(how)
            except OSError:
                pass
        try:
            self.conn.close()
        except OSError:
            pass
        self.pool.shutdown(wait=False, cancel_futures=True)


def _check_outgoing(message: Dict[str, Any], violation: Callable[[str], None]) -> None:
    """What this stand-in sends must conform too: a stand-in that drifts from the interface is a bug."""
    if "method" in message:
        method = str(message["method"])
        entry = interface().methods.get(method)
        if entry is None or entry["direction"] not in (DIRECTION_TO_BUNDLE, "both"):
            violation(f"the stand-in sent {method}, which is not a runtime>bundle method")
            return
        for problem in validate_params(method, message.get("params")):
            violation(f"the stand-in's {method} params: {problem}")


# --- the stand-in ---


def bundle_runtime(bundle_dir: Path) -> str:
    """The runtime ``bundle_dir``'s ``config/exec.yaml`` names (the default runtime when it names none)."""
    from motet_sdk.bundle_build import EXEC_FILES, runtime_of

    return runtime_of({name: (bundle_dir / name).read_bytes() for name in EXEC_FILES if (bundle_dir / name).is_file()})


def bundle_hosts(bundle_dir: Path) -> Optional[Tuple[str, ...]]:
    """The hosts ``bundle_dir``'s ``config/exec.yaml`` declares for its code (``network:``).

    None when it declares none or ``open`` (any public host), ``()`` for
    ``none``. Raises ``LocalRuntimeError`` for a declaration that does not
    read: lint refuses it too.
    """
    from motet_sdk.bundle_build import EXEC_FILES
    from motet_sdk.exec_config import NETWORK_OPEN, declared_network

    for name in EXEC_FILES:
        path = bundle_dir / name
        if not path.is_file():
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            declared = declared_network(loaded) if isinstance(loaded, dict) else None
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise LocalRuntimeError(f"{path}: the network declaration does not read ({exc})") from exc
        if declared is None or declared.mode == NETWORK_OPEN:
            return None
        return tuple(declared.hosts)
    return None


def local_node_host(bundle_dir: Path) -> str:
    """The TypeScript host of the bundle's own ``@motet/sdk`` (its ``./host`` export under ``node_modules``)."""
    sdk = bundle_dir / "node_modules" / "@motet" / "sdk"
    try:
        manifest = json.loads((sdk / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LocalRuntimeError(f"{sdk} has no readable package.json ({exc}): run npm install in {bundle_dir}") from exc
    entry = (manifest.get("exports") or {}).get("./host")
    if isinstance(entry, dict):
        entry = entry.get("import") or entry.get("default")
    if not isinstance(entry, str) or not entry:
        raise LocalRuntimeError(f"{sdk}/package.json exports no ./host: this @motet/sdk is too old to host a bundle")
    return str((sdk / entry).resolve())


class LocalRuntime:
    """A seat runtime for one bundle process, with local fakes behind every upcall."""

    def __init__(
        self,
        bundle_dir: Any,
        *,
        bundle_id: str = "",
        launcher: str = "plain",
        socket_dir: Optional[str] = None,
        state_path: Optional[Any] = None,
        fresh: bool = False,
        initial_state: Optional[Dict[str, Any]] = None,
        vault: Optional[Dict[str, Any]] = None,
        vault_path: Optional[Any] = None,
        lockbox: Optional[Dict[str, Any]] = None,
        models: str = MODELS_STUB,
        allow_ci_models: bool = False,
        stubs: Optional[Dict[str, Any]] = None,
        egress: bool = True,
        python: str = sys.executable,
        node: str = "",
        connect_timeout: float = 60.0,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        if launcher not in LAUNCHERS:
            raise ValueError(f"launcher is one of {', '.join(LAUNCHERS)}")
        if models not in (MODELS_STUB, MODELS_KEY):
            raise ValueError("models is 'stub' or 'key'")
        if models == MODELS_KEY and os.environ.get("CI") and not allow_ci_models:
            raise LocalRuntimeError("models=key is refused when CI is set (pass allow_ci_models to use a key in CI)")
        self.bundle_dir = Path(bundle_dir).resolve()
        manifest_file = self.bundle_dir / "manifest.yaml"
        self.manifest: Dict[str, Any] = yaml.safe_load(manifest_file.read_text()) if manifest_file.is_file() else {}
        self.bundle_id = (bundle_id or str(self.manifest.get("name") or self.bundle_dir.name)).strip().lower()
        self.namespace = declared_namespace(self.manifest)
        self.permissions, self.permission_problems = policy.parse_permissions(self.manifest)
        # No installed catalog here: the bundle serves its namespace's names, and another namespace's names
        # stand for a bundle named like that namespace (what --stub answers for).
        self.permissions = replace(self.permissions, resolve=self._serving_bundle)
        self.launcher = launcher
        self.runtime = bundle_runtime(self.bundle_dir)
        self.language = runtime_language(self.runtime)
        if self.language == LANGUAGE_NODE and launcher == "in-process":
            raise LocalRuntimeError(f"a {self.runtime} bundle runs in a Node process: use the plain launcher "
                                    "(motet bundle run --no-container) or the container pair (the default)")
        self.node = node or shutil.which("node") or "node"
        self._own_socket_dir = socket_dir is None
        self.socket_dir = socket_dir or tempfile.mkdtemp(prefix="mlr-", dir="/tmp")
        local = self.bundle_dir / LOCAL_DIR
        # A fresh run keeps its state in memory: it starts empty and leaves the file as it was.
        state_file = Path(state_path) if state_path else (None if fresh or initial_state is not None else local / STATE_FILE)
        self.state = LocalState(state_file, fresh=fresh, initial=initial_state)
        self.vault = dict(vault) if vault is not None else self._load_vault(Path(vault_path) if vault_path else local / VAULT_FILE)
        # The local person's Lockbox entries: the argument, else the vault file's ``lockbox`` section.
        held = lockbox if lockbox is not None else self.vault.get("lockbox")
        self.lockbox: Dict[str, Any] = dict(held) if isinstance(held, dict) else {}
        # The Lockbox values served to the process: replaced in whatever it sends back, as a seat does.
        self._served = ServedValues()
        self.models = models
        self.stubs: Dict[str, Any] = dict(stubs or {})
        self.egress = egress
        self.python = python
        self.connect_timeout = connect_timeout
        self._log = log or (lambda _line: None)
        # What happened, for the report.
        self.upcalls: List[Upcall] = []
        self.violations: List[str] = []
        self.logs: List[Dict[str, Any]] = []
        self.warnings: List[str] = []
        self.tokens: List[str] = []
        self.stream_events: List[Dict[str, Any]] = []
        self.tool_output: List[Dict[str, Any]] = []
        self._tool_output_budgets: Dict[str, ToolOutputBudget] = {}
        self.published: List[Dict[str, Any]] = []
        self.schedules: List[Dict[str, Any]] = []
        self.workflow_runs: Dict[str, Dict[str, Any]] = {}
        self.notes: List[str] = []
        self.memory = MemoryFacts(bundle=self.bundle_id)
        self.artifacts: Dict[str, Dict[str, Any]] = {}
        self.conversations: Dict[str, Dict[str, Any]] = {}
        self.described: Dict[str, Any] = {}
        self.ready: Dict[str, Any] = {}
        self._calls: Dict[str, Dict[str, Any]] = {}
        self._observers: Dict[str, Tuple[Any, set, int]] = {}
        self._lock = threading.Lock()
        self._session: Optional[_Session] = None
        self._listener: Optional[socket.socket] = None
        self._proxy: Any = None
        self._process: Optional[subprocess.Popen] = None
        self._stderr: List[str] = []
        self._vault_noted = False

    # --- lifecycle ---

    @staticmethod
    def _load_vault(path: Path) -> Dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError) as exc:
            raise LocalRuntimeError(f"{path} is not JSON: {exc}") from exc

    @property
    def socket_path(self) -> str:
        return os.path.join(self.socket_dir, SOCKET_NAME)

    def egress_env(self, socket_dir: Optional[str] = None) -> Dict[str, str]:
        """The process's environment for the egress proxy (``socket_dir`` as the process sees it)."""
        proxy = f"http://127.0.0.1:{EGRESS_PORT}"
        return {
            "MOTET_BUNDLE_EGRESS_SOCKET": os.path.join(socket_dir or self.socket_dir, EGRESS_SOCKET_NAME),
            "MOTET_BUNDLE_EGRESS_PORT": str(EGRESS_PORT),
            "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
            "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
        }

    def start(self) -> "LocalRuntime":
        if self.launcher == "in-process":
            self._start_in_process()
            return self
        if len(self.socket_path.encode()) > 104:
            raise LocalRuntimeError(f"socket path {self.socket_path!r} is too long for AF_UNIX; use a shorter socket_dir")
        os.makedirs(self.socket_dir, exist_ok=True)
        os.chmod(self.socket_dir, 0o777 if self.launcher == "attach" else 0o711)
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(self.socket_path)
        os.chmod(self.socket_path, 0o666)
        listener.listen(4)
        listener.settimeout(0.2)
        self._listener = listener
        if self.egress:
            from motet_sdk.process.egress_proxy import EgressProxy

            self._proxy = EgressProxy(os.path.join(self.socket_dir, EGRESS_SOCKET_NAME), bundle_id=self.bundle_id,
                                      hosts=bundle_hosts(self.bundle_dir), log=self._egress_log)
            self._proxy.start()
        if self.launcher == "plain":
            self._launch_plain()
        self._log(f"listening on {self.socket_path}")
        self._accept()
        return self

    def _egress_log(self, level: str, event: str, **fields: Any) -> None:
        self.logs.append({"source": "egress", "level": level, "event": event, **{k: _jsonable(v) for k, v in fields.items()}})

    def _launch_plain(self) -> None:
        import motet_sdk

        sdk_root = str(Path(motet_sdk.__file__).resolve().parent.parent)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
               "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPATH": os.pathsep.join(p for p in (sdk_root, os.environ.get("PYTHONPATH", "")) if p),
               "MOTET_WORKER_BUNDLE_ID": self.bundle_id}
        if self.egress:
            env.update(self.egress_env())
        serve = ["serve", "--socket", self.socket_path, "--bundle", str(self.bundle_dir), "--bundle-id", self.bundle_id,
                 "--slots", "8"]
        explicit = shlex.split(os.environ.get(ENV_LOCAL_BUNDLE_HOST, ""))
        if explicit:
            argv = explicit + serve
        elif self.language == LANGUAGE_NODE:
            env["NODE_USE_ENV_PROXY"] = "1"
            argv = [self.node, *node_flags(), local_node_host(self.bundle_dir), *serve, "--packages", str(self.bundle_dir)]
        else:
            argv = [self.python, "-m", "motet_sdk.process.host", *serve]
        self._process = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        threading.Thread(target=self._drain_stderr, daemon=True, name="local-runtime-stderr").start()

    def _drain_stderr(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        for line in self._process.stderr:
            line = line.rstrip()
            self._stderr.append(line)
            self._log(line)

    def _accept(self) -> None:
        assert self._listener is not None
        deadline = time.monotonic() + self.connect_timeout
        while True:
            if self._process is not None and self._process.poll() is not None:
                raise LocalRuntimeError(f"the bundle process exited ({self._process.returncode}) before it connected:\n"
                                        + "\n".join(self._stderr[-30:]))
            try:
                conn, _ = self._listener.accept()
                break
            except socket.timeout:
                if time.monotonic() > deadline:
                    raise LocalRuntimeError(f"no bundle process connected to {self.socket_path} in {self.connect_timeout:.0f}s")
        conn.settimeout(None)
        ready = wire.read_frame(conn)
        if not ready or ready.get("method") != "ready" or not wire.is_request(ready):
            conn.close()
            raise LocalRuntimeError(f"the process's first message was not ready: {ready!r}")
        problems = validate_params("ready", ready.get("params"))
        for problem in problems:
            self._violation(f"ready: {problem}")
        params = dict(ready.get("params") or {})
        spec = interface()
        protocol = params.get("protocol") or {}
        if protocol.get("name") != wire.PROTOCOL_NAME or protocol.get("version") != wire.PROTOCOL_VERSION \
                or (params.get("interface") or {}).get("version") != spec.version:
            conn.sendall(wire.encode_frame(wire.error_reply(ready.get("id"), wire.E_PROTOCOL,
                                                            "this stand-in serves another protocol or interface")))
            conn.close()
            raise LocalRuntimeError(f"the process speaks {protocol} interface {params.get('interface')}; this stand-in "
                                    f"serves {wire.PROTOCOL_NAME} v{wire.PROTOCOL_VERSION} interface {spec.version}")
        self.ready = params
        session = _Session(conn, self._serve_request, self._serve_notification, self._violation)
        result = {"accepted": True, "protocol_version": wire.PROTOCOL_VERSION, "interface_version": spec.version,
                  "runtime": {"name": RUNTIME_NAME, "version": get_version()}, "permission_mode": "enforce"}
        for problem in validate_result("ready", result):
            self._violation(f"the stand-in's ready result: {problem}")
        conn.sendall(wire.encode_frame(wire.result_reply(ready.get("id"), result)))
        self._session = session
        session.start()
        self.described = session.request("describe", {}, timeout=60.0).get("result") or {}

    def _start_in_process(self) -> None:
        from motet_sdk import motet_namespace
        from motet_sdk.process import host

        host.import_bundle(self.bundle_dir, self.bundle_id)
        self.described = host.describe(self.bundle_id, self.namespace)
        self._namespace = motet_namespace

    def stop(self) -> None:
        # The listener first, so the process does not reconnect; then the session; then the process.
        if self._listener is not None:
            self._listener.close()
            self._listener = None
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                pass
        if self._session is not None:
            self._session.close()
            self._session = None
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=5)
            self._process = None
        if self._proxy is not None:
            self._proxy.close()
            self._proxy = None
        if self._own_socket_dir and self.launcher != "in-process":
            shutil.rmtree(self.socket_dir, ignore_errors=True)
        if self.launcher == "in-process" and getattr(self, "_namespace", None) is not None:
            # Leave this interpreter as it was: the bundle's registrations and modules go.
            self._namespace.clear_registrations(self.namespace)
            for module in [m for m in sys.modules if m == f"bundle.{self.bundle_id}" or m.startswith(f"bundle.{self.bundle_id}.")]:
                sys.modules.pop(module, None)
            self._namespace = None

    def __enter__(self) -> "LocalRuntime":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    # --- calls ---

    def _serving_bundle(self, name: str) -> Optional[str]:
        from motet_sdk.bundle_types import namespace_of

        found = namespace_of(name)
        return self.bundle_id if found and found == self.namespace else (found or None)

    def names(self, kind: str) -> List[str]:
        return [str(d.get("name")) for d in self.described.get(f"{kind}s") or []]

    def emit(self, *events: Dict[str, Any], declared: Optional[Dict[str, List[str]]] = None,
             timeout: float = DEFAULT_TIMEOUT_S) -> List[RunResult]:
        """Deliver ``events`` to the bundle's matching event handlers; their outcomes.

        One batch per handler and project, as a seat delivers them: an event's
        project is ``provenance.project_id`` (``default`` when it names none),
        and the handler runs there, so its project state is that project's.
        ``declared`` maps each other namespace whose bundle is in
        ``depends_on`` to the kinds that bundle declares, as the installed
        catalog would.
        """
        from motet_sdk.event_matching import handler_problems, handler_matches
        from motet_sdk.events import new_event_id

        stamped = []
        for event in events:
            item = dict(event or {})
            item.setdefault("event_id", new_event_id())
            provenance = dict(item.get("provenance") or {})
            provenance.setdefault("publisher", "core")
            provenance.setdefault("tenant_id", TENANT)
            provenance.setdefault("project_id", PROJECT)
            provenance.setdefault("depth", 0)
            item["provenance"] = provenance
            if isinstance(item.get("data"), dict):
                item["data"] = {"tenant_id": TENANT, **item["data"]}
            stamped.append(item)
        run_as = self.manifest.get("run_as")
        entries = [str(e) for e in (run_as if isinstance(run_as, list) else [run_as] if run_as else [])]
        results: List[RunResult] = []
        for handler in self.described.get("handlers") or []:
            problems = handler_problems(self.namespace, handler, permissions=self.permissions, run_as=entries,
                                        declared=declared)
            if problems:
                self._log(f"handler {handler.get('name')} would not be subscribed: {'; '.join(problems)}")
                continue
            matched = [e for e in stamped if handler_matches(
                handler.get("kinds") or [], handler.get("where") or {}, e, namespace=self.namespace,
                scope=self.permissions.events.observe_scope, dependencies=list(declared or {}),
                declared=declared)]
            # A seat's batch holds one project's events and runs in that project.
            by_project: Dict[str, List[Dict[str, Any]]] = {}
            for e in matched:
                by_project.setdefault(str(e["provenance"].get("project_id") or PROJECT), []).append(e)
            for project, batch in by_project.items():
                results.append(self._run_handler(handler, batch, project, timeout))
        return results

    def _run_handler(self, handler: Dict[str, Any], batch: List[Dict[str, Any]], project: str,
                     timeout: float) -> RunResult:
        """One handler call with one project's events, run in that project."""
        name = str(handler["name"])
        call_id = uuid.uuid4().hex[:12]
        started = time.monotonic()
        result = RunResult(name=name, kind="handler")
        data = {"events": batch, "handler_id": f"{self.bundle_id}:{name.split('.')[-1]}",
                "handler": name.split(".")[-1], "attempt": 1, "event_model": handler.get("event_model")}
        try:
            result.data = self._run(call_id, "handler", name, data, "", timeout,
                                    principal=str(handler.get("run_as") or "") or self.namespace, project=project)
        except CallError as exc:
            result.error = {"name": exc.name, "message": exc.message, "details": exc.details,
                            "traceback": exc.traceback}
        result.seconds = round(time.monotonic() - started, 3)
        with self._lock:
            result.upcalls = [u for u in self.upcalls if u.call in self._family(call_id)]
        return result

    def _kind_of(self, name: str) -> str:
        if name in self.names("command"):
            return "command"
        if name in self.names("tool"):
            return "tool"
        raise LocalRuntimeError(f"bundle {self.bundle_id!r} has no command or tool {name!r} "
                                f"(commands: {', '.join(self.names('command')) or 'none'}; "
                                f"tools: {', '.join(self.names('tool')) or 'none'})")

    def _context(self, call_id: str, conversation_id: str, project: str = PROJECT) -> Dict[str, Any]:
        return {"task_id": f"local-task-{call_id}", "command_id": f"local-cmd-{call_id}", "conversation_id": conversation_id,
                "tenant_id": TENANT, "principal_id": PRINCIPAL, "project_id": project, "bundle_id": self.bundle_id,
                "metadata": {}}

    def _project_of(self, call: str) -> str:
        """The project a call runs in: its own, or its parent's for a call it made."""
        with self._lock:
            return str((self._calls.get(call) or {}).get("project") or PROJECT)

    def call(self, name: str, data: Optional[Dict[str, Any]] = None, *, kind: str = "", conversation_id: str = "",
             timeout: float = DEFAULT_TIMEOUT_S) -> RunResult:
        """Run one command or tool of the bundle; the outcome with every upcall it made."""
        name = name if "." in name else f"{self.namespace}.{name}"
        kind = kind or self._kind_of(name)
        conversation = conversation_id or "local-conversation"
        call_id = uuid.uuid4().hex[:12]
        started = time.monotonic()
        result = RunResult(name=name, kind=kind)
        try:
            # As a seat: what the call answers, and its error, hold no value the stand-in served.
            result.data = self._served.scrub(self._run(call_id, kind, name, dict(data or {}), conversation, timeout))
        except CallError as exc:
            result.error = self._served.scrub({"name": exc.name, "message": exc.message, "details": exc.details,
                                               "traceback": exc.traceback})
        result.seconds = round(time.monotonic() - started, 3)
        with self._lock:
            result.upcalls = [u for u in self.upcalls if u.call in self._family(call_id)]
        return result

    def _family(self, call_id: str) -> set:
        """The call and every call it led to (its own commands and tools, run in the same process)."""
        family, grew = {call_id}, True
        while grew:
            grew = False
            for child, info in self._calls.items():
                if info.get("parent") in family and child not in family:
                    family.add(child)
                    grew = True
        return family

    def _run(self, call_id: str, kind: str, name: str, data: Dict[str, Any], conversation: str, timeout: float,
             *, parent: str = "", principal: str = "", project: str = "") -> Any:
        project = project or (self._project_of(parent) if parent else PROJECT)
        context = self._context(call_id, conversation, project)
        if principal:
            context["principal_id"] = principal
        with self._lock:
            self._calls[call_id] = {"conversation_id": conversation, "parent": parent, "name": name, "project": project}
        if self.launcher == "in-process":
            return self._run_in_process(call_id, kind, name, data, context)
        if self._session is None:
            raise LocalRuntimeError("the stand-in is not started")
        params = {"call": call_id, "kind": kind, "name": name, "data": _jsonable(data), "context": context,
                  "deadline_seconds": timeout, "replaying": False}
        try:
            reply = self._session.request("call", params, timeout=timeout)
        except TimeoutError:
            try:
                self._session.send(wire.notification("cancel", {"call": call_id, "reason": "deadline"}))
            except LocalRuntimeError:
                pass
            raise CallError(wire.E_TIMEOUT, f"{name} ran past {timeout:.0f}s")
        except LocalRuntimeError as exc:
            raise CallError(wire.E_PROCESS_GONE, str(exc))
        if "error" in reply:
            error = reply["error"]
            data_ = error.get("data") if isinstance(error.get("data"), dict) else {}
            raise CallError(wire.error_name(error), str(error.get("message") or ""), dict(data_.get("details") or {}),
                            str(data_.get("traceback") or ""))
        return (reply.get("result") or {}).get("data")

    def _run_in_process(self, call_id: str, kind: str, name: str, data: Dict[str, Any], context: Dict[str, Any]) -> Any:
        from motet_sdk.command import bound_context
        from motet_sdk.process.errors import error_from_exception
        from motet_sdk.process.remote_context import RemoteMotetContext

        remote = RemoteMotetContext(_InProcessSession(self), call_id, context)
        try:
            with bound_context(remote):
                if kind == "command":
                    spec = self._namespace.registered_commands().get(name)
                    if spec is None:
                        raise CallError(wire.E_NOT_FOUND, f"no command {name!r} in bundle {self.bundle_id!r}")
                    payload: Any = data
                    if spec.data_class is not None and hasattr(spec.data_class, "model_validate"):
                        payload = spec.data_class.model_validate(data)
                    value = spec.function(payload, remote) if spec.takes_context else spec.function(payload)
                elif kind == "handler":
                    from motet_sdk.process.host import _event_batch

                    handler = self._namespace.registered_handlers().get(name)
                    if handler is None:
                        raise CallError(wire.E_NOT_FOUND, f"no event handler {name!r} in bundle {self.bundle_id!r}")
                    value = handler.function(_event_batch(handler, data), remote)
                    value = value if hasattr(value, "__await__") else None
                else:
                    tool = self._namespace.registered_tools().get(name)
                    if tool is None:
                        raise CallError(wire.E_NOT_FOUND, f"no tool {name!r} in bundle {self.bundle_id!r}")
                    value = tool.function(tool.checked_params(data))
                if hasattr(value, "__await__"):
                    import asyncio

                    async def _await(v: Any) -> Any:
                        return await v

                    value = asyncio.run(_await(value))
        except CallError:
            raise
        except BaseException as exc:
            err_name, message, details, tb = error_from_exception(exc)
            raise CallError(err_name, message, details, tb)
        return _roundtrip(_jsonable(value))

    # --- serving the process ---

    def _violation(self, problem: str) -> None:
        with self._lock:
            self.violations.append(problem)
        self._log(f"interface violation: {problem}")

    def _record(self, method: str, call: str, outcome: str, started: float, detail: str = "") -> None:
        with self._lock:
            self.upcalls.append(Upcall(method, call, outcome, round(time.monotonic() - started, 4), detail))

    def _serve_request(self, message: Dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        request_id = message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "events.observe":
            started = time.monotonic()
            refused = policy.upcall_refusal(self.bundle_id, method, params, permissions=self.permissions)
            if refused:
                self._record(method, str(params.get("call") or ""), "refused", started, refused[1])
                if self._session is not None:
                    try:
                        self._session.send(wire.error_reply(
                            request_id, wire.E_PERMISSION, refused[1],
                            details={"bundle_id": self.bundle_id, "area": refused[0], "reason": refused[1]}))
                    except LocalRuntimeError:
                        pass
                return
            self._observe(request_id, params)
            return
        answer = self.serve_upcall(method, params)
        if self._session is None:
            return
        try:
            if "error" in answer:
                err = answer["error"]
                self._session.send(wire.error_reply(request_id, err["name"], err["message"], details=err.get("details"),
                                                    traceback=err.get("traceback"), code=err.get("code")))
            else:
                self._session.send(wire.result_reply(request_id, answer["result"]))
        except LocalRuntimeError:
            pass

    def serve_upcall(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """Answer one upcall: ``{"result": ...}`` or ``{"error": {name, message, details, code}}``; recorded."""
        started = time.monotonic()
        call = str(params.get("call") or "")
        entry = interface().methods.get(method)
        if entry is None or entry["direction"] not in (DIRECTION_TO_RUNTIME, "both") or entry["kind"] == KIND_NOTIFICATION:
            self._violation(f"the process sent {method!r}, which is not a bundle>runtime request")
            self._record(method, call, "invalid", started, "not an upcall")
            return {"error": {"name": wire.E_PROTOCOL, "message": f"upcall {method!r} is not served", "code": -32601}}
        problems = validate_params(method, params)
        if problems:
            for problem in problems:
                self._violation(f"{method} params: {problem}")
            self._record(method, call, "invalid", started, "; ".join(problems))
            return {"error": {"name": wire.E_PROTOCOL, "message": f"invalid params: {'; '.join(problems)}", "code": -32602}}
        conversation = str((self._calls.get(call) or {}).get("conversation_id") or "")
        refused = policy.upcall_refusal(self.bundle_id, method, params, permissions=self.permissions,
                                        conversation_id=conversation)
        if refused:
            area, reason = refused
            self._record(method, call, "refused", started, reason)
            return {"error": {"name": wire.E_PERMISSION, "message": reason,
                              "details": {"bundle_id": self.bundle_id, "area": area, "reason": reason}}}
        try:
            # As a seat: a value served to the process never rides an upcall.
            result = _jsonable(self._answer(method, self._served.scrub(params), call, conversation))
        except _Refused as exc:
            self._record(method, call, "refused", started, exc.reason)
            return {"error": {"name": wire.E_PERMISSION, "message": exc.reason,
                              "details": {"bundle_id": self.bundle_id, "area": exc.area, "reason": exc.reason}}}
        except _Failed as exc:
            self._record(method, call, "failed", started, exc.message)
            return {"error": {"name": exc.name, "message": exc.message, "details": exc.details}}
        except Exception as exc:
            self._record(method, call, "failed", started, f"{type(exc).__name__}: {exc}")
            details = exc.details() if isinstance(exc, BundleSecretMissing) else {
                "exception": type(exc).__name__, "message": str(exc)}
            return {"error": {"name": wire.E_HELPER, "message": f"{type(exc).__name__}: {exc}",
                              "details": details, "traceback": traceback.format_exc()}}
        for problem in validate_result(method, result):
            self._violation(f"the stand-in's {method} result: {problem}")
        self._record(method, call, "ok", started)
        return {"result": result}

    def _serve_notification(self, message: Dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        p = message.get("params") if isinstance(message.get("params"), dict) else {}
        entry = interface().methods.get(method)
        if entry is None or entry["kind"] != KIND_NOTIFICATION or entry["direction"] not in (DIRECTION_TO_RUNTIME, "both"):
            self._violation(f"the process sent notification {method!r}, which is not a bundle>runtime notification")
            return
        for problem in validate_params(method, p):
            self._violation(f"{method} params: {problem}")
        self.serve_notification(method, p)

    def serve_notification(self, method: str, p: Dict[str, Any]) -> None:
        p = self._served.scrub(p)  # as a seat: no notification carries a value the stand-in served
        call = str(p.get("call") or "")
        if method == "more.ack":
            return
        if method == "log":
            with self._lock:
                self.logs.append({"source": "bundle", **{k: v for k, v in p.items()}})
            return
        if method == "warning":
            with self._lock:
                self.warnings.append(str(p.get("message") or ""))
            return
        if method == "tool_output.send":
            # A tool's live output, held to the runtime's budget as a seat holds it.
            with self._lock:
                budget = self._tool_output_budgets.setdefault(call, ToolOutputBudget())
                if p.get("truncated"):
                    if not budget.truncated:
                        budget.truncated = True
                        self.tool_output.append({"truncated": True})
                else:
                    self.tool_output.extend(budget.take(str(p.get("stream") or "stdout"), str(p.get("text") or ""),
                                                        int(p.get("skipped") or 0)))
            return
        if method in ("stream.token", "stream.event", "stream.ensure"):
            # The rules a seat's runtime enforces (motet_sdk.streams): Motet's frame names and
            # another task's response stream are refused, the TTL is held to a minute through a day.
            event = {"stream.event": str(p.get("event_type") or ""), "stream.token": "token"}.get(method, "")
            refusal = stream_refusal(event, tenant_id=TENANT, task_id=f"local-task-{call}",
                                     stream_key=p.get("stream_key") or None)
            if refusal:
                self._record(method, call, "refused", time.monotonic(), refusal)
                return
            with self._lock:
                if method == "stream.token":
                    self.tokens.append(str(p.get("token") or ""))
                elif method == "stream.ensure":
                    self.stream_events.append({"method": method, **p,
                                               "ttl_seconds": bundle_stream_ttl(int(p.get("ttl_seconds") or 3600))})
                else:
                    self.stream_events.append({"method": method, **p})
            return
        if method == "events.unobserve":
            self._unobserve(str(p.get("subscription") or ""))
            return
        if method == "events.publish":
            started = time.monotonic()
            refused = policy.upcall_refusal(self.bundle_id, method, p, permissions=self.permissions)
            if refused:
                self._record(method, call, "refused", started, refused[1])
                return
            event = dict(p.get("event") or {})
            tenant_refused = event_tenant_refusal(event, TENANT)
            if tenant_refused:
                self._record(method, call, "refused", started, tenant_refused)
                return
            try:
                event["kind"] = namespaced_kind(self.namespace, event.get("kind"))
            except PermissionError as exc:
                self._record(method, call, "refused", started, str(exc))
                return
            event = stamp_provenance(event_for_tenant(event, TENANT), publisher=self.namespace, command_id=call,
                                     principal_id=PRINCIPAL, tenant_id=TENANT, project_id=self._project_of(call))
            with self._lock:
                self.published.append(event)
                observers = list(self._observers.items())
            self._record(method, call, "ok", started)
            for _sub, (stream, types, _) in observers:
                kind = str(event.get("kind") or "")
                if not types or kind in types:
                    stream("event", {"event": event})

    # --- events.observe (a streamed reply) ---

    def _observe(self, request_id: Any, p: Dict[str, Any]) -> None:
        started = time.monotonic()
        call = str(p.get("call") or "")
        subscription = uuid.uuid4().hex

        def part(_kind: str, payload: Dict[str, Any], final: bool = False) -> None:
            if self._session is None:
                return
            for problem in validate_result("events.observe", payload):
                self._violation(f"the stand-in's events.observe part: {problem}")
            try:
                self._session.send(wire.result_reply(request_id, payload, more=not final))
            except LocalRuntimeError:
                pass

        with self._lock:
            self._observers[subscription] = (part, set(p.get("event_types") or []), request_id)
        part("subscription", {"subscription": subscription})
        self._record("events.observe", call, "ok", started)

    def _unobserve(self, subscription: str) -> None:
        with self._lock:
            entry = self._observers.pop(subscription, None)
        if entry is not None:
            entry[0]("closed", {"closed": True, "dropped": 0}, True)

    # --- the fakes behind each upcall ---

    def _stub(self, name: str) -> Tuple[bool, Any]:
        if name in self.stubs:
            return True, copy.deepcopy(self.stubs[name])
        return False, None

    @staticmethod
    def _lookup_failed(message: str) -> _Failed:
        return _Failed(wire.E_HELPER, message, {"exception": "LookupError", "message": message})

    def _change_schedule(self, schedule_id: str, action: str) -> Dict[str, Any]:
        """A schedule change as a seat answers it (the platform's status rules), on the local list."""
        with self._lock:
            schedule = next((s for s in self.schedules if s["schedule_id"] == schedule_id), None)
            if schedule is None:
                raise self._lookup_failed(f"Schedule not found: {schedule_id}")
            status = schedule.get("status", "active")
            if action == "suspend" and status != "active" or action == "resume" and status != "paused":
                message = f"Cannot {action} schedule - current status is {status}"
                raise _Failed(wire.E_HELPER, message, {"exception": "ValueError", "message": message})
            if action == "delete":
                self.schedules.remove(schedule)
            else:
                schedule["status"] = {"suspend": "paused", "resume": "active", "cancel": "cancelled"}[action]
        return {"schedule_id": schedule_id, "action": action, "status": "success"}

    def _workflow_run(self, run_id: str) -> Dict[str, Any]:
        run = self.workflow_runs.get(run_id)
        if run is None:
            raise self._lookup_failed(f"workflow run {run_id!r} was not started by this caller")
        return run

    def _not_local(self, what: str, name: str) -> _Failed:
        return _Failed(wire.E_COMMAND_FAILED if what == "command" else wire.E_HELPER,
                       f"{what} {name!r} is not part of a local run of bundle {self.bundle_id!r}; a seat would run it. "
                       f"Answer it with --stub {name}=<file.json> (stubs={{{name!r}: ...}})",
                       {"error_type": "NotAvailableLocally", "message": f"{name} is not available locally",
                        "details": {}, "recoverable": False, "command_type": name, "command_id": ""}
                       if what == "command" else {"name": name})

    def _own(self, name: str) -> bool:
        return name.split(".", 1)[0] == self.namespace

    def _command(self, name: str, data: Any, parent: str, conversation: str) -> Any:
        """A child command: this bundle's runs in the process; a stub answers others; else what a seat cannot do here."""
        found, answer = self._stub(name)
        if found:
            return answer
        if self._own(name) and name in self.names("command"):
            child = uuid.uuid4().hex[:12]
            try:
                return self._run(child, "command", name, dict(data or {}), conversation, DEFAULT_TIMEOUT_S, parent=parent)
            except CallError as exc:
                raise _Failed(wire.E_COMMAND_FAILED, exc.message,
                              {"error_type": exc.name.rsplit(".", 1)[-1], "message": exc.message, "details": exc.details,
                               "recoverable": False, "command_type": name, "command_id": f"local-cmd-{child}"})
        raise self._not_local("command", name)

    def _metadata(self, name: str, started: float) -> Dict[str, Any]:
        return {"command_id": f"local-{uuid.uuid4().hex[:8]}", "command_type": name,
                "execution_time_ms": round((time.monotonic() - started) * 1000, 2), "worker_id": "local"}

    def _qualifier(self, scope: str, conversation: str, project: str = PROJECT) -> str:
        ns = self.namespace
        return {"namespace": ns, "project": f"{ns}:{project}", "user": f"{ns}:{PRINCIPAL}",
                "conversation": f"{ns}:{conversation}"}.get(scope, f"{ns}:{scope}")

    def _credential(self, section: str, name: str) -> Any:
        if not self._vault_noted:
            self._vault_noted = True
            self.notes.append("vault values came from .motet/vault.json on this machine, not a tenant's vault")
        return (self.vault.get(section) or {}).get(name)

    def _answer(self, method: str, p: Dict[str, Any], call: str, conversation: str) -> Any:
        started = time.monotonic()
        if method == "context.replaying":
            return {"replaying": False}
        if method.startswith("state."):
            scope = str(p.get("scope") or "project")
            if scope not in SCOPES:
                raise _Failed(wire.E_HELPER, f"ValueError: state scope is one of {', '.join(SCOPES)}")
            q = self._qualifier(scope, conversation, self._project_of(call))
            if method != "state.keys":
                state_key(p.get("key"))  # the seat's key and value rules, word for word
            if method == "state.get":
                return {"value": self.state.get(scope, q, p["key"])}
            if method == "state.set":
                state_payload(p.get("value"))
                return {"stored": self.state.set(scope, q, p["key"], p.get("value"), ttl=p.get("ttl_seconds"),
                                                 if_absent=bool(p.get("if_absent")))}
            if method == "state.delete":
                return {"deleted": self.state.delete(scope, q, p["key"])}
            return {"keys": self.state.keys(scope, q, str(p.get("prefix") or ""))}
        if method == "memory.store":
            fields = {k: p[k] for k in ("kind", "subject", "source", "entities", "confidence", "pinned",
                                        "safety_critical", "evidence_span", "scope") if p.get(k) is not None}
            return {"result": self.memory.store(p["text"], **fields).model_dump(mode="json")}
        if method == "memory.recall":
            facts = self.memory.recall(str(p.get("query") or ""), int(p.get("limit") or 10),
                                       include_superseded=bool(p.get("include_superseded")))
            return {"facts": [fact.model_dump(mode="json") for fact in facts]}
        if method == "memory.forget":
            return {"result": self.memory.forget(p.get("memory_ids"), description=p.get("description"),
                                                 subject=p.get("subject"),
                                                 scope=p.get("scope") or "person").model_dump(mode="json")}
        if method in ("tools.get", "tools.describe"):
            found = next((d for d in self.described.get("tools") or [] if d.get("name") == p["name"]), None)
            return {"tool": found}
        if method == "tools.list":
            return {"tools": list(self.described.get("tools") or [])}
        if method == "tools.execute":
            name = str(p["name"])
            found, answer = self._stub(name)
            if found:
                return {"result": answer if isinstance(answer, dict) else {"status": "success", "data": answer}}
            if self._own(name) and name in self.names("tool"):
                child = uuid.uuid4().hex[:12]
                limit = float(p["timeout"]) if p.get("timeout") else None
                try:
                    value = self._run(child, "tool", name, dict(p.get("params") or {}), conversation,
                                      limit or DEFAULT_TIMEOUT_S, parent=call)
                except CallError as exc:
                    if limit and exc.name == wire.E_TIMEOUT:
                        return {"result": {"status": "timeout", "error": exc.message}}
                    return {"result": {"status": "error", "error": exc.message}}
                return {"result": value if isinstance(value, dict) else {"status": "success", "data": value}}
            raise self._not_local("tool", name)
        if method == "agents.list":
            return {"agents": [{"agent_id": n} for n in self.stubs if n.startswith("agent:")]}
        if method == "agents.get":
            return {"agent": None}
        if method == "agents.turn":
            found, answer = self._stub(str(p["agent_id"]))
            if found:
                return {"result": answer}
            reply = stub_completion("stub", str(p["agent_id"]), list(p.get("messages") or []))
            return {"result": {"agent_id": p["agent_id"], "response": reply["content"], "content": reply["content"],
                               "stub": True}}
        if method == "models.list":
            return {"models": [{"provider": "stub", "name": "stub", "stub": True}]}
        if method == "models.get":
            return {"model": {"provider": p["provider"], "name": p["name"], "stub": self.models == MODELS_STUB}}
        if method in ("models.infer", "models.stream"):
            messages = list(p.get("messages") or [])
            if self.models == MODELS_KEY:
                result = _key_completion(str(p["provider"]), str(p["model_name"]), messages, dict(p.get("kwargs") or {}))
            else:
                result = stub_completion(str(p["provider"]), str(p["model_name"]), messages)
            if method == "models.stream":
                with self._lock:
                    self.tokens.extend(result["content"].split(" "))
            return {"result": result}
        if method == "workflows.list":
            return {"workflows": [n for n in self.stubs if n.startswith("workflow:")]}
        if method == "workflows.get":
            return {"workflow": None}
        if method == "workflows.run":
            found, answer = self._stub(str(p["workflow_id"]))
            if found:
                return {"result": answer}
            raise self._not_local("workflow", str(p["workflow_id"]))
        if method == "schedules.create":
            schedule = {"schedule_id": f"local-schedule-{len(self.schedules) + 1}", **{k: v for k, v in p.items() if k != "call"}}
            with self._lock:
                self.schedules.append(schedule)
            return {"result": {"schedule_id": schedule["schedule_id"]}}
        if method == "schedules.list":
            status = p.get("status")
            return {"schedules": [s for s in self.schedules if not status or s.get("status", "active") == status]}
        if method == "schedules.get":
            return {"schedule": next((s for s in self.schedules if s["schedule_id"] == p["schedule_id"]), None)}
        if method in _SCHEDULE_CHANGES:
            return {"result": self._change_schedule(str(p["schedule_id"]), _SCHEDULE_CHANGES[method])}
        if method == "workflows.start":
            found, answer = self._stub(str(p["workflow_id"]))
            if not found:
                raise self._not_local("workflow", str(p["workflow_id"]))
            run_id = f"local-run-{len(self.workflow_runs) + 1}"
            with self._lock:
                self.workflow_runs[run_id] = {"run_id": run_id, "workflow_id": p["workflow_id"],
                                              "status": "completed", "result": answer}
            return {"run_id": run_id}
        if method == "workflows.status":
            return {"status": copy.deepcopy(self._workflow_run(str(p["run_id"])))}
        if method == "workflows.cancel":
            run = self._workflow_run(str(p["run_id"]))
            with self._lock:
                if run["status"] not in ("completed", "failed"):
                    run["status"] = "cancelled"
            return {"result": {"run_id": run["run_id"], "cancelled": run["status"] == "cancelled"}}
        if method == "commands.list":
            names = self.names("command")
            bundle = p.get("bundle_id")
            return {"commands": [n for n in names if not bundle or bundle == self.bundle_id]}
        if method == "commands.get":
            found = next((d for d in self.described.get("commands") or [] if d.get("name") == p["command_type"]), None)
            return {"command": {"name": found["name"], "description": str(found.get("description") or ""),
                                "schema": dict(found.get("schema") or {}), "timeout_seconds": found.get("timeout_seconds"),
                                "bundle_id": self.bundle_id} if found else None}
        if method == "commands.run":
            data = self._command(str(p["command_type"]), p.get("data"), call, conversation)
            return {"result": data, "metadata": self._metadata(str(p["command_type"]), started)}
        if method.startswith("conversations."):
            return self._conversation(method, p, conversation)
        if method.startswith("vault."):
            return self._vault(method, p)
        if method == "lockbox.use":
            return self._lockbox_use(p)
        if method.startswith("artifacts."):
            return self._artifact(method, p, conversation)
        if method in ("compose.do", "compose.maybe"):
            name = str(p["command"])
            if method == "compose.do":
                return {"data": self._command(name, p.get("data"), call, conversation), "metadata": self._metadata(name, started)}
            try:
                return {"data": self._command(name, p.get("data"), call, conversation), "error": None,
                        "metadata": self._metadata(name, started)}
            except _Failed as exc:
                return {"data": None, "error": {"type": exc.details.get("error_type"), "message": exc.message,
                                                "details": exc.details}, "metadata": self._metadata(name, started)}
        if method == "compose.join":
            results: List[Any] = []
            failures = 0
            for child in p.get("commands") or []:
                try:
                    results.append(self._command(str(child["command"]), child.get("data"), call, conversation))
                except _Failed as exc:
                    failures += 1
                    if p.get("fail_fast"):
                        raise _Failed(wire.E_COMMAND_FAILED, exc.message, {**exc.details, "partial_results": results})
                    results.append({"_error": True, "message": exc.message, "command_type": child["command"]})
            if failures and failures == len(results):
                raise _Failed(wire.E_COMMAND_FAILED, "every joined command failed",
                              {"error_type": "GatherExecutionError", "message": "every joined command failed",
                               "details": {}, "recoverable": False, "command_type": "core.gather", "command_id": "",
                               "partial_results": results})
            return {"results": results, "metadata": self._metadata("core.gather", started)}
        if method == "compose.apply":
            name = str(p["command"])
            template = dict(p.get("command_template") or {})
            inputs = list(p.get("inputs") or [])
            outcomes, failed = [], 0
            for item in inputs:
                try:
                    outcomes.append(self._command(name, {**template, **dict(item or {})}, call, conversation))
                except _Failed:
                    failed += 1
            if inputs and failed == len(inputs):
                raise _Failed(wire.E_COMMAND_FAILED, f"every {name} failed",
                              {"error_type": "ApplyExecutionError", "message": f"every {name} failed", "details": {},
                               "recoverable": False, "command_type": name, "command_id": "",
                               "total_inputs": len(inputs), "successful": 0, "failed": failed})
            return {"results": outcomes, "metadata": self._metadata(name, started)}
        if method == "compose.dispatch":
            ids = []
            for child in p.get("commands") or []:
                child_id = f"local-dispatch-{uuid.uuid4().hex[:8]}"
                ids.append(child_id)
                threading.Thread(target=self._dispatched, args=(str(child["command"]), child.get("data"), call, conversation),
                                 daemon=True).start()
            return {"command_ids": ids}
        raise _Failed(wire.E_PROTOCOL, f"upcall {method!r} is not served")

    def _dispatched(self, name: str, data: Any, parent: str, conversation: str) -> None:
        try:
            self._command(name, data, parent, conversation)
        except _Failed as exc:
            with self._lock:
                self.warnings.append(f"dispatched {name} failed: {exc.message}")

    def _conversation(self, method: str, p: Dict[str, Any], conversation: str) -> Dict[str, Any]:
        conversations = MemoryConversations(self.conversations, conversation_id=conversation)
        if method == "conversations.search":
            found = conversations.search(str(p["query"]), limit=int(p.get("limit") or 5), since=p.get("since"),
                                         until=p.get("until"), include_current=bool(p.get("include_current")),
                                         include_older=bool(p.get("include_older")),
                                         conversation_id=p.get("conversation_id"))
            return {"result": found.model_dump(mode="json")}
        if method == "conversations.list":
            return {"conversations": conversations.list(int(p.get("limit") or 100), p.get("agent_id"),
                                                        p.get("surface_id"))}
        cid = str(p["conversation_id"])
        if method == "conversations.get":
            return {"conversation": conversations.get(cid, p.get("cursor"), int(p.get("page_size") or 50))}
        if method == "conversations.clear":
            return {"result": conversations.clear(cid)}
        if method == "conversations.register":
            return {"result": conversations.register(cid, p.get("title"), p.get("agent_id"), p.get("surface_id"))}
        return {"result": conversations.rename(cid, p.get("title"))}

    def _space_id(self, name: str, p: Dict[str, Any]) -> str:
        """The vault id a seat maps the bundle's own ``name`` to (``motet_sdk.bundle_credentials``)."""
        kwargs = p.get("kwargs") if isinstance(p.get("kwargs"), dict) else {}
        return bundle_credential_id(self.bundle_id, name, scope=str(kwargs.get("scope") or SCOPE_TENANT),
                                    principal_id=PRINCIPAL)

    def _vault(self, method: str, p: Dict[str, Any]) -> Dict[str, Any]:
        # A seat's motet.vault raises these errors (whatever the manifest named); its servicer answers
        # HelperError naming the builtin, as serve_upcall does for an exception raised here.
        op = method.split(".", 1)[1]
        name = str(p.get("credential_key") or p.get("service_name") or "")
        if method in ("vault.get_credential", "vault.store_credential", "vault.delete_credential"):
            # The bundle's own space: ``.motet/vault.json`` ``credentials`` holds it under the seat's ids.
            credential_id = self._space_id(name, p)
            stored = self.vault.setdefault("credentials", {})
            if method == "vault.store_credential":
                stored[credential_id] = dict(p.get("credential_data") or {})
                return {"stored": True}
            if method == "vault.delete_credential":
                return {"deleted": stored.pop(credential_id, None) is not None}
            value = self._credential("credentials", credential_id)
            if value is None and credential_id == bundle_credential_id(self.bundle_id, name) and \
                    name in required_secret_names(self.manifest):
                raise BundleSecretMissing(self.bundle_id, name)
            return {"credential": value}
        reason = vault_platform_refusal(op, name) or bundle_space_refusal(op, vault_credential_id(op, name))
        if reason:
            raise PermissionError(reason)
        if method == "vault.get_shared_credential":
            return {"credential": self._credential("credentials", name)}
        if method == "vault.get_api_key":
            return {"api_key": self._credential("api_keys", str(p["service_name"]))}
        return {"token": self._credential("bearer_tokens", str(p["service_name"]))}

    def _lockbox_use(self, p: Dict[str, Any]) -> Dict[str, Any]:
        """``lockbox.use`` as a seat answers it, from the local person's entries (the vault file's ``lockbox``)."""
        from motet_sdk.lockbox import ENTRY_STATES, STATE_CONNECTED, STATE_NEEDS_CONNECTION, STATE_NEEDS_SCOPES

        entry = str(p.get("entry") or "")
        hosts = bundle_hosts(self.bundle_dir)
        if hosts is None:
            # The platform's rule: code that could send a value anywhere is given none.
            raise PermissionError(
                f"bundle '{self.bundle_id}' does not declare the hosts its code reaches (network in config/exec.yaml), "
                "so it is given no Lockbox entry")
        held = self.lockbox.get(entry)
        needed = self.permissions.scopes_needed(entry)
        if isinstance(held, str):
            state = held if held in ENTRY_STATES and held != STATE_CONNECTED else STATE_NEEDS_CONNECTION
            missing = list(needed) if state == STATE_NEEDS_SCOPES else []
            return {"use": {"state": state, "value": None, "hosts": list(hosts), "missing_scopes": missing}}
        if not isinstance(held, dict) or not isinstance(held.get("value"), str) or not held["value"]:
            return {"use": {"state": STATE_NEEDS_CONNECTION, "value": None, "hosts": list(hosts)}}
        value = str(held["value"])
        granted = held.get("scopes")
        if isinstance(granted, (list, tuple)):
            # The author says what their own sign-in holds: held to the manifest's list as a seat holds a person's.
            missing = [scope for scope in needed if scope not in {str(g) for g in granted}]
            if missing:
                return {"use": {"state": STATE_NEEDS_SCOPES, "value": None, "hosts": list(hosts),
                                "reason": "scopes_missing", "missing_scopes": missing}}
        self._served.remember(value)
        return {"use": {"state": STATE_CONNECTED, "value": value, "kind": str(held.get("kind") or "token"),
                        "account": str(held.get("account") or ""), "expires_at": held.get("expires_at") or None,
                        "reason": "", "hosts": list(hosts)}}

    def _artifact(self, method: str, p: Dict[str, Any], conversation: str) -> Dict[str, Any]:
        if method == "artifacts.put":
            artifact_id = f"local-artifact-{len(self.artifacts) + 1}"
            self.artifacts[artifact_id] = {
                "payload": p.get("payload"),
                "metadata": {**dict(p.get("metadata") or {}), "artifact_id": artifact_id, "bundle_id": self.bundle_id,
                             "content_type": p.get("content_type") or "application/json", "kind": p.get("kind") or "unknown",
                             "conversation_id": conversation, "source_artifact_id": p.get("source_artifact_id")}}
            return {"artifact_id": artifact_id}
        record = self.artifacts.get(str(p.get("artifact_id") or ""))
        if method == "artifacts.get":
            return {"present": record is not None, "payload": record["payload"] if record else None}
        if method == "artifacts.get_range":
            payload = record["payload"] if record else b""
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            return {"payload": raw[int(p["start"]):int(p["end"])]}
        if method == "artifacts.get_metadata":
            return {"metadata": record["metadata"] if record else None}
        if method == "artifacts.update_metadata":
            if record is None:
                return {"metadata": None}
            record["metadata"].update(dict(p.get("metadata_patch") or {}))
            return {"metadata": record["metadata"]}
        if method == "artifacts.delete":
            return {"deleted": self.artifacts.pop(str(p["artifact_id"]), None) is not None}
        if method == "artifacts.find_derived":
            found = next((r["metadata"] for r in self.artifacts.values()
                          if r["metadata"].get("source_artifact_id") == p["source_artifact_id"]
                          and r["metadata"].get("kind") == p["kind"]), None)
            return {"metadata": found}
        rows = [r["metadata"] for r in self.artifacts.values()
                if (not p.get("kind") or r["metadata"].get("kind") == p["kind"])
                and (not p.get("conversation_id") or r["metadata"].get("conversation_id") == p["conversation_id"])]
        offset = int(p.get("offset") or 0)
        return {"artifacts": rows[offset: offset + int(p.get("limit") or 50)]}

    # --- the report ---

    def report(self) -> Dict[str, Any]:
        """Everything the run recorded, and what it does and does not prove."""
        return {
            "bundle_id": self.bundle_id,
            "launcher": self.launcher,
            "models": self.models,
            "ready": self.ready,
            "permissions": {"declared": self.permissions.to_dict(), "depends_on": list(self.permissions.depends_on),
                            "problems": list(self.permission_problems)},
            "upcalls": [u.__dict__ for u in self.upcalls],
            "refusals": [u.__dict__ for u in self.upcalls if u.outcome == "refused"],
            "violations": list(self.violations),
            "warnings": list(self.warnings),
            "logs": list(self.logs),
            "tokens": "".join(self.tokens) if self.tokens else "",
            "tool_output": list(self.tool_output),
            "published_events": list(self.published),
            "schedules": list(self.schedules),
            "notes": list(self.notes) + self._limits(),
            "state": copy.deepcopy(self.state.data),
        }

    def _limits(self) -> List[str]:
        notes = ["upcalls were answered by local fakes; a publish to a real stack is the last check"]
        if self.models == MODELS_STUB:
            notes.append("model calls were answered by a deterministic stub")
        if self.launcher == "plain":
            notes.append("plain launcher: the process ran on this interpreter without the seat's sandbox")
        if self.launcher == "in-process":
            notes.append("in-process: no image, no sandbox, no socket; the same fakes and policy")
        return notes


class _InProcessSession:
    """The session a ``RemoteMotetContext`` uses in-process: upcalls reach the stand-in's fakes, round-tripped as frames."""

    def __init__(self, runtime: LocalRuntime) -> None:
        self.runtime = runtime

    def upcall(self, call: str, method: str, params: Dict[str, Any]) -> Any:
        from motet_sdk.process.errors import exception_for_error

        payload = _roundtrip({"call": call, **params})
        answer = self.runtime.serve_upcall(method, payload)
        if "error" in answer:
            err = answer["error"]
            raise exception_for_error({"code": err.get("code") or wire.ERRORS.get(err["name"], wire.ERRORS[wire.E_PROTOCOL])[0],
                                       "message": err["message"],
                                       "data": {"name": err["name"], "details": err.get("details") or {},
                                                "traceback": err.get("traceback") or ""}}, method=method)
        return _roundtrip(answer["result"])

    def upcall_stream(self, call: str, method: str, params: Dict[str, Any], on_part: Callable[[Any, bool], None]) -> Any:
        """``events.observe``: the first part is the answer; later parts reach ``on_part(part, last)``."""
        payload = _roundtrip({"call": call, **params})
        for problem in validate_params(method, payload):
            self.runtime._violation(f"{method} params: {problem}")
        subscription = uuid.uuid4().hex

        def part(_kind: str, data: Dict[str, Any], final: bool = False) -> None:
            on_part(_roundtrip(data), final)

        with self.runtime._lock:
            self.runtime._observers[subscription] = (part, set(payload.get("event_types") or []), None)
        self.runtime._record(method, call, "ok", time.monotonic())
        return {"subscription": subscription}

    def notify(self, call: str, method: str, params: Dict[str, Any]) -> None:
        payload = _roundtrip({"call": call, **params} if call else dict(params))
        for problem in validate_params(method, payload):
            self.runtime._violation(f"{method} params: {problem}")
        self.runtime.serve_notification(method, payload)


def _roundtrip(value: Any) -> Any:
    """``value`` as it would arrive across the socket (bytes stay bytes, the rest is JSON)."""
    frame = wire.encode_frame({"v": value})
    json_len, blob_len = wire.HEADER.unpack(frame[:wire.HEADER.size])
    body = frame[wire.HEADER.size:wire.HEADER.size + json_len]
    return wire.decode_frame(body, frame[wire.HEADER.size + json_len:])["v"]


# --- the stand-in container's entry point ---


def serve_from_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Run one call against a process that attaches (``motet bundle run``'s container pair); the report."""
    runtime = LocalRuntime(
        config["bundle_dir"], bundle_id=config.get("bundle_id") or "", launcher="attach",
        socket_dir=config["socket_dir"], initial_state=config.get("state") or {}, fresh=bool(config.get("fresh")),
        vault=config.get("vault") or {}, models=config.get("models") or MODELS_STUB,
        allow_ci_models=bool(config.get("allow_ci_models")), stubs=config.get("stubs") or {},
        connect_timeout=float(config.get("connect_timeout") or 120.0),
        log=lambda line: print(line, file=sys.stderr, flush=True),
    )
    print("LOCAL_RUNTIME_LISTENING", file=sys.stderr, flush=True)
    try:
        runtime.start()
        run = runtime.call(config["name"], config.get("data") or {}, kind=config.get("kind") or "",
                           timeout=float(config.get("timeout") or DEFAULT_TIMEOUT_S))
        report = runtime.report()
        report["result"] = {"name": run.name, "kind": run.kind, "ok": run.ok, "data": run.data, "error": run.error,
                            "seconds": run.seconds}
        report["described"] = {"commands": runtime.described.get("commands") or [], "tools": runtime.described.get("tools") or []}
        return report
    finally:
        runtime.stop()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="motet_sdk.local_runtime", description="The local runtime stand-in.")
    sub = parser.add_subparsers(dest="mode", required=True)
    serve = sub.add_parser("serve", help="answer one call for a bundle process that attaches")
    serve.add_argument("--config", required=True, help="the run's JSON config")
    args = parser.parse_args(argv)
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    try:
        report = serve_from_config(config)
    except LocalRuntimeError as exc:
        print("LOCAL_RUNTIME_REPORT " + json.dumps({"error": str(exc)}, default=str), flush=True)
        return 2
    print("LOCAL_RUNTIME_REPORT " + json.dumps(_jsonable(report), default=str), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["CallError", "LocalRuntime", "LocalRuntimeError", "LocalState", "RunResult", "Upcall", "serve_from_config",
           "stub_completion"]
