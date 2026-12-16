"""
Motet - Test fixture: a Valkey client that records operations spanning planes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    Wraps a redis-py-shaped client (``MemoryRedis`` in unit tests) and
    checks every unit of work a router would send to one Valkey: a single
    command, a pipeline (with or without a transaction) and a script. Each
    unit's keys are read with the gateway's recorded ``COMMAND`` table and
    placed with ``planes.plane_of``; a unit whose keys sit on more than one
    plane (the platform's and a tenant's, or two tenants') is recorded in
    ``violations``. The wrapped client still runs every call, so the code
    under test behaves as it does on one Valkey.

Dependencies:
    - motet.core.distributed.plane_router: ``call_planes`` / ``execute_planes``, the routing client's own reading of a call
    - motet.core.valkey_gateway.planes: ``Plane``

Usage:
    from tests.fixtures.memory_redis import MemoryRedis
    from tests.fixtures.plane_guard import PlaneGuard

    redis = PlaneGuard(MemoryRedis())
    project_tenant(redis, record, "acme")
    assert redis.violations == []
    assert redis.planes_seen() >= {"platform", "tenant:acme"}

Notes:
    - A call is read exactly as the routing client reads it (the line
      redis-py would send, keyword arguments included), so the guard and
      the router cannot disagree about a call's keys.
    - Two tenants in one unit are a violation here even though they may
      share a Valkey today: each will have its own.
"""

from __future__ import annotations

from typing import Any, List, Sequence, Set, Tuple

from motet.core.distributed.plane_router import call_planes, execute_planes, is_command
from motet.core.valkey_gateway.planes import Plane


def _planes(name: str, args: Sequence[Any], kwargs: Any) -> List[Plane]:
    _kind, planes = execute_planes(args) if name == "execute_command" else call_planes(name, args, kwargs)
    return planes


def _plane_label(plane: Plane) -> str:
    return f"tenant:{plane.tenant_id}" if plane.tenant_id else plane.name


class _GuardedPipeline:
    def __init__(self, guard: "PlaneGuard", inner: Any) -> None:
        self._guard = guard
        self._inner = inner
        self._planes: List[Plane] = []

    def __getattr__(self, name: str):
        method = getattr(self._inner, name)
        if not is_command(name) and name != "execute_command":
            return method

        def _queue(*args: Any, **kwargs: Any) -> "_GuardedPipeline":
            self._planes.extend(_planes(name, args, kwargs))
            method(*args, **kwargs)
            return self

        return _queue

    def execute(self, raise_on_error: bool = True) -> List[Any]:
        planes, self._planes = self._planes, []
        self._guard._check("pipeline", planes)
        return self._inner.execute() if raise_on_error else self._inner.execute(raise_on_error=False)


class PlaneGuard:
    """A client that runs every call and records each unit of work whose keys span planes."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.violations: List[Tuple[str, List[str]]] = []
        self.units: List[Tuple[str, Set[str]]] = []

    def _check(self, unit: str, planes: List[Plane]) -> None:
        if not planes:
            return
        labels = {_plane_label(plane) for plane in planes}
        self.units.append((unit, labels))
        if len(labels) > 1:
            self.violations.append((unit, sorted(labels)))

    def planes_seen(self) -> Set[str]:
        return {plane for _unit, planes in self.units for plane in planes}

    def pipeline(self, transaction: bool = True) -> _GuardedPipeline:
        return _GuardedPipeline(self, self._inner.pipeline(transaction=transaction))

    def __getattr__(self, name: str):
        attr = getattr(self._inner, name)
        if not callable(attr) or name.startswith("_") or (not is_command(name) and name != "execute_command"):
            return attr

        def _call(*args: Any, **kwargs: Any) -> Any:
            self._check(name, _planes(name, args, kwargs))
            return attr(*args, **kwargs)

        return _call


__all__ = ["PlaneGuard"]
