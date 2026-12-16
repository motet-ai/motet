"""
Motet - Valkey gateway integration tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    Runs the gateway in-process against a real Valkey and talks to it with
    redis-py, as a seat would. Pins, in ``enforce`` mode: a seat reaches its
    tenant's keys and not another tenant's, nor its own tenant's refused
    families; pipelines keep reply order around refusals; a refused command
    inside MULTI aborts the transaction; channel, search-index and SCAN
    rules; blocking reads and pub/sub work through the proxy; no AUTH means
    NOAUTH; an XADD to a worker's stream carries the gateway's stamp, and a
    client that writes the stamp field itself is refused. In ``log`` mode
    the same refused command runs and is recorded, and so is every command
    sent before AUTH.
    Authentication is the real lease check against a seat registry record.

Dependencies:
    - redis-py (the seat's client), the Docker test stack's Valkey
    - motet.core.valkey_gateway, motet.core.distributed.seats.registry

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_valkey_gateway.py -q

Notes:
    - ``MOTET_VALKEY_GATEWAY_TEST_UPSTREAM`` overrides the upstream URL
      (default: ``MOTET_REDIS_URL``). Keys are namespaced per test run.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid

import pytest
import redis

from motet.core.valkey_gateway.server import Gateway, GatewayConfig

pytestmark = pytest.mark.integration

UPSTREAM = os.getenv("MOTET_VALKEY_GATEWAY_TEST_UPSTREAM") or os.getenv("MOTET_REDIS_URL", "redis://localhost:6379/0")


class _Running:
    """A gateway on its own loop in a thread."""

    def __init__(self, mode: str) -> None:
        self.gateway = Gateway(GatewayConfig(listen_host="127.0.0.1", listen_port=0, upstream_url=UPSTREAM,
                                             mode=mode, recheck_seconds=1.0))
        self.loop = asyncio.new_event_loop()
        started = threading.Event()

        def _run() -> None:
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self.gateway.start())
            started.set()
            self.loop.run_forever()

        self.thread = threading.Thread(target=_run, daemon=True)
        self.thread.start()
        assert started.wait(15), "gateway did not start"

    @property
    def port(self) -> int:
        return self.gateway.port

    def stop(self) -> None:
        asyncio.run_coroutine_threadsafe(self.gateway.close(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)


@pytest.fixture(scope="module")
def tenant() -> str:
    return f"gwt{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="module")
def seat(tenant):
    """A running worker seat of ``tenant`` in the real seat registry, and its lease."""
    from motet.core.distributed.seats.registry import get_seat_registry

    registry = get_seat_registry()
    seat_id = f"core_{uuid.uuid4().hex[:8]}"
    lease = registry.reserve(seat_id, role="worker", tenant_id=tenant, host_id="test-host")
    registry.record_start(seat_id, role="worker", tenant_id=tenant, host_id="test-host")
    yield seat_id, lease
    registry.record_discard(seat_id) if hasattr(registry, "record_discard") else None


@pytest.fixture(scope="module")
def enforce():
    running = _Running("enforce")
    yield running
    running.stop()


def _client(port: int, seat_id: str = "", lease: str = "", **kwargs) -> redis.Redis:
    db = int((UPSTREAM.rsplit("/", 1)[-1] or "0").split("?")[0] or 0)
    return redis.Redis(host="127.0.0.1", port=port, db=db, username=seat_id or None, password=lease or None,
                       socket_timeout=10, **kwargs)


def test_a_seat_reaches_its_tenant_and_nothing_else(enforce, seat, tenant) -> None:
    seat_id, lease = seat
    r = _client(enforce.port, seat_id, lease)
    assert r.set(f"{tenant}:work:x", "1") and r.get(f"{tenant}:work:x") == b"1"
    for key in ("othertenant:work:x", f"{tenant}:vault:credential:k", "motet:auth:refresh_token:u:s", "free:key"):
        with pytest.raises(redis.exceptions.NoPermissionError):
            r.get(key)
    # Append-only audit stream.
    assert r.xadd(f"{tenant}:audit:events", {"e": "1"})
    with pytest.raises(redis.exceptions.NoPermissionError):
        r.xrange(f"{tenant}:audit:events")
    with pytest.raises(redis.exceptions.NoPermissionError):
        r.flushall()
    with pytest.raises(redis.exceptions.NoPermissionError):
        r.copy("othertenant:x", f"{tenant}:work:copy")


def test_a_dispatch_is_stamped_with_the_seats_identity(enforce, seat, tenant) -> None:
    """The receiver learns who sent an entry from the gateway's field; a client cannot write it."""
    from motet.core.distributed.dispatch_stamp import STAMP_FIELD, DispatchStamp

    seat_id, lease = seat
    r = _client(enforce.port, seat_id, lease)
    stream = f"{tenant}:worker.{seat_id}"
    entry_id = r.xadd(stream, {"data": "{}"}, maxlen=100, approximate=True)
    direct = redis.Redis.from_url(UPSTREAM)
    try:
        ((_, fields),) = direct.xrange(stream, min=entry_id, max=entry_id)
        assert fields[b"data"] == b"{}"
        assert DispatchStamp.decode(fields[STAMP_FIELD]) == DispatchStamp(tenant, seat_id, "worker")
        with pytest.raises(redis.exceptions.NoPermissionError):
            r.xadd(stream, {"data": "{}", "motet_stamp": '{"tenant_id":"platform"}'})
    finally:
        direct.delete(stream)


def test_wrong_lease_or_no_auth_is_refused(enforce, seat, tenant) -> None:
    seat_id, _ = seat
    with pytest.raises(redis.exceptions.AuthenticationError):
        _client(enforce.port, seat_id, "sl_not-a-real-lease").ping()
    with pytest.raises((redis.exceptions.AuthenticationError, redis.exceptions.AuthenticationWrongNumberOfArgsError,
                        redis.exceptions.ResponseError)):
        _client(enforce.port).get(f"{tenant}:work:x")


def test_pipelines_keep_order_around_refusals(enforce, seat, tenant) -> None:
    seat_id, lease = seat
    r = _client(enforce.port, seat_id, lease)
    pipe = r.pipeline(transaction=False)
    pipe.set(f"{tenant}:p:1", "a")
    pipe.get("othertenant:p")
    pipe.set(f"{tenant}:p:2", "b")
    pipe.get(f"{tenant}:p:1")
    results = pipe.execute(raise_on_error=False)
    assert results[0] is True
    assert isinstance(results[1], redis.exceptions.NoPermissionError)
    assert results[2] is True and results[3] == b"a"


def test_a_refused_command_aborts_the_transaction(enforce, seat, tenant) -> None:
    seat_id, lease = seat
    r = _client(enforce.port, seat_id, lease)
    r.delete(f"{tenant}:tx")
    pipe = r.pipeline(transaction=True)
    pipe.set(f"{tenant}:tx", "1")
    pipe.get("othertenant:tx")
    with pytest.raises(redis.exceptions.ResponseError):
        pipe.execute()
    assert r.get(f"{tenant}:tx") is None
    ok = r.pipeline(transaction=True)
    ok.set(f"{tenant}:tx", "2")
    ok.get(f"{tenant}:tx")
    assert ok.execute() == [True, b"2"]


def test_channels_search_and_scan(enforce, seat, tenant) -> None:
    seat_id, lease = seat
    r = _client(enforce.port, seat_id, lease)
    assert r.publish(f"{tenant}:events:channel", "hi") >= 0
    with pytest.raises(redis.exceptions.NoPermissionError):
        r.publish("othertenant:events:channel", "hi")
    with pytest.raises(redis.exceptions.NoPermissionError):
        r.execute_command("FT.CREATE", f"artifact_chunks:{tenant}", "SCHEMA", "a", "TAG")
    with pytest.raises(redis.exceptions.NoPermissionError):
        r.execute_command("FT.SEARCH", "artifact_chunks:othertenant", "*")
    with pytest.raises(redis.exceptions.NoPermissionError):
        r.execute_command("FT._LIST")
    list(r.scan_iter(match=f"{tenant}:p:*"))
    with pytest.raises(redis.exceptions.NoPermissionError):
        list(r.scan_iter(match="*"))
    with pytest.raises(redis.exceptions.NoPermissionError):
        list(r.scan_iter(match=f"{tenant}:vault:*"))


def test_pubsub_and_blocking_reads_through_the_proxy(enforce, seat, tenant) -> None:
    seat_id, lease = seat
    sub = _client(enforce.port, seat_id, lease).pubsub()
    sub.subscribe(f"{tenant}:events:channel")
    assert sub.get_message(timeout=5)["type"] == "subscribe"
    pub = _client(enforce.port, seat_id, lease)
    pub.publish(f"{tenant}:events:channel", "hello")
    message = None
    deadline = time.time() + 5
    while time.time() < deadline and not message:
        message = sub.get_message(ignore_subscribe_messages=True, timeout=1)
    assert message and message["data"] == b"hello"
    sub.close()

    blocker = _client(enforce.port, seat_id, lease)
    got: list = []
    t = threading.Thread(target=lambda: got.append(blocker.blpop(f"{tenant}:queue", timeout=5)))
    t.start()
    time.sleep(0.3)
    pub.rpush(f"{tenant}:queue", "job")
    t.join(8)
    assert got and got[0] == (f"{tenant}:queue".encode(), b"job")

    pub.delete(f"{tenant}:stream")
    pub.xgroup_create(f"{tenant}:stream", "g", id="0", mkstream=True)
    pub.xadd(f"{tenant}:stream", {"a": "1"})
    assert pub.xreadgroup("g", "c", {f"{tenant}:stream": ">"}, count=1, block=1000)


def test_log_mode_forwards_and_records(seat, tenant) -> None:
    running = _Running("log")
    try:
        seat_id, lease = seat
        r = _client(running.port, seat_id, lease)
        r.set("othertenant:logged", "1")  # would be refused under enforce
        assert r.get("othertenant:logged") == b"1"
        labels = [k[3] for k in running.gateway.refusals.counts]
        assert any("othertenant" in label or "no rule" in label for label in labels)
        r.delete("othertenant:logged")
    finally:
        running.stop()


def test_log_mode_records_every_unauthenticated_command(seat, tenant) -> None:
    """enforce refuses anything before AUTH, so log records each such command, even one a rule would allow."""
    running = _Running("log")
    try:
        anon = _client(running.port)
        anon.exists("motet:fd:anything")  # readable to a seat, but this client never authenticated
        labels = [(k[1], k[3]) for k in running.gateway.refusals.counts]
        assert ("unauthenticated", "unauthenticated exists") in labels
    finally:
        running.stop()


def test_off_mode_accepts_any_auth_and_checks_nothing(seat, tenant) -> None:
    running = _Running("off")
    try:
        r = _client(running.port, "core_whoever", "claim")
        r.set("othertenant:off", "1")
        assert r.get("othertenant:off") == b"1"
        r.delete("othertenant:off")
        assert not running.gateway.refusals.counts
    finally:
        running.stop()
