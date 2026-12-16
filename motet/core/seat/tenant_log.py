"""
Motet - Seat tenant log: the lines a tenant may read about its own seats

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    The guest side of seat logs' tenant channel. Code that
    produces output a tenant should see (a bundle's own process, an MCP
    server's stderr, a workspace command) calls ``emit`` with the line and
    its source; a thread batches the lines to the slot's identity server
    (``POST /log`` on the guest-visible host address), which only this
    guest can reach: the host labels them with the seat's tenant, so
    nothing here decides whose log a line lands in. Everything else the
    runtime prints stays on the console, which only operators read.

    Before a line leaves the guest, every secret value this process
    resolved from the vault (``register_secret``) is replaced by ``***``:
    the host never sees those values, so masking can only happen here.

    A line whose source is content (``bundle``, ``mcp``, ``workspace``:
    output of code Motet does not write) leaves sealed under the tenant's
    key (``motet.core.seat.log_seal``): with the seat's own data key when
    it holds a key lease (``set_tenant``), or with the one its owner handed
    it (``set_handed_sealer``, an MCP server seat). A content line this
    process cannot seal is not sent; the count goes as a ``runtime`` line.

    In a Docker seat (a local stack) the batches are appended to a file
    instead: ``MOTET_TENANT_LOG_DIR`` names the seat's own inbox directory,
    mounted by the Docker seat backend, and each UTC day has its file
    (``tenant-log-YYYY-MM-DD.jsonl``). Each line there carries ``w``, when
    it was written, which the local reader's live tail orders by. The
    reader labels the lines with the seat's tenant and role.

Dependencies:
    - urllib.request (stdlib): one POST per batch, no connection kept (a
      hibernate snapshot never holds an open socket of ours)
    - logging (stdlib): the shipper's own failures, to the console
    - motet.core.seat.log_seal: sealing content lines (imported only when a batch holds one)

Usage:
    from motet.core.seat import tenant_log
    tenant_log.register_secret(token)
    tenant_log.emit("Traceback ...", source="bundle", stream="stderr", command_id="cmd-1")
    tenant_log.emit_command_failure("notes.add", ValueError("..."), command_id="cmd-1")
    tenant_log.emit_egress("bundle_egress_refused", host="example.com", port=443, status=403, reason="...")
    console_line = tenant_log.emit_process_exit("bundle process notes", -9, stderr_tail)

Notes:
    - On inside a Firecracker seat (``MOTET_SEAT_LIFECYCLE_BACKEND``), where
      ``MOTET_TENANT_LOG_URL`` names the endpoint, or where
      ``MOTET_TENANT_LOG_DIR`` names a directory; elsewhere ``emit`` does
      nothing.
    - A day's file stops at ``FILE_MAX_BYTES``; lines past it are counted
      as dropped, like a batch the host refuses.
    - The queue is bounded; lines past it, and a batch the host refuses
      (429 when the slot's file is full), are counted, and the count is
      sent as a line of its own once the host takes lines again.
    - Never raises into the caller. The shipper's own failures are
      counted in ``stats`` and logged to the console at most once a minute
      (the console is the operators', never the tenant channel).
    - ``emit_command_failure`` writes the line for a command that raised,
      under its ``command_id``: the exception's type and its public error
      code, never its message. The tenant channel's runtime lines are
      metadata every admin of the organization reads; the message can quote
      the command's input, and the command's owner reads it in their own
      result. The command decorator and the task layer call it.
    - ``emit_egress`` writes the line for a destination an egress proxy
      refused or could not reach (source ``egress``, not content): a
      bundle process's proxy, a workspace's, and a Docker workspace's
      gate, which carries this file.
    - This file also runs alone in a Docker workspace's gate, copied flat
      with no ``motet`` package beside it. Everything a line that is not
      content needs is here and in the standard library: the rest of the
      runtime is imported only to seal a content line or to word a
      command's failure, neither of which a gate does.
    - ``emit_process_exit`` writes the line for a child process that died
      (a bundle process, an MCP server): what it was, its exit code or
      signal and the type of the exception its output last reported, never
      the message. Its caller writes the same line to the console, the only
      line about the child that reaches it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any, Deque, Dict, Iterable, Optional

_IDENTITY_URL = os.environ.get("MOTET_IDENTITY_URL", "http://192.168.127.1:16380/identity.json")
QUEUE_MAX_LINES = 10_000
BATCH_MAX_BYTES = 60 * 1024
FLUSH_SECONDS = 0.5
LINE_MAX_CHARS = 8192
SECRET_MIN_CHARS = 8
SOURCES = ("bundle", "mcp", "workspace", "egress", "runtime")
#: The sources whose lines are content (output of code Motet does not write): they leave sealed.
CONTENT_SOURCES = frozenset({"bundle", "mcp", "workspace"})
FILE_MAX_BYTES = 16 * 1024 * 1024
FILE_PREFIX = "tenant-log-"

_queue: Deque[Dict[str, Any]] = deque()
_lock = threading.Lock()
_wake = threading.Event()
_thread: Optional[threading.Thread] = None
_secrets: set = set()
_dropped = 0
_unsealed = 0
_tenant: Optional[str] = None
_sealer: Any = None
_handed: Any = None
stats: Dict[str, int] = {"sent": 0, "dropped": 0, "refused_batches": 0, "errors": 0, "unsealed": 0}


def log_url() -> str:
    return os.environ.get("MOTET_TENANT_LOG_URL") or _IDENTITY_URL.rsplit("/", 1)[0] + "/log"


def log_dir() -> str:
    """The seat's inbox directory in a Docker seat; "" elsewhere."""
    return (os.environ.get("MOTET_TENANT_LOG_DIR") or "").strip()


def day_file(directory: str, moment: Optional[float] = None) -> str:
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() if moment is None else moment))
    return os.path.join(directory, f"{FILE_PREFIX}{day}.jsonl")


def enabled() -> bool:
    if os.environ.get("MOTET_TENANT_LOG_URL") or log_dir():
        return True
    return os.environ.get("MOTET_SEAT_LIFECYCLE_BACKEND", "").strip().lower() == "firecracker"


def register_secret(value: Any) -> None:
    """A value this process resolved from the vault: never sent in a tenant line."""
    if isinstance(value, str) and len(value) >= SECRET_MIN_CHARS:
        with _lock:
            _secrets.add(value)


def register_secrets_from(data: Any) -> None:
    """Every string inside a resolved credential (dicts and lists walked)."""
    if isinstance(data, dict):
        for value in data.values():
            register_secrets_from(value)
    elif isinstance(data, (list, tuple)):
        for value in data:
            register_secrets_from(value)
    else:
        register_secret(data)


_console = logging.getLogger(__name__)
# The shipper's own failures go to the console (operators), at most once a minute.
WARN_EVERY_SECONDS = 60.0
_last_warned = 0.0


def _warn_due() -> bool:
    """True at most once a minute: the shipper's own failures may repeat every flush."""
    global _last_warned
    now = time.monotonic()
    if now - _last_warned < WARN_EVERY_SECONDS:
        return False
    _last_warned = now
    return True


def set_tenant(tenant_id: Optional[str]) -> None:
    """The tenant this seat serves now: its content lines are sealed under that tenant's key."""
    global _tenant, _sealer
    tenant = str(tenant_id or "").strip() or None
    with _lock:
        if tenant != _tenant:
            _tenant, _sealer = tenant, None


def set_handed_sealer(raw: Any) -> bool:
    """The data key an owner handed this seat (it holds no key lease); True when it is one."""
    global _handed
    from motet.core.seat.log_seal import LineSealer

    sealer = LineSealer.from_handoff(raw)
    with _lock:
        _handed = sealer
    return sealer is not None


def handoff() -> Optional[Dict[str, str]]:
    """This seat's data key for a keyless seat it starts (an MCP server seat); None when it has none to give."""
    sealer = _current_sealer()
    return sealer.handoff() if sealer is not None else None


def _current_sealer() -> Any:
    """The sealer content lines use now: a handed one, else this seat's own (made, or replaced when stale)."""
    global _sealer
    with _lock:
        if _handed is not None:
            return _handed
        sealer, tenant = _sealer, _tenant
    # A seat on a local stack may name its tenant only in its environment.
    tenant = tenant or (os.environ.get("MOTET_TENANT_ID") or "").strip() or None
    if tenant is None:
        return None
    if sealer is None or sealer.stale:
        try:
            # Inside the try: where the sealing module cannot be loaded there is no sealer, and a content line
            # is counted as not recorded while every other line of its batch is still sent.
            from motet.core.seat.log_seal import LineSealer

            sealer = LineSealer.for_tenant(tenant)
        except Exception as exc:
            stats["errors"] += 1
            if _warn_due():
                _console.warning("tenant_log_sealer_unavailable: %s: %s", type(exc).__name__, exc)
            return None
        with _lock:
            if _tenant in (tenant, None):
                _sealer = sealer
    return sealer


def _seal_batch(batch: list) -> list:
    """The batch with its content lines sealed; a content line that cannot be is left out and counted."""
    global _unsealed
    if not any(entry.get("source") in CONTENT_SOURCES for entry in batch):
        return batch  # nothing to seal: the sealing module, and the runtime it needs, are not loaded
    sealer = _current_sealer()
    out = []
    for entry in batch:
        if entry.get("source") not in CONTENT_SOURCES:
            out.append(entry)
            continue
        try:
            if sealer is None:
                raise LookupError("no key to seal content lines")
            out.append(sealer.seal_entry(entry))
        except Exception as exc:  # never sent in clear: counted, and reported as a runtime line
            with _lock:
                _unsealed += 1
                stats["unsealed"] += 1
            if _warn_due():
                _console.warning("tenant_log_line_not_sealed: %s: %s", type(exc).__name__, exc)
    return out


def mask(line: str) -> str:
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for secret in secrets:
        if secret in line:
            line = line.replace(secret, "***")
    return line


def emit(line: str, *, source: str, stream: str = "stdout", command_id: Optional[str] = None) -> None:
    """Queue one tenant-facing line. Never raises; does nothing outside a seat."""
    global _dropped
    try:
        if not enabled() or not isinstance(line, str):
            return
        text = mask(line.rstrip("\n"))[:LINE_MAX_CHARS]
        entry: Dict[str, Any] = {"t": round(time.time(), 3), "source": source if source in SOURCES else "runtime",
                                 "stream": "stderr" if stream == "stderr" else "stdout", "line": text}
        if command_id:
            entry["command_id"] = str(command_id)
        with _lock:
            if len(_queue) >= QUEUE_MAX_LINES:
                _dropped += 1
                stats["dropped"] += 1
                return
            _queue.append(entry)
        _ensure_thread()
    except Exception as exc:
        stats["errors"] += 1
        if _warn_due():
            _console.warning("tenant_log_emit_failed: %s: %s (errors so far: %s)", type(exc).__name__, exc, stats["errors"])


def emit_egress(event: str, **fields: Any) -> None:
    """The ``egress`` line for an egress proxy's refused or failed destination; nothing for any other event.

    ``event`` and ``fields`` are the proxy's own (``motet_sdk.process.egress_proxy``).
    """
    where = f"{fields.get('host')}:{fields.get('port')}"
    if event == "bundle_egress_refused":
        emit(f"egress refused: {fields.get('method') or 'CONNECT'} {where} ({fields.get('status')} {fields.get('reason')})",
             source="egress", stream="stderr")
    elif event == "bundle_egress_failed":
        emit(f"egress failed: {where} could not be reached ({fields.get('error')})", source="egress", stream="stderr")


def emit_command_failure(command_type: str, error: BaseException, *, command_id: Optional[str]) -> None:
    """One ``runtime`` stderr line for a command that raised: its exception type and public error code, no message."""
    error_type = type(error).__name__
    if "cancel" in error_type.lower():
        return  # a stop, not a failure
    from motet.core.commands.public_errors import public_error_for

    code = public_error_for(error).code.value
    emit(f"command {command_type} failed: {error_type} ({code})", source="runtime", stream="stderr",
         command_id=command_id)


_EXCEPTION_LINE = re.compile(r"^(?:[A-Za-z_][\w]*\.)*([A-Za-z_]\w*(?:Error|Exception|Exit|Interrupt|Warning))(?::|$)")


def exception_type_in(lines: Iterable[str]) -> Optional[str]:
    """The type of the last exception a process's output reports (a traceback's final line), else None."""
    found: Optional[str] = None
    for line in lines:
        match = _EXCEPTION_LINE.match(str(line).strip())
        if match:
            found = match.group(1)
    return found


def process_exit_summary(process: str, code: Optional[int], output_tail: Iterable[str] = ()) -> str:
    """One metadata line for a child process that exited: what it was, its exit code or signal, its exception type.

    Never the exception's message or any output: those are the bundle's or
    the server's lines, content its callers read in their own results.
    """
    if code is None:
        how = "exit unknown"
    elif code < 0:
        try:
            how = f"signal {signal.Signals(-code).name}"
        except ValueError:
            how = f"signal {-code}"
    else:
        how = f"exit {code}"
    error = exception_type_in(output_tail)
    return f"{process} exited ({how})" + (f": {error}" if error else "")


def emit_process_exit(process: str, code: Optional[int], output_tail: Iterable[str] = ()) -> str:
    """The exit summary as a ``runtime`` line on the tenant channel; returns it for the caller's console line."""
    summary = process_exit_summary(process, code, output_tail)
    emit(summary, source="runtime", stream="stderr")
    return summary


def emit_lines(lines: Iterable[str], **kwargs: Any) -> None:
    for line in lines:
        emit(line, **kwargs)


def flush(timeout: float = 2.0) -> bool:
    """Send what is queued now (before a quiesce, in a test); True when the queue emptied."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _send_batch():
            with _lock:
                return not _queue
    with _lock:
        return not _queue


def _ensure_thread() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=_loop, name="tenant-log", daemon=True)
        _thread.start()


def _loop() -> None:
    while True:
        _wake.wait(FLUSH_SECONDS)
        _wake.clear()
        try:
            while _send_batch():
                pass
        except Exception as exc:
            stats["errors"] += 1
            if _warn_due():
                _console.warning("tenant_log_send_failed: %s: %s (errors so far: %s)", type(exc).__name__, exc, stats["errors"])


# Content lines are sealed after the batch is taken: base64 grows them by a third, and the sealed field
# adds its wrapped key, nonce and tag. A batch is sized for what it will be on the wire.
_SEALED_OVERHEAD_BYTES = 200


def _encoded_size(entry: Dict[str, Any]) -> int:
    size = len(json.dumps(entry)) + 1
    if entry.get("source") in CONTENT_SOURCES:
        size = size * 4 // 3 + _SEALED_OVERHEAD_BYTES
    return size


def _take_batch() -> list:
    global _dropped, _unsealed
    batch, size = [], 0
    with _lock:
        if _dropped:
            batch.append({"t": round(time.time(), 3), "source": "runtime", "stream": "stderr",
                          "line": f"{_dropped} tenant log lines dropped in the seat (queue full or refused)"})
            _dropped = 0
        if _unsealed:
            batch.append({"t": round(time.time(), 3), "source": "runtime", "stream": "stderr",
                          "line": f"{_unsealed} content log lines not recorded: this seat holds no key to seal them"})
            _unsealed = 0
        while _queue:
            encoded = _encoded_size(_queue[0])
            if batch and size + encoded > BATCH_MAX_BYTES:
                break
            batch.append(_queue.popleft())
            size += encoded
    return batch


def _send_batch() -> bool:
    """Send one batch; True when one was sent (more may wait)."""
    global _dropped
    batch = _seal_batch(_take_batch())
    if not batch:
        return False
    directory = log_dir()
    if directory:
        return _append_batch(directory, batch)
    body = ("\n".join(json.dumps(entry, separators=(",", ":"), ensure_ascii=False) for entry in batch) + "\n").encode()
    request = urllib.request.Request(log_url(), data=body, method="POST",
                                     headers={"Content-Type": "application/x-ndjson"})
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            response.read()
        stats["sent"] += len(batch)
        return True
    except urllib.error.HTTPError as exc:
        # 429: the slot's file is full; 413: a batch too large. Either way the batch goes.
        stats["refused_batches"] += 1
        with _lock:
            _dropped += len(batch)
            stats["dropped"] += len(batch)
        return exc.code not in (429,)
    except Exception as exc:
        # The host did not answer: put the batch back for the next pass.
        stats["errors"] += 1
        if _warn_due():
            _console.warning("tenant_log_host_unreachable: %s: %s (errors so far: %s)", type(exc).__name__, exc, stats["errors"])
        with _lock:
            for entry in reversed(batch):
                if len(_queue) < QUEUE_MAX_LINES:
                    _queue.appendleft(entry)
        return False


def _append_batch(directory: str, batch: list) -> bool:
    """Append one batch to today's file in the seat's inbox; True when written."""
    global _dropped
    written = round(time.time(), 3)
    body = "".join(json.dumps({**entry, "w": written}, separators=(",", ":"), ensure_ascii=False) + "\n"
                   for entry in batch).encode()
    path = day_file(directory, written)
    try:
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if size + len(body) > FILE_MAX_BYTES:
            stats["refused_batches"] += 1
            with _lock:
                _dropped += len(batch)
                stats["dropped"] += len(batch)
            return False
        with open(path, "ab") as handle:
            handle.write(body)
        stats["sent"] += len(batch)
        return True
    except OSError:
        stats["errors"] += 1
        with _lock:
            _dropped += len(batch)
            stats["dropped"] += len(batch)
        return False


__all__ = ["day_file", "emit", "emit_lines", "enabled", "flush", "handoff", "log_dir", "log_url", "mask",
           "register_secret", "register_secrets_from", "set_handed_sealer", "set_tenant", "stats"]
