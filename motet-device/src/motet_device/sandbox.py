"""
Motet - Device command sandbox: the OS sandbox every command the device runs starts in

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    The boundary around a command the device runs for an agent. The device
    builds it for every command, whatever the platform sent:

    - **writes** go only to the shared folders and a temp folder for the
      call (``TMPDIR``);
    - **reads** cover the shared folders, the system paths a program needs
      (``SYSTEM_READ_DARWIN`` / ``SYSTEM_READ_LINUX``) and what the person
      lists in ``exec_read``;
    - **protected paths** can be neither read nor written: ``~/.motet``
      (the CLI's sign-in and every device home, with its private key) and
      the device's own home. Inside a writable folder, ``.git/hooks``,
      ``.git/config`` and the person's shell startup files can be read but
      not written;
    - **the network is off,** unless the person lists hosts in
      ``exec_network_hosts``: then the command reaches only the call's
      proxy (``motet_device.network``), which allows only those hosts, and
      ``HTTP_PROXY``, ``HTTPS_PROXY`` and ``ALL_PROXY`` (and their
      lowercase forms) point at it.

    On macOS that is a Seatbelt profile generated per call and run with
    ``sandbox-exec``; on Linux, ``bwrap`` with only the readable paths
    mounted, the shared folders bound read-write, a tmpfs ``/tmp``, new
    user, pid and network namespaces, and a seccomp filter that refuses
    sockets other than Unix sockets and ``io_uring``. With hosts listed,
    Seatbelt allows a connection to the proxy's port on 127.0.0.1 alone;
    under ``bwrap`` the proxy's Unix socket is bind-mounted in, ``socat``
    relays 127.0.0.1:``SANDBOX_PROXY_PORT`` inside the command's network
    namespace to it, and the seccomp filter also lets IPv4 and IPv6
    sockets through (that namespace has nothing but its own loopback). On any other OS a
    command is refused unless the person set ``exec_unsandboxed``, which
    runs it without a sandbox on any OS. A sandbox that is missing or does
    not start refuses the call with the cause; nothing falls back to
    running unsandboxed.

Dependencies:
    - motet_device.config: the allowlists (``DeviceConfig``) and ``Refused``
    - motet_device.network: the call's proxy (``serving``) when hosts are listed
    - motet_sdk.link.device_home: ``devices_root`` (the protected folder),
      ``SANDBOXED_SYSTEMS``, ``no_sandbox_refusal`` and ``path_under``
    - asyncio / os / struct / tempfile (stdlib): the probe, the seccomp pipe,
      the BPF program and the call's temp folder

Usage:
    from motet_device.sandbox import sandboxed

    async with sandboxed(["git", "status"], cwd=Path("/Users/alice/proj"), config=config) as launch:
        process = await asyncio.create_subprocess_exec(*launch.argv, env=launch.env, pass_fds=launch.pass_fds, ...)
        ...

Notes:
    - ``problem`` probes the sandbox (a trivial command inside it) until one
      starts, one probe at a time, and remembers only success, so a fixed
      install is picked up at the next call. The leaf refuses with its text;
      ``describe`` reports it as a warning.
    - The per-call filesystem work (the paths, the temp folder and its
      removal) runs in a thread, off the loop that serves the link.
    - The paths are real paths (symlinks resolved), which is what Seatbelt
      matches and where a bind mount lands.
    - The Seatbelt profile passes every path as a ``-D`` parameter, so a
      path is never quoted into the profile's text. Denials come last and
      win over the allows. ``file-read-metadata`` is allowed everywhere
      (``stat`` of a path, not its contents or a folder's listing); a file
      outside the reads fails with ``Operation not permitted``, so git, for
      one, needs ``~/.gitconfig`` in ``exec_read``.
    - xcrun (``/usr/bin/git`` and the other Xcode shims) keeps a lookup
      cache in the per-user temp folder; the profile lets it read and write
      only its ``xcrun_db`` files there, or each shim call takes seconds.
    - The read-only paths inside a writable folder are ``.git/hooks`` and
      ``.git/config`` of the repositories that exist when the call starts
      (each shared folder, its direct children and the working directory's
      parents), so ``git init`` and ``git clone`` still work, and the shell
      startup files (on macOS also those not created yet; a bind mount
      needs an existing file).
    - Under ``bwrap`` the command runs in a new session inside a pid
      namespace; killing ``bwrap`` (the process the device started) ends
      everything in it, the ``socat`` relay included.
    - With hosts listed on Linux, ``socat`` must be installed; without it
      the call is refused with that cause. The relay is listening before
      the command starts, or the command does not start (exit code 125,
      with the reason on stderr).
"""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import struct
import tempfile
import weakref
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Dict, List, Optional, Sequence, Tuple

from motet_device import network
from motet_device.config import DeviceConfig, Refused
from motet_sdk.link.device_home import SANDBOXED_SYSTEMS, devices_root, no_sandbox_refusal, path_under

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# Under bwrap: where the proxy's Unix socket is mounted, and the loopback port socat relays to it.
SANDBOX_PROXY_SOCKET = "/run/motet-proxy.sock"
SANDBOX_PROXY_PORT = 3128
# Run by sh inside bwrap before the command: the relay, then wait until it listens (its row in /proc/net/tcp).
NETWORK_RELAY = """{socat} TCP4-LISTEN:{port},bind=127.0.0.1,fork,reuseaddr,backlog=4096 UNIX-CONNECT:{socket} >/dev/null &
relay=$!
until grep -qs '0100007F:{port:04X} 00000000:0000 0A' /proc/net/tcp; do
  kill -0 "$relay" 2>/dev/null || {{ echo 'motet-device: the network relay (socat) did not start' >&2; exit 125; }}
  sleep 0.005
done
exec "$@"
"""
PROBE_TIMEOUT_SECONDS = 10.0
SYSTEM_READ_DARWIN = (
    "/usr", "/bin", "/sbin", "/System", "/Library", "/opt",
    "/private/etc", "/private/var/db/timezone", "/private/var/db/xcode_select_link", "/private/var/select", "/dev",
)
SYSTEM_READ_LINUX = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/opt", "/nix", "/sys")
# Files a shell or login reads at start; a command can read them in a shared folder but never change them.
SHELL_STARTUP_FILES = (
    ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".profile",
    ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout", ".config/fish",
)
GIT_PROTECTED = (".git/hooks", ".git/config")

# Seatbelt: what every command needs (process, sysctl, the user lookup and temp-folder services, ptys).
SEATBELT_BASE = """(version 1)
(deny default)
(allow process-exec process-fork)
(allow signal (target same-sandbox))
(allow process-info* (target same-sandbox))
(allow sysctl-read)
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo") (global-name "com.apple.bsd.dirhelper"))
(allow ipc-posix-sem)
(allow pseudo-tty)
(allow file-read-metadata)
(allow file-read* (literal "/"))
(allow file-read* file-write-data file-ioctl
  (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") (literal "/dev/ptmx") (regex #"^/dev/fd/")
  (regex #"^/dev/ttys[0-9]+$"))
(allow file-read* file-write* (regex #"^/private/var/folders/[^/]+/[^/]+/T/xcrun_db"))
(deny network*)
"""

# Linux seccomp (classic BPF over struct seccomp_data): syscall numbers and the values the kernel defines.
_SECCOMP_ARCH = {
    # machine: (AUDIT_ARCH_*, socket, socketpair)
    "x86_64": (0xC000003E, 41, 53),
    "aarch64": (0xC00000B7, 198, 199),
}
_IO_URING = (425, 426, 427)  # io_uring_setup, io_uring_enter, io_uring_register: the same on both
_X32_SYSCALL_BIT = 0x40000000
_AF_UNIX, _AF_INET, _AF_INET6 = 1, 2, 10
_EPERM, _EAFNOSUPPORT = 1, 97
_RET_ALLOW, _RET_ERRNO = 0x7FFF0000, 0x00050000
_LD_ABS, _JEQ, _JSET, _RET = 0x20, 0x15, 0x45, 0x06

# Whether a trivial command started in this process's sandbox; a failure is not kept, so a fixed install works next call.
_probed_ok = False
_probe_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


@dataclass(frozen=True)
class Launch:
    """How to start one command: its argv (the sandbox's, wrapping the command's), environment and inherited fds
    (``sandboxed`` closes them when the command is done)."""

    argv: List[str]
    env: Dict[str, str]
    pass_fds: Tuple[int, ...] = ()


@dataclass(frozen=True)
class Paths:
    """What a command may reach: real paths, each kind in the order it is applied."""

    readable: Tuple[str, ...]
    writable: Tuple[str, ...]
    read_only: Tuple[str, ...]  # inside writable, readable but never written
    protected: Tuple[str, ...]  # neither read nor written


def _real(path: object) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def command_paths(config: DeviceConfig, *, cwd: Path, temp: Optional[str], system: str) -> Paths:
    """The readable, writable, read-only and protected paths of one command on ``system``."""
    system_read: Tuple[str, ...]
    if system == "Darwin":
        # The Xcode or command line tools xcode-select picked.
        system_read = (*SYSTEM_READ_DARWIN, os.path.realpath("/private/var/db/xcode_select_link"))
    else:
        system_read = SYSTEM_READ_LINUX
    readable = tuple(dict.fromkeys([*system_read, *config.readable_extra()]))
    writable = tuple(dict.fromkeys([*config.shared_folders(), *([temp] if temp else [])]))
    protected = tuple(dict.fromkeys(_real(p) for p in (devices_root().parent, config.home) if p is not None))
    home = _real("~")
    # Seatbelt can refuse a file that does not exist yet; a bind mount needs one that does.
    startup = [p for p in (os.path.join(home, name) for name in SHELL_STARTUP_FILES)
               if system == "Darwin" or os.path.lexists(p)]
    git = [p for p in _git_paths(writable, _real(cwd)) if os.path.lexists(p)]
    # Real paths: a symlinked dotfile is protected where it lives, and a bind mount never lands on a link.
    read_only = tuple(p for p in dict.fromkeys(_real(p) for p in (*startup, *git)) if path_under(p, writable))
    return Paths(readable=readable, writable=writable, read_only=read_only, protected=protected)


def _git_paths(writable: Sequence[str], cwd: str) -> List[str]:
    """``.git/hooks`` and ``.git/config`` of each shared folder, its direct children and the working directory's parents."""
    repos: List[str] = []
    for root in writable:
        repos.append(root)
        try:
            repos += [entry.path for entry in os.scandir(root) if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue  # a folder gone since it was shared: nothing in it to protect
    parent = cwd
    while path_under(parent, writable):
        repos.append(parent)
        if parent == os.path.dirname(parent):
            break
        parent = os.path.dirname(parent)
    return [os.path.join(repo, name) for repo in dict.fromkeys(repos) for name in GIT_PROTECTED]


def seatbelt_profile(paths: Paths, *, proxy_port: Optional[int] = None) -> Tuple[str, List[str]]:
    """The Seatbelt profile for ``paths`` (and a connection to ``proxy_port`` on 127.0.0.1) and its ``-D NAME=path``
    arguments for ``sandbox-exec``."""
    params: List[str] = []

    def refs(prefix: str, values: Sequence[str], kind: str = "subpath") -> str:
        out = []
        for index, value in enumerate(values):
            params.extend(["-D", f"{prefix}{index}={value}"])
            out.append(f'({kind} (param "{prefix}{index}"))')
        return " ".join(out)

    rules = [SEATBELT_BASE]
    if paths.readable:
        rules.append(f"(allow file-read* {refs('READ', paths.readable)})")
    if paths.writable:
        rules.append(f"(allow file-read* file-write* {refs('WRITE', paths.writable)})")
    # Denials after the allows: the later rule wins.
    if paths.read_only:
        rules.append(f"(deny file-write* {refs('READONLY', paths.read_only)})")
    if paths.protected:
        rules.append(f"(deny file-read* file-write* {refs('PROTECTED', paths.protected)})")
    if proxy_port is not None:
        rules.append(f'(allow network-outbound (remote ip "localhost:{int(proxy_port)}"))')
    return "\n".join(rules) + "\n", params


def bwrap_args(paths: Paths, *, cwd: Path, seccomp_fd: int, proxy_socket: Optional[str] = None) -> List[str]:
    """``bwrap``'s arguments (before ``--`` and the command) for ``paths``, with ``proxy_socket`` mounted at
    ``SANDBOX_PROXY_SOCKET``."""
    args = ["--die-with-parent", "--new-session", "--unshare-user", "--unshare-pid", "--unshare-net",
            "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for path in paths.readable:
        if os.path.islink(path) and path in SYSTEM_READ_LINUX:
            args += ["--symlink", os.readlink(path), path]  # /bin -> usr/bin on a merged-/usr system
        else:
            args += ["--ro-bind-try", path, path]
    for path in paths.writable:
        args += ["--bind-try", path, path]
    for path in paths.read_only:
        args += ["--ro-bind", path, path]
    for path in paths.protected:
        if os.path.exists(path) and path_under(path, (*paths.readable, *paths.writable)):
            args += ["--tmpfs", path, "--remount-ro", path]  # shown empty, never the real folder
    if proxy_socket:
        args += ["--bind", proxy_socket, SANDBOX_PROXY_SOCKET]
    return args + ["--remount-ro", "/", "--chdir", str(cwd), "--seccomp", str(seccomp_fd)]


def seccomp_filter(machine: str, *, inet: bool = False) -> bytes:
    """The BPF program ``bwrap --seccomp`` loads: refuse sockets other than AF_UNIX (and, with ``inet``, AF_INET and
    AF_INET6), and io_uring, on ``machine``."""
    if machine not in _SECCOMP_ARCH:
        raise Refused(f"commands are not sandboxed on {machine}: the device's seccomp filter covers "
                      f"{', '.join(sorted(_SECCOMP_ARCH))}; exec_unsandboxed runs them without a sandbox")
    arch, socket_nr, socketpair_nr = _SECCOMP_ARCH[machine]
    # (code, k, jump-if-true label, jump-if-false label); a label of None falls through.
    program: List[Tuple[int, int, Optional[str], Optional[str]]] = [
        (_LD_ABS, 4, None, None),  # seccomp_data.arch
        (_JEQ, arch, None, "deny"),
        (_LD_ABS, 0, None, None),  # seccomp_data.nr
    ]
    if machine == "x86_64":
        program.append((_JSET, _X32_SYSCALL_BIT, "deny", None))
    program += [(_JEQ, socket_nr, "domain", None), (_JEQ, socketpair_nr, "domain", None)]
    program += [(_JEQ, nr, "deny", None) for nr in _IO_URING]
    program.append((_RET, _RET_ALLOW, None, None))
    labels = {"domain": len(program)}
    program.append((_LD_ABS, 16, None, None))  # seccomp_data.args[0], low word: the address family
    program += [(_JEQ, family, "allow", None) for family in (_AF_UNIX, *((_AF_INET, _AF_INET6) if inet else ()))]
    program.append((_RET, _RET_ERRNO | _EAFNOSUPPORT, None, None))
    labels["allow"] = len(program)
    program.append((_RET, _RET_ALLOW, None, None))
    labels["deny"] = len(program)
    program.append((_RET, _RET_ERRNO | _EPERM, None, None))

    def offset(index: int, label: Optional[str]) -> int:
        return 0 if label is None else labels[label] - index - 1

    return b"".join(struct.pack("<HBBI", code, offset(i, jt), offset(i, jf), k)
                    for i, (code, k, jt, jf) in enumerate(program))


def _kind(config: DeviceConfig, system: str) -> Optional[str]:
    """The sandbox for ``system``: "seatbelt", "bwrap", or None when commands run unsandboxed; Refused otherwise."""
    if config.exec_unsandboxed:
        return None
    if system not in SANDBOXED_SYSTEMS:
        raise Refused(no_sandbox_refusal(system))
    return "seatbelt" if system == "Darwin" else "bwrap"


def _bwrap() -> str:
    found = shutil.which("bwrap")
    if found is None:
        raise Refused("commands are refused: bwrap (bubblewrap) is not installed, so they cannot be sandboxed; "
                      "install it (apt install bubblewrap, dnf install bubblewrap), or set exec_unsandboxed")
    return found


def _socat() -> str:
    found = shutil.which("socat")
    if found is None:
        raise Refused("commands are refused: exec_network_hosts needs socat on Linux, to reach the device's network "
                      "proxy from inside the sandbox; install it (apt install socat, dnf install socat)")
    return found


def proxy_environment(port: int) -> Dict[str, str]:
    """The variables that send a command's HTTP, HTTPS and SOCKS traffic to the proxy on 127.0.0.1:``port``."""
    urls = {"HTTP_PROXY": f"http://127.0.0.1:{port}", "HTTPS_PROXY": f"http://127.0.0.1:{port}",
            "ALL_PROXY": f"socks5h://127.0.0.1:{port}"}
    return {**urls, **{name.lower(): url for name, url in urls.items()}}  # curl reads only http_proxy, lowercase


def _wrap(kind: str, argv: Sequence[str], paths: Paths, *, cwd: Path, env: Dict[str, str],
          proxy: Optional[network.Proxy]) -> Launch:
    """The launch of ``argv`` inside sandbox ``kind``, reaching only ``proxy`` when there is one."""
    if kind == "seatbelt":
        if not os.path.exists(SANDBOX_EXEC):
            raise Refused(f"commands are refused: {SANDBOX_EXEC} is missing, so they cannot be sandboxed; "
                          f"exec_unsandboxed runs them without a sandbox")
        port = proxy.port if proxy else None
        profile, params = seatbelt_profile(paths, proxy_port=port)
        return Launch(argv=[SANDBOX_EXEC, "-p", profile, *params, *argv],
                      env={**env, **(proxy_environment(port) if port else {})})
    bwrap = _bwrap()
    if proxy:
        relay = NETWORK_RELAY.format(socat=_socat(), port=SANDBOX_PROXY_PORT, socket=SANDBOX_PROXY_SOCKET)
        argv = ["/bin/sh", "-c", relay, "motet-network", *argv]
        env = {**env, **proxy_environment(SANDBOX_PROXY_PORT)}
    read, write = os.pipe()
    try:
        os.write(write, seccomp_filter(platform.machine(), inet=proxy is not None))
    finally:
        os.close(write)
    args = bwrap_args(paths, cwd=cwd, seccomp_fd=read, proxy_socket=proxy.unix_socket if proxy else None)
    return Launch(argv=[bwrap, *args, "--", *argv], env=env, pass_fds=(read,))


def _probe_lock() -> asyncio.Lock:
    """One probe at a time on this loop: calls arriving together wait for the first one's answer."""
    loop = asyncio.get_running_loop()
    return _probe_locks.setdefault(loop, asyncio.Lock())


async def problem(config: DeviceConfig) -> Optional[str]:
    """Why this device cannot run a sandboxed command now (no sandbox, or on Linux with hosts listed no ``socat``), or
    None; a trivial command is tried until one starts."""
    global _probed_ok
    try:
        kind = _kind(config, platform.system())
        if kind == "bwrap" and config.exec_network_hosts:
            _socat()
    except Refused as exc:
        return str(exc)
    if kind is None or _probed_ok:
        return None
    async with _probe_lock():
        if _probed_ok:
            return None
        failed = await _probe(kind)
        _probed_ok = failed is None
        return failed


async def _probe(kind: str) -> Optional[str]:
    """Run ``true`` inside sandbox ``kind``; why it did not start, or None."""
    root = await asyncio.to_thread(tempfile.mkdtemp, prefix="motet-probe-")
    try:
        async with sandboxed(["true"], cwd=Path(root), config=DeviceConfig(folders=(Path(root),))) as launch:
            process = await asyncio.create_subprocess_exec(
                *launch.argv, env=launch.env, pass_fds=launch.pass_fds, cwd=root,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, stderr = await asyncio.wait_for(process.communicate(), PROBE_TIMEOUT_SECONDS)
    except Refused as exc:
        return str(exc)
    except (OSError, asyncio.TimeoutError) as exc:
        return f"commands are refused: the {kind} sandbox did not start ({type(exc).__name__}: {exc})"
    finally:
        await asyncio.to_thread(shutil.rmtree, root, True)
    if process.returncode != 0:
        return (f"commands are refused: the {kind} sandbox does not start on this device: "
                f"{stderr.decode('utf-8', errors='replace').strip() or f'exit code {process.returncode}'}"
                f"{_apparmor_hint() if kind == 'bwrap' else ''}")
    return None


def _apparmor_hint() -> str:
    """Why ``bwrap`` fails on Ubuntu 24.04 and later, when that is the cause."""
    try:
        restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1"
    except OSError:
        return ""  # no such switch: not an AppArmor-restricted kernel
    return ("; AppArmor restricts unprivileged user namespaces here (kernel.apparmor_restrict_unprivileged_userns=1): "
            "give bwrap an AppArmor profile that allows userns" if restricted else "")


def _prepare(kind: str, argv: Sequence[str], *, cwd: Path, config: DeviceConfig, system: str,
             proxy: Optional[network.Proxy]) -> Tuple[Launch, Optional[str]]:
    """The launch and its temp folder (None under bwrap, whose /tmp is a tmpfs); filesystem work, run off the loop."""
    temp = None if kind == "bwrap" else _real(tempfile.mkdtemp(prefix="motet-exec-"))
    try:
        env = {**config.exec_environment(), "TMPDIR": temp or "/tmp"}
        paths = command_paths(config, cwd=cwd, temp=temp, system=system)
        return _wrap(kind, argv, paths, cwd=cwd, env=env, proxy=proxy), temp
    except BaseException:
        if temp:
            shutil.rmtree(temp, ignore_errors=True)
        raise


@asynccontextmanager
async def sandboxed(argv: Sequence[str], *, cwd: Path, config: DeviceConfig) -> AsyncIterator[Launch]:
    """How to start ``argv`` in ``cwd`` inside this device's sandbox, with a temp folder for the call, and the network
    proxy when ``exec_network_hosts`` lists hosts, while it runs.

    Raises:
        Refused: no sandbox on this OS or machine, its program is missing (``problem`` says whether it starts), or
            the network proxy (or, on Linux, the ``socat`` it needs) is not there.
    """
    system = platform.system()
    kind = _kind(config, system)
    if kind is None:
        yield Launch(argv=list(argv), env=config.exec_environment())
        return
    serving = network.serving(config, unix=kind == "bwrap") if config.exec_network_hosts else nullcontext()
    async with serving as proxy:
        launch, temp = await asyncio.to_thread(_prepare, kind, argv, cwd=cwd, config=config, system=system,
                                               proxy=proxy)
        try:
            yield launch
        finally:
            for fd in launch.pass_fds:
                os.close(fd)
            if temp:
                await asyncio.to_thread(shutil.rmtree, temp, True)


__all__ = ["Launch", "Paths", "bwrap_args", "command_paths", "problem", "proxy_environment", "sandboxed",
           "seatbelt_profile", "seccomp_filter"]
