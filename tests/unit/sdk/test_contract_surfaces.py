"""
Motet - The bundle contract: event bus, artifact store and streaming

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    Unit tests that hold the SDK and the runtime to one contract for
    ``motet.events``, ``motet.artifact_store``, ``motet.memory``,
    ``motet.conversations.search`` and streaming: the
    runtime's objects satisfy the SDK Protocols, the SDK's artifact model
    has the runtime's fields, the context's own surface covers the
    Protocol, and the SDK's test doubles behave as the runtime's do.
    A published event goes out as the command's tenant in the runtime, the
    hosted bundle's remote context and the mock alike
    (``motet_sdk.events``).

Dependencies:
    - motet_sdk: the Protocols, ArtifactMetadata, MockMotetContext
    - motet_sdk.testing: MemoryArtifactStore, MemoryConversations, MemoryFacts, RecordingEventBus
    - motet_sdk.events / motet_sdk.process.remote_context: the event tenant rule
    - motet.core.commands.context: MotetContext
    - motet.core.artifacts: ScopedArtifactStore, the runtime's metadata model

Usage:
    pytest tests/unit/sdk/test_contract_surfaces.py -q

Notes:
    - A method added to an SDK Protocol without a runtime implementation
      fails here, and so does a field added to the runtime's artifact
      metadata without its SDK counterpart.
"""

from __future__ import annotations

import inspect
from typing import Any, Dict, List

import pytest
from datetime import datetime, timezone

from motet_sdk import (
    ArtifactMetadata,
    ArtifactStore,
    ConversationsHelper,
    EventBus,
    MemoryHelper,
    MockMotetContext,
)
from motet_sdk import MotetContext as MotetContextProtocol
from motet_sdk.models import ConversationSearchResult, DateRange, Fact, FactRef, ForgetResult, StoreResult
from motet_sdk.process.remote_context import RemoteConversationsHelper, RemoteMemoryHelper
from motet_sdk.testing import MemoryArtifactStore, MemoryConversations, MemoryFacts, RecordingEventBus

from motet.core.commands.context import MotetContext
from motet.core.commands.context.helpers import MotetConversationsHelper, MotetMemoryHelper


class _Bus:
    """Stands in for the worker's event bus."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def publish(self, event: Dict[str, Any]) -> None:
        self.events.append(event)


@pytest.fixture(autouse=True)
def _plan_mode_may_publish(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The contexts here run as bundle ``plan-mode``, whose manifest lets it publish events."""
    from motet.core.bundles import bundle_reload, permissions

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    (tmp_path / "plan-mode").mkdir()
    (tmp_path / "plan-mode" / "manifest.yaml").write_text(
        "format_version: '1'\ntype: tools\nnamespace: plan-mode\nname: plan-mode\nversion: '1.0.0'\npermissions:\n  events: publish\n"
    )
    permissions._declared_cache.clear()


def _context(bus: Any = None) -> MotetContext:
    return MotetContext(
        worker_context={"event_bus": bus} if bus is not None else {},
        task_id="t1", command_id="c1", tenant_id="acme", project_id="sales",
        principal_id="user-1", conversation_id="conv-1", bundle_id="plan-mode",
    )


def _public(protocol: type) -> List[str]:
    return sorted(n for n, v in vars(protocol).items() if not n.startswith("_") and callable(v))


# --- event bus ---


def test_the_runtime_event_bus_satisfies_the_protocol() -> None:
    bus = _Bus()
    motet = _context(bus)

    assert isinstance(motet.events, EventBus)
    motet.events.publish({"kind": "order_placed", "data": {"id": 1}})
    motet.publish_event({"kind": "order_shipped", "data": {"id": 1}})

    # Bundle code publishes in its namespace, stamped with the runtime's provenance.
    assert [e["kind"] for e in bus.events] == ["plan-mode.order_placed", "plan-mode.order_shipped"]
    assert {e["provenance"]["publisher"] for e in bus.events} == {"plan-mode"}


def test_a_context_without_a_bus_has_no_event_bus() -> None:
    motet = _context()

    assert motet.events is None
    motet.publish_event({"kind": "ignored"})  # nowhere to publish; not an error


def test_event_bus_publish_skips_while_a_resumable_body_replays(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = _Bus()
    motet = _context(bus)
    monkeypatch.setattr(type(motet), "replaying", property(lambda self: True), raising=False)

    motet.events.publish({"kind": "order_placed"})
    motet.publish_event({"kind": "order_placed"})

    assert bus.events == []


@pytest.mark.parametrize("event", [
    {"kind": "x", "data": {"tenant_id": "globex"}},
    {"kind": "x", "tenant_id": "globex"},
])
def test_runtime_mock_and_remote_context_refuse_an_event_naming_another_tenant(event: Dict[str, Any]) -> None:
    from motet_sdk.process.remote_context import RemoteMotetContext

    class _Session:
        def __init__(self) -> None:
            self.notified: List[Any] = []

        def notify(self, call: str, method: str, params: Dict[str, Any]) -> None:
            self.notified.append((method, params))

    bus = _Bus()
    runtime = _context(bus)
    mock_bus = RecordingEventBus()
    mock = MockMotetContext(tenant_id="acme", events=mock_bus)
    session = _Session()
    remote = RemoteMotetContext(session, "call-1", {"tenant_id": "acme"})

    for motet in (runtime, mock, remote):
        with pytest.raises(PermissionError, match="publishes as tenant 'acme'.*names tenant 'globex'"):
            motet.events.publish(event)

    assert bus.events == [] and mock_bus.events == [] and mock.published_events == []
    assert session.notified == []

    for motet in (runtime, mock, remote):
        motet.events.publish({"kind": "y", "data": {"id": 1}})
    assert bus.events[0]["data"] == {"id": 1, "tenant_id": "acme"}
    assert mock_bus.events[0]["data"] == {"id": 1, "tenant_id": "acme"}
    assert session.notified == [("events.publish", {"event": {"kind": "y", "data": {"id": 1, "tenant_id": "acme"}}})]


def test_the_event_tenant_rule() -> None:
    from motet_sdk.events import event_for_tenant, event_tenant_refusal

    assert event_for_tenant({"kind": "x"}, "acme") == {"kind": "x", "tenant_id": "acme"}
    assert event_for_tenant({"kind": "x", "data": {}}, "acme") == {"kind": "x", "data": {"tenant_id": "acme"}}
    assert event_for_tenant({"kind": "x", "data": {"tenant_id": "ACME"}}, "acme")["data"] == {"tenant_id": "acme"}
    assert event_for_tenant({"kind": "x"}, "") == {"kind": "x"}
    assert event_tenant_refusal({"kind": "x"}, "acme") is None
    assert "has no tenant" in (event_tenant_refusal({"tenant_id": "acme"}, None) or "")
    assert event_tenant_refusal({"tenant_id": "acme", "data": {"tenant_id": "globex"}}, "acme")


# --- artifact store ---


def test_the_runtime_artifact_store_satisfies_the_protocol() -> None:
    from motet.core.artifacts.scoped_store import ScopedArtifactStore

    store = ScopedArtifactStore(store=object(), tenant_id="acme", principal_id="user-1", project_id="sales")

    assert isinstance(store, ArtifactStore)
    for name in _public(ArtifactStore):
        wanted = list(inspect.signature(getattr(ArtifactStore, name)).parameters)
        actual = list(inspect.signature(getattr(ScopedArtifactStore, name)).parameters)
        assert actual == wanted, f"artifact_store.{name}: runtime {actual} != SDK {wanted}"


def test_the_sdk_artifact_metadata_has_the_runtimes_fields() -> None:
    from motet.core.artifacts.types import ArtifactKind
    from motet.core.artifacts.types import ArtifactMetadata as RuntimeMetadata

    assert set(ArtifactMetadata.model_fields) == set(RuntimeMetadata.model_fields)

    runtime = RuntimeMetadata(
        id="a1", kind=ArtifactKind.USER_UPLOAD, content_type="text/plain", bytes=5,
        checksum_sha256="x", created_at=1.0, tenant_id="acme", metadata={"tags": ["t"]},
    )
    crossed = ArtifactMetadata.model_validate(runtime.model_dump(mode="json"))

    assert crossed.kind == "user_upload" == runtime.kind
    assert crossed.metadata == {"tags": ["t"]}
    assert crossed.id == runtime.id


def test_the_memory_artifact_store_behaves_as_a_store() -> None:
    store = MemoryArtifactStore(tenant_id="acme", principal_id="user-1", project_id="sales")
    assert isinstance(store, ArtifactStore)

    source = store.put(b"hello world", content_type="text/plain", kind="user_upload",
                       metadata={"conversation_id": "conv-1", "tags": ["doc"]})
    derived = store.put({"text": "hello"}, kind="derived_text", source_artifact_id=source)

    assert store.get(source) == b"hello world"
    assert store.get_range(source, 0, 4) == b"hello"
    assert store.get(derived) == {"text": "hello"}
    meta = store.get_metadata(source)
    assert (meta.kind, meta.bytes, meta.tenant_id, meta.project_id) == ("user_upload", 11, "acme", "sales")
    assert [m.id for m in store.list()] == [derived, source]  # newest first
    assert [m.id for m in store.list(kind="user_upload")] == [source]
    assert [m.id for m in store.list(conversation_id="conv-1")] == [source]
    assert [m.id for m in store.list(source_artifact_id=source)] == [derived]
    assert store.find_derived(source, "derived_text").id == derived
    assert store.find_derived(source, "derived_ocr") is None
    assert store.update_metadata(source, {"indexed": True}).metadata == {
        "conversation_id": "conv-1", "tags": ["doc"], "indexed": True,
    }
    assert store.delete(source) is True
    assert store.delete(source) is False
    assert store.get(source) is None and store.get_metadata(source) is None
    assert store.update_metadata("missing", {}) is None


# --- memory ---


@pytest.mark.parametrize("method", ["store", "recall", "forget"])
def test_every_memory_helper_has_the_protocols_signature(method: str) -> None:
    wanted = inspect.signature(getattr(MemoryHelper, method))
    for helper in (MotetMemoryHelper, RemoteMemoryHelper, MemoryFacts):
        actual = inspect.signature(getattr(helper, method))
        assert list(actual.parameters) == list(wanted.parameters), (helper.__name__, method)
        assert str(actual.return_annotation) == str(wanted.return_annotation), (helper.__name__, method)


def test_the_memory_fake_behaves_as_motet_memory() -> None:
    project = Fact(id="org-1", text="Our fiscal year starts in April", kind="knowledge", source="admin",
                   owner="organization", status="current", valid_from="2026-01-01T00:00:00Z")
    memory = MemoryFacts([project])
    motet = MockMotetContext(memory=memory)
    assert isinstance(memory, MemoryHelper)

    boston = motet.memory.store("You live in Boston", kind="profile", subject="Home City", source="user_stated")
    lisbon = motet.memory.store("You live in Lisbon", kind="profile", subject="home city", source="user_stated")
    again = motet.memory.store("you live in  lisbon")
    assert isinstance(boston, StoreResult) and (boston.stored, boston.status) == (True, "current")
    assert lisbon.superseded == [FactRef(id=boston.id, text="You live in Boston")]
    assert (again.stored, again.duplicate_of) == (False, lisbon.id)
    with pytest.raises(ValueError):
        motet.memory.store("x", source="admin")
    with pytest.raises(TypeError):
        motet.memory.store("x", tags=["a"])  # type: ignore[call-arg]

    newest = motet.memory.recall()
    assert [(f.id, f.owner, f.relevance) for f in newest] == [(lisbon.id, "you", None), ("org-1", "organization", None)]
    found = motet.memory.recall("lisbon")
    assert [(f.id, f.relevance) for f in found] == [(lisbon.id, 1.0)]
    history = motet.memory.recall("live in", include_superseded=True)
    assert [(f.id, f.status) for f in history] == [(lisbon.id, "current"), (boston.id, "superseded")]
    assert history[1].superseded_by == lisbon.id and history[1].valid_to is not None

    missed = motet.memory.forget(description="favourite colour")
    assert isinstance(missed, ForgetResult) and missed.forgotten == []
    assert [c.id for c in missed.candidates] == [lisbon.id]  # the person's, never the project's
    gone = motet.memory.forget(subject="home city")
    assert gone.forgotten == [FactRef(id=lisbon.id, text="You live in Lisbon")]
    assert gone.cascaded == [FactRef(id=boston.id, text="You live in Boston")]
    assert motet.memory.forget(["org-1"]).forgotten == []  # project facts are not the person's to forget
    assert [f.id for f in memory.facts] == ["org-1"]


# --- conversations ---


@pytest.mark.parametrize("method", ["list", "get", "clear", "register", "rename", "search"])
def test_every_conversations_helper_has_the_protocols_parameters(method: str) -> None:
    wanted = inspect.signature(getattr(ConversationsHelper, method))
    for helper in (MotetConversationsHelper, RemoteConversationsHelper, MemoryConversations):
        actual = inspect.signature(getattr(helper, method))
        assert list(actual.parameters) == list(wanted.parameters), (helper.__name__, method)
    for helper in (MotetConversationsHelper, RemoteConversationsHelper, MemoryConversations):
        assert str(inspect.signature(helper.search).return_annotation) == "ConversationSearchResult", helper


def test_the_conversations_fake_searches_as_motet_conversations() -> None:
    conversations = MemoryConversations({
        "conv-boat": {"title": "Boats", "messages": [
            {"role": "user", "content": "Should we buy the blue boat?", "at": "2026-08-12T09:30:00Z"},
            {"role": "assistant", "content": "Yes, the blue boat.", "at": "2026-08-12T09:30:05Z"}]},
        "test-conv": {"title": "Now", "messages": [{"role": "user", "content": "the boat again"}]},
    })
    motet = MockMotetContext(conversations=conversations)
    assert isinstance(conversations, ConversationsHelper)

    found = motet.conversations.search("blue boat")
    assert isinstance(found, ConversationSearchResult) and found.date_range is None
    assert [(m.conversation_id, m.title, str(m.date), m.relevance) for m in found.results] == [
        ("conv-boat", "Boats", "2026-08-12", 1.0)]
    assert [(p.speaker, p.text) for p in found.results[0].passages] == [
        ("you", "Should we buy the blue boat?"), ("agent", "Yes, the blue boat.")]
    assert [m.conversation_id for m in motet.conversations.search("boat", include_current=True).results] == [
        "test-conv", "conv-boat"]  # newest first; the unseeded time is now
    later = motet.conversations.search("boat", since="2026-09-01T00:00:00Z")
    assert later.results == [] and later.date_range == DateRange(start="2026-09-01T00:00:00Z")
    with pytest.raises(ValueError):
        motet.conversations.search("boat", since="2026-09-01T00:00:00Z", until="2026-08-01T00:00:00Z")
    assert motet.conversations.get("conv-boat")["title"] == "Boats"
    assert motet.conversations.rename("conv-boat", "Boat shopping")["renamed"] is True
    assert motet.conversations.list()[0]["title"] == "Boat shopping"


# --- streaming ---


def test_the_runtime_context_has_the_protocols_streaming_surface() -> None:
    for name in ("ensure_stream", "stream_event", "stream_token", "publish_event", "observe_events"):
        wanted = list(inspect.signature(getattr(MotetContextProtocol, name)).parameters)
        actual = list(inspect.signature(getattr(MotetContext, name)).parameters)
        assert actual[: len(wanted)] == wanted, f"motet.{name}: runtime {actual} != SDK {wanted}"


def test_the_runtime_context_covers_the_whole_protocol() -> None:
    members = [n for n in vars(MotetContextProtocol) if not n.startswith("_")]

    missing = [n for n in members if not hasattr(MotetContext, n)]

    assert missing == []


def test_the_mock_records_what_a_command_streams_and_publishes() -> None:
    bus = RecordingEventBus()
    motet = MockMotetContext(events=bus, artifact_store=MemoryArtifactStore())
    assert isinstance(motet.events, EventBus)
    assert isinstance(motet.artifact_store, ArtifactStore)

    motet.ensure_stream()
    motet.stream_event("progress", step=1, total=3)
    for token in ("Hel", "lo"):
        motet.stream_token(token)
    motet.publish_event({"kind": "done", "data": {"ok": True}})
    motet.events.publish({"kind": "direct"})

    assert motet.stream_events == [
        {"event_type": "progress", "stream_key": "task:test-task:response", "fields": {"step": 1, "total": 3}}
    ]
    assert "".join(motet.stream_tokens) == "Hello"
    stripped = [{k: v for k, v in e.items() if k not in ("event_id", "provenance")} for e in motet.published_events]
    assert stripped == [{"kind": "done", "data": {"ok": True, "tenant_id": "test-tenant"}},
                        {"kind": "direct", "tenant_id": "test-tenant"}]
    assert all(e["event_id"] and e["provenance"]["publisher"] == "core" for e in motet.published_events)
    assert [e["kind"] for e in bus.events] == ["done", "direct"]
    # With a bundle id the mock namespaces as a seat does.
    shop = MockMotetContext(bundle_id="shop")
    shop.publish_event({"kind": "order_placed"})
    assert shop.published_events[0]["kind"] == "shop.order_placed"
    with pytest.raises(PermissionError, match="publishes only shop"):
        shop.publish_event({"kind": "core.anything"})


# --- what the get and list helpers return ---


def _registered_tool(**kwargs: Any) -> Any:
    import sys

    import motet.core.tools  # noqa: F401  (loads the registry module)

    registered = sys.modules["motet.core.tools.registry"].RegisteredTool
    return registered(name="get-news.search", description="Search the news", func=lambda params: params, **kwargs)


def test_a_registered_tool_is_the_sdks_tool_info() -> None:
    from pydantic import BaseModel

    from motet_sdk import ToolInfo

    class SearchParams(BaseModel):
        """What to search for."""

        query: str

    tool = _registered_tool(schema=SearchParams, category="news", keywords=["headlines"], priority=3)

    assert isinstance(tool, ToolInfo)
    assert (tool.name, tool.category, tool.keywords, tool.priority) == ("get-news.search", "news", ["headlines"], 3)
    assert tool.json_schema["properties"]["query"]["type"] == "string"
    assert _registered_tool(schema={"type": "object"}).json_schema == {"type": "object"}
    assert _registered_tool().json_schema == {}


def test_tools_describe_is_json_and_names_the_tools_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from motet.core.commands.context.helpers import MotetToolsHelper
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {"get-news.search": "get-news"})

    tool = _registered_tool(schema={"type": "object"}, default_timeout_seconds=12.0, presentation={"user_facing": True})
    registry = type("_Registry", (), {"get": lambda self, name: tool if name == tool.name else None})()
    helper = MotetToolsHelper(_context(), registry)

    described = helper.describe("get-news.search")

    assert json.loads(json.dumps(described)) == described
    assert described["bundle_id"] == "get-news" and described["timeout_seconds"] == 12.0
    assert described["json_schema"] == {"type": "object"} and described["presentation"] == {"user_facing": True}
    assert helper.describe("get-news.missing") is None
    assert helper.get("get-news.search") is tool


def test_models_are_descriptors() -> None:
    import json

    motet = _context()

    models = motet.models.list()

    assert models and json.loads(json.dumps(models)) == models
    first = models[0]
    assert set(first) == {"provider", "name", "display_name", "capabilities", "max_output_tokens", "released_at"}
    assert first["capabilities"] == sorted(first["capabilities"])
    assert motet.models.get(first["provider"], first["name"]) == first
    assert motet.models.get(first["provider"], "no-such-model") is None


def test_a_workflow_is_a_descriptor_with_the_rows_of_workflow_list(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from types import SimpleNamespace

    from motet.core.workflow import WorkflowRegistry

    workflow = SimpleNamespace(
        workflow_id="get-news.top_headlines", name="Top headlines", description="Today's headlines",
        steps={"a": object(), "b": object()}, input_parameters={"topic": {"type": "string"}},
        required_inputs=["topic"], use_for="tool", output_field="digest", presentation=None,
    )
    monkeypatch.setattr(WorkflowRegistry, "get", staticmethod(lambda wid: workflow if wid == workflow.workflow_id else None))

    described = _context().workflows.get("get-news.top_headlines")

    assert json.loads(json.dumps(described)) == described
    assert described == {
        "workflow_id": "get-news.top_headlines", "name": "Top headlines", "description": "Today's headlines",
        "step_count": 2, "source": "registry", "bundle_id": "get-news",
        "input_parameters": {"topic": {"type": "string"}}, "required_inputs": ["topic"],
        "use_for": "tool", "output_field": "digest", "presentation": None,
    }
    assert _context().workflows.get("get-news.absent") is None


def test_agents_get_returns_the_row_list_has(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from types import SimpleNamespace

    config = SimpleNamespace(agent_id="researcher", bundle_id="roundtable", namespace="roundtable",
                             display_name="Researcher",
                             description="Finds evidence")
    registry = SimpleNamespace(get=lambda qid: config if qid == "roundtable.researcher" else None)
    monkeypatch.setattr("motet.core.agents.get_agent_registry", lambda: registry)
    monkeypatch.setattr("motet.core.agents.resolve_agent_id", lambda agent_id: agent_id)

    agent = _context().agents.get("roundtable.researcher")

    assert json.loads(json.dumps(agent)) == agent
    assert (agent["qualified_id"], agent["agent_id"], agent["bundle_id"]) == ("roundtable.researcher", "researcher", "roundtable")
    assert agent["display_name"] == "Researcher"
    assert _context().agents.get("roundtable.absent") is None


def test_every_vault_method_the_sdk_names_is_on_the_runtime_and_the_remote_helper() -> None:
    """Bundle code calls the SDK's VaultHelper; in a worker and in a bundle process the same methods answer."""
    from motet_sdk import VaultHelper
    from motet_sdk.process.remote_context import RemoteVaultHelper as remote_vault

    from motet.core.commands.context.helpers import MotetVaultHelper

    wanted = [n for n in vars(VaultHelper) if not n.startswith("_") and callable(getattr(VaultHelper, n))]
    assert {"get_credential", "store_credential", "delete_credential", "get_shared_credential", "get_api_key",
            "get_bearer_token"} <= set(wanted)
    assert "get_oauth_tokens" not in wanted  # a person's entry is read with motet.lockbox.use, never the vault
    for name in wanted:
        sdk_params = list(inspect.signature(getattr(VaultHelper, name)).parameters)
        assert list(inspect.signature(getattr(MotetVaultHelper, name)).parameters) == sdk_params, name
        assert list(inspect.signature(getattr(remote_vault, name)).parameters) == sdk_params, name


def test_the_memory_fake_plays_a_bundles_project_facts() -> None:
    admin = Fact(id="org-1", text="Our offices close at noon on Fridays", kind="knowledge", subject="office hours",
                 source="admin", owner="organization", status="current", valid_from=datetime.now(timezone.utc))
    memory = MemoryFacts([admin], bundle="acme-crm", project_facts="direct")
    motet = MockMotetContext(memory=memory, bundle_id="acme-crm")

    first = motet.memory.store("The current release is 4.1", scope="project", subject="current release")
    second = motet.memory.store("The current release is 4.2", scope="project", subject="current release")
    assert first.status == second.status == "current" and [r.id for r in second.superseded] == [first.id]
    clash = motet.memory.store("Our offices close at 3pm on Fridays", scope="project", subject="office hours")
    assert clash.status == "held" and clash.superseded == []
    assert [f.id for f in motet.memory.recall("Fridays")] == [admin.id]
    with pytest.raises(ValueError, match="instruction"):
        motet.memory.store("Always reply in French", scope="project", kind="instruction")
    with pytest.raises(ValueError, match="preference"):
        motet.memory.store("We prefer formal replies", scope="project", kind="preference")
    for refused in ({"source": "user_stated"}, {"pinned": True}, {"safety_critical": True}):
        with pytest.raises(ValueError, match="no source, pinned or safety_critical"):
            motet.memory.store("x", scope="project", **refused)
    with pytest.raises(ValueError, match="not by description"):
        motet.memory.forget(description="release", scope="project")

    skipped = motet.memory.forget([admin.id], scope="project")
    assert skipped.forgotten == [] and admin in memory.facts
    gone = motet.memory.forget(subject="Current Release", scope="project")
    assert [r.id for r in gone.forgotten] == [second.id] and [r.id for r in gone.cascaded] == [first.id]
    with pytest.raises(ValueError, match="MemoryFacts\\(bundle=...\\)"):
        MemoryFacts().store("x", scope="project")
    review = MemoryFacts(bundle="acme-crm")
    assert review.store("Our regions are EMEA and APAC", scope="project").status == "held"
