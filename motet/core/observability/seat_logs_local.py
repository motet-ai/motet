"""
Motet - Seat logs on a local stack: the per-seat files Docker seats write

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    Where no Firecracker host keeps seat logs in S3, a local stack keeps
    the tenant channel in files under ``MOTET_SEAT_LOGS_DIR`` (Compose sets
    ``/app/.motet/seat-logs``, the checkout's ``.motet/seat-logs``):

        seats/<seat>/meta.json                         tenant and role (the Docker backend)
        seats/<seat>/inbox/tenant-log-YYYY-MM-DD.jsonl  the seat's own lines (the guest emitter)

    The Docker seat backend writes ``meta.json`` and mounts only the
    seat's ``inbox`` into its container (``MOTET_TENANT_LOG_DIR``), so a
    seat writes its own lines and nothing names their tenant but the
    backend. ``LocalSeatLogStore`` serves those files through the same
    four calls as the S3 transport (``list_objects``, ``list_keys``,
    ``get``, ``delete``) under the bucket layout's keys
    (``<prefix>/tenant/<tenant>/<day>/<seat>/tenant-log.jsonl``), labelling
    every line with the seat's tenant, seat, role and host ``local`` as it
    reads it. The window read, the live tail, retention and a deleted
    tenant's purge in ``seat_logs`` run unchanged on it.

Dependencies:
    - motet.core.seat.tenant_log: the guest sources and the day file name

Usage:
    store = LocalSeatLogStore("/app/.motet/seat-logs")
    store.prepare_seat("core_w1", tenant_id="acme", role="worker")   # the Docker backend
    store.list_objects("local/tenant/acme/2026-10-07/")

Notes:
    - There is no operator channel locally: a container's own output is in
      ``docker logs``. Operator keys list nothing.
    - A line's ``rt`` (the live tail's order) is when the guest wrote it
      (``w``); a local stack's containers share the host's clock.
    - Local seats are cloned from the Compose containers and share the
      checkout mount, so the per-seat inbox is a convention there, not a
      boundary as a Firecracker slot is.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from motet.core.seat.tenant_log import FILE_PREFIX, SOURCES
from motet.core.distributed.tenant_keys import normalize_tenant_id

LOCAL_PREFIX = "local"
TENANT_CHANNEL = "tenant"
KEY_FILE = "tenant-log.jsonl"
HOST = "local"
# Where a Docker seat sees its inbox.
SEAT_MOUNT = "/run/motet/seat-log"


def local_root() -> Optional[Path]:
    """The local store's directory (``MOTET_SEAT_LOGS_DIR``); None when not set."""
    raw = (os.environ.get("MOTET_SEAT_LOGS_DIR") or "").strip()
    return Path(raw) if raw else None


class LocalSeatLogStore:
    """The local seat log files, read through the S3 transport's calls."""

    def __init__(self, root: Any, prefix: str = LOCAL_PREFIX) -> None:
        self.root = Path(root)
        self.seats_dir = self.root / "seats"
        self.prefix = prefix.strip("/")

    # --- the Docker backend's side ---

    def inbox(self, seat_id: str) -> Path:
        return self.seats_dir / seat_id / "inbox"

    def prepare_seat(self, seat_id: str, *, tenant_id: str, role: str) -> Path:
        """Name the seat's tenant and role, and make its inbox (writable by any seat user); the inbox."""
        inbox = self.inbox(seat_id)
        inbox.mkdir(parents=True, exist_ok=True)
        os.chmod(inbox, 0o777)
        meta = {"tenant": normalize_tenant_id(tenant_id), "role": role, "seat": seat_id}
        (self.seats_dir / seat_id / "meta.json").write_text(json.dumps(meta))
        return inbox

    def _meta(self, seat_dir: Path) -> Optional[Dict[str, str]]:
        try:
            meta = json.loads((seat_dir / "meta.json").read_text())
        except (OSError, ValueError):
            return None
        return meta if isinstance(meta, dict) and meta.get("tenant") else None

    # --- the transport's calls ---

    def _parse(self, key_or_prefix: str) -> List[str]:
        rest = key_or_prefix.strip("/")
        if self.prefix:
            if rest != self.prefix and not rest.startswith(self.prefix + "/"):
                return ["?"]
            rest = rest[len(self.prefix):].strip("/")
        return [part for part in rest.split("/") if part]

    def _files(self, prefix: str) -> Iterator[Tuple[str, Path]]:
        parts = self._parse(prefix)
        if parts and parts[0] != TENANT_CHANNEL:
            return  # no operator channel locally (and nothing outside the prefix)
        tenant, day, seat = (parts[1:4] + [None, None, None])[:3]
        if not self.seats_dir.is_dir():
            return
        for seat_dir in sorted(self.seats_dir.iterdir()):
            if seat and seat_dir.name != seat:
                continue
            meta = self._meta(seat_dir)
            if meta is None or (tenant and meta["tenant"] != tenant):
                continue
            inbox = seat_dir / "inbox"
            if not inbox.is_dir():
                continue
            for path in sorted(inbox.glob(f"{FILE_PREFIX}*.jsonl")):
                file_day = path.name[len(FILE_PREFIX):-len(".jsonl")]
                if day and file_day != day:
                    continue
                key = "/".join(p for p in (self.prefix, TENANT_CHANNEL, meta["tenant"], file_day, seat_dir.name, KEY_FILE) if p)
                yield key, path

    def list_objects(self, prefix: str) -> List[Dict[str, Any]]:
        out = []
        for key, path in self._files(prefix):
            try:
                stat = path.stat()
            except OSError:
                continue
            out.append({"key": key, "last_modified": stat.st_mtime, "size": stat.st_size})
        return out

    def list_keys(self, prefix: str) -> List[str]:
        return [key for key, _ in self._files(prefix)]

    def _path(self, key: str) -> Tuple[Optional[Path], Optional[Dict[str, str]]]:
        parts = self._parse(key)
        if len(parts) != 5 or parts[0] != TENANT_CHANNEL or parts[4] != KEY_FILE:
            return None, None
        _, tenant, day, seat, _ = parts
        seat_dir = self.seats_dir / seat
        meta = self._meta(seat_dir)
        if meta is None or meta["tenant"] != tenant or "/" in seat or seat.startswith("."):
            return None, None
        return seat_dir / "inbox" / f"{FILE_PREFIX}{day}.jsonl", meta

    def get(self, key: str) -> bytes:
        """The file's lines as JSON lines, each labelled by the backend's meta (never by the seat)."""
        path, meta = self._path(key)
        if path is None or meta is None:
            raise FileNotFoundError(key)
        out = []
        for text in path.read_bytes().decode("utf-8", "replace").splitlines():
            try:
                raw = json.loads(text)
            except ValueError:
                continue
            if not isinstance(raw, dict) or not isinstance(raw.get("line"), str):
                continue
            source = raw.get("source")
            entry: Dict[str, Any] = {
                "t": float(raw.get("t") or raw.get("w") or 0),
                "tenant": meta["tenant"], "seat": path.parent.parent.name, "role": meta.get("role") or "",
                "host": HOST, "source": source if source in SOURCES else "runtime",
                "stream": "stderr" if raw.get("stream") == "stderr" else "stdout",
                "line": raw["line"],
            }
            entry["rt"] = float(raw.get("w") or entry["t"])
            if raw.get("command_id"):
                entry["command_id"] = str(raw["command_id"])
            if isinstance(raw.get("sealed"), dict):
                entry["sealed"] = raw["sealed"]  # a content line, sealed under the tenant's key by its seat
            out.append(json.dumps(entry, separators=(",", ":"), ensure_ascii=False))
        return ("\n".join(out) + ("\n" if out else "")).encode()

    def delete(self, key: str) -> None:
        path, _ = self._path(key)
        if path is not None:
            path.unlink(missing_ok=True)


__all__ = ["LOCAL_PREFIX", "LocalSeatLogStore", "SEAT_MOUNT", "local_root"]
