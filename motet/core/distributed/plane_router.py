"""
Motet - Routing Valkey client: each command to the plane its keys live on

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    A fleet process reaches two kinds of Valkey: the platform's
    (``MOTET_REDIS_URL``) and each tenant's own (``tenant_valkey_url``,
    from the platform's map, ``tenant_valkeys``). ``RoutingClient`` looks like a redis-py
    client (sync or async) and sends each call to the instance its keys
    live on. A call's wire line is the one redis-py itself would send (its
    command method builds it against a recorder, keyword arguments and
    all), and ``planes.wire_planes`` reads that line with the gateway's
    command table: its keys, search index, channels or SCAN pattern, each
    placed on a plane. A keyless command goes to the platform; ``SCRIPT
    LOAD``, ``FUNCTION LOAD`` and ``FT._LIST`` go to every instance this
    router has reached (``FT._LIST`` passes over one that sleeps; inside
    ``covering`` it goes to those tenants' Valkeys, reached or not). A call
    whose keys cannot be read raises ``UnroutableCommand``; a method that is
    not a Valkey command raises ``AttributeError``.

    A unit of work stays on one instance: a pipeline, a MULTI/EXEC or a
    script whose keys are on two instances raises ``CrossPlaneOperation``,
    as does one command whose keys are, or a SCAN pattern that could match
    keys of both. In strict mode (``MOTET_VALKEY_PLANES_STRICT``, the unit
    and test stacks) a unit that mixes the platform's keys with a tenant's
    raises even when both planes are one instance; several tenants of one
    instance may share a unit.

    Pub/sub holds one connection per instance it needs: SUBSCRIBE routes
    each channel by its plane, a pattern subscription is made on every
    instance this router has reached at that moment, and ``get_message``
    reads every connection without blocking before it waits on them in
    turn. A message a connection returns, and an error it raises, carry
    its instance's URL (``pubsub_url``), so a caller can tell connections
    apart and close one (``close_url``) while keeping the others.

Dependencies:
    - motet.core.valkey_gateway.planes: ``wire_planes`` and the plane classifiers
    - motet.core.valkey_gateway.commands: the recorded command table
    - redis (redis-py): the command methods that build a wire line, ``Script`` / ``AsyncScript``
    - motet.core.workers.concurrency_primitives: ``WorkerLock`` (the per-URL client cache), ``worker_sleep``

Usage:
    from motet.core.distributed.plane_router import RoutingClient, routing_enabled

    if routing_enabled():
        client = RoutingClient(platform_client, tenant_client_for_url)
    client.hset("acme:mem:m1", "f", "v")          # the tenant's Valkey
    client.sadd("motet:tenant:index", "acme")     # the platform's
    client.blpop(["acme:wake:{w}:cancel", "acme:wake:{w}:result"], timeout=5)  # both keys, one instance
    pipe = client.pipeline()
    pipe.hset("acme:mem:m1", "f", "v").expire("acme:mem:m1", 60)
    pipe.execute()                                # one instance, one round trip; the pipeline can be reused
    with covering("acme"):                        # work for one tenant: its passes and index listing are acme's alone
        client.execute_command("FT._LIST")

Notes:
    - ``tenant_valkey_url`` is the one place that maps a tenant to its
      Valkey: the map's entry, and a tenant the map does not name has none
      (``TenantValkeyUnmapped``). Tests only: ``MOTET_TENANT_VALKEY_TEST_INSTANCE``
      names the one instance every unmapped test tenant lives on; when it
      is the platform's own Valkey (the unit tests) and strict mode is off
      there is no router and ``UnifiedRedisManager`` hands out its plain
      clients. ``plane_url`` is the URL of a plane.
    - A client's non-command attributes (``connection_pool``,
      ``get_encoder``, ``response_callbacks``) are the platform client's.
    - A value longer than 4 KiB never reaches the classifier (it cannot be
      a key), so routing a large write costs what a small one does.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import os
import time
from contextlib import contextmanager
from urllib.parse import urlsplit
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, cast

import redis
import structlog
from redis.commands.core import AsyncScript, Script

from motet.core.constants import DEFAULT_REDIS_URL
from motet.core.utils.env import env_flag
from motet.core.utils.redis_decode import redis_text
from motet.core.valkey_gateway.commands import CommandTable
from motet.core.valkey_gateway.planes import (
    EVERY,
    INDEX,
    KEYED,
    KEYLESS,
    PLATFORM,
    PLATFORM_PLANE,
    TENANT,
    CrossPlaneOperation,
    Plane,
    UnroutableCommand,
    plane_of,
    plane_of_channel,
    plane_of_index,
    tenant_segment,
    wire_planes,
)

logger = structlog.get_logger(__name__)

# Tests only: the instance every tenant the map does not name lives on (the test stack's ``redis-tenant``).
TEST_INSTANCE_ENV = "MOTET_TENANT_VALKEY_TEST_INSTANCE"
STRICT_PLANES_ENV = "MOTET_VALKEY_PLANES_STRICT"


def pipelined_by_valkey(client: Any, keys: Sequence[str], call: Callable[[Any, str], Any], *,
                        what: str = "") -> List[Any]:
    """``call(pipe, key)`` for every key, one pipeline per Valkey, replies in ``keys`` order.

    No pipeline spans planes: the platform's keys go in one, and the tenants' keys in one per tenant
    Valkey (tenants that share an instance share its pipeline). The keys of a
    sleeping tenant whose work this is not (``tenant_valkey_sleep.waking``)
    are not sent: their replies are a ``TenantNotRead``, and so is
    a reply its gateway answers ``ASLEEP``. With ``what`` (the name of a
    pass over every tenant), so are the keys of a tenant whose Valkey does
    not answer (``skipped_tenant``). Any other error raises, as from a
    pipeline: a read or write of named tenants must not take one it could
    not reach for one with no keys.
    """
    from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken, is_asleep_error, skipped_tenant

    asleep = asleep_not_woken()
    groups: Dict[Tuple[bool, str], List[int]] = {}
    replies: List[Any] = [None] * len(keys)
    for index, key in enumerate(keys):
        plane = plane_of(key)
        if plane.name != PLATFORM and plane.tenant_id in asleep:
            replies[index] = TenantNotRead(f"ASLEEP tenant {plane.tenant_id!r}'s Valkey sleeps")
            continue
        groups.setdefault((plane.name == PLATFORM, plane_url(plane)), []).append(index)
    for (on_platform, _url), indexes in groups.items():
        def _left_out(exc: Exception, index: int = indexes[0]) -> bool:
            tenant_id = plane_of(keys[index]).tenant_id
            return is_asleep_error(exc) or bool(
                what and not on_platform and skipped_tenant(exc, what=what, tenant_id=tenant_id))

        try:
            pipe = client.pipeline(transaction=False)
            for index in indexes:
                call(pipe, keys[index])  # the first key picks the Valkey, and is refused if it does not answer
            answers = pipe.execute(raise_on_error=False)
        except Exception as exc:
            if not _left_out(exc):
                raise
            answers = [exc] * len(indexes)
        for index, reply in zip(indexes, answers):
            if isinstance(reply, Exception):
                if not _left_out(reply):
                    raise reply
                reply = TenantNotRead(str(reply))
            replies[index] = reply
    return replies


class TenantNotRead(ConnectionError):
    """A pass's reply for a key in a tenant Valkey that sleeps or does not answer: not read, so never "not there"."""


# The tenants the work in this context is for (``covering``); None: no scope, a pass over every tenant.
_COVERED: contextvars.ContextVar[Optional[Tuple[str, ...]]] = contextvars.ContextVar("tenants_covered", default=None)


@contextmanager
def covering(*tenant_ids: str) -> Iterator[None]:
    """The work in the block is these tenants': its passes over tenants and its ``FT._LIST`` reach their Valkeys only.

    Code written to work over every tenant (a stored-data migration) runs
    for one this way: ``tenant_projection.for_each_tenant`` names these
    tenants and no other, and a routing client lists the indexes on their
    Valkeys, reached before or not. No other tenant's Valkey is asked, so one
    that sleeps cannot fail this work. Threads the work starts do not
    inherit it.
    """
    token = _COVERED.set(tuple(sorted({str(t) for t in tenant_ids if t})))
    try:
        yield
    finally:
        _COVERED.reset(token)


def covered_tenants() -> Optional[Tuple[str, ...]]:
    """The tenants ``covering`` names here, or None outside one."""
    return _COVERED.get()


def platform_valkey_url() -> str:
    """The platform's Valkey: ``MOTET_REDIS_URL``."""
    return os.getenv("MOTET_REDIS_URL", DEFAULT_REDIS_URL)


def test_instance_url() -> str:
    """Tests only: the instance unmapped test tenants live on (``MOTET_TENANT_VALKEY_TEST_INSTANCE``); "" elsewhere."""
    return (os.getenv(TEST_INSTANCE_ENV) or "").strip()


class TenantValkeyUnmapped(ConnectionError):
    """A tenant the map does not name: it has no Valkey (it is not provisioned), and its keys go nowhere."""


# A process that resolves tenant Valkeys its own way (the gateway: its host agent's hand-off).
_RESOLVER: Dict[str, Callable[[str], str]] = {}


def set_tenant_url_resolver(resolver: Optional[Callable[[str], str]]) -> None:
    """Have this process resolve each tenant's Valkey with ``resolver`` (None: the map again)."""
    if resolver is None:
        _RESOLVER.pop("tenant", None)
    else:
        _RESOLVER["tenant"] = resolver


def tenant_valkey_url(tenant_id: str) -> str:
    """The Valkey that holds ``tenant_id``'s keys: its own, from the map.

    A tenant the map does not name raises ``TenantValkeyUnmapped``, and so
    does a map that cannot be read (a test stack maps no tenant: every one
    is on its test instance): a tenant's keys never go to another Valkey because its own
    could not be looked up. A process with its own resolver
    (``set_tenant_url_resolver``: the gateway's hand-off) uses that. A
    process that does not reach tenants itself (a seat, ``resolves_tenants``)
    reaches every one through its one URL, its gateway's.
    """
    resolver = _RESOLVER.get("tenant")
    if resolver is not None and tenant_id:
        return resolver(tenant_id)
    test = test_instance_url()
    if test:
        return test  # a test stack maps no tenant: every one is on its test instance
    if not resolves_tenants():
        return platform_valkey_url()  # a seat: its gateway places each command
    if tenant_id:
        from motet.core.distributed import tenant_valkeys

        own = tenant_valkeys.tenant_valkey_url(tenant_id)
        if own:
            return own
    raise TenantValkeyUnmapped(f"tenant {tenant_id!r} has no Valkey of its own (it is not provisioned)")


def plane_url(plane: Plane, *, platform_url: Optional[str] = None,
              url_for_tenant: Optional[Callable[[str], str]] = None) -> str:
    """The URL of the Valkey ``plane`` lives on (the tenant's from ``tenant_valkey_url`` unless given)."""
    if plane.name == PLATFORM:
        return platform_url or platform_valkey_url()
    return (url_for_tenant or tenant_valkey_url)(plane.tenant_id)


def valkey_identity(url: str) -> Tuple[bool, str, int, int]:
    """What names one Valkey database in a URL: TLS, host, port and database; credentials and options aside."""
    parts = urlsplit((url or "").strip())
    db = parts.path.lstrip("/")
    return (parts.scheme in ("rediss", "valkeys"), (parts.hostname or "localhost").lower(), parts.port or 6379,
            int(db) if db.isdigit() else 0)


def same_valkey(a: str, b: str) -> bool:
    """Whether two URLs name the same Valkey database (``redis://h:6379/0`` and ``redis://user:pw@H/0`` do)."""
    return valkey_identity(a) == valkey_identity(b)


def tenants_with_valkeys() -> Optional[Set[str]]:
    """The tenants that have a Valkey of their own (the map's), or None when every tenant has one (a test instance).

    A pass over owners that a record or a platform set lists leaves out an
    owner not here: a tenant that no longer exists, whose keys have no
    Valkey to live in.
    """
    if test_instance_url():
        return None
    from motet.core.distributed import tenant_valkeys

    return set(tenant_valkeys.mapped_tenants())


def resolves_tenants() -> bool:
    """Whether this process reaches tenants' Valkeys itself, and so routes each key to its plane.

    It does when it can open the map's passwords (the tenant Valkey seal
    key, which every platform process holds) or resolves tenants its own
    way (a gateway's hand-off, ``set_tenant_url_resolver``). A seat does
    neither: its one URL is its gateway's, which places each command, and
    the map is a platform key no seat may read.
    """
    from motet.core.distributed.tenant_valkeys import ENV_SEAL_KEY

    return bool((os.getenv(ENV_SEAL_KEY) or "").strip()) or "tenant" in _RESOLVER


def finds_tenants_by_map() -> bool:
    """Whether this process reaches each tenant's Valkey at the address the map gives: not on a test instance, in a
    seat or in a gateway."""
    return not test_instance_url() and "tenant" not in _RESOLVER and resolves_tenants()


def planes_are_split() -> bool:
    """Whether this process's clients send tenants' keys to Valkeys other than the platform's.

    On a test stack, when its test instance is not the platform's own
    Valkey (the unit tests point it there); otherwise when the process
    reaches tenants itself (``resolves_tenants``), never in a seat.
    """
    test = test_instance_url()
    if test:
        return not same_valkey(test, platform_valkey_url())
    return resolves_tenants()


def strict_planes() -> bool:
    """Whether a unit of work mixing the platform's keys with a tenant's is refused even on one instance."""
    return env_flag(STRICT_PLANES_ENV)


def routing_enabled() -> bool:
    """Whether clients route by plane: the planes are two instances, or strict mode is on."""
    return planes_are_split() or strict_planes()


# --- What a call touches -----------------------------------------------------

class _Line(tuple):
    """The wire line a redis-py command method built."""


class _WireRecorder(redis.Redis):
    """redis-py's command methods over an ``execute_command`` that hands back the line instead of sending it."""

    def __init__(self) -> None:  # no connection: only the command methods are used
        pass

    def execute_command(self, *args: Any, **options: Any) -> Any:
        return _Line(args)


_RECORDER = _WireRecorder()
# Client methods that are not one Valkey command; ``RoutingClient`` and its pipeline handle each.
_NOT_COMMANDS = frozenset({
    "pipeline", "transaction", "pubsub", "lock", "register_script", "monitor", "close", "aclose", "initialize",
    "set_response_callback", "load_external_module",
})
# The SCAN iterators and the cursor command each walks (cursor 0 is the first line).
_SCAN_ITERATORS = {"scan_iter": "scan", "hscan_iter": "hscan", "sscan_iter": "sscan", "zscan_iter": "zscan"}
# Client plumbing that is the platform client's, never a command.
_PLATFORM_ATTRIBUTES = frozenset({
    "connection_pool", "get_encoder", "response_callbacks", "set_response_callback", "get_connection_kwargs",
    "get_retry", "set_retry", "auto_close_connection_pool", "connection", "single_connection_client",
})
_MAX_WORD = 4096
_LONG_VALUE = b"\x00"


def _word(value: Any) -> bytes:
    """One wire word as the classifier needs it: a value too long to be a key becomes a placeholder."""
    if isinstance(value, bytes):
        return value if len(value) <= _MAX_WORD else _LONG_VALUE
    if isinstance(value, str):
        return value.encode() if len(value) <= _MAX_WORD else _LONG_VALUE
    if isinstance(value, (int, float)):
        return str(value).encode()
    return _LONG_VALUE


def is_command(name: str) -> bool:
    """Whether a client attribute name is a Valkey command method the router can place."""
    return name in _SCAN_ITERATORS or (name not in _NOT_COMMANDS and callable(getattr(_WireRecorder, name, None)))


def call_wire(name: str, args: Sequence[Any], kwargs: Dict[str, Any]) -> List[bytes]:
    """The wire line redis-py would send for ``client.<name>(*args, **kwargs)``."""
    if name in _SCAN_ITERATORS:
        name = _SCAN_ITERATORS[name]
        if name == "scan":
            args = (0, *args)
        else:
            kwargs = dict(kwargs)
            key = args[0] if args else kwargs.pop("name")
            args = (key, 0, *args[1:])
    method = getattr(_WireRecorder, name, None) if name not in _NOT_COMMANDS else None
    if method is None:
        raise UnroutableCommand(f"{name} is not a Valkey command the routing client can place")
    try:
        line = method(_RECORDER, *args, **kwargs)
    except AttributeError as exc:
        raise UnroutableCommand(f"{name} is not one Valkey command: {exc}") from exc
    if not isinstance(line, _Line):
        raise UnroutableCommand(f"{name} does not send one Valkey command")
    return wire_words(line)


def wire_words(line: Sequence[Any]) -> List[bytes]:
    """A wire line's words; redis-py names a subcommand in its first word (``"MEMORY USAGE"``)."""
    if not line:
        return []
    head = redis_text(line[0]).split()
    return [*(w.encode() for w in head), *(_word(a) for a in line[1:])]


def call_planes(name: str, args: Sequence[Any], kwargs: Dict[str, Any]) -> Tuple[str, List[Plane]]:
    """What a redis-py call touches and on which planes (``planes.wire_planes`` kinds)."""
    if name == "ft":
        return INDEX, [plane_of_index(args[0] if args else kwargs.get("index_name", "idx"))]
    return wire_planes(CommandTable.recorded(), call_wire(name, args, kwargs))


def execute_planes(args: Sequence[Any]) -> Tuple[str, List[Plane]]:
    """What a raw ``execute_command`` line touches."""
    return wire_planes(CommandTable.recorded(), wire_words(args))


# --- The router -------------------------------------------------------------

Held = Tuple[Set[str], Set[Plane]]


class PlaneRouter:
    """Instances by URL: the platform client and, per tenant URL, that instance's client."""

    def __init__(self, platform: Any, tenant_client: Callable[[str], Any], *, is_async: bool,
                 platform_url: Optional[str] = None, url_for_tenant: Callable[[str], str] = tenant_valkey_url,
                 strict: Optional[bool] = None, on_use: Optional[Callable[[str], None]] = None) -> None:
        self.platform = platform
        self.platform_url = platform_url or platform_valkey_url()
        self._tenant_client = tenant_client
        self._url_for_tenant = url_for_tenant
        self._clients: Dict[str, Any] = {self.platform_url: platform}
        self._on_use = on_use  # told of each use of a tenant Valkey's URL, before its client is looked up
        from motet.core.workers.concurrency_primitives import WorkerLock  # loaded at use: the workers package builds the event bus on import
        self._lock = WorkerLock()
        self.is_async = is_async
        self.strict = strict_planes() if strict is None else strict

    def url_of(self, plane: Plane) -> str:
        """The URL ``plane`` is at. A tenant's that does not answer is refused at once, unless this is its own work
        (``tenant_valkey_reach.require``): what reads it waits out no timeout."""
        url = plane_url(plane, platform_url=self.platform_url, url_for_tenant=self._url_for_tenant)
        if plane.name != PLATFORM and self._url_for_tenant is tenant_valkey_url:
            from motet.core.distributed import tenant_valkey_reach

            tenant_valkey_reach.require(plane.tenant_id, url, probe=not self.is_async)
        return url

    def client_for_url(self, url: str) -> Any:
        if self._on_use is not None and url != self.platform_url:
            self._on_use(url)
        client = self._clients.get(url)
        if client is None:
            with self._lock:
                client = self._clients.get(url)
                if client is None:
                    client = self._clients[url] = self._tenant_client(url)
        return client

    def forget(self, url: str) -> None:
        """Drop the client of ``url``; the next use opens another. Takes no lock: its caller may hold the manager's."""
        self._clients.pop(url, None)

    def known_clients(self) -> List[Any]:
        return list(self._clients.values())

    def every_url(self) -> List[str]:
        """The platform's URL, each tenant Valkey this router has reached (and used lately) and a test stack's test
        instance: what ``SCRIPT LOAD`` and ``FT._LIST`` reach.

        A URL that logs in to wake (``fleet:<T>``, reached earlier in ``T``'s
        work) is left out unless this is ``T``'s work: its client reconnecting
        here would wake a tenant that sleeps since (``usable_here``).
        """
        from motet.core.distributed.tenant_valkey_sleep import usable_here

        test = test_instance_url()
        reached = [url for url in list(self._clients) if usable_here(url)]
        return sorted({self.platform_url, *([test] if test else []), *reached})

    def covered_urls(self) -> Optional[List[str]]:
        """The Valkeys of the tenants this work covers (``covering``), reached before or not; None outside one."""
        tenants = covered_tenants()
        if tenants is None:
            return None
        # The platform's own tenants keep their data on its Valkey.
        planes = [Plane(TENANT, t) if tenant_segment(t) else PLATFORM_PLANE for t in tenants]
        return list(dict.fromkeys(self.url_of(p) for p in planes))

    def place(self, what: str, planes: Sequence[Plane], held: Optional[Held] = None) -> Optional[str]:
        """The one URL ``planes`` (plus what a unit already ``held``) live on; raises when they span two."""
        urls = {self.url_of(p) for p in planes}
        seen = set(planes)
        if held is not None:
            urls |= held[0]
            seen |= held[1]
            held[0].update(urls)
            held[1].update(seen)
        if len(urls) > 1 or (self.strict and len({p.name for p in seen}) > 1):
            raise CrossPlaneOperation(f"{what} spans planes: {sorted(_label(p) for p in seen)}")
        return next(iter(urls), None)

    def client_for(self, what: str, kind: str, planes: Sequence[Plane]) -> Any:
        """The client one call runs on: the platform's for a keyless one, else its planes' instance."""
        if kind == KEYLESS:
            return self.platform
        url = self.place(what, planes)
        return self.client_for_url(url) if url else self.platform


def _label(plane: Plane) -> str:
    return f"tenant:{plane.tenant_id}" if plane.tenant_id else plane.name


def _done(is_async: bool, value: Any = None) -> Any:
    """``value``, or a coroutine of it for an async client's caller to await."""
    if not is_async:
        return value

    async def _value() -> Any:
        return value

    return _value()


class RoutingClient:
    """A redis-py-shaped client whose every call runs on the instance its keys live on."""

    def __init__(self, platform: Any, tenant_client: Callable[[str], Any], *, is_async: Optional[bool] = None,
                 platform_url: Optional[str] = None, url_for_tenant: Callable[[str], str] = tenant_valkey_url,
                 strict: Optional[bool] = None, on_use: Optional[Callable[[str], None]] = None) -> None:
        if is_async is None:
            is_async = inspect.iscoroutinefunction(getattr(platform, "get", None))
        self._router = PlaneRouter(platform, tenant_client, is_async=is_async, platform_url=platform_url,
                                   url_for_tenant=url_for_tenant, strict=strict, on_use=on_use)

    @property
    def router(self) -> PlaneRouter:
        """The instances this client routes over."""
        return self._router

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name in _PLATFORM_ATTRIBUTES:
            return getattr(self._router.platform, name)
        if not is_command(name):
            raise AttributeError(f"{name!r} is not a Valkey command the routing client can place")

        def _call(*args: Any, **kwargs: Any) -> Any:
            kind, planes = call_planes(name, args, kwargs)
            if kind == EVERY:
                return self._on_every(lambda c: getattr(c, name)(*args, **kwargs), listing=False)
            return getattr(self._router.client_for(name, kind, planes), name)(*args, **kwargs)

        return _call

    def _on_every(self, call: Callable[[Any], Any], *, listing: bool) -> Any:
        """Run on every instance; the platform's answer is the answer (``SCRIPT LOAD``'s sha), or the merged list.

        A listing inside ``covering`` asks those tenants' Valkeys, and fails if one does not answer. One over every
        tenant passes over a Valkey that sleeps (logged): it was reached by a login that does not wake it.
        """
        covered = self._router.covered_urls() if listing else None
        urls = self._router.every_url() if covered is None else covered

        def _passed_over(url: str, exc: Exception) -> bool:
            from motet.core.distributed.tenant_valkey_sleep import is_asleep_error, is_waking_login

            if not listing or covered is not None or is_waking_login(url) or not is_asleep_error(exc):
                return False
            logger.info("search_index_listing_skipped_asleep", reply=str(exc))
            return True

        def _ask(url: str) -> Any:
            try:
                return call(self._router.client_for_url(url))
            except Exception as exc:
                if not _passed_over(url, exc):
                    raise
                return []

        async def _ask_async(url: str) -> Any:
            try:
                return await call(self._router.client_for_url(url))
            except Exception as exc:
                if not _passed_over(url, exc):
                    raise
                return []

        def _merge(answers: List[Any]) -> Any:
            if not listing:
                return answers[0]
            merged: List[Any] = []
            for answer in answers:
                merged.extend(a for a in (answer or []) if a not in merged)
            return merged

        if self._router.is_async:
            async def _gather() -> Any:
                return _merge([await _ask_async(url) for url in urls])
            return _gather()
        return _merge([_ask(url) for url in urls])

    def execute_command(self, *args: Any, **options: Any) -> Any:
        kind, planes = execute_planes(args)
        if kind == EVERY:
            listing = redis_text(args[0]).upper() == "FT._LIST" if args else False
            return self._on_every(lambda c: c.execute_command(*args, **options), listing=listing)
        what = redis_text(args[0]) if args else ""
        return self._router.client_for(what, kind, planes).execute_command(*args, **options)

    def ft(self, index_name: str = "idx") -> Any:
        """A search object on the instance the index lives on."""
        return self._router.client_for("ft", INDEX, [plane_of_index(index_name)]).ft(index_name)

    def pipeline(self, transaction: bool = True, shard_hint: Any = None) -> "RoutingPipeline":
        return RoutingPipeline(self._router, transaction=transaction)

    def transaction(self, func: Callable[[Any], Any], *watches: Any, value_from_callable: bool = False,
                    watch_delay: Optional[float] = None, shard_hint: Any = None) -> Any:
        """redis-py's ``transaction``: WATCH ``watches``, run ``func(pipe)``, EXEC, again on a ``WatchError``."""
        if self._router.is_async:
            return self._transaction_async(func, watches, value_from_callable, watch_delay)
        pipe = self.pipeline(True)
        while True:
            try:
                if watches:
                    pipe.watch(*watches)
                value = func(pipe)
                executed = pipe.execute()
                return value if value_from_callable else executed
            except redis.WatchError:
                if watch_delay:
                    from motet.core.workers.concurrency_primitives import worker_sleep
                    worker_sleep(watch_delay)

    async def _transaction_async(self, func: Callable[[Any], Any], watches: Sequence[Any],
                                 value_from_callable: bool, watch_delay: Optional[float]) -> Any:
        pipe = self.pipeline(True)
        while True:
            try:
                if watches:
                    await pipe.watch(*watches)
                value = func(pipe)
                if inspect.isawaitable(value):
                    value = await value
                executed = await pipe.execute()
                return value if value_from_callable else executed
            except redis.WatchError:
                if watch_delay:
                    await asyncio.sleep(watch_delay)

    def lock(self, name: Any, *args: Any, **kwargs: Any) -> Any:
        """A lock on ``name``'s instance (its scripts and SETs run there)."""
        return self._router.client_for("lock", "", [plane_of(redis_text(name))]).lock(name, *args, **kwargs)

    def register_script(self, script: Any) -> Any:
        """A script whose calls route by their KEYS, on a client or a routing pipeline."""
        if self._router.is_async:
            return _RoutedAsyncScript(cast(Any, self), script)
        return _RoutedScript(cast(Any, self), script)

    def pubsub(self, **kwargs: Any) -> "RoutingPubSub":
        return RoutingPubSub(self._router, kwargs)

    def close(self) -> Any:
        results = [c.close() for c in self._router.known_clients() if hasattr(c, "close")]
        if self._router.is_async:
            async def _close() -> None:
                for r in results:
                    if inspect.isawaitable(r):
                        await r
            return _close()
        return None

    async def aclose(self) -> None:
        for client in self._router.known_clients():
            closer = getattr(client, "aclose", None) or getattr(client, "close", None)
            if closer is not None:
                result = closer()
                if inspect.isawaitable(result):
                    await result

    def __enter__(self) -> "RoutingClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    async def __aenter__(self) -> "RoutingClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


class _RoutedScript(Script):
    """A ``Script`` that, run on a routing pipeline, queues there on its KEYS' instance."""

    def __call__(self, keys: Any = None, args: Any = None, client: Any = None) -> Any:
        if isinstance(client, RoutingPipeline):
            return client.run_script(self, keys or [], args or [])
        return super().__call__(keys, args, client)


class _RoutedAsyncScript(AsyncScript):
    """The async ``_RoutedScript``."""

    async def __call__(self, keys: Any = None, args: Any = None, client: Any = None) -> Any:  # type: ignore[override]
        if isinstance(client, RoutingPipeline):
            return client.run_script(self, keys or [], args or [])
        return await super().__call__(keys, args, client)


class RoutingPipeline:
    """A pipeline (or MULTI/EXEC) on the instance of its first keyed command.

    Keyless commands wait for the first keyed one (or run on the platform
    when none comes); after ``execute`` or ``reset`` the pipeline is free
    to bind to another instance, as a redis-py pipeline is reusable.
    """

    def __init__(self, router: PlaneRouter, *, transaction: bool) -> None:
        self._router = router
        self._transaction = transaction
        self._unbind()

    def _unbind(self) -> None:
        self._held: Held = (set(), set())
        self._pipe: Any = None
        self._multi = False
        self._waiting: List[Callable[[Any], Any]] = []

    def _attach(self, url: str) -> Any:
        self._pipe = self._router.client_for_url(url).pipeline(transaction=self._transaction)
        if self._multi:
            self._pipe.multi()
        waiting, self._waiting = self._waiting, []
        for call in waiting:
            call(self._pipe)
        return self._pipe

    def _queue(self, what: str, kind: str, planes: Sequence[Plane], call: Callable[[Any], Any]) -> Any:
        keyed = kind not in (KEYLESS, EVERY)
        if not keyed and self._pipe is None:
            self._waiting.append(call)
            return self
        url = self._router.place(f"pipeline ({what})", planes if keyed else [], self._held)
        pipe = self._pipe if self._pipe is not None else self._attach(url or self._router.platform_url)
        result = call(pipe)
        # A watched pipeline runs commands at once (their result is the answer); a queued one chains.
        return self if result is pipe else result

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or not is_command(name):
            raise AttributeError(name)

        def _command(*args: Any, **kwargs: Any) -> Any:
            kind, planes = call_planes(name, args, kwargs)
            return self._queue(name, kind, planes, lambda p: getattr(p, name)(*args, **kwargs))

        return _command

    def execute_command(self, *args: Any, **options: Any) -> Any:
        kind, planes = execute_planes(args)
        return self._queue(redis_text(args[0]) if args else "", kind, planes,
                           lambda p: p.execute_command(*args, **options))

    def run_script(self, script: Any, keys: Sequence[Any], args: Sequence[Any]) -> Any:
        """Queue ``script`` on its KEYS' instance, registered with that pipeline so it is loaded before EXEC."""
        def _call(pipe: Any) -> Any:
            scripts = getattr(pipe, "scripts", None)
            if scripts is not None:
                scripts.add(script)
            return pipe.evalsha(script.sha, len(keys), *keys, *args)

        planes = [plane_of(redis_text(k)) for k in keys]
        return self._queue("script", KEYED if planes else KEYLESS, planes, _call)

    def watch(self, *names: Any) -> Any:
        url = self._router.place("watch", [plane_of(redis_text(n)) for n in names], self._held)
        pipe = self._pipe if self._pipe is not None else self._attach(url or self._router.platform_url)
        return pipe.watch(*names)

    def unwatch(self) -> Any:
        return self._pipe.unwatch() if self._pipe is not None else _done(self._router.is_async, True)

    def multi(self) -> None:
        self._multi = True
        if self._pipe is not None:
            self._pipe.multi()

    def execute(self, raise_on_error: bool = True) -> Any:
        if self._pipe is None and self._waiting:
            self._held[0].add(self._router.platform_url)
            self._attach(self._router.platform_url)
        pipe = self._pipe
        if pipe is None:
            self._unbind()
            return _done(self._router.is_async, [])

        def _run() -> Any:
            return pipe.execute() if raise_on_error is True else pipe.execute(raise_on_error=raise_on_error)

        if self._router.is_async:
            async def _awaited() -> Any:
                try:
                    return await _run()
                finally:
                    self._unbind()
            return _awaited()
        try:
            return _run()
        finally:
            self._unbind()

    def reset(self) -> Any:
        pipe = self._pipe
        self._unbind()
        if pipe is None:
            return _done(self._router.is_async)
        return pipe.reset()

    def __len__(self) -> int:
        return (len(self._pipe) if self._pipe is not None else 0) + len(self._waiting)

    def __bool__(self) -> bool:
        return True

    def __enter__(self) -> "RoutingPipeline":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.reset()

    async def __aenter__(self) -> "RoutingPipeline":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        result = self.reset()
        if inspect.isawaitable(result):
            await result


class _UrlSub:
    """One connection of a ``RoutingPubSub`` read: a message it returns, and an error it raises, name its
    instance (``pubsub_url``)."""

    __slots__ = ("url", "sub")

    def __init__(self, url: str, sub: Any) -> None:
        self.url, self.sub = url, sub

    def get_message(self, **kwargs: Any) -> Any:
        try:
            result = self.sub.get_message(**kwargs)
        except Exception as exc:
            exc.pubsub_url = self.url  # type: ignore[attr-defined]
            raise
        if inspect.isawaitable(result):
            return self._awaited(result)
        return self._named(result)

    async def _awaited(self, pending: Any) -> Any:
        try:
            return self._named(await pending)
        except Exception as exc:
            exc.pubsub_url = self.url  # type: ignore[attr-defined]
            raise

    def _named(self, message: Any) -> Any:
        if isinstance(message, dict):
            message.setdefault("pubsub_url", self.url)
        return message


class RoutingPubSub:
    """Pub/sub over every instance a subscription needs: one connection each."""

    # How long one connection is waited on before the next is read, while a read across several blocks.
    WAIT_SLICE_SECONDS = 0.05
    # How long a read with no subscription yet waits before it returns nothing (a caller loops).
    UNSUBSCRIBED_WAIT_SECONDS = 1.0

    def __init__(self, router: PlaneRouter, kwargs: Dict[str, Any]) -> None:
        self._router = router
        self._kwargs = kwargs
        self._subs: Dict[str, Any] = {}
        self._turn = 0

    def _sub(self, url: str) -> Any:
        sub = self._subs.get(url)
        if sub is None:
            sub = self._subs[url] = self._router.client_for_url(url).pubsub(**self._kwargs)
        return sub

    def url_of_channel(self, channel: Any) -> str:
        """The instance ``channel`` lives on, as this context reaches it (a tenant's own work logs in to wake it)."""
        return self._router.url_of(plane_of_channel(redis_text(channel)))

    def unsubscribe_at(self, url: str, *channels: Any) -> Any:
        """Leave ``channels`` on the connection held for ``url`` (not re-routed: the login it was made with stays)."""
        sub = self._subs.get(url)
        if sub is None:
            return _done(self._router.is_async)
        return self._each([(sub, "unsubscribe", channels, {})])

    def holds(self, url: str) -> bool:
        """Whether this pub/sub reads a connection for ``url``."""
        return url in self._subs

    def subscribe_at(self, url: str, *channels: Any) -> Any:
        """Subscribe ``channels`` on the connection for ``url`` (resolved by the caller, not re-routed).

        A new connection joins this pub/sub's reads only once its subscribe
        was sent, so a read never meets a connection still connecting; one
        that fails to connect is closed and never joins.
        """
        held = self._subs.get(url)
        if held is not None:
            return self._each([(held, "subscribe", channels, {})])
        sub = self._router.client_for_url(url).pubsub(**self._kwargs)
        if self._router.is_async:
            return self._connect_async(url, sub, channels)
        sub.subscribe(*channels)
        self._subs.setdefault(url, sub)
        return None

    async def _connect_async(self, url: str, sub: Any, channels: Sequence[Any]) -> None:
        try:
            await sub.subscribe(*channels)
        except BaseException:
            try:
                await getattr(sub, self._close_name(sub))()
            except Exception as exc:
                logger.warning("pubsub_connect_close_failed", error=str(exc), error_type=type(exc).__name__)
            raise
        held = self._subs.setdefault(url, sub)
        if held is not sub:
            # Another connect for the same URL joined first: subscribe there, drop this one.
            await held.subscribe(*channels)
            await getattr(sub, self._close_name(sub))()

    def close_url(self, url: str) -> Any:
        """Close the connection held for ``url`` and forget it; nothing when none is held."""
        sub = self._subs.pop(url, None)
        if sub is None:
            return _done(self._router.is_async)
        return self._each([(sub, self._close_name(sub), (), {})])

    def _close_name(self, sub: Any) -> str:
        """``aclose`` on an async redis-py connection (its ``close`` is deprecated), else ``close``."""
        return "aclose" if self._router.is_async and hasattr(sub, "aclose") else "close"

    def _by_url(self, channels: Iterable[Any], handlers: Dict[str, Any]) -> Dict[str, Tuple[List[Any], Dict[str, Any]]]:
        grouped: Dict[str, Tuple[List[Any], Dict[str, Any]]] = {}
        for channel in channels:
            grouped.setdefault(self.url_of_channel(channel), ([], {}))[0].append(channel)
        for channel, handler in handlers.items():
            grouped.setdefault(self.url_of_channel(channel), ([], {}))[1][channel] = handler
        return grouped

    def _each(self, calls: List[Tuple[Any, str, Sequence[Any], Dict[str, Any]]]) -> Any:
        results = [getattr(sub, name)(*args, **kwargs) for sub, name, args, kwargs in calls]
        if self._router.is_async:
            async def _all() -> None:
                for r in results:
                    if inspect.isawaitable(r):
                        await r
            return _all()
        return None

    def subscribe(self, *channels: Any, **handlers: Any) -> Any:
        return self._each([(self._sub(url), "subscribe", chans, named)
                           for url, (chans, named) in self._by_url(channels, handlers).items()])

    def unsubscribe(self, *channels: Any) -> Any:
        if not channels:
            return self._each([(sub, "unsubscribe", (), {}) for sub in self._subs.values()])
        return self._each([(self._sub(url), "unsubscribe", chans, {})
                           for url, (chans, _named) in self._by_url(channels, {}).items()])

    def psubscribe(self, *patterns: Any, **handlers: Any) -> Any:
        return self._each([(self._sub(url), "psubscribe", patterns, handlers) for url in self._router.every_url()])

    def punsubscribe(self, *patterns: Any) -> Any:
        return self._each([(sub, "punsubscribe", patterns, {}) for sub in self._subs.values()])

    def _ordered(self) -> List[Any]:
        subs = list(self._subs.items())
        if not subs:
            return []
        self._turn = (self._turn + 1) % len(subs)
        return [_UrlSub(url, sub) for url, sub in subs[self._turn:] + subs[:self._turn]]

    def _slices(self, timeout: Optional[float]) -> Iterable[float]:
        """The waits a blocking read across connections takes, one connection each, until ``timeout``."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return
            yield self.WAIT_SLICE_SECONDS if left is None else min(self.WAIT_SLICE_SECONDS, left)

    def get_message(self, ignore_subscribe_messages: bool = False, timeout: Optional[float] = 0.0) -> Any:
        """The next message on any connection; ``timeout`` None waits for one, as redis-py's does."""
        if self._router.is_async:
            return self._get_message_async(ignore_subscribe_messages, timeout)
        subs = self._ordered()
        if not subs:
            from motet.core.workers.concurrency_primitives import worker_sleep
            worker_sleep(self.UNSUBSCRIBED_WAIT_SECONDS if timeout is None else timeout)
            return None
        if len(subs) == 1:
            return subs[0].get_message(ignore_subscribe_messages=ignore_subscribe_messages, timeout=timeout)
        for sub in subs:
            message = sub.get_message(ignore_subscribe_messages=ignore_subscribe_messages, timeout=0.0)
            if message:
                return message
        if timeout == 0:
            return None
        for i, wait in enumerate(self._slices(timeout)):
            message = subs[i % len(subs)].get_message(ignore_subscribe_messages=ignore_subscribe_messages,
                                                      timeout=wait)
            if message:
                return message
        return None

    async def _get_message_async(self, ignore_subscribe_messages: bool, timeout: Optional[float]) -> Any:
        subs = self._ordered()
        if not subs:
            await asyncio.sleep(self.UNSUBSCRIBED_WAIT_SECONDS if timeout is None else timeout or 0.0)
            return None
        if len(subs) == 1:
            return await subs[0].get_message(ignore_subscribe_messages=ignore_subscribe_messages, timeout=timeout)
        for sub in subs:
            message = await sub.get_message(ignore_subscribe_messages=ignore_subscribe_messages, timeout=0.0)
            if message:
                return message
        if timeout == 0:
            return None
        for i, wait in enumerate(self._slices(timeout)):
            message = await subs[i % len(subs)].get_message(ignore_subscribe_messages=ignore_subscribe_messages,
                                                            timeout=wait)
            if message:
                return message
        return None

    def listen(self) -> Any:
        """Messages until nothing is subscribed (an async generator on an async client)."""
        if self._router.is_async:
            return self._listen_async()
        return self._listen_sync()

    def _listen_sync(self) -> Any:
        while self.subscribed:
            message = self.get_message(timeout=1.0)
            if message:
                yield message

    async def _listen_async(self) -> Any:
        while self.subscribed:
            message = await self._get_message_async(False, 1.0)
            if message:
                yield message

    @property
    def subscribed(self) -> bool:
        return any(getattr(sub, "subscribed", False) for sub in self._subs.values())

    def close(self) -> Any:
        return self._each([(sub, self._close_name(sub), (), {}) for sub in self._subs.values()])

    async def aclose(self) -> None:
        for sub in self._subs.values():
            closer = getattr(sub, "aclose", None) or getattr(sub, "close")
            result = closer()
            if inspect.isawaitable(result):
                await result

    def reset(self) -> Any:
        return self._each([(sub, "reset", (), {}) for sub in self._subs.values()])


__all__ = [
    "CrossPlaneOperation",
    "PlaneRouter",
    "RoutingClient",
    "RoutingPipeline",
    "RoutingPubSub",
    "STRICT_PLANES_ENV",
    "TEST_INSTANCE_ENV",
    "TenantValkeyUnmapped",
    "UnroutableCommand",
    "call_planes",
    "call_wire",
    "covered_tenants",
    "covering",
    "execute_planes",
    "is_command",
    "plane_url",
    "planes_are_split",
    "same_valkey",
    "valkey_identity",
    "platform_valkey_url",
    "routing_enabled",
    "strict_planes",
    "tenant_valkey_url",
    "wire_words",
]
