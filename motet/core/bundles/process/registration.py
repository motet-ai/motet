"""
Motet - Bundle process registration: forwarding stubs from describe

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    A bundle seat registers its bundle's commands and tools from the
    process's ``describe`` reply, not from imported code. Each command is a
    decorated command (``@motet.command`` with the descriptor's timeout,
    priority, ``resumable`` and ``activity`` label) whose body forwards the call
    to the bundle process and returns what it answered, so the envelope,
    the lifecycle events, the journal and the context are the runtime's as
    for any command; its data class accepts any field and reports the
    descriptor's schema, and the bundle process validates the payload with
    the real class. Each tool is a registered tool whose function forwards
    to the process; the registry's own validation, breaker and observation
    handling stay in front of it.

    ``descriptors_from_describe`` turns a describe reply into the discovery
    descriptors the seat reports and publish stores (the shape standard
    workers register proxies from).

Dependencies:
    - motet.core.commands.decorator.motet_command: the command wrapper
    - motet.core.bundles.hosted_proxies.descriptor_data_class: the stubs' data class
    - motet.core.commands.command_type_registry, command_data_registry
    - motet.core.tools.registry: the tool registry
    - motet.core.bundles.process.manager.process_for: the running process

Usage:
    described = load_bundle_process(bundle_id, bundle_dir)
    registered = register_from_describe(bundle_id, described, targeting=None)
    registered["commands"], registered["tools"]

Notes:
    - A stub raises the remote exception under its own type name (a class
      made for it), so a bundle's ``ValueError`` is a ``ValueError`` in the
      envelope's ``error.type``.
    - Every call runs on a thread of the bundle process.
    - A command's ``activity`` label makes the runtime write its row in a
      client's activity view, with the bundle as ``source``; a label that
      fails ``motet_sdk.streams.activity_label_problem`` is dropped and
      logged (``bundle_command_activity_dropped``).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Type

import structlog
from motet_sdk.bundle_types import declared_namespace, namespace_of

logger = structlog.get_logger(__name__)

DEFAULT_TIMEOUT_SECONDS = 60
_DESCRIPTOR_COMMAND_KEYS = ("kind", "name", "description", "schema", "scope_keys", "timeout_seconds", "priority",
                            "resumable", "streaming_enabled", "stream_key", "activity")
_DESCRIPTOR_TOOL_KEYS = ("kind", "name", "description", "keywords", "category", "schema", "scope_keys",
                         "presentation", "timeout_seconds")


class RemoteCallFailed(Exception):
    """The bundle's function raised; ``remote_type`` and ``remote_traceback`` say what and where."""

    remote_type: str = "RemoteCallFailed"
    remote_traceback: str = ""


_typed_classes: Dict[str, Type[RemoteCallFailed]] = {}


def remote_exception(remote_type: str, message: str, traceback: str = "") -> RemoteCallFailed:
    """An exception whose class is named after the remote one, so envelopes keep the author's type."""
    name = "".join(ch for ch in str(remote_type or "") if ch.isalnum() or ch == "_") or "RemoteCallFailed"
    cls = _typed_classes.get(name)
    if cls is None:
        cls = type(name, (RemoteCallFailed,), {"remote_type": name, "__module__": __name__})
        _typed_classes[name] = cls
    exc = cls(message)
    exc.remote_traceback = traceback or ""
    return exc


def _own_name(namespace: str, name: str) -> bool:
    """A name the bundle's process may register: ``<namespace>.<name>`` in its own namespace."""
    from motet.core.bundles.hosted_proxies import qualified_bundle_name

    return bool(namespace) and qualified_bundle_name(namespace, name)


def _payload(data: Any) -> Dict[str, Any]:
    if data is None:
        return {}
    if hasattr(data, "model_dump"):
        return dict(data.model_dump(mode="json"))
    if isinstance(data, dict):
        return dict(data)
    return {"value": data}


def _command_stub(bundle_id: str, command_type: str, data_class: type) -> Callable[..., Any]:
    bare = command_type.split(".", 1)[1]

    def stub(data: Any, motet: Any) -> Any:
        from motet.core.bundles.process.manager import process_for

        return process_for(bundle_id).call("command", command_type, _payload(data), motet)

    stub.__name__ = bare
    stub.__qualname__ = bare
    stub.__module__ = f"bundle.{bundle_id}.process"
    stub.__doc__ = f"Runs {command_type} in the bundle process."
    stub.__annotations__ = {"data": data_class, "motet": Any, "return": Any}
    return stub


def _tool_stub(bundle_id: str, tool_name: str) -> Callable[[Dict[str, Any]], Any]:
    def run_in_bundle_process(params: Dict[str, Any]) -> Any:
        from motet.core.bundles.process.manager import process_for
        from motet.core.commands.context.core import get_motet_context

        return process_for(bundle_id).call("tool", tool_name, dict(params or {}), get_motet_context())

    run_in_bundle_process.__name__ = f"process_{tool_name.replace('.', '_').replace('-', '_')}"
    return run_in_bundle_process


def register_command(bundle_id: str, desc: Dict[str, Any], targeting: Optional[Dict[str, Any]]) -> str:
    """Register one command descriptor as a forwarding decorated command; returns the command type."""
    from motet.core.bundles.hosted_proxies import descriptor_data_class
    from motet.core.commands.command_data_registry import register_command_data
    from motet.core.commands.command_type_registry import CommandImplementationType, command_type_registry
    from motet.core.commands.decorator import motet_command
    from motet_sdk.streams import activity_label_problem

    command_type = str(desc["name"])
    data_class = descriptor_data_class(command_type, desc.get("schema") or {})
    timeout = int(desc.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
    priority = desc.get("priority")
    description = str(desc.get("description") or "")
    stub = _command_stub(bundle_id, command_type, data_class)
    activity = desc.get("activity")
    problem = activity_label_problem(activity) if activity is not None else ""
    if problem:
        logger.warning("bundle_command_activity_dropped", command_type=command_type, reason=problem)
        activity = None
    wrapper = motet_command(
        timeout_seconds=timeout,
        priority=int(priority) if priority is not None else None,
        streaming_enabled=bool(desc.get("streaming_enabled")),
        stream_key=desc.get("stream_key") or None,
        resumable=bool(desc.get("resumable")),
        description=description or None,
        namespace=namespace_of(command_type),
        bundle_id=bundle_id,
        activity=activity,
    )(stub)
    command_class = getattr(wrapper, "__command_class__")
    metadata: Dict[str, Any] = {
        "timeout_seconds": timeout,
        "priority": int(priority) if priority is not None else None,
        "bundle_process": True,
    }
    if targeting:
        metadata["targeting"] = targeting
    command_type_registry.register_command(
        command_type=command_type,
        implementation=command_class,
        implementation_type=CommandImplementationType.DECORATOR_BASED,
        data_class=data_class,
        description=description or None,
        metadata=metadata,
        bundle_id=bundle_id,
        hot_loadable=True,
        overwrite=True,
    )
    register_command_data(command_type, data_class, overwrite=True)
    return command_type


def register_tool(bundle_id: str, desc: Dict[str, Any]) -> str:
    """Register one tool descriptor as a forwarding tool; returns the tool name."""
    from motet.core.tools import registry as tool_registry

    name = str(desc["name"])
    schema = desc.get("schema")
    kwargs: Dict[str, Any] = {}
    if desc.get("priority") is not None:
        kwargs["priority"] = int(desc["priority"])
    if "expose_to_agents" in desc:
        kwargs["expose_to_agents"] = bool(desc["expose_to_agents"])
    from motet.core.bundles.hosted_proxies import bundle_scope

    tool_registry.register(
        name,
        scope=bundle_scope(bundle_id, name),
        description=str(desc.get("description") or ""),
        func=_tool_stub(bundle_id, name),
        tool_schema=schema if isinstance(schema, dict) else {},
        category=str(desc.get("category") or "general"),
        keywords=list(desc.get("keywords") or []),
        presentation=desc.get("presentation") or None,
        default_timeout_seconds=desc.get("timeout_seconds"),
        **kwargs,
    )
    return name


def register_from_describe(bundle_id: str, described: Dict[str, Any], targeting: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Register every command and tool of a describe reply (under its ``namespace``); returns their names."""
    commands: List[str] = []
    tools: List[str] = []
    namespace = declared_namespace(described)
    for desc in described.get("commands") or []:
        name = str(desc.get("name") or "")
        if not _own_name(namespace, name):
            logger.warning("bundle_process_command_skipped_name", bundle_id=bundle_id, name=name)
            continue
        commands.append(register_command(bundle_id, desc, targeting))
    for desc in described.get("tools") or []:
        name = str(desc.get("name") or "")
        if not _own_name(namespace, name):
            logger.warning("bundle_process_tool_skipped_name", bundle_id=bundle_id, name=name)
            continue
        tools.append(register_tool(bundle_id, desc))
    logger.info("bundle_process_registered", bundle_id=bundle_id, commands=commands, tools=tools)
    return {"commands": commands, "tools": tools}


def descriptors_from_describe(bundle_id: str, described: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The discovery descriptors of a describe reply (what the seat reports and publish stores)."""
    out: List[Dict[str, Any]] = []
    namespace = declared_namespace(described)
    for desc in described.get("commands") or []:
        name = str(desc.get("name") or "")
        if not _own_name(namespace, name):
            continue
        row = {k: desc.get(k) for k in _DESCRIPTOR_COMMAND_KEYS if k in desc}
        row.setdefault("kind", "command")
        row.setdefault("scope_keys", ["*:*:*:*"])
        row["schema"] = dict(desc.get("schema") or {})
        out.append(row)
    for desc in described.get("tools") or []:
        name = str(desc.get("name") or "")
        if not _own_name(namespace, name):
            continue
        row = {k: desc.get(k) for k in _DESCRIPTOR_TOOL_KEYS if k in desc}
        row.setdefault("kind", "tool")
        row.setdefault("scope_keys", ["*:*:*:*"])
        row["schema"] = dict(desc.get("schema") or {})
        row["keywords"] = [str(k) for k in (desc.get("keywords") or [])]
        row["presentation"] = dict(desc.get("presentation") or {})
        out.append(row)
    return out


__all__ = [
    "RemoteCallFailed",
    "descriptors_from_describe",
    "register_command",
    "register_from_describe",
    "register_tool",
    "remote_exception",
]
