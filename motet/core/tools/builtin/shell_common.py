"""
Motet - What the workspace shells share

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    ``core.code_shell`` (the agent's own code, in the conversation
    workspace) and ``core.skill_shell`` (a skill's commands, in its skill
    workspace) take the same input and give the same result. This module
    holds that once:

    * ``parse_shell_call``: ``command``, ``timeout_seconds``,
      ``max_output_bytes``, ``input_artifacts`` and ``output_paths``,
      validated;
    * ``skill_folder_files``: a skill's files (Python caches left out),
      placed under its workspace folder ``/scratch/skills/<name>``;
      ``skill_files_with_links`` adds the sibling skills it links to by
      relative path, each under its own folder;
    * ``shell_argv``: the argv a command runs as, by bash reading no startup
      file;
    * ``run_argv``: the input artifacts read and placed, the argv run in the
      resolved workspace (``workspace_exec.run_in_workspace``), the named
      outputs saved as the caller's artifacts, and one result: ``ok`` with
      ``process_status``, ``returncode``, stdout and stderr, or ``err`` when
      nothing ran. ``reset: true`` discards the kept workspace first
      (``workspace_exec.reset``); with ``workspace: fresh`` it is refused.

Dependencies:
    - motet.core.execution.workspace_exec: the one exec route
    - motet.core.execution.output_artifacts: input artifacts in, outputs saved out
    - motet.core.skills.assembly: the skill's workspace folder and which of its files are runtime caches
    - motet.core.tools.tool_output: the running call's live output sink
    - pydantic: the ``input_artifacts`` item model in both tool schemas

Usage:
    command, call = parse_shell_call(params)
    workspace = resolve_workspace(params.get("workspace"), kept=CONVERSATION, ...)
    return run_argv(motet, workspace, shell_argv(command), call, tool_name="core.code_shell")

Notes:
    - A workspace's home is ``/scratch``, which every command can write,
      so bash is run non-login with ``--norc``: it reads no
      ``~/.bash_profile``, ``~/.bash_login``, ``~/.profile``,
      ``~/.bash_logout`` or ``~/.bashrc``, and no ``/etc/profile``. ``PATH``
      and every other variable are the workspace image's.
    - An input artifact the call cannot read refuses the whole call; an
      output that cannot be read back or saved is an ``output_errors`` entry.
    - Outputs are captured only after a successful run (exit 0, no
      timeout); otherwise ``output_capture_skipped`` says why.
    - A run inside ``core.tool_execution`` streams its output while it runs:
      the seat sends it and ``tool_output_sink`` puts each piece on the
      task's stream as a ``tool_output`` event for the call's card (capped
      at the seat, which says ``truncated`` once). The result is unchanged.
    - ``/scratch/outputs`` is where a call writes files for the user: it
      is made before every call, and after a successful run each file the
      run wrote there is kept like an ``output_paths`` file and handed to
      the user with the reply (the result's ``media``). An ``output_paths``
      file outside it is kept without going to the user.
    - A command stopped at the time limit of the call that sent it, before
      its own ``timeout_seconds``, carries ``timeout_note`` saying so and how
      long it waited for its turn.
    - A command the workspace killed (past its memory, or past its disk
      limit on a Docker volume with no quota) is ``failed`` with
      ``killed_for`` (``memory`` or ``disk``) and ``killed_note`` naming the
      limit, right after the return code.
    - A skill command whose requests the skill's network policy refused
      carries ``network_refused`` (host, port and reason each) and
      ``network_note`` right after the return code. So does a command
      whose request the workspace's proxy refused for the access level of
      a person's account (reason ``access_level``), with a note that ends
      on who can raise it and where (``access_refused_note``: the
      Workspace view, the Lockbox for a skill's bundle or a schedule, or
      nobody when the bundle asks for no more; for the agent's own code in a
      person's turn it tells the agent instead to ask at once for the card
      that raises it, ``raise_level_note``, rather than offer the person
      choices), or because the account has no credential to send
      (``credential_not_set``, ``credential_expired``). In a schedule's
      fire whose schedule the person has not allowed to use the account,
      that note says so and where they allow it (the schedule's row under
      Automations, or the card ``core.lockbox_ask`` shows with
      ``for_schedule``: ``schedule_unset_note``), never that a skill's
      permission lapsed.
    - A command in a conversation workspace whose code the person lets use
      a Lockbox entry carries ``accounts``: one line per entry saying what
      acts as the person and at which level, or what the person has to do
      first. ``credential_rejected`` names an entry the service answered
      401 to, with ``credential_note``. Such a result also carries
      ``workspace_accounts`` (the entries by name), which marks it for the
      injection check (``oversight.checks.check_tool_result``).
    - A failed command in a conversation workspace whose output names a
      service the workspace's code was not given (one of an entry's hosts,
      or the variable its command-line program reads for a token) carries
      ``account_needed`` (the entries by name) and ``account_note``, which
      tells the agent to ask with core.lockbox_ask and ``for_code``
      (through core.tool_call where the turn's tool list lacks it) and
      never for a token. In a fresh workspace of the agent's own code, in
      a conversation, the same ``account_needed`` comes with a note that
      sends the agent back to the conversation's workspace: a fresh one
      is given no account.
    - A result whose workspace's ``/scratch`` is more than 80% full
      (``DISK_WARN_FRACTION``, from the ``scratch`` the seat reports with
      every answer) carries ``workspace_disk`` (used, total, percent and a
      note) right after the return code; any other result carries none.
    - A successful run's result names the files it wrote under ``/scratch``
      that the call did not keep (``unkept_files``, with ``unkept_note``
      on how to hand one over): the user can open only a kept file, so the
      model learns which files have not reached them. The seat lists them
      (``list_written``).
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import structlog
from motet_sdk.process.egress_intercept import REFUSED_ACCESS_LEVEL, REFUSED_EXPIRED, REFUSED_NOT_SET
from pydantic import BaseModel, Field, model_validator

from motet.core.execution.models import ExecutionInputFile, ExecutionResult, ScratchUsage
from motet.core.execution.output_artifacts import (
    OUTPUTS_DIR,
    SCRATCH_PREFIX,
    capture_outputs,
    normalize_scratch_path,
    read_input_artifacts,
    reply_media,
)
from motet.core.execution.workspace_entries import accounts_needed
from motet.core.execution.workspace_exec import (
    CONVERSATION,
    FRESH,
    Workspace,
    WorkspaceRefused,
    reset,
    run_in_workspace,
    succeeded,
    mark_acts_as_person,
)
from motet.core.seat.workspace_server import size_text
from motet.core.skills.assembly import is_hidden_runtime_resource, skill_workspace_folder
from motet.core.tools.protocol import err, ok
from motet.core.tools.tool_output import tool_output_sink

logger = structlog.get_logger(__name__)

# A result warns of a full /scratch (``workspace_disk``) past this share of the volume.
DISK_WARN_FRACTION = 0.8
# How many unkept files a result names (the seat lists at most 50).
UNKEPT_LIMIT = 20
UNKEPT_NOTE = (
    f"The user cannot open these files. To hand one over, copy it into {OUTPUTS_DIR}: files a call writes there "
    "go to the user with your reply."
)
UNKEPT_FRESH_NOTE = (
    f"This fresh workspace is gone, and these files with it. Run again and write the files the user should get "
    f"into {OUTPUTS_DIR}."
)
NETWORK_REFUSED_NOTE = (
    "This skill's network refused these destinations: its install allows only what its organization's admin "
    "approved. Tell the user which host was refused and why; do not retry another way."
)
ACCESS_REFUSED_LEAD = (
    "The workspace's proxy refused these requests: the person's account is used here to read, not to change "
    "anything. Tell the user what you wanted to do."
)
#: The lead when the person can raise the level from a card the agent asks for.
ACCESS_REFUSED_RAISE_LEAD = (
    "The workspace's proxy refused these requests: the person's account is read only for your code in this "
    "workspace, so it can read but not change anything."
)
#: What the note ends on when the worker sent no sentence on who can raise the level.
ACCESS_REFUSED_WHO = "Only the person can raise that access."
CREDENTIAL_UNSET_NOTE = (
    "The workspace's proxy refused these requests: the person lets this workspace's code use their account, and "
    "the account has no credential the proxy can send now. The accounts line says why: what the person has to do in "
    "the Lockbox, or that this is a scheduled run, where no account is used. Do not ask them for a token in the "
    "chat, and do not retry another way."
)
PROXY_REFUSED_NOTE = (
    "The workspace's proxy refused these requests to a service the person's account is sent to. Tell the user "
    "which host was refused and why; do not retry another way."
)
CREDENTIAL_REJECTED_NOTE = (
    "The service refused the person's stored credential (HTTP 401). Tell the user to reconnect it in the Lockbox; "
    "do not ask them for a token in the chat."
)
# Placed before every call (where none is) so the outputs folder exists; hidden, so no listing names it.
_OUTPUTS_MARKER = ExecutionInputFile(path=f"{OUTPUTS_DIR}/.keep", content=b"", if_absent=True)

MIN_OUTPUT_BYTES = 1024
RESET_DESCRIPTION = (
    "true discards this workspace first (every file under /scratch, installed packages, running processes), so the "
    "command runs in an empty one; artifacts are kept. Use it when the workspace is in a bad state. Default false."
)


def shell_argv(command: str) -> List[str]:
    """The argv both shells and the process tools run ``command`` with: bash reading no startup file.

    Not a login shell, which would read the profile and logout files under
    ``HOME``. ``--norc``, because bash reads ``~/.bashrc`` even for ``-c``
    when its stdin is a socket (a managed process's input pipe can be one).
    """
    return ["bash", "--norc", "-c", command]


class ArtifactInput(BaseModel):
    """One artifact to place in the workspace before the command runs."""

    artifact_id: str = Field(..., description="Artifact id visible to the current request.")
    path: Optional[str] = Field(
        default=None,
        description="Destination path under /scratch. If omitted, /scratch/<filename> is used.",
    )
    filename: Optional[str] = Field(
        default=None,
        description="Original filename, used for the path when path is omitted.",
    )

    @model_validator(mode="after")
    def _fill_path_from_filename(self) -> "ArtifactInput":
        if self.path:
            return self
        leaf = posixpath.basename(str(self.filename or "").strip())
        if not leaf or leaf in {".", ".."}:
            raise ValueError("input_artifacts[] must include path or filename")
        self.path = f"{SCRATCH_PREFIX}/{leaf}"
        return self


@dataclass
class ShellCall:
    """A call's validated limits and files: what ``run_argv`` needs beside the argv."""

    timeout_seconds: Optional[int] = None
    max_output_bytes: Optional[int] = None
    inputs: List[ArtifactInput] = field(default_factory=list)
    output_paths: List[str] = field(default_factory=list)
    reset: bool = False


def _optional_int(params: Dict[str, Any], name: str, minimum: int) -> Optional[int]:
    raw = params.get(name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def parse_shell_call(params: Dict[str, Any]) -> Tuple[str, ShellCall]:
    """The command and the rest of the parameters both shells take; raises ValueError with the cause."""
    command = params.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string")
    if "\x00" in command:
        raise ValueError("command must not contain null bytes")
    raw_inputs = params.get("input_artifacts") or []
    raw_outputs = params.get("output_paths") or []
    if not isinstance(raw_inputs, list) or not isinstance(raw_outputs, list):
        raise ValueError("input_artifacts and output_paths must be lists")
    try:
        inputs = [item if isinstance(item, ArtifactInput) else ArtifactInput(**item) for item in raw_inputs]
    except TypeError as exc:
        raise ValueError(f"input_artifacts[] must be objects: {exc}") from exc
    reset = params.get("reset")
    if reset is not None and not isinstance(reset, bool):
        raise ValueError("reset must be true or false")
    return command, ShellCall(
        timeout_seconds=_optional_int(params, "timeout_seconds", 1),
        max_output_bytes=_optional_int(params, "max_output_bytes", MIN_OUTPUT_BYTES),
        inputs=inputs,
        output_paths=[normalize_scratch_path(p, field_name="output_paths[]") for p in raw_outputs],
        reset=bool(reset),
    )


def skill_folder_files(skill_dir: Path, name: str) -> List[ExecutionInputFile]:
    """Every file of the skill at ``skill_dir`` (Python caches left out), placed under its folder in the workspace."""
    files: List[ExecutionInputFile] = []
    for path in sorted(p for p in skill_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(skill_dir).as_posix()
        if is_hidden_runtime_resource(rel):
            continue
        try:
            content = path.read_bytes()
        except OSError as exc:  # a file that vanished mid-walk; the skill runs without it
            logger.warning("skill_file_unreadable", skill=name, path=str(path), error=str(exc))
            continue
        files.append(ExecutionInputFile(
            path=f"{skill_workspace_folder(name)}/{rel}", content=content, mode=0o600,
        ))
    return files


def skill_files_with_links(skill_dir: Path, name: str) -> List[ExecutionInputFile]:
    """The skill's files and those of the sibling skills it links to, each under its own folder.

    A published skill set reads a sibling by relative path
    (``../gws-shared/SKILL.md``); placing the linked folders beside the
    skill (``linked_skill_folders``) makes those paths work as written.
    """
    from motet.core.skills.assembly import linked_skill_folders

    files = skill_folder_files(skill_dir, name)
    for sibling in linked_skill_folders(skill_dir):
        files.extend(skill_folder_files(sibling, sibling.name))
    return files


def process_status(result: ExecutionResult) -> str:
    if result.timed_out:
        return "timed_out"
    return "succeeded" if succeeded(result) else "failed"


def run_argv(
    motet: Any, workspace: Workspace, argv: Sequence[str], call: ShellCall, *, tool_name: str,
    cwd: str = SCRATCH_PREFIX, files: Sequence[ExecutionInputFile] = (),
    artifact_metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run ``argv`` in ``workspace`` with the call's inputs and outputs; the shells' one result.

    ``call.reset`` discards the kept workspace first, so the command runs
    in an empty ``/scratch``.
    """
    if call.reset and workspace.kind == FRESH:
        return err("reset discards the kept workspace; a fresh workspace is already empty")
    store = getattr(motet, "artifact_store", None)
    placed: List[Dict[str, Any]] = []
    input_files: List[ExecutionInputFile] = []
    if call.inputs:
        if store is None:
            return err("input_artifacts needs an artifact store; this call has none")
        try:
            input_files, placed = read_input_artifacts(store, [(i.artifact_id, str(i.path)) for i in call.inputs])
        except ValueError as exc:
            return err(str(exc))
    if call.reset:  # after the inputs are read, so a call refused for them leaves the workspace as it was
        try:
            reset(workspace)
        except (RuntimeError, WorkspaceRefused) as exc:
            return err(str(exc), meta={"workspace": workspace.kind})
    live = tool_output_sink()
    run = run_in_workspace(
        workspace, argv, cwd=cwd, input_files=[*files, *input_files, _OUTPUTS_MARKER], output_paths=call.output_paths,
        timeout_seconds=call.timeout_seconds, max_output_bytes=call.max_output_bytes,
        correlation_id=str(getattr(motet, "command_id", "") or ""), list_written=True, keep_written_under=OUTPUTS_DIR,
        on_output=live,
    )
    r = run.result
    if r.error:
        return err(r.error, meta={"workspace": workspace.kind, "backend": r.backend, "backend_ref": r.backend_ref})
    result: Dict[str, Any] = {
        "process_status": process_status(r), "returncode": int(r.exit_code), "stdout": r.stdout or "",
        "stderr": r.stderr or "", "timed_out": bool(r.timed_out), "stdout_truncated": bool(r.stdout_truncated),
        "stderr_truncated": bool(r.stderr_truncated), "workspace": workspace.kind, "working_directory": cwd,
        "backend_ref": r.backend_ref,
    }
    needed, account_note = _account_needed(workspace, r)
    result = _lead(result, r, run.accounts, needed, account_note, skill=bool(workspace.bundle_id),
                   level_notes=run.level_notes, raisable=run.raisable, schedule_id=run.schedule_id,
                   schedule_waits=run.schedule_waits)
    mark_acts_as_person(result, workspace)  # what the command printed may come from the person's service
    if call.reset:
        result["reset"] = True
    if placed:
        result["materialized_inputs"] = placed
    media: List[Dict[str, Any]] = []
    if call.output_paths or run.outputs:
        media = _keep_outputs(result, run.outputs, store, motet, call, tool_name, artifact_metadata)
    if succeeded(r):
        _name_unkept(result, r, call, workspace)
    return ok(result, media=media)


def call_limit_note(waited_s: float, *, skill: bool) -> str:
    """What the agent is told when its own call ran out of time, not the command's ``timeout_seconds``."""
    from motet.core.tools.name_hints import model_tool_name

    waited = f" It waited {round(waited_s)} s for another command in this workspace first." if waited_s >= 1 else ""
    process = model_tool_name("core.skill_process" if skill else "core.code_process")
    return (f"This tool call's time limit ended, so the workspace stopped the command before its own timeout.{waited} "
            f"For work that takes this long, start it with {process}.")


def account_needed_note() -> str:
    """What the agent is told when a failed command seems to need an account its workspace was not given."""
    from motet.core.tools.name_hints import model_tool_name

    return (
        "This command failed, and its output points at a service whose account this workspace's code has not been "
        "given (account_needed). If the command needs the user's account, call "
        f"{model_tool_name('core.lockbox_ask')} with service_id set to that name and for_code set to true; where "
        f"that tool is not in your tool list, call {model_tool_name('core.tool_call')} with tool_name "
        "\"core.lockbox_ask\" and parameters {\"service_id\": that name, \"for_code\": true}. The user is asked "
        "in the chat, and the code never holds the token. Do not ask the user for a token, and do not offer to put "
        "one in the environment."
    )


def skill_credential_unset_note() -> str:
    """What the agent is told when a skill's proxy had no credential of the person's to send."""
    from motet.core.tools.name_hints import model_tool_name

    return (
        "This skill's proxy refused these requests: the skill uses the person's own account, and the proxy has no "
        "credential to send for it now. The accounts line says why: what the person has to do, or that this run "
        "uses no account. If the person has to connect the service or allow this skill, call "
        f"{model_tool_name('core.lockbox_ask')} with service_id set to that service and for_skill set to this "
        f"result's skill_id; where that tool is not in your tool list, call {model_tool_name('core.tool_call')} "
        "with tool_name \"core.lockbox_ask\" and those parameters. The user is asked in the chat. Do not ask them "
        "for a token, and do not retry another way."
    )


def fresh_account_note() -> str:
    """What the agent is told when a failed command in a fresh workspace seems to need a person's account."""
    return (
        "This command failed, and its output points at a service that needs an account (account_needed). A fresh "
        "workspace acts as nobody: the user's accounts are used only in this conversation's own workspace. Run the "
        "command again without workspace: \"fresh\"; if this conversation's code has not been given the account, "
        "that result says how to ask. Do not ask the user for a token, and do not offer to put one in the "
        "environment."
    )


def _account_needed(workspace: Workspace, r: ExecutionResult) -> Tuple[Tuple[str, ...], str]:
    """The entries a failed command seems to have needed and was not given, and what the agent does about it.

    Only a conversation workspace can be given a person's account: there
    the agent asks the person with a card. A fresh workspace of the
    agent's own code, in a conversation, is given none, so the agent is
    sent back to the conversation's workspace. A skill's workspace and a
    call with no conversation get no note.
    """
    if succeeded(r):
        return (), ""
    fresh = workspace.kind == FRESH and bool(workspace.conversation_id) and not workspace.skill_name
    if workspace.kind != CONVERSATION and not fresh:
        return (), ""
    needed = accounts_needed(workspace.entries, f"{r.stdout or ''}\n{r.stderr or ''}", workspace.tenant_id)
    if not needed:
        return (), ""
    return needed, fresh_account_note() if fresh else account_needed_note()


def raise_level_note(entries: Sequence[str]) -> str:
    """How the agent asks the person to raise the agent's own code from read only, for ``entries``: at once, with
    the card, rather than asking the person what to do."""
    from motet.core.tools.name_hints import model_tool_name

    named = " or ".join(f'"{entry}"' for entry in entries)
    return (
        "If this change is what the user asked for, call "
        f"{model_tool_name('core.lockbox_ask')} now, before you reply, with service_id {named}, for_code true and "
        f"access \"write\"; where that tool is not in your tool list, call {model_tool_name('core.tool_call')} with "
        "tool_name \"core.lockbox_ask\" and those parameters. The chat then shows the user a card that says what "
        "read and write lets your code do as them, with one button that allows it: that card is how they decide, "
        "and only their click allows it. Do not ask the user what to do or offer other ways first; once they allow "
        "it, run the command again. If the user did not ask for this change, do not call it: tell them what you "
        "wanted to do."
    )


def schedule_unset_note(schedule_id: str, entries: Sequence[str]) -> str:
    """What the agent is told when a fire's proxy had no credential to send because the person has not allowed
    this schedule's runs to use ``entries``: the schedule is what waits, not a skill or the connection."""
    from motet.core.tools.name_hints import model_tool_name

    named = " or ".join(f'"{entry}"' for entry in entries)
    return (
        "The workspace's proxy refused these requests because this schedule's runs are not allowed to use the "
        f"person's {named} account. Nothing is wrong with their connection or with any skill's permission: do not "
        "say a permission lapsed, and do not ask them to connect the service or allow a skill again. Tell them this "
        "schedule needs their permission to use the account in its runs: they allow it on the schedule's row under "
        f"Automations, or you call {model_tool_name('core.lockbox_ask')} with service_id {named} and for_schedule "
        f"\"{schedule_id}\" (where that tool is not in your tool list, call {model_tool_name('core.tool_call')} with "
        "tool_name \"core.lockbox_ask\" and those parameters), which shows them the schedule's card. Do not ask them "
        "for a token, and do not retry another way."
    )


def access_refused_note(level_notes: Sequence[Tuple[str, str]] = (), raisable: Sequence[str] = ()) -> str:
    """What the agent is told when the proxy refused a request for an account's access level.

    ``level_notes`` is the run's ``(name, note)`` for each credential held
    at read (``workspace_entries.level_note``): who can raise the level
    and where. One sentence when they agree; each named when they differ.
    ``raisable`` are the entries the person can raise from a card the
    agent asks for (the agent's own code, in a person's turn): the note
    then tells the agent to ask for that card at once, and why, in place
    of who can raise it.
    """
    if raisable:
        # The card the agent asks for is how the person raises it: the note leads there, not to a choice.
        return " ".join([ACCESS_REFUSED_RAISE_LEAD, raise_level_note(list(dict.fromkeys(raisable))),
                         "Do not retry another way."])
    said = list(dict.fromkeys(note for _name, note in level_notes if note))
    if len(said) > 1:
        said = [f"For {name}: {note}" for name, note in level_notes if note]
    return " ".join([ACCESS_REFUSED_LEAD, *(said or [ACCESS_REFUSED_WHO]), "Do not retry another way."])


def _lead(result: Dict[str, Any], r: ExecutionResult, accounts: Sequence[str] = (),
          needed: Sequence[str] = (), account_note: str = "", *, skill: bool = False,
          level_notes: Sequence[Tuple[str, str]] = (), raisable: Sequence[str] = (),
          schedule_id: str = "", schedule_waits: Sequence[str] = ()) -> Dict[str, Any]:
    """Put why the workspace killed the command, what the network refused, whose accounts the workspace acts with,
    an account the command seems to need and a full ``/scratch`` right after the return code.

    A result is clipped from the head, so what the model must act on comes
    first.
    """
    lead: Dict[str, Any] = {}
    if r.stopped_at_call_limit:
        lead["timeout_note"] = call_limit_note(r.waited_s, skill=skill)
    if r.killed_for:
        lead.update(killed_for=r.killed_for, killed_note=r.killed_note)
    if r.network_refused:
        reasons = {row.get("reason") for row in r.network_refused}
        # A skill's refusal of a host is about its install; the agent's own code that acts as its person has none.
        unset = bool(reasons & {REFUSED_NOT_SET, REFUSED_EXPIRED})
        note = (access_refused_note(level_notes, raisable) if REFUSED_ACCESS_LEVEL in reasons
                # In a fire whose schedule waits for the person's approval, that is the cause, whoever's code ran.
                else schedule_unset_note(schedule_id, schedule_waits) if unset and schedule_id and schedule_waits
                else (skill_credential_unset_note() if skill else CREDENTIAL_UNSET_NOTE) if unset
                else PROXY_REFUSED_NOTE if accounts and not skill else NETWORK_REFUSED_NOTE)
        lead.update(network_refused=r.network_refused, network_note=note)
    if accounts:
        lead["accounts"] = list(accounts)
    if needed:
        lead["account_needed"] = list(needed)
        lead["account_note"] = account_note or account_needed_note()
    if r.credential_rejected:
        lead["credential_rejected"] = list(r.credential_rejected)
        lead["credential_note"] = CREDENTIAL_REJECTED_NOTE
    if r.scratch is not None and r.scratch.used_fraction > DISK_WARN_FRACTION:
        lead["workspace_disk"] = disk_warning(r.scratch)
    if not lead:
        return result
    head = {key: result[key] for key in ("process_status", "returncode")}
    return {**head, **lead, **result}


def disk_warning(scratch: ScratchUsage) -> Dict[str, Any]:
    """The ``workspace_disk`` block of a result whose workspace's ``/scratch`` is past ``DISK_WARN_FRACTION``."""
    percent = round(100 * scratch.used_fraction)
    return {
        "used_bytes": scratch.used_bytes, "total_bytes": scratch.total_bytes, "used_percent": percent,
        "note": (f"/scratch is {percent}% full ({size_text(scratch.used_bytes)} of {size_text(scratch.total_bytes)}): "
                 "delete files you no longer need (action status on core.code_process or core.skill_process lists the "
                 "largest folders), or the next write may fail"),
    }


def _in_outputs(path: str) -> bool:
    return path.startswith(OUTPUTS_DIR + "/")


def _name_unkept(result: Dict[str, Any], r: ExecutionResult, call: ShellCall, workspace: Workspace) -> None:
    """Name the files the run wrote that this call does not keep; last in the result, which is clipped from the head."""
    kept = set(call.output_paths)
    unkept = [path for path in r.written_files if path not in kept and not _in_outputs(path)]
    if not unkept:
        return
    result["unkept_files"] = unkept[:UNKEPT_LIMIT]
    if r.written_truncated or len(unkept) > UNKEPT_LIMIT:
        result["unkept_files_truncated"] = True
    result["unkept_note"] = UNKEPT_FRESH_NOTE if workspace.kind == FRESH else UNKEPT_NOTE


def _keep_outputs(
    result: Dict[str, Any], outputs: Optional[List[Any]], store: Any, motet: Any, call: ShellCall, tool_name: str,
    metadata: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Keep the run's outputs as the caller's artifacts; returns the reply media for the ones under the outputs folder."""
    if outputs is None:
        result["output_capture_skipped"] = "command did not succeed"
        return []
    if store is None:
        result["output_errors"] = [{"path": path, "error": "no artifact store for this call"} for path, *_ in outputs]
        return []
    source_ids = [item.artifact_id for item in call.inputs]
    saved, errors = capture_outputs(
        store, outputs, tool_name=tool_name, conversation_id=getattr(motet, "conversation_id", None),
        command_id=getattr(motet, "command_id", None),
        source_artifact_id=source_ids[0] if len(source_ids) == 1 else None,
        metadata={**(metadata or {}), **({"source_artifact_ids": source_ids} if source_ids else {})},
    )
    result["output_artifacts"] = saved
    if errors:
        result["output_errors"] = errors
    return reply_media(item for item in saved if _in_outputs(item["path"]))


def shell_observation(label: str) -> Callable[[Dict[str, Any]], str]:
    """The one-line observation a shell's result reads as: its status, return code and outputs."""
    def _fmt(res: Dict[str, Any]) -> str:
        payload = res.get("result") if isinstance(res, dict) else None
        if isinstance(payload, dict):
            unkept = f", unkept={len(payload['unkept_files'])}" if payload.get("unkept_files") else ""
            killed = f", killed_for={payload['killed_for']}" if payload.get("killed_for") else ""
            return (f"{label}(process_status={payload.get('process_status')}, rc={payload.get('returncode')}{killed}, "
                    f"outputs={len(payload.get('output_artifacts') or [])}{unkept})")
        if isinstance(res, dict) and res.get("error"):
            return f"{label}(error={res.get('error')})"
        return label
    return _fmt


__all__ = [
    "ArtifactInput", "MIN_OUTPUT_BYTES", "RESET_DESCRIPTION", "ShellCall", "parse_shell_call", "process_status",
    "run_argv", "shell_argv", "shell_observation", "skill_files_with_links", "skill_folder_files",
]
