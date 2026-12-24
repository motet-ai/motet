"""
Motet - Device tools: the tools that act on a person's device, as the broker runs them

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Each device tool is two halves. The leaf runs on the device
    (``motet-device``, the ``device_v1`` interface): a file read, a shell
    command, a clipboard paste. The platform half runs here, on the
    tenant's device broker seat, inside the real ``core.tool_execution``
    (validation, breaker, audit row, events): it turns the tool's
    parameters into the leaf's arguments and the leaf's raw result into the
    observation the model reads. ``core.device_file_read`` windows text the
    way every paged tool does; ``core.device_clipboard_read`` stores an
    image as an artifact the model sees on its next step.
    ``core.device_shell`` takes a shell command string, which the device
    runs with ``bash -c`` in its sandbox, or outside it with ``escalate``
    and a ``reason`` once the person approves. Before the leaf goes to the
    device the stub holds the command to the rules for the device the call
    chose (``motet.core.devices.shell_policy``): a denied command is
    refused with the cause, and one that needs the person (or the
    approvers too) runs only with their approval of these arguments in this
    task (``approval_for_task``), else the agent is told it needs it.

    Every tool takes an optional ``device_id``: the model names a device
    when the person has several, else the broker picks the conversation's
    last device, else the person's newest (``DeviceLinks``). A person with
    no connected device offering the tool gets a tool error at once.

    ``DEVICE_TOOL_SPECS`` holds one ``DeviceTool`` per leaf of the device
    link interface (``motet_sdk.link.device.DEVICE_LEAVES``); importing
    this module fails when the two disagree. Their names (``core.<leaf>``)
    are ``motet_sdk.link.device.DEVICE_TOOL_NAMES``.

    Every worker registers the device tools (``register``, a built-in): their
    schemas are what the model is offered, and routing sends their calls
    to the broker, so a body run anywhere else refuses. The broker seat
    registers them again with forwarding stubs
    (``register_device_tools(registry, forward=True)``). The stubs are
    ``async``: a core command body awaits on the Taskiq loop, so a call
    waiting on a laptop holds no thread.

Dependencies:
    - motet.core.devices.broker: the seat's links (``get_device_broker``)
    - motet.core.devices.shell_policy: the command rules, on the device the call chose
    - motet.core.oversight.approvals: the person's approval of a command in its task
    - motet.core.tools.windowing: the paged text window
    - motet.core.tools.observation_media: clipboard images as artifacts
    - motet_sdk.link: the leaves, the tool names and the leaf's named errors

Usage:
    register_device_tools(registry)                 # every worker (built-in)
    register_device_tools(registry, forward=True)   # the broker seat, at startup

Notes:
    - The leaf's limits are the device's (its shared folders, read and
      output caps, what the person turned on); the platform adds the
      window and the artifact.
    - Leaf errors come back as the tool's error text: refused, not found,
      failed, timed out, cancelled, busy.
"""

from __future__ import annotations

import base64
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Tuple, Type

import structlog
from pydantic import BaseModel, Field, model_validator

from motet.core.tools.presentation import TAIL_PRESENTATION
from motet.core.tools.protocol import err
from motet.core.tools.windowing import WINDOW_MAX_CHARS, char_window, paged_observation, windowed_presentation
from motet_sdk.link.device import DEVICE_LEAVES, device_tool_name

logger = structlog.get_logger(__name__)

DEFAULT_DEADLINE_SECONDS = 60.0
SHELL_LEAF = "device_shell"

_DEVICE_ID = Field(
    default=None,
    description=(
        "The device to run on, when the person has several connected; leave empty for the device this "
        "conversation used last, else the person's most recently connected one."
    ),
)


# --- parameters (what the model sends) ---


class FileReadParams(BaseModel):
    """Which file on the device to read, and which window of its text."""

    path: str = Field(..., description="File to read, inside a folder the device shares")
    offset_chars: int = Field(default=0, ge=0,
                              description="Character offset of this window; the previous window's footer names the next.")
    max_chars: Optional[int] = Field(default=None, ge=1, le=WINDOW_MAX_CHARS,
                                     description=f"Characters in this window: 1 to {WINDOW_MAX_CHARS} (default).")
    device_id: Optional[str] = _DEVICE_ID


class FileWriteParams(BaseModel):
    """What to write to a file on the device."""

    path: str = Field(..., description="File to write, in a folder the device shares (its parent must exist)")
    content: str = Field(..., description="UTF-8 text to write")
    mode: Literal["overwrite", "append", "create"] = Field(
        default="overwrite", description="'overwrite' replaces the file, 'append' adds to it, 'create' refuses an existing file")
    device_id: Optional[str] = _DEVICE_ID


class FileEditParams(BaseModel):
    """An exact text replacement in a file on the device."""

    path: str = Field(..., description="UTF-8 text file to edit, in a folder the device shares")
    old_string: str = Field(..., min_length=1, description="Exact text to find; it must occur once unless replace_all is true")
    new_string: str = Field(..., description="Replacement text")
    replace_all: bool = Field(default=False, description="Replace every occurrence of old_string")
    device_id: Optional[str] = _DEVICE_ID


class FileSearchParams(BaseModel):
    """Files to find by name under a folder on the device."""

    root: str = Field(..., description="Folder to search, inside a folder the device shares")
    pattern: str = Field(..., description="Glob relative to root: '*.py' in root only, '**/*.py' at any depth")
    max_results: Optional[int] = Field(default=None, ge=1, le=2000, description="Most paths to return (default 200)")
    device_id: Optional[str] = _DEVICE_ID


class FileGrepParams(BaseModel):
    """A regular expression to find in the text files under a folder on the device."""

    root: str = Field(..., description="Folder to search, inside a folder the device shares")
    regex: str = Field(..., description="Python regular expression matched against each line")
    glob: Optional[str] = Field(default=None, description="File name glob to search (default every file), e.g. '*.md'")
    case_sensitive: bool = Field(default=True, description="Match case exactly")
    max_results: Optional[int] = Field(default=None, ge=1, le=2000, description="Most matching lines to return (default 200)")
    device_id: Optional[str] = _DEVICE_ID


class ClipboardReadParams(BaseModel):
    """Which device's clipboard to read."""

    device_id: Optional[str] = _DEVICE_ID


class ClipboardWriteParams(BaseModel):
    """What to put on the device's clipboard: text, or bytes such as an image."""

    text: Optional[str] = Field(default=None, description="UTF-8 text (or give binary_base64)")
    binary_base64: Optional[str] = Field(default=None, description="Base64 bytes, e.g. a PNG (or give text)")
    device_id: Optional[str] = _DEVICE_ID

    @model_validator(mode="after")
    def _one_payload(self) -> "ClipboardWriteParams":
        if (self.text is None) == (self.binary_base64 is None):
            raise ValueError("give exactly one of text or binary_base64")
        return self


class DeviceShellParams(BaseModel):
    """A shell command to run on the device, in its sandbox (or outside it, once the person approves)."""

    command: str = Field(..., min_length=1,
                         description="Shell command line, run with bash -c (not a login shell): 'git status && pytest -q'")
    escalate: bool = Field(default=False,
                           description="Run outside the device's sandbox, for a command the sandbox stops (docker, "
                                       "a tool reaching the machine's own services). The person approves each run; "
                                       "give the reason. Do not use it to retry an ordinary failure.")
    reason: Optional[str] = Field(default=None, max_length=500,
                                  description="With escalate: why the command must run outside the sandbox, shown to "
                                              "the person who approves it")
    cwd: Optional[str] = Field(default=None,
                               description="Folder to run in, inside a folder the device shares (default: the first shared folder)")
    timeout_seconds: Optional[float] = Field(default=None, gt=0,
                                             description="Seconds before the command and everything it started are killed (the device caps it)")
    stdin: Optional[str] = Field(default=None, description="Text written to the command's standard input")
    device_id: Optional[str] = _DEVICE_ID


class ProcessControlParams(BaseModel):
    """List the device's processes that run from a shared folder, or stop one."""

    action: Literal["list", "terminate"] = Field(..., description="'list' processes, or 'terminate' one by pid")
    pid: Optional[int] = Field(default=None, description="The process to terminate")
    name: Optional[str] = Field(default=None, description="List only processes whose name contains this")
    device_id: Optional[str] = _DEVICE_ID


# --- leaf arguments and observations ---


def _read_args(p: FileReadParams) -> Dict[str, Any]:
    return {"path": p.path}  # the whole file up to the device's read cap; the window is cut here


def _read_shown(p: FileReadParams, r: Dict[str, Any]) -> Dict[str, Any]:
    data: bytes = r["content"]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return err(f"{r['path']} is not UTF-8 text ({r['size']} bytes)")
    window = char_window(text, offset_chars=p.offset_chars, max_chars=p.max_chars, default_max_chars=WINDOW_MAX_CHARS)
    out = {"path": r["path"], "bytes": len(data), "size": r["size"], **window,
           "text": paged_observation("device_file_read", window)}
    if not r["eof"]:
        out["note"] = f"the device reads at most {len(data)} of the file's {r['size']} bytes"
    return out


def _write_args(p: FileWriteParams) -> Dict[str, Any]:
    return {"path": p.path, "content": p.content.encode("utf-8"), "mode": p.mode}


def _write_shown(p: FileWriteParams, r: Dict[str, Any]) -> Dict[str, Any]:
    return {"path": r["path"], "bytes_written": r["written"], "mode": p.mode}


def _edit_args(p: FileEditParams) -> Dict[str, Any]:
    return {"path": p.path, "old": p.old_string, "new": p.new_string, **({"all": True} if p.replace_all else {})}


def _search_args(p: FileSearchParams) -> Dict[str, Any]:
    return {"root": p.root, "pattern": p.pattern, **({"max_results": p.max_results} if p.max_results else {})}


def _search_shown(p: FileSearchParams, r: Dict[str, Any]) -> Dict[str, Any]:
    paths = [m["path"] + ("/" if m.get("is_dir") else "") for m in r["matches"]]
    return {"root": p.root, "pattern": p.pattern, "paths": paths, "count": len(paths), "truncated": r["truncated"]}


def _grep_args(p: FileGrepParams) -> Dict[str, Any]:
    args: Dict[str, Any] = {"root": p.root, "regex": p.regex, "case_sensitive": p.case_sensitive}
    if p.glob:
        args["glob"] = p.glob
    if p.max_results:
        args["max_results"] = p.max_results
    return args


def _grep_shown(p: FileGrepParams, r: Dict[str, Any]) -> Dict[str, Any]:
    lines = [f"{m['path']}:{m['line']}: {m['text']}" for m in r["matches"]]
    return {"root": p.root, "regex": p.regex, "matches": r["matches"], "count": len(lines),
            "truncated": r["truncated"], "text": "\n".join(lines) or "no matches"}


def _clipboard_read_shown(p: ClipboardReadParams, r: Dict[str, Any]) -> Dict[str, Any]:
    if r["kind"] == "text":
        return {"kind": "text", "text": r["text"], "chars": len(r["text"])}
    if r["kind"] == "empty":
        return {"kind": "empty", "text": ""}
    from motet.core.tools.observation_media import media_part_dict, store_observation_image_bytes

    data: bytes = r["data"]
    mime = str(r.get("mime") or "application/octet-stream")
    artifact_id = store_observation_image_bytes(data, mime, source="device_clipboard_read",
                                                tool_name=device_tool_name("device_clipboard_read"),
                                                extra_metadata={"mime": mime})
    if not artifact_id:
        return err("the clipboard holds an image, and it could not be stored for you to see")
    return {"kind": "image", "mime": mime, "byte_length": len(data), "artifact_id": artifact_id,
            "media": [media_part_dict(artifact_id, mime)]}


def _clipboard_write_args(p: ClipboardWriteParams) -> Dict[str, Any]:
    if p.text is not None:
        return {"text": p.text}
    try:
        return {"data": base64.b64decode(p.binary_base64 or "", validate=True)}
    except ValueError as exc:
        raise _BadParams(f"binary_base64 is not base64: {exc}") from exc


def _shell_args(p: DeviceShellParams) -> Dict[str, Any]:
    args: Dict[str, Any] = {"command": p.command}
    for name in ("cwd", "timeout_seconds", "stdin", "reason"):
        if getattr(p, name) is not None:
            args[name] = getattr(p, name)
    if p.escalate:
        args["escalate"] = True
    return args


def _process_args(p: ProcessControlParams) -> Dict[str, Any]:
    args: Dict[str, Any] = {"action": p.action}
    if p.pid is not None:
        args["pid"] = p.pid
    if p.name:
        args["name"] = p.name
    return args


def _same(p: BaseModel, r: Dict[str, Any]) -> Dict[str, Any]:
    return dict(r)


def _no_args(p: BaseModel) -> Dict[str, Any]:
    return {}


class _BadParams(ValueError):
    """Parameters the schema took and the leaf cannot (bad base64)."""


class _NoPrincipal(LookupError):
    """The command this tool call runs in names no person, and a device belongs to one."""


# --- the table ---


class DeviceTool:
    """One device tool: its schema and text for the model, its leaf, and the two translations."""

    def __init__(self, leaf: str, params: Type[BaseModel], description: str,
                 args: Callable[[Any], Dict[str, Any]], shown: Callable[[Any, Dict[str, Any]], Dict[str, Any]],
                 *, category: str, activity: str, presentation: Optional[Dict[str, Any]] = None,
                 deadline: float = DEFAULT_DEADLINE_SECONDS) -> None:
        self.leaf = leaf
        self.name = device_tool_name(leaf)
        self.params = params
        self.description = description
        self.args = args
        self.shown = shown
        self.category = category
        # ``activity`` is the tool's row in a client's activity rail.
        self.presentation = {**(presentation or {}), "activity": activity}
        self.deadline = deadline


DEVICE_TOOL_SPECS: Tuple[DeviceTool, ...] = (
    DeviceTool("device_file_read", FileReadParams, (
        "Read a text file on the person's device, one window at a time. Use when you need a file's contents; "
        "to find a string first, use core.device_file_grep. Only folders the person shares are readable. Returns a "
        f"window of up to {WINDOW_MAX_CHARS} characters; page longer files with offset_chars as the footer says."
    ), _read_args, _read_shown, category="filesystem", activity="Reading a file on your device",
       presentation=windowed_presentation()),
    DeviceTool("device_file_write", FileWriteParams, (
        "Write a text file on the person's device, in a folder they share. Use to create or replace a file, or "
        "append to it; to change part of a file, use core.device_file_edit instead. Returns the path and the bytes "
        "written."
    ), _write_args, _write_shown, category="filesystem", activity="Writing a file on your device"),
    DeviceTool("device_file_edit", FileEditParams, (
        "Replace exact text in a file on the person's device. Use for a targeted change; old_string must occur "
        "once unless replace_all is true. To write a whole file, use core.device_file_write instead. Returns the "
        "replacements made."
    ), _edit_args, _same, category="filesystem", activity="Editing a file on your device"),
    DeviceTool("device_file_search", FileSearchParams, (
        "Find files by name under a folder on the person's device. Use to locate files; to search inside "
        "files, use core.device_file_grep instead. Returns the matching paths (folders end in '/')."
    ), _search_args, _search_shown, category="filesystem", activity="Finding files on your device"),
    DeviceTool("device_file_grep", FileGrepParams, (
        "Search the text files under a folder on the person's device for a regular expression. Use to find "
        "where something is written; to find files by name, use core.device_file_search instead. Returns each "
        "matching line with its path and line number."
    ), _grep_args, _grep_shown, category="filesystem", activity="Searching inside files on your device"),
    DeviceTool("device_clipboard_read", ClipboardReadParams, (
        "Read the person's clipboard on their device. Use when they refer to something they copied; do not read it "
        "unprompted. Returns the text, or an image you see on your next step."
    ), _no_args, _clipboard_read_shown, category="clipboard", activity="Reading your clipboard",
       presentation={"observation_media": "image"}),
    DeviceTool("device_clipboard_write", ClipboardWriteParams, (
        "Put text or bytes (such as an image) on the person's clipboard on their device. Use when they ask you "
        "to copy something for them, not to pass data between tools; it replaces what the clipboard held. Returns "
        "whether it was written."
    ), _clipboard_write_args, _same, category="clipboard", activity="Copying to your clipboard"),
    DeviceTool("device_shell", DeviceShellParams, (
        "Run a shell command on the person's own machine, in a folder they share, inside the device's sandbox: "
        "it writes only to the shared folders and reaches only the hosts the person allows. Use for git, a build "
        "or a test runner on their machine. Some commands ask the person first, and the turn waits for them. A "
        "command the sandbox stops (docker) runs outside it only with escalate and a reason, which the person "
        "approves each time. A program left running in the background must redirect its output "
        "(`npm start > log 2>&1 &`), or it is stopped when the command ends; to stop one, use "
        "core.device_process_control. Returns the exit code and the end of its output."
    ), _shell_args, _same, category="process", activity="Running a command on your device",
       presentation=TAIL_PRESENTATION, deadline=600.0),
    DeviceTool("device_process_control", ProcessControlParams, (
        "List the processes on the person's device that run from a folder they share, or terminate one. Use to "
        "find or stop a program started there; to run one, use core.device_shell instead. Returns the processes, "
        "or whether it terminated."
    ), _process_args, _same, category="process", activity="Managing programs on your device"),
)


if sorted(tool.leaf for tool in DEVICE_TOOL_SPECS) != sorted(DEVICE_LEAVES):
    raise RuntimeError(f"the device tools {sorted(tool.leaf for tool in DEVICE_TOOL_SPECS)} are not the device link "
                       f"interface's leaves {sorted(DEVICE_LEAVES)}")



def _caller() -> Any:
    """The context of the command this tool call runs in, which names the person."""
    from motet.core.commands.decorator import get_motet_context

    motet = get_motet_context()
    if not str(getattr(motet, "principal_id", "") or ""):
        raise _NoPrincipal("a device tool runs for a person: this call carries no principal")
    return motet


class _CommandCheck:
    """The broker's check of a command on the device the call chose: refused when the rules deny it, or when it
    needs the person and this task has no approval of theirs for it on that device (``approval_id``: the one found).

    It copies what it needs from the command's context, since it runs on the broker's loop.
    """

    def __init__(self, params: Dict[str, Any], motet: Any) -> None:
        from motet.core.oversight.oversight_agent import oversight_agent_id

        self.params = params
        self.tenant_id = str(getattr(motet, "tenant_id", "") or "")
        self.task_id = getattr(motet, "task_id", None)
        self.project_id = getattr(motet, "project_id", None)
        self.agent_id = oversight_agent_id(motet)
        self.approval_id: Optional[str] = None

    async def __call__(self, device: Any) -> None:
        import asyncio

        self.approval_id = await asyncio.to_thread(self._hold, device)

    def _hold(self, device: Any) -> Optional[str]:
        from motet.core.devices.links import CallRefused
        from motet.core.devices.shell_policy import DeviceShell, for_device, needs_approval
        from motet.core.oversight.approvals import approval_for_task
        from motet.core.oversight.tool_policy import COMMAND_TOOL, tenant_rules

        decision = for_device(self.params, tenant_id=self.tenant_id, project_id=self.project_id,
                              agent_id=self.agent_id, tool_rules=tenant_rules(self.tenant_id),
                              device=DeviceShell.from_described(device.device_id, device.shell))
        if decision.refusal:
            logger.info("device_shell_refused", tenant_id=self.tenant_id, device_id=device.device_id)
            raise CallRefused(decision.refusal)
        if not decision.person:
            return None
        approval_id = approval_for_task(self.tenant_id, self.task_id, COMMAND_TOOL, self.params,
                                        device_id=device.device_id)
        if approval_id is None:
            logger.info("device_shell_needs_approval", tenant_id=self.tenant_id, device_id=device.device_id)
            raise CallRefused(needs_approval(decision))
        return approval_id


def forwarding_stub(tool: DeviceTool) -> Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]:
    """The tool's function on the broker seat: the leaf on the person's device, then the observation."""
    from motet.core.audit.events import note_approval
    from motet.core.devices.broker import get_device_broker
    from motet.core.devices.links import CallRefused, DeviceRefused, DeviceUnavailable
    from motet_sdk.link.peer import LinkError

    async def run(params: Dict[str, Any]) -> Dict[str, Any]:
        checked = tool.params.model_validate(params)
        try:
            motet = _caller()
            args = tool.args(checked)
        except (_NoPrincipal, _BadParams) as exc:
            return err(str(exc))
        check = _CommandCheck(params, motet) if tool.leaf == SHELL_LEAF else None
        timeout = getattr(checked, "timeout_seconds", None)
        deadline = max(tool.deadline, float(timeout) + 5.0) if timeout else tool.deadline
        try:
            raw = await get_device_broker().call(
                principal_id=str(motet.principal_id), tool=tool.leaf, args=args, deadline=deadline,
                device_id=getattr(checked, "device_id", None), conversation_id=getattr(motet, "conversation_id", None),
                check=check)
        except CallRefused as exc:
            return err(str(exc))
        except DeviceRefused as exc:
            return err(f"{exc}. Ask the person to update motet-device on that device.")
        except DeviceUnavailable as exc:
            return err(f"{exc}. Ask the person to start their device (motet device start) or to share what this needs.")
        except LinkError as exc:
            return err(f"{exc.name.rsplit('.', 1)[-1]}: {exc}")
        if check is not None and check.approval_id:
            note_approval(check.approval_id)
        return tool.shown(checked, raw)

    run.__name__ = tool.leaf
    return run


def _runs_on_the_broker(tool: DeviceTool) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    """The tool's function on every worker but the broker: routing sends its calls to the broker, so this refuses."""

    def run(params: Dict[str, Any]) -> Dict[str, Any]:
        logger.error("device_tool_ran_off_the_broker", tool=tool.name)
        return err(f"{tool.name} runs on the organization's device broker seat, which reaches the person's device; "
                   "this worker does not")

    run.__name__ = f"{tool.leaf}_elsewhere"
    return run


def register_device_tools(registry: Any, *, forward: bool = False) -> List[str]:
    """Register the device tools: schemas on every worker, forwarding stubs (``forward``) on the broker seat."""
    for tool in DEVICE_TOOL_SPECS:
        registry.register(
            name=tool.name, description=tool.description, tool_schema=tool.params,
            func=forwarding_stub(tool) if forward else _runs_on_the_broker(tool),
            triggers=[], priority=5, category=tool.category, presentation=tool.presentation,
            default_timeout_seconds=tool.deadline + 10.0,
        )
    return [tool.name for tool in DEVICE_TOOL_SPECS]


def register(registry: Any) -> None:
    """Built-in registration: every worker knows the device tools' schemas (its calls run on the broker)."""
    register_device_tools(registry)


__all__ = ["DEVICE_TOOL_SPECS", "DeviceTool", "forwarding_stub", "register", "register_device_tools"]
