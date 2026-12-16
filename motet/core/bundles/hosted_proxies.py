"""
Motet - Bundle Command and Tool Proxies

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Registers a bundle's commands and tools from descriptors on a worker
    that does not run the bundle's code. Two workers do this:

    - A standard worker, for a hosted bundle, from the descriptors publish
      stored in the catalog from describe. Discovery, ``tools_search``, the
      LLM tool list, workflow steps and turn hooks then see the same
      commands and tools as for any other bundle.
    - A bundle worker, for the tenant's other bundles
      (``motet.core.bundles.tenant_proxies``), so its bundle's code can list
      and call them.

    ``proxy_command_class`` builds the same command class without
    registering it: the scheduler fires a tenant's scheduled bundle command
    through it on a worker that holds none of that tenant's bundles.

    - A command proxy is a command class whose data class accepts any
      fields and reports the descriptor's JSON Schema. ``motet.do`` and the
      invoker dispatch it by name. The router sends it to the bundle's
      seat (``bundle:<id>``), which validates the payload with the real
      class. A descriptor's ``streaming_enabled`` / ``stream_key`` set the
      command's stream with the runtime decorator's rule
      (``_apply_stream_config``).
    - A tool proxy is a registry entry with the descriptor's JSON Schema.
      Turns already run tools through ``core.tool_execution``, which the
      router sends to the bundle worker. A direct call of the registry entry
      dispatches ``core.tool_execution`` the same way and returns the tool's own
      output (its ``result``), as a local tool returns it.

Dependencies:
    - motet.core.commands: command registries, DistributedCommand, BaseCommandData
    - motet.core.tools.registry: tool registration
    - motet.core.bundles.hosting: descriptor catalog key

Usage:
    from motet.core.bundles.hosted_proxies import register_hosted_proxies
    commands, tools = register_hosted_proxies("sales", catalog["hosted_descriptors"])

Notes:
    - Commands and tools are ``<bundle>.<name>``. Workflows are not proxied.
    - Unload removes proxies with the bundle's namespace like any other
      bundle registration.
    - A proxy that reaches an executor raises: the router sent the command
      to a worker that has its descriptor and not its code.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

import structlog

if TYPE_CHECKING:
    from motet.core.commands.distributed import DistributedCommand

logger = structlog.get_logger(__name__)

DEFAULT_TIMEOUT_SECONDS = 60


class HostedProxyError(RuntimeError):
    """A proxy was executed on a worker that has the descriptor and not the code."""


def qualified_bundle_name(namespace: str, name: str) -> bool:
    """A bundle's command or tool is ``<namespace>.<name>``, in the bundle's namespace when it is known."""
    from motet_sdk.bundle_types import namespace_of

    parts = (name or "").split(".")
    return len(parts) == 2 and all(parts) and bool(namespace_of(name)) and (not namespace or parts[0] == namespace)


def bundle_scope(bundle_id: str, name: str) -> Any:
    """The registry scope of a bundle's tool: its namespace, and the bundle that serves it."""
    from motet.core.registry.base import RegistryScope
    from motet.core.registry.naming import namespace_from_qualified_name

    return RegistryScope(namespace=namespace_from_qualified_name(name), bundle_id=bundle_id)


def descriptor_data_class(command_type: str, schema: Dict[str, Any]) -> type:
    """A data class that accepts any fields and reports the descriptor's schema.

    The code that runs the command (the bundle process, or the worker that
    imported the bundle) validates the payload with the real class.
    """
    from motet.core.commands.base_command_data import BaseCommandData

    reported = dict(schema or {})

    class DescriptorCommandData(BaseCommandData):
        """Payload for a command registered from its descriptor; the code that runs it validates it."""

        model_config = {"extra": "allow"}

        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> Dict[str, Any]:  # type: ignore[override]
            return dict(reported)

    DescriptorCommandData.__name__ = f"DescriptorCommandData_{command_type.replace('.', '_').replace('-', '_')}"
    DescriptorCommandData.__qualname__ = DescriptorCommandData.__name__
    return DescriptorCommandData


def _command_class(
    command_type: str,
    data_class: type,
    *,
    timeout: int,
    priority: int,
    description: str,
    streaming_enabled: bool = False,
    stream_key: Optional[str] = None,
) -> "type[DistributedCommand]":
    from motet.core.commands.distributed import DistributedCommand

    class HostedBundleCommand(DistributedCommand):
        """Dispatches a bundle's command to the worker that runs its code."""

        _hosted_proxy = True

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            # The same stream rule as a runtime command: data.stream_key, the declared stream_key, the task's stream.
            self._apply_stream_config(streaming_enabled=streaming_enabled, stream_key=stream_key)

        @classmethod
        def _get_data_class(cls):
            return data_class

        def get_command_type(self) -> str:
            return command_type

        def _get_default_timeout(self) -> int:
            return timeout

        def _get_default_priority(self) -> int:
            return priority

        def _do_execute(self, worker_context: Dict[str, Any]) -> Dict[str, Any]:
            raise HostedProxyError(
                f"'{command_type}' runs on the worker that has its code; this worker has its descriptor only"
            )

    HostedBundleCommand.__doc__ = description or HostedBundleCommand.__doc__
    return HostedBundleCommand


def _routing_priority(value: Any) -> int:
    """The descriptor's priority when it is one the router routes by, else normal.

    A decorated command's own default (60) is its event priority, which the
    router refuses as a routing priority; the API dispatches bundle
    commands at normal priority too.
    """
    from motet.core.workers.observers import EventPriority
    from motet.core.workers.routing.strategies.base import RoutingPriority

    try:
        return RoutingPriority(int(value)).value
    except (TypeError, ValueError):
        return int(EventPriority.NORMAL.value)


def proxy_command_class(desc: Dict[str, Any]) -> "type[DistributedCommand]":
    """The proxy command class for one command descriptor, not registered anywhere."""
    command_type = str(desc["name"])
    data_class = descriptor_data_class(command_type, desc.get("schema") or {})
    return _command_class(
        command_type, data_class,
        timeout=int(desc.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS),
        priority=_routing_priority(desc.get("priority")),
        description=str(desc.get("description") or ""),
        streaming_enabled=bool(desc.get("streaming_enabled")),
        stream_key=desc.get("stream_key") or None,
    )


def _register_command(bundle_id: str, desc: Dict[str, Any], targeting: Optional[Dict[str, Any]]) -> str:
    from motet.core.commands.command_data_registry import register_command_data
    from motet.core.commands.command_type_registry import CommandImplementationType, command_type_registry

    command_type = str(desc["name"])
    timeout = int(desc.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
    priority = _routing_priority(desc.get("priority"))
    description = str(desc.get("description") or "")
    implementation = proxy_command_class(desc)
    data_class = implementation._get_data_class()
    command_type_registry.register_command(
        command_type=command_type,
        implementation=implementation,
        implementation_type=CommandImplementationType.CLASS_BASED,
        data_class=data_class,
        description=description or None,
        metadata={"timeout_seconds": timeout, "priority": priority, "hosted": True,
                  **({"targeting": targeting} if targeting else {})},
        bundle_id=bundle_id,
        hot_loadable=True,
        overwrite=True,
    )
    register_command_data(command_type, data_class, overwrite=True)
    return command_type


def _tool_func(tool_name: str):
    def run_on_bundle_worker(**params: Any) -> Any:
        from motet.core.commands.builtin.tool import tool_execution, tool_result_payload
        from motet.core.commands.command_data_classes import ToolExecutionData
        from motet.core.commands.decorator import get_motet_context

        try:
            motet = get_motet_context()
        except RuntimeError as exc:
            raise HostedProxyError(
                f"'{tool_name}' runs on the worker that has its code and needs a command context to dispatch"
            ) from exc
        response = motet.do(tool_execution, data=ToolExecutionData(tool_name=tool_name, parameters=params))
        return tool_result_payload(response)

    run_on_bundle_worker.__name__ = f"hosted_{tool_name.replace('.', '_').replace('-', '_')}"
    return run_on_bundle_worker


def _register_tool(bundle_id: str, desc: Dict[str, Any]) -> str:
    from motet.core.tools import registry as tool_registry

    name = str(desc["name"])
    schema = desc.get("schema")
    tool_registry.register(
        name,
        scope=bundle_scope(bundle_id, name),
        description=str(desc.get("description") or ""),
        func=_tool_func(name),
        tool_schema=schema if isinstance(schema, dict) else {},
        category=str(desc.get("category") or "general"),
        keywords=list(desc.get("keywords") or []),
        presentation=desc.get("presentation") or None,
        default_timeout_seconds=desc.get("timeout_seconds"),
    )
    return name


def register_hosted_proxies(
    bundle_id: str,
    descriptors: List[Dict[str, Any]],
    targeting: Optional[Dict[str, Any]] = None,
    *,
    namespace: str = "",
) -> Tuple[List[str], List[str]]:
    """Register command and tool proxies for the bundle ``bundle_id`` (names under ``namespace``, when known).

    Returns (commands, tools).
    """
    commands: List[str] = []
    tools: List[str] = []
    for desc in descriptors or []:
        if not isinstance(desc, dict):
            continue
        kind = str(desc.get("kind") or "")
        name = str(desc.get("name") or "")
        if kind not in ("command", "tool"):
            continue
        if not qualified_bundle_name(namespace, name):
            logger.warning("hosted_proxy_skipped_name", bundle_id=bundle_id, kind=kind, name=name)
            continue
        if kind == "command":
            commands.append(_register_command(bundle_id, desc, targeting))
        else:
            tools.append(_register_tool(bundle_id, desc))
    logger.info("hosted_proxies_registered", bundle_id=bundle_id, commands=commands, tools=tools)
    return commands, tools


def is_hosted_proxy(implementation: Any) -> bool:
    return bool(getattr(implementation, "_hosted_proxy", False))


__all__ = [
    "HostedProxyError",
    "descriptor_data_class",
    "is_hosted_proxy",
    "proxy_command_class",
    "register_hosted_proxies",
]
