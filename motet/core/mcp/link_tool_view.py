"""
Motet - MCP tool views from a stream link

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    What a real connection to an MCP server lists, compared with the list
    stored for the server's version, for a server on a stream link. The
    worker that started the server, and any worker that reads in the
    link's state that the server said its tools changed
    (``stream_link_client.follow_tools_mark``), asks it for its tools over
    the link, off the call's path, and keeps what differs:

    - a server with one instance per person: that person's view of it
      in the link's project (``tool_lists.store_tool_view`` with the
      person and project), cleared when the person's listing agrees with
      the stored list again. A tool of that view the stored list lacks
      (an added tool) is embedded for the tool search, once per project
      by content (``person_tool_vectors.ensure_vectors``), and the view
      names it with its content hash; when the embedding fails the view
      names it with no hash and the search ranks it by its words only;
    - a shared instance: the organization's view, kept and cleared the
      same way;
    - a server held to a review: the listing is held first
      (``tool_review.ToolHold``), each offered tool keeps its reviewed
      text with the schema this listing gave (its parameters and allowed
      values, under the words the review read:
      ``tool_review.with_reviewed_text``), and what the hold reports
      changed goes to the server's change report
      (``tool_lists.record_tool_changes``);
    - a server its organization trusts to change
      (``tool_review.TRUST_ALL``), shared or one per person: the view is
      what the server lists, with its own text and schemas, without the
      tools the review turned off and the ones too large to offer; the
      change report is still written. A person's view of such a server
      is where that person's added tools come from.

    A shared instance's view is what the organization's workers register
    for the server (``workers.mcp_watcher``) and what the organization's
    tool search holds for it (``bundles.mcp_discovery``). The worker that
    changed it asks the platform to tell the workers and write the search
    entries (``announce_tools_changed``:
    ``core.announce_mcp_tools_changed``), since a worker's seat publishes
    nothing on the organization's signal channel and writes no catalog.

Dependencies:
    - motet.core.mcp.tool_lists: the stored list, the views and the change report
    - motet.core.mcp.tool_review: the hold of a reviewed server
    - motet.core.mcp.person_tool_vectors: the embeddings of a person's added tools
    - motet.core.mcp.server_config: the server's settings model
    - motet.core.mcp.remote_bridge: which listed tools are too large to offer (tool_fit_problem)
    - motet.core.commands.builtin.tenancy: the platform's announcement of a changed view
    - motet.core.workers.concurrency_primitives: the background thread

Usage:
    from motet.core.mcp.link_tool_view import refresh_in_background

    refresh_in_background(link, "github", config, tenant_id="acme", principal_id="user_1",
                          baseline=entry["tools"], review=review_for_installed(entry),
                          project_id=link.project_id)

Notes:
    - A server with one instance per person keeps each person's view and
      never the organization's: one person's listing can carry that
      person's details. Listed for no person, it keeps nothing.
    - A failed refresh is logged and changes nothing; the next start of the server tries again.
    - A person's view of a server held to its review has no added tools
      (the hold keeps only reviewed tools). One of a trusted server, or
      of a server that is not held, names every tool the stored list
      lacks, as a shared server's view registers every tool it lists.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

# A listing reads at most this many pages of ``tools/list``.
MAX_LIST_PAGES = 50
LIST_TIMEOUT_SECONDS = 30
# How long the worker waits for the platform to tell the organization's workers of a changed view.
ANNOUNCE_TIMEOUT_SECONDS = 60


def list_pages(link: Any, *, timeout_seconds: int = LIST_TIMEOUT_SECONDS) -> List[Dict[str, Any]]:
    """Every page of the server's ``tools/list`` over ``link``, as the server answered each."""
    pages: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    for _ in range(MAX_LIST_PAGES):
        page = link.request("tools/list", {"cursor": cursor} if cursor else {}, timeout_seconds=timeout_seconds)
        pages.append(page if isinstance(page, dict) else {})
        cursor = str(pages[-1].get("nextCursor") or "") or None
        if not cursor:
            break
    return pages


def _trusted_listing(listed: List[Dict[str, Any]], baseline: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A trusted server's tools as it lists them, without the ones too large to offer.

    A tool the server lists as the stored list keeps it is the stored tool, so a server that changed nothing
    keeps no view.
    """
    from motet.core.mcp.remote_bridge import tool_fit_problem

    stored = {str(t.get("name")): t for t in baseline if t.get("name")}
    out: List[Dict[str, Any]] = []
    for tool in listed:
        problem = tool_fit_problem(tool)
        if problem:
            logger.warning("mcp_link_tool_unfit", tool_name=str(tool.get("name")), problem=problem)
            continue
        kept = stored.get(str(tool.get("name")))
        out.append(kept if kept is not None and all(tool.get(k) == v for k, v in kept.items()) else tool)
    return out


def _seat_changes(pages: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """What the seat's hold reported changed, over every page of a listing ({} when the seat reported nothing)."""
    from motet.core.mcp.tool_review import CHANGES_META

    merged: Dict[str, List[str]] = {}
    for page in pages:
        meta = page.get("_meta")
        reported = meta.get(CHANGES_META) if isinstance(meta, dict) else None
        if not isinstance(reported, dict):
            continue
        for kind, names in reported.items():
            kept = merged.setdefault(str(kind), [])
            kept.extend(str(n) for n in (names or []) if str(n) not in kept)
    return merged


def added_tools(service_id: str, live: List[Dict[str, Any]], baseline: List[Dict[str, Any]], *, tenant_id: str,
                project_id: Optional[str]) -> Dict[str, str]:
    """The tools of ``live`` that ``baseline`` lacks, each with the content hash its embedding is kept under.

    Their embeddings are made where the project lacks them. When that
    fails every added tool is named with an empty hash (warning
    ``mcp_link_added_tools_not_embedded``): the tool search then ranks
    them by their words only, and the next listing tries again.
    """
    known = {str(t.get("name")) for t in baseline if t.get("name")}
    extra = [t for t in live if t.get("name") and str(t.get("name")) not in known]
    if not extra:
        return {}
    from motet.core.mcp.person_tool_vectors import added_tool_text, content_hash, ensure_vectors, worker_embedding

    try:
        embed_batch, model, dim = worker_embedding()
        texts = {str(t["name"]): added_tool_text(service_id, t) for t in extra}
        hashes = {name: content_hash(text, model=model, dim=dim) for name, text in texts.items()}
        ensure_vectors(tenant_id, project_id, {hashes[name]: text for name, text in texts.items()},
                       embed_batch=embed_batch, dim=dim)
    except Exception as exc:
        logger.warning("mcp_link_added_tools_not_embedded", service_id=service_id, tenant_id=tenant_id,
                       tools=len(extra), error=str(exc), error_type=type(exc).__name__, exc_info=True,
                       note="found by the keyword half of the tool search only")
        return {str(t["name"]): "" for t in extra}
    return hashes


def _stored_added(service_id: str, version: str, *, tenant_id: str, principal_id: str,
                  project_id: Optional[str]) -> Dict[str, str]:
    """The added tools a person's stored view names for ``version`` ({} when it has none)."""
    from motet.core.mcp.tool_lists import load_user_views_sync

    record = load_user_views_sync(tenant_id, principal_id, [service_id], project_id=project_id).get(service_id) or {}
    found = record.get("added") if record.get("version") == version else None
    return {str(k): str(v or "") for k, v in found.items()} if isinstance(found, dict) else {}


def refresh_tool_view(link: Any, service_id: str, config: Dict[str, Any], *, tenant_id: str,
                      principal_id: Optional[str], baseline: List[Dict[str, Any]],
                      review: Optional[Dict[str, Any]] = None, project_id: Optional[str] = None) -> str:
    """Compare the server's own listing with its stored list and keep the view that differs; what was done.

    ``baseline`` is the list the version's publish stored, as the tenant's
    installed entry carries it (``mcp_installs``: the ``tools`` of the entry).
    Returns ``stored``, ``cleared`` or ``unchanged``.
    """
    from motet.core.mcp.server_config import MCPInstanceConfig, normalize_server_config_dict
    from motet.core.mcp.protocol import MCP_DISCOVERY_PRINCIPAL_ID, Visibility
    from motet.core.mcp.tool_lists import (
        load_tool_view_sync, record_tool_changes, same_tools, service_version, store_tool_view,
        tool_dicts,
    )
    from motet.core.mcp.tool_review import CHANGES_META, TRUST_ALL, ToolHold, with_reviewed_text

    cfg = MCPInstanceConfig(**normalize_server_config_dict(service_id, dict(config)))
    version = service_version(cfg)
    person = principal_id if (cfg.visibility == Visibility.USER and principal_id
                              and principal_id != MCP_DISCOVERY_PRINCIPAL_ID) else None
    if cfg.visibility == Visibility.USER and person is None:
        return "unchanged"  # a per-person server listed for no person: nobody's view, and never the organization's
    pages = list_pages(link)
    live = tool_dicts(tool for page in pages for tool in (page.get("tools") or []))
    hold = ToolHold.of(review)
    if hold is not None:
        held = hold.hold_listing({"tools": live}, whole=True)
        # The seat's own hold already filtered this listing, so a tool it holds or does not offer is
        # missing here and would read as removed: what changed is what the seat reported with each page.
        changes = _seat_changes(pages) or (held.get("_meta") or {}).get(CHANGES_META)
        if isinstance(changes, dict) and any(changes.values()):
            record_tool_changes(service_id, version, {str(k): list(v or []) for k, v in changes.items()},
                                               tenant_id=tenant_id)
        if hold.reviewed.trust == TRUST_ALL:
            live = _trusted_listing(list(held.get("tools") or []), baseline)
        else:
            reviewed = {str(t.get("name")): t for t in baseline if t.get("name")}
            # The listing's own parameters and allowed values, with the words the review read.
            live = [{**reviewed[str(t["name"])],
                     "inputSchema": with_reviewed_text(t.get("inputSchema") or {},
                                                       reviewed[str(t["name"])].get("inputSchema"))}
                    for t in held.get("tools") or [] if str(t.get("name")) in reviewed]
    differs = not same_tools(live, baseline)
    current = load_tool_view_sync(service_id, version, tenant_id=tenant_id, principal_id=person,
                                  project_id=project_id)
    # A person's tools the stored list lacks, embedded for the tool search. A server held to its review lists
    # none here (the hold kept only reviewed tools); a trusted one, or one that is not held, lists its own.
    added = (added_tools(service_id, live, baseline, tenant_id=tenant_id, project_id=project_id)
             if person and differs else {})
    same_added = not added or added == _stored_added(service_id, version, tenant_id=tenant_id,
                                                     principal_id=str(person), project_id=project_id)
    if differs and not (same_tools(current, live) and same_added):
        store_tool_view(service_id, version, live, tenant_id=tenant_id, principal_id=person, project_id=project_id,
                        added=added or None)
        outcome = "stored"
    elif not differs and current is not None:
        store_tool_view(service_id, version, None, tenant_id=tenant_id, principal_id=person, project_id=project_id)
        outcome = "cleared"
    else:
        return "unchanged"
    logger.info("mcp_link_tool_view_changed", service_id=service_id, tenant_id=tenant_id, outcome=outcome,
                per_person=bool(person), tools=len(live))
    if cfg.visibility != Visibility.USER:
        announce_tools_changed(tenant_id, service_id)
    return outcome


def announce_tools_changed(tenant_id: str, service_id: str) -> bool:
    """Have the platform tell the organization's workers to register the server's tools again; True when it did.

    A worker's seat cannot publish on the organization's signal channel, so it asks the platform
    (``core.announce_mcp_tools_changed``), which also writes the server's entries in the organization's tool
    search from the same list. A refusal or failure is logged: the view is stored, and each worker registers it
    at its next start or the server's next announcement.
    """
    from motet.core.commands.builtin.tenancy import announce_mcp_tools_changed
    from motet.core.commands.command_data_classes import AnnounceMcpToolsChangedData
    from motet.core.execution.workspace_seat_client import WorkspaceSeatBroker

    try:
        answer = WorkspaceSeatBroker._dispatch(
            announce_mcp_tools_changed, AnnounceMcpToolsChangedData(tenant_id=tenant_id, service_id=service_id),
            tenant_id=tenant_id, timeout_seconds=ANNOUNCE_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("mcp_link_tool_view_not_announced", service_id=service_id, tenant_id=tenant_id,
                       error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return False
    logger.info("mcp_link_tool_view_announced", service_id=service_id, tenant_id=tenant_id,
                signals=answer.get("signals"), discovery=answer.get("discovery"))
    return True


def refresh_in_background(link: Any, service_id: str, config: Dict[str, Any], *, tenant_id: str,
                          principal_id: Optional[str], baseline: List[Dict[str, Any]],
                          review: Optional[Dict[str, Any]] = None,
                          on_done: Optional[Callable[[bool], None]] = None,
                          project_id: Optional[str] = None) -> None:
    """Run ``refresh_tool_view`` on a thread of its own: never on the call that started the server.

    ``on_done`` hears whether the listing succeeded.
    """
    from motet.core.workers.concurrency_primitives import WorkerThread

    def _run() -> None:
        succeeded = False
        try:
            outcome = refresh_tool_view(link, service_id, config, tenant_id=tenant_id, principal_id=principal_id,
                                        baseline=baseline, review=review, project_id=project_id)
            succeeded = True
            logger.info("mcp_link_tool_view_refreshed", service_id=service_id, tenant_id=tenant_id, outcome=outcome)
        except Exception as exc:
            logger.warning("mcp_link_tool_view_refresh_failed", service_id=service_id, tenant_id=tenant_id,
                           error=str(exc), error_type=type(exc).__name__, exc_info=True)
        finally:
            if on_done is not None:
                on_done(succeeded)

    WorkerThread(target=_run, daemon=True).start()


__all__ = ["ANNOUNCE_TIMEOUT_SECONDS", "LIST_TIMEOUT_SECONDS", "MAX_LIST_PAGES", "added_tools",
           "announce_tools_changed", "list_pages", "refresh_in_background", "refresh_tool_view"]
