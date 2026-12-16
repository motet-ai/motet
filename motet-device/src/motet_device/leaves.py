"""
Motet - Device tool leaves: what a device does for each call it is handed

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    The leaf of each device tool: read, write, edit, search and grep files
    in the shared folders, read and write the clipboard, run a shell
    command, list and stop processes. A leaf takes the arguments of
    ``args.<tool>`` in the device_v1 interface and returns
    ``result.<tool>``: raw output only. The tenant's broker validates the
    tool's own parameters, presents the result to the model (windows,
    artifacts) and writes the audit row; the device checks only its own
    allowlists (``DeviceConfig``).

    The runtime runs natively on the person's machine, so the clipboard,
    commands and processes are reached directly, never through a bridge.

Dependencies:
    - motet_device.config: the allowlists and the path check
    - motet_device.sandbox: the OS sandbox each command runs in
    - motet_sdk.process.runner: ``run_call``, which runs a command in its
      own process group and is never held open by what it leaves behind
    - pyclip (clipboard) and psutil (processes): this package's dependencies,
      imported when used

Usage:
    from motet_device.leaves import run_leaf

    result = await run_leaf("device_file_read", {"path": "/Users/alice/notes.md"}, config)

Notes:
    - Errors: ``Refused`` (an allowlist), ``FileNotFoundError`` (no such
      path), ``LeafFailed`` (the work failed); the runtime maps them to the
      interface's named errors.
    - ``device_shell`` runs ``command`` with ``bash -c`` (``zsh -c`` where
      bash is missing), not a login shell, inside the device's sandbox
      (``motet_device.sandbox``), through ``run_call``: a new session, the
      whole process group killed on timeout or cancel, or once the shell
      has exited and a background child still holds its output, and the
      last ``exec_output_max_bytes`` of each stream kept. The command's
      environment is ``DeviceConfig.exec_environment`` plus ``TMPDIR``, the
      call's temp folder. A sandbox that is missing or does not start
      refuses the call (``Refused``).
    - Before a command runs, the device holds it to its own deny list
      (``exec_deny``, with ``motet_sdk.shell_rules``, the platform's
      matcher): a subcommand that matches is refused whatever the platform
      sent. ``escalate`` runs the command outside the sandbox (the person
      approved it on the platform), only while ``exec_escalation`` is on;
      the deny list still applies.
    - ``device_process_control`` ``terminate`` on a process of a group a
      command started (or, under ``bwrap``, a process inside it) signals
      that whole group; it remembers a group only while something in it
      still runs.
    - ``device_clipboard_read`` returns an image (PNG, JPEG, GIF, WebP by
      its first bytes, ``sniff_image_mime``) as bytes with its MIME type,
      else UTF-8 text.
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import shutil
import signal
from dataclasses import replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from motet_device import sandbox
from motet_device.config import DeviceConfig, Refused
from motet_sdk.shell_rules import ShellRulesUnavailable, evaluate
from motet_sdk.process.runner import run_call

SEARCH_MAX_RESULTS = 2000
GREP_MAX_FILE_BYTES = 5 * 1024 * 1024
GREP_LINE_MAX_CHARS = 500


class LeafFailed(Exception):
    """The leaf ran and failed: an OS error, a regex that does not compile, an edit that matched nothing."""


Leaf = Callable[[Dict[str, Any], DeviceConfig, Optional[float]], Awaitable[Dict[str, Any]]]


# --- files ---


def _read(args: Dict[str, Any], config: DeviceConfig) -> Dict[str, Any]:
    path = config.resolve_in_folders(args["path"])
    if not path.is_file():
        raise FileNotFoundError(f"{args['path']!r} is not a file")
    size = path.stat().st_size
    offset = max(0, int(args.get("offset") or 0))
    length = min(int(args.get("length") or config.read_max_bytes), config.read_max_bytes)
    with path.open("rb") as handle:
        handle.seek(offset)
        content = handle.read(length)
    return {"path": str(path), "content": content, "size": size, "offset": offset, "eof": offset + len(content) >= size}


def _write(args: Dict[str, Any], config: DeviceConfig) -> Dict[str, Any]:
    target = Path(args["path"]).expanduser()
    # The parent must be shared; the file itself may not exist yet.
    parent = config.resolve_in_folders(str(target.parent))
    path = parent / target.name
    mode = args.get("mode") or "overwrite"
    if path.exists() and not path.is_file():
        raise LeafFailed(f"{args['path']!r} exists and is not a file")
    if mode == "create" and path.exists():
        raise LeafFailed(f"{args['path']!r} already exists")
    content = bytes(args["content"])
    with path.open("ab" if mode == "append" else "wb") as handle:
        handle.write(content)
    return {"path": str(path), "written": len(content)}


def _edit(args: Dict[str, Any], config: DeviceConfig) -> Dict[str, Any]:
    path = config.resolve_in_folders(args["path"])
    if not path.is_file():
        raise FileNotFoundError(f"{args['path']!r} is not a file")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise LeafFailed(f"{args['path']!r} is not UTF-8 text") from exc
    found = text.count(args["old"])
    if args.get("all"):
        if found == 0:
            raise LeafFailed(f"the text to replace does not occur in {args['path']!r}")
        path.write_text(text.replace(args["old"], args["new"]), encoding="utf-8")
        return {"path": str(path), "replacements": found}
    expected = int(args.get("count") or 1)
    if found != expected:
        raise LeafFailed(f"the text to replace occurs {found} time(s) in {args['path']!r}, not {expected}")
    path.write_text(text.replace(args["old"], args["new"]), encoding="utf-8")
    return {"path": str(path), "replacements": found}


def _search(args: Dict[str, Any], config: DeviceConfig) -> Dict[str, Any]:
    root = config.resolve_in_folders(args["root"])
    if not root.is_dir():
        raise FileNotFoundError(f"{args['root']!r} is not a folder")
    limit = min(int(args.get("max_results") or 200), SEARCH_MAX_RESULTS)
    matches: List[Dict[str, Any]] = []
    truncated = False
    for found in root.glob(args["pattern"]):
        real = os.path.realpath(str(found))
        if not config.in_folders(real):
            continue  # a symlink out of the shared folders
        if len(matches) >= limit:
            truncated = True
            break
        is_dir = found.is_dir()
        entry: Dict[str, Any] = {"path": str(found), "is_dir": is_dir}
        if not is_dir:
            entry["size"] = found.stat().st_size
        matches.append(entry)
    return {"matches": matches, "truncated": truncated}


def _grep(args: Dict[str, Any], config: DeviceConfig) -> Dict[str, Any]:
    root = config.resolve_in_folders(args["root"])
    if not root.is_dir():
        raise FileNotFoundError(f"{args['root']!r} is not a folder")
    try:
        pattern = re.compile(args["regex"], 0 if args.get("case_sensitive", True) else re.IGNORECASE)
    except re.error as exc:
        raise LeafFailed(f"the regex does not compile: {exc}") from exc
    file_glob = args.get("glob") or "*"
    limit = min(int(args.get("max_results") or 200), SEARCH_MAX_RESULTS)
    matches: List[Dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if not fnmatch.fnmatch(name, file_glob):
                continue
            path = Path(dirpath) / name
            real = os.path.realpath(str(path))
            if not config.in_folders(real) or not path.is_file() or path.stat().st_size > GREP_MAX_FILE_BYTES:
                continue
            with path.open("rb") as handle:
                head = handle.read(8192)
            if b"\x00" in head:
                continue  # binary
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for number, line in enumerate(handle, start=1):
                    if pattern.search(line):
                        matches.append({"path": str(path), "line": number,
                                        "text": line.rstrip("\n")[:GREP_LINE_MAX_CHARS]})
                        if len(matches) >= limit:
                            return {"matches": matches, "truncated": True}
    return {"matches": matches, "truncated": False}


def _in_thread(work: Callable[[Dict[str, Any], DeviceConfig], Dict[str, Any]]) -> Leaf:
    async def leaf(args: Dict[str, Any], config: DeviceConfig, deadline: Optional[float]) -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(work, args, config)
        except (Refused, FileNotFoundError, LeafFailed):
            raise
        except OSError as exc:
            raise LeafFailed(f"{type(exc).__name__}: {exc}") from exc

    return leaf


# --- clipboard ---


def sniff_image_mime(data: bytes) -> Optional[str]:
    """The MIME type of a PNG, JPEG, GIF or WebP image by its first bytes, else None (text, or another format)."""
    if len(data) < 8:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _clipboard_read(args: Dict[str, Any], config: DeviceConfig) -> Dict[str, Any]:
    if not config.clipboard:
        raise Refused("this device does not share its clipboard")
    import pyclip

    data = pyclip.paste()
    if not data:
        return {"kind": "empty"}
    mime = sniff_image_mime(data)
    if mime:
        return {"kind": "image", "data": bytes(data), "mime": mime}
    try:
        return {"kind": "text", "text": bytes(data).decode("utf-8")}
    except UnicodeDecodeError as exc:
        raise LeafFailed("the clipboard holds neither UTF-8 text nor an image this device recognises") from exc


def _clipboard_write(args: Dict[str, Any], config: DeviceConfig) -> Dict[str, Any]:
    if not config.clipboard:
        raise Refused("this device does not share its clipboard")
    import pyclip

    if args.get("text") is not None:
        pyclip.copy(args["text"])
    elif args.get("data") is not None:
        pyclip.copy(bytes(args["data"]))
    else:
        raise LeafFailed("nothing to write: give text or data")
    return {"written": True}


# --- commands ---


# Process groups this device started (each command's pid), so terminate can stop a command's whole group.
_started_groups: Set[int] = set()


def _signal_group(pgid: int, sig: int) -> None:
    """Send ``sig`` to every process left in group ``pgid`` (signal 0: is anything left); a group gone, or no
    longer ours, is forgotten. On Windows (no process groups, an unsandboxed command) the command's own process."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(pgid, sig)
        else:
            import psutil

            if not psutil.pid_exists(pgid):
                raise ProcessLookupError(pgid)
            if sig:
                os.kill(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        _started_groups.discard(pgid)


def _forget_if_gone(pgid: int) -> None:
    """Forget group ``pgid`` once nothing in it runs."""
    _signal_group(pgid, 0)


# Tried in order for the shell a command runs in: system paths, readable inside the sandbox on macOS and Linux.
SHELLS = ("/bin/bash", "/usr/bin/bash", "/bin/zsh", "/usr/bin/zsh")


def _shell() -> str:
    """The shell that runs a command: bash, else zsh, never as a login shell (it would read the person's profile)."""
    for path in SHELLS:
        if os.access(path, os.X_OK):
            return path
    found = shutil.which("bash") or shutil.which("zsh")  # no system shell: an unsandboxed device (Windows)
    if found is None:
        raise Refused("this device has neither bash nor zsh to run a command with")
    return found


def _check_command(command: str, config: DeviceConfig) -> None:
    """Refused when a subcommand matches the device's own deny list (``exec_deny``)."""
    if not config.exec_deny:
        return
    try:
        denied = evaluate(command, config.deny_rules()).denied_by()
    except ShellRulesUnavailable as exc:
        raise Refused(f"this device cannot check its deny list: {exc}") from exc
    if denied is not None and denied.rule is not None:
        raise Refused(f"this device refuses {denied.subcommand.text!r}: its deny list has {denied.rule.pattern!r}")


async def _device_shell(args: Dict[str, Any], config: DeviceConfig, deadline: Optional[float]) -> Dict[str, Any]:
    if not config.exec:
        raise Refused("this device does not run commands")
    _check_command(args["command"], config)
    if args.get("escalate"):
        if not config.exec_escalation:
            raise Refused("this device does not run commands outside its sandbox (exec_escalation is off)")
        config = replace(config, exec_unsandboxed=True)  # the person approved this one call outside the sandbox
    folders = config.shared_folders()
    cwd = config.resolve_in_folders(args["cwd"]) if args.get("cwd") else (Path(folders[0]) if folders else None)
    if cwd is None:
        raise Refused("this device shares no folder to run a command in")
    timeout = min(float(args.get("timeout_seconds") or config.exec_timeout_max_seconds), config.exec_timeout_max_seconds)
    if deadline is not None:
        timeout = min(timeout, max(0.0, deadline))
    refused = await sandbox.problem(config)
    if refused:
        raise Refused(refused)
    shell = _shell()
    cap = config.exec_output_max_bytes
    stdin = args["stdin"].encode("utf-8") if args.get("stdin") is not None else None
    group: Optional[int] = None

    def started(pid: int) -> None:
        nonlocal group
        group = pid
        _started_groups.add(pid)  # the command's group, which terminate stops whole

    async with sandbox.sandboxed([shell, "-c", args["command"]], cwd=cwd, config=config) as launch:
        try:
            result = await run_call(launch.argv, stdin=stdin, env=launch.env, cwd=str(cwd), timeout=timeout, cap=cap,
                                    tail=True, pass_fds=launch.pass_fds, on_start=started)
        except FileNotFoundError as exc:
            raise LeafFailed(f"cannot start {launch.argv[0]!r}: {exc}") from exc
        finally:
            if group is not None:
                _forget_if_gone(group)
    return {
        "exit_code": None if result.timed_out else result.returncode,
        "stdout": result.stdout.decode("utf-8", errors="replace"),
        "stderr": result.stderr.decode("utf-8", errors="replace"),
        "timed_out": result.timed_out,
        "truncated": max(result.totals) > cap,
    }


# --- processes ---


def _device_process_control(args: Dict[str, Any], config: DeviceConfig) -> Dict[str, Any]:
    if not config.processes:
        raise Refused("this device does not list or stop processes")
    import psutil

    def visible(proc: Any) -> bool:
        # Only processes run from, or out of, a shared folder.
        for getter in (proc.exe, proc.cwd):
            try:
                real = os.path.realpath(getter() or "")
            except (psutil.Error, OSError):
                continue
            if real and config.in_folders(real):
                return True
        return False

    if args["action"] == "terminate":
        pid = args.get("pid")
        if pid is None:
            raise LeafFailed("terminate needs a pid")
        try:
            proc = psutil.Process(int(pid))
        except psutil.NoSuchProcess as exc:
            raise FileNotFoundError(f"no process {pid}") from exc
        if not visible(proc):
            raise Refused(f"process {pid} does not run from a shared folder")
        for started in list(_started_groups):
            _forget_if_gone(started)  # a pgid reused after its group emptied is not ours
        try:
            # The command's group, or under bwrap (a session of its own inside the sandbox) bwrap's.
            own = os.getpgid(proc.pid) if hasattr(os, "getpgid") else proc.pid
            group = next((g for g in (own, *(p.pid for p in proc.parents())) if g in _started_groups), None)
        except (ProcessLookupError, psutil.NoSuchProcess) as exc:
            raise FileNotFoundError(f"no process {pid}") from exc
        except psutil.AccessDenied:
            group = None  # an ancestor this account cannot read is no command of the device's: stop the one process
        if group is not None:
            _signal_group(group, signal.SIGTERM)  # a command this device ran: its whole group
        else:
            proc.terminate()
        return {"terminated": True}
    name = (args.get("name") or "").lower()
    out = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        info = proc.info
        if name and name not in str(info.get("name") or "").lower():
            continue
        if not visible(proc):
            continue
        out.append({"pid": int(info["pid"]), "name": str(info.get("name") or ""),
                    "cmdline": " ".join(info.get("cmdline") or [])[:GREP_LINE_MAX_CHARS]})
    return {"processes": out}


LEAVES: Dict[str, Leaf] = {
    "device_file_read": _in_thread(_read),
    "device_file_write": _in_thread(_write),
    "device_file_edit": _in_thread(_edit),
    "device_file_search": _in_thread(_search),
    "device_file_grep": _in_thread(_grep),
    "device_clipboard_read": _in_thread(_clipboard_read),
    "device_clipboard_write": _in_thread(_clipboard_write),
    "device_shell": _device_shell,
    "device_process_control": _in_thread(_device_process_control),
}


def offered(config: DeviceConfig) -> List[str]:
    """The tools this device offers now, from its allowlists and what it can import."""
    tools: List[str] = []
    if config.folders:
        tools += ["device_file_read", "device_file_write", "device_file_edit", "device_file_search", "device_file_grep"]
    if config.clipboard and _importable("pyclip"):
        tools += ["device_clipboard_read", "device_clipboard_write"]
    if config.exec and config.folders:
        tools.append("device_shell")
    if config.processes and config.folders and _importable("psutil"):
        tools.append("device_process_control")
    return tools


def _importable(module: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(module) is not None


async def run_leaf(tool: str, args: Dict[str, Any], config: DeviceConfig,
                   deadline: Optional[float] = None) -> Dict[str, Any]:
    """Run one leaf; ``deadline`` is the seconds the call has left."""
    leaf = LEAVES.get(tool)
    if leaf is None:
        raise FileNotFoundError(f"no tool {tool!r} on this device")
    return await leaf(args, config, deadline)


__all__ = ["LEAVES", "LeafFailed", "offered", "run_leaf", "sniff_image_mime"]
