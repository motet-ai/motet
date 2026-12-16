"""
Motet - Gateway hand-off reader: the tenant Valkeys running on this host, as the host agent names them

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    On a stack of tenant Valkey seats, a seat's tenant-plane commands go to
    its tenant's own Valkey, which runs as a seat on the same host. The host
    agent writes one file per tenant Valkey it runs
    (``{dir}/{tenant}.json``: host, port, password), rewrites it as asleep
    when the seat hibernates (``{"state": "asleep", "password": …}``: the
    gateway holds its commands and asks the platform to wake it), and
    removes it when the seat stops. ``HandoffUrls`` turns a tenant into the
    URL of its Valkey from that file. A tenant with no file has no Valkey on
    this host, and its connection is refused (``TenantValkeyAbsent``), never
    sent to another Valkey; an asleep one raises ``TenantValkeyAsleep``. On a stack of Docker seats the platform's Docker
    backend is the writer (``write_handoff``, ``remove_handoff``): the same
    files in a volume the platform and the gateway share; the host agent
    writes the same format (``motet_firecracker.tenant_valkey_handoff``).

Dependencies:
    - json / os / time (stdlib): the files and a short cache
    - structlog: an unreadable file is logged (and treated as absent)

Usage:
    from motet.core.valkey_gateway.handoff import HandoffUrls

    urls = HandoffUrls("/run/motet-tenant-valkeys")
    urls("acme")   # redis://:<password>@10.77.6.2:6379/0, or TenantValkeyAbsent / TenantValkeyAsleep
    urls.entry("acme", fresh=True).state   # "awake" | "asleep" | "absent"

Notes:
    - Each tenant's file is read again once ``CACHE_SECONDS`` have passed,
      so a seat that moved or woke on a new slot is followed within a second;
      ``entry(fresh=True)`` reads it now (the gateway's wait for a wake).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

CACHE_SECONDS = 1.0
AWAKE = "awake"
ASLEEP = "asleep"
ABSENT = "absent"


def _handoff_path(directory: str, tenant_id: str) -> str:
    if not tenant_id or "/" in tenant_id or tenant_id.startswith("."):
        raise ValueError(f"not a tenant id: {tenant_id!r}")
    return os.path.join(directory, f"{tenant_id}.json")


def write_handoff(directory: str, tenant_id: str, *, host: str, port: int, password: str) -> str:
    """Tell the gateway where ``tenant_id``'s Valkey listens and its password (owner-only, written whole)."""
    return _write(directory, tenant_id, {"host": host, "port": int(port), "password": password})


def write_asleep(directory: str, tenant_id: str, *, password: str) -> str:
    """Tell the gateway ``tenant_id``'s Valkey sleeps on this host: hold its commands and ask for its wake."""
    return _write(directory, tenant_id, {"state": ASLEEP, "password": password})


def _write(directory: str, tenant_id: str, body: Dict[str, object]) -> str:
    path = _handoff_path(directory, tenant_id)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = os.path.join(directory, f".{tenant_id}.json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(body, fh)
    os.replace(tmp, path)
    return path


def remove_handoff(directory: str, tenant_id: str) -> bool:
    """Withdraw ``tenant_id``'s file: its Valkey no longer runs here. True when there was one."""
    try:
        os.unlink(_handoff_path(directory, tenant_id))
        return True
    except FileNotFoundError:
        return False


class TenantValkeyAbsent(ConnectionError):
    """The tenant's Valkey does not run on this host: its seats' tenant-plane commands are refused."""


class TenantValkeyAsleep(TenantValkeyAbsent):
    """The tenant's Valkey sleeps on this host: its commands wait for its wake (or, from a sweep, are refused)."""


@dataclass(frozen=True)
class HandoffEntry:
    """One tenant's hand-off: its state, and when awake its URL; the password while awake or asleep."""

    state: str
    url: str = ""
    password: str = ""


_ABSENT = HandoffEntry(ABSENT)


class HandoffUrls:
    """A tenant's Valkey URL from the host agent's hand-off file."""

    def __init__(self, directory: str, *, cache_seconds: float = CACHE_SECONDS) -> None:
        self.directory = directory
        self.cache_seconds = cache_seconds
        self._cache: Dict[str, Tuple[HandoffEntry, float]] = {}

    def __call__(self, tenant_id: str, *, now: Optional[float] = None) -> str:
        entry = self.entry(tenant_id, now=now)
        if entry.state == ASLEEP:
            raise TenantValkeyAsleep(f"tenant {tenant_id!r}'s Valkey sleeps on this host")
        if entry.state != AWAKE:
            raise TenantValkeyAbsent(f"tenant {tenant_id!r}'s Valkey does not run on this host")
        return entry.url

    def entry(self, tenant_id: str, *, now: Optional[float] = None, fresh: bool = False) -> HandoffEntry:
        """``tenant_id``'s hand-off (cached ``cache_seconds``; ``fresh`` reads the file now)."""
        if not tenant_id or "/" in tenant_id or tenant_id.startswith("."):
            return _ABSENT
        now = time.monotonic() if now is None else now
        cached = self._cache.get(tenant_id)
        if not fresh and cached is not None and now - cached[1] < self.cache_seconds:
            return cached[0]
        entry = self._read(tenant_id)
        self._cache[tenant_id] = (entry, now)
        return entry

    def forget(self, tenant_id: str) -> None:
        """Drop ``tenant_id``'s cached hand-off: the next read is the file's."""
        self._cache.pop(tenant_id, None)

    def _read(self, tenant_id: str) -> HandoffEntry:
        try:
            with open(os.path.join(self.directory, f"{tenant_id}.json")) as fh:
                data = json.load(fh)
            if data.get("state") == ASLEEP:
                return HandoffEntry(ASLEEP, password=str(data["password"]))
            return HandoffEntry(AWAKE, f"redis://:{data['password']}@{data['host']}:{int(data['port'])}/0",
                                str(data["password"]))
        except FileNotFoundError:
            return _ABSENT
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.error("valkey_gateway_handoff_unreadable", tenant_id=tenant_id, error=str(exc),
                         error_type=type(exc).__name__)
            return _ABSENT


__all__ = ["ABSENT", "ASLEEP", "AWAKE", "CACHE_SECONDS", "HandoffEntry", "HandoffUrls", "TenantValkeyAbsent",
           "TenantValkeyAsleep", "remove_handoff", "write_asleep", "write_handoff"]
