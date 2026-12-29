"""
Motet - Workspace Seat Runtime Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The guest half of a workspace seat: the link server's exec mode, the framed
    link and the disks. Against the real link code on a loopback port with
    bubblewrap replaced by a direct run: an exec takes its input frames,
    runs in the working directory under /scratch, answers a result line
    and the output directory's files as frames; a read returns scratch
    files and names the missing; output is capped and a timeout reported;
    a wrong secret (at the link's proof, before anything is sent), a bad cwd
    and a path outside /scratch are refused; a
    second link waits its turn; the per-call network choice reaches the launcher; the
    disks are found by label and type.

Dependencies:
    - motet.core.seat.workspace: _WorkspaceSeat (listen / serve),
      bwrap_argv, child_env, safe_scratch_path
    - asyncio loopback connections: _call proves the link with the header's
      secret (TLS keyed on it, none: plaintext), writes the header, file frames
      and ``run``, then reads the result and output frames

Usage:
    pytest tests/unit/seat/test_seat_workspace.py -q

Notes:
    - The scratch fixture points SCRATCH_ROOT at tmp_path, sets
      the link port to 0, replaces bwrap_argv with a plain ``sh -c cd &&
      exec`` launcher that records cmd / cwd / network, and silences _mark
      and _log.
    - _seat starts a seat with a given secret and returns its port.
    - The launcher test calls the real bwrap_argv and asserts the bind,
      chdir and --unshare-net flags without running bwrap.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.seat import link as link_mod
from motet.core.seat import workspace as ws
from motet.core.seat.disks import find_seat_devices

# This life's link secret: a Firecracker workspace seat never listens without one.
SECRET = "s3"


@pytest.fixture()
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> "_Scratch":
    root = tmp_path / "scratch"
    root.mkdir()
    monkeypatch.setattr(ws, "SCRATCH_ROOT", str(root))
    monkeypatch.setattr("motet.core.seat.link.SEAT_LINK_PORT", 0)  # a free port
    launched: List[Dict[str, Any]] = []
    # The call's environment is set inside the sandbox (bubblewrap's --setenv); here env -i stands in for it.
    monkeypatch.setattr(ws, "bwrap_argv", lambda cmd, *, cwd, netns="", binds=(), bwrap="bwrap", env=None: (launched.append({"cmd": cmd, "cwd": cwd, "netns": netns, "env": env}), ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in (env or {}).items()], "sh", "-c", f"cd {cwd} && exec \"$@\"", "sh", *cmd])[1])
    monkeypatch.setattr(ws, "child_env", lambda extra=None: {"PATH": "/usr/bin:/bin", **(extra or {})})
    monkeypatch.setattr(ws, "_mark", lambda s, **_: None)
    # A quiesce freezes every process below the server: never this test process's children.
    frozen: List[int] = []
    monkeypatch.setattr(ws._server, "freeze_below", lambda root, **_: (list(frozen), []))
    monkeypatch.setattr(ws._server, "thaw", lambda pids: len(pids))
    # No slot server here: the wake payload's watch sees none answer (and is cancelled at the next quiesce).
    monkeypatch.setattr(ws, "resume_cleared_once", lambda url, timeout_s=1.0: None)
    monkeypatch.setattr(ws, "RESUME_CLEAR_POLL_S", 0.01)
    monkeypatch.setattr(ws, "_log", lambda s: None)
    return _Scratch(root, launched)


class _Scratch:
    def __init__(self, root: Path, launched: List[Dict[str, Any]]) -> None:
        self.root, self.launched = root, launched

    def __truediv__(self, other: str) -> Path:
        return self.root / other

    @property
    def parent(self) -> Path:
        return self.root.parent


async def _call(port: int, header: Dict[str, Any], files: List[tuple]) -> tuple:
    """One request as the owner sends it: the link's proof keyed on ``header["secret"]`` (none: plaintext), then the
    header without it, the frames and ``run``."""
    header = dict(header)
    secret = header.pop("secret", "") or SECRET
    tls = link_mod.client_context(secret)
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=tls)
    writer.write(json.dumps(header).encode() + b"\n")
    for path, content in files:
        writer.write(json.dumps({"type": "file", "path": path, "size": len(content), "mode": 0o644}).encode() + b"\n" + content)
    writer.write(b'{"type": "run"}\n')
    await writer.drain()
    answer = json.loads(await reader.readline())
    outputs = []
    if answer.get("type") == "result":
        while True:
            line = json.loads(await reader.readline())
            if line["type"] == "done":
                break
            outputs.append((line["path"], await reader.readexactly(line["size"])))
    writer.close()
    return answer, outputs


async def _seat(secret: str = SECRET) -> tuple:
    seat = ws._WorkspaceSeat()
    seat.secret = secret
    await seat.listen()
    return seat, seat.server.sockets[0].getsockname()[1]


def test_an_exec_takes_frames_runs_under_scratch_and_returns_the_output_dir_as_frames(scratch: Path) -> None:
    async def run():
        seat, port = await _seat("s3")
        header = {"type": "exec", "secret": "s3", "argv": ["sh", "-c", "cat in.txt; echo oops >&2; mkdir -p out && echo hi > out/a.txt; exit 3"],
                  "cwd": "job1", "timeout": 10, "max_output_bytes": 1000, "output_dir": "job1/out"}
        answer, outputs = await _call(port, header, [("in.txt", b"hello from the owner\n")])
        seat.server.close()
        return answer, outputs

    answer, outputs = asyncio.run(run())
    assert answer["type"] == "result" and answer["exit_code"] == 3 and answer["stdout"] == "hello from the owner\n" and answer["stderr"] == "oops\n"
    assert answer["timed_out"] is False and answer["stdout_truncated"] is False
    assert outputs == [("job1/out/a.txt", b"hi\n")]  # paths relative to /scratch
    launch = scratch.launched[0]  # type: ignore[attr-defined]
    assert launch["cwd"] == str(scratch.root / "job1") and launch["netns"] == ""  # no policy: the guest's network
    assert (scratch / "job1" / "in.txt").read_bytes() == b"hello from the owner\n"  # placed under the working directory


def test_an_exec_asked_to_list_written_names_the_files_the_command_wrote(scratch: Path) -> None:
    import os

    old = scratch / "job1" / "old.txt"  # type: ignore[operator]
    old.parent.mkdir(parents=True)
    old.write_text("before\n")
    os.utime(old, (1_000_000, 1_000_000))
    script = ("echo deck > deck.pptx; mkdir -p .cache node_modules/x sub; echo c > .cache/pip.log; "
              "echo j > node_modules/x/i.js; echo s > sub/notes.md; echo h > .hidden")

    async def run():
        seat, port = await _seat()
        base = {"type": "exec", "secret": "", "argv": ["sh", "-c", script], "cwd": "job1", "timeout": 10}
        listed, _ = await _call(port, {**base, "list_written": True}, [("in.txt", b"placed\n")])
        plain, _ = await _call(port, base, [])
        seat.server.close()
        return listed, plain

    listed, plain = asyncio.run(run())
    assert sorted(listed["written"]) == ["job1/deck.pptx", "job1/sub/notes.md"]  # not the frame, caches, packages or old files
    assert listed["written_truncated"] is False
    assert "written" not in plain


async def _call_streamed(port: int, header: Dict[str, Any]) -> tuple:
    """Like ``_call``, but collects the ``output`` lines a streamed exec sends before its answer."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=link_mod.client_context(SECRET))
    writer.write(json.dumps(header).encode() + b"\n" + b'{"type": "run"}\n')
    await writer.drain()
    lines = []
    while True:
        line = json.loads(await reader.readline())
        if line.get("type") != "output":
            break
        lines.append(line)
    writer.close()
    return lines, line


def test_a_streamed_exec_sends_its_output_lines_before_the_answer_and_the_cap_in_band(scratch: Path, monkeypatch) -> None:
    """The wire: ``output`` lines (batched by ``OutputBatcher``, tested in the SDK) before the answer, the cap's
    ``truncated`` line among them, and nothing when the request does not ask."""
    from motet_sdk.process import runner

    monkeypatch.setattr(runner, "OUTPUT_INTERVAL_S", 0.05)
    script = "printf 'one\\n'; sleep 0.2; printf 'two\\n'; printf 'oops\\n' >&2"

    async def run():
        seat, port = await _seat()
        base = {"type": "exec", "secret": "", "argv": ["sh", "-c", script], "cwd": "job1", "timeout": 10}
        streamed = await _call_streamed(port, {**base, "stream_output": True})
        monkeypatch.setattr(runner, "OUTPUT_CAP_BYTES", 4)
        capped = await _call_streamed(port, {**base, "stream_output": True})
        plain = await _call_streamed(port, base)
        seat.server.close()
        return streamed, capped, plain

    (lines, answer), (capped_lines, capped_answer), (plain_lines, plain_answer) = asyncio.run(run())
    assert "".join(line["text"] for line in lines if line.get("stream") == "stdout") == "one\ntwo\n"
    assert "".join(line["text"] for line in lines if line.get("stream") == "stderr") == "oops\n"
    assert answer["type"] == "result" and answer["stdout"] == "one\ntwo\n"
    assert capped_lines[-1] == {"type": "output", "truncated": True} and capped_answer["type"] == "result"
    assert plain_lines == [] and plain_answer["stdout"] == "one\ntwo\n"  # not asked, not streamed


def test_written_since_is_newest_first_and_says_when_it_stops_short(tmp_path: Path) -> None:
    import os

    from motet.core.seat.workspace_server import written_since

    for i, name in enumerate(["a.txt", "b.txt", "c.txt"]):
        (tmp_path / name).write_text(name)
        os.utime(tmp_path / name, ns=(2_000_000_000 + i, 2_000_000_000 + i))
    assert written_since(0, str(tmp_path)) == (["c.txt", "b.txt", "a.txt"], False)
    assert written_since(0, str(tmp_path), limit=2) == (["c.txt", "b.txt"], True)
    assert written_since(0, str(tmp_path), scan_limit=1)[1] is True
    assert written_since(2_000_000_002, str(tmp_path), skip={"c.txt"}) == ([], False)


def test_a_read_returns_scratch_files_as_frames_and_names_the_missing(scratch: Path) -> None:
    """How the owner captures outputs: it cannot read the seat's volume, so it asks over the link."""
    (scratch / "job1").mkdir()
    (scratch / "job1" / "a.json").write_bytes(b'{"ok": 1}')

    async def run():
        seat, port = await _seat("s3")
        found, outputs = await _call(port, {"type": "read", "secret": "s3", "paths": ["job1/a.json", "job1/none.txt"]}, [])
        escape, _ = await _call(port, {"type": "read", "secret": "s3", "paths": ["/etc/passwd"]}, [])
        empty, _ = await _call(port, {"type": "read", "secret": "s3", "paths": []}, [])
        seat.server.close()
        return found, outputs, escape, empty

    found, outputs, escape, empty = asyncio.run(run())
    assert found["type"] == "result" and found["missing"] == ["job1/none.txt"]
    assert outputs == [("job1/a.json", b'{"ok": 1}')]
    assert escape["type"] == "error" and "not under" in escape["message"]
    assert empty["type"] == "error"


def test_output_is_capped_and_a_timeout_is_reported(scratch: Path) -> None:
    async def run():
        seat, port = await _seat()
        big, _ = await _call(port, {"type": "exec", "argv": ["sh", "-c", "head -c 5000 /dev/zero | tr '\\0' x"], "cwd": ".", "timeout": 10, "max_output_bytes": 100}, [])
        slow, _ = await _call(port, {"type": "exec", "argv": ["sleep", "5"], "cwd": ".", "timeout": 0.3}, [])
        seat.server.close()
        return big, slow

    big, slow = asyncio.run(run())
    assert len(big["stdout"]) == 100 and big["stdout_truncated"] is True and big["exit_code"] == 0
    assert slow["timed_out"] is True and slow["exit_code"] == -1


def test_a_wrong_secret_a_bad_cwd_and_an_escaping_path_are_refused(scratch: Path) -> None:
    async def run():
        seat, port = await _seat("s3")
        try:
            refused = await _call(port, {"type": "exec", "secret": "nope", "argv": ["true"], "cwd": "."}, [])
        except (ssl.SSLError, ConnectionError) as exc:
            refused = exc
        bad_cwd, _ = await _call(port, {"type": "exec", "secret": "s3", "argv": ["true"], "cwd": "/etc"}, [])
        escape, _ = await _call(port, {"type": "exec", "secret": "s3", "argv": ["true"], "cwd": "."}, [("../../etc/evil", b"x")])
        unknown, _ = await _call(port, {"type": "handoff", "secret": "s3"}, [])
        seat.server.close()
        return refused, bad_cwd, escape, unknown

    refused, bad_cwd, escape, unknown = asyncio.run(run())
    assert isinstance(refused, (ssl.SSLError, ConnectionError))  # the proof failed: nothing was sent, nothing ran
    assert not scratch.launched  # type: ignore[attr-defined]
    assert "must be under" in bad_cwd["message"] and "not under" in escape["message"] and "cannot 'handoff'" in unknown["message"]
    assert not (scratch.parent / "etc" / "evil").exists()


def test_a_second_link_waits_its_turn(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import link as link_mod

    monkeypatch.setattr(link_mod, "LINK_WAIT_NOTICE_S", 0.1)

    async def run():
        seat, port = await _seat()
        first = asyncio.ensure_future(_call(port, {"type": "exec", "argv": ["sh", "-c", "sleep 0.5; echo a > a.txt"],
                                                   "cwd": ".", "timeout": 5}, []))
        await asyncio.sleep(0.1)
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=link_mod.client_context(SECRET))
        writer.write(json.dumps({"type": "exec", "argv": ["cat", "a.txt"], "cwd": ".", "timeout": 5}).encode()
                     + b"\n" + b'{"type": "run"}\n')
        await writer.drain()
        lines = [json.loads(await reader.readline())]
        while lines[-1]["type"] == "waiting":
            lines.append(json.loads(await reader.readline()))
        writer.close()
        answer, _ = await first
        seat.server.close()
        return lines, answer

    lines, answer = asyncio.run(run())
    # The second request heard it was waiting, then ran after the first, on its file.
    assert lines[0] == {"type": "waiting"} and answer["exit_code"] == 0
    assert lines[-1]["type"] == "result" and lines[-1]["exit_code"] == 0 and lines[-1]["stdout"] == "a\n"


def test_the_disks_are_found_by_label_and_type() -> None:
    """Whatever their order: a role without a volume has its bundle disk second (/dev/vdb)."""
    rows = [
        {"device": "/dev/vda", "TYPE": "ext4", "LABEL": ""},
        {"device": "/dev/vdb", "TYPE": "ext4", "LABEL": "scratch"},
        {"device": "/dev/vdc", "TYPE": "squashfs"},  # the bundle disk
    ]
    assert find_seat_devices(rows) == {"scratch": "/dev/vdb", "bundle": "/dev/vdc"}
    assert find_seat_devices([rows[0], {"device": "/dev/vdb", "TYPE": "squashfs"}]) == {"bundle": "/dev/vdb"}
    assert find_seat_devices(rows[:1]) == {}


def test_paths_stay_under_scratch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ws, "SCRATCH_ROOT", "/scratch")
    assert ws.safe_scratch_path("job/out") == "/scratch/job/out" and ws.safe_scratch_path("/scratch/x") == "/scratch/x"
    assert ws.safe_scratch_path("/scratch") == "/scratch" and ws.safe_scratch_path("") is None
    assert ws.safe_scratch_path("../etc") is None and ws.safe_scratch_path("/etc/passwd") is None and ws.safe_scratch_path("a/../../b") is None


def test_the_launcher_binds_scratch_and_enters_a_skills_network_namespace_on_request(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolv = tmp_path / "resolv.conf"
    resolv.write_text("nameserver 192.168.127.1\n")
    monkeypatch.setattr(ws, "RESOLV_CONF", str(resolv))
    argv = ws.bwrap_argv(["python", "job.py"], cwd="/scratch/j", netns="/proc/42/ns/net")
    # nsenter joins the namespace and execs a shell that opens the resolver file and the seccomp filter and execs
    # bubblewrap, so the call's pid is bubblewrap's.
    script = 'a="$1"; b="$2"; shift 2; exec "$@" 8<"$a" 9<"$b"'
    assert argv[:9] == ["/usr/bin/nsenter", "--net=/proc/42/ns/net", "--", "/bin/sh", "-c", script, "sh", str(resolv),
                        ws.CALL_SECCOMP_PATH]
    assert argv[9:12] == ["/usr/bin/bwrap", "--ro-bind", "/opt/motet/bundle/rootfs"]
    assert ["--bind", "/scratch", "/scratch"] == argv[argv.index("--bind"):argv.index("--bind") + 3]
    # The resolver file is a copy in the call's memory, never a bind of the guest's root disk.
    at = argv.index("--ro-bind-data")
    assert argv[at:at + 3] == ["--ro-bind-data", "8", "/etc/resolv.conf"]
    assert str(resolv) not in argv[argv.index("/usr/bin/bwrap"):]
    # Both descriptors are read and closed by bubblewrap before it runs the call (--add-seccomp-fd closes its own).
    assert argv[argv.index("--add-seccomp-fd") + 1] == "9" and "--seccomp" not in argv
    assert open(ws.CALL_SECCOMP_PATH, "rb").read() == ws.call_seccomp_program()
    assert argv[argv.index("--chdir") + 1] == "/scratch/j" and argv[-2:] == ["python", "job.py"]
    # What the call sees of the guest's own disks: the bundle's root (its own read-only disk), the volume, and the
    # files a request binds under /run; nothing else from the guest's root.
    sandbox = argv[argv.index("/usr/bin/bwrap"):argv.index("--chdir")]
    sources = [sandbox[i + 1] for i, a in enumerate(sandbox) if a in ("--bind", "--ro-bind", "--dev-bind")]
    assert sources == ["/opt/motet/bundle/rootfs", "/scratch", "/scratch/.motet", "/scratch/.motet/processes"]
    assert sandbox[sandbox.index("/scratch/.motet/processes") - 1] == "--ro-bind"
    plain = ws.bwrap_argv(["true"], cwd="/scratch")
    assert plain[0] == "/bin/sh" and "--unshare-net" not in plain
    # A guest arch the filter is not built for runs no call at all, never one without it.
    monkeypatch.setattr(ws, "_guest_machine", lambda: "riscv64")
    with pytest.raises(ws.SeccompUnavailable):
        ws.bwrap_argv(["true"], cwd="/scratch")


def test_the_launcher_chain_runs_with_a_fixed_environment_and_the_call_gets_its_own_inside_the_sandbox(
        scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shell, nsenter and bubblewrap run as the guest's root before bubblewrap applies anything: nothing of the
    image's Env (an LD_PRELOAD, a PATH with /scratch first) may reach them. The call's environment is set inside the
    sandbox only."""
    from motet.core.seat import workspace_server as server_mod

    # The paths the guest image installs (Debian's bubblewrap and util-linux, dash).
    assert (ws.SH_PATH, ws.NSENTER_PATH, ws.BWRAP_PATH) == ("/bin/sh", "/usr/bin/nsenter", "/usr/bin/bwrap")
    assert ws.LAUNCHER_ENV == {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
    monkeypatch.undo()  # the real bwrap_argv and child_env, below
    monkeypatch.setattr(ws, "_guest_machine", lambda: "x86_64")
    monkeypatch.setattr(ws, "CALL_SECCOMP_PATH", str(scratch.parent / "call-seccomp.bpf"))  # type: ignore[attr-defined]
    monkeypatch.setattr(ws, "bundle_config", lambda: {"env": [
        "PATH=/scratch/bin:/usr/bin", "LD_PRELOAD=/scratch/x.so", "LD_LIBRARY_PATH=/scratch/lib", "TOOL_HOME=/opt/t"]})
    logged: List[str] = []
    monkeypatch.setattr(ws, "_log", logged.append)
    call_env = ws.child_env({"FOO": "bar", "LD_AUDIT": "/scratch/a.so"})
    # Loader names are dropped from the image's Env and the request's alike, with a line naming them.
    assert "LD_PRELOAD" not in call_env and "LD_LIBRARY_PATH" not in call_env and "LD_AUDIT" not in call_env
    assert logged == ["WORKSPACE_ENV_DROPPED names=LD_AUDIT,LD_LIBRARY_PATH,LD_PRELOAD"]
    assert call_env["PATH"] == "/scratch/bin:/usr/bin" and call_env["TOOL_HOME"] == "/opt/t" and call_env["FOO"] == "bar"

    argv, env = server_mod.launch(ws.bwrap_argv, ws.LAUNCHER_ENV, ["python", "job.py"], cwd="/scratch/j",
                                  netns="/proc/7/ns/net", binds=(), env=call_env)
    assert env == ws.LAUNCHER_ENV  # the process environment of the whole chain
    assert argv[0] == "/usr/bin/nsenter" and "/usr/bin/bwrap" in argv
    setenv = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv) if a == "--setenv"}
    assert argv.index("--clearenv") < argv.index("--setenv") < argv.index("--chdir")
    assert setenv == call_env  # all of it, and only inside the sandbox
    # Docker (the container is the sandbox): the call's environment is the process's, as before.
    plain_argv, plain_env = server_mod.launch(server_mod.plain_launcher, None, ["true"], cwd="/scratch", netns="",
                                              binds=(), env={"A": "1"})
    assert plain_argv == ["true"] and plain_env == {"A": "1"}


def test_a_guest_without_a_filter_for_its_arch_does_not_serve(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ws, "_guest_machine", lambda: "riscv64")
    seat = ws._WorkspaceSeat()
    seat.secret = SECRET
    with pytest.raises(ws._server._link.LinkNotServed, match="riscv64"):
        asyncio.run(seat.listen())
    assert seat.server is None


def test_every_launch_path_of_a_firecracker_seat_takes_the_fixed_environment(scratch: Path) -> None:
    seat = ws._WorkspaceSeat()
    assert seat.launcher_env == ws.LAUNCHER_ENV and seat.processes.launcher_env == ws.LAUNCHER_ENV
    # The egress forwarder's bubblewrap too: by absolute path, with the fixed environment.
    assert seat.networks.bwrap == ws.BWRAP_PATH and seat.networks.launch_env == ws.LAUNCHER_ENV


def test_an_exec_and_a_managed_process_reach_the_launcher_with_their_environment(
        scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run():
        seat, port = await _seat()
        ran, _ = await _call(port, {"type": "exec", "argv": ["sh", "-c", "echo $FOO"], "cwd": "job",
                                    "env": {"FOO": "from-request"}}, [])
        started, _ = await _call(port, {"type": "process", "action": "start", "name": "p", "argv": ["sleep", "5"],
                                        "cwd": "job"}, [])
        await seat.processes.entries["p"].process.stop(0.1)
        await seat.shutdown()
        return ran, started

    ran, started = asyncio.run(run())
    assert ran["stdout"] == "from-request\n" and started["type"] == "result"
    launched = scratch.launched  # type: ignore[attr-defined]
    assert launched[0]["env"]["FOO"] == "from-request"
    assert launched[1]["env"] is not None and "PYTHONUNBUFFERED" in launched[1]["env"]


def test_a_runs_first_call_names_the_descriptors_it_holds(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A booted guest's log shows bubblewrap closed the resolver file and the filter (8, 9) before the call ran."""
    lines: List[str] = []
    seat = ws._WorkspaceSeat()
    seat.log = lines.append  # type: ignore[assignment]
    from motet.core.seat import workspace_server as server_mod

    monkeypatch.setattr(server_mod, "_proc_table", lambda proc: {10: (1, "S", 10), 11: (10, "S", 10), 12: (11, "S", 10)})
    monkeypatch.setattr(ws.os, "listdir", lambda path: {"/proc/12/fd": ["0", "1", "2", "5"]}.get(path, []))
    seat._log_call_fds(10)
    assert lines == ["WORKSPACE_CALL_FDS pid=12 fds=5"]

    async def twice() -> None:
        calls: List[Any] = []
        monkeypatch.setattr(asyncio.get_running_loop(), "call_later", lambda delay, fn, *a: calls.append(a))
        seat.on_call_started(10)
        seat.on_call_started(20)
        assert calls == [(10,)]  # once a run

    asyncio.run(twice())


def _run_bpf(program: bytes, arch: int, nr: int) -> int:
    """A classic BPF interpreter for the instructions the filter uses, over a ``seccomp_data`` of (nr, arch)."""
    import struct

    data = struct.pack("<iI", nr, arch) + b"\0" * 56
    insns = [struct.unpack("<HBBI", program[i:i + 8]) for i in range(0, len(program), 8)]
    pc, acc = 0, 0
    while True:
        code, jt, jf, k = insns[pc]
        if code == 0x20:
            acc = struct.unpack_from("<I", data, k)[0]
            pc += 1
        elif code in (0x15, 0x35):
            taken = acc == k if code == 0x15 else acc >= k
            pc += 1 + (jt if taken else jf)
        elif code == 0x06:
            return k
        else:
            raise AssertionError(f"unexpected instruction {code:#x}")


def test_the_calls_seccomp_filter_denies_file_handles_on_every_arch_and_nothing_else() -> None:
    """``open_by_handle_at`` reaches any file of a filesystem a call sees (the guest's root disk through a bind):
    EPERM, on the guest's arch and its 32-bit companion, with the arch checked first."""
    import hashlib

    program = ws.call_seccomp_program()
    assert len(program) == 21 * 8
    assert hashlib.sha256(program).hexdigest() == "f1a725186bbd23d4c0ffbcca84c8662d4c9a0778dddb5227a830d6950696a955"
    allow, eperm = 0x7FFF0000, 0x00050001
    for arch, (name_to_handle, open_by_handle) in ws.HANDLE_SYSCALLS.items():
        assert _run_bpf(program, arch, name_to_handle) == eperm
        assert _run_bpf(program, arch, open_by_handle) == eperm
        for other in (0, 1, 56, 59, 221, 257):  # read, write, openat on arm64, execve, ...
            if other not in (name_to_handle, open_by_handle):
                assert _run_bpf(program, arch, other) == allow
    # The numbers mean other calls on other arches: the arch is checked before the number.
    assert _run_bpf(program, ws.AUDIT_ARCH_AARCH64, 303) == allow  # x86_64's name_to_handle_at, arm64's other
    assert _run_bpf(program, ws.AUDIT_ARCH_X86_64, 264) == allow
    # x32 (x86_64 with the x32 bit) and an arch the filter does not know: every call refused.
    assert _run_bpf(program, ws.AUDIT_ARCH_X86_64, ws.X32_SYSCALL_BIT + 304) == eperm
    assert _run_bpf(program, ws.AUDIT_ARCH_X86_64, ws.X32_SYSCALL_BIT + 1) == eperm
    assert _run_bpf(program, 0xC00000F3, 0) == eperm  # riscv64


def test_the_guest_denies_new_user_namespaces(tmp_path: Path) -> None:
    sysctl = tmp_path / "max_user_namespaces"
    sysctl.write_text("63000\n")
    assert ws.deny_user_namespaces(str(sysctl)) == "denied" and sysctl.read_text() == "0\n"
    assert ws.deny_user_namespaces(str(tmp_path / "absent" / "x")) == "absent"
    assert ws.deny_user_namespaces(str(tmp_path)).startswith("failed")  # a directory: cannot be written


def test_a_quiesce_freezes_the_workspaces_processes_until_the_next_lifes_first_proven_request(
        scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The wake payload (this life's secret) is served until the host saw the serving marker, and the marker endpoint
    takes any line: nothing of the workspace runs through a wake until the owner the host answered makes a request."""
    events: List[Any] = []
    monkeypatch.setattr(ws._server, "freeze_below", lambda root, **_: (events.append(("freeze", root)) or [41, 42], []))
    monkeypatch.setattr(ws._server, "thaw", lambda pids: (events.append(("thaw", list(pids))), len(pids))[1])
    monkeypatch.setattr(ws.os, "sync", lambda: events.append(("sync",)))

    async def run():
        seat, port = await _seat()
        await seat.quiesce()
        frozen = list(seat.frozen)
        # The next life: the socket stayed bound; a wrong secret thaws nothing.
        seat.secret = "next-life"
        await seat.listen()
        try:
            await _call(port, {"type": "read", "secret": "a-stale-life", "paths": []}, [])
        except (OSError, ValueError):
            pass
        before = list(events)
        await _call(port, {"type": "read", "secret": "next-life", "paths": []}, [])
        await _call(port, {"type": "read", "secret": "next-life", "paths": []}, [])
        await seat.shutdown()
        return frozen, before

    frozen, before = asyncio.run(run())
    assert frozen == [41, 42]
    assert before == [("freeze", os.getpid()), ("sync",)]  # frozen, then the volume synced; nothing thawed yet
    assert events[2:] == [("thaw", [41, 42])]  # once, at the first proven request


def test_the_freeze_tells_the_quiesce_what_it_had_to_kill(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ws._server, "freeze_below", lambda root, **_: ([41], [42]))
    assert asyncio.run(ws._WorkspaceSeat().before_snapshot()) == [42]


def test_frozen_processes_no_request_thawed_stay_on_the_list_and_the_cleared_wake_payload_thaws_them(
        scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A life with no request (an ensure with no exchange, a dead worker) must not leave processes stopped for good:
    the next quiesce keeps what the last froze (freeze_below passes over what is already stopped), and the host
    clearing the wake payload (resume.json answers 404) thaws them without any request."""
    rounds = iter([[41, 42], [43]])
    thawed: List[Any] = []
    monkeypatch.setattr(ws._server, "freeze_below", lambda root, **_: (next(rounds), []))
    monkeypatch.setattr(ws._server, "thaw", lambda pids: (thawed.append(list(pids)), len(pids))[1])
    looks = iter([False, False, True])  # served, served, cleared
    monkeypatch.setattr(ws, "resume_cleared_once", lambda url, timeout_s=1.0: next(looks))

    async def run():
        seat, _port = await _seat()
        await seat.quiesce()  # life 1 ends: 41, 42 frozen
        seat.secret = "life-2"
        await seat.listen()  # no request this life; the watch sees the payload still served ...
        await seat.quiesce()  # ... and is cancelled: life 2 ends, 43 frozen, 41 and 42 kept
        kept = list(seat.frozen)
        seat.secret = "life-3"
        await seat.listen()
        for _ in range(100):
            if thawed:
                break
            await asyncio.sleep(0.01)
        await seat.shutdown()
        return kept

    kept = asyncio.run(run())
    assert kept == [41, 42, 43]
    assert thawed == [[41, 42, 43]]


def test_a_request_refused_after_its_turn_still_thaws(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thawed: List[Any] = []
    monkeypatch.setattr(ws._server, "freeze_below", lambda root, **_: ([41], []))
    monkeypatch.setattr(ws._server, "thaw", lambda pids: (thawed.append(list(pids)), len(pids))[1])

    async def run():
        seat, port = await _seat()
        await seat.quiesce()
        seat.secret = "life-2"
        await seat.listen()
        # Refused once it has the turn: a delivered secret on a read.
        refused, _ = await _call(port, {"type": "read", "secret": "life-2", "paths": [],
                                        "delivered": [{"name": "x", "delivery": "env", "env": "X", "value": "v"}]}, [])
        await seat.shutdown()
        return refused

    refused = asyncio.run(run())
    assert refused["type"] == "error" and thawed == [[41]]


def test_a_quiesce_during_a_calls_spawn_starts_nothing_with_its_delivered_values(
        scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The review's race: an exec past its admission check, entering its network, when a quiesce runs."""
    seat = ws._WorkspaceSeat()
    seat.paused = True  # a quiesce began while this call entered its network
    given = seat.delivered.give(ws._server.parse_delivered([{"name": "db", "delivery": "env", "env": "PGPASSWORD",
                                                               "value": "v"}]))
    answer, outputs = asyncio.run(seat._exec({"argv": ["true"], "cwd": "job"}, [], None, given))
    seat.delivered.take_back(given)
    assert answer["type"] == "error" and "pausing" in answer["message"] and outputs == []
    assert scratch.launched == []  # type: ignore[attr-defined]


def test_freeze_below_waits_for_uninterruptible_io_and_kills_only_a_process_that_keeps_running(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import workspace_server as server_mod

    signals: List[Any] = []
    looks = [0]

    def table(_proc: str) -> Dict[int, Any]:
        looks[0] += 1
        stopped = {pid for pid, sig in signals if sig == server_mod.signal.SIGSTOP}
        killed = {pid for pid, sig in signals if sig == server_mod.signal.SIGKILL}
        rows = {}
        # 10: in uninterruptible I/O for its first looks, then stops; 11: never stops (it is killed); 12: stops at once.
        rows[10] = (1, "D" if looks[0] < 8 else ("T" if 10 in stopped else "S"), 10)
        if 11 not in killed:
            rows[11] = (1, "R", 11)
        rows[12] = (1, "T" if 12 in stopped else "S", 12)
        return rows

    monkeypatch.setattr(server_mod, "_proc_table", table)
    monkeypatch.setattr(server_mod.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(server_mod, "FREEZE_POLL_S", 0.01)
    stopped, killed = server_mod.freeze_below(1, running_wait_s=0.03, io_wait_s=1.0)
    assert killed == [11] and set(stopped) == {10, 12}


def test_every_call_and_managed_process_drops_the_dangerous_capabilities_and_keeps_what_installs_need(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dropped = [name for name, _number in ws.CALL_CAPS_DROPPED]
    assert dropped == [
        "CAP_DAC_READ_SEARCH", "CAP_NET_ADMIN", "CAP_NET_RAW", "CAP_NET_BROADCAST", "CAP_SYS_ADMIN", "CAP_SYS_MODULE", "CAP_SYS_RAWIO",
        "CAP_SYS_PTRACE", "CAP_SYS_PACCT", "CAP_SYS_BOOT", "CAP_SYS_TIME", "CAP_SYS_RESOURCE", "CAP_SYS_TTY_CONFIG",
        "CAP_MKNOD", "CAP_LEASE", "CAP_AUDIT_WRITE", "CAP_AUDIT_CONTROL", "CAP_SETFCAP", "CAP_SETPCAP",
        "CAP_LINUX_IMMUTABLE", "CAP_IPC_LOCK", "CAP_IPC_OWNER", "CAP_MAC_OVERRIDE", "CAP_MAC_ADMIN", "CAP_SYSLOG",
        "CAP_WAKE_ALARM", "CAP_BLOCK_SUSPEND", "CAP_AUDIT_READ", "CAP_PERFMON", "CAP_BPF", "CAP_CHECKPOINT_RESTORE",
    ]
    # CAP_DAC_READ_SEARCH is dropped: it is open_by_handle_at's (a file of the guest's root disk by handle).
    kept = {"CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FOWNER", "CAP_FSETID", "CAP_KILL", "CAP_SETGID", "CAP_SETUID",
            "CAP_NET_BIND_SERVICE", "CAP_SYS_CHROOT", "CAP_SYS_NICE"}
    assert not kept & set(dropped)
    assert len(dropped) + len(kept) == 41  # every capability up to CAP_CHECKPOINT_RESTORE is decided
    last = tmp_path / "cap_last_cap"
    last.write_text("40\n")
    monkeypatch.setattr(ws, "CAP_LAST_CAP_PATH", str(last))
    for netns, binds in (("", ()), ("/proc/7/ns/net", (("/run/x/ca.pem", "/run/ca.pem"),))):
        argv = ws.bwrap_argv(["true"], cwd="/scratch", netns=netns, binds=binds)
        drops = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--cap-drop"]
        assert drops == dropped and argv.index("--cap-drop") < argv.index("--chdir")
    # An older kernel: a capability it does not know is not named (bubblewrap would refuse it).
    last.write_text("37\n")
    drops = [a for a in ws.bwrap_argv(["true"], cwd="/scratch") if a.startswith("CAP_")]
    assert "CAP_BPF" not in drops and "CAP_AUDIT_READ" in drops and len(drops) == len(dropped) - 3
    # One launcher for every path: a managed process (an on_wake restart included) launches through it too.
    seat = ws._WorkspaceSeat()
    assert seat.launcher is ws.bwrap_argv and seat.processes.launcher is ws.bwrap_argv


@pytest.mark.skipif(not os.path.isdir("/proc/self/task"), reason="reads /proc (Linux)")
def test_freeze_below_stops_a_whole_process_tree_and_thaw_lets_it_run_again() -> None:
    import signal
    import subprocess
    import sys
    import time

    from motet.core.seat import workspace_server as server_mod

    parent = subprocess.Popen([sys.executable, "-c", (
        "import subprocess, time; subprocess.Popen(['sleep', '30']); time.sleep(30)")])
    try:
        deadline = time.monotonic() + 10
        while len(server_mod._below(server_mod._proc_table("/proc"), parent.pid)) < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        stopped, killed = server_mod.freeze_below(parent.pid)
        table = server_mod._proc_table("/proc")
        below = server_mod._below(table, parent.pid)
        assert below and set(stopped) == set(below) and killed == []
        assert all(table[pid][1] in ("T", "t") for pid in below)
        assert server_mod.thaw(stopped) == len(stopped)
        time.sleep(0.1)
        table = server_mod._proc_table("/proc")
        assert all(table[pid][1] not in ("T", "t") for pid in below if pid in table)
    finally:
        for pid in server_mod._below(server_mod._proc_table("/proc"), parent.pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        parent.kill()
        parent.wait()


def test_quiesce_syncs_the_volume(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The host stops a workspace after its quiesce and keeps only the volume, so the volume is synced first."""
    synced: List[int] = []
    monkeypatch.setattr(ws.os, "sync", lambda: synced.append(1))

    async def run():
        seat, _port = await _seat()
        return await seat.quiesce()

    assert asyncio.run(run()) == ""  # nothing for the quiesce marker beyond sockets_closed
    assert synced == [1]


def test_a_header_over_64_kib_is_read_and_one_over_the_limit_gets_a_reason(scratch: Path) -> None:
    """Review item 4: asyncio's default 64 KiB line limit refused any larger header (large
    exec stdin), and the owner saw only a closed link."""
    async def run():
        seat, port = await _seat()
        big, _ = await _call(port, {"type": "exec", "argv": ["true"], "cwd": ".", "pad": "x" * (300 << 10)}, [])
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=link_mod.client_context(SECRET))
        writer.write(b'{"type": "exec", "pad": "' + b"y" * (ws._server._link.STREAM_LIMIT + 1024) + b'"}\n')
        await writer.drain()
        too_big = json.loads(await reader.readline())
        writer.close()
        seat.server.close()
        return big, too_big

    big, too_big = asyncio.run(run())
    assert big["type"] == "result" and big["exit_code"] == 0
    assert too_big["type"] == "error" and "bad header" in too_big["message"]


def test_a_call_that_leaves_a_background_child_returns_and_the_link_stays_usable(scratch: Path) -> None:
    """Review item 7: a background child holding stdout wedged the link (busy until restart);
    now the call returns after a short grace, its process group killed, and the next call runs."""
    import time as _time

    async def run():
        seat, port = await _seat()
        t0 = _time.monotonic()
        left, _ = await _call(port, {"type": "exec", "argv": ["sh", "-c", "sleep 30 & echo started"], "cwd": ".", "timeout": 60}, [])
        first_s = _time.monotonic() - t0
        t0 = _time.monotonic()
        slow, _ = await _call(port, {"type": "exec", "argv": ["sh", "-c", "sleep 30 & sleep 30"], "cwd": ".", "timeout": 1}, [])
        timeout_s = _time.monotonic() - t0
        after, _ = await _call(port, {"type": "exec", "argv": ["echo", "next"], "cwd": "."}, [])
        seat.server.close()
        return left, first_s, slow, timeout_s, after

    left, first_s, slow, timeout_s, after = asyncio.run(run())
    assert left["exit_code"] == 0 and left["stdout"].strip() == "started" and first_s < 10
    assert slow["timed_out"] is True and timeout_s < 10
    assert after["type"] == "result" and after["stdout"].strip() == "next"


def test_output_past_the_cap_is_dropped_as_it_is_read(scratch: Path) -> None:
    async def run():
        seat, port = await _seat()
        answer, _ = await _call(port, {"type": "exec", "argv": ["sh", "-c", "head -c 3000000 /dev/zero | tr '\\\\0' x"], "cwd": ".", "max_output_bytes": 1000}, [])
        seat.server.close()
        return answer

    answer = asyncio.run(run())
    assert answer["stdout_truncated"] is True and len(answer["stdout"]) == 1000


def test_file_transfer_never_follows_a_link_out_of_scratch(scratch: Path, tmp_path: Path) -> None:
    """Review item 10: paths were checked as text, so a link planted inside scratch was followed:
    on Firecracker the seat reads and writes as guest root outside bubblewrap."""
    import os

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("host secret")
    (scratch / "out").mkdir(exist_ok=True)
    os.symlink(outside / "secret.txt", scratch / "out" / "leak.txt")
    os.symlink(outside, scratch / "linkdir")
    (scratch / "out" / "fine.txt").write_text("ok")

    async def run():
        seat, port = await _seat()
        read, got = await _call(port, {"type": "read", "paths": ["out/leak.txt", "out/fine.txt"]}, [])
        written, _ = await _call(port, {"type": "exec", "argv": ["true"], "cwd": "."}, [("linkdir/planted.txt", b"x")])
        outs, collected = await _call(port, {"type": "exec", "argv": ["true"], "cwd": ".", "output_dir": "out"}, [])
        seat.server.close()
        return read, got, written, collected

    read, got, written, collected = asyncio.run(run())
    assert read["missing"] == ["out/leak.txt"] and [p for p, _ in got] == ["out/fine.txt"]
    assert written["type"] == "error" and not (outside / "planted.txt").exists()
    assert [p for p, _ in collected] == ["out/fine.txt"]


def test_a_read_and_an_output_collection_stop_at_their_total_cap(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review item 14: reads and output collection had no total cap; every file is held in memory."""
    monkeypatch.setattr(ws._server, "TRANSFER_TOTAL_CAP", 1500)
    (scratch / "out").mkdir(exist_ok=True)
    for name in ("a.bin", "b.bin", "c.bin"):
        (scratch / "out" / name).write_bytes(b"x" * 1000)

    async def run():
        seat, port = await _seat()
        read, got = await _call(port, {"type": "read", "paths": ["out/a.bin", "out/b.bin", "out/c.bin"]}, [])
        ran, collected = await _call(port, {"type": "exec", "argv": ["true"], "cwd": ".", "output_dir": "out"}, [])
        seat.server.close()
        return read, got, ran, collected

    read, got, ran, collected = asyncio.run(run())
    assert [p for p, _ in got] == ["out/a.bin"] and read["over_cap"] == ["out/b.bin", "out/c.bin"]
    assert len(collected) == 1 and ran["outputs_truncated"] is True
