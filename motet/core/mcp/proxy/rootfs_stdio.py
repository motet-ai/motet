"""
Motet - MCP stdio children inside exported service image roots (bubblewrap)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15


Description:
    Runs an MCP server child inside an exported image root under
    bubblewrap: what an MCP server seat does with its ``mcp`` bundle
    version's disk, and what a workspace seat borrows for its bundle's
    root. An exported root is the image's filesystem plus its runtime
    config::

        <service_dir>/rootfs/      docker export of the image
        <service_dir>/config.json  {env, working_dir, entrypoint, cmd, user, image}

    ``start_mcp_stdio_rootfs`` spawns the server's ``command`` inside that
    root: read-only bind of the root at ``/``, tmpfs on ``/tmp`` and
    ``/root`` (Chromium caches, npm/uv scratch), ``/dev`` and ``/proc``, the
    guest's resolv.conf, a PID namespace, and the image's ``WorkingDir``.
    The environment is built exactly as the Docker backend builds a
    container's: the caller's allowlisted child environment
    (``child_env.mcp_child_env``) minus ``PATH`` so the image ``ENV`` (venv
    PATH, SSL_CERT_FILE, PLAYWRIGHT_BROWSERS_PATH) wins, then the server's
    ``env``. Neither Amazon Linux nor Ubuntu 24.04 ships bubblewrap with
    overlay support, so no writable overlay is attempted.

    ``start_mcp_stdio_seat_root`` runs a remote MCP server's bridge the same
    way from the seat's own root (``/``, read-only), which holds Motet and
    its Python: a remote server has no image of its own.

    ``start_mcp_stdio_in_root`` is the Docker seat's spawn, with no
    bubblewrap: the seat container is the server's own image, so the child
    starts directly in the root it runs in, with the image's environment
    and working directory. It runs as its own unprivileged uid
    (``child_identity``: the image's non-root user, else ``IN_ROOT_UID``),
    so it cannot read the seat runtime's environment or memory. The seat
    runtime must run as root to drop to that uid; it refuses otherwise.

Dependencies:
    - asyncio, json, os, shutil
    - bubblewrap (``bwrap``) in the guest rootfs

Usage:
    proc = await start_mcp_stdio_rootfs(service_dir="/opt/motet/server", command=cmd[0], args=cmd[1:],
                                        env=env, working_dir=None, server_id="weather")
    bridge = await start_mcp_stdio_seat_root(command="python", args=["-m", "motet.core.mcp.remote_bridge"],
                                             env=env, server_id="linear")

Notes:
    - Callers: the MCP server seat runtime (``motet.core.seat.mcp_server``)
      and the workspace seat (``motet.core.seat.workspace``, its pieces).
    - A ``working_dir`` is bound at ``/work``.
    - The environment drops the seat runtime's ``PATH`` so the image's wins
      (``child_env.container_env_for_image``).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from typing import Any, Dict, List, Optional

import structlog

from motet.core.mcp.proxy.child_env import container_env_for_image

logger = structlog.get_logger(__name__)

CONFIG_FILE = "config.json"
ROOTFS_DIR = "rootfs"
# Catalog ``working_dir`` is bound here, mirroring the Docker backend's /work.
WORK_MOUNT = "/work"
TMPFS_PATHS = ("/tmp", "/root")
# The uid and gid an in-root child runs as when its image names no non-root user.
IN_ROOT_UID = 10001
IN_ROOT_GID = 10001


def load_image_config(service_dir: str) -> Dict[str, Any]:
    """The exported image config; missing keys default to a bare root."""
    try:
        with open(os.path.join(service_dir, CONFIG_FILE), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"MCP rootfs: unreadable {service_dir}/{CONFIG_FILE}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"MCP rootfs: {service_dir}/{CONFIG_FILE} is not a mapping")
    return data


def image_env(config: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in config.get("env") or []:
        key, _, value = str(item).partition("=")
        if key:
            out[key] = value
    return out


def rootfs_child_env(
    proxy_env: Dict[str, str], config: Dict[str, Any], service_env: Optional[Dict[str, str]] = None
) -> Dict[str, str]:
    """Docker backend merge: host env minus PATH, image ENV, then catalog env.

    ``proxy_env`` is what MotetMCPProxy already merged (``os.environ`` +
    catalog env); the catalog env is applied again on top so it also beats
    the image ENV, as ``docker create`` does.
    """
    env = container_env_for_image(proxy_env)
    env.update(image_env(config))
    if service_env:
        env.update(service_env)
    env.setdefault("HOME", "/root")
    # Node 20's libuv routes file I/O through io_uring when the kernel offers
    # it; inside a Firecracker guest that path was seen to never complete
    # (nested aarch64, CI 6.1 kernel): `mcp-weather` hung on its first module
    # load while `UV_USE_IO_URING=0` answered in seconds. Off by default for
    # every child; a caller can set it to 1 to opt back in.
    env.setdefault("UV_USE_IO_URING", "0")
    return env


def bwrap_path() -> str:
    found = shutil.which("bwrap")
    if not found:
        raise RuntimeError("an MCP server in its image root needs bubblewrap (bwrap) in the guest")
    return found


def build_rootfs_argv(
    service_dir: str,
    config: Dict[str, Any],
    cmd: List[str],
    *,
    working_dir: Optional[str] = None,
    bwrap: str = "bwrap",
    resolv_conf: str = "/etc/resolv.conf",
    unshare_pid: bool = True,
    root: Optional[str] = None,
) -> List[str]:
    """bubblewrap argv for ``cmd`` inside ``service_dir/rootfs``, or inside ``root`` when one is named."""
    rootfs = root or os.path.join(service_dir, ROOTFS_DIR)
    argv: List[str] = [bwrap, "--ro-bind", rootfs, "/"]
    for path in TMPFS_PATHS:
        argv += ["--tmpfs", path]
    argv += ["--dev", "/dev", "--proc", "/proc"]
    if resolv_conf and os.path.exists(resolv_conf):
        argv += ["--ro-bind", resolv_conf, "/etc/resolv.conf"]
    chdir = str(config.get("working_dir") or "/")
    if working_dir and str(working_dir).strip():
        argv += ["--bind", os.path.abspath(str(working_dir).strip()), WORK_MOUNT]
        chdir = WORK_MOUNT
    if unshare_pid:
        argv.append("--unshare-pid")
    argv += ["--die-with-parent", "--chdir", chdir, "--"]
    return argv + list(cmd)


async def start_mcp_stdio_rootfs(
    *,
    service_dir: str,
    command: str,
    args: List[str],
    env: Dict[str, str],
    working_dir: Optional[str],
    server_id: str,
    service_env: Optional[Dict[str, str]] = None,
    limit: int = 1024 * 1024,
    stdin: bool = True,
) -> asyncio.subprocess.Process:
    """Spawn the MCP child inside its exported image root; same pipes as subprocess.

    ``stdin=False`` is the HTTP-transport flavour: the server listens on a
    loopback port instead of speaking JSON-RPC on its stdin (no network
    namespace is unshared, so the seat's bridge reaches it at 127.0.0.1).
    """
    config = load_image_config(service_dir)
    argv = build_rootfs_argv(service_dir, config, [command] + list(args), working_dir=working_dir, bwrap=bwrap_path())
    child_env = rootfs_child_env(env, config, service_env)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env,
        limit=limit,
    )
    logger.info(
        "mcp_stdio_rootfs_started",
        server_id=server_id,
        image=config.get("image"),
        rootfs=os.path.join(service_dir, ROOTFS_DIR),
        pid=proc.pid,
        io_uring=child_env.get("UV_USE_IO_URING"),
    )
    return proc


def child_identity(config: Dict[str, Any]) -> "tuple[int, int, str]":
    """The uid, gid and home an in-root child runs as: the image's ``User`` when it is not root, else ``IN_ROOT_UID``.

    ``User`` is a name or a number, with an optional ``:group``. A name is
    read from the image's own ``/etc/passwd`` (the seat runs in that root).
    A name it does not know, or root, gives the fixed uid, whose home is
    ``/tmp``.
    """
    import grp
    import pwd

    user, _, group = str(config.get("user") or "").partition(":")
    uid = gid = -1
    home = ""
    if user.isdigit():
        uid = int(user)
    elif user:
        try:
            entry = pwd.getpwnam(user)
            uid, gid, home = entry.pw_uid, entry.pw_gid, entry.pw_dir
        except KeyError:
            uid = -1
    if group.isdigit():
        gid = int(group)
    elif group:
        try:
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            gid = -1
    if uid <= 0:
        return IN_ROOT_UID, IN_ROOT_GID, "/tmp"
    if gid < 0:
        gid = uid
    if not home:
        try:
            home = pwd.getpwuid(uid).pw_dir
        except KeyError:
            home = "/tmp"
    return uid, gid, home or "/tmp"


async def start_mcp_stdio_in_root(
    *,
    command: str,
    args: List[str],
    env: Dict[str, str],
    working_dir: Optional[str],
    server_id: str,
    config: Dict[str, Any],
    service_env: Optional[Dict[str, str]] = None,
    limit: int = 1024 * 1024,
    stdin: bool = True,
) -> asyncio.subprocess.Process:
    """Spawn the MCP child directly in the root this seat runs in, as its own unprivileged uid; same pipes as subprocess.

    ``config`` is the image's runtime config (``env``, ``working_dir``,
    ``user``), as an exported root's ``config.json`` holds it; the
    environment is merged as ``start_mcp_stdio_rootfs`` merges it. A
    catalog ``working_dir`` that exists in the image is the child's
    directory, else the image's. ``HOME`` is the user's home, or ``/tmp``
    when that home cannot be written (a read-only root). Raises ``RuntimeError`` when this process
    is not root and so cannot start the child as another uid.
    """
    if os.geteuid() != 0:
        raise RuntimeError("an MCP server child runs as its own uid, so the seat runtime must run as root")
    uid, gid, home = child_identity(config)
    child_env = rootfs_child_env(env, config, service_env)
    # A seat whose root is read-only (a Docker MCP server seat) has only /tmp
    # to write: a home there would refuse the server's caches.
    child_env["HOME"] = home if os.access(home, os.W_OK) else "/tmp"
    wanted = str(working_dir or "").strip()
    cwd = wanted if wanted and os.path.isdir(wanted) else (str(config.get("working_dir") or "") or "/")
    proc = await asyncio.create_subprocess_exec(
        command, *args,
        stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env,
        cwd=cwd,
        user=uid,
        group=gid,
        extra_groups=[],
        start_new_session=True,
        limit=limit,
    )
    logger.info("mcp_stdio_in_root_started", server_id=server_id, image=config.get("image"), pid=proc.pid, uid=uid,
                cwd=cwd)
    return proc


async def start_mcp_stdio_seat_root(
    *,
    command: str,
    args: List[str],
    env: Dict[str, str],
    server_id: str,
    limit: int = 1024 * 1024,
) -> asyncio.subprocess.Process:
    """Spawn a child from the seat's own root (``/``, read-only) with ``env`` alone: a remote server's bridge."""
    argv = build_rootfs_argv("", {}, [command] + list(args), bwrap=bwrap_path(), root="/")
    child_env = dict(env)
    child_env.setdefault("HOME", "/root")
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env,
        limit=limit,
    )
    logger.info("mcp_stdio_seat_root_started", server_id=server_id, pid=proc.pid)
    return proc


__all__ = [
    "build_rootfs_argv",
    "load_image_config",
    "IN_ROOT_GID",
    "IN_ROOT_UID",
    "child_identity",
    "rootfs_child_env",
    "start_mcp_stdio_in_root",
    "start_mcp_stdio_rootfs",
    "start_mcp_stdio_seat_root",
]
