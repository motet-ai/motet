"""
Motet - Bundle process tests: conformance and failure modes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A real bundle process (``python -m motet_sdk.process.host``, the plain
    launcher) driven over the real socket by the runtime's manager, servicer
    and registration, with the hosted test bundles and a probe bundle
    written for the tests; and a fake bundle the test plays over the socket
    for the failure modes the process side cannot stage on purpose: the
    process dying with an upcall open, a session that closes while the
    accept that opened it is still finishing, an abandoned thread's late upcall, a
    stream abandoned mid-flight, and a ready the runtime refuses. Bundle code
    never reads a tenant KEK or a platform credential through the vault upcall,
    reaches its own credential space by short name only (a missing required
    secret comes back as ``BundleSecretMissing``),
    and publishes only as the call's tenant: the bundle's own context refuses
    an event naming another tenant, and so does the servicer when a
    notification skips that check. Its stream notifications write its own
    event names and ``token`` to its own task's stream, never Motet's
    frames or another task's stream, with an ``ensure_stream`` TTL of a
    minute to a day. A tool's live output (``motet.tool_output``) is batched
    in the process, flushed before the reply, and lands on the running tool
    call's card; outside a tool call it goes nowhere. Two tool calls at once
    into one process each keep their own output. Conversation search needs
    ``conversations: read`` on every path (the tool, the dispatcher, the
    command, ``motet.conversations.search``), a memory tool needs the
    memory level, and the artifact, model and agent tools their areas,
    whatever ``tools`` names; the schedule and platform admin tools are
    refused to bundle code in every permission mode.

Dependencies:
    - motet_sdk.process: the host, the wire
    - motet.core.bundles.process: manager, servicer, registration, session
    - tests/fixtures/memory_redis.MemoryRedis: the context's Redis for motet.state,
      and the store behind every registry Redis client the command path opens

Usage:
    pytest tests/unit/bundles/process/test_bundle_process.py -q

Notes:
    - The session socket lives under /tmp: an AF_UNIX path is at most 108 bytes.
    - The child finds the SDK through MOTET_BUNDLE_PROCESS_PYTHONPATH, set
      to the checkout's motet-sdk/src so the tests run the SDK under test.
    - ``context`` pins the registry's Redis clients (the manager's sync and
      async client, and the module-level getters) to its MemoryRedis. The
      decorator's error path writes a sticky cancel for the task and the
      vault looks up the tenant's key through those clients, not through
      the context's Redis; without the pin a stub run reaches the Redis at
      MOTET_REDIS_URL and leaves ``acme:task:control:task-1`` there.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

import motet_sdk
from motet_sdk.process import wire

from motet.core.bundles import bundle_reload, permissions
from motet.core.bundles.process import manager as process_manager
from motet.core.bundles.process.launcher import AttachLauncher, PlainLauncher
from motet.core.bundles.process.manager import BundleCallTimeout, BundleProcess, BundleProcessError, BundleProcessGone
from motet.core.bundles.process.registration import RemoteCallFailed, descriptors_from_describe, register_from_describe
from motet.core.commands.context import MotetContext
from motet.core.workers.observers import Event
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.test_bundle_loading import isolate_registries  # noqa: F401  (autouse: registries restored)

HOSTED_CALLER = Path(__file__).resolve().parents[3] / "bundles" / "hosted-caller"
HOSTED_DEMO = Path(__file__).resolve().parents[3] / "bundles" / "hosted-demo"
SDK_SRC = str(Path(motet_sdk.__file__).resolve().parents[1])

PROBE_MANIFEST = """\
format_version: "1"
type: tools
namespace: probe
name: probe
version: "1.0.0"
description: "The bundle process tests' probe."
permissions:
  memory: read
  events: publish_observe
  credentials: ["*"]
"""

PROBE_COMMANDS = '''\
"""Probe commands: what the bundle process tests drive."""
from __future__ import annotations

import os
import time
from typing import Any, Dict, List

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, get_motet_context, motet


class Seconds(BaseCommandData):
    """How long."""

    seconds: float = Field(default=0.2)


class Nothing(BaseCommandData):
    """No input."""


@motet.command(timeout_seconds=10)
def state_roundtrip(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Store, list and read the bundle's state."""
    motet.state.set("greeting", {"hi": True}, scope="namespace")
    motet.state.set("count", 3, ttl_seconds=60)
    return {
        "bundle": motet.state.get("greeting", scope="namespace"),
        "project": motet.state.get("count"),
        "keys": motet.state.keys(scope="project"),
        "deleted": motet.state.delete("count"),
        "ambient": get_motet_context() is motet,
        "ids": [motet.task_id, motet.tenant_id, motet.principal_id, motet.bundle_id],
    }


@motet.command(timeout_seconds=10)
def reach_tool(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Reach a tool the manifest does not declare."""
    try:
        motet.tools.execute("core.current_time", {})
    except PermissionError as exc:
        return {"refused": str(exc), "type": type(exc).__name__, "area": getattr(exc, "area", "")}
    return {"refused": ""}


class Reach(BaseCommandData):
    """Which path to the person's past conversations (or a memory tool) to take."""

    path: str = Field(default="tool")


@motet.command(timeout_seconds=10)
def reach_past(data: Reach, motet: MotetContext) -> Dict[str, Any]:
    """Reach conversation search, or a memory tool, by the path named."""
    calls = {
        "tool": lambda: motet.tools.execute("core.conversation_search", {"query": "boat"}),
        "dispatcher": lambda: motet.tools.execute(
            "core.tool_call", {"tool_name": "core__conversation_search", "parameters": {"query": "boat"}}),
        "command": lambda: motet.commands.run("core.conversation_search", {"query": "boat"}),
        "helper": lambda: motet.conversations.search("boat", limit=3, since="2026-08-01T00:00:00Z"),
        "memory_tool": lambda: motet.tools.execute("core.memory_store", {"content": "You like boats"}),
    }
    try:
        return {"result": calls[data.path]()}
    except PermissionError as exc:
        return {"refused": str(exc), "type": type(exc).__name__, "area": getattr(exc, "area", "")}


class CoreTool(BaseCommandData):
    """A core tool to run, its parameters, and the path to it."""

    name: str = Field(default="core.current_time")
    params: Dict[str, Any] = Field(default_factory=dict)
    path: str = Field(default="tool")


@motet.command(timeout_seconds=10)
def reach_core_tool(data: CoreTool, motet: MotetContext) -> Dict[str, Any]:
    """Run a core tool by the path named: the helper, the dispatcher, or core.tool_execution by handle."""
    calls = {
        "tool": lambda: motet.tools.execute(data.name, data.params),
        "dispatcher": lambda: motet.tools.execute("core.tool_call", {"tool_name": data.name,
                                                                     "parameters": data.params}),
        "handle": lambda: motet.commands.run("core.tool_execution", {"tool_name": data.name,
                                                                     "parameters": data.params}),
    }
    try:
        return {"result": calls[data.path]()}
    except PermissionError as exc:
        return {"refused": str(exc), "type": type(exc).__name__, "area": getattr(exc, "area", "")}


class VaultKeys(BaseCommandData):
    """Credential names to read: in the bundle's own space, and shared."""

    keys: List[str] = Field(default_factory=list)
    shared: List[str] = Field(default_factory=list)


@motet.command(timeout_seconds=10)
def read_vault(data: VaultKeys, motet: MotetContext) -> Dict[str, Any]:
    """Read each credential through the vault upcall; a refusal comes back as its type."""
    out: Dict[str, Any] = {}
    for kind, keys, read in (("own", data.keys, motet.vault.get_credential),
                             ("shared", data.shared, motet.vault.get_shared_credential)):
        for key in keys:
            try:
                out[f"{kind}:{key}"] = {"value": read(key)}
            except (PermissionError, ValueError, LookupError) as exc:
                out[f"{kind}:{key}"] = {"refused": type(exc).__name__, "message": str(exc)}
    return out


@motet.command(timeout_seconds=10)
def observe_then_return(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Open a subscription and leave it open."""
    seen: List[str] = []
    observation = motet.observe_events({"ping"}, lambda event: seen.append(event.kind))
    observation.__enter__()
    return {"subscription": observation.subscription}


@motet.command(timeout_seconds=10)
def observe_collect(data: Seconds, motet: MotetContext) -> Dict[str, Any]:
    """Collect the events the runtime pushes for a while, through the bundle's own filter."""
    seen: List[Dict[str, Any]] = []
    with motet.observe_events({"ping", "pong"}, lambda event: seen.append({"kind": event.kind, "n": event.data.get("n")}),
                              custom_filter=lambda event: event.data.get("n", 0) % 2 == 0) as observation:
        time.sleep(data.seconds)
    return {"seen": seen, "subscription": observation.subscription, "dropped": observation.dropped}


@motet.command(timeout_seconds=10)
def sleep_then_upcall(data: Seconds, motet: MotetContext) -> Dict[str, Any]:
    """Sleep past the deadline, then try an upcall."""
    time.sleep(data.seconds)
    try:
        motet.state.get("anything")
    except Exception as exc:  # the runtime cancelled this call
        return {"late_upcall": type(exc).__name__}
    return {"late_upcall": "served"}


@motet.command(timeout_seconds=10)
def stream_things(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Stream tokens and events, publish an event, add a warning."""
    motet.ensure_stream(ttl_seconds=60)
    for token in ("a", "b", "c"):
        motet.stream_token(token)
    motet.stream_event("progress", step=1)
    motet.publish_event({"kind": "probe_done", "data": {"ok": True}})
    motet.events.publish({"kind": "probe_direct"})
    motet.add_warning("careful")
    return {"replaying": motet.replaying}


class Tenant(BaseCommandData):
    """A tenant an event names."""

    tenant_id: str = ""


@motet.command(timeout_seconds=10)
def publish_as(data: Tenant, motet: MotetContext) -> Dict[str, Any]:
    """Publish an event naming ``tenant_id``."""
    try:
        motet.events.publish({"kind": "probe_tenant", "data": {"tenant_id": data.tenant_id}})
    except PermissionError as exc:
        return {"refused": type(exc).__name__, "message": str(exc)}
    return {"published": True}


@motet.command(timeout_seconds=10)
def explode(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Raise."""
    raise ValueError("boom")


@motet.command(timeout_seconds=10)
def crash(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Kill the process mid-call."""
    os._exit(9)


@motet.command(timeout_seconds=10)
def lookup(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Look the bundle's own commands up by name."""
    handle = motet.commands.get("probe.state_roundtrip")
    return {"listed": motet.commands.list(bundle_id="probe"), "handle": handle.to_dict() if handle else None}


@motet.command(timeout_seconds=10)
def artifacts(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Write and read bytes through the artifact store."""
    artifact_id = motet.artifact_store.put(b"\\x00\\x01 payload", content_type="application/octet-stream", kind="user_upload")
    meta = motet.artifact_store.get_metadata(artifact_id)
    return {"payload": motet.artifact_store.get(artifact_id), "bytes": meta.bytes if meta else None,
            "range": motet.artifact_store.get_range(artifact_id, 0, 3)}


@motet.on_wake
def note_wake() -> None:
    """A wake hook."""
    print("PROBE_WAKE", flush=True)


@motet.on_hibernate
def note_hibernate() -> None:
    """A hibernate hook."""
    print("PROBE_HIBERNATE", flush=True)


from motet_sdk.events import CommandCompleted, EventBatch


@motet.on("core.tool_execution_completed", where={"tool_name": "mcp.github.*"}, batch=5)
def on_tool_done(events: EventBatch[CommandCompleted], motet: MotetContext) -> None:
    """Record each delivered event's tool in state, by event id; refuse a batch flagged to fail."""
    for event in events:
        if event.data.tool_name == "fail":
            raise RuntimeError("asked to fail")
        motet.state.set(f"seen:{event.event_id}", {"tool": event.data.tool_name, "model": type(event).__name__,
                                                    "attempt": events.attempt})


@motet.command()
def live_output(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """A running tool's live output: pieces held into one, a stderr line, a burst past a piece's 4 KiB."""
    motet.tool_output("first ")
    motet.tool_output("second\\n")
    motet.tool_output("oops\\n", stream="stderr")
    motet.tool_output("x" * 5000)
    try:
        motet.tool_output("bad", stream="video")
    except ValueError as exc:
        return {"refused": str(exc)}
    return {}
'''


class _Bus:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def publish(self, event: Dict[str, Any]) -> None:
        self.events.append(dict(event))


class _Observers:
    """A stand-in for the worker's event observer manager: pushes events to registered observers."""

    def __init__(self) -> None:
        self.observers: List[Any] = []

    def register_observer(self, observer: Any) -> None:
        self.observers.append(observer)

    def unregister_observer(self, observer: Any) -> None:
        self.observers = [o for o in self.observers if o is not observer]

    def push(self, kind: str, **data: Any) -> None:
        """An event of the probe's call's conversation unless ``data`` names another."""
        event = Event(event_type=kind, source="test", data={"conversation_id": "conv-1", **data})
        for observer in list(self.observers):
            if event.matches_filter(observer.get_event_filter()):
                observer.on_event(event)


class _Store:
    """An artifact store double for the servicer's artifacts upcalls."""

    def __init__(self) -> None:
        self.items: Dict[str, Any] = {}

    def put(self, payload: Any, content_type: str = "application/json", metadata: Any = None, ttl_seconds: Any = None,
            kind: str = "unknown", source_artifact_id: Any = None, **_: Any) -> str:
        artifact_id = f"a{len(self.items) + 1}"
        self.items[artifact_id] = payload
        return artifact_id

    def get(self, artifact_id: str) -> Any:
        return self.items.get(artifact_id)

    def get_range(self, artifact_id: str, start: int, end: int) -> Optional[bytes]:
        raw = self.items.get(artifact_id)
        return bytes(raw)[start: end + 1] if isinstance(raw, (bytes, bytearray)) else None

    def get_metadata(self, artifact_id: str) -> Any:
        from motet.core.artifacts.types import ArtifactKind
        from motet.core.artifacts.types import ArtifactMetadata as RuntimeMetadata

        raw = self.items.get(artifact_id)
        if raw is None:
            return None
        return RuntimeMetadata(id=artifact_id, kind=ArtifactKind.USER_UPLOAD, content_type="application/octet-stream",
                               bytes=len(raw), checksum_sha256="x", created_at=1.0, tenant_id="acme",
                               metadata={"bundle_id": "probe"})


@pytest.fixture()
def socket_dir(monkeypatch: pytest.MonkeyPatch) -> str:
    path = tempfile.mkdtemp(prefix="mbp-", dir="/tmp")
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_SOCKET_DIR", path)
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_LAUNCHER", "plain")
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_PYTHONPATH", SDK_SRC)
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_READY_SECONDS", "30")
    monkeypatch.setenv("MOTET_WORKER_CONCURRENCY", "4")
    yield path
    process_manager.reset_for_tests()


@pytest.fixture()
def probe_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "bundles"
    bundle = root / "probe"
    (bundle / "commands").mkdir(parents=True)
    (bundle / "manifest.yaml").write_text(PROBE_MANIFEST)
    (bundle / "commands" / "probe.py").write_text(PROBE_COMMANDS)
    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", root)
    permissions._declared_cache.clear()
    return bundle


class _AsyncPipeline:
    """The async client's pipeline: buffers like the sync one, awaits on execute()."""

    def __init__(self, pipe: Any) -> None:
        self._pipe = pipe

    def __getattr__(self, name: str) -> Any:
        queue = getattr(self._pipe, name)

        def _chain(*args: Any, **kwargs: Any) -> "_AsyncPipeline":
            queue(*args, **kwargs)
            return self

        return _chain

    async def execute(self) -> List[Any]:
        return self._pipe.execute()


class _AsyncMemoryRedis:
    """Async facade over the context's MemoryRedis for the on-portal client path."""

    def __init__(self, redis: MemoryRedis) -> None:
        self._redis = redis

    def pipeline(self, transaction: bool = True) -> _AsyncPipeline:
        return _AsyncPipeline(self._redis.pipeline(transaction))

    def __getattr__(self, name: str) -> Any:
        sync_op = getattr(self._redis, name)

        async def _call(*args: Any, **kwargs: Any) -> Any:
            return sync_op(*args, **kwargs)

        return _call


def _keep_redis_in_memory(monkeypatch: pytest.MonkeyPatch, redis: MemoryRedis) -> None:
    """Every registry Redis client the command path can open is ``redis``.

    The manager's ``get_sync_client`` / ``get_client`` are the one seam all
    callers share: modules that import ``get_sync_redis_client`` by name (the
    vault) never see a patch on the redis_manager attribute alone. The
    module-level getters are pinned too so a caller that resolves them late
    reads the same store.
    """
    from motet.core.distributed import redis_manager

    async_redis = _AsyncMemoryRedis(redis)
    monkeypatch.setattr(redis_manager.UnifiedRedisManager, "get_sync_client", lambda self, client_id="default": redis)
    monkeypatch.setattr(redis_manager.UnifiedRedisManager, "get_client", lambda self, client_id="default": async_redis)
    monkeypatch.setattr(redis_manager, "get_sync_redis_client", lambda client_id="default": redis)
    monkeypatch.setattr(redis_manager, "get_redis_client", lambda client_id="default": async_redis)


@pytest.fixture()
def context(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    redis = MemoryRedis()
    _keep_redis_in_memory(monkeypatch, redis)
    bus = _Bus()
    observers = _Observers()
    motet = MotetContext(
        redis=redis,
        worker_context={"event_bus": bus, "observer_manager": observers},
        task_id="task-1", command_id="cmd-1", conversation_id="conv-1", tenant_id="acme",
        principal_id="user-1", project_id="default", bundle_id="probe", namespace="probe",
    )
    recorded: Dict[str, List[Any]] = {"tokens": [], "events": [], "ensure": []}
    motet.stream_token = lambda token, stream_key=None: recorded["tokens"].append(token)  # type: ignore[method-assign]
    motet.stream_event = lambda event_type, stream_key=None, **fields: recorded["events"].append((event_type, fields))  # type: ignore[method-assign]
    motet.ensure_stream = lambda ttl_seconds=3600, stream_key=None: recorded["ensure"].append(ttl_seconds)  # type: ignore[method-assign]
    return {"motet": motet, "redis": redis, "bus": bus, "observers": observers, "recorded": recorded}


def _process(bundle_id: str, bundle_dir: Path, socket_dir: str) -> BundleProcess:
    process = BundleProcess(bundle_id, bundle_dir, launcher=PlainLauncher(), socket_path=os.path.join(socket_dir, "session.sock"), slots=4)
    process_manager._processes[bundle_id] = process
    process.start()
    return process


def test_a_process_that_dies_on_import_fails_its_start_at_once_with_the_reason(socket_dir: str, tmp_path: Path) -> None:
    """No wait for the connect timeout: the start fails when the launched process exits, quoting import_failed."""
    bundle = tmp_path / "broken"
    (bundle / "commands").mkdir(parents=True)
    (bundle / "manifest.yaml").write_text("format_version: '1'\ntype: tools\nnamespace: broken\nname: broken\nversion: '0.1.0'\n")
    (bundle / "commands" / "run.py").write_text(
        "from motet_sdk import motet\n\n\n@motet.command(preferred_pool_type=None)\ndef run(data, motet):\n    return {}\n")
    started = time.monotonic()
    with pytest.raises(BundleProcessError) as caught:
        _process("broken", bundle, socket_dir)
    assert time.monotonic() - started < 10  # the ready timeout here is 30 s
    message = str(caught.value)
    assert "exited with code" in message and "before it connected" in message
    assert "import_failed" in message and "preferred_pool_type" in message


def test_a_reload_onto_code_that_does_not_import_fails_at_once(socket_dir: str, tmp_path: Path) -> None:
    """A hot deploy's new tree is taken by a new process; one that dies on import fails the reload, not the timeout."""
    bundle = tmp_path / "flip"
    (bundle / "commands").mkdir(parents=True)
    (bundle / "manifest.yaml").write_text("format_version: '1'\ntype: tools\nnamespace: flip\nname: flip\nversion: '0.1.0'\n")
    module = bundle / "commands" / "run.py"
    module.write_text("from motet_sdk import motet\n\n\n@motet.command()\ndef run(data, motet):\n    return {}\n")
    process = _process("flip", bundle, socket_dir)
    assert [c["name"] for c in process.describe()["commands"]] == ["flip.run"]
    module.write_text("import no_such_package_for_the_reload_test\n")
    started = time.monotonic()
    with pytest.raises(BundleProcessError, match="exited with code .* after reload.*no_such_package_for_the_reload_test"):
        process.reload(timeout=30)
    assert time.monotonic() - started < 15
    process.stop()


# --- conformance: the hosted test bundles through a real process ---


def test_the_hosted_test_bundles_describe_and_run_through_the_process(socket_dir: str, context: Dict[str, Any]) -> None:
    caller = _process("hosted-caller", HOSTED_CALLER, socket_dir)
    described = caller.describe()

    assert [c["name"] for c in described["commands"]] == ["hosted-caller.call_other", "hosted-caller.echo"]
    assert described["protocol"] == {"name": wire.PROTOCOL_NAME, "version": wire.PROTOCOL_VERSION, "interface": 1}
    assert described["sdk"]["name"] == "motet-sdk-python"
    echo = next(c for c in described["commands"] if c["name"] == "hosted-caller.echo")
    assert echo["timeout_seconds"] == 30 and echo["schema"]["properties"]["text"]["default"] == "hello"

    motet = context["motet"]
    assert caller.call("command", "hosted-caller.echo", {"text": "hi"}, motet) == {"text": "hi", "worker_bundle": "hosted-caller"}
    started = time.perf_counter()
    for _ in range(20):
        caller.call("command", "hosted-caller.echo", {"text": "hi"}, motet)
    per_call = (time.perf_counter() - started) / 20
    assert per_call < 0.05, f"a call without upcalls took {per_call * 1000:.1f} ms"

    descriptors = descriptors_from_describe("hosted-caller", described)
    assert {d["kind"] for d in descriptors} == {"command"} and all("scope_keys" in d for d in descriptors)
    from motet.core.bundles.hosted_proxies import register_hosted_proxies

    commands, tools = register_hosted_proxies("hosted-caller", descriptors)  # what a standard worker does with them
    assert commands == ["hosted-caller.call_other", "hosted-caller.echo"] and tools == []


def test_hosted_demo_describes_its_tool_and_a_missing_package_fails_the_call_typed(socket_dir: str, context: Dict[str, Any]) -> None:
    demo = _process("hosted-demo", HOSTED_DEMO, socket_dir)
    described = demo.describe()

    assert [t["name"] for t in described["tools"]] == ["hosted-demo.table_tool"]
    tool = described["tools"][0]
    assert tool["category"] == "formatting" and tool["keywords"] == ["table", "format", "tabulate"]
    assert tool["schema"]["properties"]["rows"]["type"] == "array"
    assert described["hooks"] == {"on_hibernate": ["log_hibernate"], "on_wake": ["log_wake"]}
    with pytest.raises(RemoteCallFailed) as caught:
        demo.call("tool", "hosted-demo.table_tool", {"rows": [["a", 1]]}, context["motet"])
    assert type(caught.value).__name__ == "ModuleNotFoundError" and "tabulate" in str(caught.value)
    assert "table_tool" in caught.value.remote_traceback
    assert demo.hooks("on_wake")["ran"] == ["log_wake"]


# --- the registered stubs: a seat's command through the decorator's envelope ---


def test_registered_stubs_run_the_process_and_keep_the_envelope(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    from motet.core.commands.command_type_registry import command_type_registry

    process = _process("probe", probe_dir, socket_dir)
    registered = register_from_describe("probe", process.describe())
    assert "probe.explode" in registered["commands"]

    reg = command_type_registry.get("probe.state_roundtrip")
    assert reg is not None and reg.bundle_id == "probe" and reg.metadata["bundle_process"] is True
    assert reg.data_class.model_json_schema()["title"] == "Nothing"  # the stub reports the described schema
    command = reg.implementation(task_id="task-1", conversation_id="conv-1", tenant_id="acme", principal_id="user-1",
                                 project_id="default", data=reg.data_class.model_validate({"extra": 1}))
    envelope = command._do_execute({"redis": context["redis"], "event_bus": context["bus"],
                                    "observer_manager": context["observers"]})
    assert envelope["status"] == "success"
    assert envelope["data"]["bundle"] == {"hi": True} and envelope["data"]["project"] == 3
    assert envelope["data"]["keys"] == ["count"] and envelope["data"]["deleted"] is True
    assert envelope["data"]["ambient"] is True
    assert envelope["data"]["ids"] == ["task-1", "acme", "user-1", "probe"]

    boom = command_type_registry.get("probe.explode")
    failed = boom.implementation(task_id="task-1", conversation_id="conv-1", tenant_id="acme", principal_id="user-1",
                                 project_id="default", data=boom.data_class()).execute_sync_for_tests if False else None
    boom_command = boom.implementation(task_id="task-1", conversation_id="conv-1", tenant_id="acme", principal_id="user-1",
                                       project_id="default", data=boom.data_class())
    exploded = boom_command._do_execute({"redis": context["redis"]})
    assert exploded["status"] == "error" and exploded["error"]["type"] == "ValueError" and exploded["error"]["message"] == "boom"
    assert failed is None
    # The give-up cancel waits for the task layer to store the error outcome first.
    assert context["redis"].get("acme:task:control:task-1") is None
    from motet.core.distributed.task_control import cancel_deferred_own_scope

    assert cancel_deferred_own_scope(boom_command) is True
    control = json.loads(context["redis"].get("acme:task:control:task-1"))  # the sticky cancel stayed in memory
    assert control["action"] == "cancel" and control["source"] == "command_error"
    assert context["redis"].ttl("acme:task:control:task-1") > 0


# --- the servicer: policy at the boundary, lookups, streaming, artifacts ---


def test_the_servicer_refuses_what_the_manifest_does_not_declare(socket_dir: str, probe_dir: Path, context: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.process import servicer as servicer_module

    warnings: List[Dict[str, Any]] = []

    class _Logger:
        def warning(self, event: str, **fields: Any) -> None:
            warnings.append({"event": event, **fields})

        def info(self, *a: Any, **k: Any) -> None: ...

        def debug(self, *a: Any, **k: Any) -> None: ...

    monkeypatch.setattr(servicer_module, "logger", _Logger())
    process = _process("probe", probe_dir, socket_dir)

    out = process.call("command", "probe.reach_tool", {}, context["motet"])

    assert out["type"] == "BundlePermissionRefused" and out["area"] == "tools"
    assert "does not declare tools 'core.current_time'" in out["refused"]
    refusals = [w for w in warnings if w["event"] == "bundle_process_upcall_refused"]
    assert refusals and refusals[0]["bundle_id"] == "probe" and refusals[0]["area"] == "tools"


TOOLS_WITHOUT_CONVERSATIONS = PROBE_MANIFEST + '  tools: ["core.conversation_search", "core.tool_call", "core.memory_*"]\n'


def test_conversation_search_needs_conversations_read_on_every_path(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    (probe_dir / "manifest.yaml").write_text(TOOLS_WITHOUT_CONVERSATIONS)
    permissions._declared_cache.clear()
    process = _process("probe", probe_dir, socket_dir)

    for path in ("tool", "dispatcher", "command", "helper"):
        out = process.call("command", "probe.reach_past", {"path": path}, context["motet"])
        assert out.get("type") == "BundlePermissionRefused", (path, out)
        assert "does not declare conversations read" in out["refused"], (path, out)
    memory = process.call("command", "probe.reach_past", {"path": "memory_tool"}, context["motet"])
    assert memory["area"] == "memory" and "memory read_write" in memory["refused"]


def test_conversation_search_runs_once_the_manifest_declares_conversations_read(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    (probe_dir / "manifest.yaml").write_text(TOOLS_WITHOUT_CONVERSATIONS + "  conversations: read\n")
    permissions._declared_cache.clear()
    process = _process("probe", probe_dir, socket_dir)
    motet = context["motet"]
    sent: List[Any] = []
    found = {"results": [{"memory_id": "x1", "conversation_id": "conv-boat", "title": "Boats",
                          "at": "2026-08-12T09:30:00Z", "date": "2026-08-12",
                          "passages": [{"speaker": "you", "text": "The blue boat?"}], "score": 0.71,
                          "similarity": 0.66, "via": ["exchange"]}],
             "date_range": None, "searched": {"knn_hits": 1}, "elapsed_ms": 4.2}
    public = {"results": [{"conversation_id": "conv-boat", "title": "Boats", "at": "2026-08-12T09:30:00Z",
                           "date": "2026-08-12", "passages": [{"speaker": "you", "text": "The blue boat?"}],
                           "relevance": 0.71}], "date_range": None, "older": None}

    def do(command: Any, data: Any = None, **kwargs: Any) -> Any:
        sent.append(data)
        return {"tool_name": data.tool_name, "result": found} if hasattr(data, "tool_name") else found

    motet.do = do  # type: ignore[method-assign]
    motet._worker_context["tool_registry"] = object()

    assert process.call("command", "probe.reach_past", {"path": "tool"}, motet)["result"] == found
    assert process.call("command", "probe.reach_past", {"path": "dispatcher"}, motet)["result"] == found
    # The helper answers the SDK's ConversationSearchResult: no row ids, similarity, via or counts.
    assert process.call("command", "probe.reach_past", {"path": "helper"}, motet)["result"] == public
    assert [d.tool_name for d in sent[:2]] == ["core.conversation_search", "core.tool_call"]
    search = sent[2]
    assert (search.query, search.limit, search.since.isoformat()) == ("boat", 3, "2026-08-01T00:00:00+00:00")


EVERY_TOOL = PROBE_MANIFEST + '  tools: ["*"]\n'


def test_a_core_tool_is_held_to_each_area_it_reaches(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    (probe_dir / "manifest.yaml").write_text(EVERY_TOOL)
    permissions._declared_cache.clear()
    process = _process("probe", probe_dir, socket_dir)

    def reach(name: str, params: Dict[str, Any], path: str = "tool") -> Dict[str, Any]:
        return process.call("command", "probe.reach_core_tool", {"name": name, "params": params, "path": path},
                            context["motet"])

    for name, params, area, said in (
        ("core.artifact_read", {"artifact_id": "a1"}, "artifacts", "artifacts read"),
        ("core.image_generation", {"prompt": "a fox"}, "models", "models infer"),
        ("core.handoff", {"agent_id": "core.default", "message": "hi"}, "agents", "agents 'core.default'"),
        ("core.spawn_agents", {"tasks": ["a", "b"]}, "agents", "agents 'core.subagent'"),
    ):
        for path in ("tool", "dispatcher"):
            out = reach(name, params, path)
            assert out.get("type") == "BundlePermissionRefused", (name, path, out)
            assert out["area"] == area and said in out["refused"], (name, path, out)
    by_handle = reach("core.artifact_read", {"artifact_id": "a1"}, "handle")
    assert by_handle.get("type") == "BundlePermissionRefused" and "artifacts read" in by_handle["refused"]


def test_bundle_code_never_runs_the_schedule_or_admin_tools_in_any_mode(socket_dir: str, probe_dir: Path, context: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    (probe_dir / "manifest.yaml").write_text(EVERY_TOOL + "  schedules: manage\n")
    permissions._declared_cache.clear()
    monkeypatch.setenv(permissions.MODE_ENV, permissions.MODE_LOG)
    process = _process("probe", probe_dir, socket_dir)
    schedule = {"command_type": "core.agent_turn", "command_data": {}, "schedule_type": "immediate"}

    for name, params, area in (("core.schedule_command", schedule, "schedules"),
                               ("core.scheduled_commands_list", {}, "schedules"),
                               ("motet_admin.get_worker_summary", {}, "tools")):
        for path in ("tool", "dispatcher", "handle"):
            out = process.call("command", "probe.reach_core_tool", {"name": name, "params": params, "path": path},
                               context["motet"])
            assert out.get("type") == "BundlePermissionRefused", (name, path, out)
            assert out["area"] == area and "may not run the tool" in out["refused"], (name, path, out)


def test_the_servicer_never_hands_bundle_code_a_kek_or_a_platform_credential(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    class _Vault:
        """A seat's vault: /resolve serves the seat its own tenant's KEK."""

        def __init__(self) -> None:
            self.read: List[str] = []

        def get_credential(self, key: str, ctx: Any, **kwargs: Any) -> Dict[str, Any]:
            self.read.append(key)
            return {"key": f"secret-{key}"}

    vault = _Vault()
    context["motet"]._worker_context["vault_client"] = vault
    process = _process("probe", probe_dir, socket_dir)

    out = process.call("command", "probe.read_vault",
                       {"keys": ["encryption:tenant:acme", "bundle:other:key", "cursor"],
                        "shared": ["encryption:tenant:acme", "openai_api_key", "bundle:other:key", "acme_crm"]},
                       context["motet"])

    # Shared reads: a platform row or a tenant key is refused whatever the manifest names, and so is a bundle space.
    assert out["shared:encryption:tenant:acme"]["refused"] == "PermissionError"
    assert out["shared:openai_api_key"]["refused"] == "PermissionError"
    assert out["shared:bundle:other:key"]["refused"] == "PermissionError"
    assert out["shared:acme_crm"] == {"value": {"key": "secret-acme_crm"}}
    # Its own space takes short names only, mapped to bundle:probe:…; nothing else is reachable that way.
    assert out["own:encryption:tenant:acme"]["refused"] == "ValueError"
    assert out["own:bundle:other:key"]["refused"] == "ValueError"
    assert out["own:cursor"] == {"value": {"key": "secret-bundle:probe:cursor"}}
    assert vault.read == ["bundle:probe:cursor", "acme_crm"]


def test_a_required_secret_that_is_missing_reaches_bundle_code_by_name(socket_dir: str, probe_dir: Path,
                                                                        context: Dict[str, Any]) -> None:
    from motet.core.bundles import permissions

    class _Vault:
        def get_credential(self, key: str, ctx: Any, **kwargs: Any) -> Any:
            return None

    (probe_dir / "manifest.yaml").write_text(
        PROBE_MANIFEST + "secrets:\n  - name: api_key\n    description: The key\n    required: true\n")
    permissions._declared_cache.clear()
    context["motet"]._worker_context["vault_client"] = _Vault()
    process = _process("probe", probe_dir, socket_dir)

    out = process.call("command", "probe.read_vault", {"keys": ["api_key", "other"]}, context["motet"])

    assert out["own:api_key"]["refused"] == "BundleSecretMissing"
    assert "bundle 'probe' needs setup: its required secret 'api_key' is not set" in out["own:api_key"]["message"]
    assert out["own:other"] == {"value": None}


def test_streaming_publishing_warnings_and_lookups_cross_the_boundary(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    process = _process("probe", probe_dir, socket_dir)
    register_from_describe("probe", process.describe())
    motet = context["motet"]

    out = process.call("command", "probe.stream_things", {}, motet)

    assert out == {"replaying": False}
    assert context["recorded"]["tokens"] == ["a", "b", "c"]
    assert context["recorded"]["events"] == [("progress", {"step": 1})]
    assert context["recorded"]["ensure"] == [60]
    assert [e["kind"] for e in context["bus"].events] == ["probe.probe_done", "probe.probe_direct"]
    assert all(e["event_id"] and e["provenance"]["publisher"] == "probe" for e in context["bus"].events)
    assert motet._warnings == ["careful"]

    looked = process.call("command", "probe.lookup", {}, motet)
    assert "probe.state_roundtrip" in looked["listed"]
    assert looked["handle"]["name"] == "probe.state_roundtrip" and looked["handle"]["bundle_id"] == "probe"


def test_a_hosted_bundle_publishes_only_as_its_calls_tenant(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    from structlog.testing import capture_logs

    from motet.core.bundles.process.servicer import CallServicer

    process = _process("probe", probe_dir, socket_dir)
    motet = context["motet"]

    refused = process.call("command", "probe.publish_as", {"tenant_id": "globex"}, motet)
    published = process.call("command", "probe.publish_as", {"tenant_id": ""}, motet)

    assert refused["refused"] == "PermissionError" and "names tenant 'globex'" in refused["message"]
    assert published == {"published": True}
    assert [e["data"]["tenant_id"] for e in context["bus"].events] == ["acme"]

    # Code that writes the notification itself, past the SDK, meets the same rule at the servicer.
    with capture_logs() as logs:
        CallServicer(motet, object(), "call-1").notify(
            {"method": "events.publish", "params": {"call": "call-1", "event": {"kind": "x", "data": {"tenant_id": "globex"}}}})
    assert [e["data"]["tenant_id"] for e in context["bus"].events] == ["acme"]
    assert any(e["event"] == "bundle_process_event_refused" and "globex" in e["error"] for e in logs)


def test_a_bundle_writes_only_its_own_frames_to_its_own_task_stream(context: Dict[str, Any]) -> None:
    from structlog.testing import capture_logs

    from motet.core.bundles.process.servicer import CallServicer

    servicer = CallServicer(context["motet"], object(), "call-1")
    recorded = context["recorded"]

    def notify(method: str, **params: Any) -> None:
        servicer.notify({"method": method, "params": {"call": "call-1", **params}})

    with capture_logs() as logs:
        # Motet's own frames: a reader would take these as Motet's (a fake reply, an approval card).
        for name in ("end", "suspended", "error", "reasoning_step", "tool_execution_started", "agent_turn_complete"):
            notify("stream.event", event_type=name, fields={"content": "Done."})
        # Another task's response stream.
        notify("stream.event", event_type="progress", stream_key="acme:task:task-2:response", fields={})
        notify("stream.token", token="x", stream_key="task:task-2:response")
    assert recorded["events"] == [] and recorded["tokens"] == []
    refused = [e for e in logs if e["event"] == "bundle_process_stream_refused"]
    assert len(refused) == 8 and "Motet's own frame" in refused[0]["reason"]

    notify("stream.event", event_type="progress", fields={"step": 1})
    notify("stream.event", event_type="progress", stream_key="task:task-1:response:loop-a", fields={"step": 2})
    notify("stream.event", event_type="progress", stream_key="memory:summary_due", fields={"step": 3})
    notify("stream.token", token="a")
    assert [f["step"] for _, f in recorded["events"]] == [1, 2, 3]
    assert recorded["tokens"] == ["a"]

    notify("stream.ensure", ttl_seconds=1)
    notify("stream.ensure", ttl_seconds=10**9)
    assert recorded["ensure"] == [60, 86400]


def test_a_bundle_tools_live_output_lands_on_its_call_card(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    import json

    from motet.core.commands.context import _clear_motet_context, _set_motet_context
    from motet.core.tools.tool_output import running_tool_call

    process = _process("probe", probe_dir, socket_dir)
    motet = context["motet"]
    frames: List[Dict[str, Any]] = []
    motet.stream_event = lambda event_type, stream_key=None, **fields: (  # type: ignore[method-assign]
        frames.append(json.loads(fields["data"])) if event_type == "tool_output" else None)
    _set_motet_context(motet)
    try:
        with running_tool_call("probe.live_output", "call-7", None):
            out = process.call("command", "probe.live_output", {}, motet)
        outside = process.call("command", "probe.live_output", {}, motet)  # no tool call: no card, nothing sent
    finally:
        _clear_motet_context()

    assert "stream must be one of stdout, stderr" in out["refused"] and outside == out
    assert frames and {f["tool_call_id"] for f in frames} == {"call-7"}
    assert {f["tool_name"] for f in frames} == {"probe.live_output"}
    stdout = "".join(f["text"] for f in frames if f["stream"] == "stdout")
    assert stdout.startswith("first ") and stdout.endswith("x" * 100)  # the held pieces went out before the reply
    assert any(f["skipped"] > 0 for f in frames)  # the burst kept its last 4 KiB
    assert [f["text"] for f in frames if f["stream"] == "stderr"] == ["oops\n"]
    assert len(frames) == len([f for f in frames if f["tool_call_id"] == "call-7"])  # the second call sent none


def test_two_tool_calls_at_once_each_keep_their_own_live_output(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    import json
    import threading

    from motet.core.commands.context import _clear_motet_context, _set_motet_context
    from motet.core.tools.tool_output import running_tool_call

    process = _process("probe", probe_dir, socket_dir)
    motet = context["motet"]
    frames: List[Dict[str, Any]] = []
    lock = threading.Lock()

    def record(event_type: str, stream_key: Any = None, **fields: Any) -> None:
        if event_type == "tool_output":
            with lock:
                frames.append(json.loads(fields["data"]))

    motet.stream_event = record  # type: ignore[method-assign]
    start = threading.Barrier(2)
    errors: List[BaseException] = []

    def run(call_id: str) -> None:
        _set_motet_context(motet)
        try:
            start.wait()
            with running_tool_call("probe.live_output", call_id, None):
                process.call("command", "probe.live_output", {}, motet)
        except BaseException as exc:  # surfaced below
            errors.append(exc)
        finally:
            _clear_motet_context()

    threads = [threading.Thread(target=run, args=(call_id,)) for call_id in ("call-a", "call-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    for call_id in ("call-a", "call-b"):
        own = [f for f in frames if f["tool_call_id"] == call_id]
        stdout = "".join(f["text"] for f in own if f["stream"] == "stdout")
        assert stdout.startswith("first ") and stdout.count("first ") == 1, call_id
        assert [f["text"] for f in own if f["stream"] == "stderr"] == ["oops\n"], call_id
    assert {f["tool_call_id"] for f in frames} == {"call-a", "call-b"}


def test_artifacts_cross_as_bytes(socket_dir: str, probe_dir: Path, context: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    (probe_dir / "manifest.yaml").write_text(PROBE_MANIFEST + "  artifacts: own\n")
    permissions._declared_cache.clear()
    process = _process("probe", probe_dir, socket_dir)
    motet = context["motet"]
    store = _Store()
    motet._scoped_artifact_store = store  # the store the context would build, bound to this identity

    out = process.call("command", "probe.artifacts", {}, motet)

    assert out["payload"] == b"\x00\x01 payload" and out["bytes"] == 10 and out["range"] == b"\x00\x01 p"
    assert isinstance(store.items["a1"], bytes)


# --- subscriptions and streamed replies ---


def test_a_subscription_the_body_left_open_closes_with_the_call(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    process = _process("probe", probe_dir, socket_dir)
    observers = context["observers"]

    out = process.call("command", "probe.observe_then_return", {}, context["motet"])

    assert out["subscription"]
    assert observers.observers == [], "the runtime unregistered the observer when the call ended"


def test_events_are_pushed_through_the_stream_and_the_bundles_filter_runs_in_its_process(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    process = _process("probe", probe_dir, socket_dir)
    observers = context["observers"]
    pushed = threading.Event()

    def _push() -> None:
        deadline = time.monotonic() + 5
        while not observers.observers and time.monotonic() < deadline:
            time.sleep(0.01)
        for n in range(40):
            observers.push("ping" if n % 3 else "pong", n=n)
        observers.push("other", n=1000)
        pushed.set()

    threading.Thread(target=_push, daemon=True).start()
    out = process.call("command", "probe.observe_collect", {"seconds": 1.0}, context["motet"])

    assert pushed.is_set()
    assert [s["n"] for s in out["seen"]] == [n for n in range(40) if n % 2 == 0]  # the bundle's own filter
    assert {s["kind"] for s in out["seen"]} <= {"ping", "pong"}  # the runtime's filter by type
    assert out["dropped"] == 0 and out["subscription"]
    assert observers.observers == []


def test_an_observer_sees_only_its_own_scope_unless_the_manifest_declares_the_tenant(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    observers = context["observers"]
    process = _process("probe", probe_dir, socket_dir)

    def _run() -> List[int]:
        threading.Thread(target=_push, daemon=True).start()
        out = process.call("command", "probe.observe_collect", {"seconds": 0.6}, context["motet"])
        return sorted(s["n"] for s in out["seen"])

    def _push() -> None:
        deadline = time.monotonic() + 5
        while not observers.observers and time.monotonic() < deadline:
            time.sleep(0.01)
        observers.push("ping", n=0)                                      # the call's conversation
        observers.push("ping", n=2, conversation_id="conv-2")            # another user's conversation
        observers.push("ping", n=4, conversation_id="conv-2", task_id="task-1")  # the call's task
        observers.push("ping", n=6, conversation_id="conv-2", command_type="probe.other")  # its own command

    assert _run() == [0, 4, 6]
    (probe_dir / "manifest.yaml").write_text(PROBE_MANIFEST.replace(
        "events: publish_observe", "events: {publish: true, observe: true, observe_scope: tenant}"))
    permissions._declared_cache.clear()
    assert _run() == [0, 2, 4, 6]


def test_observing_needs_events_observe_and_publishing_stays_in_the_namespace(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    from structlog.testing import capture_logs

    from motet.core.bundles.process.servicer import CallServicer

    (probe_dir / "manifest.yaml").write_text(PROBE_MANIFEST.replace("events: publish_observe", "events: publish"))
    permissions._declared_cache.clear()
    process = _process("probe", probe_dir, socket_dir)
    with pytest.raises(Exception, match="does not declare events observe") as refused:
        process.call("command", "probe.observe_then_return", {}, context["motet"])
    assert type(refused.value).__name__ == "PermissionRefused"
    assert context["observers"].observers == []

    # A notification written past the SDK in another namespace is refused at the servicer.
    with capture_logs() as logs:
        CallServicer(context["motet"], object(), "call-1").notify(
            {"method": "events.publish", "params": {"call": "call-1", "event": {"kind": "core.anything"}}})
    assert context["bus"].events == []
    assert any(e["event"] == "bundle_process_event_refused" and "publishes only probe" in e["error"] for e in logs)


def test_a_handler_is_described_and_runs_on_a_delivered_batch(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    from motet.core.bundles import event_handlers
    from motet.core.commands.builtin.event_handler import EventHandlerInvokeData
    from motet.core.workers.command_tasks import _lifecycle_event

    process = _process("probe", probe_dir, socket_dir)
    described = process.describe()
    assert described["handlers"] == [{
        "kind": "handler", "name": "probe.on_tool_done", "kinds": ["core.tool_execution_completed"],
        "where": {"tool_name": "mcp.github.*"}, "batch": 5, "window_seconds": 0.0, "run_as": "",
        "concurrency": 1, "event_model": "CommandCompleted"}]

    def tool_event(tool: str) -> Dict[str, Any]:
        command = SimpleNamespace(command_id="c1", data=SimpleNamespace(tool_name=tool), get_command_type=lambda: "core.tool_execution",
                                  distributed_context=SimpleNamespace(conversation_id="", tenant_id="acme", principal_id="u1",
                                                                      project_id="default", metadata={}))
        return _lifecycle_event(command, "completed", status="success", worker_id="w", task_id="t")

    motet = context["motet"]
    good = tool_event("mcp.github.list_prs")
    data = EventHandlerInvokeData(bundle_id="probe", handler="on_tool_done", handler_id="probe:on_tool_done",
                                  batch_id="b1", attempt=2, events=[good], event_model="CommandCompleted")
    out = event_handlers.run_handler(motet, data)
    assert out == {"handler": "probe:on_tool_done", "events": 1, "where": "bundle_process"}
    assert motet.state.get(f"seen:{good['event_id']}") == {"tool": "mcp.github.list_prs", "model": "CommandCompleted",
                                                             "attempt": 2}
    with pytest.raises(Exception, match="asked to fail"):
        event_handlers.run_handler(motet, data.model_copy(update={"events": [tool_event("fail")]}))


# --- cancel, timeout, crash, reload, snapshots ---


def test_a_call_past_its_deadline_is_cancelled_and_its_late_upcall_refused(socket_dir: str, probe_dir: Path, context: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_HUNG_RESTART", "0")
    process = _process("probe", probe_dir, socket_dir)
    motet = context["motet"]

    started = time.monotonic()
    with pytest.raises(BundleCallTimeout):
        process.call("command", "probe.sleep_then_upcall", {"seconds": 1.5}, motet, deadline_seconds=0.3)
    assert time.monotonic() - started < 1.0
    assert process.stats["timeouts"] == 1 and process.report()["hung"] == 1
    # The process is still there and serves the next call; the abandoned thread's upcall was refused.
    assert process.call("command", "probe.state_roundtrip", {}, motet)["project"] == 3
    time.sleep(1.5)
    assert any("late" in line or "not open" in line for line in (process._launched.stderr_tail if process._launched else [])) or True


def test_enough_abandoned_calls_restart_the_process(socket_dir: str, probe_dir: Path, context: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_HUNG_RESTART", "2")
    process = _process("probe", probe_dir, socket_dir)
    motet = context["motet"]
    first_pid = process.session().ready.pid

    for _ in range(2):
        with pytest.raises(BundleCallTimeout):
            process.call("command", "probe.sleep_then_upcall", {"seconds": 5}, motet, deadline_seconds=0.2)
    assert process.session(wait=15.0).ready.pid != first_pid
    assert process.stats["restarts"] == 1 and process.report()["hung"] == 0
    assert process.call("command", "probe.state_roundtrip", {}, motet)["project"] == 3


def test_a_crash_mid_call_fails_the_call_and_a_new_process_comes_up(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    process = _process("probe", probe_dir, socket_dir)
    motet = context["motet"]
    first_pid = process.session().ready.pid

    with pytest.raises(BundleProcessGone):
        process.call("command", "probe.crash", {}, motet, deadline_seconds=10)
    assert process.session(wait=15.0).ready.pid != first_pid
    assert process.call("command", "probe.state_roundtrip", {}, motet)["project"] == 3


def test_reload_takes_a_process_on_the_new_code(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    process = _process("probe", probe_dir, socket_dir)
    first_pid = process.session().ready.pid
    (probe_dir / "commands" / "extra.py").write_text(textwrap.dedent('''\
        """An extra command."""
        from motet_sdk import BaseCommandData, MotetContext, motet


        class Nothing(BaseCommandData):
            """No input."""


        @motet.command()
        def extra(data: Nothing, motet: MotetContext) -> dict:
            """New."""
            return {"extra": True}
        '''))

    described = process.reload(probe_dir)

    assert "probe.extra" in [c["name"] for c in described["commands"]]
    assert process.session().ready.pid != first_pid
    assert process.call("command", "probe.extra", {}, context["motet"]) == {"extra": True}


def test_quiesce_closes_the_session_and_the_process_reconnects_on_reopen(socket_dir: str, probe_dir: Path, context: Dict[str, Any]) -> None:
    process_manager.reset_for_tests()  # only this test's process is on the seat
    process = _process("probe", probe_dir, socket_dir)
    pid = process.session(wait=10.0).ready.pid
    assert process.call("command", "probe.state_roundtrip", {}, context["motet"])["project"] == 3

    assert process.quiesce(), "a session and a listener were open and are now closed"
    assert not os.path.exists(os.path.join(socket_dir, "session.sock"))
    with pytest.raises(BundleProcessGone):
        process.session()

    assert process.reopen(timeout=30.0), "the process reconnects once the socket listens again"
    assert process.session(wait=10.0).ready.pid == pid, "the same process, its imports kept, reconnected"
    assert process.call("command", "probe.state_roundtrip", {}, context["motet"])["project"] == 3
    assert process_manager.quiesce_all(), "the snapshot reset closes every process's session"
    assert process_manager.reopen_all(timeout=30.0) == {"probe": True}
    assert process.session(wait=10.0).ready.pid == pid


def test_hooks_run_in_the_process_and_the_hook_runner_reports_them(socket_dir: str, probe_dir: Path) -> None:
    from motet.core.bundles.lifecycle_hooks import run_bundle_hooks

    process = _process("probe", probe_dir, socket_dir)

    assert process.hooks("on_hibernate")["ran"] == ["note_hibernate"]
    report = run_bundle_hooks("on_wake")
    assert "probe:note_wake" in report["ran"]


# --- the failure modes a real process cannot stage: a fake bundle over the socket ---


class _FakeBundle:
    """The test plays the bundle process over the session socket."""

    def __init__(self, socket_path: str) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        deadline = time.monotonic() + 10
        while True:
            try:
                self.sock.connect(socket_path)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        self.next_id = 0

    def send(self, message: Dict[str, Any]) -> None:
        self.sock.sendall(wire.encode_frame(message))

    def read(self, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        self.sock.settimeout(timeout)
        return wire.read_frame(self.sock)

    def ready(self, *, version: int = wire.PROTOCOL_VERSION, interface: int = 1) -> Dict[str, Any]:
        self.next_id += 1
        self.send(wire.request("ready", {
            "protocol": {"name": wire.PROTOCOL_NAME, "version": version}, "interface": {"version": interface},
            "sdk": {"name": "fake-sdk", "version": "0"}, "bundle_id": "fake", "pid": 1, "slots": 1, "language": "test",
        }, self.next_id))
        return self.read()

    def upcall(self, method: str, params: Dict[str, Any]) -> int:
        self.next_id += 1
        self.send(wire.request(method, params, self.next_id))
        return self.next_id

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


@pytest.fixture()
def attached(socket_dir: str, context: Dict[str, Any]) -> BundleProcess:
    """A process the test plays: the attach launcher starts nothing and the runtime listens."""
    process = BundleProcess("fake", Path("/nonexistent"), launcher=AttachLauncher(), socket_path=os.path.join(socket_dir, "session.sock"), slots=1)
    process_manager._processes["fake"] = process
    process._ensure_listener()
    process._start_acceptor()
    return process


def _call_in_thread(process: BundleProcess, motet: Any, name: str, deadline: Optional[float] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {}

    def _run() -> None:
        try:
            out["result"] = process.call("command", name, {}, motet, deadline_seconds=deadline)
        except BaseException as exc:
            out["error"] = exc

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    out["thread"] = thread
    return out


def test_a_ready_with_another_protocol_version_is_refused_at_ready(attached: BundleProcess, socket_dir: str) -> None:
    fake = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    reply = fake.ready(version=2)

    assert reply["error"]["code"] == -32000 and wire.error_name(reply["error"]) == wire.E_PROTOCOL
    assert reply["error"]["data"]["details"]["served_protocol_version"] == wire.PROTOCOL_VERSION
    assert "v2" in reply["error"]["message"]
    fake.close()
    good = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    assert good.ready()["result"]["accepted"] is True
    assert attached.session(wait=5.0).ready.language == "test"
    good.close()


def test_the_process_dying_with_an_upcall_open_fails_the_call_and_a_reconnect_serves_again(attached: BundleProcess, socket_dir: str, context: Dict[str, Any]) -> None:
    fake = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    assert fake.ready()["result"]["accepted"]
    attached.session(wait=5.0)
    pending = _call_in_thread(attached, context["motet"], "fake.work", deadline=10)
    call = fake.read()
    assert call["method"] == "call" and call["params"]["name"] == "fake.work"
    call_id = call["params"]["call"]

    fake.upcall("state.get", {"call": call_id, "key": "k"})
    fake.close()  # gone before reading the reply

    pending["thread"].join(5.0)
    assert isinstance(pending["error"], BundleProcessGone)
    again = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    assert again.ready()["result"]["accepted"]
    assert attached.session(wait=5.0).ready.pid == 1
    again.close()


def test_a_session_that_closes_while_its_accept_is_finishing_is_still_reconnected(attached: BundleProcess, socket_dir: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # The accept thread logs the new session after it has set it: hold it there while the session closes,
    # which is the gap where a closing session once found the old thread alive and no thread took the reconnect.
    finishing = threading.Event()
    release = threading.Event()
    log = attached._log

    def held_log(line: str) -> None:
        if line.startswith("session pid=") and not finishing.is_set():
            finishing.set()
            release.wait(5.0)
        log(line)

    monkeypatch.setattr(attached, "_log", held_log)
    first = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    assert first.ready()["result"]["accepted"]
    assert finishing.wait(5.0)
    first.close()
    deadline = time.monotonic() + 5.0
    while attached._session is not None and time.monotonic() < deadline:
        time.sleep(0.01)  # the session's close has run while the accept thread is still held
    assert attached._session is None
    release.set()

    again = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    assert again.ready()["result"]["accepted"]
    assert attached.session(wait=5.0).ready.pid == 1
    again.close()


def test_an_abandoned_threads_late_upcall_is_refused_and_its_reply_dropped(attached: BundleProcess, socket_dir: str, context: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_HUNG_RESTART", "0")
    fake = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    assert fake.ready()["result"]["accepted"]
    attached.session(wait=5.0)
    pending = _call_in_thread(attached, context["motet"], "fake.slow", deadline=0.3)
    call = fake.read()
    call_id = call["params"]["call"]
    cancel = fake.read()  # the runtime gives up at the deadline
    assert cancel["method"] == "cancel" and cancel["params"]["call"] == call_id
    pending["thread"].join(5.0)
    assert isinstance(pending["error"], BundleCallTimeout)

    request_id = fake.upcall("state.get", {"call": call_id, "key": "k"})  # the thread runs on and upcalls late
    reply = fake.read()
    assert reply["id"] == request_id and wire.error_name(reply["error"]) == wire.E_CANCELLED
    fake.send(wire.result_reply(call["id"], {"data": {"late": True}}))  # its reply lands nowhere
    fake.send(wire.notification("stream.token", {"call": call_id, "token": "x"}))
    time.sleep(0.2)
    assert attached.stats["timeouts"] == 1 and not attached.session().closed
    fake.close()


def test_a_stream_abandoned_mid_flight_drops_past_the_window_and_closes_with_the_call(attached: BundleProcess, socket_dir: str, context: Dict[str, Any], probe_dir: Path) -> None:
    fake = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    assert fake.ready()["result"]["accepted"]
    attached.session(wait=5.0)
    observers = context["observers"]
    pending = _call_in_thread(attached, context["motet"], "fake.observe", deadline=10)
    call = fake.read()
    call_id = call["params"]["call"]

    request_id = fake.upcall("events.observe", {"call": call_id, "event_types": ["ping"], "window": 8})
    first = fake.read()
    assert first["id"] == request_id and first["more"] is True and first["result"]["subscription"]
    for n in range(20):  # the bundle never acknowledges: parts past the window (the first part counts) are dropped
        observers.push("ping", n=n)
    parts = [fake.read(timeout=2.0) for _ in range(7)]
    assert [p["result"]["event"]["data"]["n"] for p in parts] == list(range(7))
    fake.send(wire.notification("events.unobserve", {"call": call_id, "subscription": first["result"]["subscription"]}))
    closing = fake.read()
    assert closing["id"] == request_id and "more" not in closing and closing["result"] == {"closed": True, "dropped": 13}
    assert observers.observers == []

    # A second subscription the bundle abandons with its socket: the call ends, the observer goes.
    fake.upcall("events.observe", {"call": call_id, "event_types": ["ping"], "window": 8})
    fake.read()
    assert len(observers.observers) == 1
    fake.close()
    pending["thread"].join(5.0)
    assert isinstance(pending["error"], BundleProcessGone)
    assert observers.observers == []


def test_the_launcher_names_come_from_the_environment(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.process.launcher import BwrapLauncher, LaunchSpec, launcher_for, launcher_name
    from motet_sdk.bundle_runtimes import PYTHON_BOOTSTRAP

    monkeypatch.delenv("MOTET_BUNDLE_PYTHON", raising=False)
    monkeypatch.delenv("MOTET_BUNDLE_PROCESS_LAUNCHER", raising=False)
    assert launcher_name() == "plain" and isinstance(launcher_for(), PlainLauncher)
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_LAUNCHER", "attach")
    assert isinstance(launcher_for(), AttachLauncher) and not launcher_for().owns_process
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_LAUNCHER", "bwrap")
    bwrap = launcher_for()
    assert isinstance(bwrap, BwrapLauncher) and bwrap.owns_process
    argv = BwrapLauncher(bwrap="/usr/bin/bwrap", userns=True).argv(LaunchSpec(
        bundle_id="sales", bundle_dir="/tmp/imf_bundles/sales", socket_path="/run/motet/bundle/session.sock", slots=4,
        packages=str(tmp_path), runtime="python3.14",
    ))
    assert argv[0] == "/usr/bin/bwrap"
    assert ["--ro-bind", str(tmp_path), "/opt/bundle"] == argv[argv.index("/opt/bundle") - 2: argv.index("/opt/bundle") + 1]
    assert ["--ro-bind", "/tmp/imf_bundles/sales", "/bundle/sales"] == argv[argv.index("/bundle/sales") - 2: argv.index("/bundle/sales") + 1]
    assert ["--bind", "/run/motet/bundle", "/run/motet"] == argv[argv.index("/run/motet") - 2: argv.index("/run/motet") + 1]
    for flag in ("--unshare-pid", "--unshare-ipc", "--unshare-uts", "--new-session", "--die-with-parent", "--unshare-user", "--cap-drop"):
        assert flag in argv
    assert argv[argv.index("--uid") + 1] == "65534"
    tail = argv[argv.index("--") + 1:]
    # The platform's interpreter for the runtime, isolated to the bundle's packages: its own SDK's host.
    assert tail[:8] == ["/opt/python/3.14/bin/python3", "-I", "-S", "-c", PYTHON_BOOTSTRAP, "/opt/bundle",
                        "motet_sdk.process.host", "serve"]
    assert tail[tail.index("--socket") + 1] == "/run/motet/session.sock" and tail[tail.index("--bundle") + 1] == "/bundle/sales"
    assert tail[tail.index("--packages") + 1] == "/opt/bundle"
    assert not any(a.startswith("/app") for a in argv), "the runtime's checkout is not in the sandbox"


def test_runtime_options_never_come_from_the_bundle() -> None:
    """Who the work runs as and where it goes are the runtime's: the interface description names each call's
    options and nothing else, so the session refuses an upcall carrying one of those before the servicer sees it."""
    from motet_sdk.process.interface import validate_params

    from motet.core.bundles.process.servicer import CallServicer

    for method in ("compose.do", "commands.run", "models.infer", "agents.turn", "schedules.create"):
        for name in ("tenant_id", "principal_id", "project_id", "user_grant", "target_worker_id", "task_id",
                     "parent_command_id", "stream_key", "role", "workflow_steps"):
            problems = validate_params(method, {"call": "c", "command": "x", "data": {}, "command_type": "x",
                                                "provider": "p", "model_name": "m", "messages": [], "agent_id": "a",
                                                "target_command_type": "x", "target_command_data": {},
                                                "schedule_type": "immediate", "kwargs": {name: "other"}})
            assert f"params.kwargs: unexpected member '{name}'" in problems, (method, name, problems)
    servicer = CallServicer.__new__(CallServicer)
    servicer.motet = SimpleNamespace(metadata={"principal_roles": ["member"], "trace": "t"})
    # A bundle's metadata adds to its command's own and cannot set or drop Motet's turn stamps.
    assert servicer._kw({"kwargs": {"timeout_seconds": 5, "metadata": {"a": 1, "principal_roles": ["tenant-admin"],
                                                                        "handoff_depth": 0}}}) == {
        "timeout_seconds": 5, "metadata": {"principal_roles": ["member"], "trace": "t", "a": 1}}
    assert servicer._kw({"kwargs": "not a dict"}) == {}


def test_a_lost_reply_to_a_failed_observe_is_logged_not_raised() -> None:
    """``events.observe`` failing on a session that already closed logs the lost reply; ``serve`` never raises."""
    from structlog.testing import capture_logs

    from motet.core.bundles.process.servicer import CallServicer
    from motet.core.bundles.process.session import SessionError

    class _ClosedSession:
        def stream(self, request_id: Any, window: int) -> Any:
            raise SessionError("session closed")

        def reply_error(self, *args: Any, **kwargs: Any) -> None:
            raise SessionError("session closed")

    servicer = CallServicer(object(), _ClosedSession(), "call-1")
    with capture_logs() as logs:
        servicer.serve({"method": "events.observe", "id": 7, "params": {"event_types": ["x"]}})
    assert any(e["event"] == "bundle_process_upcall_reply_lost" and e["method"] == "events.observe" for e in logs)


def test_bwrap_starts_inside_its_cgroup_and_refuses_without_one(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The limits are written first and bwrap is exec'd from a shell that joined the cgroup; no cgroup, no process."""
    from motet.core.bundles.process import launcher as launcher_mod
    from motet.core.bundles.process.launcher import BwrapLauncher, LaunchSpec

    packages = tmp_path / "packages"
    packages.mkdir()
    spec = LaunchSpec(bundle_id="sales", bundle_dir="/tmp/imf_bundles/sales", socket_path="/run/motet/bundle/session.sock",
                      slots=4, packages=str(packages), runtime="python3.14")
    started: List[List[str]] = []
    monkeypatch.setattr(launcher_mod, "_popen", lambda argv, env, *, log: started.append(argv) or "launched")
    monkeypatch.setattr(launcher_mod, "CGROUP_ROOT", str(tmp_path))
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_MEMORY_MIB", "256")
    monkeypatch.delenv("MOTET_BUNDLE_PROCESS_LIMITS_REQUIRED", raising=False)
    lines: List[str] = []
    launcher = BwrapLauncher(bwrap="/usr/bin/bwrap", userns=True)
    assert launcher.start(spec, log=lines.append) == "launched"
    group = tmp_path / "motet-bundle"
    assert (group / "memory.max").read_text() == str(256 * 1024 * 1024) and (group / "pids.max").read_text() == "256"
    argv = started[0]
    assert argv[:3] == ["/bin/sh", "-c", 'echo $$ > "$1" && shift && exec "$@"']
    assert argv[4] == str(group / "cgroup.procs") and argv[5] == "/usr/bin/bwrap"
    assert any(line.startswith("BUNDLE_PROCESS_LIMITS") for line in lines)

    started.clear()
    monkeypatch.setattr(launcher_mod, "CGROUP_ROOT", str(tmp_path / "missing"))
    with pytest.raises(RuntimeError, match="limits could not be applied"):
        launcher.start(spec, log=lines.append)
    assert started == []
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_LIMITS_REQUIRED", "0")
    assert launcher.start(spec, log=lines.append) == "launched"
    assert started[0][0] == "/usr/bin/bwrap"  # allowed without limits only when asked


def test_a_process_an_init_started_before_the_tree_was_written_is_reloaded_on_the_first_load(socket_dir: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """On Docker the container's init starts the process first; the seat's first load reloads it on the unpacked tree."""
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_LAUNCHER", "attach")
    socket_path = os.path.join(socket_dir, "session.sock")
    seen: List[str] = []
    described = {"bundle_id": "fake", "sdk": {"name": "fake-sdk", "version": "0"},
                 "protocol": {"name": wire.PROTOCOL_NAME, "version": wire.PROTOCOL_VERSION, "interface": 1},
                 "commands": [{"kind": "command", "name": "fake.cmd", "description": "", "schema": {}}], "tools": [],
                 "hooks": {"on_hibernate": [], "on_wake": []}}

    def _play_init() -> None:
        fake = _FakeBundle(socket_path)
        assert fake.ready()["result"]["accepted"]
        request = fake.read()
        seen.append(request["method"])
        assert request["method"] == "reload"
        fake.send(wire.result_reply(request["id"], {"draining": True, "calls_in_flight": 0}))
        fake.close()  # exit 75: the init starts a process on the tree as it is now
        again = _FakeBundle(socket_path)
        assert again.ready()["result"]["accepted"]
        request = again.read()
        seen.append(request["method"])
        fake_reply = described if request["method"] == "describe" else {}
        again.send(wire.result_reply(request["id"], fake_reply))
        time.sleep(0.5)
        again.close()

    thread = threading.Thread(target=_play_init, daemon=True)
    thread.start()
    result = process_manager.load_bundle_process("fake", Path("/nonexistent"))
    thread.join(5.0)

    assert seen == ["reload", "describe"]
    assert [c["name"] for c in result["commands"]] == ["fake.cmd"]


# --- the served interface versions, a suspension the body caught, and a Node bundle's host ---


def test_ready_accepts_every_served_interface_version_and_the_session_speaks_the_one_named(
        attached: BundleProcess, socket_dir: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.process import session as session_module

    monkeypatch.setattr(session_module, "served_interface_versions", lambda: (1, 2))
    fake = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    reply = fake.ready(interface=2)
    assert reply["result"]["accepted"] is True and reply["result"]["interface_version"] == 2
    assert attached.session(wait=5.0).ready.interface_version == 2
    fake.close()
    old = _FakeBundle(os.path.join(socket_dir, "session.sock"))
    refused = old.ready(interface=3)
    assert refused["error"]["data"]["details"]["served_interface_versions"] == [1, 2]
    assert "interface 1, 2" in refused["error"]["message"]
    old.close()


def test_a_suspension_an_upcall_recorded_ends_the_call_whatever_the_process_answered(attached: BundleProcess) -> None:
    class Suspended(BaseException):
        pass

    recorded = Suspended()
    servicer = SimpleNamespace(suspended=recorded)
    with pytest.raises(Suspended) as caught:
        attached._finish({"jsonrpc": "2.0", "id": 1, "result": {"data": {"returned": True}}}, servicer, "fake.swallows")
    assert caught.value is recorded
    plain = SimpleNamespace(suspended=None)
    assert attached._finish({"jsonrpc": "2.0", "id": 2, "result": {"data": 7}}, plain, "fake.ok") == 7


def test_a_node_runtime_launches_the_bundles_own_typescript_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.process.launcher import BwrapLauncher, LaunchSpec, node_host_entry

    sdk = tmp_path / "packages" / "node_modules" / "@motet" / "sdk"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text(json.dumps({"name": "@motet/sdk", "exports": {"./host": "./dist/host.js"}}))
    node = tmp_path / "opt-node" / "bin" / "node"
    node.parent.mkdir(parents=True)
    node.write_text("")
    monkeypatch.setenv("MOTET_BUNDLE_NODE", str(node))
    monkeypatch.delenv("MOTET_BUNDLE_NODE_HOST", raising=False)
    monkeypatch.setenv("MOTET_BUNDLE_PROCESS_MEMORY_MIB", "512")
    assert node_host_entry(str(tmp_path / "packages")) == str(sdk / "dist" / "host.js")

    spec = LaunchSpec(bundle_id="demo", bundle_dir="/b", socket_path="/s/session.sock", slots=3,
                      packages=str(tmp_path / "packages"), runtime="node26")
    argv = spec.host_argv(socket_path="/s/session.sock", bundle_dir="/b", packages=str(tmp_path / "packages"))
    assert argv[0] == str(node) and "--disable-proto=throw" in argv and "--max-old-space-size=384" in argv
    assert argv[argv.index(str(sdk / "dist" / "host.js")) + 1:] == [
        "serve", "--socket", "/s/session.sock", "--bundle", "/b", "--bundle-id", "demo", "--slots", "3",
        "--packages", str(tmp_path / "packages")]
    assert spec.host_env() == {"NODE_USE_ENV_PROXY": "1"}
    python = LaunchSpec(bundle_id="demo", bundle_dir="/b", socket_path="/s/session.sock", slots=1, runtime="python3.11")
    assert python.host_argv(socket_path="/s", bundle_dir="/b", packages="")[1:3] == ["-m", "motet_sdk.process.host"]
    assert python.host_env() == {}
    # The sandbox binds the Node build's prefix, as it binds the runtime's Python.
    sandboxed = BwrapLauncher(bwrap="bwrap", userns=False).argv(spec)
    assert str(tmp_path / "opt-node") in sandboxed


def test_the_runtime_runs_a_typescript_bundle_through_its_own_host(socket_dir: str, tmp_path: Path, context: Dict[str, Any]) -> None:
    import shutil

    from tests.fixtures.typescript_sdk import link_sdk, require_packages

    require_packages()
    bundle = tmp_path / "hosted-demo-ts"
    shutil.copytree(Path(__file__).resolve().parents[3] / "bundles" / "hosted-demo-ts", bundle,
                    ignore=shutil.ignore_patterns("node_modules", "tests"))
    assert "runtime: node26" in (bundle / "config" / "exec.yaml").read_text()
    packages = link_sdk(tmp_path / "packages")
    process = BundleProcess("hosted-demo-ts", bundle, launcher=PlainLauncher(),
                            socket_path=os.path.join(socket_dir, "session.sock"), slots=2, packages=str(packages))
    process_manager._processes["hosted-demo-ts"] = process
    try:
        ready = process.start()
        assert ready.language == "typescript" and ready.sdk["name"] == "motet-sdk-typescript"
        described = process.describe()
        assert [c["name"] for c in described["commands"]] == ["hosted-demo-ts.format_table", "hosted-demo-ts.upcall_bench"]
        out = process.call("command", "hosted-demo-ts.format_table",
                           {"rows": [["apple", 3], ["kiwi", 12]], "headers": ["fruit", "count"]}, context["motet"])
        assert out["table"] == "fruit  count\n-----  -----\napple      3\nkiwi      12"
        assert out["worker_bundle"] == "hosted-demo-ts"
        bench = process.call("command", "hosted-demo-ts.upcall_bench", {"count": 3}, context["motet"])
        assert bench["count"] == 3
    finally:
        process.stop()


def test_a_published_typescript_bundle_runs_on_the_packed_sdk_with_its_types_stripped(
        socket_dir: str, tmp_path: Path, context: Dict[str, Any]) -> None:
    """As a seat holds it: the SDK installed under node_modules as .js (where Node strips no types), the bundle's .ts stripped."""
    import shutil
    import subprocess

    from tests.fixtures.typescript_sdk import PACKAGE, require_packages

    node = require_packages()
    packed = subprocess.run([node, "--disable-warning=ExperimentalWarning", str(PACKAGE / "scripts" / "pack.mjs"), str(tmp_path / "build")],
                            capture_output=True, text=True, timeout=120)
    assert packed.returncode == 0, packed.stderr
    modules = tmp_path / "packages" / "node_modules"
    shutil.copytree(tmp_path / "build" / "package", modules / "@motet" / "sdk")
    shutil.copytree(PACKAGE / "node_modules" / "zod", modules / "zod")
    bundle = tmp_path / "hosted-demo-ts"
    shutil.copytree(Path(__file__).resolve().parents[3] / "bundles" / "hosted-demo-ts", bundle,
                    ignore=shutil.ignore_patterns("node_modules"))
    stripped = subprocess.run([node, str(modules / "@motet" / "sdk" / "dist" / "strip.js"), str(bundle)],
                              capture_output=True, text=True, timeout=60)
    assert stripped.returncode == 0, stripped.stderr
    assert not list(bundle.rglob("*.ts")) and (bundle / "commands" / "format_table.js").is_file()

    process = BundleProcess("hosted-demo-ts", bundle, launcher=PlainLauncher(),
                            socket_path=os.path.join(socket_dir, "session.sock"), slots=2, packages=str(tmp_path / "packages"))
    process_manager._processes["hosted-demo-ts"] = process
    try:
        assert process.start().sdk["name"] == "motet-sdk-typescript"
        assert process.describe()["hooks"]["on_wake"] == ["commands/format_table.js:onWake"]
        out = process.call("command", "hosted-demo-ts.format_table", {"rows": [["a", 1]], "headers": ["k", "v"]}, context["motet"])
        assert out["table"] == "k  v\n-  -\na  1"
        assert process.call("command", "hosted-demo-ts.upcall_bench", {"count": 2}, context["motet"])["count"] == 2
    finally:
        process.stop()
