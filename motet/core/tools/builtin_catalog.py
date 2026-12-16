"""
Motet - Built-in discovery catalog: the platform publishes the core tools as a catalog source

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    The canonical platform discovery catalog (``motet:fd:*``) holds what
    every tenant can find through ``core.tools_search``: the built-in
    ``core.*`` tools, the core workflows and the command types. Each
    tenant holds it as a blob (``catalog_blob``) next to its own sources
    (``tenant_catalog``).

    The platform worker publishes those built-ins as one catalog source,
    ``builtin:core``, through the source publisher every other source uses
    (``catalog_publisher``): a descriptor per tool, workflow and command,
    read from the platform worker's own registries. Publishing hash-skips
    unchanged documents and embeds only new or changed text through the
    embedding server. When the platform catalog changed, the publish gives
    every provisioned tenant the new blob (``tenant_catalog.refresh_tenant_catalogs``).

    It runs once per platform boot, in the background (the platform worker
    takes no request for it), by one platform member at a time
    (``lock:platform:builtin_catalog``), retrying while the embedding
    server starts. A boot whose descriptors equal the applied ones, on a
    platform catalog that holds them, embeds nothing and only checks each
    tenant's blob copy.

Dependencies:
    - motet.core.tools.catalog_publisher: source intents, apply, open_discovery_store
    - motet.core.tools.tenant_catalog: refresh_tenant_catalogs
    - motet.core.distributed.redis_manager: the publish lock

Usage:
    from motet.core.tools.builtin_catalog import publish_builtin_catalog_in_background
    publish_builtin_catalog_in_background(stack.tool_registry, WorkflowRegistry)   # platform worker boot

    descriptors = builtin_descriptors(store, tool_registry, WorkflowRegistry)
    result = publish_builtin_catalog(tool_registry, WorkflowRegistry)

Notes:
    - Only ``core.*`` tools are built-ins: MCP services and bundles publish
      their own sources, and user workflows are their own sources.
    - A descriptor holds what the catalog's item builders read (name,
      description, category, keywords, schema, scope keys), so a published
      built-in is indexed with the same text a registry rebuild gives it.
    - A built-in whose scope lookup fails is left out of the descriptors
      (warning ``function_discovery_scope_unresolved``) rather than published
      with wildcard scope.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import structlog

from motet.core.distributed.tenant_keys import scoped_lock_key

logger = structlog.get_logger(__name__)

SOURCE_ID = "builtin:core"
LOCK_KEY = scoped_lock_key(None, "builtin_catalog")
ATTEMPTS = 20
RETRY_SECONDS = 30.0


def _plain(value: Any) -> Any:
    """``value`` as JSON (a source intent is stored as JSON)."""
    return json.loads(json.dumps(value, default=str))


def builtin_descriptors(store: Any, tool_registry: Any, workflow_registry: Any) -> List[Dict[str, Any]]:
    """A descriptor per built-in tool, core workflow and command type, sorted by kind and name."""
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.tools.schema_normalizer import ToolSchemaNormalizer
    from motet.core.workflow.user_catalog import is_user_workflow_id

    descriptors: List[Dict[str, Any]] = []
    for name, tool in tool_registry.list_items().items():
        if not str(name).startswith("core."):
            continue
        tool_scope_keys = store._resolve_tool_scope_keys(tool_registry, name)
        if tool_scope_keys is None:
            continue  # scope lookup failed (logged): not published rather than published unscoped
        descriptors.append(_plain({
            "kind": "tool", "name": name, "description": tool.description or "",
            "category": tool.category or "general", "keywords": list(tool.keywords or []),
            # A model class in the registry; its JSON schema is what the item builder reads.
            "schema": ToolSchemaNormalizer.get_full_schema(tool) if tool.tool_schema else None,
            "scope_keys": tool_scope_keys,
        }))
    for workflow in workflow_registry.list_all():
        workflow_id = str(getattr(workflow, "workflow_id", "") or "")
        if not workflow.is_used_for_tool() or is_user_workflow_id(workflow_id):
            continue
        workflow_scope_keys = store._resolve_workflow_scope_keys(workflow_registry, workflow_id)
        if workflow_scope_keys is None:
            continue
        descriptors.append(_plain({
            "kind": "workflow", "name": workflow_id, "title": getattr(workflow, "name", "") or workflow_id,
            "description": getattr(workflow, "description", "") or "", "use_for": getattr(workflow, "use_for", "tool"),
            "metadata": getattr(workflow, "metadata", {}) or {}, "keywords": list(getattr(workflow, "keywords", []) or []),
            "scope_keys": workflow_scope_keys,
        }))
    for command_type in command_type_registry.get_all_registrations().keys():
        name = str(command_type)
        command_scope_keys = store._resolve_command_scope_keys(name)
        if command_scope_keys is None:
            continue
        # No description or schema: the command builder reads this process's command registry.
        descriptors.append({"kind": "command", "name": name, "scope_keys": command_scope_keys})
    return sorted(descriptors, key=lambda d: (d["kind"], d["name"]))


def _already_published(store: Any, descriptors: List[Dict[str, Any]]) -> bool:
    from motet.core.tools.catalog_publisher import load_source_intent, sources_missing_from_catalog

    intent = load_source_intent(None, SOURCE_ID)
    return (intent.get("status") == "applied" and intent.get("descriptors") == descriptors
            and SOURCE_ID not in sources_missing_from_catalog(None, store=store))


def publish_builtin_catalog(tool_registry: Any, workflow_registry: Any) -> Dict[str, Any]:
    """Publish the built-ins as source ``builtin:core``; every tenant then holds the platform's current blob.

    A changed catalog reaches the tenants through the publish
    (``apply_source_intent``); an unchanged one is still checked against
    each tenant's blob copy, once per platform boot.

    Raises:
        Exception: The publish or the refresh failed (the caller retries).
    """
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.tools import catalog_publisher as publisher

    lock = acquire_distributed_lock_sync("builtin_catalog", LOCK_KEY, ttl_seconds=600)
    if lock is None:
        return {"status": "held_elsewhere"}
    try:
        store = publisher.open_discovery_store(None)
        descriptors = builtin_descriptors(store, tool_registry, workflow_registry)
        if _already_published(store, descriptors):
            from motet.core.tools.tenant_catalog import refresh_tenant_catalogs

            refreshed = refresh_tenant_catalogs(embedding_dim=store._embedding_dim)
            return {"status": "unchanged", "descriptors": len(descriptors), "tenants_refreshed": len(refreshed)}
        publisher.persist_source_intent(tenant_id=None, source_id=SOURCE_ID, descriptors=descriptors)
        applied = publisher.apply_source_intent(tenant_id=None, source_id=SOURCE_ID, store=store)
        if applied.get("status") not in ("applied", "rebuilt"):
            raise RuntimeError(f"builtin catalog publish {applied.get('status')}: {applied}")
        return {"status": applied["status"], "descriptors": len(descriptors),
                "tenants_refreshed": applied.get("tenants_refreshed", 0)}
    finally:
        lock.release_sync()


def publish_builtin_catalog_in_background(tool_registry: Any, workflow_registry: Any) -> None:
    """``publish_builtin_catalog`` on a thread of its own, retrying while the embedding server starts."""
    from motet.core.workers.concurrency_primitives import WorkerThread, worker_sleep

    def _run() -> None:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                result = publish_builtin_catalog(tool_registry, workflow_registry)
                logger.info("builtin_catalog_published", attempt=attempt, **result)
                return
            except Exception as exc:  # retried: the embedding server may still be starting
                logger.warning("builtin_catalog_publish_failed", attempt=attempt, attempts=ATTEMPTS,
                               error=str(exc)[:300], error_type=type(exc).__name__)
                worker_sleep(RETRY_SECONDS)
        logger.error("builtin_catalog_not_published", attempts=ATTEMPTS)

    WorkerThread(target=_run, daemon=True).start()


__all__ = ["SOURCE_ID", "builtin_descriptors", "publish_builtin_catalog", "publish_builtin_catalog_in_background"]
