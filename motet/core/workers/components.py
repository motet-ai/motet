"""
Motet - Components

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The routing unit. A component is a set of commands and tools that need
    the same code and environment to run. Every command belongs to exactly
    one component (``component_of``); every image target implements a fixed
    set of components (``IMAGE_TARGETS``); every kind of worker serves a
    subset of what its image implements (``serves``). The router sends an
    unpinned command to a worker that serves its component and a pinned one
    to a worker that implements it, and a routing failure wakes the seat
    kind that serves the missing component (``WAKES``).

    Components:

    - ``runtime``: the composition coordinators (``core.gather``,
      ``core.map``), which ``join`` and ``apply`` pin to the calling worker.
      Every image implements it; no worker serves it.
    - ``core``: every core command and tool not named below.
    - ``core.media``: the commands that run ``ffmpeg``.
    - ``core.device``: the tools that act on a person's device, and
      ``core.device_notify`` (a desktop notice the platform sends). A
      tenant's device broker seat serves it and runs each call's leaf on the
      device.
    - ``platform``: seat lifecycle, deploys, provisioning, schedules and the
      cost record.
    - ``mcp``: ``mcp.<server>.<tool>`` calls.
    - ``bundle:<id>``: one hosted bundle's commands and tools.

Dependencies:
    - motet.core.bundles.hosting: whose code a call runs (``bundle_of_call``, a catalog lookup)
      and the bundle seat's own bundle (``worker_bundle_id``)
    - motet.core.workers.worker_assignment: platform workers
    - motet_sdk.link.device: the device tools' leaves (``DEVICE_LEAVES``)

Usage:
    from motet.core.workers.components import component_of, this_worker_components

    component_of("core.derive_video_visuals")                        # "core.media"
    component_of("core.tool_execution", {"tool_name": "core.device_file_read"})  # "core.device"
    implements, serves = this_worker_components()

    # At image build: fail when this target's components lack what they need
    python -m motet.core.workers.components check

Notes:
    - The name tables below are the one declaration of what is not ``core``.
      They are names, not imports, so a process that failed to import a
      module still routes its commands and reports them missing.
    - ``DEVICE_TOOLS`` is ``core.<leaf>`` for each leaf of the device link
      interface (``motet_sdk.link.device.DEVICE_LEAVES``, read from the
      SDK's ``device_v1.json``), so routing and the device tools come from
      one list.
    - ``PLATFORM_COMMANDS`` is the ``platform`` table; the platform member's
      missing-command check reads it.
    - ``check`` (``missing_requirements``) holds each component's
      requirement at build: ``ffmpeg`` and ``ffprobe`` for ``core.media``,
      the LLM SDKs for ``core``, the MCP SDK for ``mcp``, the Docker CLI
      for ``platform``.
    - An image says which target it is in ``/etc/motet/image-target``
      (written by its Dockerfile stage); ``MOTET_IMAGE_TARGET`` names it
      outside an image (tests, a local process). A worker with neither
      refuses to start.
"""

from __future__ import annotations

import os
from typing import Any, Dict, FrozenSet, Mapping, Optional, Tuple

from motet.core.bundles.hosting import TOOL_EXECUTION_COMMAND
from motet_sdk.link.device import DEVICE_TOOL_NAMES

RUNTIME = "runtime"
CORE = "core"
MEDIA = "core.media"
DEVICE = "core.device"
PLATFORM = "platform"
MCP = "mcp"
BUNDLE_PREFIX = "bundle:"


# Coordinators of join / apply, pinned to the worker that called them.
RUNTIME_COMMANDS: FrozenSet[str] = frozenset({
    "core.gather",
    "core.map",
})

# Commands that run ffmpeg / ffprobe.
MEDIA_COMMANDS: FrozenSet[str] = frozenset({
    "core.derive_video_transcript",
    "core.derive_video_visuals",
})

# Tools that act on a person's device (run through core.tool_execution): core.<leaf> for
# each leaf of the device link interface.
DEVICE_TOOLS: FrozenSet[str] = DEVICE_TOOL_NAMES
# Commands the platform sends a tenant's device broker seat.
DEVICE_COMMANDS: FrozenSet[str] = frozenset({"core.device_notify"})

# Platform work: what only a platform member runs.
PLATFORM_COMMANDS: FrozenSet[str] = frozenset({
    # seat lifecycle
    "core.admin_read",
    "core.announce_mcp_tools_changed",
    # shelved conversations (their rows are in Postgres)
    "core.conversation_shelf_page",
    "core.conversation_shelf_search",
    "core.conversation_older_search",
    "core.conversation_unshelve",
    # a waiting message's turn (a seat cannot sign its grant)
    "core.conversation_turn_start",
    "core.delete_project",
    "core.delete_tenant",
    "core.discard_workspace_seat",
    "core.discard_conversation_workspaces",
    "core.ensure_bundle_seat",
    "core.ensure_device_broker_seat",
    "core.ensure_mcp_server_seat",
    "core.ensure_media_seat",
    "core.ensure_tenant_seat",
    "core.ensure_workspace_seat",
    "core.move_tenant_seats",
    "core.provision_tenant",
    "core.release_mcp_server_seat",
    "core.release_seat",
    "core.release_tenant_seats",
    "core.release_workspace_seat",
    "core.rotate_tenant_key",
    "core.worker_lifecycle",
    # schedules
    "core.schedule",
    "core.schedule_change",
    "core.schedule_list",
    # bundle deployment
    "core.deploy_bundle",
    "core.deploy_bundle_upload",
    "core.import_skills_bundle",
    "core.hot_deploy_bundle",
    "core.install_bundle",
    "core.propagate_bundle",
    "core.publish_bundle",
    "core.rollback_bundle",
    "core.set_bundle_seats",
    "core.set_declared_schedules",
    "core.undeploy_bundle",
    "core.validate_bundle",
    "core.validate_bundle_upload",
    "core.withdraw_bundle",
})

_BY_NAME: Mapping[str, str] = {
    **{name: RUNTIME for name in RUNTIME_COMMANDS},
    **{name: MEDIA for name in MEDIA_COMMANDS},
    **{name: PLATFORM for name in PLATFORM_COMMANDS},
    **{name: DEVICE for name in DEVICE_COMMANDS},
}


def bundle_component(bundle_id: str) -> str:
    """The component of ``bundle_id``'s code: ``bundle:<id>``."""
    return f"{BUNDLE_PREFIX}{bundle_id}"


def bundle_of_component(component: str) -> Optional[str]:
    """The bundle id of a ``bundle:<id>`` component, else None."""
    if component.startswith(BUNDLE_PREFIX):
        return component[len(BUNDLE_PREFIX):] or None
    return None


def _field(data: Any, name: str) -> Any:
    return data.get(name) if isinstance(data, dict) else getattr(data, name, None)


def tool_component(tool_name: str, *, tenant_id: Optional[str] = None) -> str:
    """The component of the tool ``tool_name``, as ``core.tool_execution`` runs it, for ``tenant_id``."""
    from motet.core.bundles.hosting import bundle_of_call

    name = str(tool_name or "").strip()
    if name.startswith("mcp."):
        return MCP
    if name in DEVICE_TOOLS:
        return DEVICE
    bundle = bundle_of_call(TOOL_EXECUTION_COMMAND, {"tool_name": name}, tenant_id=tenant_id)
    return bundle_component(bundle) if bundle else CORE


def component_of(command_type: str, data: Any = None, *, tenant_id: Optional[str] = None) -> str:
    """The component a command of ``command_type`` with ``data`` belongs to.

    A ``core.tool_execution`` is its tool's and a ``core.event_handler_invoke``
    its handler's bundle's; a command an installed bundle serves (for
    ``tenant_id``, else this process's tenant) is that bundle's; the name
    tables place the rest of ``core.*``, and anything else is ``core``.
    """
    from motet.core.bundles.hosting import bundle_of_call

    name = str(command_type or "").strip()
    if name == TOOL_EXECUTION_COMMAND:
        return tool_component(str(_field(data, "tool_name") or ""), tenant_id=tenant_id)
    if name in _BY_NAME:
        return _BY_NAME[name]
    bundle = bundle_of_call(name, data, tenant_id=tenant_id)
    if bundle:
        return bundle_component(bundle)
    return CORE


def command_component(command: Any, command_type: Optional[str] = None) -> str:
    """``command``'s component, the bundle that serves it looked up for the command's own tenant.

    ``command_type`` overrides the command's own type (a scoped name). A
    process that serves the platform or every tenant would otherwise look a
    bundle name up in its own catalog and miss the tenant's bundles.
    """
    name = command_type if command_type is not None else str(command.get_command_type() or "")
    tenant_id = getattr(getattr(command, "distributed_context", None), "tenant_id", None) or None
    return component_of(name, getattr(command, "data", None), tenant_id=tenant_id)


# ---------------------------------------------------------------------------
# Image targets: what each image implements.
# ---------------------------------------------------------------------------

IMAGE_TARGET_FILE = "/etc/motet/image-target"
ENV_IMAGE_TARGET = "MOTET_IMAGE_TARGET"

# ``worker-base`` runs bundle seats, and implements the bundle its seat was woken
# for (``bundle:<id>``), and device broker seats (``core.device``).
BUNDLE_SEAT_TARGET = "worker-base"
IMAGE_TARGETS: Mapping[str, FrozenSet[str]] = {
    "worker": frozenset({RUNTIME, CORE, MCP, DEVICE}),
    "media": frozenset({RUNTIME, CORE, MCP, MEDIA}),
    BUNDLE_SEAT_TARGET: frozenset({RUNTIME, DEVICE}),
    "platform": frozenset({RUNTIME, PLATFORM}),
}


def image_target() -> str:
    """This process's image target: ``MOTET_IMAGE_TARGET``, else the image's own file.

    Raises:
        RuntimeError: Neither names a target, or the name is not in ``IMAGE_TARGETS``.
    """
    target = (os.getenv(ENV_IMAGE_TARGET) or "").strip()
    if not target:
        try:
            with open(IMAGE_TARGET_FILE, encoding="utf-8") as fh:
                target = fh.read().strip()
        except FileNotFoundError:
            target = ""
    if not target:
        raise RuntimeError(
            f"this process names no image target: set {ENV_IMAGE_TARGET} or build it from a "
            f"docker/images/worker/Dockerfile target (which writes {IMAGE_TARGET_FILE})"
        )
    if target not in IMAGE_TARGETS:
        raise RuntimeError(f"unknown image target {target!r}; known: {sorted(IMAGE_TARGETS)}")
    return target


# ---------------------------------------------------------------------------
# Worker kinds: what each kind serves.
# ---------------------------------------------------------------------------

KIND_CORE = "core"
KIND_MEDIA = "media"
KIND_BUNDLE = "bundle"
KIND_DEVICE_BROKER = "device_broker"
KIND_PLATFORM = "platform"
# A media or device broker seat's start sets this; a Core seat leaves it unset.
ENV_WORKER_KIND = "MOTET_WORKER_KIND"


def worker_kind() -> str:
    """This worker's kind: platform member, bundle seat, media or device broker seat, else core."""
    from motet.core.bundles.hosting import worker_bundle_id
    from motet.core.workers.worker_assignment import is_platform_worker

    if is_platform_worker():
        return KIND_PLATFORM
    if worker_bundle_id():
        return KIND_BUNDLE
    declared = (os.getenv(ENV_WORKER_KIND) or "").strip()
    if declared in (KIND_MEDIA, KIND_DEVICE_BROKER):
        return declared
    if declared:
        raise RuntimeError(f"{ENV_WORKER_KIND}={declared!r} is not a worker kind this process takes from the environment")
    return KIND_CORE


def serves(kind: str, implements: FrozenSet[str]) -> FrozenSet[str]:
    """What a worker of ``kind`` takes unpinned work for: policy, within what it implements."""
    if kind == KIND_PLATFORM:
        wanted = {PLATFORM}
    elif kind == KIND_BUNDLE:
        wanted = {c for c in implements if c.startswith(BUNDLE_PREFIX)}
    elif kind == KIND_DEVICE_BROKER:
        wanted = {DEVICE}
    elif kind == KIND_MEDIA:
        wanted = {MEDIA}
    else:
        # A Core seat (with media when its image has it).
        wanted = {CORE, MCP, MEDIA}
    return frozenset(wanted & implements)


def this_worker_components() -> Tuple[FrozenSet[str], FrozenSet[str]]:
    """``(implements, serves)`` for this process, from its image target and kind.

    A bundle seat implements its bundle besides what its image does (a
    Firecracker bundle seat runs ``worker-base``; a Docker one's runtime
    container is a clone of the worker's). A ``worker-base`` process with
    no bundle yet is a bundle seat's golden: it serves nothing until its
    wake names the bundle (``refresh_cached_components``), and is never
    marked ready before that.

    Raises:
        RuntimeError: The image names no known target, or the worker's kind
            needs a component its image lacks (it would serve nothing).
    """
    from motet.core.bundles.hosting import worker_bundle_id

    target = image_target()
    implements = set(IMAGE_TARGETS[target])
    bundle = worker_bundle_id()
    if bundle:
        implements.add(bundle_component(bundle))
    elif target == BUNDLE_SEAT_TARGET and not (os.getenv(ENV_WORKER_KIND) or "").strip():
        return frozenset(implements), frozenset()
    kind = worker_kind()
    served = serves(kind, frozenset(implements))
    if not served:
        raise RuntimeError(f"a {kind} worker on the {target!r} image serves nothing; it implements {sorted(implements)}")
    return frozenset(implements), served


# ---------------------------------------------------------------------------
# Waking: the seat kind that serves a component.
# ---------------------------------------------------------------------------

# A component no running worker serves for a tenant wakes this seat kind.
# ``platform`` is never woken (its members always run); ``runtime`` is only pinned.
WAKES: Dict[str, str] = {
    CORE: KIND_CORE,
    MCP: KIND_CORE,
    MEDIA: KIND_MEDIA,
    DEVICE: KIND_DEVICE_BROKER,
}


def wake_kind(component: str) -> Optional[str]:
    """The seat kind to wake when nothing serves ``component``, else None."""
    if component.startswith(BUNDLE_PREFIX):
        return KIND_BUNDLE
    return WAKES.get(component)


# ---------------------------------------------------------------------------
# Requirements: what each component needs beyond the runtime, checked at build.
# ---------------------------------------------------------------------------

# Modules a component imports at run time, and programs it runs.
REQUIRED_MODULES: Mapping[str, Tuple[str, ...]] = {
    CORE: ("anthropic", "openai", "google.genai"),
    MCP: ("mcp",),
}
REQUIRED_PROGRAMS: Mapping[str, Tuple[str, ...]] = {
    MEDIA: ("ffmpeg", "ffprobe"),
    PLATFORM: ("docker",),
}


def missing_requirements(components: FrozenSet[str]) -> Dict[str, list]:
    """What each of ``components`` needs and this process cannot find: ``{component: [missing, ...]}``."""
    import importlib.util
    import shutil

    missing: Dict[str, list] = {}
    for component in sorted(components):
        gaps = [m for m in REQUIRED_MODULES.get(component, ()) if importlib.util.find_spec(m) is None]
        gaps += [p for p in REQUIRED_PROGRAMS.get(component, ()) if shutil.which(p) is None]
        if gaps:
            missing[component] = gaps
    return missing


def _main(argv: Optional[list] = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["check"]:
        print("usage: python -m motet.core.workers.components check", file=sys.stderr)
        return 2
    target = image_target()
    missing = missing_requirements(IMAGE_TARGETS[target])
    if missing:
        print(f"image target {target!r} lacks what its components need: {missing}", file=sys.stderr)
        return 1
    print(f"image target {target!r}: {sorted(IMAGE_TARGETS[target])}")
    return 0


__all__ = [
    "BUNDLE_PREFIX", "CORE", "DEVICE", "DEVICE_COMMANDS", "DEVICE_TOOLS", "ENV_IMAGE_TARGET", "ENV_WORKER_KIND",
    "IMAGE_TARGETS", "IMAGE_TARGET_FILE", "KIND_BUNDLE", "KIND_CORE", "KIND_DEVICE_BROKER", "KIND_MEDIA",
    "KIND_PLATFORM", "MCP", "MEDIA", "MEDIA_COMMANDS", "PLATFORM", "PLATFORM_COMMANDS", "RUNTIME",
    "REQUIRED_MODULES", "REQUIRED_PROGRAMS", "RUNTIME_COMMANDS", "WAKES", "bundle_component", "missing_requirements", "bundle_of_component", "command_component", "component_of", "image_target",
    "serves", "this_worker_components", "tool_component", "wake_kind", "worker_kind",
]


if __name__ == "__main__":
    raise SystemExit(_main())
