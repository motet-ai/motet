"""
Motet - Running one command in a workspace

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    The one route every exec call takes. A workspace is a seat (a
    Firecracker microVM or a Docker container) with ``/scratch`` on its
    own volume, of three kinds:

    * **conversation:** one per conversation, for the agent's own code, on
      the built-in ``code`` stack;
    * **skill:** one per conversation and skill, on the skill's bundle stack;
    * **fresh:** made for one call (keyed ``call:<command_id>``) and
      discarded after it.

    ``resolve_workspace`` derives the workspace from the call's context:
    the model picks only the kind, never a key. A kept kind (conversation
    or skill) with no conversation is refused with the cause, and a call
    that names no kind runs in the kept one when there is a conversation
    and in a fresh one when there is not. A ``core.spawn_agents`` child's
    kept workspaces are its parent conversation's, so a sub-agent works on
    the files its parent made and the parent sees what it writes. ``run_in_workspace`` takes the
    resolved workspace, an argv, the files to place and the output paths:
    it runs the argv in the seat and, when it succeeds, reads the outputs
    back before a fresh workspace is discarded.

    A skill workspace carries its skill's network policy (``network``,
    ``{"mode", "hosts"}``, the skill's install's); its execs and process
    starts send it, and the seat runs them behind it. The conversation
    workspace carries none and keeps the workspace's own network.

    A skill workspace also carries its skill's credentials
    (``credentials``, the install's approved ones, no value), of two
    kinds. Each exec and process start reads the bundle's own secrets
    now, as the bundle reads them (``credential_space.upstream_values``,
    an audit row each), and sends them on that request's ``upstreams``.
    A credential that names a person's Lockbox entry is read as the
    bundle with the call's person (``workspace_entries.skill_entries``,
    an audit row each) and sent on the request's ``intercepts``, with its
    leaf certificates: the workspace's proxy adds it, and the skill's
    scripts never hold it. A skill with none sends an empty hold. A
    bundle secret with ``delivery: env | file`` is read the same way for
    each exec only (``credential_space.delivered_values``) and sent on its
    ``delivered``: the seat gives it to that call alone, and every exact
    copy of it is scrubbed from the call's output and the files read back
    for it (``workspace_delivered``). A process start and a write to a
    running process never carry one: a managed process outlives the call
    and may be in a memory snapshot. The values go nowhere else: not into
    the request model, the ensure or the result.

    A conversation workspace carries the Lockbox entries the call's person
    lets its code use (``entries``, each with its access level;
    ``workspace_entries.granted_entries``, read when the workspace is
    resolved, no value). One that has any runs behind its proxy for every
    call (``network`` is ``{"mode": "open", "proxied": True, "entries":
    [...]}``, the entries by name), so the seat is ensured the same way by
    a command, a file read and a preview, and its record says which
    accounts it was given. A skill workspace with a limited policy names
    the entries its credentials name on its ensure (``ensure_network``).
    Each exec, process start and input to a running process reads the
    entries now, as the chat or the attached workspace with the call's
    person (``workspace_entries.held_entries``, an audit row each), and
    sends their values and leaf certificates on that request's
    ``intercepts``; in a schedule's fire a file write brings the fire's
    hold too, so nothing a person's own turn left in the proxy serves a
    run they did not approve;
    with nothing granted it sends an empty hold, which drops what the
    workspace's proxy held. The run's ``accounts`` are the lines that tell
    the agent whose accounts act, its ``raisable`` which of them a card can
    raise, its ``schedule_waits`` which of them a fire's schedule has not
    been allowed to use, its ``level_notes`` say who can raise
    each credential held at read and where, and ``mark_acts_as_person`` marks a
    tool's result with the entries' names: what such a workspace's code
    fetched may carry instructions planted for the agent. An entry a host answered 401 to
    (``result.credential_rejected``) is checked, so the Lockbox says it
    needs reconnecting. A fresh workspace of the agent's own code carries
    none. A skill's workspace has the same lines and the same mark for
    the entries its credentials name.

    A conversation the person attached their own workspace to (a record
    of its own, kept beyond any one conversation) runs its conversation
    workspace calls there instead: ``resolve_workspace`` reads the
    attachment on every call and checks the workspace's owner is the
    call's person. Only the owner resets it; a tool call's ``reset`` is
    refused. Skill workspaces stay the conversation's.

    The workspace file tools use ``read_file_lines``, ``read_file``,
    ``write_file`` and ``edit_file`` on a kept workspace (a fresh one ends with its call, so
    they refuse it). An edit replaces an exact string that occurs once
    (or every time, with ``replace_all``) and writes back over the digest
    it read. ``run_process`` sends a kept workspace's managed processes one
    ``process`` request (the process tools); ``run_preview`` sends the
    conversation workspace one ``preview`` request (``core.code_preview``).
    ``reset`` discards a kept
    workspace's seat and volume.

Dependencies:
    - motet.core.execution.workspace_seat_client: the seat session (ensure, link, discard), its file
      requests and the reset
    - motet.core.execution.models: ExecutionRequest / ExecutionResult / ExecutionInputFile
    - motet.core.execution.output_artifacts: ``Output``, the shape a read output takes
    - motet.core.bundles.credential_space: a skill's credential values for one request
    - motet.core.execution.workspace_delivered: the scrub of a call's delivered secrets
    - motet.core.execution.workspace_entries: the entries a person lets a conversation workspace or a skills
      bundle use

Usage:
    from motet.core.execution.workspace_exec import CONVERSATION, resolve_workspace, run_in_workspace

    workspace = resolve_workspace(None, kept=CONVERSATION, tenant_id="acme", conversation_id="c1",
                                  command_id="cmd-1", image_stack="code", oci_image_ref=ref)
    run = run_in_workspace(workspace, ["python3", "-V"], output_paths=["/scratch/out.csv"])
    run.result.exit_code, run.outputs

    window = read_file_lines(workspace, "/scratch/app.py", offset=1, limit=200, max_bytes=48_000)
    png = read_file(workspace, "/scratch/chart.png")
    edit_file(workspace, "/scratch/app.py", "DEBUG = True", "DEBUG = False")
    run_process(workspace, {"action": "start", "name": "web", "argv": ["bash", "--norc", "-c", "npm run dev"],
                            "cwd": "/scratch/app", "ready_port": 5173})
    run_preview(workspace, {"action": "open", "id": "abcd...", "process": "web", "port": 5173})
    reset(workspace)
    conversation_workspace("acme", "c1", "ada")   # the workspace c1's own code runs in, for a tool that asks about it

Notes:
    - Motet code that runs a fixed program passes its own argv, so no shell
      reads its arguments; the model-facing shells pass
      ``["bash", "--norc", "-c", command]``.
    - ``outputs`` is None when the command did not succeed (or nothing was
      asked for); each read output is ``(path, bytes, None)`` or
      ``(path, None, reason)``.
    - ``list_written=True`` has the seat name the files the argv wrote
      under ``/scratch`` (``result.written_files``) in the exec's own
      answer. ``on_output`` streams the argv's output to a callback while
      it runs (the seat sends it before its answer). ``keep_written_under`` (with it) also reads back, after a
      successful run, every file the argv wrote under that folder, beside
      ``output_paths``.
    - The working directory defaults to ``/scratch``; the skill shell runs
      from the skill's folder under it.
    - Grants or entries that cannot be read refuse the call with the
      cause: a workspace is not made again without its proxy, and a
      command never runs as nobody unannounced. ``run_preview`` with
      ``send_entries`` is the owner's wake: it sends the entries with a
      request that runs nothing, so the processes that come back can use
      them, and stands without them when they cannot be read.
    - A spawn child's parent comes from the conversation's stored
      parentage (``lineage.spawn_parent_conversation_id``); a parentage
      that cannot be read refuses the call rather than give the child a
      workspace of its own. A child cannot reset the workspace it shares.
      Their commands take turns in the workspace; a file or process request
      does not wait for another agent's command.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, ContextManager, Dict, List, Optional, Sequence, Tuple

import structlog

from .models import ExecutionInputFile, ExecutionRequest, ExecutionResult
from .output_artifacts import SCRATCH_PREFIX, Output
from .workspace_delivered import DeliveredScrub
from .workspace_entries import (
    OPEN_PROXIED,
    Granted,
    HeldEntries,
    check_rejected,
    granted_entries,
    held_entries,
    in_a_fire,
    skill_entries,
)
from .workspace_seat_client import (
    LineWindow,
    OutputSink,
    WorkspaceFileError,
    WorkspaceSeat,
    exec_in_seat,
    open_workspace_seat,
    preview_in_seat,
    process_in_seat,
    read_in_seat,
    read_lines_in_seat,
    reset_workspace,
    write_in_seat,
)

logger = structlog.get_logger(__name__)

CONVERSATION = "conversation"
SKILL = "skill"
FRESH = "fresh"
NEW_FILE_MODE = 0o644  # a file a file tool makes; one already there keeps its own


class WorkspaceRefused(ValueError):
    """The call cannot run in the workspace it names; the message is the cause."""


@dataclass(frozen=True)
class Workspace:
    """A resolved workspace: always derived from the call, never supplied by the model."""

    kind: str
    tenant_id: str
    conversation_id: str
    image_stack: str
    oci_image_ref: str = ""
    bundle_id: str = ""
    skill_name: str = ""
    call_id: str = ""
    # Set when a spawn child's call runs in its parent's workspace: the child's own conversation.
    shared_by: str = ""
    # A skill's network policy ({"mode", "hosts"}); None keeps the workspace's own network.
    network: Optional[Dict[str, Any]] = None
    # The person's own workspace attached to the conversation, which the call runs in instead of the conversation's.
    workspace_id: str = ""
    # A skill's approved credentials (``motet_sdk.exec_config.Credential``: the bundle's own secrets and the ones
    # that name a person's Lockbox entry); no value.
    credentials: Tuple[Any, ...] = ()
    # The installed version of the skill's bundle, for the audit row of a person's entry it uses.
    bundle_version: str = ""
    # The Lockbox entries the call's person lets this conversation workspace's code use, each with its access
    # level (``workspace_entries.granted_entries``); no value. A workspace with any runs behind its proxy.
    entries: Granted = ()

    @property
    def skill_authority(self) -> str:
        """What a skill workspace's certificate authority is named for: one skill of one bundle in one
        conversation while the workspace is kept, one call for a fresh one."""
        if self.kind == FRESH:
            return f"call:{self.call_id}"
        return f"skill:{self.conversation_id}:{self.bundle_id}:{self.skill_name}"


@dataclass
class WorkspaceRun:
    """One command's result, and its outputs when it succeeded."""

    result: ExecutionResult
    outputs: Optional[List[Output]] = None
    # What acts as the person in this workspace, one line per granted entry, in the agent's words.
    accounts: Tuple[str, ...] = ()
    # ``(name, note)`` for each credential held at read: who can raise the level, and where.
    level_notes: Tuple[Tuple[str, str], ...] = ()
    # The entries held at read that the person can raise from a card the agent asks for (``HeldEntries.raisable``).
    raisable: Tuple[str, ...] = ()
    # In a fire: the schedule whose approval the entries in ``schedule_waits`` wait for (``HeldEntries``).
    schedule_id: str = ""
    schedule_waits: Tuple[str, ...] = ()


def resolve_workspace(
    choice: Optional[str], *, kept: str, tenant_id: Optional[str], conversation_id: Optional[str],
    command_id: Optional[str], image_stack: str, oci_image_ref: Optional[str] = None, bundle_id: str = "",
    skill_name: str = "", network: Optional[Dict[str, Any]] = None, principal_id: Optional[str] = None,
    credentials: Tuple[Any, ...] = (), bundle_version: str = "",
) -> Workspace:
    """The workspace a call runs in: ``choice`` (``kept`` or ``fresh``), else ``kept`` with a conversation, else fresh.

    The conversation workspace is the person's own workspace when they
    attached one to the conversation (its parent's, for a spawn child);
    its owner must be the call's ``principal_id``.
    """
    if choice is not None and not isinstance(choice, str):
        raise WorkspaceRefused(f"workspace must be {kept!r} or {FRESH!r}, not {choice!r}")
    kind = (choice or "").strip().lower() or (kept if conversation_id else FRESH)
    if kind not in (kept, FRESH):
        raise WorkspaceRefused(f"workspace must be {kept!r} or {FRESH!r}, not {choice!r}")
    if not tenant_id:
        raise WorkspaceRefused("a workspace needs the call's tenant; this call has none")
    if kind == kept and not conversation_id:
        raise WorkspaceRefused(f"workspace: {kept} needs a conversation; pass workspace: {FRESH} for a clean one")
    if kind == FRESH and not command_id:
        raise WorkspaceRefused("a fresh workspace is keyed on the call's command id; this call has none")
    conversation, shared_by, workspace_id = str(conversation_id or ""), "", ""
    if kind == kept:
        parent = _spawn_parent(conversation, str(tenant_id))
        if parent:
            conversation, shared_by = parent, conversation
    entries: Granted = ()
    if kind == CONVERSATION:
        workspace_id = _attached(str(tenant_id), conversation, principal_id)
        entries = _granted(str(tenant_id), conversation, workspace_id, principal_id)
        if entries:
            # The names ride the ensure, so the seat's record says which accounts the workspace was given.
            network = {**OPEN_PROXIED, "entries": sorted(entry for entry, _access in entries)}
    return Workspace(
        kind=kind, tenant_id=str(tenant_id), conversation_id=conversation, image_stack=image_stack,
        oci_image_ref=oci_image_ref or "", bundle_id=bundle_id, skill_name=skill_name,
        call_id=str(command_id) if kind == FRESH else "", shared_by=shared_by, network=network,
        workspace_id=workspace_id, credentials=tuple(credentials), entries=entries, bundle_version=bundle_version,
    )


def conversation_workspace(tenant_id: Optional[str], conversation_id: Optional[str], principal_id: Optional[str], *,
                           command_id: Optional[str] = None) -> Workspace:
    """The workspace a conversation's own code runs in (``resolve_workspace`` for the code stack, kept by the
    conversation), with the entries its person gives that code.

    For a tool that asks about that workspace without running in it. With
    no conversation the answer is the fresh workspace of ``command_id``,
    as a command's would be; raises ``WorkspaceRefused`` as
    ``resolve_workspace`` does.
    """
    from .image_stacks import CODE_STACK

    return resolve_workspace(None, kept=CONVERSATION, tenant_id=tenant_id, conversation_id=conversation_id,
                             command_id=command_id, image_stack=CODE_STACK, principal_id=principal_id)


def _granted(tenant_id: str, conversation_id: str, workspace_id: str,
             principal_id: Optional[str]) -> Granted:
    """The entries the call's person lets this conversation workspace's code use. Read here, never from the model."""
    try:
        return granted_entries(tenant_id, conversation_id=conversation_id, workspace_id=workspace_id,
                               principal_id=principal_id)
    except Exception as exc:
        # A grant that cannot be read is not answered as none: the workspace would be made again without its proxy.
        logger.error("workspace_grants_unreadable", tenant_id=tenant_id, conversation_id=conversation_id,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise WorkspaceRefused(f"cannot tell which of your accounts this workspace may use: {exc}") from exc


def _attached(tenant_id: str, conversation_id: str, principal_id: Optional[str]) -> str:
    """The person's own workspace attached to the conversation; "" for none. Read here, never from the model."""
    from motet.core.distributed.seats.own_workspaces import OwnWorkspaceRefused, resolve_attached

    try:
        return resolve_attached(tenant_id, conversation_id, principal_id=principal_id) or ""
    except OwnWorkspaceRefused as exc:
        raise WorkspaceRefused(str(exc)) from exc


def _spawn_parent(conversation_id: str, tenant_id: str) -> Optional[str]:
    """The parent conversation whose workspaces a spawn child uses; None for any other conversation."""
    from motet.core.conversations.lineage import LineageUnreadable, spawn_parent_conversation_id

    try:
        return spawn_parent_conversation_id(conversation_id, tenant_id=tenant_id)
    except LineageUnreadable as exc:
        raise WorkspaceRefused(f"cannot tell whose workspace this conversation works in: {exc}") from exc


def run_in_workspace(
    workspace: Workspace, argv: Sequence[str], *, cwd: str = SCRATCH_PREFIX,
    input_files: Sequence[ExecutionInputFile] = (), output_paths: Sequence[str] = (),
    timeout_seconds: Optional[int] = None, max_output_bytes: Optional[int] = None, correlation_id: str = "",
    list_written: bool = False, keep_written_under: str = "", on_output: Optional[OutputSink] = None,
) -> WorkspaceRun:
    """Run ``argv`` in the workspace with the files placed; read ``output_paths`` (under ``/scratch``) when it succeeds.

    ``list_written`` asks the seat which files the argv wrote
    (``result.written_files``); ``keep_written_under`` reads back the ones
    under that folder with the outputs; ``on_output`` is told the argv's
    output while it runs (an ``OutputSink``).
    """
    request = ExecutionRequest(
        argv=list(argv), cwd=cwd, timeout_seconds=timeout_seconds, correlation_id=correlation_id or None,
        input_files=list(input_files), list_written=list_written, network=workspace.network,
    )
    if max_output_bytes is not None:
        request.max_output_bytes = max_output_bytes
    try:
        upstreams = _own_secrets(workspace)
        delivered = _delivered_secrets(workspace)
        held = _held(workspace)
    except WorkspaceRefused as exc:
        return WorkspaceRun(result=ExecutionResult(exit_code=-1, error=str(exc)))
    told: Dict[str, Any] = ({"accounts": held.lines, "level_notes": held.level_notes, "raisable": held.raisable,
                             "schedule_id": held.schedule_id, "schedule_waits": held.schedule_waits}
                            if held is not None else {})
    scrub = DeliveredScrub.of(delivered)
    with _session(workspace) as seat:
        result = exec_in_seat(seat, request, on_output=on_output, upstreams=upstreams,
                              intercepts=held.intercepts if held is not None else None, delivered=delivered)
        if result.credential_rejected:
            # Checked now, so the Lockbox says which need reconnecting. A skill's credential is named as its author
            # named it; the entry it names is the one checked.
            named = {name: entry for name, entry in _entry_credentials(workspace)}
            check_rejected(workspace.tenant_id, [named.get(name, name) for name in result.credential_rejected])
        if not succeeded(result):
            return WorkspaceRun(result=result, **told)
        under = keep_written_under.rstrip("/") + "/" if keep_written_under else ""
        wanted = list(dict.fromkeys([*output_paths, *(p for p in result.written_files if under and p.startswith(under))]))
        if not wanted:
            return WorkspaceRun(result=result, **told)
        outputs = read_in_seat(seat, wanted)
        # The files a call returns are its output too: no copy of a secret it was given goes back with them.
        return WorkspaceRun(result=result, outputs=scrub.outputs(outputs) if scrub is not None else outputs, **told)


def _entry_credentials(workspace: Workspace) -> List[Tuple[str, str]]:
    """``(name, entry)`` for each of a skill workspace's credentials that names a person's Lockbox entry."""
    from motet_sdk.exec_config import EntryCredential

    if workspace.kind == CONVERSATION:
        return []
    return [(c.name, c.entry) for c in workspace.credentials if isinstance(c, EntryCredential)]


def acting_entries(workspace: Workspace) -> List[str]:
    """The Lockbox entries a workspace's code may act with, by name: a conversation workspace's granted ones, a
    skill workspace's the ones its credentials name."""
    if workspace.kind == CONVERSATION:
        return [entry for entry, _access in workspace.entries]
    return [entry for _name, entry in _entry_credentials(workspace)]


def _held(workspace: Workspace) -> Optional[HeldEntries]:
    """The entries of the call's person a workspace's proxy adds, read now; None for a workspace with no proxy to
    tell.

    A conversation workspace's are the ones its person granted it; a
    skill workspace's are its credentials that name an entry, read as the
    bundle. Either with none still answers an empty hold, so its proxy
    drops what an earlier request brought.
    """
    try:
        if workspace.kind == CONVERSATION:
            return held_entries(workspace.tenant_id, conversation_id=workspace.conversation_id,
                                workspace_id=workspace.workspace_id, granted=workspace.entries)
        if workspace.network is None or not workspace.bundle_id:
            return None
        return skill_entries(workspace.tenant_id, bundle_id=workspace.bundle_id, workspace=workspace.skill_authority,
                             credentials=workspace.credentials, version=workspace.bundle_version,
                             conversation_id="" if workspace.kind == FRESH else workspace.conversation_id)
    except Exception as exc:
        # Refused, never run without them: a command that expects an account must not run as nobody unannounced.
        logger.error("workspace_entries_unreadable", tenant_id=workspace.tenant_id,
                     conversation_id=workspace.conversation_id, error=str(exc), error_type=type(exc).__name__,
                     exc_info=True)
        raise WorkspaceRefused(f"cannot read the accounts this workspace may use: {exc}") from exc


def _fire_hold(workspace: Workspace) -> Optional[Dict[str, Any]]:
    """In a schedule's fire, the hold a request that changes the workspace's files brings; None in any other run.

    A workspace's proxy holds what the latest request brought. A person's
    own turn may have left their credential there with a process that
    reruns what is on disk (a development server, a watcher), so a fire
    that writes a file would make that process act as the person, at the
    chat's level, in a run they never approved. The fire's own hold
    replaces it first: no value when the person did not approve the
    schedule, the lower level when they did.
    """
    if not in_a_fire():
        return None
    held = _held(workspace)
    return held.intercepts if held is not None else None


def _own_secrets(workspace: Workspace) -> Optional[List[Dict[str, str]]]:
    """A skill workspace's own secrets as credentialed upstreams, with their values, read now; None for a workspace
    with no policy. A credential that names a person's entry is not among them (``_held``)."""
    if workspace.network is None or workspace.kind == CONVERSATION:
        return None
    if not workspace.credentials:
        return []
    from motet.core.bundles.credential_space import upstream_values
    from motet.core.commands.context import get_motet_context_optional

    motet = get_motet_context_optional()
    if motet is None:
        raise WorkspaceRefused("this skill's credentials are read for a command; this call has no command context")
    try:
        return upstream_values(motet, workspace.bundle_id, workspace.credentials)
    except (PermissionError, RuntimeError, ValueError) as exc:
        raise WorkspaceRefused(f"cannot read this skill's credentials: {exc}") from exc


def _delivered_secrets(workspace: Workspace) -> Optional[List[Dict[str, str]]]:
    """A skill workspace's secrets delivered inside the sandbox (``delivery: env | file``), with their values, read
    now for one exec; None when it has none. Never a person's entry: those are only ever the proxy's."""
    from motet_sdk.exec_config import DeliveredCredential

    if workspace.kind != SKILL or not any(isinstance(c, DeliveredCredential) for c in workspace.credentials):
        return None
    from motet.core.bundles.credential_space import delivered_values
    from motet.core.commands.context import get_motet_context_optional

    motet = get_motet_context_optional()
    if motet is None:
        raise WorkspaceRefused("this skill's credentials are read for a command; this call has no command context")
    try:
        return delivered_values(motet, workspace.bundle_id, workspace.credentials) or None
    except (PermissionError, RuntimeError, ValueError) as exc:
        raise WorkspaceRefused(f"cannot read this skill's credentials: {exc}") from exc


def ensure_network(workspace: Workspace) -> Optional[Dict[str, Any]]:
    """The network a workspace's ensure names, so the seat's record says which accounts it was given.

    A conversation workspace's already names its entries. A skill
    workspace with a limited policy (``none`` or hosts) adds the entries
    its credentials name; ``proxied`` marks them as given through its
    proxy and changes nothing else about a limited policy. An ``open``
    skill names none, since ``proxied`` would put it behind a gate.
    """
    from motet_sdk.exec_config import NETWORK_OPEN

    named = sorted({entry for _name, entry in _entry_credentials(workspace)})
    if not named or workspace.network is None or workspace.network.get("mode") == NETWORK_OPEN:
        return workspace.network
    return {**workspace.network, "proxied": True, "entries": named}


def _session(workspace: Workspace) -> ContextManager[WorkspaceSeat]:
    return open_workspace_seat(
        tenant_id=workspace.tenant_id, conversation_id="" if workspace.workspace_id else workspace.conversation_id,
        bundle_id=workspace.bundle_id, skill_name=workspace.skill_name, image_stack=workspace.image_stack,
        oci_image_ref=workspace.oci_image_ref, call_id=workspace.call_id, network=ensure_network(workspace),
        workspace_id=workspace.workspace_id,
    )


def _kept(workspace: Workspace) -> Workspace:
    if workspace.kind == FRESH:
        raise WorkspaceRefused("a fresh workspace ends with its call; its files come out through output_paths")
    return workspace


# --- files in a kept workspace ---

def read_file_lines(
    workspace: Workspace, path: str, *, offset: int, limit: int, max_bytes: int,
    files: Sequence[ExecutionInputFile] = (),
) -> LineWindow:
    """A window of a file's lines; ``files`` are placed first. Raises ``WorkspaceFileError`` with the cause."""
    with _session(_kept(workspace)) as seat:
        return read_lines_in_seat(seat, path, offset=offset, limit=limit, max_bytes=max_bytes, files=files)


def read_file(workspace: Workspace, path: str, *, files: Sequence[ExecutionInputFile] = ()) -> bytes:
    """One whole file's bytes; ``files`` are placed first. Raises ``WorkspaceFileError`` with the cause."""
    with _session(_kept(workspace)) as seat:
        return _whole_file(seat, path, files)


def _whole_file(seat: WorkspaceSeat, path: str, files: Sequence[ExecutionInputFile] = ()) -> bytes:
    [(_path, content, reason)] = read_in_seat(seat, [path], files)
    if content is None:
        raise WorkspaceFileError(reason or f"{path} is not in the workspace")
    return content


def write_file(workspace: Workspace, path: str, content: bytes, *, files: Sequence[ExecutionInputFile] = ()) -> None:
    """Write one file (parents made; an existing file keeps its mode); ``files`` are placed with it."""
    intercepts = _fire_hold(_kept(workspace))
    with _session(workspace) as seat:
        write_in_seat(seat, [*files, ExecutionInputFile(path=path, content=content, mode=NEW_FILE_MODE)],
                      intercepts=intercepts)


def edit_file(
    workspace: Workspace, path: str, old: str, new: str, *, replace_all: bool = False,
    files: Sequence[ExecutionInputFile] = (),
) -> int:
    """Replace ``old`` with ``new`` in a UTF-8 file; returns the replacements made.

    ``old`` must occur exactly once unless ``replace_all``. The write names
    the digest the file was read with, so a file changed in between is
    refused (``WorkspaceFileChanged``) and left as it is.
    """
    if not old:
        raise WorkspaceFileError("the text to replace is empty")
    intercepts = _fire_hold(_kept(workspace))
    with _session(workspace) as seat:
        content = _whole_file(seat, path, files)
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceFileError(f"{path} is not UTF-8 text") from exc
        found = text.count(old)
        if found == 0:
            raise WorkspaceFileError(f"the text to replace does not occur in {path}")
        if found > 1 and not replace_all:
            raise WorkspaceFileError(
                f"the text to replace occurs {found} times in {path}; include more of the surrounding text so it "
                "occurs once, or pass replace_all"
            )
        write_in_seat(seat, [ExecutionInputFile(
            path=path, content=text.replace(old, new).encode("utf-8"), mode=NEW_FILE_MODE,
            expect_sha256=hashlib.sha256(content).hexdigest(),
        )], intercepts=intercepts)
        return found


# --- managed processes in a kept workspace ---

def run_process(
    workspace: Workspace, header: Dict[str, Any], files: Sequence[ExecutionInputFile] = (),
) -> Dict[str, Any]:
    """One ``process`` request (``action``: start, list, read, write, stop, status) in a kept workspace; the seat's answer.

    A ``start`` and a ``write`` (input to a running process) read the
    entries of the call's person now and send them, as a command does; the
    other actions make nothing act and keep what the proxy holds. No
    request here carries a skill's delivered secrets (``delivery: env |
    file``): a managed process outlives the call, and the seat refuses one.
    ``files`` are placed under a start's cwd. Raises ``WorkspaceProcessError``
    with the seat's cause, and ``WorkspaceRefused`` for a fresh workspace or
    entries that cannot be read.
    """
    if workspace.kind == FRESH:
        raise WorkspaceRefused("a managed process runs in a kept workspace; a fresh one ends with its call")
    action = header.get("action")
    if action in ("start", "write"):
        # Both make the workspace's code act, so both bring the entries read now for this call: input to a
        # process an earlier call started must not ride on what that call's person or run was given.
        held = _held(workspace)
        if action == "start" and workspace.network is not None:
            header = {**header, "network": workspace.network}
            upstreams = _own_secrets(workspace)
            if upstreams is not None:
                header["upstreams"] = upstreams
        if held is not None:
            header = {**header, "intercepts": held.intercepts}
    with _session(workspace) as seat:
        return process_in_seat(seat, header, files)


def run_preview(workspace: Workspace, header: Dict[str, Any], *, send_entries: bool = False) -> Dict[str, Any]:
    """One ``preview`` request (``action``: open, close, list) in the conversation workspace; the seat's answer.

    ``send_entries`` sends the entries the person lets the workspace use
    with the request: its owner's wake, so the processes that come back
    with it can use them before any command runs.

    Raises ``WorkspacePreviewError`` with the seat's cause, and
    ``WorkspaceRefused`` for any other workspace: only the conversation
    workspace shows previews.
    """
    if workspace.kind != CONVERSATION:
        raise WorkspaceRefused("only the conversation workspace shows previews")
    if send_entries and workspace.entries:
        try:
            held = _held(workspace)
        except WorkspaceRefused as exc:
            # The wake stands: its processes get the proxy's refusal until the person's next command brings them.
            logger.warning("workspace_wake_entries_not_sent", tenant_id=workspace.tenant_id,
                           conversation_id=workspace.conversation_id, error=str(exc))
            held = None
        if held is not None:
            header = {**header, "intercepts": held.intercepts}
    with _session(workspace) as seat:
        return preview_in_seat(seat, header)


def reset(workspace: Workspace) -> None:
    """Discard a kept workspace's seat and volume, so its next call starts empty; artifacts are not touched."""
    _kept(workspace)
    if workspace.shared_by:
        raise WorkspaceRefused("a sub-agent works in its parent's workspace and cannot reset it")
    if workspace.workspace_id:
        raise WorkspaceRefused("this conversation works in its person's own workspace; only they reset it, in Chat "
                               "Explorer's Workspace view")
    reset_workspace(tenant_id=workspace.tenant_id, conversation_id=workspace.conversation_id,
                    bundle_id=workspace.bundle_id, skill_name=workspace.skill_name)


def mark_acts_as_person(result: Dict[str, Any], workspace: Workspace) -> None:
    """Mark a tool's result as coming from a workspace whose code acts as its person; nothing for any other.

    The mark is the Lockbox entries the workspace's code may use, by name
    (``acting_entries``). What such a workspace's commands print and its
    files hold may come from the person's service (an issue, a cloned
    file), so the injection check reads the result as it reads a web page
    (``acts_as_person``).
    """
    from motet.core.oversight.checks import WORKSPACE_ACCOUNTS_KEY

    entries = acting_entries(workspace)
    if entries:
        result[WORKSPACE_ACCOUNTS_KEY] = entries


def succeeded(result: ExecutionResult) -> bool:
    """The command ran and exited 0 within its time: the one test for capturing outputs and ``process_status``."""
    return not result.error and not result.timed_out and result.exit_code == 0


__all__ = [
    "CONVERSATION", "FRESH", "SKILL", "Workspace", "WorkspaceRefused", "WorkspaceRun", "acting_entries",
    "conversation_workspace", "edit_file", "ensure_network", "read_file",
    "read_file_lines",
    "mark_acts_as_person", "reset", "resolve_workspace", "run_in_workspace", "run_preview", "run_process", "succeeded",
    "write_file",
]
