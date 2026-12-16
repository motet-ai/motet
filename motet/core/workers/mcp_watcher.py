"""
Motet - Worker MCP tool watcher

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    The worker-side MCP tool watcher: registers the tools of its tenant's
    MCP servers and keeps them in step as servers are installed, changed,
    disabled or removed; started once per worker process, stopped for a
    snapshot.

    A worker's servers are its tenant's installed mcp bundle versions
    (``mcp_installs``). A server is ready as soon as it is installed, and
    its seat starts on the first call. Its tools are the effective list
    for its installed version: the organization's view of it when a
    running instance listed differently (``mcp.link_tool_view``), else the
    list its publish stored. The platform announces a change to the
    tenant's installs, or to a server's view, on the tenant's signal
    channel (``server_control.signals_channel``: ``service_ready:{id}`` /
    ``service_removed:{id}``), which the watcher subscribes to.

Dependencies:
    - structlog: Structured logging and observability
    - threading: Watcher daemon thread
    - redis: the watcher's own one-connection pool for its pubsub
    - motet.core.distributed.snapshot_state: closes a live watcher's pubsub socket at quiesce

Usage:
    from motet.core.workers.mcp_watcher import ensure_mcp_watcher_started
    ensure_mcp_watcher_started(worker_id, tool_registry)

Notes:
    - The watcher is the only worker-side MCP component; it runs in the
      Taskiq worker process and is PID-aware.
    - A ready service's tools are read as data, never asked of a server
      (``_stored_tool_list``). The organization's view is held to the
      install's review as it is read: for a server held to its review only
      the reviewed tools, and for one the organization trusts to change
      every tool but the ones its review turned off.
    - A service's tools register in one ``ToolRegistry.register_many`` batch
      (one lock, one log line per service). A seat's console drains at
      serial speed; a debug line per tool there would block every logging
      thread, including the claim that starts the watcher.
    - The watcher's pubsub reads on a one-connection pool of its own, with
      no health-check PING, and only the watcher thread reads or closes it
      (``_own_pubsub_client``): a pubsub closed from another thread hands
      its connection back to a pool while the watcher still reads it, and
      redis-py's pubsub retry then reconnects it under both threads.
    - ``stop_mcp_watcher`` sets the stop, bumps the watcher generation,
      clears the started flag and waits up to
      ``MOTET_MCP_WATCHER_STOP_WAIT_SECONDS`` (5) for the thread, whose
      steady-state read returns every ``MOTET_MCP_WATCHER_STOP_POLL_SECONDS``
      (1) to check the stop, then closes its pubsub. A thread busy in a
      discovery past that wait reads nothing more, and the snapshot reset
      (``mcp_watcher_pubsub``) closes its socket, so a hibernate snapshot
      holds no live subscription. Discovery threads that outlive a stop
      (including threads frozen inside a VM snapshot and woken in a
      restored clone) are generation-fenced: they discard their result
      instead of registering tools or retrying against dead streams.
    - Service discovery during catch-up/poll runs in parallel
      (``MOTET_MCP_WATCHER_DISCOVERY_MAX_WORKERS``, default
      ``min(4, cpu_count)``; explicit override uncapped).
    - Readiness writes are debounced
      (``MOTET_MCP_READINESS_WRITE_MIN_INTERVAL_SECONDS``, default 2 s):
      a burst of ``service_ready`` events produces a leading write plus one
      trailing flush instead of a full tool-roster write per service.
    - A service whose discovery keeps failing backs off
      exponentially (``MOTET_MCP_DISCOVERY_RETRY_BACKOFF_BASE_SECONDS`` /
      ``_MAX_SECONDS``, default 30 s → 300 s cap) instead of being retried
      on every poll cycle; a fresh ``service_ready`` signal clears the
      backoff.
    - A worker with no tenant (a blank, a platform worker) and a hosted
      bundle's worker start no watcher.
    - Service YAML ``presentation`` merges a service default with per-tool
      overrides onto each RegisteredTool (observation_clip,
      observation_media, drop_arguments, activity); without a configured
      ``activity`` the server's own tool title is the row label when it
      passes the label rule (``mcp_tool_presentation``).
"""

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple

import structlog

from motet.core.workers.concurrency_primitives import WorkerLock
from motet.core.utils.env import env_flag, env_float, env_int
from motet.core.utils.redis_decode import decode_bytes

logger = structlog.get_logger(__name__)

_mcp_watcher_stop = threading.Event()
_mcp_watcher_thread: Optional[threading.Thread] = None

# The steady-state read waits this long for a message before it checks the
# stop again; a stop waits up to _STOP_WAIT_SECONDS for the thread to close
# its pubsub and end.
_STOP_POLL_SECONDS = env_float("MOTET_MCP_WATCHER_STOP_POLL_SECONDS", 1.0)
_STOP_WAIT_SECONDS = env_float("MOTET_MCP_WATCHER_STOP_WAIT_SECONDS", 5.0)

# The clients the live watcher threads read their pubsub on, each with a
# connection of its own (``_own_pubsub_client``); the snapshot reset closes them.
_watcher_clients: Set[Any] = set()
_watcher_clients_lock = WorkerLock()

# Watcher generation fence. ``stop_mcp_watcher`` bumps the generation;
# every watcher/discovery thread captures the generation it was born under
# and discards its work when the generations no longer match. The stop
# *event* is not enough: a restart clears it, which would wave through
# threads that outlived a stop — including discovery threads frozen
# mid-``list_tools`` inside a VM snapshot, which wake inside every restored
# clone and must not register tools or retry against dead streams.
_mcp_watcher_generation = 0
_mcp_watcher_generation_lock = WorkerLock()


def _own_pubsub_client(redis_client: Any, channel: str) -> Tuple[Any, bool]:
    """A client for the watcher's pubsub with one connection no other caller shares, and whether it is one.

    A pubsub's connection comes from its client's pool and goes back there
    when the pubsub closes. If the watcher thread is still reading it then,
    redis-py's pubsub retry reconnects that connection, and with the
    hiredis parser the thread reads the new socket while a command that
    took the connection from the pool sends on it: replies go to the wrong
    reader or to none. A pool of its own keeps such a reconnect off every
    other caller's connections. Health checks are off: a polled pubsub
    would PING its Valkey every interval, where a blocking read sends nothing.

    Falls back to ``redis_client`` itself (``False``) for a client with no
    redis-py pool to copy.
    """
    import redis

    from motet.core.distributed.plane_router import RoutingClient, RoutingPubSub

    plain = redis_client
    if isinstance(redis_client, RoutingClient):
        router = redis_client.router
        plain = router.client_for_url(RoutingPubSub(router, {}).url_of_channel(channel))
    pool = getattr(plain, "connection_pool", None)
    if not isinstance(pool, redis.ConnectionPool):
        return redis_client, False
    kwargs = {**pool.connection_kwargs, "health_check_interval": 0}
    kwargs.pop("maint_notifications_pool_handler", None)  # each pool makes its own
    own = redis.ConnectionPool(connection_class=pool.connection_class, max_connections=1, **kwargs)
    return redis.Redis(connection_pool=own), True


def _drop_watcher_clients_for_snapshot() -> bool:
    """Close the pubsub sockets of every watcher thread still alive (one a stop could not wait for).

    Only those threads read these pools, so a reconnect after this reaches
    no other caller; the thread closes its pool again when it ends.
    """
    with _watcher_clients_lock:
        clients = list(_watcher_clients)
    for client in clients:
        client.connection_pool.disconnect()
    return bool(clients)


def _register_snapshot_reset() -> None:
    from motet.core.distributed.snapshot_state import register_snapshot_unsafe

    register_snapshot_unsafe("mcp_watcher_pubsub", _drop_watcher_clients_for_snapshot)


_register_snapshot_reset()


def _current_watcher_generation() -> int:
    """Generation a newly started watcher (and its threads) belongs to."""
    return _mcp_watcher_generation


def _watcher_generation_stale(generation: Optional[int]) -> bool:
    """True when work captured under ``generation`` has been fenced off."""
    return generation is not None and generation != _mcp_watcher_generation

# Readiness-write debounce: services often become ready in a burst (catch-up
# after claim/restore). Each write serializes the full tool
# roster into the worker registration hash, so per-service writes saturate
# Redis exactly when the first command needs it. Leading write goes out
# immediately; writes inside the window coalesce into one trailing flush that
# reads the registry at flush time.
_READINESS_WRITE_MIN_INTERVAL_SECONDS = env_float("MOTET_MCP_READINESS_WRITE_MIN_INTERVAL_SECONDS", 2.0)
_readiness_debounce_lock = WorkerLock()
_readiness_last_write_monotonic = 0.0
_readiness_flush_pending = False

# Per-service discovery retry backoff. An installed service whose discovery
# keeps failing must not be retried on every poll cycle: each attempt can
# cost a full discovery-timeout round trip, and a handful of stuck services
# otherwise keeps Redis busy for the entire poll window. Failures back off
# exponentially; a fresh ``service_ready`` PUB/SUB signal clears the backoff
# for that service. Watcher-thread state only.
_MCP_DISCOVERY_RETRY_BACKOFF_BASE_SECONDS = env_float("MOTET_MCP_DISCOVERY_RETRY_BACKOFF_BASE_SECONDS", 30.0)
_MCP_DISCOVERY_RETRY_BACKOFF_MAX_SECONDS = env_float("MOTET_MCP_DISCOVERY_RETRY_BACKOFF_MAX_SECONDS", 300.0)
_discovery_retry_failures: Dict[str, int] = {}
_discovery_retry_at: Dict[str, float] = {}


def _reset_discovery_backoff() -> None:
    """Clear all per-service backoff state (watcher thread start)."""
    _discovery_retry_failures.clear()
    _discovery_retry_at.clear()


def _clear_discovery_backoff(service_id: str) -> None:
    """Forget backoff for one service (a fresh signal)."""
    _discovery_retry_failures.pop(service_id, None)
    _discovery_retry_at.pop(service_id, None)


def _discovery_retry_allowed(service_id: str) -> bool:
    """True when the service is not currently backed off."""
    return _discovery_retry_at.get(service_id, 0.0) <= time.time()


def _note_discovery_outcomes(attempted: List[str], registered_services: Set[str]) -> None:
    """
    Record discovery outcomes for backoff: clear on success, back off on failure.

    A service counts as failed when it was attempted but did not land in
    ``registered_services`` (list_tools error/timeout or zero tools).
    """
    now = time.time()
    for sid in attempted:
        if sid in registered_services:
            _clear_discovery_backoff(sid)
            continue
        failures = _discovery_retry_failures.get(sid, 0) + 1
        _discovery_retry_failures[sid] = failures
        delay = min(
            _MCP_DISCOVERY_RETRY_BACKOFF_BASE_SECONDS * (2 ** (failures - 1)),
            _MCP_DISCOVERY_RETRY_BACKOFF_MAX_SECONDS,
        )
        _discovery_retry_at[sid] = now + delay
        logger.info(
            "mcp_watcher_discovery_backoff",
            service_id=sid,
            failures=failures,
            retry_in_seconds=round(delay, 1),
        )


def merge_mcp_tool_presentation(
    service_presentation: Optional[Dict[str, Any]],
    mcp_tool_name: str,
) -> Optional[Dict[str, Any]]:
    """Merge MCP service ``presentation.default`` with ``presentation.tools.<name>``.

    Per-tool keys win. Empty merge is ``None`` so the registry stores no dict.
    """
    if not isinstance(service_presentation, dict):
        return None
    default_raw = service_presentation.get("default")
    default_pres = default_raw if isinstance(default_raw, dict) else {}
    tools_raw = service_presentation.get("tools")
    tool_overrides = tools_raw if isinstance(tools_raw, dict) else {}
    tool_pres_raw = tool_overrides.get(mcp_tool_name)
    tool_pres = tool_pres_raw if isinstance(tool_pres_raw, dict) else {}
    merged: Dict[str, Any] = {}
    merged.update(default_pres)
    merged.update(tool_pres)
    return merged or None


def mcp_tool_presentation(
    service_presentation: Optional[Dict[str, Any]],
    mcp_tool_name: str,
    title: Optional[str],
) -> Optional[Dict[str, Any]]:
    """``merge_mcp_tool_presentation``, plus the server's ``title`` as the row label.

    The service config's ``activity`` wins; otherwise a title that passes the
    label rule becomes ``activity``, and one that does not is left out (the
    row shows the tool's name).
    """
    from motet.core.tools.presentation import activity_label_from_presentation

    merged = merge_mcp_tool_presentation(service_presentation, mcp_tool_name) or {}
    if "activity" not in merged:
        label = activity_label_from_presentation({"activity": title})
        if label:
            merged = {**merged, "activity": label}
    return merged or None


_MCP_NAME_STOPWORDS = frozenset({
    # Grammatical filler common in tool names ("list_docs_in_folder")
    "a", "an", "and", "as", "at", "by", "for", "from", "in", "into",
    "is", "it", "my", "of", "on", "or", "the", "to", "with",
    # Plumbing tokens common in server/tool ids
    "mcp", "server", "tool", "tools", "api",
})
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_ALNUM_RE = re.compile(r"[^a-zA-Z0-9]+")


def _mcp_name_keywords(service_id: str, tool_name: str) -> List[str]:
    """
    Derive baseline keywords by tokenizing MCP identifiers.

    MCP tool names are almost universally verb-noun phrases in snake_case,
    kebab-case, dotted, or camelCase form ("send_gmail_message",
    "list-docs-in-folder", "playTrack"), and the service id carries the domain
    noun ("spotify", "linear"). Splitting on those boundaries gives every
    server meaningful keywords with zero configuration — the curated
    service-specific branches in _infer_mcp_tool_capabilities then only add
    synonym enrichment on top. Stopwords, single characters, and numeric
    tokens are dropped.
    """
    tokens: List[str] = []
    for raw in (service_id, tool_name):
        spaced = _CAMEL_BOUNDARY_RE.sub(" ", raw or "")
        for token in _NON_ALNUM_RE.split(spaced):
            token = token.lower()
            if len(token) < 2 or token.isdigit() or token in _MCP_NAME_STOPWORDS:
                continue
            tokens.append(token)
    return list(dict.fromkeys(tokens))


def _infer_mcp_tool_capabilities(service_id: str, tool_name: str, description: str) -> Tuple[List[str], List[str]]:
    """Infer keywords and data_types for MCP tools based on PRIMARY function in tool name.
    
    This enables registry-based tool discovery to find MCP tools by keyword matching.
    Keywords are determined PRIMARILY by the tool NAME to avoid keyword pollution.

    Every tool gets a generic baseline from name tokenization
    (_mcp_name_keywords), so tools from arbitrary MCP servers are never
    keyword-less. The service-specific branches below layer curated synonyms
    on top (e.g. gmail → "email"/"inbox"), which tokenization cannot infer.
    """
    # Generic baseline: works for any server, known or not.
    keywords = _mcp_name_keywords(service_id, tool_name)
    data_types = []
    tool_lower = tool_name.lower()
    
    # Google Workspace tools - extract specific keywords based on PRIMARY function (tool name)
    if "google_workspace" in service_id:
        data_types.extend(["google_workspace", "documents", "productivity", "cloud"])
        keywords.append("google")
        
        # Gmail tools - ONLY if "gmail" is in the tool name
        if "gmail" in tool_lower:
            keywords.extend(["gmail", "email", "message", "inbox"])
            if "search" in tool_lower:
                keywords.extend(["search", "find"])
            if "send" in tool_lower or "draft" in tool_lower:
                keywords.extend(["send", "compose", "draft"])
            if "label" in tool_lower:
                keywords.extend(["label", "tag", "organize"])
            if "thread" in tool_lower:
                keywords.append("thread")
        
        # Drive tools - ONLY if "drive" or "file" or "folder" is in the tool name
        elif "drive" in tool_lower or "_file" in tool_lower or "folder" in tool_lower:
            keywords.extend(["drive", "file", "storage"])
            if "search" in tool_lower:
                keywords.extend(["search", "find", "query"])
            if "list" in tool_lower:
                keywords.extend(["list", "browse", "recent"])
            if "create" in tool_lower:
                keywords.extend(["create", "upload", "new"])
            if "get" in tool_lower or "content" in tool_lower:
                keywords.extend(["get", "read", "retrieve", "open"])
            if "permission" in tool_lower or "access" in tool_lower:
                keywords.extend(["permission", "share", "access"])
        
        # Docs tools - ONLY if "docs" or "doc" is in the tool name
        elif "docs" in tool_lower or "doc" in tool_lower:
            keywords.extend(["docs", "document", "text", "writing"])
            if "search" in tool_lower:
                keywords.extend(["search", "find", "recent"])
            if "create" in tool_lower:
                keywords.extend(["create", "new"])
            if "get" in tool_lower or "content" in tool_lower:
                keywords.extend(["read", "retrieve"])
        
        # Sheets tools - ONLY if "sheet" or "spreadsheet" is in the tool name
        elif "sheet" in tool_lower or "spreadsheet" in tool_lower:
            keywords.extend(["sheets", "spreadsheet", "table", "data"])
            if "search" in tool_lower:
                keywords.extend(["search", "find"])
            if "create" in tool_lower:
                keywords.extend(["create", "new"])
            if "get" in tool_lower or "read" in tool_lower:
                keywords.extend(["read", "retrieve"])
            if "modify" in tool_lower or "update" in tool_lower:
                keywords.extend(["edit", "update"])
        
        # Slides tools - ONLY if "slide" or "presentation" is in the tool name
        elif "slide" in tool_lower or "presentation" in tool_lower:
            keywords.extend(["slides", "presentation", "deck"])
            if "create" in tool_lower:
                keywords.extend(["create", "new"])
            if "get" in tool_lower:
                keywords.extend(["read", "retrieve"])
        
        # Calendar tools - ONLY if "calendar" or "event" is in the tool name
        elif "calendar" in tool_lower or "event" in tool_lower:
            keywords.extend(["calendar", "event", "meeting", "schedule"])
            if "list" in tool_lower or "get" in tool_lower:
                keywords.extend(["list", "retrieve"])
            if "create" in tool_lower:
                keywords.extend(["create", "new", "schedule"])
            if "modify" in tool_lower or "update" in tool_lower:
                keywords.extend(["edit", "update"])
        
        # Tasks tools - ONLY if "task" is in the tool name
        elif "task" in tool_lower:
            keywords.extend(["tasks", "todo", "checklist"])
            if "list" in tool_lower:
                keywords.extend(["list", "retrieve"])
            if "create" in tool_lower:
                keywords.extend(["create", "new"])
        
        # Chat tools - ONLY if "chat" or "space" or "message" is in the tool name (and NOT gmail)
        elif "chat" in tool_lower or "space" in tool_lower or ("message" in tool_lower and "gmail" not in tool_lower):
            keywords.extend(["chat", "space", "conversation"])
            if "send" in tool_lower:
                keywords.extend(["send", "post"])
            if "search" in tool_lower:
                keywords.extend(["search", "find"])
        
        # Forms tools - ONLY if "form" is in the tool name
        elif "form" in tool_lower:
            keywords.extend(["forms", "survey", "questionnaire"])
            if "create" in tool_lower:
                keywords.extend(["create", "new"])
            if "response" in tool_lower:
                keywords.extend(["response", "answer", "submission"])
        
        # Search tools - ONLY if "search" is in the tool name AND it's a general search tool
        elif "search" in tool_lower and "custom" in tool_lower:
            keywords.extend(["search", "find", "query", "web"])
    
    # Weather tools
    if "weather" in service_id or "weather" in tool_lower:
        data_types.extend(["weather", "forecast"])
        keywords.extend(["weather", "forecast", "temperature", "conditions"])
    
    # Slack tools
    if "slack" in service_id or "slack" in tool_lower:
        data_types.extend(["slack", "messaging", "collaboration"])
        keywords.extend(["slack", "message", "channel", "post", "chat"])
    
    # Playwright/browser tools
    if "playwright" in service_id or "browser" in tool_lower:
        data_types.extend(["browser", "web", "automation"])
        keywords.extend(["browser", "navigate", "click", "screenshot", "web"])
    
    # Web search tools - detect by service_id or tool name
    if ("web" in service_id.lower() and "search" in service_id.lower()) or \
       ("search" in tool_lower and ("web" in tool_lower or "internet" in tool_lower)):
        data_types.extend(["web", "search", "information", "current", "news", "facts"])
        keywords.extend([
            "search", "find", "lookup", "web", "internet", "current", "recent",
            "information", "data", "facts", "news", "popular", "attractions",
            "events", "activities", "tourism", "travel", "guide", "what", "where",
            "when", "how", "location", "places", "restaurants", "businesses"
        ])
    
    # Remove duplicates while preserving order
    data_types = list(dict.fromkeys(data_types))
    keywords = list(dict.fromkeys(keywords))
    
    return keywords, data_types


def _service_entry(service_config: Dict[str, Any]) -> Dict[str, Any]:
    """One service's entry as the watcher reads it, from its catalog definition."""
    return {
        "transport": service_config.get("transport", "stdio"),
        "endpoint": service_config.get("command", ""),
        "args": service_config.get("args", []),
        "env": service_config.get("env", {}),
        "visibility": service_config.get("visibility", "project"),
        "lifecycle_duration": service_config.get("lifecycle_duration", "permanent"),
        "presentation": service_config.get("presentation"),
        # The catalog entry as written: what the service's
        # version (and so its stored tool list) is keyed on.
        "catalog": dict(service_config),
    }


def _load_services_config(fresh: bool = False) -> Dict[str, Dict[str, Any]]:
    """The services this worker's tenant has: its installed mcp bundle versions (``mcp_installs``).

    Each carries the tool list its publish stored (``installed_tools``),
    which the watcher registers as it is. A worker with no tenant has none.
    ``fresh`` reads past the per-process cache (a change was just announced).
    """
    from motet.core.bundles.mcp_installs import installed_mcp_services
    from motet.core.workers.worker_assignment import assigned_product_tenant_id

    services: Dict[str, Dict[str, Any]] = {}
    tenant = assigned_product_tenant_id()
    if tenant:
        try:
            installed = installed_mcp_services(tenant, fresh=fresh)
        except Exception as exc:
            logger.warning("mcp_watcher_installed_services_unreadable", tenant_id=tenant, error=str(exc))
            installed = {}
        from motet.core.mcp.tool_review import review_for_installed

        for sid, entry in installed.items():
            services[sid] = {**_service_entry(dict(entry.get("config") or {})),
                             "installed_tools": list(entry.get("tools") or []),
                             "review": review_for_installed(entry)}
    return services


def _load_configured_service_ids() -> List[str]:
    """The ids of this worker's tenant's installed MCP servers ([] for none)."""
    return list(_load_services_config().keys())


def _ready_service_ids() -> Set[str]:
    """This tenant's ready servers: every one it has installed.

    A server's seat starts on its first call and its tools are the list
    its publish stored, so a worker registers them as soon as it knows the
    server is installed.
    """
    return set(_load_configured_service_ids())


def _stored_tool_list(service_id: str, service_config: Dict[str, Any], worker_id: str) -> Optional[List[Dict[str, Any]]]:
    """What this worker registers for its tenant's service; None when nothing is stored for it.

    The effective list for the installed version: the organization's view (what a running shared instance
    listed, kept by the worker that listed it) when there is one, else the list the version's publish stored.
    The view is held to the install's review as it is read: only the reviewed tools for a server held to its
    review, every tool but the ones turned off for one the organization trusts to change.
    """
    from motet.core.mcp.tool_lists import load_tool_view_sync, service_version
    from motet.core.mcp.tool_review import view_under_review
    from motet.core.workers.worker_assignment import assigned_product_tenant_id

    catalog = service_config.get("catalog") if isinstance(service_config.get("catalog"), dict) else service_config
    installed: List[Dict[str, Any]] = list(service_config.get("installed_tools") or [])
    tenant = assigned_product_tenant_id()
    view: Optional[List[Dict[str, Any]]] = None
    if tenant and catalog.get("bundle_version"):
        try:
            view = load_tool_view_sync(service_id, service_version(catalog), tenant_id=tenant)
        except Exception as exc:
            logger.warning("mcp_watcher_tool_view_unreadable", service_id=service_id, worker_id=worker_id,
                           error=str(exc), error_type=type(exc).__name__)
    if view is not None:
        review = service_config.get("review")
        if isinstance(review, dict):
            try:
                view = view_under_review(view, review)
            except ValueError as exc:
                # A review that cannot be read holds nothing: the view is left and the stored list registers.
                logger.warning("mcp_watcher_review_unreadable", service_id=service_id, worker_id=worker_id,
                               error=str(exc))
                return installed or None
        logger.info("mcp_watcher_tool_list_from_view", service_id=service_id, worker_id=worker_id, tools=len(view))
        return view
    if installed:
        logger.info("mcp_watcher_tool_list_from_install", service_id=service_id, worker_id=worker_id,
                    tools=len(installed))
        return installed
    return None


def _discover_and_register_tools_for_service(
    service_id: str,
    tool_registry: Any,
    worker_id: str,
    generation: Optional[int] = None,
    fresh: bool = False,
) -> int:
    """
    Discover tools for one MCP service and register them (ADR-0069).
    Returns number of tools registered.

    ``fresh`` reads the installed servers past the per-process cache.

    ``generation`` is the watcher generation the caller was born under;
    a stale generation aborts before the round trip and again before
    registration (the ``list_tools`` wait may span a stop/restart).
    """
    if _watcher_generation_stale(generation):
        logger.info(
            "mcp_watcher_discovery_fenced",
            service_id=service_id,
            worker_id=worker_id,
            generation=generation,
            current_generation=_mcp_watcher_generation,
            at="before_list_tools",
        )
        return 0
    mcp_servers = _load_services_config(fresh=fresh)
    service_config = mcp_servers.get(service_id) if isinstance(mcp_servers, dict) else None
    if not service_config:
        logger.debug("mcp_watcher_service_not_in_config", service_id=service_id)
        return 0

    from motet.core.mcp.client import get_motet_mcp_client

    mcp_client = get_motet_mcp_client()
    # The service's effective tool list for its installed version, read as data: no server is asked.
    stored = _stored_tool_list(service_id, service_config, worker_id)
    tools_list: Dict[str, Any] = {"tools": stored or []}

    if _watcher_generation_stale(generation):
        logger.info(
            "mcp_watcher_discovery_fenced",
            service_id=service_id,
            worker_id=worker_id,
            generation=generation,
            current_generation=_mcp_watcher_generation,
            at="after_list_tools",
        )
        return 0

    if not tools_list or tools_list.get("error") or not tools_list.get("tools"):
        err = (tools_list or {}).get("error") if isinstance(tools_list, dict) else None
        logger.warning(
            "mcp_watcher_no_tools",
            service_id=service_id,
            worker_id=worker_id,
            error=err,
            response_keys=list((tools_list or {}).keys()) if isinstance(tools_list, dict) else None,
        )
        return 0

    tools = tools_list["tools"]

    def create_mcp_tool_wrapper(svc_id: str, tool_nm: str):
        def mcp_tool_wrapper(**kwargs) -> Dict[str, Any]:
            return mcp_client.call_tool(service_id=svc_id, tool_name=tool_nm, params=kwargs)
        return mcp_tool_wrapper

    from motet.core.mcp.transports.base import mcp_tool_title

    svc_pres = service_config.get("presentation") if isinstance(service_config, dict) else None
    service_lower = service_id.lower()
    specs: List[Dict[str, Any]] = []
    for tool_schema in tools:
        mcp_tool_name = tool_schema.get("name", "unknown")
        tool_description = tool_schema.get("description", "")
        keywords, data_types = _infer_mcp_tool_capabilities(service_id, mcp_tool_name, tool_description)
        tool_lower = mcp_tool_name.lower()
        is_web_search = (
            ("web" in service_lower and "search" in service_lower)
            or ("search" in tool_lower and ("web" in tool_lower or "internet" in tool_lower))
        )
        tool_category = "search" if is_web_search else "mcp"
        specs.append({
            "name": f"mcp.{service_id}.{mcp_tool_name}",
            "description": tool_description,
            "func": create_mcp_tool_wrapper(service_id, mcp_tool_name),
            "tool_schema": tool_schema,
            "triggers": [],
            "priority": 5 if is_web_search else 10,
            "category": tool_category,
            "keywords": keywords,
            "data_types": data_types,
            "max_retries": 3,
            "retry_backoff_seconds": 1.0,
            "default_timeout_seconds": 30,
            "suggested_max_calls": None,
            "presentation": mcp_tool_presentation(svc_pres, mcp_tool_name, mcp_tool_title(tool_schema)),
        })

    # One batch per service: one registry lock and one log line, not one per
    # tool. A seat's console drains at serial speed; a line per tool would
    # block every logging thread, the claim's completion among them.
    registered_tool_names = list(tool_registry.register_many(specs))
    tool_count = len(registered_tool_names)

    logger.info(
        "mcp_watcher_service_registered",
        service_id=service_id,
        worker_id=worker_id,
        tool_count=tool_count,
    )

    return tool_count


def _unregister_tools_for_service(service_id: str, tool_registry: Any) -> int:
    """Unregister all tools for an MCP service (ADR-0069). Returns count removed."""
    prefix = f"mcp.{service_id}."
    if not hasattr(tool_registry, "unregister_by_prefix"):
        return 0
    removed = tool_registry.unregister_by_prefix(prefix)
    return removed


def _should_publish_mcp_readiness_to_redis() -> bool:
    """
    Whether the MCP watcher should write tool counts to WorkerReadinessService.

    ``is_worker_parent_process()`` is the Taskiq worker CLI. Fork children
    own the tool registry that receives MCP registrations; asyncio /
    threads publish from the single worker process.
    """
    try:
        from motet.core.workers.parent_coordinator import is_worker_parent_process
        from motet.core.workers.worker_utils import detect_worker_pool_type

        pool = detect_worker_pool_type()
        if pool in ("asyncio", "threads"):
            return True
        if pool == "fork":
            return not is_worker_parent_process()
        return is_worker_parent_process()
    except Exception:
        return True


def _update_watcher_readiness(worker_id: str, tool_registry: Any) -> None:
    """
    Update worker readiness with current tool counts (ADR-0069), debounced.

    The first call in a quiet period writes immediately. Calls that arrive
    within ``MOTET_MCP_READINESS_WRITE_MIN_INTERVAL_SECONDS`` of the last
    write coalesce into a single trailing flush that reads the tool registry
    at flush time, so a burst of ``service_ready`` events produces two Redis
    writes instead of one per service. The trailing flush is skipped when the
    watcher has been stopped (hibernate/quiesce must not race a background
    Redis write).
    """
    global _readiness_last_write_monotonic, _readiness_flush_pending

    now = time.monotonic()
    with _readiness_debounce_lock:
        if _readiness_flush_pending:
            # A trailing flush is scheduled; it will read the latest registry
            # state when it fires.
            return
        remaining = _READINESS_WRITE_MIN_INTERVAL_SECONDS - (
            now - _readiness_last_write_monotonic
        )
        if remaining <= 0:
            _readiness_last_write_monotonic = now
        else:
            _readiness_flush_pending = True
            threading.Thread(
                target=_flush_watcher_readiness_later,
                args=(worker_id, tool_registry, remaining),
                daemon=True,
                name="mcp-readiness-flush",
            ).start()
            return

    _write_watcher_readiness(worker_id, tool_registry)


def _flush_watcher_readiness_later(
    worker_id: str, tool_registry: Any, delay_seconds: float
) -> None:
    """Trailing debounce flush; drops the write if the watcher was stopped."""
    global _readiness_last_write_monotonic, _readiness_flush_pending

    stopped = _mcp_watcher_stop.wait(delay_seconds)
    with _readiness_debounce_lock:
        _readiness_flush_pending = False
        _readiness_last_write_monotonic = time.monotonic()
    if stopped or _mcp_watcher_stop.is_set():
        logger.debug(
            "mcp_watcher_readiness_flush_skipped_stopped", worker_id=worker_id
        )
        return
    _write_watcher_readiness(worker_id, tool_registry)


def _write_watcher_readiness(worker_id: str, tool_registry: Any) -> None:
    """Serialize the tool roster and write worker readiness (ADR-0069)."""
    try:
        if not _should_publish_mcp_readiness_to_redis():
            logger.debug(
                "mcp_watcher_readiness_skip_non_publishing_process",
                worker_id=worker_id,
            )
            return
        from motet.core.distributed.worker_readiness import get_readiness_service
        tools = tool_registry.list_items()
        tool_count = len(tools)
        mcp_tool_count = len([t for t in tools if str(t).startswith("mcp.")])
        serialized_tools = []
        for tool_name, tool_info in tools.items():
            serialized_tools.append({
                "name": tool_name,
                "description": getattr(tool_info, "description", "No description"),
                "category": getattr(tool_info, "category", "unknown"),
                "keywords": getattr(tool_info, "keywords", []),
                "data_types": getattr(tool_info, "data_types", []),
                "priority": getattr(tool_info, "priority", 0),
                "cost_class": getattr(tool_info, "cost_class", None),
                "is_mcp": tool_name.startswith("mcp."),
            })
        readiness_service = get_readiness_service()
        readiness_service.update_worker_tools(
            worker_id=worker_id,
            tools=serialized_tools,
            tool_count=tool_count,
            mcp_tool_count=mcp_tool_count,
        )
        readiness_service.mark_worker_ready(
            worker_id=worker_id,
            tool_count=tool_count,
            mcp_tool_count=mcp_tool_count,
            warmup_duration_ms=0,
        )
        logger.debug(
            "mcp_watcher_readiness_updated",
            worker_id=worker_id,
            tool_count=tool_count,
            mcp_tool_count=mcp_tool_count,
        )
    except Exception as e:
        logger.warning("mcp_watcher_readiness_update_failed", worker_id=worker_id, error=str(e))


# ADR-0069: Process-local flag so we start the watcher only once per process.
# IMPORTANT: Must be PID-aware because fork() children inherit the parent's
# memory (including this flag set to True) but do NOT inherit threads.  Without
# the PID check a forked child would think the watcher is running when it isn't.
_mcp_watcher_started_pid: Optional[int] = None

def stop_mcp_watcher() -> None:
    """Stop the watcher thread, wait for it to close its pubsub, and allow a later ``ensure_mcp_watcher_started``.

    The pubsub is never closed from here: closing it hands its connection
    back to a pool while the watcher thread may still be reading it, and
    redis-py's pubsub retry then reconnects that connection for both
    threads (see ``_own_pubsub_client``). The thread sees the stop within
    ``_STOP_POLL_SECONDS`` of its steady-state read and closes the pubsub
    itself.
    """
    global _mcp_watcher_started_pid, _mcp_watcher_generation, _mcp_watcher_thread
    global _readiness_flush_pending, _readiness_last_write_monotonic
    _mcp_watcher_stop.set()
    with _mcp_watcher_generation_lock:
        # Fence every thread born before this stop (see _mcp_watcher_generation).
        _mcp_watcher_generation += 1
    with _readiness_debounce_lock:
        _readiness_flush_pending = False
        _readiness_last_write_monotonic = 0.0
    thread, _mcp_watcher_thread = _mcp_watcher_thread, None
    if thread is not None and thread is not threading.current_thread():
        t0 = time.monotonic()
        thread.join(_STOP_WAIT_SECONDS)
        if thread.is_alive():
            # Busy outside its pubsub read (a discovery): it checks the stop
            # before it reads again, and the snapshot reset closes its socket.
            logger.warning("mcp_watcher_stop_wait_timeout", seconds=round(time.monotonic() - t0, 3),
                           thread=thread.name)
    _mcp_watcher_started_pid = None
    logger.info("mcp_watcher_stop_requested")


def ensure_mcp_watcher_started(worker_id: str, tool_registry: Any) -> None:
    """
    Start the MCP tool watcher daemon thread once per process.

    PID-aware: after ``fork()`` the child inherits the parent's flag but NOT its
    threads, so we compare against ``os.getpid()`` to ensure each process starts
    its own watcher exactly once.

    The watcher subscribes to its tenant's signal channel
    (``server_control.signals_channel``) and registers the tools of the
    tenant's installed servers. ``worker_id`` is a log label.
    """
    global _mcp_watcher_started_pid, _mcp_watcher_thread
    current_pid = os.getpid()
    if _mcp_watcher_started_pid == current_pid:
        return
    if not env_flag("MOTET_MCP_ENABLED"):
        return

    # A blank warm-checkout-pool worker has no tenant until it is claimed.
    # Do not set the started flag: claim_tenant_assignment re-invokes this
    # after flipping the assignment.
    from motet.core.workers.worker_assignment import is_blank_pool_worker

    if is_blank_pool_worker():
        logger.info(
            "mcp_watcher_deferred_blank_pool_worker",
            worker_id=worker_id,
            pid=current_pid,
        )
        return

    # A hosted bundle's worker runs only its bundle's commands and tools; MCP
    # tool calls go to standard workers.
    from motet.core.bundles.hosting import worker_bundle_id

    if worker_bundle_id():
        logger.info("mcp_watcher_skipped_bundle_worker", worker_id=worker_id, bundle_id=worker_bundle_id())
        return

    from motet.core.workers.worker_assignment import assigned_product_tenant_id

    tenant_id = assigned_product_tenant_id()
    if not tenant_id:
        # No tenant, no installed servers: nothing to register and no channel to hear.
        logger.info("mcp_watcher_skipped_no_tenant", worker_id=worker_id, pid=current_pid)
        return

    _mcp_watcher_stop.clear()
    _mcp_watcher_started_pid = current_pid

    t = threading.Thread(
        target=_mcp_tool_watcher,
        args=(worker_id, tool_registry, str(tenant_id)),
        daemon=True,
        name="mcp-tool-watcher",
    )
    _mcp_watcher_thread = t
    t.start()
    logger.info(
        "mcp_watcher_thread_started",
        worker_id=worker_id,
        tenant_id=tenant_id,
        pid=current_pid,
    )


_MCP_WATCHER_DISCOVERY_DEFAULT_MAX_WORKERS = 4


def _mcp_watcher_parallel_max_workers(num_services: int) -> int:
    """
    Pool size for parallel MCP discovery in the watcher thread.

    Defaults to ``min(4, cpu_count, num_services)``: each service discovery is
    a tool-list read (or a ``list_tools`` round trip over Redis streams), so
    a sequential catch-up pays N round trips end to end — but each response is
    also parsed and registered in-process, so on small hosts (1–2 vCPUs) more
    threads than cores just fight the GIL and starve the rest of the worker.
    Set ``MOTET_MCP_WATCHER_DISCOVERY_MAX_WORKERS`` to override (``1``
    restores sequential discovery); the explicit override is not cpu-capped.
    """
    default_cap = min(
        _MCP_WATCHER_DISCOVERY_DEFAULT_MAX_WORKERS, os.cpu_count() or 1
    )
    cap = env_int("MOTET_MCP_WATCHER_DISCOVERY_MAX_WORKERS", default_cap)
    return max(1, min(cap, num_services))


def _discover_services_parallel(
    service_ids: List[str],
    tool_registry: Any,
    worker_id: str,
    registered_services: Set[str],
    configured_services: Optional[Set[str]],
    *,
    phase: str,
    generation: Optional[int] = None,
) -> bool:
    """
    Run MCP discovery (list_tools + registry.register) for many services at once.

    ToolRegistry.register uses an internal lock, so concurrent registration is safe.
    ``configured_services`` is updated only on successful discovery when provided (catch-up);
    poll phase passes None and only updates ``registered_services``.
    Returns True if any service newly registered at least one tool.
    """
    ids = [s for s in service_ids if s]
    if not ids:
        return False

    if len(ids) == 1:
        sid = ids[0]
        try:
            count = _discover_and_register_tools_for_service(
                sid, tool_registry, worker_id, generation=generation
            )
            if count > 0:
                registered_services.add(sid)
                if phase == "poll":
                    logger.info(
                        "mcp_watcher_poll_registered",
                        service_id=sid,
                        worker_id=worker_id,
                        tool_count=count,
                    )
            if configured_services is not None:
                configured_services.add(sid)
            return count > 0
        except Exception as e:
            log_event = (
                "mcp_watcher_catchup_skip" if configured_services is not None else "mcp_watcher_poll_discover_failed"
            )
            logger.debug(log_event, service_id=sid, error=str(e))
            return False

    max_workers = _mcp_watcher_parallel_max_workers(len(ids))
    any_new = False
    logger.info(
        "mcp_watcher_parallel_discover_start",
        worker_id=worker_id,
        phase=phase,
        services=len(ids),
        max_workers=max_workers,
    )

    def _work(sid: str) -> Tuple[str, int, bool]:
        """Returns (service_id, count, success_without_exception)."""
        try:
            count = _discover_and_register_tools_for_service(
                sid, tool_registry, worker_id, generation=generation
            )
            return sid, count, True
        except Exception as e:
            log_event = (
                "mcp_watcher_catchup_skip" if configured_services is not None else "mcp_watcher_poll_discover_failed"
            )
            logger.debug(log_event, service_id=sid, error=str(e))
            return sid, 0, False

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="mcp-discover") as pool:
        futures = [pool.submit(_work, sid) for sid in ids]
        for fut in as_completed(futures):
            sid, count, ok = fut.result()
            if not ok:
                continue
            if count > 0:
                registered_services.add(sid)
                any_new = True
                if phase == "poll":
                    logger.info(
                        "mcp_watcher_poll_registered",
                        service_id=sid,
                        worker_id=worker_id,
                        tool_count=count,
                    )
            if configured_services is not None:
                configured_services.add(sid)

    logger.info(
        "mcp_watcher_parallel_discover_done",
        worker_id=worker_id,
        phase=phase,
        services=len(ids),
        any_new_tools=any_new,
    )
    return any_new


def _mcp_tool_watcher(worker_id: str, tool_registry: Any, tenant_id: str) -> None:
    """
    Continuous watcher: SUBSCRIBE to the tenant's signal channel. Runs in every process (parent + children).
    Daemon thread: runs until the worker process exits. Only the parent updates readiness.

    Strategy (PUB/SUB + a retry of what failed):
    1. Subscribe to the tenant's signal channel for service_ready / service_removed events.
    2. Register the tools of every server the tenant has installed (a change announced before
       the subscription is in what is read here).
    3. If any installed server is still unregistered, try it again every few seconds with
       backoff until all are registered or a max wait is reached.
    4. Keep listening on PUB/SUB for live updates (a new version, a removal, a new server).

    ``tenant_id`` is the worker's tenant; ``worker_id`` is a log label.
    """
    import time as _time

    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client
        redis_client = get_sync_redis_client("mcp_watcher")
    except Exception as e:
        logger.warning(
            "mcp_watcher_redis_failed",
            worker_id=worker_id,
            tenant_id=tenant_id,
            error=str(e),
        )
        return

    from motet.core.mcp.server_control import signals_channel

    channel = signals_channel(tenant_id)
    configured_services: Set[str] = set(_load_configured_service_ids())
    registered_services: Set[str] = set()
    _reset_discovery_backoff()
    # Everything this watcher spawns is fenced to the generation it was born
    # under; a stop (quiesce/snapshot) bumps the generation and orphans it.
    generation = _current_watcher_generation()

    # --- Phase 1: Subscribe to PUB/SUB channel first (so we don't miss events during catch-up) ---
    logger.info(
        "mcp_watcher_subscribing",
        worker_id=worker_id,
        tenant_id=tenant_id,
        channel=channel,
    )
    # Read on a connection of its own, and closed by this thread alone (``_own_pubsub_client``).
    client, own = _own_pubsub_client(redis_client, channel)
    if own:
        with _watcher_clients_lock:
            _watcher_clients.add(client)
    pubsub = client.pubsub()
    try:
        pubsub.subscribe(channel)

        # --- Phase 2: Catch-up (every server the tenant has installed) ---
        try:
            ready_service_ids = _ready_service_ids()
            catchup_ids = [
                decode_bytes(sid) for sid in (ready_service_ids or [])
            ]
            if catchup_ids:
                _discover_services_parallel(
                    catchup_ids,
                    tool_registry,
                    worker_id,
                    registered_services,
                    configured_services,
                    phase="catchup",
                    generation=generation,
                )
                _note_discovery_outcomes(catchup_ids, registered_services)
            if registered_services:
                _update_watcher_readiness(worker_id, tool_registry)
                logger.info("mcp_watcher_catchup_done", worker_id=worker_id,
                            services_registered=len(registered_services),
                            services_configured=len(configured_services))
        except Exception as e:
            logger.debug("mcp_watcher_catchup_failed", worker_id=worker_id, error=str(e))

        # --- Phase 3: Retry what did not register ---
        # A server whose tool list could not be read yet is tried again until every installed
        # server is registered or the max wait is reached. The default scales with the number of
        # servers and the per-server start cap.
        from motet.core.mcp.server_config import per_service_init_timeout_seconds

        _default_poll = max(300, len(configured_services) * per_service_init_timeout_seconds() + 120)
        max_poll_seconds = env_int("MOTET_MCP_WATCHER_POLL_TIMEOUT_SECONDS", _default_poll)
        poll_interval = 5  # seconds between polls, increases with backoff
        max_poll_interval = 30
        poll_start = _time.time()
        pending_services = configured_services - registered_services

        if pending_services:
            logger.info("mcp_watcher_polling_start", worker_id=worker_id,
                         pending_services=sorted(pending_services),
                         max_poll_seconds=max_poll_seconds)

        while (
            pending_services
            and (_time.time() - poll_start) < max_poll_seconds
            and not _mcp_watcher_stop.is_set()
            and not _watcher_generation_stale(generation)
        ):
            # Drain any PUB/SUB messages that arrived while we were polling
            _drain_pubsub_messages(
                pubsub, tool_registry, worker_id, registered_services,
                configured_services, generation=generation,
            )

            # Re-read the installed servers
            try:
                ready_service_ids = _ready_service_ids()
                ready_sids = {
                    decode_bytes(sid)
                    for sid in (ready_service_ids or [])
                }
            except Exception:
                ready_sids = set()

            # Skip services in retry backoff: re-discovering a stuck service on
            # every cycle pays a full discovery timeout each time and starves the
            # first commands after claim/restore.
            newly_ready = {
                sid
                for sid in (ready_sids - registered_services)
                if _discovery_retry_allowed(sid)
            }
            if newly_ready:
                attempted = sorted(newly_ready)
                if _discover_services_parallel(
                    attempted,
                    tool_registry,
                    worker_id,
                    registered_services,
                    None,
                    phase="poll",
                    generation=generation,
                ):
                    _update_watcher_readiness(worker_id, tool_registry)
                _note_discovery_outcomes(attempted, registered_services)

            pending_services = configured_services - registered_services
            if pending_services:
                logger.debug("mcp_watcher_polling_wait", worker_id=worker_id,
                             pending=sorted(pending_services),
                             elapsed=round(_time.time() - poll_start, 1),
                             next_poll=poll_interval)
                if _mcp_watcher_stop.wait(poll_interval):
                    break
                poll_interval = min(poll_interval * 1.5, max_poll_interval)

        if _mcp_watcher_stop.is_set() or _watcher_generation_stale(generation):
            logger.info("mcp_watcher_stopped", worker_id=worker_id, tenant_id=tenant_id)
            return

        if registered_services:
            _update_watcher_readiness(worker_id, tool_registry)
        if pending_services:
            logger.warning("mcp_watcher_polling_timeout", worker_id=worker_id,
                            registered=sorted(registered_services),
                            still_pending=sorted(pending_services),
                            elapsed=round(_time.time() - poll_start, 1))
        else:
            logger.info("mcp_watcher_all_services_registered", worker_id=worker_id,
                         services=sorted(registered_services),
                         elapsed=round(_time.time() - poll_start, 1))

        # --- Phase 4: Steady-state PUB/SUB listener ---
        # A read that waits at most _STOP_POLL_SECONDS: a stop is seen that soon,
        # and this thread, the only one reading the pubsub, closes it.
        logger.info("mcp_watcher_entering_steady_state", worker_id=worker_id)
        try:
            while not (_mcp_watcher_stop.is_set() or _watcher_generation_stale(generation)):
                message = pubsub.get_message(timeout=_STOP_POLL_SECONDS)
                if message is None:
                    continue
                _handle_pubsub_message(
                    message, tool_registry, worker_id, registered_services,
                    configured_services, generation=generation,
                )
            logger.info("mcp_watcher_stopped", worker_id=worker_id, tenant_id=tenant_id)
        except Exception as exc:
            if _mcp_watcher_stop.is_set() or _watcher_generation_stale(generation):
                logger.info("mcp_watcher_stopped", worker_id=worker_id, tenant_id=tenant_id)
                return
            raise exc
    finally:
        _close_watcher_pubsub(pubsub, client, own)


def _close_watcher_pubsub(pubsub: Any, client: Any, own: bool) -> None:
    """Close the watcher's pubsub from its own thread, then the sockets of its own pool."""
    try:
        pubsub.close()
    except Exception as exc:
        logger.warning("mcp_watcher_pubsub_close_failed", error=str(exc), error_type=type(exc).__name__)
    if own:
        with _watcher_clients_lock:
            _watcher_clients.discard(client)
        client.connection_pool.disconnect()


def _drain_pubsub_messages(
    pubsub: Any,
    tool_registry: Any,
    worker_id: str,
    registered_services: Set[str],
    configured_services: Set[str],
    generation: Optional[int] = None,
) -> None:
    """Drain all pending PUB/SUB messages without blocking."""
    while True:
        message = pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)
        if message is None:
            break
        _handle_pubsub_message(
            message, tool_registry, worker_id, registered_services,
            configured_services, generation=generation,
        )


def _handle_pubsub_message(
    message: Dict[str, Any],
    tool_registry: Any,
    worker_id: str,
    registered_services: Set[str],
    configured_services: Set[str],
    generation: Optional[int] = None,
) -> None:
    """Process a single PUB/SUB message (service_ready / service_removed)."""
    if message.get("type") != "message":
        return
    data = message.get("data")
    if data is None:
        return
    payload = decode_bytes(data)
    signal_type, _, service_id = payload.partition(":")
    if not service_id:
        return
    if signal_type == "service_ready":
        # A fresh signal overrides any retry backoff for this service.
        _clear_discovery_backoff(service_id)
        # Its installed version changed: the tools of the version before go first.
        _unregister_tools_for_service(service_id, tool_registry)
        registered_services.discard(service_id)
        count = _discover_and_register_tools_for_service(
            service_id, tool_registry, worker_id, generation=generation, fresh=True
        )
        if count > 0:
            registered_services.add(service_id)
        configured_services.add(service_id)
        _note_discovery_outcomes([service_id], registered_services)
        _update_watcher_readiness(worker_id, tool_registry)
    elif signal_type == "service_removed":
        removed = _unregister_tools_for_service(service_id, tool_registry)
        configured_services.discard(service_id)
        registered_services.discard(service_id)
        if removed:
            _update_watcher_readiness(worker_id, tool_registry)
        logger.info("mcp_watcher_service_removed", service_id=service_id, tools_removed=removed)


# Export for use by workers and parent coordination (ADR-0069: event-driven watcher)
__all__ = [
    "_load_configured_service_ids",
    "_discover_and_register_tools_for_service",
    "_discover_services_parallel",
    "_unregister_tools_for_service",
    "_mcp_tool_watcher",
    "ensure_mcp_watcher_started",
    "stop_mcp_watcher",
]
