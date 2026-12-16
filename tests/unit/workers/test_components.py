"""
Motet - Component Table Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Holds the routing table to the code: every registered command and
    built-in tool belongs to a component some image implements, the name
    tables name only registered commands and tools, the image targets match
    the Dockerfile's runtime targets, the device tools are the device link
    interface's leaves, the production registry holds no test
    command, and each worker kind serves what the ADR says.

Dependencies:
    - motet.core.workers.components: the table under test
    - motet.core.commands.distributed: the registry import
    - motet.core.tools.registry / builtin: the built-in tools

Usage:
    pytest tests/unit/workers/test_components.py -q

Notes:
    - Reads docker/images/worker/Dockerfile for the stages that write
      /etc/motet/image-target.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from motet.core.workers import components as c

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def registry_types() -> set:
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()
    return set(command_type_registry.get_command_types())


@pytest.fixture(scope="module")
def builtin_tools() -> set:
    from motet.core.tools.builtin import register_all_builtin_tools
    from motet.core.tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_all_builtin_tools(registry)
    return set(registry.list_items())


def _implemented_somewhere() -> set:
    return set().union(*c.IMAGE_TARGETS.values())


def test_every_registered_command_belongs_to_an_implemented_component(registry_types: set) -> None:
    implemented = _implemented_somewhere()
    for command_type in registry_types:
        if command_type == c.TOOL_EXECUTION_COMMAND:
            continue
        component = c.component_of(command_type)
        if component.startswith(c.BUNDLE_PREFIX):
            continue  # a bundle seat implements its own bundle
        assert component in implemented, f"{command_type} is {component}, which no image implements"


def test_every_builtin_tool_belongs_to_an_implemented_component(builtin_tools: set) -> None:
    implemented = _implemented_somewhere()
    for tool in builtin_tools:
        component = c.component_of(c.TOOL_EXECUTION_COMMAND, {"tool_name": tool})
        assert component in implemented, f"{tool} is {component}, which no image implements"


def test_name_tables_name_only_registered_commands(registry_types: set) -> None:
    for name in c.RUNTIME_COMMANDS | c.MEDIA_COMMANDS | c.PLATFORM_COMMANDS:
        assert name in registry_types, f"{name} is in a component table but not registered"


def test_device_tools_are_builtin_tools(builtin_tools: set) -> None:
    assert c.DEVICE_TOOLS <= builtin_tools


def test_device_tools_are_the_device_link_interfaces_leaves() -> None:
    from motet_sdk.link.device import DEVICE_LEAVES

    assert c.DEVICE_TOOLS == {f"core.{leaf}" for leaf in DEVICE_LEAVES}
    assert all(c.component_of(c.TOOL_EXECUTION_COMMAND, {"tool_name": name}) == c.DEVICE for name in c.DEVICE_TOOLS)


def _defined_in(command_type: str) -> str:
    """The module the command's function was written in (a test fixture's, when a test imported one)."""
    from motet.core.commands.command_type_registry import command_type_registry

    implementation = command_type_registry.get(command_type).implementation
    function = getattr(implementation, "_original_function", None) or implementation
    return str(getattr(function, "__module__", "") or "")


def test_production_registry_holds_no_test_command(registry_types: set) -> None:
    # Another test may have imported tests/fixtures/commands into this process's registry; the
    # production command modules themselves define none.
    assert not [t for t in registry_types if t.startswith("core.test_") and not _defined_in(t).startswith("tests.")]


def test_image_targets_match_the_dockerfile() -> None:
    dockerfile = (REPO / "docker/images/worker/Dockerfile").read_text()
    written = set(re.findall(r"echo ([a-z-]+) > /etc/motet/image-target", dockerfile))
    assert written == set(c.IMAGE_TARGETS)
    for target in written:
        assert re.search(rf"^FROM \S+ AS {re.escape(target)}$", dockerfile, re.M), target


@pytest.mark.parametrize(
    "command_type,data,component",
    [
        ("core.agent_turn", None, c.CORE),
        ("core.workflow_list", None, c.CORE),
        ("core.gather", None, c.RUNTIME),
        ("core.derive_video_visuals", None, c.MEDIA),
        ("core.schedule", None, c.PLATFORM),
        ("core.ensure_media_seat", None, c.PLATFORM),
        ("core.tool_execution", {"tool_name": "core.device_file_read"}, c.DEVICE),
        ("core.tool_execution", {"tool_name": "core.web_search"}, c.CORE),
        ("core.tool_execution", {"tool_name": "mcp.github.list_issues"}, c.MCP),
        ("core.tool_execution", {"tool_name": "shop.lookup"}, "bundle:shop"),
        ("core.tool_execution", {"tool_name": "shop.skill.runner"}, c.CORE),
        ("shop.forecast", None, "bundle:shop"),
        ("core.event_handler_invoke", {"bundle_id": "shop"}, "bundle:shop"),
    ],
)
def test_component_of(command_type: str, data: object, component: str) -> None:
    assert c.component_of(command_type, data) == component


def test_serves_by_kind() -> None:
    assert c.serves(c.KIND_CORE, c.IMAGE_TARGETS["worker"]) == {c.CORE, c.MCP}
    assert c.serves(c.KIND_CORE, c.IMAGE_TARGETS["media"]) == {c.CORE, c.MCP, c.MEDIA}
    assert c.serves(c.KIND_MEDIA, c.IMAGE_TARGETS["media"]) == {c.MEDIA}
    assert c.serves(c.KIND_MEDIA, c.IMAGE_TARGETS["worker"]) == frozenset()
    assert c.serves(c.KIND_PLATFORM, c.IMAGE_TARGETS["platform"]) == {c.PLATFORM}
    assert c.serves(c.KIND_DEVICE_BROKER, c.IMAGE_TARGETS["worker"]) == {c.DEVICE}
    # A Firecracker device broker seat runs worker-base.
    assert c.serves(c.KIND_DEVICE_BROKER, c.IMAGE_TARGETS["worker-base"]) == {c.DEVICE}
    bundle_seat = c.IMAGE_TARGETS["worker-base"] | {"bundle:shop"}
    assert c.serves(c.KIND_BUNDLE, bundle_seat) == {"bundle:shop"}


def test_wake_kind() -> None:
    assert c.wake_kind(c.CORE) == c.KIND_CORE
    assert c.wake_kind(c.MCP) == c.KIND_CORE
    assert c.wake_kind(c.MEDIA) == c.KIND_MEDIA
    assert c.wake_kind("bundle:shop") == c.KIND_BUNDLE
    assert c.wake_kind(c.DEVICE) == c.KIND_DEVICE_BROKER
    for never in (c.PLATFORM, c.RUNTIME):
        assert c.wake_kind(never) is None


def test_this_worker_components_from_target_and_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(c.ENV_IMAGE_TARGET, "media")
    monkeypatch.setenv(c.ENV_WORKER_KIND, "media")
    monkeypatch.setattr("motet.core.workers.worker_assignment.is_platform_worker", lambda: False)
    monkeypatch.delenv("MOTET_WORKER_BUNDLE_ID", raising=False)
    implements, served = c.this_worker_components()
    assert served == {c.MEDIA}
    assert c.MEDIA in implements and c.CORE in implements


def test_a_device_broker_seat_on_the_worker_image_serves_only_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(c.ENV_IMAGE_TARGET, "worker")
    monkeypatch.setenv(c.ENV_WORKER_KIND, c.KIND_DEVICE_BROKER)
    monkeypatch.setattr("motet.core.workers.worker_assignment.is_platform_worker", lambda: False)
    monkeypatch.delenv("MOTET_WORKER_BUNDLE_ID", raising=False)
    implements, served = c.this_worker_components()
    assert served == {c.DEVICE}
    # A Core seat on the same image never takes a device call.
    monkeypatch.delenv(c.ENV_WORKER_KIND)
    assert c.DEVICE not in c.this_worker_components()[1]


def test_a_media_kind_on_an_image_without_media_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(c.ENV_IMAGE_TARGET, "worker")
    monkeypatch.setenv(c.ENV_WORKER_KIND, "media")
    monkeypatch.setattr("motet.core.workers.worker_assignment.is_platform_worker", lambda: False)
    monkeypatch.delenv("MOTET_WORKER_BUNDLE_ID", raising=False)
    with pytest.raises(RuntimeError, match="serves nothing"):
        c.this_worker_components()


def test_no_image_target_refuses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(c.ENV_IMAGE_TARGET, raising=False)
    monkeypatch.setattr(c, "IMAGE_TARGET_FILE", str(tmp_path / "missing"))
    with pytest.raises(RuntimeError, match="no image target"):
        c.image_target()


def test_missing_requirements_names_what_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert c.missing_requirements(frozenset({c.MEDIA})) == {c.MEDIA: ["ffmpeg", "ffprobe"]}
    assert c.missing_requirements(frozenset({c.RUNTIME})) == {}


def test_a_worker_base_golden_serves_nothing_until_its_wake_names_a_bundle_or_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``worker-base`` process with no bundle or kind yet builds its context and stays unready; it is not an error."""
    monkeypatch.setenv(c.ENV_IMAGE_TARGET, c.BUNDLE_SEAT_TARGET)
    monkeypatch.delenv(c.ENV_WORKER_KIND, raising=False)
    monkeypatch.delenv("MOTET_WORKER_BUNDLE_ID", raising=False)
    monkeypatch.setattr("motet.core.workers.worker_assignment.is_platform_worker", lambda: False)
    implements, served = c.this_worker_components()
    assert (implements, served) == ({c.RUNTIME, c.DEVICE}, frozenset())
    monkeypatch.setenv(c.ENV_WORKER_KIND, c.KIND_DEVICE_BROKER)
    assert c.this_worker_components()[1] == {c.DEVICE}
    monkeypatch.delenv(c.ENV_WORKER_KIND)
    monkeypatch.setenv("MOTET_WORKER_BUNDLE_ID", "shop")
    implements, served = c.this_worker_components()
    assert served == {"bundle:shop"} and implements == {c.RUNTIME, c.DEVICE, "bundle:shop"}


@pytest.fixture(autouse=True)
def _installed_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installed catalog these tests route by: which bundle serves each name."""
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {'shop.lookup': 'shop', 'shop.forecast': 'shop'})
