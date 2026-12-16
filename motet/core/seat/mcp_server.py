"""
Motet - MCP server seat: one MCP server in a seat of its own, serving its stream link

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The guest runtime of an MCP server seat. It runs exactly one MCP server
    child inside its exported image root under bubblewrap and serves that
    server's stream link (``motet.core.seat.mcp_stream_link``): it reaches
    Valkey through the gateway as itself, takes its ``spawn`` from the link
    stream, and runs the MCP proxy beside the child. The seat holds no
    platform credentials: the host serves it no vault key or provider
    keys, and the server's own environment arrives sealed in the ``spawn``
    its owner (a worker) sends.

    The wake names the service and its ``mcp`` bundle version's disk
    (``bundle``), which the seat mounts at ``VERSION_ROOT`` and runs the
    child from. A remote server's version names its marker instead
    (``remote:<version>``, ``remote_servers.seat_marker``): nothing is
    mounted, and the only child the seat starts is the platform's bridge,
    from the seat's own root (read-only, under bubblewrap) with the seat's
    own interpreter and ``LD_LIBRARY_PATH``. The golden
    (one per size class) names no service.

    Seat protocol (``motet.core.seat.roles``):

    1. preload: import the spawn helper; no child yet (its environment is
       not known until its owner's ``spawn`` arrives).
    2. golden marker ``MCP_SERVER_GOLDEN_READY``; wait for the wake payload.
    3. bind on wake: start serving the stream link the wake names
       (``stream_link``: the gateway address, tenant and project), then
       print ``MCP_SERVER_SERVING``. An HTTP server is started the same
       way and reached on the seat's loopback through a bridge shaped like
       a stdio child (``motet.core.seat.mcp_http_child``); no port leaves
       the seat.
    4. quiesce for a warm snapshot: pause the link's readers, close every
       Valkey client and drop this life's gateway address; keep the child
       and its pipes (they are guest-local). The golden cycle prints
       ``MCP_SERVER_QUIESCED sockets_closed``; on resume the kept link is
       resumed under the new life's secret.

    The seat opens no listening socket: its server is reached on the
    stream link alone, and the host reads the markers above from the
    seat's console.

Dependencies:
    - motet.core.seat.mcp_stream_link: the stream link the seat serves
    - motet.core.seat.tenant_log: the child's stderr, to the tenant's seat logs, sealed with the data key
      the owner hands over in its ``spawn`` (``log_key``)
    - motet.core.seat.entry: markers, logging and the golden cycle
      (``run_golden_cycle`` sets ``secret`` and calls ``listen`` and ``quiesce``)
    - motet.core.mcp.proxy.rootfs_stdio: spawns the child under bubblewrap
      from its exported image root (Firecracker), or directly in the image
      the seat runs in, as its own uid (Docker)
    - motet.core.mcp.proxy.seat_stdio: ``ServerCommand``, the command the owner sends
    - motet.core.mcp.remote_servers: the remote version marker and the bridge module

Usage:
    dispatched by motet.core.seat.entry for identity role "mcp_server"

Notes:
    - On Docker the seat is a container of the server's own pinned image
      (a remote version's, of the platform's seat runtime image), booted
      from a one-shot wake (``entry.WAKE_ENV``) that names ``exec_root:
      image`` and the image's runtime config (``image_config``). Nothing
      is mounted; the child starts directly in that root as its own
      unprivileged uid (``rootfs_stdio.start_mcp_stdio_in_root``).
    - ``MOTET_MCP_SERVER_HTTP_LISTEN_TIMEOUT`` (default 60 s) bounds an
      HTTP child's bind.
    - On a stream link the MCP proxy reads the child's stderr. A child
      started with ``drain_stderr`` has it read here for its whole life, to
      the tenant's seat log only (``tenant_log``, source ``mcp``).
      Credentials in its env (names with KEY, TOKEN, SECRET, ...) are
      masked there. When the child exits, one metadata line (its exit code
      or signal and the exception type its stderr last reported) goes to
      the console and the tenant log.
"""


from __future__ import annotations

import asyncio
import os
import sys
import time
from collections import deque
from typing import Any, Deque, Dict, Optional

from motet.core.mcp.proxy.seat_stdio import ServerCommand
from motet.core.seat import tenant_log
from motet.core.seat.entry import _log, _mark
from motet.core.utils.env import env_float

# How long an HTTP child gets to bind its port before the owner is told it
# failed. Generous: a cold spawn under bwrap on a busy host took ~1 s in the
# density probe, and the alternative to waiting is a confusing 502 upstream.
_HTTP_LISTEN_TIMEOUT = env_float("MOTET_MCP_SERVER_HTTP_LISTEN_TIMEOUT", 60.0)
# Where an mcp bundle version's own disk (its server's exported image: rootfs/ and config.json) is mounted.
VERSION_ROOT = "/opt/motet/server"



# Env names that carry a credential the owner handed the child in its spawn.
_SECRET_NAME_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH", "COOKIE", "SESSION")


def _register_env_secrets(env: Dict[str, str]) -> None:
    """The credentials in the child's env: masked in every line the tenant reads."""
    for name, value in (env or {}).items():
        if any(part in str(name).upper() for part in _SECRET_NAME_PARTS):
            tenant_log.register_secret(str(value))


async def _drain_stderr(child: "asyncio.subprocess.Process", service_id: str) -> None:
    """Read the child's stderr for its whole life, to the tenant's seat log; at its end, the exit summary.

    A server that wrote 64 KiB of stderr nobody read (its own logging, an
    OAuth failure looping) would stop on a full pipe.
    """
    stream = child.stderr
    if stream is None:
        return
    tail: Deque[str] = deque(maxlen=40)
    while True:
        try:
            raw = await stream.readline()
        except (ValueError, asyncio.LimitOverrunError):
            raw = await stream.read(65536)  # a line past the reader's limit: take it in pieces
        except OSError:
            raw = b""
        if not raw:
            break
        line = raw.decode("utf-8", "replace").rstrip()
        if line:
            tail.append(line)
            tenant_log.emit(line, source="mcp", stream="stderr")
    code = await child.wait()
    summary = tenant_log.emit_process_exit(f"MCP server {service_id}", code, tail)
    _log(f"MCP_SERVER_CHILD_EXITED service={service_id} {summary}")

class McpServerLinkServer:
    """The one child of an MCP server seat and the stream link it is served on."""

    def __init__(self, service_id: str = "") -> None:
        # Minted by the host for this life of the seat: the stream link's key is derived from it.
        self.secret = ""
        self.service_id = service_id
        # The server's root: its mcp bundle version's disk, once the wake names it and it mounts.
        self.service_dir = ""
        self.version_disk = ""
        # A remote server's version: no disk; the child is the bridge, from the seat's own root.
        self.remote = False
        # A Docker seat: the container is the server's own image (or the seat runtime image, for a
        # remote version), and the child starts in it directly, as its own uid; the image's runtime config.
        self.image_config: Optional[Dict[str, Any]] = None
        self.child: Optional[asyncio.subprocess.Process] = None
        self.seat_id = ""
        self.instance_key = ""
        # A wake that names a stream link (``{"redis_url", "tenant_id", "project_id"}``): this seat
        # serves its own link from Valkey streams. ``stream_link`` is the running server.
        self.stream_link_wake: Optional[Dict[str, Any]] = None
        self.stream_link: Any = None

    def bind_service(self, service_id: str, version_disk: str = "", image_config: Optional[Dict[str, Any]] = None) -> str:
        """Take what this life serves from the wake: the service and its mcp bundle version's disk.

        Returns the disk mount's outcome (``mounted``, ``already``, ``remote``
        for a remote version, which mounts nothing, ``image`` for a Docker
        seat that runs in its server's own image, ``-`` for none). A wake
        that names no disk, or a disk that does not mount, leaves no root,
        and the spawn refuses with the reason.
        """
        from motet.core.mcp.remote_servers import is_seat_marker

        self.service_id = service_id
        self.version_disk = version_disk
        self.remote = is_seat_marker(version_disk)
        self.image_config = dict(image_config) if image_config is not None else None
        if self.image_config is not None:
            self.service_dir = "" if self.remote else "/"
            return "remote" if self.remote else "image"
        if self.remote:
            self.service_dir = ""
            return "remote"
        if not version_disk:
            self.service_dir = ""
            return "-"
        outcome = mount_version_disk()
        self.service_dir = VERSION_ROOT if outcome in ("mounted", "already") else ""
        return outcome

    # --- child ---

    async def spawn(self, env: Dict[str, str], command: ServerCommand, *, drain_stderr: bool = True) -> int:
        """Start the service's child inside its exported root with ``env`` and the owner's ``command``.

        A remote version's child is the bridge, from the seat's own root;
        any other command is refused for it. ``drain_stderr`` False leaves
        the child's stderr to the caller (the MCP proxy, on a stream link).
        """
        from motet.core.mcp.proxy.rootfs_stdio import (
            start_mcp_stdio_in_root, start_mcp_stdio_rootfs, start_mcp_stdio_seat_root,
        )

        if self.remote:
            refusal = _bridge_command_refusal(command)
            if refusal:
                raise RuntimeError(f"{self.service_id or 'a remote server'}: {refusal}")
            _register_env_secrets(env)
            interpreter, child_env = _seat_interpreter(env)
            if self.image_config is not None:
                self.child = await start_mcp_stdio_in_root(
                    command=interpreter, args=command.args, env=child_env, working_dir=None,
                    server_id=self.service_id, config={},
                )
            else:
                self.child = await start_mcp_stdio_seat_root(
                    command=interpreter, args=command.args, env=child_env, server_id=self.service_id,
                )
            _log(f"MCP_SERVER_CHILD_STARTED service={self.service_id} pid={self.child.pid} root=seat")
            if drain_stderr:
                asyncio.get_running_loop().create_task(_drain_stderr(self.child, self.service_id))
            return self.child.pid
        if not self.service_id or not self.service_dir:
            raise RuntimeError(f"MCP server seat has no root for {self.service_id or 'its service'!r} "
                               f"(version disk {self.version_disk or '-'}): the wake named none, or it did not mount")
        _register_env_secrets(env)
        if self.image_config is not None:
            self.child = await start_mcp_stdio_in_root(
                command=command.command, args=command.args, env={**_child_base_env(), **env},
                working_dir=command.working_dir, server_id=self.service_id, config=self.image_config,
            )
            _log(f"MCP_SERVER_CHILD_STARTED service={self.service_id} pid={self.child.pid} root=image")
            if drain_stderr:
                asyncio.get_running_loop().create_task(_drain_stderr(self.child, self.service_id))
            return self.child.pid
        self.child = await start_mcp_stdio_rootfs(
            service_dir=self.service_dir,
            command=command.command,
            args=command.args,
            env={**_child_base_env(), **env},
            working_dir=command.working_dir,
            server_id=self.service_id,
        )
        _log(f"MCP_SERVER_CHILD_STARTED service={self.service_id} pid={self.child.pid}")
        if drain_stderr:
            asyncio.get_running_loop().create_task(_drain_stderr(self.child, self.service_id))
        return self.child.pid

    # --- stream link ---

    async def listen(self) -> None:
        """Serve this life: the stream link the wake names, then the serving marker. No socket listens."""
        # The link first: a seat that cannot read its streams never says it serves, so its start
        # fails with the reason and no owner waits on a spawn nobody reads.
        if self.stream_link_wake:
            await self._serve_stream_link()
        _mark(f"MCP_SERVER_SERVING service={self.service_id} instance_key={self.instance_key}")
        if not self.stream_link_wake:
            _log(f"MCP_SERVER_WAKE_NO_STREAM_LINK service={self.service_id} the wake names no stream link; nothing is served")
            if self.stream_link is not None:
                # The server a past life kept is not served and ends.
                await self.stream_link.stop()
                self.stream_link = None
                self.child = None

    async def quiesce(self) -> str:
        """Close every socket for a snapshot; returns the quiesce marker's suffix (none)."""
        if self.stream_link is not None:
            # The server and its session stay for the snapshot; nothing of Valkey does: the readers
            # stop, every client closes, and the lease in this life's address leaves the environment.
            from motet.core.distributed.snapshot_state import areset_snapshot_unsafe

            await self.stream_link.pause()
            dropped = await areset_snapshot_unsafe()
            os.environ.pop("MOTET_REDIS_URL", None)
            _log(f"MCP_SERVER_STREAM_LINK_PAUSED service={self.service_id} dropped={','.join(dropped) or '-'}")
        return ""

    async def _serve_stream_link(self) -> None:
        from motet.core.seat.mcp_stream_link import McpStreamLinkServer

        wake = self.stream_link_wake or {}
        kept = self.stream_link
        if kept is not None and (kept.service_id, kept.instance_key, kept.routing_prefix) != (
                self.service_id, self.instance_key, self.seat_id):
            # A wake for another instance than the one this process served: nothing of it is kept.
            await kept.stop()
            self.child = None
            kept = self.stream_link = None
        if kept is not None:
            try:
                await kept.resume(self.secret)
            except Exception as exc:
                _log(f"MCP_SERVER_STREAM_LINK_FAILED service={self.service_id} error_type={type(exc).__name__} error={exc}")
                raise
            _log(f"MCP_SERVER_STREAM_LINK_RESUMED service={self.service_id} instance_key={self.instance_key} "
                 f"child_kept={kept.proxy is not None}")
            return

        async def start_child(env: Dict[str, str], command: ServerCommand, *, http_url: str = "") -> Any:
            if not http_url:
                await self.spawn(env, command, drain_stderr=False)
                return self.child
            # An HTTP server: started the same way, then reached on the seat's loopback through a
            # bridge shaped like a stdio child. No port leaves the seat.
            from motet.core.seat.mcp_http_child import HttpChildProcess, loopback_port, loopback_url_refusal

            refusal = loopback_url_refusal(http_url)
            if refusal:
                raise RuntimeError(f"{self.service_id}: {refusal}")
            await self.spawn(env, command, drain_stderr=False)
            if not await _wait_for_listen(loopback_port(http_url), _HTTP_LISTEN_TIMEOUT):
                raise RuntimeError(f"{self.service_id} did not listen on {loopback_port(http_url)} "
                                   f"within {_HTTP_LISTEN_TIMEOUT:.0f}s")
            return await HttpChildProcess.open(self.child, http_url, service_id=self.service_id)

        self.stream_link = McpStreamLinkServer(
            service_id=self.service_id, instance_key=self.instance_key, routing_prefix=self.seat_id,
            secret=self.secret, start_child=start_child, tenant_id=str(wake.get("tenant_id") or ""),
            project_id=str(wake.get("project_id") or ""),
        )
        try:
            await self.stream_link.start()
        except Exception as exc:
            self.stream_link = None
            _log(f"MCP_SERVER_STREAM_LINK_FAILED service={self.service_id} error_type={type(exc).__name__} error={exc}")
            raise
        _log(f"MCP_SERVER_STREAM_LINK_SERVING service={self.service_id} instance_key={self.instance_key}")


async def _wait_for_listen(port: int, timeout: float) -> bool:
    """Is the child accepting on ``port`` inside the guest yet?

    A stdio child is ready when it answers ``initialize``; an HTTP child is
    ready when its socket accepts, which is the only readiness signal that
    crosses no protocol.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            return True
        except OSError:
            await asyncio.sleep(0.1)
    return False


def _bridge_command_refusal(command: ServerCommand) -> str:
    """Why ``command`` is not the bridge a remote version runs ("" when it is)."""
    from motet.core.mcp.remote_servers import BRIDGE_MODULE

    if os.path.basename(command.command) not in ("python", "python3") or command.args != ["-m", BRIDGE_MODULE]:
        return f"a remote server's seat runs only the bridge (python -m {BRIDGE_MODULE}), not {command.command!r}"
    if command.working_dir:
        return "a remote server's bridge takes no working directory"
    return ""


def _seat_interpreter(env: Dict[str, str]) -> "tuple[str, Dict[str, str]]":
    """The bridge's interpreter and environment: this seat's own Python, which is not on a default PATH.

    The guest's runtime lives in its own prefix (``/opt/motet/runtime``) with
    its libraries on ``LD_LIBRARY_PATH``, so the owner's ``python`` would not
    be found; the child gets this process's interpreter and library path.
    """
    interpreter = sys.executable or "python"
    child_env = {**_child_base_env(), **env}
    child_env["PATH"] = os.pathsep.join([os.path.dirname(interpreter), child_env["PATH"]])
    library_path = os.environ.get("LD_LIBRARY_PATH")
    if library_path:
        child_env.setdefault("LD_LIBRARY_PATH", library_path)
    return interpreter, child_env


def _child_base_env() -> Dict[str, str]:
    return {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "UV_USE_IO_URING": "0"}


def preload_mcp_server() -> None:
    t0 = time.perf_counter()
    import motet.core.mcp.proxy.rootfs_stdio  # noqa: F401

    _log(f"PRELOADED seconds={time.perf_counter() - t0:.3f} role=mcp_server")


def mount_version_disk() -> str:
    """Mount an mcp bundle version's disk at ``VERSION_ROOT``: ``mounted``, ``already``, ``absent`` or ``failed: …``.

    The disk is the guest's squashfs (the golden's bundle drive, with the
    version's file bound over its placeholder).
    """
    from motet.core.seat.disks import mount_bundle_disk

    return mount_bundle_disk(VERSION_ROOT)


def run_mcp_server(ident: dict) -> int:
    """The golden cycle with an MCP server child: the wake names the service, its disk, the instance and its stream link.

    The golden (one per size class) names no service; the wake does.
    """
    from motet.core.seat.entry import run_golden_cycle
    from motet.core.seat.roles import MCP_SERVER

    server = McpServerLinkServer()

    def _on_wake(resume: dict) -> str:
        service_id = str(resume.get("service_id") or "")
        # A Docker seat runs in its server's own image: the wake carries that image's runtime config.
        image_config = resume.get("image_config") if resume.get("exec_root") == "image" else None
        disk = server.bind_service(service_id, str(resume.get("bundle") or ""), image_config=image_config)
        server.instance_key = str(resume.get("instance_key") or "")
        server.seat_id = str(resume.get("seat_id") or ident.get("seat_id") or "")
        stream_link = resume.get("stream_link")
        server.stream_link_wake = dict(stream_link) if isinstance(stream_link, dict) and stream_link.get("redis_url") else None
        if server.stream_link_wake:
            # This seat reaches Valkey through the gateway as itself, for its own link's streams only.
            os.environ["MOTET_REDIS_URL"] = str(server.stream_link_wake["redis_url"])
            os.environ["MOTET_TENANT_ID"] = str(server.stream_link_wake.get("tenant_id") or "")
        if not service_id:
            _log("MCP_SERVER_WAKE_NO_SERVICE the wake names no service_id; every spawn is refused")
        return f" service={service_id or '-'} version_disk={server.version_disk or '-'}:{disk}"

    return run_golden_cycle(server, MCP_SERVER, ident, on_wake=_on_wake)


__all__ = ["McpServerLinkServer", "VERSION_ROOT", "mount_version_disk", "preload_mcp_server", "run_mcp_server"]
