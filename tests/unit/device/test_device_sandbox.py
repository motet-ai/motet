"""
Motet - Device sandbox tests: the profile, the bwrap arguments, the seccomp filter, the refusals and a live probe

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    What ``motet_device.sandbox`` builds and refuses, on any machine:

    - the paths of a command: the shared folders and the call's temp
      writable, the system paths and ``exec_read`` readable, ``~/.motet`` and
      the device home protected, existing ``.git/hooks`` and ``.git/config``
      read-only;
    - the Seatbelt profile: every path a ``-D`` parameter, denials after the
      allows, the network denied;
    - the ``bwrap`` arguments: namespaces, binds in order, the protected
      folders replaced by read-only empties, the seccomp fd;
    - the seccomp program, run on a small BPF interpreter: AF_UNIX sockets
      pass, other families and io_uring are refused, as is a foreign
      architecture or the x32 ABI;
    - refusals with their cause: Windows without ``exec_unsandboxed``, a
      missing ``sandbox-exec`` or ``bwrap``, a sandbox that does not start
      (and is tried again at the next call); ``exec_unsandboxed`` runs the
      command and ``describe`` warns of it.

    Where this machine's sandbox starts, a live probe shows a command cannot
    read the device key or anything outside its folders, cannot write
    outside a shared folder or into ``.git/hooks``, cannot reach the
    network, and can still run git and a test runner in a shared folder.

Dependencies:
    - motet_device.sandbox / leaves / runtime / config
    - motet_sdk.link.device_home: exec_warnings
    - tests.fixtures.device_exec: whether the sandbox starts here

Usage:
    pytest tests/unit/device/test_device_sandbox.py -q

Notes:
    - The live probe skips with the sandbox's own reason where it does not
      start (a CI runner without bwrap, or with AppArmor's user-namespace
      restriction).
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import struct
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from motet_device import network, sandbox
from motet_device.config import DeviceConfig, Refused
from motet_device.leaves import run_leaf
from motet_device.runtime import DeviceRuntime
from motet_sdk.link import noise
from motet_sdk.link.device_home import NETWORK_LOCAL_WARNING, UNSANDBOXED_WARNING, devices_root, exec_warnings
from tests.fixtures.device_exec import exec_config, needs_sandbox

PRINT_HI = shlex.join([sys.executable, "-c", "print('hi')"])


@pytest.fixture()
def shared(tmp_path: Path) -> Path:
    folder = tmp_path / "shared"
    folder.mkdir()
    return folder.resolve()


@pytest.fixture()
def fresh_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forget that a sandbox started in this process, so the next call tries again."""
    monkeypatch.setattr(sandbox, "_probed_ok", False)


# --- the paths of a command ---


def test_a_command_writes_only_its_folders_and_temp_and_never_reaches_the_device_home(shared: Path,
                                                                                       tmp_path: Path) -> None:
    home = tmp_path / "device-home"
    toolchain = tmp_path / "toolchain"
    toolchain.mkdir()
    for repo in (shared, shared / "child"):
        (repo / ".git" / "hooks").mkdir(parents=True)
        (repo / ".git" / "config").write_text("[core]\n")
    (shared / "child" / "deep" / "deeper").mkdir(parents=True)
    config = DeviceConfig(folders=(shared,), exec=True, exec_read=(toolchain,), home=home)
    for system in ("Darwin", "Linux"):
        paths = sandbox.command_paths(config, cwd=shared, temp="/tmp/call", system=system)
        assert paths.writable == (str(shared), "/tmp/call")
        assert str(toolchain.resolve()) in paths.readable and "/usr" in paths.readable
        assert paths.protected == (os.path.realpath(devices_root().parent), os.path.realpath(home))
        assert {str(shared / ".git/hooks"), str(shared / ".git/config"), str(shared / "child/.git/hooks"),
                str(shared / "child/.git/config")} <= set(paths.read_only)
        assert all(p.startswith(str(shared)) for p in paths.read_only)  # nothing read-only outside a writable folder
    assert "/System" in sandbox.command_paths(config, cwd=shared, temp=None, system="Darwin").readable
    assert "/lib" in sandbox.command_paths(config, cwd=shared, temp=None, system="Linux").readable


def test_shell_startup_files_in_a_shared_home_are_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = (tmp_path / "home").resolve()
    home.mkdir()
    (home / ".bashrc").write_text("")
    monkeypatch.setenv("HOME", str(home))
    config = DeviceConfig(folders=(home,), exec=True)
    darwin = sandbox.command_paths(config, cwd=home, temp=None, system="Darwin").read_only
    linux = sandbox.command_paths(config, cwd=home, temp=None, system="Linux").read_only
    # Seatbelt also refuses creating one; a bind mount can only cover a file that exists.
    assert str(home / ".bashrc") in linux and str(home / ".zshrc") not in linux
    assert {str(home / ".bashrc"), str(home / ".zshrc")} <= set(darwin)


# --- macOS: the Seatbelt profile ---


def test_the_seatbelt_profile_names_paths_only_as_parameters_and_denies_last() -> None:
    paths = sandbox.Paths(readable=("/usr", "/Users/a/.pyenv"), writable=('/Users/a/my "proj"',),
                          read_only=('/Users/a/my "proj"/.git/hooks',), protected=("/Users/a/.motet",))
    profile, params = sandbox.seatbelt_profile(paths)
    assert '"proj"' not in profile and "/Users/a" not in profile  # never quoted into the profile's text
    assert params == ["-D", "READ0=/usr", "-D", "READ1=/Users/a/.pyenv", "-D", 'WRITE0=/Users/a/my "proj"',
                      "-D", 'READONLY0=/Users/a/my "proj"/.git/hooks', "-D", "PROTECTED0=/Users/a/.motet"]
    lines = profile.splitlines()
    assert lines[:2] == ["(version 1)", "(deny default)"] and "(deny network*)" in lines
    allow_write = next(i for i, line in enumerate(lines) if line.startswith("(allow file-read* file-write* (subpath"))
    deny_write = next(i for i, line in enumerate(lines) if line.startswith("(deny file-write*"))
    deny_all = next(i for i, line in enumerate(lines) if line.startswith("(deny file-read* file-write*"))
    assert allow_write < deny_write < deny_all  # the later rule wins
    assert "network-outbound" not in profile  # no hosts listed: no way out at all


def test_with_hosts_listed_seatbelt_allows_only_the_proxys_port() -> None:
    profile, _ = sandbox.seatbelt_profile(sandbox.Paths((), (), (), ()), proxy_port=50123)
    lines = profile.splitlines()
    allowed = [line for line in lines if line.startswith("(allow network")]
    assert allowed == ['(allow network-outbound (remote ip "localhost:50123"))']
    assert lines.index("(deny network*)") < lines.index(allowed[0])  # after the deny, so it wins for that port


# --- Linux: bwrap and seccomp ---


def test_bwrap_unshares_everything_and_binds_in_order(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    (shared / ".motet").mkdir(parents=True)
    paths = sandbox.Paths(readable=("/usr", "/opt/tools"), writable=(str(shared),),
                          read_only=(str(shared / ".git/hooks"),), protected=(str(shared / ".motet"), "/nowhere"))
    args = sandbox.bwrap_args(paths, cwd=shared, seccomp_fd=7)
    for flag in ("--die-with-parent", "--new-session", "--unshare-user", "--unshare-pid", "--unshare-net"):
        assert flag in args
    assert args.index("/opt/tools") < args.index(str(shared)) < args.index(str(shared / ".git/hooks"))
    assert args[args.index("--bind-try") + 1] == str(shared)
    hidden = args.index(str(shared / ".motet"))
    assert args[hidden - 1] == "--tmpfs" and args[hidden + 1:hidden + 3] == ["--remount-ro", str(shared / ".motet")]
    assert "/nowhere" not in args  # a protected path no mount reaches needs nothing
    assert args[-6:] == ["--remount-ro", "/", "--chdir", str(shared), "--seccomp", "7"]
    assert "--bind" not in args  # no proxy socket without listed hosts
    with_proxy = sandbox.bwrap_args(paths, cwd=shared, seccomp_fd=7, proxy_socket="/tmp/motet-net-x/proxy.sock")
    bind = with_proxy.index("--bind")
    assert with_proxy[bind:bind + 3] == ["--bind", "/tmp/motet-net-x/proxy.sock", sandbox.SANDBOX_PROXY_SOCKET]
    assert with_proxy.index("/tmp") < bind  # mounted after the tmpfs it could otherwise land under
    assert "--unshare-net" in with_proxy  # the command's own network namespace either way


def _run_bpf(program: bytes, *, arch: int, nr: int, arg0: int = 0) -> int:
    """Run a classic BPF seccomp program on one syscall; returns its verdict."""
    data = struct.pack("<IIQ6Q", nr, arch, 0, arg0, 0, 0, 0, 0, 0)
    code = [struct.unpack("<HBBI", program[i:i + 8]) for i in range(0, len(program), 8)]
    pc, acc = 0, 0
    while True:
        op, jt, jf, k = code[pc]
        if op == 0x20:  # ld [k]
            acc = struct.unpack_from("<I", data, k)[0]
            pc += 1
        elif op == 0x15:  # jeq #k
            pc += 1 + (jt if acc == k else jf)
        elif op == 0x45:  # jset #k
            pc += 1 + (jt if acc & k else jf)
        elif op == 0x06:  # ret #k
            return k
        else:
            raise AssertionError(f"unexpected BPF op {op:#x}")


@pytest.mark.parametrize("machine,arch,socket_nr,read_nr", [("x86_64", 0xC000003E, 41, 0), ("aarch64", 0xC00000B7, 198, 63)])
def test_the_seccomp_filter_lets_only_unix_sockets_through(machine: str, arch: int, socket_nr: int, read_nr: int) -> None:
    program = sandbox.seccomp_filter(machine)
    allow, eperm, eafnosupport = 0x7FFF0000, 0x00050001, 0x00050000 | 97
    assert _run_bpf(program, arch=arch, nr=read_nr) == allow
    assert _run_bpf(program, arch=arch, nr=socket_nr, arg0=1) == allow  # AF_UNIX
    for family in (2, 10, 16, 17):  # AF_INET, AF_INET6, AF_NETLINK, AF_PACKET
        assert _run_bpf(program, arch=arch, nr=socket_nr, arg0=family) == eafnosupport
    for io_uring in (425, 426, 427):
        assert _run_bpf(program, arch=arch, nr=io_uring) == eperm
    assert _run_bpf(program, arch=0x40000003, nr=read_nr) == eperm  # i386 syscalls on the same kernel
    if machine == "x86_64":
        assert _run_bpf(program, arch=arch, nr=0x40000000 | socket_nr, arg0=2) == eperm  # the x32 ABI
    # With hosts listed, IPv4 and IPv6 sockets pass too (the namespace has only its loopback, where the relay is).
    inet = sandbox.seccomp_filter(machine, inet=True)
    for family in (1, 2, 10):
        assert _run_bpf(inet, arch=arch, nr=socket_nr, arg0=family) == allow
    for family in (16, 17):
        assert _run_bpf(inet, arch=arch, nr=socket_nr, arg0=family) == eafnosupport
    assert _run_bpf(inet, arch=arch, nr=425) == eperm


def test_a_machine_without_a_seccomp_filter_is_refused() -> None:
    with pytest.raises(Refused, match="not sandboxed on riscv64"):
        sandbox.seccomp_filter("riscv64")


# --- refusals ---


async def test_windows_refuses_commands_unless_the_person_opts_out_of_the_sandbox(
        shared: Path, monkeypatch: pytest.MonkeyPatch, fresh_probe: None) -> None:
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Windows")
    with pytest.raises(Refused, match="not sandboxed on Windows; exec_unsandboxed"):
        await run_leaf("device_shell", {"command": PRINT_HI}, DeviceConfig(folders=(shared,), exec=True))
    unsandboxed = DeviceConfig(folders=(shared,), exec=True, exec_unsandboxed=True)
    ran = await run_leaf("device_shell", {"command": PRINT_HI}, unsandboxed)
    assert ran["exit_code"] == 0 and ran["stdout"].strip() == "hi"
    # Windows has no process groups: a timeout stops the command's own process.
    monkeypatch.delattr(os, "killpg")
    monkeypatch.delattr(os, "getpgid")
    slow = await run_leaf("device_shell", {"command": shlex.join([sys.executable, "-c", "import time; time.sleep(30)"]),
                                        "timeout_seconds": 0.5}, unsandboxed)
    assert slow["timed_out"] is True


async def test_a_missing_sandbox_refuses_with_the_cause(shared: Path, monkeypatch: pytest.MonkeyPatch,
                                                        fresh_probe: None) -> None:
    config = DeviceConfig(folders=(shared,), exec=True)
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    with pytest.raises(Refused, match="bwrap .bubblewrap. is not installed"):
        await run_leaf("device_shell", {"command": PRINT_HI}, config)
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sandbox, "SANDBOX_EXEC", str(shared / "no-sandbox-exec"))
    with pytest.raises(Refused, match="no-sandbox-exec is missing"):
        await run_leaf("device_shell", {"command": PRINT_HI}, config)


async def test_a_sandbox_that_does_not_start_refuses_and_is_tried_again(
        shared: Path, monkeypatch: pytest.MonkeyPatch, fresh_probe: None) -> None:
    fails = [sys.executable, "-c", "import sys; sys.stderr.write('bwrap: setting up uid map: Permission denied'); sys.exit(1)"]
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox, "_wrap", lambda kind, argv, paths, cwd, env, proxy: sandbox.Launch(argv=fails, env=env))
    config = DeviceConfig(folders=(shared,), exec=True)
    with pytest.raises(Refused, match="the bwrap sandbox does not start on this device: bwrap: setting up uid map"):
        await run_leaf("device_shell", {"command": PRINT_HI}, config)
    assert not sandbox._probed_ok  # a failure is not remembered: a fixed install works at the next call
    monkeypatch.setattr(sandbox, "_wrap",
                        lambda kind, argv, paths, cwd, env, proxy: sandbox.Launch(argv=list(argv), env=env))
    assert await sandbox.problem(config) is None and sandbox._probed_ok


async def test_describe_warns_when_commands_run_unsandboxed_or_are_refused(monkeypatch: pytest.MonkeyPatch,
                                                                          fresh_probe: None) -> None:
    keys = noise.KeyPair.generate()

    async def warnings(config: DeviceConfig) -> List[str]:
        runtime = DeviceRuntime(config=config, keys=keys, device_id="d", broker_public=keys.public,
                                connect=None)  # type: ignore[arg-type]
        return (await runtime._describe({}))["warnings"]

    assert await warnings(DeviceConfig()) == []
    assert await warnings(DeviceConfig(exec=True, exec_unsandboxed=True)) == [UNSANDBOXED_WARNING]
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Windows")  # the one platform module: the runtime's too
    assert await warnings(DeviceConfig(exec=True)) == exec_warnings({"exec": True}, "Windows")
    assert exec_warnings({"exec": True}, "Darwin") == [] and exec_warnings({"exec": False}, "Windows") == []
    local = {"exec": True, "exec_network_hosts": ["192.168.1.10"], "exec_network_local": True}
    assert exec_warnings(local, "Linux") == [NETWORK_LOCAL_WARNING]
    assert exec_warnings({**local, "exec_network_hosts": []}, "Linux") == []  # nothing listed: nothing reachable
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sandbox, "_probed_ok", True)
    assert await warnings(DeviceConfig(exec=True, exec_network_hosts=("192.168.1.10",), exec_network_local=True)) == [
        NETWORK_LOCAL_WARNING]


# --- the network proxy ---


def test_the_proxy_variables_point_every_client_at_it() -> None:
    env = sandbox.proxy_environment(3128)
    assert env["HTTPS_PROXY"] == env["https_proxy"] == env["HTTP_PROXY"] == "http://127.0.0.1:3128"
    assert env["ALL_PROXY"] == env["all_proxy"] == "socks5h://127.0.0.1:3128"  # names resolved by the proxy


def test_under_bwrap_the_command_starts_behind_the_relay(shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(sandbox.platform, "machine", lambda: "x86_64")
    paths = sandbox.Paths((), (str(shared),), (), ())
    launch = sandbox._wrap("bwrap", ["git", "ls-remote", "https://github.com/x/y"], paths, cwd=shared, env={},
                           proxy=network.Proxy(unix_socket="/tmp/motet-net-x/proxy.sock"))
    try:
        command = launch.argv[launch.argv.index("--") + 1:]
        assert command[:2] == ["/bin/sh", "-c"] and command[3:] == ["motet-network", "git", "ls-remote",
                                                                     "https://github.com/x/y"]
        assert "/usr/bin/socat TCP4-LISTEN:3128,bind=127.0.0.1" in command[2] and 'exec "$@"' in command[2]
        assert launch.env["HTTPS_PROXY"] == "http://127.0.0.1:3128"
    finally:
        os.close(launch.pass_fds[0])


async def test_listed_hosts_without_socat_on_linux_are_refused_with_the_cause(
        shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    config = DeviceConfig(folders=(shared,), exec=True, exec_network_hosts=("github.com",))
    with pytest.raises(Refused, match="exec_network_hosts needs socat on Linux"):
        async with sandbox.sandboxed(["true"], cwd=shared, config=config):
            pass
    assert "needs socat" in (await sandbox.problem(config) or "")  # describe and status say so before a call


async def test_a_proxy_that_does_not_start_refuses_the_call(shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_listener(*args: Any, **kwargs: Any) -> None:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(network.asyncio, "start_server", no_listener)
    monkeypatch.setattr(network.asyncio, "start_unix_server", no_listener)
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Darwin")
    config = DeviceConfig(folders=(shared,), exec=True, exec_network_hosts=("github.com",))
    with pytest.raises(Refused, match="network proxy did not start .*Too many open files"):
        async with sandbox.sandboxed(["true"], cwd=shared, config=config):
            pass


# --- the live probe ---


async def _sh(script: str, config: DeviceConfig) -> Dict[str, Any]:
    return await run_leaf("device_shell", {"command": script, "timeout_seconds": 60}, config)


def _git_read() -> Tuple[Path, ...]:
    """The person's git settings, as ``configure`` offers them: git refuses to start when it cannot read them."""
    return tuple(p for p in (Path.home() / ".gitconfig", Path.home() / ".config" / "git") if p.exists())


@needs_sandbox
async def test_a_sandboxed_command_stays_in_its_folders_and_off_the_network(shared: Path, tmp_path: Path) -> None:
    home = shared / "device-home"  # even inside a shared folder, the device home is out of reach
    home.mkdir()
    (home / "device.key").write_bytes(b"k" * 32)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside")
    config = exec_config(folders=(shared,), home=home)
    python = sys.executable

    denied = {
        "read the device key": f"cat {home}/device.key",
        "write the device home": f"echo x > {home}/planted",
        "read outside the folders": f"cat {outside}/secret.txt",
        "write outside the folders": f"echo x > {outside}/planted",
        "list ~/.motet": f"ls {devices_root().parent}",
        "reach the network": f"{python} -c \"import socket; socket.create_connection(('1.1.1.1', 80), 3)\"",
    }
    for what, script in denied.items():
        ran = await _sh(script, config)
        assert ran["exit_code"] != 0, f"a sandboxed command could {what}: {ran}"
    assert not (outside / "planted").exists() and not (home / "planted").exists()

    wrote = await _sh('echo hi > note.txt && echo t > "$TMPDIR/t" && cat note.txt "$TMPDIR/t"', config)
    assert wrote["exit_code"] == 0 and wrote["stdout"].split() == ["hi", "t"]


@needs_sandbox
@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_git_and_a_test_runner_work_in_a_shared_folder_and_git_hooks_stay_read_only(shared: Path) -> None:
    config = exec_config(folders=(shared,), exec_read=_git_read())
    made = await _sh("git init -q repo && cd repo && git -c user.name=p -c user.email=p@example.com "
                     "commit -q --allow-empty -m first && git log --oneline | wc -l", config)
    assert made["exit_code"] == 0 and made["stdout"].strip() == "1", made
    # The repository exists now, so the next command cannot change its hooks or its config.
    for target in ("repo/.git/hooks/pre-commit", "repo/.git/config"):
        ran = await _sh(f"echo planted >> {target}", config)
        assert ran["exit_code"] != 0, ran
    assert "planted" not in (shared / "repo/.git/config").read_text()
    status = await _sh("cd repo && git status --porcelain && echo clean", config)
    assert status["exit_code"] == 0 and status["stdout"].strip() == "clean", status

    (shared / "test_probe.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    pytest_command = shlex.join([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_probe.py"])
    tested = await run_leaf("device_shell", {"command": pytest_command, "timeout_seconds": 120}, config)
    assert tested["exit_code"] == 0 and "1 passed" in tested["stdout"], tested


@needs_sandbox
async def test_a_sandboxed_command_reaches_a_listed_host_only_through_the_proxy(shared: Path) -> None:
    async def answer(reader: Any, writer: Any) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: close\r\n\r\nreached")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    fetch = shlex.join([sys.executable, "-c",
                        "import os, urllib.request as u; "
                        "o = u.build_opener(u.ProxyHandler({'http': os.environ['http_proxy']})); "
                        f"print(o.open('http://127.0.0.1:{port}/', timeout=10).read().decode())"])
    try:
        local = exec_config(folders=(shared,), exec_network_hosts=("127.0.0.1",), exec_network_local=True)
        reached = await run_leaf("device_shell", {"command": fetch, "timeout_seconds": 60}, local)
        assert reached["exit_code"] == 0 and reached["stdout"].strip() == "reached", reached
        for config in (exec_config(folders=(shared,), exec_network_hosts=("github.com",), exec_network_local=True),
                       exec_config(folders=(shared,), exec_network_hosts=("127.0.0.1",))):
            refused = await run_leaf("device_shell", {"command": fetch, "timeout_seconds": 60}, config)
            assert refused["exit_code"] != 0 and "403" in refused["stderr"], refused
        # The command's own exit code comes back through the proxy's setup.
        failed = await run_leaf("device_shell", {"command": "exit 3"}, local)
        assert failed["exit_code"] == 3, failed
    finally:
        server.close()
