"""
Motet - Bundle Loading Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Unit tests for bundle_reload.py covering:
    - _load_bundle_workflows: YAML workflow loading and namespacing
    - _unregister_bundle_workflows / _unregister_bundle_agents: cleanup on unload
    - _load_bundle in declarative mode (every worker but the bundle's own seat):
      config, agents, skills and workflows load from the tree; a bundle that
      ships commands/ or tools/ registers command and tool proxies from its
      catalog's ``hosted_descriptors`` and never imports its modules; a bundle
      without code registers no proxies and reads no catalog
    - _extract_bundle_catalog: AST catalog extraction (bundle_catalog.py),
      safe on a syntax error
    - _prune_stale_bundle_registrations and the sync's missing-package error

    Uses committed bundle sources from tests/bundles/ and motet-sdk/examples/bundles/.
    All tests are pure unit tests — no Docker, Redis, or network required.

Dependencies:
    - pytest: test framework
    - pathlib: bundle directory paths
    - motet.core.bundles.bundle_reload: system under test
    - motet.core.bundles.bundle_catalog: _extract_bundle_catalog, _get_catalog (patched)
    - motet.core.bundles.hosted_proxies: is_hosted_proxy

Usage:
    pytest tests/unit/test_bundle_loading.py -v

Notes:
    - Bundle sources live in tests/bundles/{calculator,bad-lint,agent-configured}
      and motet-sdk/examples/bundles/hello-world; minimal skill bundles are built in-memory.
    - Each test that calls _load_bundle() copies the source into a fresh temp dir.
    - ``catalog_descriptors`` patches ``bundle_catalog._get_catalog`` so a
      declarative load of a bundle with code reads the descriptors a test
      sets, at the version it loads.
    - The isolate_registries fixture snapshots and restores registries around
      every test to prevent state bleed between tests. It registers the core
      commands before the snapshot so a builtin module first imported inside a
      test is not dropped from the registry by the restore, and stops any
      bundle process a seat-mode load started. Other bundle test modules
      import this fixture for the same isolation.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

import pytest

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).parent.parent.parent
BUNDLES_DIR = REPO_ROOT / "tests" / "bundles"
SDK_EXAMPLES_BUNDLES_DIR = REPO_ROOT / "motet-sdk" / "examples" / "bundles"

HELLO_WORLD_DIR = SDK_EXAMPLES_BUNDLES_DIR / "hello-world"
CALCULATOR_DIR = BUNDLES_DIR / "calculator"
CALCULATOR_TOOLS_DIR = BUNDLES_DIR / "calculator-tools"
AGENT_CONFIGURED_DIR = BUNDLES_DIR / "agent-configured"
BAD_LINT_DIR = BUNDLES_DIR / "bad-lint"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_temp_bundle_dir(bundle_id: str, bundle_src: Path) -> Path:
    """
    Copy bundle sources into a fresh temp directory.

    Returns bundle_dir (the directory that contains manifest.yaml, commands/, etc.).
    Caller is responsible for cleanup.
    """
    tmp = Path(tempfile.mkdtemp(prefix=f"imf_test_{bundle_id}_"))
    bundle_dir = tmp / bundle_id
    shutil.copytree(bundle_src, bundle_dir)
    return bundle_dir


def _cleanup_sys_modules(bundle_id: str) -> None:
    """Remove any bundle.{bundle_id}.* entries from sys.modules."""
    prefix = f"bundle.{bundle_id}."
    stale = [k for k in list(sys.modules) if k.startswith(prefix)]
    for k in stale:
        del sys.modules[k]


def _bundle_files(bundle_dir: Path) -> Dict[str, bytes]:
    """
    Read all files from a bundle directory as {relative_path: bytes}.
    Excludes __pycache__ entries — mirrors what deploy.py receives from the tar archive.
    """
    files: Dict[str, bytes] = {}
    for f in bundle_dir.rglob("*"):
        if f.is_file() and "__pycache__" not in f.parts:
            rel = str(f.relative_to(bundle_dir))
            files[rel] = f.read_bytes()
    return files


def _make_minimal_bundle_with_skill(bundle_id: str) -> Path:
    """
    Create a tiny bundle tree with ``skills/<name>/SKILL.md`` and ``agents/agents.yaml``.

    Parent directory is a temp root; caller should ``shutil.rmtree(bundle_dir.parent)``.
    """
    tmp_root = Path(tempfile.mkdtemp(prefix=f"imf_skill_bundle_{bundle_id}_"))
    bundle_dir = tmp_root / bundle_id
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "manifest.yaml").write_text(
        "\n".join(
            [
                'format_version: "1"',
                "type: skills",
                f'namespace: "{bundle_id}"',
                f'name: "{bundle_id}"',
                'version: "0.0.1"',
                'description: "unit test bundle with one skill"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    greet = bundle_dir / "skills" / "greet"
    greet.mkdir(parents=True)
    (greet / "SKILL.md").write_text(
        "\n".join(
            [
                "---",
                "name: greet",
                "description: When the user says hello or wants a greeting.",
                "---",
                "",
                "## Guidance",
                "Respond warmly.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    agents_dir = bundle_dir / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "agents.yaml").write_text(
        "\n".join(
            [
                "agents:",
                '  - agent_id: "demo"',
                '    aliases: ["d"]',
                '    display_name: "Demo"',
                '    description: "Agent with skill allowlist"',
                '    allowed_roles: ["*"]',
                '    system_prompt: "You help users."',
                "    tool_filter:",
                '      mode: "discovery"',
                "    skill_ids:",
                f'      - "{bundle_id}.greet"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return bundle_dir


def _write_agents_config(bundle_dir: Path, *, agent_id: str = "assistant") -> None:
    """Write a minimal agents/agents.yaml for bundle agent registration tests."""
    agents_dir = bundle_dir / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "agents.yaml").write_text(
        "\n".join(
            [
                "agents:",
                f'  - agent_id: "{agent_id}"',
                '    aliases: ["helper"]',
                '    display_name: "Bundle Assistant"',
                '    description: "Test agent from bundle config"',
                '    system_prompt: "You are a bundle assistant."',
                "    tool_filter:",
                '      mode: "discovery"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolate_registries():
    """
    Snapshot and restore command_type_registry, tool_registry, WorkflowRegistry,
    AgentConfigRegistry and SkillRegistry before/after each test so tests
    don't bleed.

    The core commands are registered before the snapshot. A test that imports a
    builtin command module for the first time in the process would otherwise
    register its commands after the snapshot, the restore would drop them, and
    the cached module would never register them again — a later test in the
    same process then finds ``core.tool_execution`` missing.
    """
    from motet.core.commands.command_type_registry import (
        command_type_registry,
    )
    from motet.core.commands.distributed import DistributedCommand
    from motet.core.workflow import WorkflowRegistry
    from motet.core.tools import registry as tool_registry
    from motet.core.agents import get_agent_registry
    from motet.core.skills import get_skill_registry

    DistributedCommand._ensure_commands_registered()
    # A seat-mode load starts a real bundle process: a plain one, on a short
    # socket path of its own (an AF_UNIX path is at most 108 bytes).
    process_socket_dir = tempfile.mkdtemp(prefix="mbp-", dir=tempfile.gettempdir())
    process_env = {
        "MOTET_BUNDLE_PROCESS_LAUNCHER": "plain",
        "MOTET_BUNDLE_PROCESS_SOCKET_DIR": process_socket_dir,
        "MOTET_BUNDLE_PROCESS_PYTHONPATH": str(Path(__import__("motet_sdk").__file__).resolve().parents[1]),
    }
    previous_env = {k: os.environ.get(k) for k in process_env}
    os.environ.update(process_env)

    _ctr = cast(Any, command_type_registry)
    # CommandTypeRegistry is a ScopedRegistry (#61): snapshot _entries (+ domain maps).
    with _ctr._lock:
        orig_command_entries = dict(_ctr._entries)
        orig_command_versions = {k: dict(v) for k, v in _ctr._versions.items()}
        orig_command_stats = dict(_ctr._stats)
    orig_tool_entries = list(tool_registry.list_entries())
    orig_workflow_entries = list(WorkflowRegistry._registry.list_entries())
    agent_registry = get_agent_registry()
    orig_agent_entries = list(agent_registry.list_entries())
    orig_aliases = dict(agent_registry._aliases)
    orig_aliases_by_qid = {k: set(v) for k, v in agent_registry._aliases_by_qid.items()}

    skill_registry = get_skill_registry()
    with skill_registry._lock:
        orig_skill_by_id = dict(skill_registry._by_id)

    try:
        yield
    finally:
        with _ctr._lock:
            _ctr._entries.clear()
            _ctr._entries.update(orig_command_entries)
            _ctr._versions.clear()
            _ctr._versions.update(orig_command_versions)
            _ctr._stats.clear()
            _ctr._stats.update(orig_command_stats)
        for tool_name in list(tool_registry.list_items().keys()):
            tool_registry.unregister(tool_name)
        for entry in orig_tool_entries:
            rt = entry.item
            rt_data = rt.model_dump()
            name = rt_data.pop("name")
            description = rt_data.pop("description")
            func = rt_data.pop("func")
            tool_registry.register(
                name=name,
                description=description,
                func=func,
                scope=entry.scope,
                **rt_data,
            )
        for workflow in list(WorkflowRegistry.list_all()):
            WorkflowRegistry.unregister(workflow.workflow_id)
        for entry in orig_workflow_entries:
            WorkflowRegistry.register(entry.item, scope=entry.scope)
        agent_registry._entries.clear()
        for entry in orig_agent_entries:
            agent_registry._entries[entry.key] = entry
        agent_registry._aliases.clear()
        agent_registry._aliases.update(orig_aliases)
        agent_registry._aliases_by_qid.clear()
        agent_registry._aliases_by_qid.update(orig_aliases_by_qid)

        with skill_registry._lock:
            skill_registry._by_id.clear()
            skill_registry._by_id.update(orig_skill_by_id)

        # A seat-mode load started a bundle process: stop it with the registrations.
        from motet.core.bundles.process.manager import reset_for_tests as _stop_bundle_processes

        _stop_bundle_processes()
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(process_socket_dir, ignore_errors=True)


class _CatalogDescriptors:
    """The catalog a patched ``_get_catalog`` returns, and every bundle it was asked for."""

    def __init__(self) -> None:
        self.by_bundle: Dict[str, Dict[str, Any]] = {}
        self.reads: List[str] = []

    def set(self, bundle_id: str, version: str, descriptors: List[Dict[str, Any]]) -> None:
        self.by_bundle[bundle_id] = {"bundle_version": version, "hosted_descriptors": descriptors}

    def get(self, _redis: Any, bundle_id: str, owner: Optional[str] = None) -> Optional[Dict[str, Any]]:
        self.reads.append(bundle_id)
        return self.by_bundle.get(bundle_id)


@pytest.fixture
def catalog_descriptors(monkeypatch: pytest.MonkeyPatch) -> _CatalogDescriptors:
    """Serve the catalog a declarative load reads from this object instead of Valkey."""
    from motet.core.bundles import bundle_catalog
    from motet.core.distributed import redis_manager

    catalogs = _CatalogDescriptors()
    monkeypatch.setattr(bundle_catalog, "_get_catalog", catalogs.get)
    monkeypatch.setattr(redis_manager, "get_sync_redis_client", lambda *_a, **_k: object())
    return catalogs


VERSION = "v-test"

CALCULATOR_DESCRIPTORS: List[Dict[str, Any]] = [
    {
        "kind": "command",
        "name": "calculator.calculate",
        "description": "Perform a simple arithmetic operation.",
        "schema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}},
        "timeout_seconds": 30,
    },
    {
        "kind": "tool",
        "name": "calculator.math_tool",
        "description": "Arithmetic on two numbers.",
        "schema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}},
    },
]

HELLO_WORLD_DESCRIPTORS: List[Dict[str, Any]] = [
    {"kind": "command", "name": "hello-world.hello_world", "description": "Return a greeting.",
     "schema": {"type": "object", "properties": {"name": {"type": "string"}}}},
    {"kind": "tool", "name": "hello-world.hello_world_tool", "description": "Greet someone.",
     "schema": {"type": "object", "properties": {"name": {"type": "string"}}}},
]


# ---------------------------------------------------------------------------
# Tests: _load_bundle_workflows
# ---------------------------------------------------------------------------


class TestLoadBundleWorkflows:
    def test_calculator_workflow_registered(self):
        """calculator bundle: multi_step_calc.yaml registers as calculator.multi_step_calc."""
        from motet.core.bundles.bundle_reload import (
            _load_bundle_workflows,
        )
        from motet.core.workflow import WorkflowRegistry

        workflows_dir = CALCULATOR_DIR / "workflows"
        registered = _load_bundle_workflows("calculator", workflows_dir, "calculator")

        assert "calculator.multi_step_calc" in registered
        wf = WorkflowRegistry.get("calculator.multi_step_calc")
        assert wf is not None
        assert wf.workflow_id == "calculator.multi_step_calc"

    def test_workflow_steps_loaded(self):
        """calculator.multi_step_calc has add_step and multiply_step."""
        from motet.core.bundles.bundle_reload import (
            _load_bundle_workflows,
        )
        from motet.core.workflow import WorkflowRegistry

        _load_bundle_workflows("calculator", CALCULATOR_DIR / "workflows", "calculator")
        wf = WorkflowRegistry.get("calculator.multi_step_calc")
        assert wf is not None
        assert "add_step" in wf.steps
        assert "multiply_step" in wf.steps

    def test_workflow_step_multiply_depends_on_add(self):
        """multiply_step depends on add_step."""
        from motet.core.bundles.bundle_reload import (
            _load_bundle_workflows,
        )
        from motet.core.workflow import WorkflowRegistry

        _load_bundle_workflows("calculator", CALCULATOR_DIR / "workflows", "calculator")
        wf = WorkflowRegistry.get("calculator.multi_step_calc")
        assert wf is not None
        multiply = wf.steps["multiply_step"]
        assert "add_step" in (multiply.dependencies or [])

    def test_hello_world_no_workflows_dir_returns_empty(self):
        """hello-world bundle has no workflows/ dir — returns empty list without raising."""
        from motet.core.bundles.bundle_reload import (
            _load_bundle_workflows,
        )

        # hello-world has no workflows/ directory
        workflows_dir = HELLO_WORLD_DIR / "workflows"
        registered = _load_bundle_workflows("hello-world", workflows_dir, "hello-world")
        assert registered == []

    def test_workflow_id_namespaced_not_bare(self):
        """Workflows register under 'bundle_id.workflow_id', NOT the bare YAML workflow_id."""
        from motet.core.bundles.bundle_reload import (
            _load_bundle_workflows,
        )
        from motet.core.workflow import WorkflowRegistry

        _load_bundle_workflows("calculator", CALCULATOR_DIR / "workflows", "calculator")

        assert WorkflowRegistry.get("multi_step_calc") is None
        assert WorkflowRegistry.get("calculator.multi_step_calc") is not None

    def test_nonexistent_dir_returns_empty(self):
        """Completely nonexistent workflows dir returns empty list without raising."""
        from motet.core.bundles.bundle_reload import (
            _load_bundle_workflows,
        )

        result = _load_bundle_workflows(
            "nonexistent", Path("/tmp/__does_not_exist__/workflows"), "nonexistent"
        )
        assert result == []


# ---------------------------------------------------------------------------
# Tests: _unregister_bundle_workflows
# ---------------------------------------------------------------------------


class TestUnregisterBundleWorkflows:
    def test_unregister_removes_workflow(self):
        """Workflow registered by _load_bundle_workflows is removed by _unregister."""
        from motet.core.bundles.bundle_reload import (
            _load_bundle_workflows,
            _unregister_bundle_workflows,
        )
        from motet.core.workflow import WorkflowRegistry

        _load_bundle_workflows("calculator", CALCULATOR_DIR / "workflows", "calculator")
        assert WorkflowRegistry.get("calculator.multi_step_calc") is not None

        _unregister_bundle_workflows("calculator")
        assert WorkflowRegistry.get("calculator.multi_step_calc") is None

    def test_unregister_noop_for_unknown_bundle(self):
        """Unregistering a bundle that never loaded is a no-op (no exception raised)."""
        from motet.core.bundles.bundle_reload import (
            _unregister_bundle_workflows,
        )

        _unregister_bundle_workflows("no-such-bundle")  # must not raise

    def test_unregister_leaves_other_workflows_untouched(self):
        """Unregistering 'calculator' does not remove workflows from other bundles."""
        from motet.core.bundles.bundle_reload import (
            _load_bundle_workflows,
            _unregister_bundle_workflows,
        )
        from motet.core.workflow import Workflow, WorkflowRegistry

        # Register a standalone workflow from a different bundle
        dummy = Workflow(
            workflow_id="other-bundle.my_wf",
            name="Dummy",
            description="Dummy workflow for test isolation",
        )
        WorkflowRegistry.register(dummy)

        _load_bundle_workflows("calculator", CALCULATOR_DIR / "workflows", "calculator")
        _unregister_bundle_workflows("calculator")

        # The other bundle's workflow must survive
        assert WorkflowRegistry.get("other-bundle.my_wf") is not None
        assert WorkflowRegistry.get("calculator.multi_step_calc") is None


class TestUnregisterBundleAgents:
    def test_unregister_removes_bundle_agents_only(self):
        """_unregister_bundle_agents removes bundle-scoped agents without touching core agents."""
        from motet.core.agents import AgentConfig, get_agent_registry
        from motet.core.bundles.bundle_reload import _unregister_bundle_agents

        registry = get_agent_registry()
        registry.register_agent(
            AgentConfig(
                agent_id="assistant",
                display_name="Bundle Assistant",
                description="test",
                system_prompt="test",
                bundle_id="hello-world",
                namespace="hello-world",
            )
        )
        assert registry.get("hello-world.assistant") is not None
        assert registry.get("core.default") is not None

        _unregister_bundle_agents("hello-world")

        assert registry.get("hello-world.assistant") is None
        assert registry.get("core.default") is not None


# ---------------------------------------------------------------------------
# Tests: _load_bundle (full load order)
# ---------------------------------------------------------------------------


class TestLoadBundle:
    def test_calculator_result_includes_workflow_key(self, catalog_descriptors: _CatalogDescriptors) -> None:
        """_load_bundle returns a 'workflows' key in result for the calculator app bundle."""
        from motet.core.bundles.bundle_reload import _load_bundle

        bundle_dir = _make_temp_bundle_dir("calculator", CALCULATOR_DIR)
        try:
            result = _load_bundle("calculator", bundle_dir, None, bundle_version=VERSION)
            assert "workflows" in result
            assert "calculator.multi_step_calc" in result["workflows"]
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_hello_world_workflows_empty(self, catalog_descriptors: _CatalogDescriptors) -> None:
        """_load_bundle on hello-world bundle returns empty workflows list."""
        from motet.core.bundles.bundle_reload import _load_bundle

        catalog_descriptors.set("hello-world", VERSION, HELLO_WORLD_DESCRIPTORS)
        bundle_dir = _make_temp_bundle_dir("hello-world", HELLO_WORLD_DIR)
        try:
            result = _load_bundle("hello-world", bundle_dir, None, bundle_version=VERSION)
            assert result["workflows"] == []
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_hello_world_command_and_tool_register_as_proxies(
        self, catalog_descriptors: _CatalogDescriptors
    ) -> None:
        """hello-world's command and tool register from the catalog descriptors, as proxies."""
        from motet.core.bundles.bundle_reload import _load_bundle
        from motet.core.bundles.hosted_proxies import is_hosted_proxy
        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.tools import registry as tool_registry

        catalog_descriptors.set("hello-world", VERSION, HELLO_WORLD_DESCRIPTORS)
        bundle_dir = _make_temp_bundle_dir("hello-world", HELLO_WORLD_DIR)
        try:
            result = _load_bundle("hello-world", bundle_dir, None, bundle_version=VERSION)
            assert result["commands"] == ["hello-world.hello_world"]
            assert result["tools"] == ["hello-world.hello_world_tool"]
            assert is_hosted_proxy(command_type_registry.get("hello-world.hello_world").implementation)
            assert "hello-world.hello_world_tool" in tool_registry.get_all_tool_names()
            assert catalog_descriptors.reads == ["hello-world"]
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_calculator_command_and_tool_register_as_proxies(
        self, catalog_descriptors: _CatalogDescriptors
    ) -> None:
        """calculator.calculate and calculator.math_tool register from the catalog descriptors."""
        from motet.core.bundles.bundle_reload import _load_bundle
        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.tools import registry as tool_registry

        catalog_descriptors.set("calculator-tools", VERSION, CALCULATOR_DESCRIPTORS)
        bundle_dir = _make_temp_bundle_dir("calculator-tools", CALCULATOR_TOOLS_DIR)
        try:
            result = _load_bundle("calculator-tools", bundle_dir, None, bundle_version=VERSION)
            assert result["commands"] == ["calculator.calculate"]
            assert command_type_registry.is_registered("calculator.calculate")
            assert "calculator.math_tool" in tool_registry.get_all_tool_names()
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_calculator_tool_reported_on_redeploy(self, catalog_descriptors: _CatalogDescriptors) -> None:
        """A second load of the same version still reports the unchanged tool in loaded['tools']."""
        from motet.core.bundles.bundle_reload import _load_bundle
        from motet.core.tools import registry as tool_registry

        catalog_descriptors.set("calculator-tools", VERSION, CALCULATOR_DESCRIPTORS)
        bundle_dir = _make_temp_bundle_dir("calculator-tools", CALCULATOR_TOOLS_DIR)
        try:
            first = _load_bundle("calculator-tools", bundle_dir, None, bundle_version=VERSION)
            assert "calculator.math_tool" in first["tools"]

            second = _load_bundle("calculator-tools", bundle_dir, None, bundle_version=VERSION)
            assert "calculator.math_tool" in second["tools"]
            assert "calculator.math_tool" in tool_registry.get_all_tool_names()
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_calculator_workflow_in_registry_after_load(self, catalog_descriptors: _CatalogDescriptors) -> None:
        """After _load_bundle of the calculator app bundle, calculator.multi_step_calc is in WorkflowRegistry."""
        from motet.core.bundles.bundle_reload import _load_bundle
        from motet.core.workflow import WorkflowRegistry

        bundle_dir = _make_temp_bundle_dir("calculator", CALCULATOR_DIR)
        try:
            _load_bundle("calculator", bundle_dir, None, bundle_version=VERSION)
            assert WorkflowRegistry.get("calculator.multi_step_calc") is not None
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_result_has_all_expected_keys(self, catalog_descriptors: _CatalogDescriptors) -> None:
        """_load_bundle result always contains commands/tools/workflows/agents/skills keys."""
        from motet.core.bundles.bundle_reload import _load_bundle

        catalog_descriptors.set("calculator-tools", VERSION, CALCULATOR_DESCRIPTORS)
        bundle_dir = _make_temp_bundle_dir("calculator-tools", CALCULATOR_TOOLS_DIR)
        try:
            result = _load_bundle("calculator-tools", bundle_dir, None, bundle_version=VERSION)
            assert set(result) == {"commands", "tools", "workflows", "agents", "skills", "models"}
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_a_bundle_with_code_never_imports_its_modules(
        self, catalog_descriptors: _CatalogDescriptors, tmp_path: Path
    ) -> None:
        """A command module that raises on import loads anyway: proxies come from the descriptors."""
        from motet.core.bundles.bundle_reload import _load_bundle
        from motet.core.bundles.hosted_proxies import is_hosted_proxy
        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.tools import registry as tool_registry

        bundle_id = "no-import-demo"
        bundle_dir = tmp_path / bundle_id
        (bundle_dir / "commands").mkdir(parents=True)
        (bundle_dir / "tools").mkdir()
        (bundle_dir / "manifest.yaml").write_text(
            f'format_version: "1"\ntype: tools\nnamespace: "{bundle_id}"\nname: "{bundle_id}"\nversion: "0.0.1"\ndescription: "never imported"\n',
            encoding="utf-8",
        )
        (bundle_dir / "commands" / "boom.py").write_text(
            'raise RuntimeError("a worker imported bundle code")\n', encoding="utf-8"
        )
        (bundle_dir / "tools" / "boom_tool.py").write_text(
            'raise RuntimeError("a worker imported bundle code")\n', encoding="utf-8"
        )
        catalog_descriptors.set(bundle_id, VERSION, [
            {"kind": "command", "name": f"{bundle_id}.boom", "schema": {"type": "object"}},
            {"kind": "tool", "name": f"{bundle_id}.boom_tool", "schema": {"type": "object"}},
        ])

        result = _load_bundle(bundle_id, bundle_dir, None, bundle_version=VERSION)

        assert result["commands"] == [f"{bundle_id}.boom"]
        assert result["tools"] == [f"{bundle_id}.boom_tool"]
        assert is_hosted_proxy(command_type_registry.get(f"{bundle_id}.boom").implementation)
        assert f"{bundle_id}.boom_tool" in tool_registry.get_all_tool_names()
        assert [k for k in sys.modules if k.startswith(f"bundle.{bundle_id}")] == []

    def test_a_bundle_with_code_and_no_descriptors_for_its_version_fails_the_load(
        self, catalog_descriptors: _CatalogDescriptors
    ) -> None:
        """The catalog's descriptors are for another version: the load raises, naming the bundle."""
        from motet.core.bundles.bundle_reload import _load_bundle

        catalog_descriptors.set("calculator-tools", "an-older-version", CALCULATOR_DESCRIPTORS)
        bundle_dir = _make_temp_bundle_dir("calculator-tools", CALCULATOR_TOOLS_DIR)
        try:
            with pytest.raises(RuntimeError, match="hosted bundle 'calculator-tools'.*no descriptors"):
                _load_bundle("calculator-tools", bundle_dir, None, bundle_version=VERSION)
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_a_bundle_without_code_registers_no_proxies_and_reads_no_catalog(
        self, catalog_descriptors: _CatalogDescriptors
    ) -> None:
        """agents/agents.yaml entries register under the bundle namespace; nothing reads the catalog."""
        from motet.core.agents import get_agent_registry
        from motet.core.bundles.bundle_reload import _load_bundle

        bundle_dir = _make_temp_bundle_dir("agent-configured", AGENT_CONFIGURED_DIR)
        try:
            result = _load_bundle("agent-configured", bundle_dir, None, bundle_version=VERSION)

            assert result["commands"] == []
            assert result["tools"] == []
            assert catalog_descriptors.reads == []
            assert "agent-configured.support" in result["agents"]
            cfg = get_agent_registry().get("agent-configured.support")
            assert cfg is not None
            assert cfg.bundle_id == "agent-configured"
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_load_bundle_registers_skills_and_agent_skill_ids(self) -> None:
        """skills/ + agents.yaml skill_ids load into registries with bundle_version."""
        from motet.core.agents import get_agent_registry
        from motet.core.bundles.bundle_reload import _load_bundle
        from motet.core.skills import get_skill_registry

        bundle_id = "skill-load-mini"
        bundle_dir = _make_minimal_bundle_with_skill(bundle_id)
        try:
            result = _load_bundle(bundle_id, bundle_dir, None, bundle_version="vers-sha")
            assert f"{bundle_id}.greet" in result["skills"]

            rec = get_skill_registry().get(f"{bundle_id}.greet")
            assert rec is not None
            assert rec.bundle_version == "vers-sha"
            assert rec.skill_md_path.is_file()

            cfg = get_agent_registry().get(f"{bundle_id}.demo")
            assert cfg is not None
            assert cfg.skill_ids == [f"{bundle_id}.greet"]
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)


# ---------------------------------------------------------------------------
# Tests: _extract_bundle_catalog (deploy.py)
# ---------------------------------------------------------------------------


class TestExtractBundleCatalog:
    def test_hello_world_catalog_has_command(self):
        """hello-world catalog contains hello-world.hello_world command."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("hello-world", _bundle_files(HELLO_WORLD_DIR))
        assert "hello-world.hello_world" in catalog["commands"]

    def test_hello_world_catalog_has_tool(self):
        """hello-world catalog contains hello-world.hello_world_tool."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("hello-world", _bundle_files(HELLO_WORLD_DIR))
        assert "hello-world.hello_world_tool" in catalog["tools"]

    def test_hello_world_catalog_has_no_workflows(self):
        """hello-world catalog has an empty workflows list (no workflows/ dir)."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("hello-world", _bundle_files(HELLO_WORLD_DIR))
        assert catalog.get("workflows", []) == []

    def test_calculator_catalog_has_command(self):
        """calculator catalog contains calculator.calculate command."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("calculator-tools", _bundle_files(CALCULATOR_TOOLS_DIR))
        assert "calculator.calculate" in catalog["commands"]

    def test_calculator_catalog_has_tool(self):
        """calculator catalog contains calculator.math_tool."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("calculator-tools", _bundle_files(CALCULATOR_TOOLS_DIR))
        assert "calculator.math_tool" in catalog["tools"]

    def test_calculator_catalog_has_workflow(self):
        """calculator catalog contains calculator.multi_step_calc workflow."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("calculator", _bundle_files(CALCULATOR_DIR))
        assert "calculator.multi_step_calc" in catalog.get("workflows", [])

    def test_bad_lint_catalog_has_no_commands(self):
        """bad-lint catalog: syntax error in commands/*.py produces no command entries."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("bad-lint", _bundle_files(BAD_LINT_DIR))
        assert catalog["commands"] == []

    def test_catalog_bundle_id_field(self):
        """Catalog always carries the correct bundle_id field."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("hello-world", _bundle_files(HELLO_WORLD_DIR))
        assert catalog["bundle_id"] == "hello-world"

    def test_catalog_has_all_required_keys(self):
        """Catalog always has commands, tools, workflows, agents, mcp_servers, model_ids, bundle_id."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        catalog = _extract_bundle_catalog("hello-world", _bundle_files(HELLO_WORLD_DIR))
        for key in (
            "commands",
            "tools",
            "workflows",
            "agents",
            "mcp_servers",
            "model_ids",
            "bundle_id",
            "skills",
        ):
            assert key in catalog, f"Missing key: {key}"

    def test_catalog_reads_only_motet_decorators(self):
        """@motet.command and @motet.tool name commands and tools; a bare @tool or registry.register does not."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        files = {
            "manifest.yaml": b"format_version: '1'\ntype: tools\nnamespace: deco\nname: deco\nversion: '1.0.0'\n",
            "commands/run.py": (b"from motet_sdk import motet\n\n@motet.command(timeout_seconds=5)\n"
                                b"def run(data, motet):\n    return {}\n\n@command\ndef bare(data, motet):\n"
                                b"    return {}\n"),
            "tools/look.py": (b"from motet_sdk import motet\n\n@motet.tool(description='Look.', name='peek')\n"
                              b"def look(params):\n    return {}\n\n@tool\ndef other(params):\n    return {}\n\n"
                              b"registry.register('deco.registered', look)\n"),
        }
        catalog = _extract_bundle_catalog("deco", files)
        assert catalog["commands"] == ["deco.run"]
        assert catalog["tools"] == ["deco.peek"]
        assert catalog["type"] == "tools"

    def test_catalog_honors_motet_tool_name_override(self):
        """@motet.tool(name='x') appears as bundle_id.x in catalog (not function name)."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        bundle_dir = _make_temp_bundle_dir("hello-world", HELLO_WORLD_DIR)
        try:
            tools_dir = bundle_dir / "tools"
            tools_dir.mkdir(parents=True, exist_ok=True)
            (tools_dir / "named_tool.py").write_text(
                "\n".join(
                    [
                        "from motet_sdk import motet",
                        "",
                        '@motet.tool(description="Named tool", name="custom_tool_name")',
                        "def internal_function_name(params):",
                        '    return {"ok": True}',
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            catalog = _extract_bundle_catalog("hello-world", _bundle_files(bundle_dir))
            assert "hello-world.custom_tool_name" in catalog["tools"]
            assert "hello-world.internal_function_name" not in catalog["tools"]
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_catalog_includes_agents_from_config(self):
        """Catalog includes namespaced agent IDs extracted from agents/agents.yaml."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        bundle_dir = _make_temp_bundle_dir("agent-configured", AGENT_CONFIGURED_DIR)
        try:
            catalog = _extract_bundle_catalog("agent-configured", _bundle_files(bundle_dir))
            assert "agent-configured.support" in catalog.get("agents", [])
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_agent_config_validation_fails_for_invalid_agents_yaml(self):
        """Strict agent extraction raises on invalid agents/agents.yaml shape."""
        from motet.core.bundles.bundle_manifest import _extract_bundle_agent_ids

        bundle_dir = _make_temp_bundle_dir("hello-world", HELLO_WORLD_DIR)
        try:
            (bundle_dir / "agents").mkdir(parents=True, exist_ok=True)
            (bundle_dir / "agents" / "agents.yaml").write_text("agents: bad\n", encoding="utf-8")
            with pytest.raises(ValueError, match="Invalid bundle agent config"):
                _extract_bundle_agent_ids("hello-world", _bundle_files(bundle_dir), strict=True)
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)


# ---------------------------------------------------------------------------
# Tests: bad-lint bundle
# ---------------------------------------------------------------------------


class TestBadLintBundle:
    def test_bad_lint_declarative_load_never_parses_the_code(
        self, catalog_descriptors: _CatalogDescriptors
    ) -> None:
        """A syntax error in commands/ does not fail a declarative load: the module is never imported."""
        from motet.core.bundles.bundle_reload import _load_bundle

        catalog_descriptors.set("bad-lint", VERSION, [])
        bundle_dir = _make_temp_bundle_dir("bad-lint", BAD_LINT_DIR)
        try:
            result = _load_bundle("bad-lint", bundle_dir, None, bundle_version=VERSION)
            assert result["commands"] == []
            assert catalog_descriptors.reads == ["bad-lint"]
        finally:
            shutil.rmtree(bundle_dir.parent, ignore_errors=True)

    def test_bad_lint_catalog_extraction_is_safe(self) -> None:
        """_extract_bundle_catalog (AST-based, no execution) handles syntax error safely."""
        from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

        # Catalog extraction uses AST.parse which catches SyntaxError — no RuntimeError
        catalog = _extract_bundle_catalog("bad-lint", _bundle_files(BAD_LINT_DIR))
        assert catalog["commands"] == []


class TestPruneStaleBundleRegistrations:
    def test_prunes_stale_renamed_symbols(self):
        """After load, stale bundle symbols are removed when not present in loaded lists."""
        from motet.core.bundles.bundle_reload import (
            _prune_stale_bundle_registrations,
        )
        from motet.core.agents import AgentConfig, get_agent_registry
        from motet.core.commands.command_type_registry import (
            command_type_registry,
            CommandImplementationType,
        )
        from motet.core.workflow import Workflow, WorkflowRegistry
        from motet.core.tools import registry as tool_registry

        # Register stale + current command
        stale_cmd = "calculator.old_command"
        current_cmd = "calculator.new_command"
        command_type_registry.register_command(
            command_type=stale_cmd,
            implementation=lambda *_args, **_kwargs: {},
            implementation_type=CommandImplementationType.DECORATOR_BASED,
            overwrite=True,
            bundle_id="calculator",
            hot_loadable=True,
        )
        command_type_registry.register_command(
            command_type=current_cmd,
            implementation=lambda *_args, **_kwargs: {},
            implementation_type=CommandImplementationType.DECORATOR_BASED,
            overwrite=True,
            bundle_id="calculator",
            hot_loadable=True,
        )

        # Register stale + current tool
        from motet.core.bundles.hosted_proxies import bundle_scope

        tool_registry.register(
            name="calculator.old_tool",
            func=lambda _params: {},
            description="old tool",
            tool_schema=None,
            scope=bundle_scope("calculator", "calculator.old_tool"),
        )
        tool_registry.register(
            name="calculator.new_tool",
            func=lambda _params: {},
            description="new tool",
            tool_schema=None,
            scope=bundle_scope("calculator", "calculator.new_tool"),
        )

        # Register stale + current workflow
        stale_wf = Workflow(
            workflow_id="calculator.old_workflow",
            name="Old",
            description="Old wf",
        )
        current_wf = Workflow(
            workflow_id="calculator.new_workflow",
            name="New",
            description="New wf",
        )
        WorkflowRegistry.register(stale_wf)
        WorkflowRegistry.register(current_wf)
        # Workflows carry no bundle of their own: the loader records whose they are.
        from motet.core.bundles import bundle_reload

        bundle_reload._owners["workflows"].update({"calculator.old_workflow": "calculator",
                                                   "calculator.new_workflow": "calculator"})

        # Register stale + current agent
        agent_registry = get_agent_registry()
        agent_registry.register_agent(
            AgentConfig(
                agent_id="old_agent",
                display_name="Old Agent",
                description="old",
                system_prompt="old",
                bundle_id="calculator",
                namespace="calculator",
            )
        )
        agent_registry.register_agent(
            AgentConfig(
                agent_id="new_agent",
                display_name="New Agent",
                description="new",
                system_prompt="new",
                bundle_id="calculator",
                namespace="calculator",
            )
        )

        loaded = {
            "commands": [current_cmd],
            "tools": ["calculator.new_tool"],
            "workflows": ["calculator.new_workflow"],
            "agents": ["calculator.new_agent"],
        }
        _prune_stale_bundle_registrations("calculator", loaded)

        assert command_type_registry.is_registered(current_cmd)
        assert not command_type_registry.is_registered(stale_cmd)
        names = (
            set(tool_registry.get_all_tool_names())
            if hasattr(tool_registry, "get_all_tool_names")
            else set(getattr(tool_registry, "_tools", {}).keys())
        )
        assert "calculator.new_tool" in names
        assert "calculator.old_tool" not in names
        assert WorkflowRegistry.get("calculator.new_workflow") is not None
        assert WorkflowRegistry.get("calculator.old_workflow") is None
        assert agent_registry.get("calculator.new_agent") is not None
        assert agent_registry.get("calculator.old_agent") is None


class TestBundleSyncErrors:
    def test_a_missing_package_fails_the_load_and_the_sync_reports_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A package the registry cannot produce is a failed load, named in the report."""
        from motet.core.bundles import bundle_reload
        from motet.core.bundles import registry_views
        from tests.fixtures.memory_redis import MemoryRedis

        monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
        monkeypatch.setattr(registry_views, "fetch_bytes", lambda *_args, **_kwargs: None)
        entry = {"bundle_id": "calculator", "bundle_version": "deadbeef", "owner": "acme", "publisher": "platform",
                 "mode": "artifact"}
        with pytest.raises(RuntimeError, match="package not found for bundle 'calculator'"):
            bundle_reload._bring_up(MemoryRedis(), "calculator", entry)
        assert not (tmp_path / "calculator").exists()
