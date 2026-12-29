"""
Motet - Workspace seat runtime: one conversation's scratch space in a microVM

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The guest side of a workspace seat. The seat carries two extra drives:
    a persistent volume the guest mounts read-write at ``/scratch`` (one
    per workspace; it survives hibernates and follows the workspace) and a
    read-only bundle disk, the bundle exec image's root, mounted at
    ``/opt/motet/bundle``. The owning worker seat reaches the seat's link
    server (``motet.core.seat.workspace_server``, on the shared link layer
    ``motet.core.seat.link``) over one link at a time and sends one call:

    ``exec``: argv run under bubblewrap in the bundle's root with
    ``/scratch`` bound in and the working directory under it; a skill
    whose install allows ``none`` or some hosts runs in the workspace's
    own network namespace behind the link server's proxy
    (``motet.core.seat.workspace_egress``, entered with ``nsenter``
    before bubblewrap); stdout and stderr are capped by the request; files
    come in as frames before the run and go back as frames from the call's
    output directory. A workspace that holds a person's credentials binds
    its CA bundle read-only into each call's view under ``/run``. A
    skill's secret delivered as a file (``delivery: file``) is written to
    a ``tmpfs`` of the guest's own (``DELIVERED_DIR``, mounted at its first
    use when ``/run`` is not one) and bound read-only into that call's
    view under ``DELIVERED_BIND_ROOT``; it is removed when the call ends
    and at quiesce.

    The server's records (``/scratch/.motet/processes``) are bound read-only
    into every call and managed process, under a parent that is a mount point
    too: the server, outside the sandbox, acts on what is in them.

    ``read``: files under ``/scratch`` by path, as frames.

    ``process``: the workspace's managed processes. Each runs in its own
    bubblewrap in the bundle's root, in the network its calls run in, so a
    later call reaches it on ``localhost``; it lives until it is stopped or
    the workspace ends (bubblewrap's ``--die-with-parent``). Bubblewrap
    passes no signal on, so a stop sends SIGTERM to the command inside
    (``launcher_wraps``).

    Markers: ``WORKSPACE_GOLDEN_READY`` before the first wake (nothing
    mounted, nothing listening), ``WORKSPACE_SERVING`` once the disks are
    mounted and the link listens (with ``proof=tls-psk`` when this life
    has a secret: the host answers it in the seat's link), ``WORKSPACE_QUIESCED sockets_closed``
    after a sync with every socket closed, naming the running managed
    processes (``processes=N``). The host takes a memory file of a
    workspace only when that marker names some, so they resume on wake;
    otherwise its state is the volume, and its next wake restores the
    golden with that volume (where the server starts again each process
    marked ``restart: on_wake``). The golden cycle
    (``motet.core.seat.entry.run_golden_cycle``) prints the golden and
    quiesce markers.

Dependencies:
    - motet.core.mcp.proxy.rootfs_stdio: the bubblewrap launcher's pieces
      (exported-image config and env)
    - motet.core.seat.workspace_server: WorkspaceLinkServer (the requests)
    - motet.core.seat.workspace_egress: NamespaceEgress, a limited skill's network and open mode
    - motet_sdk.process.delivered: DeliveredFiles, a call's delivered secrets' files in the guest's memory
    - motet.core.seat.disks: the volume and bundle disk, found by type and label
    - motet.core.seat.entry: markers and the golden cycle

Usage:
    dispatched by motet.core.seat.entry for identity role "workspace"

Notes:
    - The seat reaches nothing but the internet and holds no store: the
      owner moves every byte over the link.
    - The link is TLS 1.3 keyed on this life's secret
      (``motet.core.seat.link``); inside it, one JSON header line, then file
      frames (a ``file`` line and that many raw bytes), then ``run``; back
      comes a ``result`` line, output frames and ``done``. A call runs in
      its own PID namespace and the bundle's root, so the server's memory
      is out of its reach, but calls and managed processes keep the
      guest's network, where the slot's identity server serves the wake
      payload (this life's secret) until the host has seen the serving
      marker, and takes any marker line. So a quiesce freezes every process
      below the server (``freeze_below``: SIGSTOP, top down, until all are
      stopped; a straggler is killed) and the first proven request of the
      next life thaws them: the owner holds the link only after the host
      cleared the payload. This holds because every workspace process runs
      in a bubblewrap PID namespace below the server; an orphan there is
      reparented to that namespace's init, never out of the tree.
    - The link's listening socket is bound once and kept across every
      quiesce and snapshot (``motet.core.seat.link``), so no process in the
      guest can take the port; the seat never listens without its secret
      (``require_secret``).
    - The frozen processes run again when ``resume.json`` answers 404 (the
      host cleared it) or at the life's first request, refused or not; what
      a quiesce froze stays on ``frozen`` until a thaw.
    - Every call and managed process drops ``CALL_CAPS_DROPPED`` (network
      and kernel administration, raw packets, tracing, files by handle);
      what a package install needs stays. It runs under a seccomp filter
      that refuses ``name_to_handle_at`` and ``open_by_handle_at``
      (``call_seccomp_program``), sees the resolver file as a copy in its
      own memory, and the guest allows no user namespaces
      (``deny_user_namespaces``, at boot). The launcher chain (shell,
      nsenter, bubblewrap, by absolute path) runs with ``LAUNCHER_ENV``; the
      call's environment, without loader names, is set inside the sandbox
      only (``--clearenv``, ``--setenv``). A guest on an arch the filter is
      not built for does not serve.
    - Markers are signed under the life's marker key
      (``motet.core.seat.entry.sign_marker``), so a line a workspace
      process posts to the marker endpoint is not the seat's. The endpoint
      itself stays in the calls' network.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from typing import Any, Dict, List, Optional, Sequence, Tuple

from motet.core.seat import workspace_server as _server
from motet.core.seat.disks import find_seat_devices, mount_bundle_disk, mount_volume
from motet.core.seat.entry import RESUME_URL, _log, _mark

SCRATCH_ROOT = _server.SCRATCH_ROOT
BUNDLE_ROOT = "/opt/motet/bundle"
# Where a file of the guest is bound into a call's view (``bwrap_argv``'s ``binds``).
BIND_ROOT = "/run"
# A call's delivered secrets' files: written here (in memory), and seen by the call under the bind root.
DELIVERED_DIR = "/run/motet/delivered"
DELIVERED_BIND_ROOT = "/run/motet/secrets"
# How long, after it serves, a woken seat waits for the host to clear the wake payload before it leaves its frozen
# processes to the first request; and the pause between its looks.
RESUME_CLEAR_WAIT_S = 120.0
RESUME_CLEAR_POLL_S = 0.05
# How long after a run's first call starts its descriptors are listed (``WORKSPACE_CALL_FDS``).
CALL_FDS_CHECK_DELAY_S = 0.2

# The capabilities bubblewrap drops for every call and managed process (both run as root in the guest, with the
# guest's network): kernel and network administration, raw packets, tracing, handles to the guest's own files and the
# kernel's own facilities. What a package install needs stays: CHOWN, DAC_OVERRIDE, FOWNER, FSETID, KILL, SETUID,
# SETGID, NET_BIND_SERVICE, SYS_CHROOT and SYS_NICE. Current law (execution-workspaces.md) gives the reason for each.
CALL_CAPS_DROPPED: Tuple[Tuple[str, int], ...] = (
    ("CAP_DAC_READ_SEARCH", 2), ("CAP_NET_ADMIN", 12), ("CAP_NET_RAW", 13), ("CAP_NET_BROADCAST", 11), ("CAP_SYS_ADMIN", 21),
    ("CAP_SYS_MODULE", 16), ("CAP_SYS_RAWIO", 17), ("CAP_SYS_PTRACE", 19), ("CAP_SYS_PACCT", 20),
    ("CAP_SYS_BOOT", 22), ("CAP_SYS_TIME", 25), ("CAP_SYS_RESOURCE", 24), ("CAP_SYS_TTY_CONFIG", 26),
    ("CAP_MKNOD", 27), ("CAP_LEASE", 28), ("CAP_AUDIT_WRITE", 29), ("CAP_AUDIT_CONTROL", 30),
    ("CAP_SETFCAP", 31), ("CAP_SETPCAP", 8), ("CAP_LINUX_IMMUTABLE", 9), ("CAP_IPC_LOCK", 14),
    ("CAP_IPC_OWNER", 15), ("CAP_MAC_OVERRIDE", 32), ("CAP_MAC_ADMIN", 33), ("CAP_SYSLOG", 34),
    ("CAP_WAKE_ALARM", 35), ("CAP_BLOCK_SUSPEND", 36), ("CAP_AUDIT_READ", 37), ("CAP_PERFMON", 38),
    ("CAP_BPF", 39), ("CAP_CHECKPOINT_RESTORE", 40),
)
CAP_LAST_CAP_PATH = "/proc/sys/kernel/cap_last_cap"
RESOLV_CONF = "/etc/resolv.conf"
# The launcher chain (a call's shell, nsenter and bubblewrap) runs as the guest's root with every capability, before
# bubblewrap applies anything: it is named by absolute path (the guest image installs bubblewrap and util-linux from
# Debian) and runs with this fixed environment, never the image's or a request's. The call's own environment reaches
# the call through bubblewrap alone (``--clearenv``, ``--setenv``).
SH_PATH = "/bin/sh"
NSENTER_PATH = "/usr/bin/nsenter"
BWRAP_PATH = "/usr/bin/bwrap"
LAUNCHER_ENV: Dict[str, str] = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
# Names a call's environment never carries (the image's or a request's): the dynamic loader's (LD_PRELOAD,
# LD_LIBRARY_PATH, LD_AUDIT, ...). Dropped with a logged line, not refused: an image that sets one still runs.
DROPPED_ENV_PREFIX = "LD_"
# The seccomp filter every call runs under (``call_seccomp_program``), written once by the server; read by bubblewrap.
CALL_SECCOMP_PATH = "/run/motet/call-seccomp.bpf"
# The descriptors the launcher's shell opens for bubblewrap: the resolver file's copy and the seccomp filter.
RESOLV_FD, SECCOMP_FD = 8, 9
USERNS_MAX_PATH = "/proc/sys/user/max_user_namespaces"

# Classic BPF (``struct sock_filter``: u16 code, u8 jt, u8 jf, u32 k, little endian on every guest arch).
_BPF_LD_W_ABS, _BPF_JEQ_K, _BPF_JGE_K, _BPF_RET_K = 0x20, 0x15, 0x35, 0x06
_SECCOMP_RET_ALLOW, _SECCOMP_RET_ERRNO_EPERM = 0x7FFF0000, 0x00050001
_SECCOMP_NR, _SECCOMP_ARCH = 0, 4  # offsets in ``struct seccomp_data``
# name_to_handle_at and open_by_handle_at, by audit arch: x86_64, aarch64, i386 and arm (a 32-bit program on either).
AUDIT_ARCH_X86_64, AUDIT_ARCH_AARCH64, AUDIT_ARCH_I386, AUDIT_ARCH_ARM = 0xC000003E, 0xC00000B7, 0x40000003, 0x40000028
HANDLE_SYSCALLS: Dict[int, Tuple[int, int]] = {
    AUDIT_ARCH_X86_64: (303, 304), AUDIT_ARCH_AARCH64: (264, 265), AUDIT_ARCH_I386: (341, 342), AUDIT_ARCH_ARM: (370, 371),
}
X32_SYSCALL_BIT = 0x40000000
# The guest arches the filter is built for (``platform.machine()``): a workspace guest is one of them, and on any
# other no call runs (``SeccompUnavailable``).
SECCOMP_MACHINES = ("x86_64", "aarch64")


class SeccompUnavailable(RuntimeError):
    """This guest's arch has no seccomp filter for calls: no call runs without it."""


def _guest_machine() -> str:
    import platform

    return platform.machine()


def call_seccomp_program() -> bytes:
    """The calls' seccomp filter: ``name_to_handle_at`` and ``open_by_handle_at`` answer EPERM, everything else runs.

    Those two calls reach any file of a filesystem a call can see by handle
    (with ``CAP_DAC_READ_SEARCH``, which calls also drop): the guest's root
    disk from a file bound in from it. The arch is checked first; x86_64's
    x32 calls (``X32_SYSCALL_BIT``) and an arch not in ``HANDLE_SYSCALLS``
    answer EPERM to every call, since their numbers mean something else.
    """
    import struct

    program: List[Tuple[int, int, Any, Any]] = []  # (code, k, jt label or 0, jf label or 0)
    labels: Dict[str, int] = {}

    def emit(code: int, k: int, jt: Any = 0, jf: Any = 0) -> None:
        program.append((code, k, jt, jf))

    emit(_BPF_LD_W_ABS, _SECCOMP_ARCH)
    arches = list(HANDLE_SYSCALLS)
    for arch in arches:
        emit(_BPF_JEQ_K, arch, f"arch_{arch:x}", 0)
    emit(_BPF_RET_K, _SECCOMP_RET_ERRNO_EPERM)  # an arch this filter does not know
    for arch in arches:
        labels[f"arch_{arch:x}"] = len(program)
        emit(_BPF_LD_W_ABS, _SECCOMP_NR)
        if arch == AUDIT_ARCH_X86_64:
            emit(_BPF_JGE_K, X32_SYSCALL_BIT, "deny", 0)
        first, second = HANDLE_SYSCALLS[arch]
        emit(_BPF_JEQ_K, first, "deny", 0)
        emit(_BPF_JEQ_K, second, "deny", "allow")
    labels["allow"] = len(program)
    emit(_BPF_RET_K, _SECCOMP_RET_ALLOW)
    labels["deny"] = len(program)
    emit(_BPF_RET_K, _SECCOMP_RET_ERRNO_EPERM)

    out = b""
    for pc, (code, k, jt, jf) in enumerate(program):
        jump = [labels[j] - pc - 1 if isinstance(j, str) else j for j in (jt, jf)]
        out += struct.pack("<HBBI", code, jump[0], jump[1], k)
    return out


def call_seccomp_path() -> str:
    """The filter's file, written once. Raises ``SeccompUnavailable`` on a guest arch it is not built for."""
    machine = _guest_machine()
    if machine not in SECCOMP_MACHINES:
        raise SeccompUnavailable(f"no seccomp filter for calls on {machine!r}; a workspace call does not run here")
    program = call_seccomp_program()
    try:
        with open(CALL_SECCOMP_PATH, "rb") as handle:
            if handle.read() == program:
                return CALL_SECCOMP_PATH
    except OSError:
        pass
    os.makedirs(os.path.dirname(CALL_SECCOMP_PATH), mode=0o700, exist_ok=True)
    with open(CALL_SECCOMP_PATH, "wb") as handle:
        handle.write(program)
    os.chmod(CALL_SECCOMP_PATH, 0o400)
    return CALL_SECCOMP_PATH


def deny_user_namespaces(path: str = USERNS_MAX_PATH) -> str:
    """No new user namespace in this guest (``user.max_user_namespaces`` = 0); what happened, for the log.

    Calls and managed processes run as root without ``SYS_ADMIN``; a user
    namespace would give them every capability inside it, and the kernel
    surface that comes with it. Bubblewrap runs as root here and never asks
    for one (no ``--unshare-user``), nor does anything else the seat runs.
    """
    try:
        with open(path, "w", encoding="ascii") as handle:
            handle.write("0\n")
        return "denied"
    except FileNotFoundError:
        return "absent"  # a kernel without user namespaces
    except OSError as exc:
        return f"failed: {exc}"


def _cap_last() -> int:
    """The highest capability this kernel knows; one it does not know cannot be held, and bubblewrap refuses it."""
    try:
        with open(CAP_LAST_CAP_PATH, encoding="ascii") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return 40


def cap_drop_argv() -> List[str]:
    """bubblewrap's ``--cap-drop`` for each of ``CALL_CAPS_DROPPED`` this kernel has."""
    last = _cap_last()
    argv: List[str] = []
    for name, number in CALL_CAPS_DROPPED:
        if number <= last:
            argv += ["--cap-drop", name]
    return argv


# --- disks ---

def mount_workspace_disks(*, from_golden: bool) -> Dict[str, str]:
    """Mount the volume at /scratch and the bundle disk at /opt/motet/bundle; idempotent after a warm restore."""
    devices = find_seat_devices()
    report = {
        "scratch": mount_volume(SCRATCH_ROOT, from_golden=from_golden, devices=devices),
        "bundle": mount_bundle_disk(BUNDLE_ROOT, devices=devices),
    }
    _log(f"WORKSPACE_DISKS scratch={devices.get('scratch', '-')}:{report['scratch']} bundle={devices.get('bundle', '-')}:{report['bundle']}")
    return report


# --- bubblewrap in the bundle's root ---

def bundle_config() -> Dict[str, Any]:
    from motet.core.mcp.proxy.rootfs_stdio import load_image_config

    try:
        return load_image_config(BUNDLE_ROOT)
    except RuntimeError:
        return {}


def bwrap_argv(cmd: List[str], *, cwd: str, netns: str = "", binds: Sequence[Tuple[str, str]] = (),
               bwrap: str = BWRAP_PATH, env: Optional[Dict[str, str]] = None) -> List[str]:
    """bubblewrap argv for ``cmd`` in the bundle's root with /scratch bound in, working in ``cwd``.

    ``netns`` (a ``/proc/<pid>/ns/net``) runs it in that network namespace:
    ``nsenter`` joins it and execs bubblewrap, so the pid is bubblewrap's.
    ``binds`` are files of the guest bound read-only into the call's view
    (``(source, destination)``, each destination under ``/run``, which is
    then a tmpfs of the call's own: the root is read-only).

    Every call and managed process (an ``on_wake`` restart included: all
    go through this launcher) runs without ``CALL_CAPS_DROPPED``, under the
    seccomp filter (``call_seccomp_program``) and with a copy of the
    guest's resolver file in memory, not a bind of the guest's root disk:
    a small shell opens both for bubblewrap and becomes it (``exec``), so
    the call's pid is still bubblewrap's; bubblewrap reads and closes both
    descriptors before it runs the call (``--ro-bind-data``,
    ``--add-seccomp-fd``). ``env`` is the call's environment, set inside
    the sandbox only (``--clearenv``, ``--setenv``): the chain before it
    (shell, nsenter, bubblewrap, all by absolute path) runs with
    ``LAUNCHER_ENV``, which the server passes as the process environment.
    """
    from motet.core.mcp.proxy.rootfs_stdio import ROOTFS_DIR, TMPFS_PATHS

    argv: List[str] = [NSENTER_PATH, f"--net={netns}", "--"] if netns else []
    opens: List[Tuple[int, str]] = []
    if os.path.exists(RESOLV_CONF):
        opens.append((RESOLV_FD, RESOLV_CONF))
    opens.append((SECCOMP_FD, call_seccomp_path()))  # raises where no filter exists: no call runs unfiltered
    # sh -c 'a="$1"; b="$2"; shift 2; exec "$@" 8<"$a" 9<"$b"' sh <file> <file> /usr/bin/bwrap ...
    names = [chr(ord("a") + i) for i in range(len(opens))]
    script = "; ".join(f'{n}="${i + 1}"' for i, n in enumerate(names)) + f"; shift {len(opens)}; exec \"$@\""
    script += "".join(f' {fd}<"${n}"' for (fd, _path), n in zip(opens, names))
    argv += [SH_PATH, "-c", script, "sh", *[path for _fd, path in opens]]
    argv += [bwrap, "--ro-bind", os.path.join(BUNDLE_ROOT, ROOTFS_DIR), "/"]
    for path in TMPFS_PATHS:
        argv += ["--tmpfs", path]
    if binds:
        argv += ["--tmpfs", BIND_ROOT]
        for source, destination in binds:
            if not destination.startswith(BIND_ROOT + "/"):
                raise ValueError(f"a file bound into a call's view goes under {BIND_ROOT}, not {destination}")
            argv += ["--ro-bind", source, destination]
    argv += ["--dev", "/dev", "--proc", "/proc"]
    if any(fd == RESOLV_FD for fd, _path in opens):
        argv += ["--ro-bind-data", str(RESOLV_FD), "/etc/resolv.conf"]
    argv += ["--add-seccomp-fd", str(SECCOMP_FD)]
    if env is not None:
        argv += ["--clearenv"]
        for name in sorted(env):
            argv += ["--setenv", name, env[name]]
    # The server's records are read-only to a call (the server runs outside this sandbox and acts on them), and
    # their parent is a mount point too, so no call can rename it aside and put its own in the place.
    records = os.path.join(SCRATCH_ROOT, _server.PROCESS_DIR)
    own = os.path.dirname(records)
    argv += ["--bind", SCRATCH_ROOT, SCRATCH_ROOT, "--bind", own, own, "--ro-bind", records, records, "--unshare-pid"]
    argv += cap_drop_argv()
    argv += ["--die-with-parent", "--chdir", cwd, "--"]
    return argv + list(cmd)


def child_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """A call's environment: the image's ``Env`` over a base, then the request's; set inside the sandbox only.

    A dynamic loader name (``DROPPED_ENV_PREFIX``) is dropped from either,
    with a logged line naming it.
    """
    from motet.core.mcp.proxy.rootfs_stdio import image_env

    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": SCRATCH_ROOT, "LANG": "C.UTF-8"}
    env.update(image_env(bundle_config()))
    env.update({str(k): str(v) for k, v in (extra or {}).items()})
    dropped = sorted(name for name in env if name.upper().startswith(DROPPED_ENV_PREFIX))
    if dropped:
        _log(f"WORKSPACE_ENV_DROPPED names={','.join(dropped)}")
        for name in dropped:
            env.pop(name)
    return env


# --- the link ---

def safe_scratch_path(raw: str) -> Optional[str]:
    """A path under /scratch, or None for anything that would leave it."""
    return _server.safe_scratch_path(raw, SCRATCH_ROOT)


class _WorkspaceSeat(_server.WorkspaceLinkServer):
    """The link server on a Firecracker workspace seat: bubblewrap in the bundle's root, the guest's markers, the volume
    synced and the workspace's processes frozen at quiesce."""

    # The link never listens here without this life's secret.
    require_secret = True

    def __init__(self) -> None:
        from motet.core.mcp.proxy.rootfs_stdio import ROOTFS_DIR
        from motet.core.seat.workspace_egress import NamespaceEgress
        from motet_sdk.process.delivered import DeliveredFiles

        super().__init__(
            launcher=bwrap_argv,
            env=child_env,
            log=lambda message: _log(message),
            root=SCRATCH_ROOT,
            launcher_wraps=True,
            launcher_env=LAUNCHER_ENV,
            networks=NamespaceEgress(log=_log, image_root=os.path.join(BUNDLE_ROOT, ROOTFS_DIR), bwrap=BWRAP_PATH,
                                     launch_env=LAUNCHER_ENV),
            delivered_files=DeliveredFiles(DELIVERED_DIR, bind_root=DELIVERED_BIND_ROOT),
        )
        # What the quiesces since the last thaw stopped: none of it runs again until the host cleared the next wake
        # payload or a proven request of the next life arrives.
        self.frozen: List[int] = []
        self._life = 0
        self._thaw_watch: Optional["asyncio.Task[None]"] = None
        self._fds_checked = False

    def announce_serving(self) -> None:
        _mark(f"WORKSPACE_SERVING port={self.port}{self.proof_suffix()}")

    async def listen(self) -> None:
        """Admit this life's owners; with processes frozen, watch for the host to clear the wake payload.

        A guest on an arch the calls' seccomp filter is not built for does
        not serve at all (``LinkNotServed``, no serving marker): no call may
        run there unfiltered.
        """
        if _guest_machine() not in SECCOMP_MACHINES:
            raise _server._link.LinkNotServed(
                f"no seccomp filter for calls on {_guest_machine()!r}; this workspace does not serve")
        await super().listen()
        self._life += 1
        if self.frozen:
            self._thaw_watch = asyncio.ensure_future(self._thaw_when_resume_cleared(self._life))

    async def _thaw_when_resume_cleared(self, life: int) -> None:
        """Thaw once ``resume.json`` answers 404: the host clears it after the serving marker, before the link.

        One look at a time (each bounded), so a quiesce cancels the watch
        between looks; a life that ended, or a thaw that came first, ends it.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + RESUME_CLEAR_WAIT_S
        while loop.time() < deadline:
            if life != self._life or not self.admitting or not self.frozen:
                return
            if await loop.run_in_executor(None, resume_cleared_once, RESUME_URL):
                if life == self._life and self.admitting:
                    self.thaw_now("resume_cleared")
                return
            await asyncio.sleep(RESUME_CLEAR_POLL_S)
        self.log(f"WORKSPACE_THAW_WAITING reason=resume_not_cleared waited_s={RESUME_CLEAR_WAIT_S:.0f}")

    async def before_snapshot(self) -> List[int]:
        """Freeze every process below this server (the marker's count follows it); the pids it had to kill.

        The wake payload (``resume.json``, this life's link secret and
        marker key with it) is served on the slot's identity server from
        before the restore until the host has seen the serving marker: a
        process running through the wake could read it. Frozen (SIGSTOP),
        none runs until the host clears it, or the first proven request of
        the next life (an owner holds the link only after the clear). What
        an earlier quiesce froze and no wake thawed stays on the list.
        """
        if self._thaw_watch is not None:
            self._thaw_watch.cancel()
            self._thaw_watch = None
        stopped, killed = await asyncio.get_running_loop().run_in_executor(None, _server.freeze_below, os.getpid())
        self.frozen = list(dict.fromkeys([*self.frozen, *stopped]))
        self.log(f"WORKSPACE_FROZEN processes={len(self.frozen)} killed={len(killed)}")
        if killed:
            await asyncio.sleep(0.2)  # their exit watches mark them ended before the count
        return killed

    async def quiesce(self) -> str:
        """Close every socket, freeze the workspace's processes and sync the volume before the host stops the seat."""
        suffix = await super().quiesce()
        os.sync()
        return suffix

    def on_first_request(self) -> None:
        """A proven request of this life (the host cleared the wake payload before it answered the link)."""
        self.thaw_now("request")

    def on_call_started(self, pid: int) -> None:
        """Once a run: name the descriptors above 2 the call holds, a moment after it started (``WORKSPACE_CALL_FDS``),
        so a guest shows bubblewrap closed the resolver file and the filter before it ran the call."""
        if self._fds_checked:
            return
        self._fds_checked = True
        asyncio.get_running_loop().call_later(CALL_FDS_CHECK_DELAY_S, self._log_call_fds, pid)

    def _log_call_fds(self, pid: int) -> None:
        table = _server._proc_table("/proc")
        below = _server._below(table, pid)
        leaves = [p for p in below if not any(table[q][0] == p for q in below)] or [pid]
        for leaf in leaves:
            try:
                fds = sorted(int(fd) for fd in os.listdir(f"/proc/{leaf}/fd") if fd.isdigit() and int(fd) > 2)
            except OSError:
                continue
            self.log(f"WORKSPACE_CALL_FDS pid={leaf} fds={','.join(map(str, fds)) or '-'}")

    def thaw_now(self, reason: str) -> None:
        if self.frozen:
            resumed = _server.thaw(self.frozen)
            self.log(f"WORKSPACE_THAWED processes={resumed} reason={reason}")
            self.frozen = []


def resume_cleared_once(url: str, timeout_s: float = 1.0) -> Optional[bool]:
    """One look at ``url`` (the slot's wake payload): True when it answers 404 (the host cleared it), False while it
    is served, None when the slot's server does not answer."""
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as answer:
            answer.read()
        return False
    except urllib.error.HTTPError as exc:
        return True if exc.code == 404 else False
    except (urllib.error.URLError, OSError):
        return None


def _preload_workspace() -> None:
    import motet.core.mcp.proxy.rootfs_stdio  # noqa: F401
    import motet.core.seat.workspace_egress  # noqa: F401  (a limited skill's network, in the golden already)

    _log(f"PRELOADED role=workspace bwrap={'present' if shutil.which('bwrap') else 'missing'}")


def _run_workspace(ident: dict) -> int:
    """The golden cycle with the workspace's disks mounted on each wake."""
    from motet.core.seat.entry import run_golden_cycle
    from motet.core.seat.roles import WORKSPACE

    first = [True]
    _log(f"WORKSPACE_USERNS {deny_user_namespaces()}")

    def _on_wake(_resume: dict) -> str:
        # After a warm restore the disks are still mounted; after the golden
        # they are not, and the volume under the device is another file.
        mount_workspace_disks(from_golden=first[0] and not os.path.ismount(SCRATCH_ROOT))
        first[0] = False
        return ""

    return run_golden_cycle(_WorkspaceSeat(), WORKSPACE, ident, on_wake=_on_wake)


__all__ = ["BUNDLE_ROOT", "CALL_CAPS_DROPPED", "SCRATCH_ROOT", "_preload_workspace", "_run_workspace", "bwrap_argv",
           "call_seccomp_program", "cap_drop_argv", "deny_user_namespaces", "mount_workspace_disks",
           "resume_cleared_once"]
