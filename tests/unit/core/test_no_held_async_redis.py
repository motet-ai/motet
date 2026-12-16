"""
Motet - No object keeps an async Valkey client (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    An async Valkey client works only on the worker's own loop. Every
    async client the manager hands out shares one pool, and a pooled
    connection belongs to the event loop that opened it, so code awaited
    off that loop (a platform job, a thread: ``run_async_safe`` without a
    command portal) fails with "attached to a different loop", whether the
    client was kept or asked for at the call. Code that can run off the
    worker's loop uses the sync client (``get_sync_redis_client``) or the
    portal-aware one (``get_portal_redis_client``).

    This scan catches one part of that: runtime code that assigns the
    result of ``get_redis_client`` or ``get_pubsub_redis_client`` to an
    attribute or a module-level name, outside the few objects that only
    ever run on the loop that made them. It does not catch an async client
    asked for where it is used by code a job or a thread runs.

Dependencies:
    - ast / pathlib: the scan of ``motet/``

Usage:
    pytest tests/unit/core/test_no_held_async_redis.py -q
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, List

import pytest

pytestmark = pytest.mark.unit

MOTET = Path(__file__).resolve().parents[3] / "motet"
ASYNC_GETTERS = {"get_redis_client", "get_pubsub_redis_client"}

# Objects that keep an async client, each with why it never meets another loop. Adding one needs that reason.
ALLOWED: Dict[str, str] = {
    "motet/core/models/local/inference_manager.py":
        "the local inference server's own process: one loop, no platform job or command thread reaches it",
    "motet/core/mcp/proxy/stream_bridge.py":
        "a bridge lives inside one MCP proxy connection, made and used on that connection's loop",
    "motet/core/workers/event_observer_manager.py":
        "a pub/sub listener started on the worker's loop and stopped with it",
}


def _getter(call: ast.AST) -> str:
    """The async getter ``call`` calls ("" for anything else), through an ``await`` or not."""
    if isinstance(call, ast.Await):
        call = call.value
    if not isinstance(call, ast.Call):
        return ""
    func = call.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
    return name if name in ASYNC_GETTERS else ""


def _kept(tree: ast.Module) -> List[int]:
    """Lines that keep an async client: assigned to an attribute anywhere, or to a name at module level."""
    lines: List[int] = []
    module_level = {id(node) for node in tree.body}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if not _getter(value):
            continue
        for target in targets:
            if isinstance(target, ast.Attribute) or (isinstance(target, ast.Name) and id(node) in module_level):
                lines.append(node.lineno)
    return sorted(lines)


def held_async_clients() -> Dict[str, List[int]]:
    found: Dict[str, List[int]] = {}
    for path in sorted(MOTET.rglob("*.py")):
        if "node_modules" in path.parts:
            continue
        lines = _kept(ast.parse(path.read_text(encoding="utf-8")))
        if lines:
            found[path.relative_to(MOTET.parent).as_posix()] = lines
    return found


def test_nothing_in_the_runtime_keeps_an_async_valkey_client() -> None:
    found = held_async_clients()
    strays = {path: lines for path, lines in found.items() if path not in ALLOWED}
    assert not strays, (
        f"{strays} keep an async Valkey client on an object or module. Its pooled connections belong to the event "
        "loop that opened them and fail on any other (a platform job, a thread), kept or not. Code that only ever "
        "runs on the worker's loop asks for it at the call (get_redis_client); code that can run off that loop "
        "uses get_sync_redis_client / get_portal_redis_client."
    )


def test_every_allowed_holder_still_holds_one() -> None:
    found = held_async_clients()
    gone = sorted(path for path in ALLOWED if path not in found)
    assert not gone, f"{gone} no longer keep an async client: take them off ALLOWED"


def test_the_scan_sees_each_way_of_keeping_one() -> None:
    kept = _kept(ast.parse(
        "class A:\n"
        "    def __init__(self):\n"
        "        self.r = get_redis_client('a')\n"          # line 3: kept on an instance
        "        local = get_redis_client('b')\n"           # a local at its use: fine
        "        self.s = get_sync_redis_client('c')\n"     # a sync client: fine
        "_client = redis_manager.get_pubsub_redis_client('d')\n"   # line 6: kept on the module
        "async def f(self):\n"
        "    self.t: object = await get_redis_client('e')\n"       # line 8: annotated, awaited
    ))
    assert kept == [3, 6, 8]
