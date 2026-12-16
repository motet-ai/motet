"""
Motet - Bundle Permissions Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    A bundle's manifest declares what its code may reach; it gets nothing
    it does not name beyond its own parts. Covered: the block's parsing and
    lint, the checks by area (names with globs, levels with ``own``,
    ``depends_on`` for another bundle's parts), the mapping of the core
    commands the helpers route through, the artifact store under ``own``,
    the helpers refusing under ``enforce`` and going on under ``log``, the
    catalog carrying the block, and every example bundle's manifest
    parsing clean.

Dependencies:
    - motet_sdk.permissions: the policy
    - motet.core.bundles.permissions: the block a worker reads and the checks
    - motet.core.artifacts.permitted_store: the artifact store a bundle sees
    - motet.core.commands.context: MotetContext and its helpers
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/bundles/test_bundle_permissions.py -q
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from motet_sdk import permissions as policy

from motet.core.bundles import permissions as perms

pytestmark = pytest.mark.unit


@pytest.fixture()
def plugin_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A PLUGIN_ROOT with the manifest of ``sales`` (and an empty one for ``crm``)."""
    from motet.core.bundles import bundle_reload

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    (tmp_path / "sales").mkdir()
    (tmp_path / "sales" / "manifest.yaml").write_text(
        "format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1.0.0'\ndepends_on: [crm]\n"
        "permissions:\n  tools: ['core.web_*', 'mcp.github.*']\n  commands: ['core.create_artifact']\n"
        "  agents: ['core.default']\n  credentials: ['github']\n  memory: read\n  artifacts: own\n"
        "  conversations: own\n  models: infer\n  events: publish\n  schedules: manage\n"
    )
    (tmp_path / "crm").mkdir()
    (tmp_path / "crm" / "manifest.yaml").write_text("format_version: '1'\ntype: tools\nnamespace: crm\nname: crm\nversion: '1.0.0'\n")
    perms._declared_cache.clear()
    monkeypatch.delenv(perms.MODE_ENV, raising=False)
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {"sales.lookup": "sales", "crm.find": "crm", "crm.bot": "crm", "erp.find": "erp",
                              "erp.x": "erp", "erp.bot": "erp"})
    return tmp_path


def _motet(bundle_id: str = "sales", conversation_id: str = "conv-1") -> Any:
    return SimpleNamespace(bundle_id=bundle_id, conversation_id=conversation_id, task_id="t1")


def _refusal(bundle_id: Any, area: str, **kwargs: Any) -> Any:
    """The policy's answer for the block ``bundle_id``'s manifest on this worker declares (what ``require`` asks)."""
    return policy.refusal(bundle_id, area, permissions=perms.declared(bundle_id), **kwargs)


def _command_refusal(motet: Any, command_type: str, data: Any = None) -> Any:
    """The policy's answer for a child command (what ``require_command`` asks)."""
    return policy.command_refusal(motet.bundle_id, command_type, data, permissions=perms.declared(motet.bundle_id),
                                  conversation_id=motet.conversation_id)


# --- the block ---


def test_the_block_parses_names_and_levels_and_names_what_is_wrong() -> None:
    block, problems = policy.parse_permissions({
        "name": "sales", "depends_on": ["crm"],
        "permissions": {"tools": ["core.web_*", "core.web_*", " "], "memory": "read", "schedules": True,
                        "events": False, "artifacts": "loud", "bogus": 1, "agents": "core.default"},
    })
    assert block.tools == ("core.web_*",) and block.memory == "read" and block.schedules == "manage"
    assert block.events == policy.NO_EVENTS and block.artifacts == "none" and block.depends_on == ("crm",)
    assert [p.split(" ")[0] for p in problems] == ["permissions", "permissions.tools", "permissions.agents",
                                                     "permissions.artifacts"]
    assert policy.parse_permissions({"name": "x"}) == (policy.Permissions(), [])
    assert policy.parse_permissions({"name": "x", "permissions": ["tools"]})[1] == [
        "permissions is a mapping of area to names or level"]
    assert policy.declared_permissions_of({"permissions": {"models": "infer"}})["models"] == "infer"


def test_lint_refuses_a_bad_block_and_the_catalog_carries_a_good_one() -> None:
    from motet.core.bundles.bundle_lint import _lint_manifest_permissions
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

    files = {"manifest.yaml": b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1'\npermissions:\n  memory: loud\n  nope: 1\n"}
    messages = [e.message for e in _lint_manifest_permissions(files)]
    assert any("memory is one of" in m for m in messages) and any("unknown area 'nope'" in m for m in messages)
    files = {"manifest.yaml": b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1'\npermissions:\n  tools: ['core.web_search']\n  memory: read\n"}
    assert _lint_manifest_permissions(files) == []
    catalog = _extract_bundle_catalog("sales", files)
    assert catalog["permissions"]["tools"] == ["core.web_search"] and catalog["permissions"]["memory"] == "read"
    assert catalog["permissions"]["artifacts"] == "none"


# --- the checks ---


def test_a_bundle_reaches_what_it_names_its_own_parts_and_its_dependencies(plugin_root: Path) -> None:
    ok = lambda area, **kw: _refusal("sales", area, **kw) is None  # noqa: E731
    assert ok("tools", name="core.web_search") and not ok("tools", name="core.device_file_read")
    assert ok("tools", name="mcp.github.issue_read") and not ok("tools", name="mcp.slack.post")
    assert ok("tools", name="sales.lookup") and ok("tools", name="sales.skill.runner")
    assert ok("tools", name="crm.find") and not ok("tools", name="erp.find")
    assert "not in its manifest's depends_on" in _refusal("sales", "tools", name="erp.find")
    assert ok("commands", name="core.create_artifact") and not ok("commands", name="core.memory_forget")
    assert ok("commands", name="sales.lookup") and ok("commands", name="crm.find") and not ok("commands", name="erp.x")
    assert ok("agents", name="core.default") and ok("agents", name="sales.helper") and ok("agents", name="crm.bot")
    assert not ok("agents", name="erp.bot") and not ok("agents", name="core.subagent")
    assert ok("credentials", name="github") and not ok("credentials", name="openai")
    assert ok("memory", level="read") and not ok("memory", level="read_write")
    assert ok("artifacts", level="read_write", own=True) and not ok("artifacts", level="read")
    assert ok("conversations", level="read_write", own=True) and not ok("conversations", level="read")
    assert ok("models", level="infer") and ok("events", level="publish") and ok("schedules", level="manage")
    # A bundle with no block gets nothing beyond its own.
    assert _refusal("crm", "tools", name="crm.find") is None
    assert "does not declare tools 'core.web_search'" in _refusal("crm", "tools", name="core.web_search")
    assert "declares memory: none" in _refusal("crm", "memory", level="read")
    # Runtime code is never refused; an unknown area or level is.
    assert _refusal(None, "memory", level="read") is None and _refusal("core", "tools", name="x") is None
    assert "unknown permission area" in _refusal("sales", "wallets", name="x")
    assert "unknown level" in _refusal("sales", "memory", level="own")


def test_read_write_covers_every_level_and_read_does_not_write(plugin_root: Path) -> None:
    block = policy.Permissions(memory="read_write", artifacts="read", conversations="read")
    assert policy.refusal("sales", "memory", level="read", permissions=block) is None
    assert policy.refusal("sales", "memory", level="read_write", permissions=block) is None
    assert policy.refusal("sales", "artifacts", level="read", permissions=block) is None
    assert policy.refusal("sales", "artifacts", level="read", own=True, permissions=block) is None
    assert policy.refusal("sales", "artifacts", level="read_write", own=True, permissions=block)
    assert policy.refusal("sales", "conversations", level="read_write", permissions=block)


def test_the_core_commands_the_helpers_route_through_are_judged_by_what_they_reach(plugin_root: Path) -> None:
    motet = _motet()
    ok = lambda ct, data=None: _command_refusal(motet, ct, data) is None  # noqa: E731
    assert ok("core.agent_turn", {"agent_id": "core.default"}) and not ok("core.agent_turn", {"agent_id": "erp.bot"})
    assert ok("core.model_inference") and ok("core.model_stream")
    assert ok("core.tool_execution", SimpleNamespace(tool_name="core.web_search"))
    assert not ok("core.tool_execution", SimpleNamespace(tool_name="core.device_file_read"))
    assert not ok("core.workflow_execution", {"workflow_id": "research"})
    assert ok("core.memory_recall") and not ok("core.memory_store")
    assert ok("core.conversation_get", {"conversation_id": "conv-1"})
    assert not ok("core.conversation_get", {"conversation_id": "conv-2"})
    assert ok("core.conversation_clear", {"conversation_id": "conv-1"}) and not ok("core.conversation_register")
    assert not ok("core.conversations_list")
    assert ok("core.schedule") and ok("core.create_artifact") and not ok("core.prepare_artifact_index")
    # The metadata surfaces a bundle worker asks a standard worker for are free.
    assert all(ok(c) for c in ("core.agent_list", "core.model_list", "core.workflow_list", "core.tool_list"))
    assert ok("sales.lookup") and ok("crm.find") and not ok("erp.find")
    assert _command_refusal(_motet(bundle_id=None), "core.memory_forget") is None
    # The checks never refuse runtime code.
    perms.require(_motet(bundle_id=None), "memory", level="read_write")
    perms.require_command(_motet(bundle_id="core"), "core.memory_forget")


def test_composition_refuses_a_child_the_bundle_may_not_send(plugin_root: Path, monkeypatch) -> None:
    from motet.core.commands.context import MotetContext

    motet = MotetContext(command_instance=None, worker_context={}, task_id="t1", conversation_id="conv-1",
                         tenant_id="acme", principal_id="u1", project_id="prod", bundle_id="sales")
    handle = SimpleNamespace(__command_type__="core.memory_forget")
    with pytest.raises(perms.BundlePermissionRefused, match="memory read_write"):
        motet._permit_children(handle, None)
    with pytest.raises(perms.BundlePermissionRefused, match="depends_on"):
        motet._permit_children([(SimpleNamespace(__command_type__="erp.find"), {})])
    motet._permit_children(SimpleNamespace(__command_type__="core.create_artifact"), None)
    motet._permit_children([(SimpleNamespace(__command_type__="crm.find"), {})])
    # Under log mode the call goes on and is logged.
    monkeypatch.setenv(perms.MODE_ENV, "log")
    motet._permit_children(handle, None)


def test_the_helpers_refuse_before_they_reach(plugin_root: Path) -> None:
    from motet.core.commands.context import MotetContext

    class _Vault:
        def get_credential(self, key, *a, **k):
            return {"key": key}

        def get_api_key(self, name, *a, **k):
            return "k"

    class _Manager:
        pass

    motet = MotetContext(command_instance=None, worker_context={"vault_client": _Vault(), "memory_manager": _Manager(),
                                                                 "event_bus": SimpleNamespace(publish=lambda e: None)},
                         task_id="", conversation_id="conv-1", tenant_id="acme", principal_id="u1", project_id="prod",
                         bundle_id="sales")
    assert motet.vault.get_shared_credential("github") == {"key": "github"}
    assert motet.vault.get_credential("cursor") == {"key": "bundle:sales:cursor"}  # its own space: no declaration
    with pytest.raises(perms.BundlePermissionRefused, match="credentials 'weather'"):
        motet.vault.get_api_key("weather")
    with pytest.raises(perms.BundlePermissionRefused, match="memory read_write"):
        motet.memory.store("x")
    motet.publish_event({"kind": "sales_event", "source": "sales", "data": {}})
    tools = SimpleNamespace(get=lambda n: None, list_items=lambda: {})
    motet._worker_context["tool_registry"] = tools
    with pytest.raises(perms.BundlePermissionRefused, match="tools 'core.device_file_read'"):
        motet.tools.execute("core.device_file_read", {})


def test_the_artifact_store_under_own_reaches_only_what_the_bundle_stored(plugin_root: Path) -> None:
    from motet.core.artifacts.permitted_store import PermittedArtifactStore

    class _Store:
        def __init__(self) -> None:
            self.rows: Dict[str, Any] = {}
            self.tenant_id, self.principal_id, self.project_id = "acme", "u1", "prod"

        def put(self, payload, content_type="application/json", metadata=None, **kw):
            artifact_id = f"a{len(self.rows) + 1}"
            self.rows[artifact_id] = SimpleNamespace(id=artifact_id, metadata=dict(metadata or {}), payload=payload)
            return artifact_id

        def get_metadata(self, artifact_id):
            return self.rows.get(artifact_id)

        def get(self, artifact_id):
            return self.rows[artifact_id].payload

        def delete(self, artifact_id):
            return self.rows.pop(artifact_id, None) is not None

        def list(self, **kw):
            return list(self.rows.values())

    inner = _Store()
    theirs = inner.put(b"theirs", metadata={"bundle_id": "crm"})
    store = PermittedArtifactStore(inner, _motet())
    mine = store.put(b"mine")
    assert inner.rows[mine].metadata["bundle_id"] == "sales"
    assert store.get(mine) == b"mine" and [r.id for r in store.list()] == [mine]
    with pytest.raises(perms.BundlePermissionRefused, match="artifacts read"):
        store.get(theirs)
    with pytest.raises(perms.BundlePermissionRefused):
        store.delete(theirs)
    assert store.delete(mine) is True
    # No block: nothing, not even a put.
    with pytest.raises(perms.BundlePermissionRefused, match="declares artifacts: none"):
        PermittedArtifactStore(inner, _motet("crm")).put(b"x")


def test_every_example_bundle_declares_a_block_that_parses_clean() -> None:
    import yaml

    roots = [*Path("motet-sdk/examples/bundles").glob("*/manifest.yaml"),
             *(p for p in Path("tests/bundles").glob("*/manifest.yaml") if p.parent.name != "bad-lint")]
    assert len(roots) >= 20
    for path in roots:
        manifest = yaml.safe_load(path.read_text())
        # Only a tools bundle has code to hold to a block.
        assert manifest.get("type") != "tools" or "permissions" in manifest, f"{path} declares no permissions block"
        block, problems = policy.parse_permissions(manifest)
        assert problems == [], f"{path}: {problems}"
