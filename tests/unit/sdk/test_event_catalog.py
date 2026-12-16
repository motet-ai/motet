"""
Motet SDK - Event catalog tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    The ``core.*`` catalog models validate what the runtime publishes (a
    lifecycle event from ``_lifecycle_event``, the conversation, artifact
    and install events from ``publish_core_event``); ``EventBatch[T]`` is
    an iterable of typed events; ``model_for_kind`` names what a
    handler of a kind receives; ``is_triggerable`` tells catalog and bundle
    events from internal traffic; a bundle cannot publish a lifecycle
    kind; the runtime publishes the three catalog events at a
    conversation's first registration, an artifact put and an install.

Dependencies:
    - motet_sdk.event_catalog / motet_sdk.events: the catalog
    - motet.core.workers.command_tasks / core_events: what the runtime publishes
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/sdk/test_event_catalog.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from motet_sdk.events import (
    ArtifactCreated,
    BundleEvent,
    BundleInstalled,
    CommandCompleted,
    CommandFailed,
    CommandStarted,
    ConversationCreated,
    EventBatch,
    MotetEvent,
    catalog_model,
    is_triggerable,
    model_for_kind,
    namespaced_kind,
)

pytestmark = pytest.mark.unit


def _command(command_type: str = "core.tool_execution") -> Any:
    ctx = SimpleNamespace(conversation_id="conv-1", tenant_id="acme", principal_id="user-1", project_id="default",
                          metadata={})
    return SimpleNamespace(command_id="cmd-1", distributed_context=ctx,
                           data=SimpleNamespace(tool_name="mcp.github.list_prs"), get_command_type=lambda: command_type)


def test_the_lifecycle_models_validate_what_a_worker_publishes() -> None:
    from motet.core.workers.command_tasks import _lifecycle_event

    started = _lifecycle_event(_command(), "started", status="started", worker_id="w1", task_id="t1", started_at="s")
    done = _lifecycle_event(_command(), "completed", status="success", worker_id="w1", task_id="t1",
                            execution_time_ms=5, started_at="s", completed_at="c")
    failed = _lifecycle_event(_command("shop.place_order"), "failed", status="error", worker_id="w1", task_id="t1",
                              execution_time_ms=5, error={"type": "ValueError"})

    assert CommandStarted.model_validate(started).data.started_at == "s"
    event = CommandCompleted.model_validate(done)
    assert event.data.tool_name == "mcp.github.list_prs" and event.data.execution_time_ms == 5
    assert event.provenance.publisher == "core" and event.event_id == done["event_id"]
    assert CommandFailed.model_validate(failed).data.error.type == "ValueError"
    for raw in (started, done, failed):
        assert catalog_model(raw["kind"]) is type(catalog_model(raw["kind"]).model_validate(raw))


def test_an_event_batch_is_an_iterable_of_typed_events() -> None:
    from motet.core.workers.command_tasks import _lifecycle_event

    raws = [_lifecycle_event(_command(), "completed", status="success", worker_id="w1", task_id=f"t{i}")
            for i in range(3)]
    batch = EventBatch.validate(CommandCompleted, raws, handler_id="shop:review", handler="review", attempt=2)
    assert len(batch) == 3 and [e.data.task_id for e in batch] == ["t0", "t1", "t2"]
    assert batch[0].data.command_id == "cmd-1" and batch.attempt == 2 and batch.handler_id == "shop:review"
    assert batch.event_ids == [r["event_id"] for r in raws]
    with pytest.raises(ValidationError):
        EventBatch.validate(CommandCompleted, [{"kind": "x", "event_id": "e", "data": {}}])


@pytest.mark.parametrize("pattern,model", [
    ("core.tool_execution_completed", CommandCompleted),
    ("core.*_started", CommandStarted),
    ("shop.place_order_failed", CommandFailed),
    ("core.conversation_created", ConversationCreated),
    ("core.artifact_created", ArtifactCreated),
    ("core.bundle_installed", BundleInstalled),
    ("core.*", MotetEvent),
    ("shop.order_placed", BundleEvent),
    ("shop.*", BundleEvent),
    ("*", MotetEvent),
])
def test_what_a_handler_of_a_kind_receives(pattern: str, model: type) -> None:
    assert model_for_kind(pattern) is model


def test_only_catalog_and_bundle_events_can_trigger() -> None:
    assert is_triggerable({"kind": "core.tool_execution_completed", "provenance": {"publisher": "core"}})
    assert is_triggerable({"kind": "core.conversation_created"})
    assert is_triggerable({"kind": "shop.order_placed", "provenance": {"publisher": "shop"}})
    assert not is_triggerable({"kind": "crm.order_placed", "provenance": {"publisher": "shop"}})
    for internal in ("reasoning_step", "task_state_changed", "mcp_proxy_health", "core.reasoning_meta"):
        assert not is_triggerable({"kind": internal, "provenance": {"publisher": "core"}})
    assert catalog_model("core.tool_execution_completed", publisher="shop") is None


@pytest.mark.parametrize("kind", ["order_started", "shop.order_completed", "x_failed"])
def test_a_bundle_cannot_publish_a_lifecycle_kind(kind: str) -> None:
    with pytest.raises(PermissionError, match="the platform publishes those"):
        namespaced_kind("shop", kind)


# --- the runtime publishes the catalog events ---


@pytest.fixture()
def bus(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    from motet.core.workers import events

    published: List[Dict[str, Any]] = []
    monkeypatch.setattr(events.global_bus, "publish", lambda event: published.append(dict(event)))
    return published


def test_a_first_registration_announces_the_conversation(bus: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.conversations import registry

    rows: Dict[str, Dict[str, Any]] = {}
    monkeypatch.setattr(registry, "_get_entry_sync", lambda m, t, p, c: rows.get(c))
    monkeypatch.setattr(registry, "_put_entry_sync", lambda m, t, p, entry: rows.__setitem__(entry["id"], entry))

    registry.register_or_touch_conversation_sync("default", "acme", "user-1", "conv-1", title="Hi", agent_id="core.default")
    registry.register_or_touch_conversation_sync("default", "acme", "user-1", "conv-1", title="Hi again")

    assert [e["kind"] for e in bus] == ["core.conversation_created"]
    event = ConversationCreated.model_validate(bus[0])
    assert event.data.conversation_id == "conv-1" and event.data.tenant_id == "acme"
    assert "Hi" not in str(bus[0])  # the title is the person's words, sealed in the registry; never on the bus
    assert event.provenance.publisher == "core" and event.provenance.tenant_id == "acme"
    assert event.provenance.project_id == "default"  # the conversation's project: its handlers run there


def test_an_install_announces_the_bundle(bus: List[Dict[str, Any]]) -> None:
    from motet.core.workers.core_events import BUNDLE_INSTALLED, publish_core_event

    publish_core_event(BUNDLE_INSTALLED, {"bundle_id": "shop", "version": "1.2.0", "publisher": "acme",
                                          "change": "upgrade", "installed_by": "admin"}, tenant_id="acme")
    publish_core_event(BUNDLE_INSTALLED, {"bundle_id": "shop"}, tenant_id="")  # no tenant: nothing
    event = BundleInstalled.model_validate(bus[0])
    assert len(bus) == 1 and event.data.change == "upgrade" and event.data.tenant_id == "acme"
    assert event.provenance.project_id == ""  # about the whole tenant: no project, so default


def test_an_artifact_put_announces_the_artifact(bus: List[Dict[str, Any]]) -> None:
    from motet.core.workers.core_events import announce_artifact_created

    announce_artifact_created("a1", kind="document", content_type="text/plain", size_bytes=10,
                              source_artifact_id=None, metadata={"bundle_id": "shop"}, tenant_id="acme",
                              principal_id="user-1", project_id="sales")
    event = ArtifactCreated.model_validate(bus[0])
    assert event.provenance.project_id == "sales"
    assert event.data.artifact_id == "a1" and event.data.bundle_id == "shop" and event.data.size_bytes == 10
