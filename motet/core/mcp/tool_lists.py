"""
Motet - MCP Tool Lists by Service Version

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    What an MCP server's ``tools/list`` answered, stored per server
    version so that a tenant's workers read it as data instead of starting
    a server to ask. A server's version is its installed
    ``mcp`` bundle version's: a hash of the list key its publish stored
    (``mcp_listing.list_version_key``: the bundle version, its image digest
    and ``TOOL_LIST_FORMAT``, what Motet keeps of each listed tool). A new
    image is a new version and a new list, and a list stored in an older
    format matches no reader. A configuration that names no bundle version
    has no version (``service_version`` raises).

    An installed version's list reaches a tenant's workers in its
    installed servers (``bundles.mcp_installs``). ``store_tool_list`` keeps
    a list at ``{tenant}:mcp:tools:{service_id}`` and ``load_tool_list``
    reads it there.

    The tools are kept as MCP spells them (``name``, ``description``,
    ``inputSchema``), which is what the worker's tool registration and the
    catalog descriptors read.

    Views. A server can list differently on a real connection than it did
    for the placeholder listing (a token's scopes, a runtime change it
    announces with ``notifications/tools/list_changed``). The worker that
    starts a shared instance, or reads that it announced a change, and
    sees it list differently stores the tenant's view
    (``mcp.link_tool_view``) at ``{tenant}:mcp:tools_view:{service_id}``,
    which the tenant's workers register in place of the stored list
    (``workers.mcp_watcher``); a per-user instance's list
    is the user's view of that server in that project: one field of the
    server's hash (``{tenant}:mcp:tools_person:{service_id}``, field
    the project and the principal), written whole, so two listings never
    lose each other's change and two projects never share an entry. A
    person's view names the tools it holds that the service's stored list
    lacks (``added``: each tool's name and the content hash its embedding
    is kept under, ``mcp.person_tool_vectors``; an empty hash is a tool
    with no embedding, found by its words only). A turn
    reads a user's views of every per-user server in one round trip
    (``load_user_views_sync``). A person's view is that person's listing,
    tenant text: each field is sealed under the tenant's key, bound to its
    tenant, project, person and server (``_sealed_view``), so nothing of
    it (version, tools, added tools) is in clear. A field that does not
    open is no view (logged ``mcp_person_tool_view_unreadable``); the
    server's next listing for that person writes it again. A server's hash is deleted when the rule
    its views were kept under changes or the server is uninstalled
    (``clear_person_views_sync``), and one person's fields when their
    lockbox entry for it is removed.
    A view for another version is ignored, and a view that agrees with the
    baseline again is cleared. ``load_effective_tool_list`` answers the
    tenant's view, then the list stored at the tenant's key.

    Changes. A reviewed server's listing is held to its review
    (``tool_review.ToolHold``), which reports what changed (new, removed,
    schema changed, description changed: names only). The worker that
    starts the server adds each report to
    ``{tenant}:mcp:tool_changes:{service_id}`` for the server's version
    (``record_tool_changes``); a new version, which a review publishes,
    starts a new report.

Dependencies:
    - motet.core.distributed.redis_manager: structured JSON reads and writes
    - motet.core.security.encrypted_payload_store: a person's view sealed under the tenant's key
    - motet.core.bundles.mcp_listing: list_version_key, what a version's publish listed
    - hashlib / json: the version hash

Usage:
    from motet.core.mcp.tool_lists import (
        service_version, store_tool_list, load_tool_list, load_tool_list_sync,
    )

    version = service_version(config)                                    # an installed version's
    await store_tool_list("weather", version, tools, tenant_id="acme")
    tools = await load_tool_list("weather", version, tenant_id="acme")
    tools = load_tool_list_sync("weather", version, tenant_id="acme")   # worker watcher
    tools = await load_effective_tool_list("weather", version, tenant_id="acme")  # view first

Notes:
    - Lists, views and their keys are the tenant's (``{tenant}:*``, which
      the Valkey gateway gives its seats read-write).
    - A list is a list of dicts; an empty list is a valid answer (a server
      with no tools) and is stored like any other.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
import hashlib
import json
import time
from typing import Any, Dict, Iterable, List, Optional

import structlog

logger = structlog.get_logger(__name__)

TOOL_LIST_SERVICE = "mcp_tool_lists"


# What Motet keeps of each listed tool. Raise it whenever that changes, so
# every list stored in the older shape stops matching and is listed again.
# 2: the server's display title (``title``, else ``annotations.title``).
TOOL_LIST_FORMAT = 2

DEFAULT_PROJECT = "default"
FIELD_SEPARATOR = "\x1f"


def service_version(config: Any) -> str:
    """A server's version: its installed mcp bundle version's (a config model or dict naming ``bundle_version``).

    The hash of what its publish listed (``mcp_listing.list_version_key``),
    so a new image is a new version and a new list. Raises ValueError for a
    configuration that names no bundle version.
    """
    if hasattr(config, "model_dump"):
        raw = config.model_dump(mode="json")
    elif isinstance(config, dict):
        raw = dict(config)
    else:
        raw = {}
    if not raw.get("bundle_version"):
        raise ValueError(f"MCP server {raw.get('service_id') or '?'!r} names no bundle version: it has no tool-list version")
    from motet.core.bundles.mcp_listing import list_version_key

    # A remote server runs the platform's bridge, so its version names no image on any backend.
    image = "" if raw.get("remote_url") or str(raw.get("transport") or "") == "remote" else str(raw.get("exec_image") or "")
    key = list_version_key(str(raw["bundle_version"]), image)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def tool_list_key(service_id: str, tenant_id: str) -> str:
    """``{tenant}:mcp:tools:{service}``; a list is always a tenant's."""
    owner = normalize_tenant_id(tenant_id)
    if not owner:
        raise ValueError(f"a tool list is a tenant's: no tenant for {service_id!r}")
    return f"{owner}:mcp:tools:{service_id}"


def tool_view_key(service_id: str, tenant_id: str) -> str:
    """A tenant's view of a service (``{tenant}:mcp:tools_view:{service}``)."""
    return f"{tenant_id}:mcp:tools_view:{service_id}"


def person_views_key(service_id: str, tenant_id: str) -> str:
    """Every person's view of one service: a hash, one field per project and person (``person_view_field``)."""
    return f"{tenant_id}:mcp:tools_person:{service_id}"


def person_view_field(principal_id: str, project_id: Optional[str] = None) -> str:
    """The field of one person's view in one project: the project, ``FIELD_SEPARATOR``, the principal."""
    project = str(project_id or "").strip() or DEFAULT_PROJECT
    principal = str(principal_id or "").strip()
    if not principal or FIELD_SEPARATOR in principal or FIELD_SEPARATOR in project:
        raise ValueError("a person's tool view needs a principal, and no separator in its project or principal")
    return f"{project}{FIELD_SEPARATOR}{principal}"


PERSON_VIEW_CONTEXT = "mcp_person_tool_view"
PERSON_VIEW_STORE = "mcp_person_tool_views"


def _person_binding(service_id: str, tenant_id: str, principal_id: str, project_id: Optional[str]) -> Any:
    """(key, isolation) a person's view of a server is sealed under: its field of the server's hash."""
    from motet.core.security.encrypted_payload_store import IsolationContext

    project = str(project_id or "").strip() or DEFAULT_PROJECT
    field = person_view_field(principal_id, project)
    return (f"{person_views_key(service_id, tenant_id)}:{field}",
            IsolationContext(tenant_id=tenant_id, project_id=project, principal_id=principal_id))


def _sealed_view(service_id: str, record: Dict[str, Any], *, tenant_id: str, principal_id: str,
                 project_id: Optional[str]) -> str:
    """The field a person's view is stored as: ``record`` sealed under the tenant's key (the envelope's text)."""
    from motet.core.security.encrypted_payload_store import get_sync_encrypted_payload_store

    key, isolation = _person_binding(service_id, tenant_id, principal_id, project_id)
    mapping = get_sync_encrypted_payload_store(PERSON_VIEW_STORE).seal_json(
        key=key, payload=record, isolation=isolation, context=PERSON_VIEW_CONTEXT)
    return str(mapping["_envelope"])


def _opened_view(raw: Any, service_id: str, *, tenant_id: str, principal_id: str,
                 project_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """One person's stored field opened as a dict; None for a missing one, and for one that does not open
    (logged), which the server's next listing for that person writes again. Raises when the tenant's key
    cannot be read."""
    from motet.core.security.encrypted_payload_store import get_sync_encrypted_payload_store
    from motet.core.security.record_errors import RecordUnreadable

    if raw is None:
        return None
    key, isolation = _person_binding(service_id, tenant_id, principal_id, project_id)
    envelope = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        found = get_sync_encrypted_payload_store(PERSON_VIEW_STORE).decrypt_json(
            key=key, data={"_envelope": envelope, "tenant_id": tenant_id, "project_id": isolation.project_id,
                           "principal_id": principal_id},
            isolation=isolation, context=PERSON_VIEW_CONTEXT)
    except RecordUnreadable as exc:
        logger.warning("mcp_person_tool_view_unreadable", service_id=service_id, tenant_id=tenant_id,
                       project_id=isolation.project_id, error=str(exc)[:200], note="read as no view")
        return None
    return found if isinstance(found, dict) else None


def same_tools(left: Optional[Iterable[Any]], right: Optional[Iterable[Any]]) -> bool:
    """Whether two lists offer the same tools (names, descriptions and schemas, in any order)."""
    if left is None or right is None:
        return left is None and right is None

    def _canonical(tools: Iterable[Any]) -> List[str]:
        return sorted(json.dumps(t, sort_keys=True, default=str) for t in tool_dicts(tools))

    return _canonical(left) == _canonical(right)


def tool_dicts(tools: Iterable[Any]) -> List[Dict[str, Any]]:
    """Tools as MCP spells them: a model's camelCase dump, or a dict with ``inputSchema``."""
    out: List[Dict[str, Any]] = []
    for tool in tools or []:
        if hasattr(tool, "model_dump"):
            item = tool.model_dump(by_alias=True, exclude_none=True)
        elif isinstance(tool, dict):
            item = dict(tool)
        else:
            continue
        if "inputSchema" not in item and "input_schema" in item:
            item["inputSchema"] = item.pop("input_schema")
        if str(item.get("name") or "").strip():
            out.append(item)
    return out


def _payload(service_id: str, version: str, tools: Iterable[Any], image: Optional[str]) -> Dict[str, Any]:
    return {
        "service_id": service_id,
        "version": version,
        "image": image or "",
        "tools": tool_dicts(tools),
        "listed_at": time.time(),
    }


def _tools_for(record: Optional[Dict[str, Any]], version: str, image: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(record, dict) or record.get("version") != version:
        return None
    listed_from = str(record.get("image") or "")
    if image and listed_from and listed_from != image:
        return None
    tools = record.get("tools")
    return list(tools) if isinstance(tools, list) else None


async def store_tool_list(
    service_id: str, version: str, tools: Iterable[Any], *, tenant_id: str, image: Optional[str] = None,
) -> str:
    """Store a server version's tool list in its tenant's key."""
    from motet.core.distributed.redis_manager import store_structured_data

    key = tool_list_key(service_id, tenant_id)
    payload = _payload(service_id, version, tools, image)
    await store_structured_data(TOOL_LIST_SERVICE, key, payload, format_type="json_string")
    logger.info("mcp_tool_list_stored", key=key, version=version, tools=len(payload["tools"]))
    return key


def store_tool_list_sync(
    service_id: str, version: str, tools: Iterable[Any], *, tenant_id: str, image: Optional[str] = None,
) -> str:
    """``store_tool_list`` for a sync caller."""
    from motet.core.distributed.redis_manager import store_structured_data_sync

    key = tool_list_key(service_id, tenant_id)
    store_structured_data_sync(TOOL_LIST_SERVICE, key, _payload(service_id, version, tools, image),
                               format_type="json_string")
    return key


async def load_tool_list(
    service_id: str, version: str, *, tenant_id: Optional[str], image: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """The tenant's stored list for this version; ``None`` when it has none (or no tenant)."""
    from motet.core.distributed.redis_manager import retrieve_structured_data

    if not normalize_tenant_id(tenant_id):
        return None
    key = tool_list_key(service_id, str(tenant_id))
    try:
        record = await retrieve_structured_data(TOOL_LIST_SERVICE, key, format_type="json_string")
    except Exception as exc:
        logger.warning("mcp_tool_list_read_failed", key=key, error=str(exc))
        return None
    return _tools_for(record, version, image)


def load_tool_list_sync(
    service_id: str, version: str, *, tenant_id: Optional[str], image: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """``load_tool_list`` for synchronous callers (the worker's MCP watcher thread)."""
    from motet.core.distributed.redis_manager import retrieve_structured_data_sync

    if not normalize_tenant_id(tenant_id):
        return None
    key = tool_list_key(service_id, str(tenant_id))
    try:
        record = retrieve_structured_data_sync(TOOL_LIST_SERVICE, key, format_type="json_string")
    except Exception as exc:
        logger.warning("mcp_tool_list_read_failed", key=key, error=str(exc))
        return None
    return _tools_for(record, version, image)


def store_tool_view(
    service_id: str, version: str, tools: Optional[Iterable[Any]], *, tenant_id: str, principal_id: Optional[str] = None,
    project_id: Optional[str] = None, added: Optional[Dict[str, str]] = None,
) -> str:
    """Store a tenant's view, or with ``principal_id`` that person's view in ``project_id``; ``tools=None`` clears it.

    Synchronous: the worker that listed the server writes it from that
    listing's own thread. A person's view is one field of the server's
    hash, set or deleted in one command. ``added`` (a person's view only)
    names the view's tools the service's stored list lacks, each with the
    content hash of its embedding (``""`` for none).
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client, store_structured_data_sync

    if principal_id:
        key = person_views_key(service_id, tenant_id)
        field = person_view_field(principal_id, project_id)
        client = get_sync_redis_client()
        if tools is None:
            client.hdel(key, field)
        else:
            record: Dict[str, Any] = {"version": version, "tools": tool_dicts(tools), "listed_at": time.time()}
            if added:
                record["added"] = {str(name): str(digest or "") for name, digest in added.items()}
            client.hset(key, field, _sealed_view(service_id, json.loads(json.dumps(record, default=str)),
                                                 tenant_id=tenant_id, principal_id=principal_id,
                                                 project_id=project_id))
        logger.info("mcp_tool_view_stored", key=key, service_id=service_id, version=version, per_person=True,
                    cleared=tools is None)
        return key
    key = tool_view_key(service_id, tenant_id)
    payload = {
        "service_id": service_id,
        "version": version,
        "tools": tool_dicts(tools) if tools is not None else None,
        "listed_at": time.time(),
    }
    store_structured_data_sync(TOOL_LIST_SERVICE, key, payload, format_type="json_string")
    logger.info("mcp_tool_view_stored", key=key, version=version, cleared=tools is None)
    return key


async def load_tool_view(service_id: str, version: str, *, tenant_id: str) -> Optional[List[Dict[str, Any]]]:
    """A tenant's view for this version, or None."""
    from motet.core.distributed.redis_manager import retrieve_structured_data

    key = tool_view_key(service_id, tenant_id)
    try:
        record = await retrieve_structured_data(TOOL_LIST_SERVICE, key, format_type="json_string")
    except Exception as exc:
        logger.warning("mcp_tool_list_read_failed", key=key, error=str(exc))
        return None
    return _tools_for(record, version, None)


def load_tool_view_sync(
    service_id: str, version: str, *, tenant_id: str, principal_id: Optional[str] = None,
    project_id: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """A tenant's view for this version, or with ``principal_id`` that person's in ``project_id``; None when none."""
    from motet.core.distributed.redis_manager import get_sync_redis_client, retrieve_structured_data_sync

    key = person_views_key(service_id, tenant_id) if principal_id else tool_view_key(service_id, tenant_id)
    try:
        if principal_id:
            record = _opened_view(get_sync_redis_client().hget(key, person_view_field(principal_id, project_id)),
                                  service_id, tenant_id=tenant_id, principal_id=principal_id, project_id=project_id)
        else:
            record = retrieve_structured_data_sync(TOOL_LIST_SERVICE, key, format_type="json_string")
    except Exception as exc:
        logger.warning("mcp_tool_list_read_failed", key=key, error=str(exc))
        return None
    return _tools_for(record, version, None)


def clear_tool_view_sync(service_id: str, *, tenant_id: str) -> None:
    """Drop the organization's view of a server: the rule it was kept under changed, or the server is gone."""
    from motet.core.distributed.redis_manager import get_sync_redis_client

    get_sync_redis_client().delete(tool_view_key(service_id, tenant_id))


def clear_person_views_sync(service_id: str, *, tenant_id: str, principal_id: Optional[str] = None,
                            project_ids: Optional[Iterable[str]] = None) -> int:
    """Drop people's views of a server; how many keys or fields went.

    Every person's (the rule the views were kept under changed, or the
    server is gone), or with ``principal_id`` that person's: in
    ``project_ids``, else in every project.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client

    client = get_sync_redis_client()
    key = person_views_key(service_id, tenant_id)
    if not principal_id:
        return int(client.delete(key) or 0)
    if project_ids is not None:
        doomed = [person_view_field(principal_id, project) for project in project_ids]
    else:
        suffix = f"{FIELD_SEPARATOR}{principal_id}"
        doomed = []
        for raw in client.hkeys(key) or []:
            field = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            if field.endswith(suffix):
                doomed.append(field)
    return int(client.hdel(key, *doomed) or 0) if doomed else 0


def load_user_views_sync(tenant_id: str, principal_id: str, service_ids: Iterable[str], *,
                         project_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """One person's views in ``project_id`` of ``service_ids``: ``{service_id: {version, tools, added}}`` (``added``
    only when the view has added tools), one round trip.

    Raises when the views cannot be read: the caller decides what an
    unreadable view means (``user_tool_views`` offers no MCP tool).
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client

    wanted = [str(s) for s in service_ids if s]
    if not wanted:
        return {}
    field = person_view_field(principal_id, project_id)
    pipe = get_sync_redis_client().pipeline(transaction=False)
    for service_id in wanted:
        pipe.hget(person_views_key(service_id, tenant_id), field)
    views: Dict[str, Dict[str, Any]] = {}
    for service_id, raw in zip(wanted, pipe.execute()):
        found = _opened_view(raw, service_id, tenant_id=tenant_id, principal_id=principal_id, project_id=project_id)
        if found is not None:
            views[service_id] = found
    return views


def tool_changes_key(service_id: str, tenant_id: str) -> str:
    """``{tenant}:mcp:tool_changes:{service}``: what a remote server's listings changed against its review."""
    owner = normalize_tenant_id(tenant_id)
    if not owner:
        raise ValueError(f"a change report is a tenant's: no tenant for {service_id!r}")
    return f"{owner}:mcp:tool_changes:{service_id}"


def _merged_changes(old: Optional[Dict[str, Any]], version: str, changes: Dict[str, List[str]]) -> Dict[str, Any]:
    now = time.time()
    same = isinstance(old, dict) and old.get("version") == version
    kinds: Dict[str, List[str]] = dict((old or {}).get("changes") or {}) if same else {}
    for kind, names in changes.items():
        kinds[kind] = sorted(set(kinds.get(kind) or []) | {str(n) for n in names})
    return {"version": version, "changes": kinds,
            "first_seen": (old or {}).get("first_seen", now) if same else now, "last_seen": now}


def record_tool_changes(service_id: str, version: str, changes: Dict[str, List[str]], *, tenant_id: str) -> bool:
    """Add one listing's changes to the server's report for ``version``; True when the report grew.

    A report is the union of every listing's changes for one version (each
    person's listing of a per-person server included), by kind, names only;
    a report for another version is replaced. Nothing is written when the
    listing adds nothing. Synchronous, as ``store_tool_view`` is.
    """
    from motet.core.distributed.redis_manager import retrieve_structured_data_sync, store_structured_data_sync

    if not any(changes.values()):
        return False
    key = tool_changes_key(service_id, tenant_id)
    old = retrieve_structured_data_sync(TOOL_LIST_SERVICE, key, format_type="json_string")
    merged = _merged_changes(old if isinstance(old, dict) else None, version, changes)
    if isinstance(old, dict) and old.get("version") == version and old.get("changes") == merged["changes"]:
        return False
    store_structured_data_sync(TOOL_LIST_SERVICE, key, merged, format_type="json_string")
    logger.info("mcp_tool_changes_recorded", key=key, version=version,
                **{kind: len(names) for kind, names in merged["changes"].items()})
    return True


def load_tool_changes_sync(service_id: str, version: str, *, tenant_id: str) -> Optional[Dict[str, Any]]:
    """The server's change report for ``version`` (``{version, changes, first_seen, last_seen}``), or None."""
    from motet.core.distributed.redis_manager import retrieve_structured_data_sync

    key = tool_changes_key(service_id, tenant_id)
    try:
        record = retrieve_structured_data_sync(TOOL_LIST_SERVICE, key, format_type="json_string")
    except Exception as exc:
        logger.warning("mcp_tool_changes_read_failed", key=key, error=str(exc))
        return None
    if not isinstance(record, dict) or record.get("version") != version or not record.get("changes"):
        return None
    return record


def clear_tool_changes_sync(service_id: str, *, tenant_id: str) -> None:
    """Drop the server's change report (a new version was reviewed, or the server was removed)."""
    from motet.core.distributed.redis_manager import get_sync_redis_client

    get_sync_redis_client().delete(tool_changes_key(service_id, tenant_id))


async def load_effective_tool_list(
    service_id: str, version: str, *, tenant_id: Optional[str], image: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """What a tenant's server offers: the tenant's view, else its stored list."""
    if tenant_id:
        view = await load_tool_view(service_id, version, tenant_id=tenant_id)
        if view is not None:
            return view
    return await load_tool_list(service_id, version, tenant_id=tenant_id, image=image)


def load_effective_tool_list_sync(
    service_id: str, version: str, *, tenant_id: Optional[str], image: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """``load_effective_tool_list`` for synchronous callers (the worker's MCP watcher)."""
    if tenant_id:
        view = load_tool_view_sync(service_id, version, tenant_id=tenant_id)
        if view is not None:
            return view
    return load_tool_list_sync(service_id, version, tenant_id=tenant_id, image=image)
