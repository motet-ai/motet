"""
Motet - Deploy window: which sleeping tenants a deploy woke

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A deploy must leave sleeping tenant Valkeys asleep. Its own steps wake
    on purpose (``DEPLOY_WAKE_CAUSES``): the installed-bundles check, the
    installed-bundles rebuild and the operator MCP publish (each holds the
    owners, wakes them, does its work and puts them back to sleep) and the
    stored-data migration catch-up pass (it wakes a tenant, migrates it and
    puts it back to sleep). This module checks the rest after the fact.

    The first deploy step (``deploy-app``, ``enable-firecracker``,
    ``add-seat-host``) opens the window: ``motet:deploy:window`` holds when
    it opened, which step opened it and the tenants then in the asleep set.
    A later step finds it open and leaves it. ``finish-deploy`` reads the
    report (``report``): every wake in the wake log since the window opened
    (``tenant_valkey_sleep.wakes_since``) of a tenant that was asleep then,
    split into the deploy's own (``DEPLOY_WAKE_CAUSES``) and the rest, and
    the tenants asleep then that are awake now with no wake logged (a start
    that bypassed ``wake``). It names the rest and closes the window.

Dependencies:
    - motet.core.distributed.tenant_valkey_sleep: the asleep set, the wake log and its causes
    - motet.core.distributed.tenant_valkeys: the platform Valkey client

Usage:
    # In the platform container (finish-deploy runs it):
    python -m motet.core.distributed.deploy_window open deploy-app
    python -m motet.core.distributed.deploy_window report --close

    from motet.core.distributed.deploy_window import report
    report(close=False)["named"]   # tenants asleep at the deploy's start that it woke

Notes:
    - The deployer opens the window with a short script of its own
      (``hosting/deployer/deploy_window.py``), not this module: it runs in
      the platform container that is about to be replaced, whose build may
      predate this module. The key and its JSON are the contract between
      the two.
    - A wake request (``wake_request``) is a waking login at a gateway or a
      seat start: a person's use of a tenant during the deploy is one too,
      so the report names it with its cause rather than failing the deploy.
    - The window expires after two days, so an unfinished deploy does not
      hold it forever. With no window open the report says so.
    - Each line prints as ``DEPLOY_WAKES {json}`` (``open`` prints
      ``DEPLOY_WINDOW {json}``).
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

import structlog

logger = structlog.get_logger(__name__)

WINDOW_KEY = "motet:deploy:window"
WINDOW_TTL_SECONDS = 2 * 24 * 60 * 60
OPEN_MARKER = "DEPLOY_WINDOW"
REPORT_MARKER = "DEPLOY_WAKES"


def _client(client: Any = None) -> Any:
    if client is not None:
        return client
    from motet.core.distributed.tenant_valkeys import _platform

    return _platform()


def open_window(step: str, *, client: Any = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Open the deploy window unless one is open; the window that holds (``created``: whether this call opened it)."""
    from motet.core.distributed.tenant_valkey_sleep import ASLEEP_KEY

    client = _client(client)
    body = {"opened_at": time.time() if now is None else now, "step": step,
            "asleep": sorted(str(t) for t in client.smembers(ASLEEP_KEY))}
    created = bool(client.set(WINDOW_KEY, json.dumps(body), nx=True, ex=WINDOW_TTL_SECONDS))
    return {"created": created, "window": read_window(client)}


def read_window(client: Any = None) -> Optional[Dict[str, Any]]:
    """The open deploy window, or None."""
    raw = _client(client).get(WINDOW_KEY)
    if not raw:
        return None
    return dict(json.loads(raw if isinstance(raw, str) else raw.decode("utf-8")))


def report(*, close: bool = False, client: Any = None) -> Dict[str, Any]:
    """Which tenants asleep when the deploy began it woke, and why; ``close`` ends the window.

    ``named`` is every tenant to look at: woken for a cause not in
    ``DEPLOY_WAKE_CAUSES`` (``unexpected``), or awake now with no wake
    logged (``awake_unlogged``).
    """
    from motet.core.distributed.tenant_valkey_sleep import ASLEEP_KEY, DEPLOY_WAKE_CAUSES, wakes_since

    client = _client(client)
    window = read_window(client)
    if window is None:
        return {"window": None, "named": [],
                "note": "no deploy window is open (deploy-app, enable-firecracker and add-seat-host open one)"}
    before = sorted(str(t) for t in window.get("asleep") or [])
    asleep_before = set(before)
    woken = [w for w in wakes_since(float(window.get("opened_at") or 0), client) if w["tenant_id"] in asleep_before]
    deliberate = [w for w in woken if w["cause"] in DEPLOY_WAKE_CAUSES]
    unexpected = [w for w in woken if w["cause"] not in DEPLOY_WAKE_CAUSES]
    now_asleep = sorted(str(t) for t in client.smembers(ASLEEP_KEY))
    logged = {w["tenant_id"] for w in woken}
    awake_unlogged = sorted(asleep_before - set(now_asleep) - logged)
    named = sorted({w["tenant_id"] for w in unexpected} | set(awake_unlogged))
    out = {"window": window, "asleep_before": before, "asleep_now": now_asleep, "deliberate": deliberate,
           "unexpected": unexpected, "awake_unlogged": awake_unlogged, "named": named, "closed": False}
    if named:
        logger.warning("deploy_woke_sleeping_tenants", tenants=named,
                       causes=sorted({w["cause"] for w in unexpected}), awake_unlogged=awake_unlogged)
    if close:
        client.delete(WINDOW_KEY)
        out["closed"] = True
    return out


def main(argv: Sequence[str]) -> int:
    args: List[str] = list(argv)
    if args[:1] == ["open"] and len(args) == 2:
        print(f"{OPEN_MARKER} {json.dumps(open_window(args[1]), sort_keys=True)}")
        return 0
    if args[:1] == ["report"] and args[1:] in ([], ["--close"]):
        print(f"{REPORT_MARKER} {json.dumps(report(close=args[1:] == ['--close']), sort_keys=True)}")
        return 0
    print("usage: python -m motet.core.distributed.deploy_window open STEP | report [--close]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))


__all__ = ["OPEN_MARKER", "REPORT_MARKER", "WINDOW_KEY", "WINDOW_TTL_SECONDS", "main", "open_window", "read_window",
           "report"]
