"""
Motet - Workspace process tools: managed processes beside each shell

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    Two tools, one implementation, split by place the way the shells are:

    * ``core.code_process`` manages processes in this conversation's
      workspace, the one ``core.code_shell`` runs in; a relative ``cwd``
      starts at ``/scratch``.
    * ``core.skill_process`` manages processes in an activated skill's
      workspace, the one ``core.skill_shell`` runs in. It needs a
      ``skill_id`` from the turn's skill list; a relative ``cwd`` starts at
      the skill's folder ``/scratch/skills/<name>``, and a ``start`` places
      the skill's files there first, as ``core.skill_shell`` does.

    A managed process is the one kind of process that outlives a call: a
    dev server, a test watcher, a skill's model server, a REPL. One tool
    per place, with ``action``:

    * ``start``: run ``command`` (``bash -c``) under ``name``, waiting for
      ``ready_port`` or ``ready_text`` when given, never for the process;
    * ``list``: every process with its state, pid, exit code and usage;
    * ``read``: its output (stdout and stderr), from ``offset`` or what came
      since the last read, waiting up to ``wait_seconds`` for some, or
      with ``until_exit`` for the process to end;
    * ``write``: text to a process started with ``stdin``; ``close`` ends
      its input;
    * ``stop``: SIGTERM, then SIGKILL after ``grace_seconds``;
    * ``status``: the workspace at a glance: ``/scratch`` used of its size,
      its largest folders and files (two levels down), its managed
      processes and its previews;
    * ``offer_keep_running``: show the person a card asking whether to keep
      this workspace running while they are away (``keep_running_offer``);
      only their click keeps it running.

Dependencies:
    - motet.core.execution.workspace_exec: ``run_process``, the kept
      workspace's ``process`` request over the seat link
    - motet.core.tools.builtin.workspace_files: the kept workspace a call
      derives (``code_target``, ``skill_target``), shared with the file tools
    - motet.core.skills.turn_skills: the turn's skill list, which the skill
      tool is held to
    - motet.core.tools.builtin.keep_running_offer: ``offer_keep_running``'s card

Usage:
    run({"action": "start", "name": "web", "command": "npm run dev", "cwd": "app", "ready_port": 5173})
    run({"action": "read", "name": "web", "wait_seconds": 5})
    run({"action": "start", "name": "py", "command": "python3 -i", "stdin": True})
    run({"action": "write", "name": "py", "text": "print(6 * 7)\\n"})
    run({"action": "stop", "name": "web"})
    run({"action": "status"})                     # disk, largest folders, processes, previews
    run({"action": "start", "name": "model", "command": "uv run serve.py", "skill_id": "acme.ocr",
         "ready_text": "listening"})                                              # core.skill_process
    run({"action": "offer_keep_running"})         # the person sees a card: keep this workspace running?

Notes:
    - The workspace key is always derived from the call (its conversation,
      and the skill for the skill tool); a call with no conversation is
      refused with the cause: a fresh workspace ends with its call.
    - A managed process lives until it is stopped, the workspace is reset
      or discarded, or the tenant's idle release releases the workspace. A
      running process holds nothing awake. A ``start`` answers
      ``pause_note`` so the agent can tell the person: the process pauses
      when the organization goes quiet (the platform's idle TTL by default),
      a sign-in it uses as the person is renewed only while the workspace is
      awake, the person can keep the workspace running (the agent may offer
      the card with ``offer_keep_running`` when the work should go on while
      they are away), and unattended work on a timetable belongs in a
      schedule.
    - A read's ``text`` leads with the process's state, so the model sees
      it beside the output.
    - ``motet_sdk.permissions.TOOL_AREAS`` lists no area for them: they
      reach the workspace only.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Literal, Optional, Type

from pydantic import BaseModel, Field

from motet.core.commands.context import get_motet_context_optional
from motet.core.execution.output_artifacts import normalize_scratch_path
from motet.core.execution.workspace_exec import WorkspaceRefused, mark_acts_as_person, run_process
from motet.core.execution.workspace_seat_client import WorkspaceProcessError
from motet.core.seat.workspace_server import size_text
from motet.core.skills.turn_skills import SKILL_PROCESS_TOOL, SKILL_SHELL_TOOL, SkillRefused
from motet.core.tools.protocol import err, ok
from motet_sdk.process.managed import END_WAIT_MAX_S, READ_WAIT_MAX_S

from ..registry import ToolRegistry
from .code_shell import CODE_SHELL_TOOL
from .shell_common import shell_argv
from .workspace_files import Target, code_target, skill_target

CODE_PROCESS_TOOL = "core.code_process"
ACTIONS = ("start", "list", "read", "write", "stop", "status", "offer_keep_running")
#: The actions that name no process.
_UNNAMED = ("list", "status", "offer_keep_running")


# --- parameters ---


class _Process(BaseModel):
    action: Literal["start", "list", "read", "write", "stop", "status", "offer_keep_running"] = Field(..., description=(
        "start: run command as a managed process under name. list: every managed process and its state. read: a "
        "process's output. write: send text to a process started with stdin. stop: end a process. status: the "
        "workspace's disk use, its largest folders and files, its managed processes and its previews. "
        "offer_keep_running: show the user a card asking whether to keep this workspace running while they are "
        "away (it does not keep it running; their click does)."))
    name: Optional[str] = Field(default=None, description=(
        "The process's name, chosen at start (1 to 32 letters, digits, '_', '.' or '-', e.g. 'web'); every action "
        "but list and status names it."))
    command: Optional[str] = Field(default=None, description=(
        "start: the shell command to keep running, run with bash -c from cwd (e.g. 'npm run dev'). Do not end it "
        "with '&'."))
    cwd: Optional[str] = Field(default=None, description="start: working directory, relative to the base or absolute "
                                                         "under /scratch; the base when omitted.")
    stdin: bool = Field(default=False, description=(
        "start: give the process an input pipe that write sends to (a REPL: 'python3 -i'). It is a pipe, not a "
        "terminal. Without it the process's input is empty."))
    ready_port: Optional[int] = Field(default=None, ge=1, le=65535, description=(
        "start: answer once this port accepts a connection on localhost (a server's port)."))
    ready_text: Optional[str] = Field(default=None, description=(
        "start: answer once this text appears in the process's output (e.g. 'Listening on')."))
    ready_timeout_seconds: Optional[float] = Field(default=None, ge=0, le=120, description=(
        "start: how long to wait for ready_port or ready_text (default 30, at most 120); the process keeps running "
        "after it."))
    restart: Optional[Literal["on_wake", "no"]] = Field(default=None, description=(
        "start: on_wake starts the process again, with empty input, when the workspace comes back without it (after "
        "it was released and its memory was not kept); no (the default) lets it end then."))
    offset: Optional[int] = Field(default=None, ge=0, description=(
        "read: output position to read from, a next_offset an earlier read or write returned. Omit to get what came "
        "since your last read (the newest 32 KiB when more came)."))
    wait_seconds: Optional[float] = Field(default=None, ge=0, le=END_WAIT_MAX_S, description=(
        "read: wait up to this long (at most 30) for new output, answering as soon as some arrives or the process "
        "ends. After a write, read with a few seconds to get its answer. With until_exit it is how long to wait for "
        "the process to end (at most 240, and 240 when omitted)."))
    until_exit: bool = Field(default=False, description=(
        "read: wait for the process to end instead of answering at the first new output: the way to wait for a "
        "command that ends by itself. Answers when it has ended or wait_seconds have passed, with its state and its "
        "newest output; read again while the state is running."))
    text: Optional[str] = Field(default=None, description=(
        "write: text to send to the process's input (at most 64 KiB); include the newline a line needs. Input is not "
        "echoed into the output."))
    close: bool = Field(default=False, description="write: end the process's input after text (it reads end of file).")
    grace_seconds: Optional[float] = Field(default=None, ge=0, le=30, description=(
        "stop: seconds between SIGTERM and SIGKILL (default 5, at most 30)."))


class CodeProcessParams(_Process):
    """One action on a managed process in this conversation's workspace."""


class SkillProcessParams(_Process):
    """One action on a managed process in an activated skill's workspace."""

    skill_id: str = Field(..., description="Id of the activated skill whose workspace runs the process, e.g. 'acme.ocr'.")


# --- places ---


@dataclass(frozen=True)
class ProcessPlace:
    """One process tool: its name, its shell, the workspace in words, and how a call finds its workspace."""

    tool: str
    shell: str
    where: str
    base: str
    target: Callable[[Any, Dict[str, Any]], Target]
    params: Type[_Process]
    activity: str


CODE = ProcessPlace(CODE_PROCESS_TOOL, CODE_SHELL_TOOL, "this conversation's workspace", "/scratch",
                    code_target, CodeProcessParams, "Managing a process in the workspace")
SKILL_PLACE = ProcessPlace(SKILL_PROCESS_TOOL, SKILL_SHELL_TOOL, "an activated skill's workspace",
                           "the skill's folder, /scratch/skills/<name>",
                           lambda motet, params: skill_target(motet, params, refresh=params.get("action") == "start"),
                           SkillProcessParams, "Managing a skill process")


# --- the one implementation ---


def _header(target: Target, p: _Process) -> Dict[str, Any]:
    """The seat's ``process`` request for one validated call; ``ValueError`` with the cause for a call missing a field."""
    if p.action not in _UNNAMED and not p.name:
        raise ValueError(f"{p.action} names the process: pass name")
    header: Dict[str, Any] = {"action": p.action, "name": p.name}
    if p.action == "start":
        command = p.command or ""
        if not command.strip():
            raise ValueError("start runs a command: pass command")
        if p.ready_port is not None and p.ready_text:
            raise ValueError("pass ready_port or ready_text, not both")
        header.update(argv=shell_argv(command), stdin=p.stdin,
                      cwd=normalize_scratch_path(p.cwd, field_name="cwd", base=target.base) if p.cwd else target.base)
        for key, value in (("ready_port", p.ready_port), ("ready_text", p.ready_text),
                           ("ready_timeout", p.ready_timeout_seconds), ("restart", p.restart)):
            if value is not None:
                header[key] = value
    elif p.action == "read":
        wait = p.wait_seconds if p.wait_seconds is not None else (END_WAIT_MAX_S if p.until_exit else 0.0)
        if wait > READ_WAIT_MAX_S and not p.until_exit:
            raise ValueError(f"wait_seconds is at most {READ_WAIT_MAX_S:g} for new output; pass until_exit: true to "
                             f"wait up to {END_WAIT_MAX_S:g} for the process to end")
        header.update(offset=p.offset, wait_seconds=wait)
        if p.until_exit:
            header["until_exit"] = True
    elif p.action == "write":
        if p.text is None and not p.close:
            raise ValueError("write sends text, or closes the input with close: true")
        header.update(text=p.text or "", close=p.close)
    elif p.action == "stop" and p.grace_seconds is not None:
        header["grace_seconds"] = p.grace_seconds
    return header


def _stamp(seconds: Any) -> Optional[str]:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(seconds))) if seconds else None


def _record(row: Dict[str, Any]) -> Dict[str, Any]:
    """A process as the model reads it: its command as written, times as UTC, the log's path."""
    argv = list(row.get("argv") or [])
    command = argv[-1] if argv and argv == shell_argv(argv[-1]) else " ".join(argv)
    out = {"name": row.get("name"), "state": row.get("state"), "command": command, "cwd": row.get("cwd"),
           "pid": row.get("pid"), "exit_code": row.get("exit_code"), "started_at": _stamp(row.get("started_at")),
           "ended_at": _stamp(row.get("ended_at")), "cpu_seconds": row.get("cpu_seconds"),
           "rss_bytes": row.get("rss_bytes"), "output_bytes": row.get("output_bytes"), "stdin": row.get("stdin"),
           "input_open": row.get("input_open"), "restart": row.get("restart"), "restarts": row.get("restarts"),
           "log": f"/scratch/{row.get('log')}" if row.get("log") else None}
    return {k: v for k, v in out.items() if v is not None}


def _state_line(record: Dict[str, Any]) -> str:
    """One line naming the process's state, for the head of a read."""
    state = str(record.get("state") or "")
    detail = f"pid {record['pid']}" if state == "running" and record.get("pid") else (
        f"exit code {record['exit_code']}" if record.get("exit_code") is not None else "")
    return f"[{record.get('name')}: {state}{', ' + detail if detail else ''}]"


def _status(answer: Dict[str, Any]) -> Dict[str, Any]:
    """The workspace at a glance: disk use against its size, the largest paths, the processes and the previews."""
    result: Dict[str, Any] = {}
    scratch = answer.get("scratch")
    if isinstance(scratch, dict) and scratch.get("total_bytes"):
        used, total = int(scratch.get("used_bytes") or 0), int(scratch["total_bytes"])
        result["disk"] = {"used_bytes": used, "total_bytes": total, "used_percent": round(100 * used / total),
                          "text": f"{size_text(used)} of {size_text(total)} used"}
    result["largest"] = [{**row, "size": size_text(int(row.get("bytes") or 0))} for row in answer.get("largest") or []]
    if answer.get("largest_complete") is False:
        result["largest_note"] = "the workspace has too many files to walk them all; these sizes are a lower bound"
    result["processes"] = [_record(row) for row in answer.get("processes") or []]
    result["previews"] = list(answer.get("previews") or [])
    return result


def pause_note() -> str:
    """What a started process can count on while nobody uses the chat: when it pauses, and its accounts after that."""
    from motet.core.tenancy.tenant_domains import platform_idle_ttl_seconds

    ttl = platform_idle_ttl_seconds()
    when = (f"about {max(1, round(ttl / 60))} minutes after the last command anywhere in this organization (by "
            "default; an organization can set its own)" if ttl else "when this organization goes quiet")
    from motet.core.tools.name_hints import model_tool_name

    return (
        f"The process keeps running while this organization is active. It pauses, frozen where it is, {when}, and "
        "resumes when this workspace is used again. A sign-in it uses as the person (Google's lasts an hour) is "
        "renewed only while the workspace is awake; after a pause it works again from the next command in this "
        "chat. The person can keep this workspace running while they are away (Keep running, in the chat's "
        "Workspace view). When the work should go on while they are away, call this tool with action "
        "offer_keep_running: it shows them a card to keep the workspace running for a time they choose. You cannot "
        "keep it running yourself. For unattended work that should run on its own on a timetable, offer a schedule "
        f"({model_tool_name('core.schedule_command')}) instead."
    )


def files_note(place: ProcessPlace) -> str:
    """What the agent is told when a read finds its process ended: a process's files are not kept by themselves."""
    from motet.core.tools.name_hints import model_tool_name

    return (f"Files this process wrote are not kept or sent to the person. To keep or send one, call "
            f"{model_tool_name(place.shell)} with output_paths naming it.")


def _result(place: ProcessPlace, action: str, answer: Dict[str, Any]) -> Dict[str, Any]:
    if action == "list":
        return {"processes": [_record(row) for row in answer.get("processes") or []]}
    if action == "status":
        return _status(answer)
    record = _record(answer.get("process") or {})
    result: Dict[str, Any] = {"process": record}
    if action == "start":
        result.update(ready=answer.get("ready"), ready_note=answer.get("ready_note"), pause_note=pause_note())
    if action == "write":
        result.update(bytes_written=answer.get("bytes_written"), next_offset=answer.get("offset"))
    output = answer.get("output")
    if isinstance(output, dict):
        result["output"] = output.get("text") or ""
        result.update(offset=output.get("offset"), next_offset=output.get("next_offset"),
                      skipped=output.get("skipped"))
    if action == "read":
        lines = [_state_line(record)]
        if result.get("skipped"):
            lines.append(f"[{result['skipped']} bytes before this were skipped]")
        lines.append(str(result.get("output") or "").rstrip("\n") or "[no new output]")
        lines.append(f"[{place.tool}: next_offset={result.get('next_offset')}]")
        if record.get("exit_code") is not None:
            result["files_note"] = files_note(place)
            lines.append(f"[{result['files_note']}]")
        result["text"] = "\n".join(lines)
    return result


def run_process_tool(place: ProcessPlace, params: Dict[str, Any]) -> Dict[str, Any]:
    """One process call: the kept workspace derived from the call, the action over the seat link."""
    motet = get_motet_context_optional()
    if not getattr(motet, "conversation_id", None):
        return err(f"{place.tool} works in {place.where}, and this call has no conversation; managed processes run "
                   "in a kept workspace")
    try:
        p = place.params(**params)
        target = place.target(motet, params)
        if p.action == "offer_keep_running":
            from .keep_running_offer import offer

            return ok(offer(target.workspace))
        answer = run_process(target.workspace, _header(target, p), target.files if p.action == "start" else ())
    except SkillRefused as refused:
        return err(f"Skill not available: {refused}")
    except (WorkspaceRefused, WorkspaceProcessError, ValueError) as exc:
        return err(str(exc))
    result = _result(place, p.action, answer)
    if result.get("output"):
        mark_acts_as_person(result, target.workspace)  # what a program printed may come from the person's service
    return ok(result)


# --- registration ---


def _description(place: ProcessPlace) -> str:
    skill_note = (" Pass the skill_id of the activated skill; a relative cwd starts at its folder, and start places "
                  "the skill's files there first." if place is SKILL_PLACE else " A relative cwd starts at /scratch.")
    return (
        f"Start and manage a long-running process in {place.where}: a dev server, a test watcher, a server a skill "
        "keeps loaded, or a REPL. Use it for anything that must keep running after one call: a process a "
        f"{place.shell} call leaves running ends with that call, so '&' there does not work. Reach a server it "
        f"starts from {place.shell} on localhost. Do not use it for a command that ends by itself within 5 "
        f"minutes: run that with {place.shell}, and start a longer one here. The one exception is while other agents "
        "work in the same workspace (your task says so, or a sub-agent you started has not finished): then start "
        f"any command that may take over 30 seconds here, since theirs wait for a {place.shell} command and not for a "
        f"process; a timing run stays in {place.shell}, since beside other commands its numbers are off. Wait for such "
        "a command with read and until_exit set to true, again while its state is running, and check exit_code. Its "
        f"files are not kept or sent to the user by themselves: when it has ended, call {place.shell} with "
        "output_paths naming them (one under /scratch/outputs goes to the user). One action "
        "per call: start (command under a name; ready_port or ready_text waits until it is ready), list, read (its "
        "output since your last read, or from offset; wait_seconds waits for new output, or with until_exit for "
        "the process to end), write (text to a process started with stdin: true; close ends its input), stop, status (the "
        "workspace's disk use, largest folders and files, processes and previews: use it when the disk fills). At "
        "most 8 run at once. A process ends when it is stopped or the workspace is reset. It does not keep the "
        "workspace awake: when the organization goes quiet the workspace pauses with the process, which resumes "
        "where it was if the workspace's memory was kept, else it ends unless it was started with restart: "
        "on_wake. Only the user can keep the workspace running while they are away: when a started job should go "
        "on without them, call offer_keep_running, which shows them a card in the chat with how long (1 hour, 4 "
        "hours, 8 hours or until it finishes, within their organization's limit); never offer it for a job that "
        "finishes in minutes. For unattended work on a timetable, use a schedule (core.schedule_command) instead."
        f"{skill_note} Returns the process (name, state, pid, exit_code, started_at, log), start's ready, "
        "ready_note and pause_note (when it pauses and what that means for the person's accounts: pass it on when "
        "the work should go on while they are away), and read's output with next_offset (and, once the process has ended, files_note); list returns every "
        "process; status returns disk, largest, processes and previews; offer_keep_running returns offered (true "
        "when the user sees the card) and text, which says why there is no card when there is none (the "
        "organization does not allow it, it is kept running already, or no program runs)."
    )


def _tool_func(place: ProcessPlace) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    def run(params: Dict[str, Any]) -> Dict[str, Any]:
        return run_process_tool(place, params)

    run.__name__ = place.tool.split(".", 1)[1]
    return run


def register(registry: ToolRegistry) -> None:
    for place in (CODE, SKILL_PLACE):
        registry.register(
            name=place.tool,
            description=_description(place),
            func=_tool_func(place),
            tool_schema=place.params,
            category="shell",
            keywords=["process", "server", "background", "repl", "workspace", place.tool.split(".")[1].split("_")[0]],
            presentation={"activity": place.activity},
        )


__all__ = ["ACTIONS", "CODE", "CODE_PROCESS_TOOL", "SKILL_PLACE", "ProcessPlace", "register", "run_process_tool"]
