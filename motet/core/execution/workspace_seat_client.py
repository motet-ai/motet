"""
Motet - Workspace seat client: a worker's calls into its workspace seat over the seat link

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    A workspace is a seat: a Firecracker microVM or a Docker container
    with a volume mounted at ``/scratch``, one per conversation (the
    conversation workspace), per conversation and skill, per call (a
    fresh workspace), or a person's own (``workspace_id``, kept beyond
    any one conversation). This module is the worker's side of it. The broker
    resolves a kept workspace through the platform worker
    (``core.ensure_workspace_seat``) once per process and image (a call on
    a newly pinned exec image ensures it again, and the platform restarts
    a running seat on the new image) and remembers the generation each
    release must name; a fresh workspace is ensured for
    its call, never cached, and discarded when the call's session ends
    (started, not waited for).
    ``open_workspace_seat`` is that session: ``exec_in_seat``,
    ``read_in_seat``, ``read_lines_in_seat``, ``write_in_seat`` and
    ``process_in_seat`` (a managed process) and ``preview_in_seat`` (a
    preview of a managed process's port) each send one request over its
    link. ``reset_workspace`` discards a kept
    workspace (seat and volume) through the same discard a fresh one takes
    and, for the conversation's own, ends its previews (``end_previews``);
    ``discard_conversation_workspaces`` discards all of a deleted
    conversation's.

    Turns: every request names its lane (``request_turn``: the agent's
    conversation, or one background call) so the workspace knows what it
    waits for, and an ``exec`` carries what is left of the calling
    command's time limit (``limit_s``), past which the workspace does not
    run it.

    Wire: the link's proof first, a TLS 1.3 handshake keyed on the seat's
    per-life secret (``motet.core.seat.link.open_owner_link``), and inside
    it a JSON header line, then files as frames, in both directions.
    A frame is one JSON line ``{"type": "file", "path", "size", "mode"}``
    followed by exactly ``size`` raw bytes; ``{"type": "run"}`` ends the
    request's files. A frame the owner sends may add ``if_absent`` (leave
    a file already there) or ``expect_sha256`` (write only over a file
    that still has that digest). The seat reaches no store of its own, so the owner
    (this worker) moves every byte: inputs in, outputs beyond
    stdout/stderr back out, which the caller stores as artifacts.

    Exec::

        -> {"type": "exec", "argv", "cwd", "timeout", "env",
            "max_output_bytes", "network"?, "upstreams"?, "lane"?, "limit_s"?,
            "intercepts"?: {"authority", "credentials", "hold", "refresh"?}, "correlation_id"}
           file frames..., {"type": "run"}
        <- {"type": "result", "exit_code", "stdout", "stderr", "timed_out",
            "stdout_truncated", "stderr_truncated", "waited_s", "waited_own_s",
            "stopped_at_call_limit"?: true,
            "killed"?: {"for": "memory" | "disk", "note", ...},
            "network_refused"?: [{"host", "port", "reason"}, ...],
            "credential_rejected"?: [entry ids],
            "scratch": {"used_bytes", "total_bytes"}, "running": [names]}
           file frames..., {"type": "done"}

    Files::

        -> {"type": "read", "paths", "lines"?: {"offset", "limit", "max_bytes"}}
           file frames to place first..., {"type": "run"}
        <- {"type": "result", "missing", "window"?: {"offset", "lines", "total_lines",
            "size", "cut", "next_offset"}}
           file frames..., {"type": "done"}

        -> {"type": "write"}
           file frames..., {"type": "run"}
        <- {"type": "result", "written"}, {"type": "done"}
           (or {"type": "error", "message", "changed": true} when a digest moved on)

    Managed processes::

        -> {"type": "process", "action": "start", "name", "argv", "cwd", "stdin"?,
            "ready_port"? | "ready_text"?, "ready_timeout"?, "network"?}
           file frames to place under cwd..., {"type": "run"}
        <- {"type": "result", "process": {...}, "ready", "ready_note", "output"?}, {"type": "done"}

        -> {"type": "process", "action": "list" | "read" | "write" | "stop", "name"?, "offset"?,
            "wait_seconds"?, "until_exit"?, "text"?, "close"?, "grace_seconds"?}, {"type": "run"}
        <- {"type": "result", "processes" | "process", "output"?: {"text", "offset", "next_offset",
            "skipped"}, "offset"?}, {"type": "done"}

        -> {"type": "process", "action": "status"}, {"type": "run"}
        <- {"type": "result", "largest": [{"path", "bytes", "kind"}], "largest_complete",
            "processes", "previews"}, {"type": "done"}

    Previews::

        -> {"type": "preview", "action": "open", "id", "process", "port", "token", "dial"}, {"type": "run"}
        <- {"type": "result", "preview": {"id", "process", "port"}}, {"type": "done"}
        -> {"type": "preview", "action": "close" | "list", "id"?}, {"type": "run"}
        <- {"type": "result", "closed" | "previews"}, {"type": "done"}

    Every ``result`` carries ``scratch`` (``/scratch`` used and total
    bytes), ``running`` (the managed processes running) and, while the
    proxy holds a person's credentials, ``hold`` (the hold in force); for a kept
    workspace the worker records both with the time of the call
    (``workspace_usage.note_usage``). Either side may answer
    ``{"type": "error", "message"}`` in place of a result. Frames are streamed in ``FRAME_BYTES`` chunks; a file's size
    is bounded only by the artifact store it came from.

Dependencies:
    - motet.core.workers.command_invoker: dispatches the ensure, release and
      discard commands to the platform worker (sync, from a command body;
      a fresh workspace's discard is started without waiting) under the
      workspace's tenant, which the platform checks against the owner seat
    - motet.core.execution.models: the ExecutionRequest / ExecutionResult
      contract every backend speaks
    - motet.core.seat.link: ``open_owner_link`` (the proof) and ``encode_header`` (the header line)
    - motet.core.workers.sync_portal, motet.core.utils.async_helpers: waiting without holding a worker's loop
    - motet.core.distributed.seats.tenant: ``workspace_names``, the key a workspace derives
    - motet.core.distributed.seats.workspace_usage: a kept workspace's reported disk use and last call
    - motet.core.execution.workspace_delivered: the scrub of a call's delivered secrets

Usage:
    from motet.core.execution.workspace_seat_client import exec_in_seat, open_workspace_seat, read_in_seat

    with open_workspace_seat(tenant_id="acme", conversation_id="c1", bundle_id="", skill_name="",
                             image_stack="code") as seat:
        result = exec_in_seat(seat, request)
        outputs = read_in_seat(seat, ["/scratch/out.csv"])
        window = read_lines_in_seat(seat, "/scratch/app.py", offset=1, limit=200, max_bytes=48_000)
        write_in_seat(seat, [ExecutionInputFile(path="/scratch/app.py", content=b"...", mode=0o644)])

    reset_workspace(tenant_id="acme", conversation_id="c1")
    discard_conversation_workspaces(tenant_id="acme", conversation_ids=["c1"])  # a conversation delete

Notes:
    - A command's answer takes as long as the command runs. On a worker's
      loop the read waits through the loop (``_Link._recv``), and the
      connect and the request go out on a thread, so the worker's other
      commands run meanwhile. Off the loop both block their own thread.
    - ``workspace_exec.run_in_workspace`` is the one caller for commands
      and ``workspace_exec``'s file functions the one caller for files;
      the lifecycle backend decides what the seat is on each substrate.
    - A file request the seat refuses raises ``WorkspaceFileError`` with
      its cause (``WorkspaceFileChanged`` for a digest that moved on); a
      process request, ``WorkspaceProcessError``. Both are
      ``WorkspaceRequestError``.
    - A fresh workspace (``call_id``) is discarded in the session's
      ``finally``: the discard is started on the platform worker and not
      waited for, so the call's answer does not carry the stop. A discard
      that fails is logged by the platform worker (or here, when it cannot
      be sent) and left to the idle pass's sweep of fresh records.
    - The link secret never crosses the wire and is never logged: it is the
      TLS key, and the header carries none. A link is dialled only when it
      names ``proof: "tls-psk"`` (``LinkUnproven`` otherwise, before any
      connect); a handshake that fails is ``LinkUnreachable`` (nothing was
      sent), and the worker ensures the workspace once more. There is no
      plaintext fallback.
    - A kept workspace's request that brings ``intercepts`` (each names
      its ``hold``) is handed with its answer to
      ``workspace_refresh.delivered``, which keeps the hold the seat took
      with the workspace, so the platform can renew a held sign-in while
      the workspace is kept awake.
    - ``exec_in_seat(..., delivered=...)`` sends a skill's secrets for that
      call itself (``delivery: env | file``) and scrubs every exact copy of
      each value from what comes back (``workspace_delivered``); no other
      request carries one.
    - ``exec_in_seat(..., on_output=...)`` sends ``stream_output``: the
      seat's ``output`` lines, read before its answer, are handed to the
      sink: a piece as (stream, text, skipped), the cap's line as ``truncated()``; a
      sink that raises is logged and the exec goes on.
    - An exec request with ``list_written`` asks the seat for the files the
      argv wrote; its ``written`` answer (paths relative to ``/scratch``)
      comes back under ``/scratch`` as ``written_files``.
    - A call's command line and output (up to ``TENANT_LOG_MAX_LINES``
      of each stream) go to the tenant's seat log from here, sealed under
      the tenant's key (``log_exec``, source ``workspace``, the calling
      command's id); the workspace seat holds no key and writes none.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import ssl
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Protocol, Sequence, Tuple, Type

import structlog

from motet.core.distributed.seats.workspace_usage import note_usage, parse_scratch
from motet.core.seat.workspace_server import LANE_KEY, LIMIT_KEY
from motet.core.utils.async_helpers import run_blocking_io
from motet.core.workers.concurrency_primitives import WorkerLock
from motet.core.workers.sync_portal import has_command_portal, portal_await

from motet_sdk.process.delivered import DELIVERED_KEY

from .models import ExecutionInputFile, ExecutionRequest, ExecutionResult, ScratchUsage
from .output_artifacts import Output
from .workspace_delivered import DeliveredScrub

logger = structlog.get_logger(__name__)

BACKEND_ID = "workspace-seat"
FRAME_BYTES = 1024 * 1024
# A link is a hop on the host's slot network (or across the VPC) to a seat
# that has already reported itself listening: a live connect takes
# milliseconds. A released seat's slot drops packets rather than refusing
# them, so this bounds how long a stale cached link holds a call before it
# re-ensures the seat (20 s here made every call after a release wait 20 s).
LINK_CONNECT_TIMEOUT_S = 3.0
MAX_LINE_BYTES = 64 * 1024 * 1024
MAX_OUTPUT_FILE_BYTES = 512 * 1024 * 1024  # an output the seat sends back; the artifact store caps it again
FILE_REQUEST_TIMEOUT_S = 120.0  # a read or write moves bytes on the seat's own disk; no command runs
# A process request answers at once, past its own bounded wait (a start's readiness, 30 s when it names
# none; a read's wait; a stop's grace): this is the room beyond that wait.
PROCESS_REQUEST_TIMEOUT_S = 60.0
PROCESS_READY_DEFAULT_S = 30.0
# A conversation delete waits this long for its workspaces' discards (each a
# stop and a volume forget); what is still running after it is the idle pass's.
CONVERSATION_DISCARD_TIMEOUT_S = 90


class WorkspaceSeatBroker:
    """Resolves and releases workspace seats for the worker seat this process is."""

    def __init__(self) -> None:
        self._links: Dict[str, Dict[str, Any]] = {}  # workspace_key -> the ensure answer
        self._lock = WorkerLock()

    # --- command dispatch (sync, from a command body) ---

    @staticmethod
    def _dispatch(
        factory: Any, data: Any, *, tenant_id: str, timeout_seconds: int, identity: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Run a seat command on the platform worker under the workspace's tenant (and a person's ``identity``)."""
        from motet.core.workers.platform_request import unwrap_command_data
        from motet.core.workers.command_invoker import new_global_invoker
        from motet.core.workers.worker_utils import PLATFORM_TARGET

        task_id = str(uuid.uuid4())
        cmd = factory(
            task_id=task_id, conversation_id=f"workspace-seat-{task_id}", tenant_id=tenant_id, data=data,
            target_worker_id=PLATFORM_TARGET, timeout_seconds=timeout_seconds, **(identity or {}),
        )
        new_global_invoker.initialize()
        return unwrap_command_data(new_global_invoker.execute_command(cmd, target_worker_id=PLATFORM_TARGET))

    @staticmethod
    def _send(factory: Any, data: Any, *, tenant_id: str, timeout_seconds: int) -> str:
        """Start a seat command on the platform worker under the workspace's tenant without waiting; the worker id."""
        from motet.core.workers.command_invoker import new_global_invoker
        from motet.core.workers.worker_utils import PLATFORM_TARGET

        task_id = str(uuid.uuid4())
        cmd = factory(
            task_id=task_id, conversation_id=f"workspace-seat-{task_id}", tenant_id=tenant_id, data=data,
            target_worker_id=PLATFORM_TARGET, timeout_seconds=timeout_seconds,
        )
        new_global_invoker.initialize()
        return new_global_invoker.start(cmd, target_worker_id=PLATFORM_TARGET)

    def resolve(
        self, *, tenant_id: str, conversation_id: str, bundle_id: str, skill_name: str, image_stack: str,
        oci_image_ref: str = "", call_id: str = "", network: Optional[Dict[str, Any]] = None, workspace_id: str = "",
    ) -> Dict[str, Any]:
        """The seat for this workspace: a kept one ensured once per process, image and network policy (re-ensured
        when its link is gone), a fresh one per call."""
        from motet.core.commands.builtin.tenancy import ensure_workspace_seat
        from motet.core.commands.command_data_classes import EnsureWorkspaceSeatData
        from motet.core.distributed.seats.tenant import workspace_names
        from motet.core.workers.worker_utils import get_worker_id

        key = workspace_names(
            tenant_id=tenant_id, conversation_id=conversation_id, bundle_id=bundle_id, skill_name=skill_name,
            call_id=call_id, workspace_id=workspace_id,
        )["workspace_key"]
        if not call_id:
            with self._lock:
                known = self._links.get(key)
            # A link ensured for another image or network policy (a new version of the skill) is ensured again.
            if known is not None and known.get("oci_image_ref") == (oci_image_ref or "") and known.get("network") == network:
                return known
        data = EnsureWorkspaceSeatData(
            tenant_id=tenant_id, conversation_id=conversation_id, bundle_id=bundle_id, skill_name=skill_name,
            image_stack=image_stack, owner_seat_id=get_worker_id(), oci_image_ref=oci_image_ref or "",
            call_id=call_id, network=network, workspace_id=workspace_id,
        )
        answer = self._dispatch(ensure_workspace_seat, data, tenant_id=tenant_id, timeout_seconds=300)
        link = answer.get("link") or {}
        if not link.get("host"):
            raise RuntimeError(f"ensure_workspace_seat returned no link for workspace {key}: {answer}")
        resolved = {
            "workspace_key": key, "seat_id": str(answer.get("seat_id") or ""), "generation": int(answer.get("generation") or 0),
            "host": str(link["host"]), "port": int(link["port"]), "secret": str(link.get("secret") or ""),
            "proof": str(link.get("proof") or ""),
            "volume_id": str(answer.get("volume_id") or ""),
            "bundle": str(answer.get("bundle") or ""), "tenant_id": tenant_id, "oci_image_ref": oci_image_ref or "",
            "network": network,
        }
        logger.info(
            "workspace_seat_resolved", workspace_key=key, seat_id=resolved["seat_id"], volume_id=resolved["volume_id"], fresh=bool(call_id), timings=answer.get("timings"),
        )
        if not call_id:  # a fresh workspace ends with its call: nothing to reuse
            with self._lock:
                self._links[key] = resolved
        return resolved

    def forget(self, workspace_key: str) -> None:
        """Drop a link that no longer answers; the next call re-ensures."""
        with self._lock:
            self._links.pop(workspace_key, None)

    def release(self, workspace_key: str, *, keep_memory: bool = True) -> Optional[Dict[str, Any]]:
        from motet.core.commands.builtin.tenancy import release_workspace_seat
        from motet.core.commands.command_data_classes import ReleaseWorkspaceSeatData

        with self._lock:
            known = self._links.pop(workspace_key, None)
        if known is None:
            return None
        tenant_id = known["tenant_id"]
        data = ReleaseWorkspaceSeatData(
            seat_id=known["seat_id"], tenant_id=tenant_id, keep_memory=keep_memory, generation=known["generation"],
        )
        return self._dispatch(release_workspace_seat, data, tenant_id=tenant_id, timeout_seconds=120)

    def discard(self, link: Dict[str, Any], identity: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """Stop a workspace and forget its volume (``core.discard_workspace_seat``)."""
        from motet.core.commands.builtin.tenancy import discard_workspace_seat
        from motet.core.commands.command_data_classes import DiscardWorkspaceSeatData

        data = DiscardWorkspaceSeatData(seat_id=link["seat_id"], tenant_id=link["tenant_id"], generation=link["generation"])
        return self._dispatch(discard_workspace_seat, data, tenant_id=link["tenant_id"], timeout_seconds=120,
                              identity=identity)

    def send_discard(self, link: Dict[str, Any]) -> str:
        """Start ``core.discard_workspace_seat`` for a fresh workspace and return without waiting for it."""
        from motet.core.commands.builtin.tenancy import discard_workspace_seat
        from motet.core.commands.command_data_classes import DiscardWorkspaceSeatData

        data = DiscardWorkspaceSeatData(seat_id=link["seat_id"], tenant_id=link["tenant_id"], generation=link["generation"])
        return self._send(discard_workspace_seat, data, tenant_id=link["tenant_id"], timeout_seconds=120)

    def discard_conversations(
        self, *, tenant_id: str, conversation_ids: Sequence[str], identity: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Discard every workspace of deleted conversations (``core.discard_conversation_workspaces``)."""
        from motet.core.commands.builtin.tenancy import discard_conversation_workspaces
        from motet.core.commands.command_data_classes import DiscardConversationWorkspacesData

        data = DiscardConversationWorkspacesData(tenant_id=tenant_id, conversation_ids=list(conversation_ids))
        return self._dispatch(discard_conversation_workspaces, data, tenant_id=tenant_id,
                              timeout_seconds=CONVERSATION_DISCARD_TIMEOUT_S, identity=identity)

    def reset(
        self, *, tenant_id: str, conversation_id: str, bundle_id: str, skill_name: str,
        identity: Optional[Dict[str, str]] = None, workspace_id: str = "",
    ) -> Dict[str, Any]:
        """Discard a kept workspace, whatever ensure made it; its next call starts from an empty ``/scratch``."""
        from motet.core.distributed.seats.tenant import workspace_names

        names = workspace_names(tenant_id=tenant_id, conversation_id=conversation_id, bundle_id=bundle_id,
                                skill_name=skill_name, workspace_id=workspace_id)
        self.forget(names["workspace_key"])
        # Generation 0: the discard is not tied to one ensure, so no newer ensure supersedes it.
        return self.discard({"seat_id": names["seat_id"], "tenant_id": tenant_id, "generation": 0}, identity)


_broker: Optional[WorkspaceSeatBroker] = None
_broker_lock = WorkerLock()


def get_workspace_seat_broker() -> WorkspaceSeatBroker:
    global _broker
    with _broker_lock:
        if _broker is None:
            _broker = WorkspaceSeatBroker()
        return _broker


# --- the link ---

async def _readable(sock: socket.socket, timeout_s: Optional[float]) -> None:
    """Return once ``sock`` has bytes; ``TimeoutError`` past ``timeout_s``."""
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    fd = sock.fileno()
    loop.add_reader(fd, lambda: None if ready.done() else ready.set_result(None))
    try:
        await asyncio.wait_for(ready, timeout_s)
    finally:
        loop.remove_reader(fd)


class _Link:
    """One connection to the seat's link server: JSON lines and raw byte frames.

    A read waits as long as the seat's command runs, so on a worker's loop
    it waits through the loop: the worker's other commands run meanwhile.
    """

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buf = b""

    def send_line(self, obj: Dict[str, Any]) -> None:
        self._sock.sendall(json.dumps(obj).encode("utf-8") + b"\n")

    def send_file(self, item: ExecutionInputFile) -> None:
        content = item.content or b""
        frame: Dict[str, Any] = {"type": "file", "path": item.path, "size": len(content), "mode": int(item.mode or 0o644)}
        if item.if_absent:
            frame["if_absent"] = True
        if item.expect_sha256:
            frame["expect_sha256"] = item.expect_sha256
        self.send_line(frame)
        for i in range(0, len(content), FRAME_BYTES):
            self._sock.sendall(content[i:i + FRAME_BYTES])

    def _recv(self, size: int) -> bytes:
        """The next bytes, within the socket's timeout."""
        if not has_command_portal():
            return self._sock.recv(size)
        limit = self._sock.gettimeout()
        cutoff = None if limit is None else time.monotonic() + limit
        self._sock.settimeout(0)
        try:
            while True:
                try:
                    return self._sock.recv(size)
                except (ssl.SSLWantReadError, BlockingIOError):
                    portal_await(_readable(self._sock, None if cutoff is None else max(0.0, cutoff - time.monotonic())))
        finally:
            self._sock.settimeout(limit)

    def read_line(self) -> Dict[str, Any]:
        while b"\n" not in self._buf:
            chunk = self._recv(65536)
            if not chunk:
                raise RuntimeError("workspace seat closed the link without an answer")
            self._buf += chunk
            if len(self._buf) > MAX_LINE_BYTES:
                raise RuntimeError("workspace seat answer exceeded the size limit")
        line, self._buf = self._buf.split(b"\n", 1)
        return json.loads(line.decode("utf-8")) if line else {}

    def read_bytes(self, size: int) -> bytes:
        while len(self._buf) < size:
            chunk = self._recv(min(FRAME_BYTES, size - len(self._buf)) or 1)
            if not chunk:
                raise RuntimeError("workspace seat closed the link mid-file")
            self._buf += chunk
        data, self._buf = self._buf[:size], self._buf[size:]
        return data

    def read_files(self) -> List[Dict[str, Any]]:
        """Frames after the result line, up to ``done``."""
        files: List[Dict[str, Any]] = []
        while True:
            line = self.read_line()
            kind = line.get("type")
            if kind == "done":
                return files
            if kind != "file":
                raise RuntimeError(f"workspace seat sent {kind!r} where a file or done was expected")
            size = int(line.get("size") or 0)
            if size > MAX_OUTPUT_FILE_BYTES:
                raise RuntimeError(f"workspace seat output {line.get('path')!r} is {size} bytes; the limit is {MAX_OUTPUT_FILE_BYTES}")
            files.append({"path": str(line.get("path") or ""), "mode": int(line.get("mode") or 0o644), "content": self.read_bytes(size)})


class OutputSink(Protocol):
    """Told what a streamed exec sends while it runs: each piece of output, and once if it stopped at the cap."""

    def __call__(self, stream: str, text: str, skipped: int = 0) -> None:
        """A piece of output; ``stream`` is "stdout" or "stderr"; ``skipped`` bytes were dropped before it."""

    def truncated(self) -> None:
        """The seat stopped streaming at its cap; the result carries the rest."""


def _exchange(
    link: Dict[str, Any], header: Dict[str, Any], files: Sequence[ExecutionInputFile], *, timeout_s: float,
    on_output: Optional[OutputSink] = None, deadline_s: Optional[float] = None, until: Optional[float] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Header, input frames, ``run``; then any ``output`` lines, the answer line and the output frames up to ``done``.

    ``timeout_s`` bounds each read. ``deadline_s``, when given, bounds the
    whole exchange from the connect on: a seat that keeps sending
    ``waiting`` or ``output`` lines past it gets ``TimeoutError``.
    ``until`` (``time.monotonic``) is when the calling command's time limit
    ends: the header says what is left of it as it is sent (``limit_s``),
    so a slow start of the workspace is not added to it.

    The link's proof comes first: only a link that names ``proof:
    "tls-psk"`` and holds a secret is dialled (``LinkUnproven`` before any
    connect otherwise), and the header goes only once the TLS handshake
    keyed on the secret has completed. A handshake that fails (a listener
    without the secret, a plaintext one, one that shows a certificate) is
    ``LinkUnreachable``: nothing was sent.
    """
    from motet.core.seat.link import LINK_PROOF, encode_header, open_owner_link

    secret = str(link.get("secret") or "")
    if link.get("proof") != LINK_PROOF or not secret:
        raise LinkUnproven(f"the workspace seat's link does not name the proof {LINK_PROOF!r} (proof="
                           f"{link.get('proof')!r}, secret {'set' if secret else 'missing'}); nothing is sent to it")

    cutoff = None if deadline_s is None else time.monotonic() + float(deadline_s)

    def _next(sock: socket.socket) -> None:
        if cutoff is None:
            return
        left = cutoff - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"workspace seat exchange passed its {deadline_s:.0f} s deadline")
        sock.settimeout(min(float(timeout_s), left))

    def _send() -> socket.socket:
        """Connect, prove the link and send the request."""
        try:
            plain = socket.create_connection((link["host"], int(link["port"])), timeout=LINK_CONNECT_TIMEOUT_S)
        except OSError as exc:
            raise LinkUnreachable(str(exc)) from exc
        try:
            sock = open_owner_link(plain, secret)  # the handshake, within the connect timeout
        except (ssl.SSLError, OSError) as exc:
            raise LinkUnreachable(f"the workspace seat did not prove its link: {exc}") from exc
        try:
            sock.settimeout(timeout_s)
            wire = _Link(sock)
            limit = {} if until is None else {LIMIT_KEY: round(until - time.monotonic(), 2)}
            sock.sendall(encode_header({**header, **limit}))
            for item in files:
                wire.send_file(item)
            wire.send_line({"type": "run"})
        except BaseException:
            sock.close()
            raise
        return sock

    with run_blocking_io(_send) as sock:  # on a thread: a connect or a large file must not hold a worker's loop
        wire = _Link(sock)
        _next(sock)
        answer = wire.read_line()
        while answer.get("type") in ("output", "waiting"):  # waiting: another request holds the link
            if answer["type"] == "output":
                _pass_output(on_output, answer)
            _next(sock)
            answer = wire.read_line()
        _next(sock)
        outputs = wire.read_files() if answer.get("type") == "result" else []
    return answer, outputs


def _pass_output(on_output: Optional[OutputSink], line: Dict[str, Any]) -> None:
    """Hand one streamed ``output`` line on; a sink that fails is logged and the exec goes on."""
    if on_output is None:
        return
    try:
        if line.get("truncated"):
            on_output.truncated()
        else:
            on_output(str(line.get("stream") or "stdout"), str(line.get("text") or ""), int(line.get("skipped") or 0))
    except Exception as exc:  # the command's result must not depend on its live view
        logger.warning("workspace_seat_output_sink_failed", error_type=type(exc).__name__, error=str(exc))


class LinkUnreachable(OSError):
    """The link could not be connected to, or its listener did not prove the secret: nothing reached the seat."""


class LinkUnproven(LinkUnreachable):
    """The link does not name the proof, or has no secret: it is not dialled at all (the platform's ensure raises it
    too for such an answer)."""


def _linked_exchange(
    resolve: Dict[str, Any], header: Dict[str, Any], files: Sequence[ExecutionInputFile], *, timeout_s: float,
    on_output: Optional[OutputSink] = None, until: Optional[float] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    """Resolve the workspace's link and make one exchange; returns (link, answer, outputs).

    A cached link goes stale when its seat moves on: a Firecracker wake
    brings a new link secret (and a slot address another seat may reuse), a
    Docker re-mint a new secret under the same name, a park no listener at
    all. When nothing reached the seat (the connect failed, the listener
    did not prove this link's secret, or the link names no proof) the link
    is dropped and the exchange made once more against a fresh ensure.
    A failure after the request was delivered is not retried (an exec may
    have run). A request that finds another on the link waits on the seat
    for its turn (the seat sends ``waiting`` lines meanwhile).
    """
    broker = get_workspace_seat_broker()
    for attempt in (1, 2):
        link = broker.resolve(**resolve)
        try:
            answer, outputs = _exchange(link, header, files, timeout_s=timeout_s, on_output=on_output, until=until)
        except LinkUnreachable as exc:
            broker.forget(link["workspace_key"])
            if attempt == 1:
                logger.info("workspace_seat_link_stale", seat_id=link["seat_id"],
                            reason="unproven" if isinstance(exc, LinkUnproven) else "unreachable")
                continue
            raise
        except (OSError, RuntimeError, ValueError):
            broker.forget(link["workspace_key"])  # the next call re-ensures
            raise
        scratch = parse_scratch(answer.get("scratch"))
        if scratch is not None:
            note_usage(link["tenant_id"], link["seat_id"], scratch, running=answer.get("running") or ())
        if "intercepts" in header:
            # A request that brought a person's credentials: the hold the seat took is kept with the workspace,
            # for a kept-awake workspace's renewal.
            from .workspace_refresh import delivered

            delivered(link, header, answer)
        return link, answer, outputs
    raise RuntimeError("unreachable")  # the loop always returns or raises


# A command's metadata key naming the background call it runs for; the commands it starts carry it on.
BACKGROUND_CALL_KEY = "workspace_background_call"
# Kept back from a call's time limit, so the workspace's answer reaches the caller before the caller gives up.
LIMIT_ANSWER_MARGIN_S = 2.0


def request_turn(kind: str) -> Dict[str, Any]:
    """The header keys that say whose turn a request takes: its lane, and for an ``exec`` what is left of the
    calling command's time limit.

    Both come from the running command, never from the model. A lane is one
    agent's own tool calls (its conversation), or one call it runs in the
    background (``BACKGROUND_CALL_KEY``). A request made outside a tool call
    (the person's file view, a preview they open, a renewal) names none, so
    it waits for no other request's lane.
    """
    from motet.core.commands.command_data_classes import ToolExecutionData
    from motet.core.commands.context.core import get_motet_context_optional, remaining_command_timeout_seconds

    motet = get_motet_context_optional()
    command = getattr(motet, "_command", None)
    if motet is None or command is None:
        return {}
    turn: Dict[str, Any] = {}
    if isinstance(getattr(command, "data", None), ToolExecutionData) and motet.conversation_id:
        call = str(motet.metadata.get(BACKGROUND_CALL_KEY) or "")
        turn[LANE_KEY] = f"{motet.conversation_id}:{call}" if call else str(motet.conversation_id)
    left = remaining_command_timeout_seconds(command) if kind == "exec" else None
    if left is not None:
        turn[LIMIT_KEY] = round(left - min(LIMIT_ANSWER_MARGIN_S, left / 10), 2)
    return turn


# Lines of each stream one command puts in the tenant's seat log.
TENANT_LOG_MAX_LINES = 400


def log_exec(argv: List[str], exit_code: int, duration: Any, out: str, err: str, command_id: Optional[str]) -> None:
    """One workspace command's run in the tenant's seat log: the command line, then its output (capped).

    Written here, by the worker that holds the tenant's key, so the output
    is sealed (``tenant_log``, source ``workspace``); the workspace seat
    holds none.
    """
    import shlex

    from motet.core.seat import tenant_log

    took = f", {duration}s" if duration is not None else ""
    tenant_log.emit(f"$ {shlex.join(argv)}  (exit {exit_code}{took})", source="workspace", stream="stdout",
                    command_id=command_id)
    for stream, text in (("stdout", out), ("stderr", err)):
        lines = (text or "").splitlines()
        for line in lines[:TENANT_LOG_MAX_LINES]:
            tenant_log.emit(line, source="workspace", stream=stream, command_id=command_id)
        if len(lines) > TENANT_LOG_MAX_LINES:
            tenant_log.emit(f"... {len(lines) - TENANT_LOG_MAX_LINES} more {stream} lines", source="workspace",
                            stream=stream, command_id=command_id)


class WorkspaceSeat:
    """One session with one workspace seat: each ``exchange`` is a request over its link.

    A kept workspace's exchanges go through the broker's cache and its
    stale-link retry. A fresh workspace (``call_id``) is ensured on the
    session's first exchange, so a failed ensure is that exchange's error,
    and every later exchange uses the same link (a retry would make another
    workspace).
    """

    def __init__(self, scope: Dict[str, Any], call_id: str = "") -> None:
        self._scope = scope
        self._call_id = call_id
        self.fresh_link: Optional[Dict[str, Any]] = None

    @property
    def conversation_id(self) -> str:
        return str(self._scope.get("conversation_id") or "")

    @property
    def call_id(self) -> str:
        return self._call_id

    def exchange(
        self, header: Dict[str, Any], files: Sequence[ExecutionInputFile], *, timeout_s: float,
        on_output: Optional[OutputSink] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
        turn = request_turn(str(header.get("type") or ""))
        limit = turn.pop(LIMIT_KEY, None)  # counted from here, whatever the workspace takes to start
        until = None if limit is None else time.monotonic() + limit
        header = {**header, **turn}
        if not self._call_id:
            return _linked_exchange(self._scope, header, files, timeout_s=timeout_s, on_output=on_output, until=until)
        if self.fresh_link is None:
            self.fresh_link = get_workspace_seat_broker().resolve(**self._scope, call_id=self._call_id)
        answer, outputs = _exchange(self.fresh_link, header, files, timeout_s=timeout_s, on_output=on_output,
                                    until=until)
        return self.fresh_link, answer, outputs


@contextlib.contextmanager
def open_workspace_seat(
    *, tenant_id: str, conversation_id: str, bundle_id: str, skill_name: str, image_stack: str,
    oci_image_ref: str = "", call_id: str = "", network: Optional[Dict[str, Any]] = None, workspace_id: str = "",
) -> Iterator[WorkspaceSeat]:
    """A session with the workspace these names derive (a person's own by ``workspace_id``); a fresh one
    (``call_id``) is discarded when it ends."""
    scope = dict(
        tenant_id=tenant_id, conversation_id=conversation_id, bundle_id=bundle_id, skill_name=skill_name,
        image_stack=image_stack, oci_image_ref=oci_image_ref or "", network=network, workspace_id=workspace_id,
    )
    seat = WorkspaceSeat(scope, call_id=call_id)
    try:
        yield seat
    finally:
        if seat.fresh_link is not None:
            _discard_fresh(seat.fresh_link, call_id)


def _discard_fresh(link: Dict[str, Any], call_id: str) -> None:
    """Send a fresh workspace's discard after its call, without waiting for it.

    The call's answer does not wait for the stop and the forget. The
    platform worker logs a discard that fails (``workspace_seat_discard_failed``)
    and the idle pass's sweep of fresh records finishes it; one that cannot
    be sent is logged here and left to the same sweep.
    """
    try:
        get_workspace_seat_broker().send_discard(link)
    except Exception as exc:  # the call's own answer stands; the idle pass sweeps fresh records
        logger.warning("workspace_fresh_discard_not_sent", seat_id=link["seat_id"], call_id=call_id,
                       error_type=type(exc).__name__, error=str(exc))


def exec_in_seat(
    seat: WorkspaceSeat, request: ExecutionRequest, on_output: Optional[OutputSink] = None,
    upstreams: Optional[List[Dict[str, str]]] = None, intercepts: Optional[Dict[str, Any]] = None,
    delivered: Optional[List[Dict[str, str]]] = None,
) -> ExecutionResult:
    """Run one argv in the session's workspace; a link or seat failure is the result's ``error``.

    ``on_output`` asks the seat to stream the argv's output while it runs
    and is told each piece; the result still carries the captured output.
    ``upstreams`` (a skill's credentialed upstreams with their values),
    ``intercepts`` (the Lockbox entries a person lets the workspace's code
    use, with their values and leaf certificates) and ``delivered`` (a
    skill's secrets given to this call itself, ``delivery: env | file``) go
    on this request's header only. Every exact copy of a delivered value
    is replaced with ``***`` in what comes back (``DeliveredScrub``): the
    streamed output, stdout, stderr, the error and the output files, before
    the seat log or the caller sees them.
    """
    scrub = DeliveredScrub.of(delivered)
    sink = scrub.sink(on_output) if scrub is not None and on_output is not None else None
    try:
        result = _exec_in_seat(seat, request, sink or on_output, upstreams, intercepts, delivered, scrub)
    finally:
        if sink is not None:
            sink.flush()
    return result


def _exec_in_seat(
    seat: WorkspaceSeat, request: ExecutionRequest, on_output: Optional[OutputSink],
    upstreams: Optional[List[Dict[str, str]]], intercepts: Optional[Dict[str, Any]],
    delivered: Optional[List[Dict[str, str]]], scrub: Optional[DeliveredScrub],
) -> ExecutionResult:
    timeout = float(request.timeout_seconds or 300)
    header = {
        "type": "exec", "argv": list(request.argv), "cwd": request.cwd, "timeout": timeout,
        "max_output_bytes": int(request.max_output_bytes), "correlation_id": request.correlation_id or "",
    }
    if request.network is not None:
        header["network"] = request.network
    if upstreams is not None:
        header["upstreams"] = upstreams
    if intercepts is not None:
        header["intercepts"] = intercepts
    if delivered:
        header[DELIVERED_KEY] = delivered
    if request.list_written:
        header["list_written"] = True
    if on_output is not None:
        header["stream_output"] = True
    try:
        link, answer, outputs = seat.exchange(header, request.input_files or [], timeout_s=timeout + 30.0,
                                              on_output=on_output)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("workspace_seat_exec_failed", conversation_id=seat.conversation_id, call_id=seat.call_id,
                       correlation_id=request.correlation_id, error=str(exc))
        return ExecutionResult(exit_code=-1, backend=BACKEND_ID, backend_ref="", error=str(exc))
    if scrub is not None:
        answer = scrub.value(answer)
        outputs = [{**f, "content": scrub.value(f["content"])} for f in outputs]
    if answer.get("type") != "result":
        return ExecutionResult(
            exit_code=-1, backend=BACKEND_ID, backend_ref=link["seat_id"],
            error=str(answer.get("message") or f"workspace seat answered {answer.get('type')!r}"),
        )
    result = ExecutionResult(
        exit_code=int(answer.get("exit_code", -1)), stdout=str(answer.get("stdout") or ""), stderr=str(answer.get("stderr") or ""),
        timed_out=bool(answer.get("timed_out")), stdout_truncated=bool(answer.get("stdout_truncated")),
        stderr_truncated=bool(answer.get("stderr_truncated")), backend=BACKEND_ID, backend_ref=link["seat_id"],
    )
    result.stopped_at_call_limit = bool(answer.get("stopped_at_call_limit"))
    result.waited_s = float(answer.get("waited_s") or 0.0) + float(answer.get("waited_own_s") or 0.0)
    scratch = parse_scratch(answer.get("scratch"))
    if scratch is not None:
        result.scratch = ScratchUsage(**scratch)
    result.network_refused = [dict(row) for row in answer.get("network_refused") or [] if isinstance(row, dict)]
    result.credential_rejected = [str(name) for name in answer.get("credential_rejected") or []]
    killed = answer.get("killed")
    if isinstance(killed, dict) and killed.get("for") in ("memory", "disk"):
        result.killed_for, result.killed_note = killed["for"], str(killed.get("note") or "")
    if request.list_written:
        result.written_files = [f"/scratch/{p}" for p in answer.get("written") or []]
        result.written_truncated = bool(answer.get("written_truncated"))
    log_exec(list(request.argv), result.exit_code, answer.get("duration_s"), result.stdout, result.stderr,
             request.correlation_id or None)
    if outputs:
        # Files the seat collected from the call's output directory; the
        # caller stores them as artifacts (the seat has no store of its own).
        result.output_files = [ExecutionInputFile(path=f["path"], content=f["content"], mode=f["mode"]) for f in outputs]
    return result


def read_in_seat(seat: WorkspaceSeat, paths: List[str], files: Sequence[ExecutionInputFile] = ()) -> List[Output]:
    """Files under the workspace's ``/scratch`` by path: ``(path, bytes, None)`` each, or ``(path, None, reason)``.

    How a caller captures a call's outputs from a seat: the volume is the
    seat's, so the owner asks over the link instead of reading a container.
    ``files`` are placed before the read.
    """
    wanted = [str(p) for p in paths]
    try:
        _link, answer, outputs = seat.exchange({"type": "read", "paths": wanted}, files, timeout_s=FILE_REQUEST_TIMEOUT_S)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("workspace_seat_read_failed", conversation_id=seat.conversation_id, call_id=seat.call_id,
                       error=str(exc))
        return [(p, None, str(exc)) for p in wanted]
    if answer.get("type") != "result":
        reason = str(answer.get("message") or f"workspace seat answered {answer.get('type')!r}")
        return [(p, None, reason) for p in wanted]
    # The seat names files relative to /scratch; hand them back under the paths asked for.
    by_rel = {f["path"]: f["content"] for f in outputs}
    found: List[Output] = []
    for raw in wanted:
        content = by_rel.get(raw[len("/scratch/"):] if raw.startswith("/scratch/") else raw.lstrip("/"))
        found.append((raw, content, None) if content is not None else (raw, None, f"{raw} is not in the workspace"))
    return found


class WorkspaceRequestError(RuntimeError):
    """A request the workspace could not answer; the message is the cause."""


class WorkspaceFileError(WorkspaceRequestError):
    """A file request the workspace could not answer; the message is the cause."""


class WorkspaceFileChanged(WorkspaceFileError):
    """A write refused because its file changed since it was read."""


class WorkspaceProcessError(WorkspaceRequestError):
    """A process request the workspace refused or could not answer; the message is the cause."""


class WorkspacePreviewError(WorkspaceRequestError):
    """A preview request the workspace refused or could not answer; the message is the cause."""


@dataclass(frozen=True)
class LineWindow:
    """A window of a file's lines, and where it sits in the file."""

    content: bytes
    offset: int
    lines: int
    total_lines: int
    size: int
    cut: bool
    next_offset: Optional[int]


def _request(
    seat: WorkspaceSeat, header: Dict[str, Any], files: Sequence[ExecutionInputFile], *, timeout_s: float,
    error: Type[WorkspaceRequestError] = WorkspaceFileError,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """One file or process request; anything but a result raises ``error`` with the seat's cause."""
    try:
        _link, answer, outputs = seat.exchange(header, files, timeout_s=timeout_s)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("workspace_seat_request_failed", request=header.get("type"), action=header.get("action"),
                       conversation_id=seat.conversation_id, error=str(exc))
        raise error(f"the workspace could not be reached: {exc}") from exc
    if answer.get("type") != "result":
        message = str(answer.get("message") or f"workspace seat answered {answer.get('type')!r}")
        raise (WorkspaceFileChanged if answer.get("changed") else error)(message)
    return answer, outputs


def _file_request(
    seat: WorkspaceSeat, header: Dict[str, Any], files: Sequence[ExecutionInputFile],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    return _request(seat, header, files, timeout_s=FILE_REQUEST_TIMEOUT_S)


def process_in_seat(
    seat: WorkspaceSeat, header: Dict[str, Any], files: Sequence[ExecutionInputFile] = (),
) -> Dict[str, Any]:
    """One ``process`` request (``action``: start, list, read, write, stop, status); its answer. ``WorkspaceProcessError`` with the cause.

    The link waits for the request's own bounded waits (a start's
    readiness, a read's ``wait_seconds``, a stop's grace) and
    ``PROCESS_REQUEST_TIMEOUT_S`` beyond them.
    """
    waited = sum(float(header.get(key) or 0) for key in ("ready_timeout", "wait_seconds", "grace_seconds"))
    if header.get("action") == "start" and header.get("ready_timeout") is None:
        waited += PROCESS_READY_DEFAULT_S
    answer, _outputs = _request(seat, {**header, "type": "process"}, files,
                                timeout_s=waited + PROCESS_REQUEST_TIMEOUT_S, error=WorkspaceProcessError)
    return answer


def preview_in_seat(seat: WorkspaceSeat, header: Dict[str, Any]) -> Dict[str, Any]:
    """One ``preview`` request (``action``: open, close, list); its answer. ``WorkspacePreviewError`` with the cause."""
    answer, _outputs = _request(seat, {**header, "type": "preview"}, (), timeout_s=PROCESS_REQUEST_TIMEOUT_S,
                                error=WorkspacePreviewError)
    return answer


def read_lines_in_seat(
    seat: WorkspaceSeat, path: str, *, offset: int, limit: int, max_bytes: int,
    files: Sequence[ExecutionInputFile] = (),
) -> LineWindow:
    """Lines ``offset`` (1-based) onward of one file under ``/scratch``, at most ``limit`` lines and ``max_bytes``."""
    header = {"type": "read", "paths": [path], "lines": {"offset": offset, "limit": limit, "max_bytes": max_bytes}}
    answer, outputs = _file_request(seat, header, files)
    window = answer.get("window")
    if not outputs or not isinstance(window, dict):
        raise WorkspaceFileError(f"{path} is not a file in the workspace")
    return LineWindow(
        content=outputs[0]["content"], offset=int(window.get("offset") or 1), lines=int(window.get("lines") or 0),
        total_lines=int(window.get("total_lines") or 0), size=int(window.get("size") or 0), cut=bool(window.get("cut")),
        next_offset=int(window["next_offset"]) if window.get("next_offset") is not None else None,
    )


def write_in_seat(seat: WorkspaceSeat, files: Sequence[ExecutionInputFile], *,
                  intercepts: Optional[Dict[str, Any]] = None) -> List[str]:
    """Write files under ``/scratch``; returns the paths written (relative to it). A changed file raises ``WorkspaceFileChanged``.

    ``intercepts`` (a person's credentials for the workspace's proxy, as an
    exec's) replace what the proxy holds before the files are written; None
    keeps what it holds.
    """
    header: Dict[str, Any] = {"type": "write"}
    if intercepts is not None:
        header["intercepts"] = intercepts
    answer, _outputs = _file_request(seat, header, files)
    return [str(p) for p in answer.get("written") or []]


def discard_conversation_workspaces(
    *, tenant_id: str, conversation_ids: Sequence[str], identity: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Discard every workspace and MCP server seat of these deleted conversations; returns the platform's report.

    The platform writes their tombstones first, so a workspace whose
    discard fails (``errors`` in the report) is retried by the idle pass;
    an MCP server seat whose discard fails is named in ``errors`` too.
    ``mcp_server_seats_discarded`` lists the MCP server seats that went.
    Raises when the platform could not be asked.
    """
    answer = get_workspace_seat_broker().discard_conversations(tenant_id=tenant_id, conversation_ids=conversation_ids,
                                                               identity=identity)
    logger.info("conversation_workspaces_discard_requested", tenant_id=tenant_id, conversation_ids=list(conversation_ids),
                discarded=answer.get("discarded"), mcp_server_seats=answer.get("mcp_server_seats_discarded"),
                errors=answer.get("errors"))
    return answer


def reset_workspace(
    *, tenant_id: str, conversation_id: str, bundle_id: str = "", skill_name: str = "",
    identity: Optional[Dict[str, str]] = None, workspace_id: str = "", preview_conversations: Sequence[str] = (),
) -> None:
    """Discard a kept workspace's seat and volume; artifacts are not touched. Raises ``RuntimeError`` with the cause.

    ``identity`` (``project_id``, ``principal_id``) names the person when the
    reset is theirs (Chat Explorer); a tool call's reset runs as the worker.
    ``workspace_id`` is a person's own workspace (its owner's reset or
    delete), whose previews are those of ``preview_conversations``, the
    conversations it is attached to; a conversation workspace's previews
    are its conversation's.
    """
    answer = get_workspace_seat_broker().reset(tenant_id=tenant_id, conversation_id=conversation_id,
                                               bundle_id=bundle_id, skill_name=skill_name, identity=identity,
                                               workspace_id=workspace_id)
    if not answer.get("success"):
        raise RuntimeError(f"the workspace could not be reset: {answer.get('error') or answer}")
    logger.info("workspace_reset", tenant_id=tenant_id, conversation_id=conversation_id, bundle_id=bundle_id,
                skill_name=skill_name, workspace_id=workspace_id, seat_id=answer.get("seat_id"), note=answer.get("note"))
    if workspace_id:
        end_previews(tenant_id, list(preview_conversations), "reset")
    elif not bundle_id and not skill_name:
        end_previews(tenant_id, [conversation_id], "reset")


def end_previews(tenant_id: str, conversation_ids: Sequence[str], reason: str) -> None:
    """End the open previews of these conversations' workspaces; logged, never raised (the discard stands)."""
    from motet.core.previews.store import PreviewStore

    try:
        ended = PreviewStore().end_for_conversations(tenant_id, conversation_ids, reason)
    except Exception as exc:  # the workspace is gone either way; an open record sleeps until it expires
        logger.error("workspace_previews_not_ended", tenant_id=tenant_id, conversation_ids=list(conversation_ids),
                     reason=reason, error=str(exc), error_type=type(exc).__name__)
        return
    if ended:
        logger.info("workspace_previews_ended", tenant_id=tenant_id, preview_ids=ended, reason=reason)


__all__ = [
    "BACKEND_ID", "FRAME_BYTES", "LineWindow", "OutputSink", "WorkspaceFileChanged", "WorkspaceFileError",
    "WorkspacePreviewError", "WorkspaceProcessError", "WorkspaceRequestError", "WorkspaceSeat", "WorkspaceSeatBroker",
    "discard_conversation_workspaces", "end_previews", "exec_in_seat", "get_workspace_seat_broker", "open_workspace_seat",
    "preview_in_seat", "process_in_seat", "read_in_seat", "read_lines_in_seat", "reset_workspace", "write_in_seat",
]
