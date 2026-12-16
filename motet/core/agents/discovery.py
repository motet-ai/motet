"""
Motet - Agent Discovery Services

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Shared discovery/synchronization services for agents. Provides
    helper functions to serialize agent configs (including model, loop limits,
    skills, and metadata), sync bundle-defined agent configs from shared
    catalogs/artifacts into local process registry state, list role-filtered
    visible agents for API/command/tool callers, and resolve the agent a
    request names for an organization from a process that loads no bundles.

Dependencies:
    - motet.core.agents.registry: AgentConfig and registry access
    - motet.core.bundles.bundle_catalog: bundle catalog list
    - motet.core.bundles.bundle_registry_ops: package fetch
    - motet.core.bundles.bundle_manifest: a bundle's agent configs
    - motet.core.bundles.bundle_registry, registry_views: the registries an
      organization sees and their generations
    - motet.core.distributed.redis_manager: Redis client for shared catalog reads
    - motet.core.workers.concurrency_primitives: the lock on the kept agents

Usage:
    from motet.core.agents.discovery import list_visible_agents
    agents = list_visible_agents(principal_roles=["motet-admin"], tenant_id="operator")

    from motet.core.agents.discovery import agent_for_tenant, principal_may_access_agent
    qualified_id, config = agent_for_tenant("helper", "acme")    # ("support.helper", its config)
    qualified_id, config = agent_for_tenant("nope.nobody", "acme")   # config None: acme has no such agent
    allowed = config is not None and principal_may_access_agent(config, roles, tenant_id="acme")

Notes:
    - Sync behavior is process-local; it updates the current process registry.
    - Listing behavior expects registry to already be hydrated during deploy/startup.
    - An agent's surfaces are the listing tenant's override when it has
      one (``motet.core.surfaces``), else the agent's configured list.
    - A process that loads no bundles (the API) holds the core agents only.
      ``agent_for_tenant`` is how it learns of any agent: a bundle agent's
      id, aliases and config come from the catalogs of the bundles the
      organization has installed, and nothing is added to the process
      registry, since two organizations may each have an agent of the same
      name.
    - An organization's installed agents are kept per process and read again
      when the generation of its registry or the platform's moves (a deploy
      moves it), so a lookup of a kept organization is one read per
      registry. ``INSTALLED_AGENTS_KEPT`` organizations are kept (about
      10 KB an agent); past that the one read longest ago is read again
      when next asked for.
"""

from __future__ import annotations

from motet.core.constants import AGENT_MAX_ITERATIONS
from collections import OrderedDict
import io
import tarfile
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

import structlog
from motet_sdk.bundle_types import declared_namespace

from motet.core.workers.concurrency_primitives import WorkerLock

from .registry import AgentConfig, _namespace_of_config, _qualified_id, get_agent_registry

logger = structlog.get_logger(__name__)


def serialize_agent_config(cfg: AgentConfig, *, tenant_id: Optional[str] = None,
                           surfaces: Any = None) -> Dict[str, Any]:
    """Convert AgentConfig to an API-safe dict; its surfaces are as ``tenant_id``'s override (or ``surfaces``'s) has them."""
    bundle_id = getattr(cfg, "bundle_id", None)
    namespace = getattr(cfg, "namespace", None)
    bare_agent_id = str(getattr(cfg, "agent_id", "") or "")
    qualified_id = f"{namespace}.{bare_agent_id}" if namespace else f"core.{bare_agent_id}"
    tool_filter = getattr(cfg, "tool_filter", None)
    turn_hooks = getattr(cfg, "turn_hooks", None)
    config_surfaces = getattr(cfg, "allowed_surface_ids", None)
    effective_surfaces: Optional[List[str]] = None
    try:
        from motet.core.surfaces import resolve_effective_allowlist

        effective_surfaces = resolve_effective_allowlist(
            qualified_agent_id=qualified_id,
            config_allowed_surface_ids=(
                list(config_surfaces) if config_surfaces is not None else None
            ),
            tenant_id=tenant_id,
            registry=surfaces,
        )
    except Exception as e:
        logger.warning(
            "agent_surface_allowlist_resolve_failed",
            qualified_id=qualified_id,
            error=str(e),
        )
        if isinstance(config_surfaces, list) and config_surfaces:
            effective_surfaces = [str(x) for x in config_surfaces if str(x).strip()]
        else:
            effective_surfaces = None
    reasoning_effort = getattr(cfg, "reasoning_effort", None)
    metadata = getattr(cfg, "metadata", None)
    skill_ids = getattr(cfg, "skill_ids", None)
    return {
        "qualified_id": qualified_id,
        "agent_id": bare_agent_id,
        "bundle_id": bundle_id,
        "display_name": str(getattr(cfg, "display_name", "") or ""),
        "description": str(getattr(cfg, "description", "") or ""),
        "allowed_roles": list(getattr(cfg, "allowed_roles", ["*"]) or ["*"]),
        "selectable": bool(getattr(cfg, "selectable", True)),
        "aliases": list(getattr(cfg, "aliases", []) or []),
        "system_prompt": str(getattr(cfg, "system_prompt", "") or ""),
        "tool_filter": tool_filter.model_dump() if tool_filter is not None else {},
        "turn_hooks": turn_hooks.model_dump() if turn_hooks is not None else {},
        # null means all catalog surfaces (ADR-0083 / surfaces catalog)
        "allowed_surface_ids": effective_surfaces,
        "model_provider": getattr(cfg, "model_provider", None),
        "model_name": getattr(cfg, "model_name", None),
        "model_profile_name": getattr(cfg, "model_profile_name", None),
        "temperature": float(getattr(cfg, "temperature", 0.2)),
        "max_iterations": int(getattr(cfg, "max_iterations", AGENT_MAX_ITERATIONS)),
        "max_model_calls": getattr(cfg, "max_model_calls", None),
        "max_tools": int(getattr(cfg, "max_tools", 20)),
        "enable_thinking": bool(getattr(cfg, "enable_thinking", False)),
        "reasoning_effort": str(reasoning_effort) if reasoning_effort is not None else None,
        "conversation_id_prefix": getattr(cfg, "conversation_id_prefix", None),
        "metadata": dict(metadata) if isinstance(metadata, dict) else None,
        "skill_ids": list(skill_ids) if isinstance(skill_ids, list) else None,
        "skill_mode": str(getattr(cfg, "skill_mode", "allowlist") or "allowlist"),
        "skill_max_per_turn": int(getattr(cfg, "skill_max_per_turn", 3)),
        "output_contract": (
            cfg.output_contract.model_dump()
            if getattr(cfg, "output_contract", None) is not None
            else None
        ),
        "handoffs": list(getattr(cfg, "handoffs", None) or []),
    }


def _catalog_agent_config(bundle_id: str, catalog: Dict[str, Any], raw_config: Dict[str, Any]) -> AgentConfig:
    """One of a bundle catalog's agent configs as the registry holds it: under the bundle and its namespace."""
    return AgentConfig(**{**raw_config, "bundle_id": bundle_id, "namespace": declared_namespace(catalog)})


class _InstalledAgents(NamedTuple):
    """The agents of the bundles one organization has installed, as its registries stood at ``generations``."""

    generations: Tuple[Tuple[str, str], ...]
    configs: Dict[str, AgentConfig]
    aliases: Dict[str, str]


# How many organizations' installed agents a process keeps; the one read longest ago goes first and
# is read again when next asked for. An organization's agents take about 10 KB each (six agents:
# 60 KB), and one with no bundle agents under 1 KB, so 2,048 organizations of six agents are about
# 125 MB.
INSTALLED_AGENTS_KEPT = 2048
# {tenant: its installed agents}, in the order they were last read.
_installed: "OrderedDict[str, _InstalledAgents]" = OrderedDict()
_installed_lock = WorkerLock()


def _read_installed_agents(redis_client: Any, tenant_id: str, generations: Tuple[Tuple[str, str], ...]) -> _InstalledAgents:
    """Build ``tenant_id``'s installed agents from its bundle catalogs, as a worker registers them.

    Bundles in id order and each bundle's agents in file order, which is the
    order a worker registers them in: an agent whose config does not
    validate, or whose alias another agent already holds, is logged and left
    out, as it is on a worker.
    """
    from motet.core.bundles.bundle_catalog import _list_all_catalogs

    registry = get_agent_registry()
    configs: Dict[str, AgentConfig] = {}
    aliases: Dict[str, str] = {}
    for bundle_id, catalog in sorted((_list_all_catalogs(redis_client, tenant_id=tenant_id) or {}).items()):
        for raw_config in catalog.get("agent_configs") or []:
            if not isinstance(raw_config, dict):
                continue
            try:
                config = _catalog_agent_config(bundle_id, catalog, raw_config)
                qualified_id = _qualified_id(_namespace_of_config(config), config.agent_id)
                claimed = [a.strip() for a in (config.aliases or []) if a and a.strip()]
                for alias in claimed:
                    holder = registry.alias_target(alias) or aliases.get(alias)
                    if "." in alias or (holder is not None and holder != qualified_id):
                        raise ValueError(f"alias {alias!r} of {qualified_id} is not usable (held by {holder})")
            except Exception as exc:
                logger.error("installed_agent_config_unusable", tenant_id=tenant_id, bundle_id=bundle_id,
                             agent_id=str(raw_config.get("agent_id") or ""), error=str(exc),
                             error_type=type(exc).__name__)
                continue
            configs[qualified_id] = config
            aliases.update({alias: qualified_id for alias in claimed})
    return _InstalledAgents(generations, configs, aliases)


def _installed_agents(tenant_id: str) -> _InstalledAgents:
    """``tenant_id``'s installed agents, read again only when a registry it sees has moved to a new generation.

    The registries are the organization's own and the platform's (its shared
    installs); a deploy advances their generations, which is also what tells
    a worker to load again. Raises when Valkey cannot be read.
    """
    from motet.core.bundles import bundle_registry, registry_views
    from ..distributed.redis_manager import get_sync_redis_client

    redis_client = get_sync_redis_client("agent_lookup")
    generations = tuple(
        (owner, str(bundle_registry.generation(redis_client, owner)))
        for owner in registry_views.read_owners(redis_client, tenant_id)
    )
    with _installed_lock:
        held = _installed.get(tenant_id)
        if held is not None and held.generations == generations:
            _installed.move_to_end(tenant_id)
            return held
    # Generations first, catalogs after: a deploy in between leaves newer agents under the older
    # generations, and the next lookup reads again.
    read = _read_installed_agents(redis_client, tenant_id, generations)
    with _installed_lock:
        _installed[tenant_id] = read
        _installed.move_to_end(tenant_id)
        while len(_installed) > INSTALLED_AGENTS_KEPT:
            _installed.popitem(last=False)
    return read


def forget_installed_agents() -> None:
    """Drop every organization's installed agents kept here; the next lookup reads them again."""
    with _installed_lock:
        _installed.clear()


def agent_for_tenant(raw_id: Optional[str], tenant_id: Optional[str]) -> Tuple[str, Optional[AgentConfig]]:
    """The agent a request names, as ``tenant_id`` has it: its qualified id, and its config or None.

    None is "the organization has no such agent". A name resolves as it does
    on the organization's workers: empty is the default agent, a qualified
    id is itself, then an alias of an agent registered in this process, an
    alias of an agent of a bundle the organization has installed, and a
    bare core agent name. The config is this process's (the core agents
    everywhere, a bundle's where it is loaded), else the installed bundle's.
    Raises when the organization's registries cannot be read: the caller
    cannot tell then, and must not answer "unknown".
    """
    from ..distributed.tenant_keys import normalize_tenant_id

    registry = get_agent_registry()
    raw = (raw_id or "").strip()
    tenant = normalize_tenant_id(tenant_id)
    installed: Optional[_InstalledAgents] = None
    if raw and "." not in raw and registry.alias_target(raw) is None and tenant:
        installed = _installed_agents(tenant)
    qualified_id = (installed.aliases.get(raw) if installed is not None else None) or registry.resolve_id(raw)

    config = registry.get(qualified_id)
    if config is not None or qualified_id.startswith("core.") or "." not in qualified_id or not tenant:
        return qualified_id, config
    if installed is None:
        installed = _installed_agents(tenant)
    return qualified_id, installed.configs.get(qualified_id)


def sync_bundle_agents_into_registry() -> int:
    """
    Sync bundle-defined agents from Redis catalogs/artifacts into local registry.

    Returns the number of agent configs registered from bundle catalogs.
    """
    try:
        from ..distributed.redis_manager import get_sync_redis_client
        from motet.core.bundles.bundle_catalog import _list_all_catalogs
        from motet.core.bundles.bundle_registry_ops import _fetch_artifact
        from motet.core.bundles.bundle_manifest import _extract_bundle_agents_configs

        redis_client = get_sync_redis_client("agent_list_command")
        catalogs = _list_all_catalogs(redis_client) or {}
        registry = get_agent_registry()

        catalog_bundle_ids: Set[str] = set(catalogs.keys())
        local_bundle_ids: Set[str] = {
            str(getattr(cfg, "bundle_id", "") or "")
            for cfg in registry.list()
            if getattr(cfg, "bundle_id", None)
        }

        for stale_bundle_id in sorted(local_bundle_ids - catalog_bundle_ids):
            registry.unregister_bundle(stale_bundle_id)

        synced = 0
        for bundle_id, catalog in sorted(catalogs.items()):
            raw_configs = catalog.get("agent_configs") or []
            parsed_configs: List[Dict[str, Any]] = []

            if isinstance(raw_configs, list) and raw_configs:
                parsed_configs = [cfg for cfg in raw_configs if isinstance(cfg, dict)]
            else:
                bundle_version = str(catalog.get("bundle_version") or "").strip()
                if bundle_version:
                    artifact = _fetch_artifact(redis_client, bundle_id, bundle_version)
                    if artifact:
                        bundle_files: Dict[str, bytes] = {}
                        try:
                            with tarfile.open(fileobj=io.BytesIO(artifact), mode="r:gz") as tar:
                                for member in tar.getmembers():
                                    if not member.isfile():
                                        continue
                                    name = member.name
                                    if name.startswith("/") or ".." in name:
                                        continue
                                    fh = tar.extractfile(member)
                                    if fh is None:
                                        continue
                                    bundle_files[name] = fh.read()
                            parsed_configs = _extract_bundle_agents_configs(
                                declared_namespace(catalog),
                                bundle_files=bundle_files,
                                strict=False,
                            )
                        except Exception as e:
                            logger.warning(
                                "agent_catalog_artifact_parse_failed",
                                bundle_id=bundle_id,
                                bundle_version=bundle_version,
                                error=str(e),
                            )

            registry.unregister_bundle(bundle_id)
            for raw_cfg in parsed_configs:
                try:
                    registry.register_agent(_catalog_agent_config(bundle_id, catalog, raw_cfg))
                    synced += 1
                except Exception as e:
                    logger.warning(
                        "agent_catalog_register_failed",
                        bundle_id=bundle_id,
                        error=str(e),
                    )
        return synced
    except Exception as e:
        logger.warning("agent_catalog_sync_failed", error=str(e))
        return 0


def principal_may_access_agent(
    agent_config: AgentConfig,
    principal_roles: Optional[List[str]] = None,
    *,
    tenant_id: Optional[str],
) -> bool:
    """Return whether a principal's roles may use or list an agent.

    Same predicate as ``agent_turn``: ``allowed_roles`` containing ``*``
    is unrestricted; otherwise the principal must share at least one role
    that applies in ``tenant_id`` (``scope_roles``: a reserved name, or
    ``motet-admin`` outside ``operator``, never matches).
    """
    from motet.core.security.platform_roles import scope_roles

    allowed_roles = list(getattr(agent_config, "allowed_roles", ["*"]) or ["*"])
    if "*" in allowed_roles:
        return True
    roles, _ignored = scope_roles(principal_roles or [], tenant_id)
    return any(role in allowed_roles for role in roles)


def list_visible_agents(
    principal_roles: Optional[List[str]] = None, *, tenant_id: Optional[str]
) -> List[Dict[str, Any]]:
    """Return role-filtered agent records from the current local registry state."""
    from motet.core.distributed.tenant_keys import normalize_tenant_id
    from motet.core.surfaces import SurfaceRegistry

    roles = list(principal_roles or [])
    surfaces = SurfaceRegistry(tenant_id) if normalize_tenant_id(tenant_id) else None  # one read per list
    out: List[Dict[str, Any]] = []
    for cfg in get_agent_registry().list():
        if not principal_may_access_agent(cfg, roles, tenant_id=tenant_id):
            continue
        out.append(serialize_agent_config(cfg, surfaces=surfaces))
    out.sort(key=lambda item: str(item.get("qualified_id", "")))
    return out


__all__ = [
    "INSTALLED_AGENTS_KEPT",
    "agent_for_tenant",
    "forget_installed_agents",
    "serialize_agent_config",
    "sync_bundle_agents_into_registry",
    "list_visible_agents",
    "principal_may_access_agent",
]

