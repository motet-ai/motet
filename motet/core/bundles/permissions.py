"""
Motet - Bundle Permissions (the runtime's side)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    Applies a bundle's declared ``permissions`` on a worker. The policy
    itself (parsing the manifest's block, ``refusal``, ``command_refusal``)
    is ``motet_sdk.permissions``, which the linter and the local runtime
    stand-in call too; this module supplies what the policy needs from the
    worker: the bundle whose code is running (``running_bundle_id``), the
    block its manifest on this worker declares (``declared``), and the
    conversation the call runs in, and it raises or logs (``log_or_raise``).

    ``require`` answers for a surface the context helpers reach directly
    (the vault, an artifact store, the event bus, a memory manager);
    ``require_tool`` answers for a tool ``motet.tools.execute`` is about to
    run (``tools``, and each area a core tool reaches: memory,
    conversations, artifacts, models, agents, credentials);
    ``require_command`` answers for a child command composition is about
    to send. A tool bundle code never runs (``core.schedule_command``,
    ``core.workflow_builder``, ...) is refused in every mode, by either
    path. The bundle process's upcall servicer reads the same block and
    raises or logs through the same ``log_or_raise``.

    ``manifest_value`` is the one cache of what a bundle's manifest on this
    worker says (its ``permissions`` block here, its ``run_as`` principals
    in ``run_as``), kept until the file changes and dropped by ``forget``
    when the bundle is unloaded.

    ``MOTET_BUNDLE_PERMISSION_MODE`` is ``enforce`` (the default: a refusal
    raises ``BundlePermissionRefused``) or ``log`` (a refusal is logged as
    ``bundle_permission_exceeded`` and the call goes on).

Dependencies:
    - motet_sdk.permissions: the policy (areas, levels, parse, the checks)
    - yaml: the bundle's manifest
    - motet.core.bundles.bundle_reload.PLUGIN_ROOT: the loaded bundle's files on this worker
    - motet.core.commands.context.state.running_bundle_id: whose code is running

Usage:
    from motet.core.bundles.permissions import require, require_command

    require(motet, "credentials", name="github")         # in a helper: raises or logs
    require_tool(motet, "core.conversation_search", {"query": "boat"})  # tools + conversations: read
    require_command(motet, "core.agent_turn", data)      # in composition: raises or logs

Notes:
    - Runtime code (no bundle) is never refused: ``core.*`` commands and
      workers' own code reach everything.
    - Lint refuses a block that names an unknown area or level
      (``motet_sdk.permissions.permission_problems``); the catalog carries
      the parsed block (``declared_permissions_of``) for the install screen.
"""


from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import structlog

from motet_sdk import permissions as policy
from motet_sdk.permissions import EMPTY, Permissions, parse_permissions

logger = structlog.get_logger(__name__)

MODE_ENV = "MOTET_BUNDLE_PERMISSION_MODE"
MODE_ENFORCE = "enforce"
MODE_LOG = "log"

_MANIFEST_NAMES: Tuple[str, ...] = ("manifest.yaml", "manifest.yml")
# {manifest path: (mtime_ns, {what: value derived from the manifest})}
_declared_cache: Dict[str, Tuple[int, Dict[str, Any]]] = {}


class BundlePermissionRefused(PermissionError):
    """A bundle's code reached for something its manifest does not declare."""

    def __init__(self, bundle_id: str, area: str, reason: str) -> None:
        super().__init__(reason)
        self.bundle_id = bundle_id
        self.area = area


def mode() -> str:
    """``enforce`` (the default) or ``log``."""
    value = (os.getenv(MODE_ENV) or MODE_ENFORCE).strip().lower()
    return MODE_LOG if value == MODE_LOG else MODE_ENFORCE


def _manifest_path(bundle_id: str) -> Optional[Path]:
    from motet.core.bundles.bundle_reload import PLUGIN_ROOT

    for name in _MANIFEST_NAMES:
        path = PLUGIN_ROOT / bundle_id / name
        if path.is_file():
            return path
    return None


def manifest_value(
    bundle_id: Optional[str], what: str, derive: Callable[[str, Dict[str, Any]], Any], absent: Any,
) -> Any:
    """``derive(bundle, manifest)`` for ``bundle_id``'s manifest on this worker, or ``absent`` when the bundle is not here.

    Cached under ``what`` until the manifest file changes; ``forget`` drops it.
    """
    bundle = str(bundle_id or "").strip()
    path = _manifest_path(bundle) if bundle else None
    if path is None:
        return absent
    mtime = path.stat().st_mtime_ns
    cached = _declared_cache.get(str(path))
    if cached is None or cached[0] != mtime:
        cached = (mtime, {})
        _declared_cache[str(path)] = cached
    if what not in cached[1]:
        import yaml

        manifest = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        cached[1][what] = derive(bundle, manifest)
    return cached[1][what]


def _permissions_of(bundle: str, manifest: Dict[str, Any]) -> Permissions:
    permissions, problems = parse_permissions(manifest)
    for problem in problems:
        logger.warning("bundle_permission_entry_ignored", bundle_id=bundle, reason=problem)
    # Which bundle serves a name the code reaches is the tenant's installed catalog's answer.
    return replace(permissions, resolve=_serving_bundle)


def declared(bundle_id: Optional[str]) -> Permissions:
    """What ``bundle_id``'s manifest on this worker declares; nothing when the bundle is not here."""
    return manifest_value(bundle_id, "permissions", _permissions_of, EMPTY)


def namespace_of_bundle(bundle_id: str) -> str:
    """The namespace ``bundle_id``'s manifest on this worker declares; raises when the bundle is not here."""
    namespace = declared(bundle_id).namespace
    if not namespace:
        raise RuntimeError(f"bundle '{bundle_id}' has no manifest with a namespace on this worker")
    return namespace


def _serving_bundle(name: str) -> Optional[str]:
    from motet.core.bundles.bundle_names import serving_bundle

    return serving_bundle(name)


def forget(bundle_id: str) -> None:
    """Drop what is cached from the manifest of a bundle that was unloaded."""
    for key in [k for k in _declared_cache if f"/{bundle_id}/" in k]:
        _declared_cache.pop(key, None)


# --- the checks ---


def log_or_raise(
    bundle: str, area: str, reason: str, *, log: Any = None, event: str = "bundle_permission",
    error: Callable[[str, str, str], BaseException] = BundlePermissionRefused, **fields: Any,
) -> None:
    """Act on a refusal under the mode.

    ``log``: warn ``<event>_exceeded`` and return. ``enforce``: warn
    ``<event>_refused`` and raise ``error(bundle, area, reason)``. ``log``
    is the structlog logger to write to (this module's by default);
    ``fields`` go on both lines.
    """
    out = log if log is not None else logger
    if mode() == MODE_LOG:
        out.warning(f"{event}_exceeded", bundle_id=bundle, area=area, reason=reason, **fields, mode=MODE_LOG)
        return
    out.warning(f"{event}_refused", bundle_id=bundle, area=area, reason=reason, **fields)
    raise error(bundle, area, reason)


def require(motet: Any, area: str, *, name: str = "", level: str = "", own: bool = False) -> None:
    """Refuse (or log) when the code running under ``motet`` may not reach ``area``."""
    from motet.core.commands.context.state import running_bundle_id

    bundle = running_bundle_id(motet)
    if not bundle or bundle == "core":
        return
    reason = policy.refusal(bundle, area, permissions=declared(bundle), name=name, level=level, own=own)
    if reason:
        log_or_raise(bundle, area, reason)


def _refuse_never_run(bundle: str, tool_name: str, params: Any) -> None:
    """Raise, in every mode, for a tool bundle code never runs (``policy.bundle_refused_tool``)."""
    never = policy.bundle_refused_tool(bundle, tool_name, params)
    if never:
        logger.warning("bundle_permission_refused", bundle_id=bundle, area=never[0], reason=never[1])
        raise BundlePermissionRefused(bundle, never[0], never[1])


def require_tool(motet: Any, tool_name: str, params: Any = None) -> None:
    """Refuse (or log) a tool the code running under ``motet`` may not execute (``policy.tool_refusal``).

    A tool bundle code never runs (``policy.bundle_refused_tool``: the
    schedule tools, ``core.workflow_builder``, ``core.lockbox_remove``,
    ``motet_admin.*``) is refused in every mode, as a schedule request
    without the bundle as its owner is.
    """
    from motet.core.commands.context.state import running_bundle_id

    bundle = running_bundle_id(motet)
    if not bundle or bundle == "core":
        return
    _refuse_never_run(bundle, tool_name, params)
    refused = policy.tool_refusal(bundle, tool_name, params, permissions=declared(bundle))
    if refused:
        log_or_raise(bundle, refused[0], refused[1])


# Schedule requests bundle code may send only as itself: ``owner_bundle`` scopes them to its own schedules.
OWNED_SCHEDULE_COMMANDS = frozenset({"core.schedule", "core.schedule_change", "core.schedule_list"})


def _raw(data: Any, key: str) -> Any:
    return data.get(key) if isinstance(data, dict) else getattr(data, key, None)


def _field(data: Any, key: str) -> str:
    value = _raw(data, key)
    return str(value) if value else ""


def _owner_bundle(data: Any) -> Optional[str]:
    return _field(data, "owner_bundle") or None


def require_command(motet: Any, command_type: str, data: Any = None) -> None:
    """Refuse (or log) a child command the code running under ``motet`` may not send.

    A schedule request from bundle code must name that bundle as its
    ``owner_bundle`` (``motet.schedules`` stamps it), so a bundle cannot act
    on another bundle's schedules, or on its user's, by sending the command
    itself; ``core.tool_execution`` of a tool bundle code never runs is
    refused too. These are the runtime's rules, refused in every mode.
    """
    from motet.core.commands.context.state import running_bundle_id

    bundle = running_bundle_id(motet)
    if not bundle or bundle == "core":
        return
    reason = policy.command_refusal(
        bundle, command_type, data, permissions=declared(bundle),
        conversation_id=str(getattr(motet, "conversation_id", "") or ""),
    )
    if command_type == "core.tool_execution":
        _refuse_never_run(bundle, _field(data, "tool_name"), _raw(data, "parameters"))
    if reason:
        log_or_raise(bundle, "commands", reason)
    if command_type in OWNED_SCHEDULE_COMMANDS and _owner_bundle(data) != bundle:
        logger.warning("bundle_schedule_owner_refused", bundle_id=bundle, command_type=command_type,
                       owner_bundle=_owner_bundle(data))
        raise BundlePermissionRefused(
            bundle, "schedules",
            f"{command_type} from bundle code must name the bundle itself ({bundle!r}) as owner_bundle; use motet.schedules",
        )


__all__ = [
    "BundlePermissionRefused",
    "MODE_ENV",
    "declared",
    "forget",
    "log_or_raise",
    "manifest_value",
    "mode",
    "namespace_of_bundle",
    "require",
    "require_command",
    "require_tool",
]
