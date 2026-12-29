"""
Motet - Device runtime tests against a stand-in broker

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    A ``DeviceRuntime`` linked to a stand-in broker over a socket pair:
    ready and describe; file leaves inside a shared folder and refusals
    outside it or through a symlink; commands, clipboard and processes off
    until turned on; a command killed at its deadline; a cancel; Busy past
    max_calls; a timeout or cancel stopping everything a command started,
    and terminate stopping a command's whole group (on Linux under bwrap, a
    command's background processes end with it); a command's environment
    held to PATH, HOME, LANG, TERM and ``exec_env``, never ``MOTET_*``; the
    runtime's handlers held to the device_v1 interface; stop closing the
    relay connection; the config read from the device home, ``exec_read``,
    ``exec_unsandboxed`` and ``exec_network_hosts`` included; clipboard images told from text.

Dependencies:
    - motet_device.runtime / config / leaves
    - motet_sdk.link: session and peer for the stand-in broker

Usage:
    pytest tests/unit/device/test_device_runtime.py -q

Notes:
    - The stand-in broker is the link's responder with a LinkPeer on the
      broker side; nothing of the platform runs.
    - Commands run sandboxed where this machine's sandbox starts, else
      unsandboxed (``tests.fixtures.device_exec``); the tests find a
      command's processes by a marker on their command line, since under
      bwrap the pids a command sees are its namespace's.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shlex
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from motet_device.config import DeviceConfig
from motet_device.leaves import LEAVES, run_leaf
from motet_device.runtime import DeviceRuntime
from motet_sdk.link import noise, session
from motet_sdk.link.device import DEVICE_LEAVES, device_interface
from motet_sdk.link.peer import SIDE_BROKER, LinkError, LinkPeer
from tests.fixtures.device_exec import SANDBOX_PROBLEM, exec_config

BROKER = noise.KeyPair.generate()
DEVICE = noise.KeyPair.generate()


class StandInBroker:
    """The broker's end of one link: accepts the device's key and records ready."""

    def __init__(self) -> None:
        self.ready: Dict[str, Any] = {}
        self.peer: LinkPeer = None  # type: ignore[assignment]

    async def ready_handler(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self.ready = params
        return {"accepted": True, "protocol_version": 1, "interface_version": 1}

    async def call(self, tool: str, args: Dict[str, Any], *, deadline: Any = None, call_id: str = "c1") -> Any:
        return await self.peer.request("call", {"call": call_id, "tool": tool, "args": args,
                                                "deadline_seconds": deadline, "principal_id": "alice"})


async def _linked(config: DeviceConfig) -> Tuple[DeviceRuntime, StandInBroker, asyncio.Task]:
    left, right = socket.socketpair()
    broker = StandInBroker()
    ready = asyncio.Event()

    async def connect() -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_connection(sock=left)

    async def broker_side() -> None:
        reader, writer = await asyncio.open_connection(sock=right)
        link = await session.accept(reader, writer, keys=BROKER, device_id="dev_1",
                                    check_static=lambda key: key == DEVICE.public)
        broker.peer = LinkPeer(link, side=SIDE_BROKER, handlers={"ready": broker.ready_handler})
        await broker.peer.run()

    runtime = DeviceRuntime(config=config, keys=DEVICE, device_id="dev_1", broker_public=BROKER.public,
                            connect=connect)
    broker.task = asyncio.ensure_future(broker_side())  # held, so the task is not collected
    device_task = asyncio.ensure_future(runtime.run_once(on_ready=ready.set))
    await asyncio.wait_for(ready.wait(), 5)
    return runtime, broker, device_task


@pytest.fixture()
def shared(tmp_path: Path) -> Path:
    folder = tmp_path / "shared"
    folder.mkdir()
    (folder / "notes.md").write_text("alpha\nbeta needle\ngamma\n", encoding="utf-8")
    (folder / "sub").mkdir()
    (folder / "sub" / "deep.txt").write_text("needle again\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("private", encoding="utf-8")
    os.symlink(tmp_path / "secret.txt", folder / "escape.txt")
    return folder


async def test_ready_says_who_and_describe_lists_only_what_is_on(shared: Path) -> None:
    runtime, broker, task = await _linked(DeviceConfig(folders=(shared,)))
    assert broker.ready["device_id"] == "dev_1" and broker.ready["protocol"] == {"name": "motet.device", "version": 1}
    described = await broker.peer.request("describe", {})
    assert described["tools"] == ["device_file_read", "device_file_write", "device_file_edit", "device_file_search", "device_file_grep"]
    assert described["folders"] == [os.path.realpath(shared)]
    task.cancel()


async def test_file_leaves_work_inside_the_shared_folder(shared: Path) -> None:
    runtime, broker, task = await _linked(DeviceConfig(folders=(shared,)))
    read = await broker.call("device_file_read", {"path": str(shared / "notes.md"), "offset": 6, "length": 4})
    assert read["content"] == b"beta" and read["size"] == 24 and read["eof"] is False
    await broker.call("device_file_write", {"path": str(shared / "new.txt"), "content": b"hello", "mode": "create"})
    assert (shared / "new.txt").read_bytes() == b"hello"
    edited = await broker.call("device_file_edit", {"path": str(shared / "new.txt"), "old": "hello", "new": "bye"})
    assert edited["replacements"] == 1 and (shared / "new.txt").read_text() == "bye"
    found = await broker.call("device_file_search", {"root": str(shared), "pattern": "**/*.txt"})
    names = sorted(Path(m["path"]).name for m in found["matches"])
    assert names == ["deep.txt", "new.txt"]  # escape.txt points out of the folder
    grep = await broker.call("device_file_grep", {"root": str(shared), "regex": "needle"})
    assert sorted((Path(m["path"]).name, m["line"]) for m in grep["matches"]) == [("deep.txt", 1), ("notes.md", 2)]
    task.cancel()


async def test_outside_the_folder_or_through_a_symlink_is_refused(shared: Path, tmp_path: Path) -> None:
    runtime, broker, task = await _linked(DeviceConfig(folders=(shared,)))
    for path in (str(tmp_path / "secret.txt"), str(shared / "escape.txt"), "relative.txt"):
        with pytest.raises(LinkError) as refused:
            await broker.call("device_file_read", {"path": path})
        assert refused.value.name == "motet.device.Refused"
    with pytest.raises(LinkError) as missing:
        await broker.call("device_file_read", {"path": str(shared / "nope.txt")})
    assert missing.value.name == "motet.device.NotFound"
    with pytest.raises(LinkError) as failed:
        await broker.call("device_file_edit", {"path": str(shared / "notes.md"), "old": "zzz", "new": "y"})
    assert failed.value.name == "motet.device.CallFailed"
    task.cancel()


async def test_commands_clipboard_and_processes_are_off_until_turned_on(shared: Path) -> None:
    runtime, broker, task = await _linked(DeviceConfig(folders=(shared,)))
    for tool, args in (("device_shell", {"command": "echo hi"}), ("device_clipboard_read", {}),
                       ("device_process_control", {"action": "list"})):
        with pytest.raises(LinkError) as refused:
            await broker.call(tool, args)
        assert refused.value.name == "motet.device.Refused"
    task.cancel()


async def test_a_command_runs_in_the_folder_and_is_killed_at_its_deadline(shared: Path) -> None:
    runtime, broker, task = await _linked(exec_config(folders=(shared,)))
    ran = await broker.call("device_shell", {"command": shlex.join([sys.executable, "-c", "import os; print(os.getcwd())"])})
    assert ran["exit_code"] == 0 and ran["stdout"].strip() == os.path.realpath(shared)
    slow = await broker.call("device_shell", {"command": shlex.join([sys.executable, "-c", "import time; time.sleep(30)"]),
                                           "timeout_seconds": 0.5})
    assert slow["timed_out"] is True and slow["exit_code"] is None
    # The call's deadline bounds the command too: it is killed and reports it.
    late = await broker.call("device_shell", {"command": shlex.join([sys.executable, "-c", "import time; time.sleep(30)"])}, deadline=0.3)
    assert late["timed_out"] is True
    task.cancel()


async def test_a_leaf_still_running_past_its_deadline_answers_timeout(shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_device import runtime as runtime_module

    async def stuck(tool: str, args: Dict[str, Any], config: DeviceConfig, deadline: Any) -> Dict[str, Any]:
        await asyncio.sleep(30)
        return {}

    monkeypatch.setattr(runtime_module, "run_leaf", stuck)
    monkeypatch.setattr(runtime_module, "DEADLINE_GRACE_SECONDS", 0.1)
    runtime, broker, task = await _linked(DeviceConfig(folders=(shared,)))
    with pytest.raises(LinkError) as late:
        await broker.call("device_file_read", {"path": str(shared / "notes.md")}, deadline=0.2)
    assert late.value.name == "motet.device.Timeout"
    task.cancel()


async def test_a_cancel_stops_the_call_and_busy_past_max_calls(shared: Path) -> None:
    runtime, broker, task = await _linked(exec_config(folders=(shared,), max_calls=1))
    sleeper = asyncio.ensure_future(
        broker.call("device_shell", {"command": shlex.join([sys.executable, "-c", "import time; time.sleep(30)"])}, call_id="long"))
    await asyncio.sleep(0.3)
    with pytest.raises(LinkError) as busy:
        await broker.call("device_file_read", {"path": str(shared / "notes.md")}, call_id="other")
    assert busy.value.name == "motet.device.Busy"
    await broker.peer.notify("cancel", {"call": "long", "reason": "turn cancelled"})
    with pytest.raises(LinkError) as cancelled:
        await asyncio.wait_for(sleeper, 5)
    assert cancelled.value.name == "motet.device.Cancelled"
    task.cancel()


# Starts a child that sleeps, then writes argv[1] and sleeps itself (stdout held by both). Both carry the marker
# argv[2] on their command line: under bwrap a command sees only its pid namespace's pids, so the test finds them here.
SPAWNS_A_CHILD = (
    "import subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', sys.argv[2]])\n"
    "open(sys.argv[1], 'w').write('started')\n"
    "time.sleep(60)\n"
)
# Starts two detached children (output not held) carrying the marker argv[1], and exits.
LEAVES_TWO_CHILDREN = (
    "import subprocess, sys\n"
    "for _ in range(2):\n"
    "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', sys.argv[1]],\n"
    "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
)
# bwrap runs each command in a pid namespace that ends with it; Seatbelt and an unsandboxed command leave its
# background processes running.
IN_PID_NAMESPACE = SANDBOX_PROBLEM is None and platform.system() == "Linux"


def _marked(marker: str) -> List[int]:
    """The host pids of running processes with ``marker`` on their command line, oldest first (no zombies)."""
    import psutil

    found = []
    for proc in psutil.process_iter():
        try:
            info = proc.as_dict(["cmdline", "status", "create_time"])
        except (psutil.Error, SystemError):
            # Gone mid-read: psutil on macOS can raise SystemError from proc_cmdline for an exiting process.
            continue
        if marker in (info["cmdline"] or []) and info["status"] != psutil.STATUS_ZOMBIE:
            found.append((info["create_time"], proc.pid))
    return [pid for _created, pid in sorted(found)]


def _kill_left(marker: str) -> None:
    for pid in _marked(marker):
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass


def _marker() -> str:
    return f"motet-test-{uuid.uuid4().hex}"


async def test_a_timeout_stops_everything_the_command_started(shared: Path, until: Any) -> None:
    marker = _marker()
    try:
        result = await asyncio.wait_for(run_leaf("device_shell", {
            "command": shlex.join([sys.executable, "-c", SPAWNS_A_CHILD, str(shared / "started"), marker]), "timeout_seconds": 1,
        }, exec_config(folders=(shared,))), 10)
        assert result["timed_out"] is True and (shared / "started").exists()
        await until(lambda: not _marked(marker))  # the command's background child does not outlive its timeout
    finally:
        _kill_left(marker)


async def test_a_background_child_that_keeps_the_output_never_holds_the_call_open(shared: Path, until: Any) -> None:
    marker = _marker()
    sleeper = shlex.join([sys.executable, "-c", "import time; time.sleep(60)", marker])
    try:
        started = time.monotonic()
        ran = await asyncio.wait_for(run_leaf("device_shell", {
            "command": f"{sleeper} & echo started", "timeout_seconds": 30}, exec_config(folders=(shared,))), 20)
        assert ran["exit_code"] == 0 and ran["timed_out"] is False and ran["stdout"] == "started\n", ran
        assert time.monotonic() - started < 10  # not the 30 s timeout
        await until(lambda: not _marked(marker))  # stopped with its group: it held the command's output
    finally:
        _kill_left(marker)


async def test_a_shell_command_line_runs_with_bash(shared: Path) -> None:
    ran = await run_leaf("device_shell", {"command": "echo one | tr a-z A-Z && echo $0 >&2; false || echo two"},
                         exec_config(folders=(shared,)))
    assert ran["exit_code"] == 0 and ran["stdout"] == "ONE\ntwo\n" and ran["stderr"].strip().endswith("bash"), ran


async def test_a_cancel_stops_everything_the_command_started(shared: Path, until: Any) -> None:
    marker = _marker()
    call = asyncio.ensure_future(run_leaf("device_shell", {
        "command": shlex.join([sys.executable, "-c", SPAWNS_A_CHILD, str(shared / "started"), marker])}, exec_config(folders=(shared,))))
    try:
        await until(lambda: (shared / "started").exists() and len(_marked(marker)) >= 2)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 10)
        await until(lambda: not _marked(marker))  # nor its cancel
    finally:
        _kill_left(marker)


async def test_terminate_stops_the_whole_command_of_a_process_the_device_started(shared: Path, until: Any) -> None:
    config = exec_config(folders=(shared,), processes=True)
    marker = _marker()
    call = asyncio.ensure_future(run_leaf("device_shell", {
        "command": shlex.join([sys.executable, "-c", SPAWNS_A_CHILD, str(shared / "started"), marker])}, config))
    try:
        await until(lambda: (shared / "started").exists() and len(_marked(marker)) >= 2)
        child = _marked(marker)[-1]  # the newest: the child
        assert await run_leaf("device_process_control", {"action": "terminate", "pid": child}, config) == {"terminated": True}
        ran = await asyncio.wait_for(call, 10)
        assert ran["exit_code"] != 0 and ran["timed_out"] is False  # the command itself stopped too
        await until(lambda: not _marked(marker))
    finally:
        call.cancel()
        _kill_left(marker)


async def test_what_a_command_leaves_running_stops_with_its_group(shared: Path, until: Any) -> None:
    config = exec_config(folders=(shared,), processes=True)
    marker = _marker()
    try:
        ran = await run_leaf("device_shell", {"command": shlex.join([sys.executable, "-c", LEAVES_TWO_CHILDREN, marker])}, config)
        assert ran["exit_code"] == 0
        if IN_PID_NAMESPACE:
            await until(lambda: not _marked(marker))  # the namespace ended with the command
            return
        await until(lambda: len(_marked(marker)) == 2)  # left running on purpose, like a dev server
        first = _marked(marker)[0]
        assert await run_leaf("device_process_control", {"action": "terminate", "pid": first}, config) == {"terminated": True}
        await until(lambda: not _marked(marker))
    finally:
        _kill_left(marker)


async def test_a_command_sees_only_the_allowed_environment(shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {"LANG": "en_US.UTF-8", "GITHUB_TOKEN": "ghp_secret", "GOPATH": "/go",
                        "MOTET_DEVICE_TOKEN": "ld_secret", "MOTET_LISTED": "listed but reserved"}.items():
        monkeypatch.setenv(name, value)
    config = exec_config(folders=(shared,), exec_env=("GOPATH", "MOTET_LISTED", "NOT_SET_ANYWHERE"))
    ran = await run_leaf("device_shell", {"command": shlex.join([sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"])},
                         config)
    seen = json.loads(ran["stdout"])
    # macOS's CoreFoundation adds __CF_USER_TEXT_ENCODING to every process it starts; it carries no value of ours.
    seen.pop("__CF_USER_TEXT_ENCODING", None)
    allowed = {"PATH", "HOME", "LANG", "TERM", "GOPATH"}
    # A sandboxed command also gets TMPDIR (its call's temp folder); bash sets PWD, SHLVL and _ itself; Python adds
    # LC_CTYPE itself when LANG names a locale the machine does not have.
    assert set(seen) - {"TMPDIR", "PWD", "SHLVL", "_", "LC_CTYPE"} <= allowed and {"LANG", "GOPATH"} <= set(seen)
    assert seen["GOPATH"] == "/go" and not any(name.startswith("MOTET_") for name in seen)
    assert config.exec_environment() == {name: os.environ[name] for name in allowed if name in os.environ}


def test_the_runtime_serves_exactly_the_interfaces_device_side() -> None:
    spec = device_interface()
    to_device = {n for n, e in spec.methods.items() if e["direction"] == "broker>device"}
    runtime = DeviceRuntime(config=DeviceConfig(), keys=DEVICE, device_id="d", broker_public=BROKER.public,
                            connect=None)  # type: ignore[arg-type]
    served = {"describe", "call", "ping", "cancel", "notify"}
    assert served == to_device
    assert all(hasattr(runtime, f"_{name}") for name in served)
    assert set(LEAVES) == set(DEVICE_LEAVES)
    for tool in DEVICE_LEAVES:
        assert f"args.{tool}" in spec.definitions and f"result.{tool}" in spec.definitions


async def test_the_runtime_says_when_its_link_is_up_when_it_ends_and_why_it_failed() -> None:
    """``on_state`` hears linked at ready, ended when that link closes, and failed with the error when none opens."""
    left, right = socket.socketpair()
    broker = StandInBroker()
    said: List[Tuple[str, Any]] = []
    dials = 0

    async def connect() -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        nonlocal dials
        dials += 1
        if dials == 1:
            return await asyncio.open_connection(sock=left)
        raise OSError("certificate verify failed")

    async def broker_side() -> None:
        reader, writer = await asyncio.open_connection(sock=right)
        link = await session.accept(reader, writer, keys=BROKER, device_id="dev_1",
                                    check_static=lambda key: key == DEVICE.public)
        broker.peer = LinkPeer(link, side=SIDE_BROKER, handlers={"ready": broker.ready_handler})
        serving = asyncio.ensure_future(broker.peer.run())
        while not said:
            await asyncio.sleep(0.01)
        serving.cancel()
        await link.close()  # the broker parks: the link ends

    failed = asyncio.Event()

    def on_state(state: str, error: Any) -> None:
        said.append((state, error))
        if state == "failed":
            failed.set()

    runtime = DeviceRuntime(config=DeviceConfig(), keys=DEVICE, device_id="dev_1", broker_public=BROKER.public,
                            connect=connect, on_state=on_state)
    broker_task = asyncio.ensure_future(broker_side())
    device_task = asyncio.ensure_future(runtime.run_forever())
    await asyncio.wait_for(failed.wait(), 10)
    runtime.stop()
    await asyncio.wait_for(device_task, 5)
    await broker_task
    assert said == [("linked", None), ("ended", None), ("failed", "certificate verify failed")]


def test_the_entry_point_writes_the_link_state_status_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``build_runtime`` says connecting at once, and each later change lands in ``link.json`` with this pid."""
    import base64

    from motet_device import main as entry
    from motet_sdk.link import device_home as dh

    dh.load_or_create_key(tmp_path / dh.KEY_FILE)
    dh.save_registration(tmp_path, dh.DeviceRegistration(
        api_url="http://localhost:8000", device_id="dev_1", device_token="ld_t", device_name="laptop",
        principal_id="alice", tenant_id="acme", relay_address="localhost:6393",
        broker_public_key=base64.b64encode(BROKER.public).decode()))
    runtime = entry.build_runtime(tmp_path)
    assert dh.load_link_state(tmp_path, os.getpid())["state"] == dh.LINK_CONNECTING
    assert dh.load_link_state(tmp_path, os.getpid() + 1) is None  # another run's file says nothing about this one
    runtime._say("failed", "the relay refused this device: revoked")
    failed = dh.load_link_state(tmp_path, os.getpid())
    assert (failed["state"], failed["error"]) == (dh.LINK_FAILED, "the relay refused this device: revoked")
    runtime._say("linked")
    assert dh.load_link_state(tmp_path, os.getpid())["state"] == dh.LINK_LINKED
    runtime._say("ended")  # no relay connection is open here, so the device is connecting again
    assert dh.load_link_state(tmp_path, os.getpid())["state"] == dh.LINK_CONNECTING
    with pytest.raises(ValueError):
        dh.save_link_state(tmp_path, "online")


async def test_stop_ends_a_waiting_runtime_at_once() -> None:
    """A runtime waiting for its broker (parked) or holding a link returns from run_forever on stop."""
    never = asyncio.Event()

    async def connect() -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        await never.wait()  # the relay has no broker attached
        raise AssertionError("unreachable")

    disconnected = []
    runtime = DeviceRuntime(config=DeviceConfig(), keys=DEVICE, device_id="dev_1", broker_public=BROKER.public,
                            connect=connect, disconnect=lambda: disconnected.append(True))
    task = asyncio.ensure_future(runtime.run_forever())
    await asyncio.sleep(0.05)
    runtime.stop()
    await asyncio.wait_for(task, 2)
    assert task.done() and not task.cancelled()
    assert disconnected == [True]  # the relay connection is closed with it


def test_the_config_is_the_device_homes_and_a_runtime_from_source_says_so(tmp_path: Path) -> None:
    from motet_device import runtime as runtime_module
    from motet_sdk.link.device_home import save_config

    assert DeviceConfig.load(tmp_path) == DeviceConfig(home=tmp_path)  # no config.json: everything off
    save_config(tmp_path, {"folders": [str(tmp_path)], "exec": True, "max_calls": 2, "exec_env": ["GOPATH"],
                           "exec_read": ["~/.pyenv"], "exec_network_hosts": ["GitHub.com"], "exec_network_local": True})
    loaded = DeviceConfig.load(tmp_path)
    assert (loaded.exec, loaded.clipboard, loaded.processes, loaded.exec_unsandboxed, loaded.max_calls) == (
        True, False, False, False, 2)
    assert loaded.exec_env == ("GOPATH",) and loaded.exec_read == (Path.home() / ".pyenv",)
    assert loaded.exec_network_hosts == ("github.com",) and loaded.exec_network_local is True
    assert loaded.home == tmp_path  # the sandbox keeps commands out of it
    for key, bad in [*(("exec_env", b) for b in (["MOTET_DEVICE_TOKEN"], ["motet_device_token"], ["NOT-A-NAME"], [7])),
                     *(("exec_read", b) for b in (["relative/path"], [7])),
                     *(("exec_network_hosts", b) for b in (["https://github.com"], ["github.com:443"], [7]))]:
        with pytest.raises(ValueError):
            DeviceConfig.from_dict({key: bad})  # a hand-edited config.json is held to the same rule
        with pytest.raises(ValueError):
            save_config(tmp_path, {key: bad})
    assert loaded.shared_folders() == [os.path.realpath(tmp_path)]
    assert runtime_module.RUNTIME_VERSION  # the installed package's version, or "source"


def test_clipboard_images_are_told_apart_from_text_by_their_first_bytes() -> None:
    from motet_device.leaves import sniff_image_mime

    assert sniff_image_mime(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert sniff_image_mime(b"\xff\xd8\xff\xe0JFIF") == "image/jpeg"
    assert sniff_image_mime(b"GIF89a..") == "image/gif"
    assert sniff_image_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_image_mime(b"plain text here") is None and sniff_image_mime(b"\xff\xd8") is None
