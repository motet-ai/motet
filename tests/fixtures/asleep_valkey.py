"""
Motet - A Valkey client whose tenants' Valkeys sleep, for unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    Wraps a ``MemoryRedis`` the way a routing client reaches a sleeping
    tenant Valkey through its gateway's non-waking login: every command on a
    key of a sleeping tenant (``{tenant}:…``) is refused with the gateway's
    ``ASLEEP`` reply, and a pipeline holding one fails at ``execute`` the way
    redis-py reports a pipeline's error. The platform's keys and the keys
    of awake tenants pass through. Every command that reached a sleeping
    tenant is counted, so a test can assert nothing was written there.

Dependencies:
    - redis.exceptions: the ResponseError a gateway's ASLEEP reply raises
    - tests.fixtures.memory_redis: the store it wraps

Usage:
    from tests.fixtures.asleep_valkey import AsleepValkey
    vault.redis = AsleepValkey(redis, asleep={"acme"})
    vault.redis.asleep.discard("acme")   # it woke

Notes:
    - ``pipeline_form=True`` reports a pipeline's refusal as redis-py does
      (``Command # 1 (...) of pipeline caused error: ASLEEP ...``); a direct
      command's is the bare reply.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Set

from redis.exceptions import ResponseError


def _asleep_reply(tenant: str) -> str:
    return f"ASLEEP tenant {tenant!r}'s Valkey is asleep"


def _key_args(name: str, args: tuple) -> List[str]:
    if name in ("delete", "exists", "unlink", "mget"):
        return [str(a) for a in args]
    return [str(args[0])] if args else []


class _AsleepPipeline:
    def __init__(self, owner: "AsleepValkey", inner: Any) -> None:
        self._owner, self._inner, self._refused = owner, inner, ""

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._inner, name)
        if name in ("execute", "reset"):
            return method

        def call(*args: Any, **kwargs: Any) -> Any:
            tenant = self._owner.sleeping(_key_args(name, args))
            if tenant and not self._refused:
                self._refused = f"Command # 1 ({name.upper()} {args[0]}) of pipeline caused error: {_asleep_reply(tenant)}"
            method(*args, **kwargs)
            return self

        return call

    def execute(self, raise_on_error: bool = True) -> List[Any]:
        if self._refused:
            self._owner.refused.append(self._refused)
            raise ResponseError(self._refused)
        return self._inner.execute()


class AsleepValkey:
    """A client on a store where every tenant in ``asleep`` answers ASLEEP."""

    def __init__(self, inner: Any, asleep: Iterable[str]) -> None:
        self.inner = inner
        self.asleep: Set[str] = set(asleep)
        self.refused: List[str] = []

    def sleeping(self, keys: Iterable[str]) -> str:
        for key in keys:
            tenant = key.split(":", 1)[0]
            if tenant in self.asleep:
                return tenant
        return ""

    def pipeline(self, transaction: bool = True) -> _AsleepPipeline:
        return _AsleepPipeline(self, self.inner.pipeline(transaction))

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.inner, name)
        if not callable(method):
            return method

        def call(*args: Any, **kwargs: Any) -> Any:
            tenant = self.sleeping(_key_args(name, args))
            if tenant:
                self.refused.append(f"{name} {args[0] if args else ''}")
                raise ResponseError(_asleep_reply(tenant))
            return method(*args, **kwargs)

        return call


__all__ = ["AsleepValkey"]
