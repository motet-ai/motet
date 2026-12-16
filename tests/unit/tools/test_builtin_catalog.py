"""
Motet - Built-in Discovery Catalog Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The platform publishes the built-ins as the platform catalog's source
    ``builtin:core`` (dev-ovh 2026-10-18: no worker built the canonical
    catalog on a Firecracker stack, so ``core.tools_search`` found no core
    tool). The descriptors are the ``core.*`` tools, the core workflows (not
    user workflows) and the command types, carrying what the item builders
    read. A publish refreshes every tenant's copy when the source changed,
    does nothing when it did not, defers to the member holding the lock, and
    raises when the apply did not happen (the boot thread retries).

Dependencies:
    - motet.core.tools.builtin_catalog
    - motet.core.tools.catalog_publisher (patched)

Usage:
    pytest tests/unit/tools/test_builtin_catalog.py -q

Notes:
    - Registries, the store and the publisher are stand-ins; no Valkey.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

import motet.core.commands.command_type_registry  # noqa: F401  (in sys.modules for the patch)
from motet.core.tools import builtin_catalog
from motet.core.tools import catalog_publisher as publisher


def _tool(description: str) -> Any:
    return SimpleNamespace(description=description, category="time", keywords=["clock"],
                           tool_schema={"type": "object", "properties": {}})


class _Workflow(SimpleNamespace):
    def is_used_for_tool(self) -> bool:
        return self.tool


class _Store:
    _embedding_dim = 768  # the stack model's dimension, passed to the tenant refresh

    def _resolve_tool_scope_keys(self, registry: Any, name: str) -> List[str]:
        return ["*:*:*:*"]

    _resolve_workflow_scope_keys = _resolve_tool_scope_keys

    def _resolve_command_scope_keys(self, name: str) -> List[str]:
        return ["*:*:*:*"]


@pytest.fixture()
def registries(monkeypatch: pytest.MonkeyPatch) -> Any:
    tools = SimpleNamespace(list_items=lambda: {
        "core.current_time": _tool("The current time"), "mcp.weather.get": _tool("weather"),
        "shop.table_tool": _tool("a bundle's tool")})
    workflows = SimpleNamespace(list_all=lambda: [
        _Workflow(workflow_id="web_research", name="Web research", description="Research the web", tool=True,
                  use_for="tool", metadata={}, keywords=[]),
        _Workflow(workflow_id="internal_only", name="Internal", description="", tool=False, use_for="internal",
                  metadata={}, keywords=[])])
    monkeypatch.setattr("motet.core.workflow.user_catalog.is_user_workflow_id", lambda wid: wid.startswith("user_"))
    # The package exports an object under the module's name, so patch the module itself.
    monkeypatch.setattr(sys.modules["motet.core.commands.command_type_registry"], "command_type_registry",
                        SimpleNamespace(get_all_registrations=lambda: {"core.help": object()}))
    return tools, workflows


def test_the_builtins_are_the_core_tools_workflows_and_commands(registries: Any) -> None:
    tools, workflows = registries
    descriptors = builtin_catalog.builtin_descriptors(_Store(), tools, workflows)
    assert [(d["kind"], d["name"]) for d in descriptors] == [
        ("command", "core.help"), ("tool", "core.current_time"), ("workflow", "web_research")]
    tool = descriptors[1]
    assert tool["description"] == "The current time" and tool["keywords"] == ["clock"]
    # The normalized JSON schema the item builder reads (a registry holds a model class).
    assert tool["schema"] == {"type": "object", "properties": {}, "required": []} and tool["scope_keys"] == ["*:*:*:*"]


def test_a_builtin_whose_scope_lookup_fails_is_left_out(registries: Any) -> None:
    """A failed scope lookup leaves the built-in out instead of publishing it with wildcard scope."""
    tools, workflows = registries

    class _FailingStore(_Store):
        def _resolve_tool_scope_keys(self, registry: Any, name: str) -> Any:
            return None

        def _resolve_command_scope_keys(self, name: str) -> Any:
            return None

    descriptors = builtin_catalog.builtin_descriptors(_FailingStore(), tools, workflows)
    assert [(d["kind"], d["name"]) for d in descriptors] == [("workflow", "web_research")]


@pytest.fixture()
def publish(monkeypatch: pytest.MonkeyPatch, registries: Any) -> Dict[str, Any]:
    state: Dict[str, Any] = {"intent": {}, "persisted": [], "refreshed": 0, "apply": "applied", "lock": True}

    class _Lock:
        def release_sync(self) -> None:
            pass

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda *a, **k: _Lock() if state["lock"] else None)
    monkeypatch.setattr(publisher, "open_discovery_store", lambda scope: _Store())
    monkeypatch.setattr(publisher, "load_source_intent", lambda tenant, sid: state["intent"])
    monkeypatch.setattr(publisher, "sources_missing_from_catalog", lambda tenant, store: {})

    def _persist(**kwargs: Any) -> None:
        state["persisted"].append(kwargs["descriptors"])
        state["intent"] = {"status": "pending", "descriptors": kwargs["descriptors"]}

    def _apply(**kwargs: Any) -> Dict[str, Any]:
        if state["apply"] != "applied":
            return {"status": state["apply"]}
        # The publisher refreshes every tenant after a platform-scope apply.
        state["intent"] = {**state["intent"], "status": "applied"}
        state["refreshed"] += 1
        return {"status": "applied", "tenants_refreshed": 1}

    monkeypatch.setattr(publisher, "persist_source_intent", _persist)
    monkeypatch.setattr(publisher, "apply_source_intent", _apply)
    monkeypatch.setattr("motet.core.tools.tenant_catalog.refresh_tenant_catalogs",
                        lambda **k: state.__setitem__("refreshed", state["refreshed"] + 1) or {"acme": {}})
    state["registries"] = registries
    return state


def test_a_changed_set_is_published_and_an_unchanged_one_only_checks_the_tenant_blobs(
    publish: Dict[str, Any],
) -> None:
    tools, workflows = publish["registries"]
    first = builtin_catalog.publish_builtin_catalog(tools, workflows)
    assert first == {"status": "applied", "descriptors": 3, "tenants_refreshed": 1}
    again = builtin_catalog.publish_builtin_catalog(tools, workflows)
    assert again == {"status": "unchanged", "descriptors": 3, "tenants_refreshed": 1}
    assert len(publish["persisted"]) == 1 and publish["refreshed"] == 2  # nothing re-embedded the second time


def test_another_member_holding_the_lock_or_a_failed_apply(publish: Dict[str, Any]) -> None:
    tools, workflows = publish["registries"]
    publish["lock"] = False
    assert builtin_catalog.publish_builtin_catalog(tools, workflows) == {"status": "held_elsewhere"}
    publish["lock"] = True
    publish["apply"] = "lock_unavailable"
    with pytest.raises(RuntimeError, match="lock_unavailable"):
        builtin_catalog.publish_builtin_catalog(tools, workflows)
    assert publish["refreshed"] == 0


def test_the_platform_worker_registers_its_commands_before_it_publishes_the_catalog() -> None:
    """The publish reads the command registry: started first, it publishes a catalog without the command types."""
    import inspect

    from motet.core.workers import tasks

    boot = inspect.getsource(tasks._create_worker_context)
    registered = boot.index("check_platform_commands(worker_id=worker_id)")
    published = boot.index("publish_builtin_catalog_in_background(stack.tool_registry")
    assert registered < published
