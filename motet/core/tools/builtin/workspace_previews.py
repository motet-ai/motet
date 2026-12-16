"""
Motet - Workspace preview tool: show a managed process's server to the conversation's owner

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    ``core.code_preview`` opens a preview of a server a managed process
    runs in this conversation's workspace: its own address
    (``https://p-<id>.<preview domain>/``) that only the person who owns
    the conversation opens, served by the preview relay. One tool with
    ``action``:

    * ``open``: a preview of ``port``, which the managed process ``process``
      (started with ``core.code_process``) listens on. The record is
      written under the tenant with a dial token, and the workspace's link
      server is handed both (the seat's ``preview`` request), so it dials
      the relay;
    * ``list``: the conversation's previews, open and recently ended;
    * ``link``: a one-time address for the agent's own browser (its
      browser tool, in an MCP server seat), minted for the turn's
      principal and only for a preview of this conversation; the browser
      keeps the preview's cookie after its first request;
    * ``close``: end one; its address then says it was closed. Only the
      record changes: the relay refuses an ended preview's dial and serves
      its "ended" page, so a released workspace is not woken to close one.

Dependencies:
    - motet.core.previews.store: the record, its dial token, the relay's announcement
    - motet.core.execution.workspace_exec: ``run_preview``, the seat's ``preview`` request
    - motet.core.tools.builtin.workspace_files: ``code_target``, the conversation workspace a call derives
    - motet.core.conversations.ownership: the conversation's owner

Usage:
    run({"action": "open", "process": "web", "port": 5173})
    run({"action": "list"})
    run({"action": "link", "preview_id": "k3j2...", "path": "/"})
    run({"action": "close", "preview_id": "k3j2..."})

Notes:
    - Only the conversation workspace shows previews; a call with no
      conversation, or a turn that runs for someone other than the
      conversation's owner, is refused with the cause.
    - A stack with no preview relay (no ``platform:preview_relay``) opens
      none.
    - ``motet_sdk.permissions.TOOL_AREAS`` lists no area for it: it reaches
      the workspace and the preview records only.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlencode

from pydantic import BaseModel, Field

from motet.core.commands.context import get_motet_context_optional
from motet.core.execution.workspace_exec import WorkspaceRefused, run_preview
from motet.core.execution.workspace_seat_client import WorkspacePreviewError
from motet.core.previews.store import (
    TICKET_TTL_S, PreviewRecord, PreviewRefused, PreviewStore, RelaySettings, preview_url,
)
from motet.core.tools.protocol import err, ok

from ..registry import ToolRegistry
from .workspace_files import code_target
from .workspace_processes import CODE_PROCESS_TOOL

CODE_PREVIEW_TOOL = "core.code_preview"


class CodePreviewParams(BaseModel):
    """One action on the previews of this conversation's workspace."""

    action: Literal["open", "list", "link", "close"] = Field(..., description=(
        "open: a preview of a port a managed process listens on. list: this conversation's previews. link: a "
        "one-time address for your own browser tool. close: end one."))
    process: Optional[str] = Field(default=None, description=(
        "open: name of the managed process serving the port, as started with core.code_process (e.g. 'web')."))
    port: Optional[int] = Field(default=None, ge=1, le=65535, description=(
        "open: the port that process listens on (e.g. 5173)."))
    preview_id: Optional[str] = Field(default=None, description=(
        "link and close: id of the preview, as open or list returned it."))
    path: Optional[str] = Field(default=None, description="link: the page to land on, from the preview's root (e.g. "
                                                          "'/about'); '/' when omitted.")


def _store() -> PreviewStore:
    return PreviewStore()


def _view(record: PreviewRecord, relay: Optional[RelaySettings]) -> Dict[str, Any]:
    view = record.public(relay.base_url if relay else "")
    keep = ("id", "process", "port", "state", "url", "ended_because", "live")
    return {k: view[k] for k in keep if view.get(k) not in (None, "")}


def _owner(motet: Any, conversation_id: str) -> str:
    """The turn's principal when it owns ``conversation_id``; ``PreviewRefused`` with the cause otherwise."""
    from motet.core.conversations.ownership import get_conversation_owner_sync

    principal = str(getattr(motet, "principal_id", "") or "")
    if not principal:
        raise PreviewRefused("a preview is for the person who owns the conversation, and this turn runs for no person")
    owner = get_conversation_owner_sync(str(getattr(motet, "project_id", "") or ""), motet.tenant_id, conversation_id)
    if owner != principal:
        raise PreviewRefused("a preview is for the person who owns the conversation, and this turn runs for someone else")
    return principal


def _open(motet: Any, p: CodePreviewParams) -> Dict[str, Any]:
    if not p.process or p.port is None:
        raise PreviewRefused("open names the managed process and its port: pass process and port")
    store = _store()
    relay = store.relay()
    if relay is None:
        raise PreviewRefused("this Motet stack has no preview relay, so it shows no previews")
    workspace = code_target(motet, {}).workspace
    owner = _owner(motet, workspace.conversation_id)
    record, dial_token = store.create(
        tenant_id=workspace.tenant_id, project_id=str(getattr(motet, "project_id", "") or ""),
        conversation_id=workspace.conversation_id, owner_id=owner, process=p.process, port=p.port,
    )
    try:
        run_preview(workspace, {"action": "open", "id": record.id, "process": p.process, "port": p.port,
                                "token": dial_token, "dial": relay.dial})
    except (WorkspaceRefused, WorkspacePreviewError):
        store.discard(workspace.tenant_id, record.id)
        raise
    view = _view(record, relay)
    view["text"] = (f"Preview {record.id} shows port {p.port} of {p.process}: {view['url']}. Only the person who owns "
                    "this conversation can open it; give them the address. It ends when it is closed, when the process "
                    "stops, or when the workspace is reset.")
    return view


def _list(motet: Any) -> Dict[str, Any]:
    workspace = code_target(motet, {}).workspace
    store = _store()
    relay = store.relay()
    previews: List[Dict[str, Any]] = [_view(r, relay) for r in store.for_conversation(workspace.tenant_id,
                                                                                       workspace.conversation_id)]
    return {"previews": previews}


def _link(motet: Any, p: CodePreviewParams) -> Dict[str, Any]:
    """A one-time address for the agent's browser, minted for the turn's principal, for a preview of this conversation."""
    if not p.preview_id:
        raise PreviewRefused("link names the preview: pass preview_id")
    workspace = code_target(motet, {}).workspace
    store = _store()
    record = store.get(workspace.tenant_id, p.preview_id)
    if record is None or record.conversation_id != workspace.conversation_id:
        raise PreviewRefused(f"this conversation has no preview {p.preview_id!r}")
    if not record.is_open:
        raise PreviewRefused(f"preview {record.id} ended: {record.public()['ended_because']}")
    relay = store.relay()
    if relay is None:
        raise PreviewRefused("this Motet stack has no preview relay, so it shows no previews")
    principal = _owner(motet, workspace.conversation_id)
    page = p.path if p.path and p.path.startswith("/") and not p.path.startswith("//") else "/"
    ticket = store.mint_ticket(workspace.tenant_id, record.id, principal)
    url = preview_url(relay.base_url, record.id, f"/__motet/enter?{urlencode({'t': ticket, 'next': page})}")
    return {"id": record.id, "url": url, "expires_in": TICKET_TTL_S,
            "text": (f"Open {url} in your browser tool within {TICKET_TTL_S // 60} minutes. It works once: the browser "
                     "keeps the preview's cookie, so later pages of the preview open there without a new link. Never "
                     "give this address to the person; they open the preview's own url.")}


def _close(motet: Any, p: CodePreviewParams) -> Dict[str, Any]:
    if not p.preview_id:
        raise PreviewRefused("close names the preview: pass preview_id")
    workspace = code_target(motet, {}).workspace
    store = _store()
    record = store.get(workspace.tenant_id, p.preview_id)
    if record is None or record.conversation_id != workspace.conversation_id:
        raise PreviewRefused(f"this conversation has no preview {p.preview_id!r}")
    # The record decides: the relay serves an ended preview's page and refuses its dial, so closing wakes nothing.
    record = store.end(workspace.tenant_id, record.id, "closed") or record
    return _view(record, store.relay())


def run_preview_tool(params: Dict[str, Any]) -> Dict[str, Any]:
    """One preview call in the conversation workspace the call derives."""
    motet = get_motet_context_optional()
    if not getattr(motet, "conversation_id", None):
        return err(f"{CODE_PREVIEW_TOOL} shows a server in this conversation's workspace, and this call has no "
                   "conversation")
    try:
        p = CodePreviewParams(**params)
        if p.action == "open":
            return ok(_open(motet, p))
        if p.action == "close":
            return ok(_close(motet, p))
        if p.action == "link":
            return ok(_link(motet, p))
        return ok(_list(motet))
    except (WorkspaceRefused, WorkspacePreviewError, PreviewRefused, ValueError) as exc:
        return err(str(exc))


DESCRIPTION = (
    "Show the person a server running in this conversation's workspace: open a preview of a port a managed process "
    f"listens on, and the person who owns the conversation opens its address in their browser. Start the server with "
    f"{CODE_PROCESS_TOOL} first (ready_port waits until it listens); bind it to 0.0.0.0 or localhost. Do not use it "
    "to fetch a page's source yourself: curl localhost from core.code_shell. One action per call: open (process and "
    "port; returns the preview's id and url), list (this conversation's previews and whether each is open), link "
    "(preview_id: a one-time address for your own browser tool, to look at the page the person will see), close "
    "(preview_id). A preview ends when it is closed, its process stops, the workspace is reset or the conversation "
    "is deleted. Returns the preview (id, process, port, state, url)."
)


def register(registry: ToolRegistry) -> None:
    registry.register(
        name=CODE_PREVIEW_TOOL,
        description=DESCRIPTION,
        func=run_preview_tool,
        tool_schema=CodePreviewParams,
        category="shell",
        keywords=["preview", "browser", "dev server", "web app", "url", "workspace", "code"],
        presentation={"activity": "Opening a preview"},
    )


__all__ = ["CODE_PREVIEW_TOOL", "CodePreviewParams", "register", "run_preview_tool"]
