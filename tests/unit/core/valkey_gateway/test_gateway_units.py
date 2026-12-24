"""
Motet - Valkey gateway unit tests: framing, key extraction, rules

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    RESP framing (partial reads, inline commands, pushes); key extraction
    from a real Valkey 9.1 ``COMMAND`` table (``COPY`` source read and
    destination write, ``XREADGROUP`` streams after ``STREAMS``, ``EVAL``
    key counts, subcommands); and the rule table: tenant keys, refused
    families, append-only audit, read-only platform data, own-member sets,
    dispatch to the tenant's workers only (XADD and the command reclaim
    script), bundles the tenant may load, channels, search indexes, SCAN patterns, scripts and server
    commands; the worker's MCP signal channel; and who a claim or a lease
    is (a role with no gateway rules gets no identity).

Dependencies:
    - motet.core.valkey_gateway.commands: CommandTable.recorded() (the full COMMAND reply of Valkey 9.1.1)
    - motet.core.valkey_gateway.resp / commands / rules

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_units.py -q
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys

import pytest

from motet.core.valkey_gateway.commands import CommandTable
from motet.core.valkey_gateway.resp import command_parser, encode_command, reply_parser
from motet.core.valkey_gateway.rules import DENY, READ_ONLY, Identity, RuleEngine, key_shape

pytestmark = pytest.mark.unit



@pytest.fixture(scope="module")
def table() -> CommandTable:
    return CommandTable.recorded()


SEAT = Identity(seat_id="core_ab12cd34", tenant_id="acme", role="worker")


def _engine(**kwargs) -> RuleEngine:
    return RuleEngine(may_dispatch_to=lambda tenant, worker: worker.startswith(tenant) or worker == "platform",
                      **kwargs)


def _decide(table, ident, *words, engine=None):
    args = [w.encode() if isinstance(w, str) else w for w in words]
    return (engine or _engine()).decide(ident, args, table.lookup(args))


# --- framing ---

def test_commands_split_across_reads_and_inline() -> None:
    data = encode_command([b"SET", b"k", b"v"]) + encode_command([b"GET", b"k"]) + b"PING\r\n"
    expected = [[b"SET", b"k", b"v"], [b"GET", b"k"], [b"PING"]]
    # Three bytes at a time: nothing is lost or produced early.
    parser = command_parser()
    got = []
    for i in range(0, len(data), 3):
        parser.feed(data[i:i + 3])
        got.extend(parser.commands())
    assert got == expected
    # A command cut mid-argument waits for the rest.
    partial = command_parser()
    partial.feed(data[:7])
    assert list(partial.commands()) == []
    partial.feed(data[7:])
    assert list(partial.commands()) == expected


def test_replies_are_split_whole_and_pushes_flagged() -> None:
    parser = reply_parser()
    stream = b"+OK\r\n$3\r\nabc\r\n*2\r\n:1\r\n$-1\r\n>3\r\n$7\r\nmessage\r\n$1\r\nc\r\n$1\r\nx\r\n%1\r\n+k\r\n:2\r\n"
    parser.feed(stream[:10])
    first = list(parser.replies())
    parser.feed(stream[10:])
    rest = list(parser.replies())
    replies = first + rest
    assert [r for r, _ in replies] == [b"+OK\r\n", b"$3\r\nabc\r\n", b"*2\r\n:1\r\n$-1\r\n",
                                        b">3\r\n$7\r\nmessage\r\n$1\r\nc\r\n$1\r\nx\r\n", b"%1\r\n+k\r\n:2\r\n"]
    assert [p for _, p in replies] == [False, False, False, True, False]


# --- key extraction ---

@pytest.mark.parametrize("words,expected", [
    (["COPY", "a", "b"], [("a", "read"), ("b", "write")]),
    (["XREADGROUP", "GROUP", "g", "c", "COUNT", "1", "BLOCK", "0", "STREAMS", "s1", "s2", ">", ">"], [("s1", "read"), ("s2", "read")]),
    (["EVAL", "return 1", "2", "k1", "k2", "arg"], [("k1", "write"), ("k2", "write")]),
    (["MSET", "a", "1", "b", "2"], [("a", "write"), ("b", "write")]),
    (["XINFO", "STREAM", "s"], [("s", "read")]),
    (["BLPOP", "q1", "q2", "0"], [("q1", "write"), ("q2", "write")]),
    (["SCAN", "0"], []),
])
def test_keys_come_from_the_servers_key_specs(table, words, expected) -> None:
    args = [w.encode() for w in words]
    assert [(k.decode(), a) for k, a in table.lookup(args).keys(args)] == expected


# --- rules ---

def test_tenant_keys_and_refused_families(table) -> None:
    assert _decide(table, SEAT, "SET", "acme:work:1", "v").allowed
    for key in ("globex:work:1", "acme:vault:credential:x", "motet:auth:refresh_token:u:s", "untenanted:key"):
        assert not _decide(table, SEAT, "GET", key).allowed, key
    # The tenant's domain record: readable, never writable.
    assert _decide(table, SEAT, "HGETALL", "acme:tenant:domain").allowed
    assert not _decide(table, SEAT, "HSET", "acme:tenant:domain", "tier", "enterprise").allowed
    # Budget limits likewise: a seat reads them and cannot raise them.
    assert _decide(table, SEAT, "HGETALL", "acme:budget:config:monthly").allowed
    assert not _decide(table, SEAT, "HSET", "acme:budget:config:monthly", "limit", "1e9").allowed
    # COPY from another tenant into mine: the read of the source is refused.
    assert not _decide(table, SEAT, "COPY", "globex:x", "acme:x").allowed


def test_audit_is_append_only_and_platform_data_read_only(table) -> None:
    assert _decide(table, SEAT, "XADD", "acme:audit:events", "*", "e", "1").allowed
    assert not _decide(table, SEAT, "XRANGE", "acme:audit:events", "-", "+").allowed
    # The platform catalog reaches a seat as its tenant's blob copy: read, never written.
    assert not _decide(table, SEAT, "HGETALL", "motet:fd:tool:x").allowed
    assert _decide(table, SEAT, "GET", "acme:fd_blob").allowed
    assert _decide(table, SEAT, "GET", "acme:fd_blob:version").allowed
    assert not _decide(table, SEAT, "SET", "acme:fd_blob:version", "v").allowed
    assert not _decide(table, SEAT, "GET", "globex:fd_blob").allowed
    assert _decide(table, SEAT, "GET", "acme:docs_index").allowed
    assert _decide(table, SEAT, "GET", "acme:docs_index:version").allowed
    assert not _decide(table, SEAT, "SET", "acme:docs_index", "v").allowed
    assert not _decide(table, SEAT, "GET", "globex:docs_index").allowed


def test_own_rows_and_member_sets(table) -> None:
    assert _decide(table, SEAT, "HSET", "acme:worker:registration:core_ab12cd34", "f", "v").allowed
    assert not _decide(table, SEAT, "HSET", "acme:worker:registration:core_other", "f", "v").allowed
    assert _decide(table, SEAT, "SADD", "acme:worker:ready", "core_ab12cd34").allowed
    assert not _decide(table, SEAT, "SREM", "acme:worker:ready", "core_other").allowed
    assert _decide(table, SEAT, "SISMEMBER", "acme:worker:ready", "core_ab12cd34").allowed
    assert not _decide(table, SEAT, "SISMEMBER", "acme:worker:ready", "core_other").allowed
    assert not _decide(table, SEAT, "SCARD", "acme:worker:ready").allowed
    # The unprefixed rows and sets are a blank-pool process's: a seat whose lease already names its tenant
    # still writes its own there until its claim moves them, and never another seat's.
    assert _decide(table, SEAT, "HSET", "worker:registration:core_ab12cd34", "f", "v").allowed
    assert not _decide(table, SEAT, "HSET", "worker:registration:core_other", "f", "v").allowed
    assert _decide(table, SEAT, "SADD", "worker:ready", "core_ab12cd34").allowed
    assert not _decide(table, SEAT, "SADD", "worker:ready", "core_other").allowed
    blank = Identity(seat_id="core_blank01", tenant_id="", role="worker")
    assert _decide(table, blank, "HSET", "worker:registration:core_blank01", "f", "v").allowed
    assert _decide(table, blank, "SADD", "worker:ready", "core_blank01").allowed
    assert not _decide(table, blank, "SADD", "worker:ready", "core_other").allowed
    assert _decide(table, blank, "HGETALL", "motet:roster:_platform").allowed
    assert _decide(table, SEAT, "HGETALL", "motet:roster:_platform").allowed
    # Moving its rows at the claim, a seat finds its own metric samples and never lists the index.
    assert _decide(table, SEAT, "SCAN", "0", "MATCH", "worker:metrics:core_ab12cd34:*", "COUNT", "200").allowed
    assert _decide(table, SEAT, "SREM", "worker:metrics:index", "core_ab12cd34:latency").allowed
    assert not _decide(table, SEAT, "SMEMBERS", "worker:metrics:index").allowed


def test_a_seat_scans_no_discovery_stream_and_not_its_whole_tenant(table) -> None:
    assert not _decide(table, SEAT, "SCAN", "0", "MATCH", "acme:discovery:*").allowed
    assert not _decide(table, SEAT, "SCAN", "0", "MATCH", "acme:*").allowed  # reaches the vault rows
    assert not _decide(table, SEAT, "HSET", "motet:roster:_platform", "f", "v").allowed


def test_streams_own_and_dispatch(table) -> None:
    assert _decide(table, SEAT, "XREADGROUP", "GROUP", "motet", "c", "STREAMS", "acme:worker.core_ab12cd34", ">").allowed
    assert _decide(table, SEAT, "XADD", "acme:worker.acme_other", "*", "d", "1").allowed
    assert _decide(table, SEAT, "XADD", "worker.platform", "*", "d", "1").allowed
    assert _decide(table, SEAT, "XADD", "worker.platform:wake", "*", "d", "1").allowed
    # Another seat's stream takes only an XADD; a platform member and another tenant's seat none.
    assert not _decide(table, SEAT, "XREADGROUP", "GROUP", "motet", "c", "STREAMS", "acme:worker.acme_other", ">").allowed
    assert not _decide(table, SEAT, "XADD", "worker.platform_a", "*", "d", "1").allowed
    assert not _decide(table, SEAT, "XADD", "worker.acme_other", "*", "d", "1").allowed
    assert not _decide(table, SEAT, "XADD", "globex:worker.globex_1", "*", "d", "1").allowed
    assert not _decide(table, SEAT, "XADD", "acme:worker.globex_1", "*", "d", "1").allowed
    assert not _decide(table, SEAT, "XREADGROUP", "GROUP", "motet", "c", "STREAMS", "command_processing", ">").allowed


def test_channels_patterns_scan_search_scripts_server(table) -> None:
    assert _decide(table, SEAT, "PUBLISH", "acme:events:channel", "m").allowed
    assert not _decide(table, SEAT, "PUBLISH", "motet:events:channel", "m").allowed
    assert _decide(table, SEAT, "SUBSCRIBE", "acme:events:channel", "motet:events:channel").allowed
    assert not _decide(table, SEAT, "PSUBSCRIBE", "*:events:channel").allowed
    assert _decide(table, SEAT, "PSUBSCRIBE", "acme:events:*").allowed
    assert _decide(table, SEAT, "SCAN", "0", "MATCH", "acme:work:*").allowed
    assert not _decide(table, SEAT, "SCAN", "0").allowed
    assert not _decide(table, SEAT, "SCAN", "0", "MATCH", "*").allowed
    assert not _decide(table, SEAT, "SCAN", "0", "MATCH", "acme:vault:*").allowed
    script = b"return redis.call('GET', KEYS[1])"
    assert not _decide(table, SEAT, "EVAL", script, "1", "acme:x").allowed
    allowed = _engine(script_allowlist=frozenset({hashlib.sha1(script).hexdigest()}))
    assert _decide(table, SEAT, "EVAL", script, "1", "acme:x", engine=allowed).allowed
    assert not _decide(table, SEAT, "EVAL", script, "1", "globex:x", engine=allowed).allowed
    for words in (["FLUSHALL"], ["CONFIG", "GET", "*"], ["KEYS", "*"], ["CLIENT", "LIST"]):
        assert not _decide(table, SEAT, *words).allowed, words
    assert _decide(table, SEAT, "PING").allowed


def test_refusal_labels_group_by_key_shape() -> None:
    assert key_shape("acme:cmd:meta:0f3c9a1b2c3d4e5f", SEAT) == "{T}:cmd:meta:*"
    assert key_shape("worker:registration:core_ab12cd34", SEAT) == "worker:registration:{S}"


def test_waiters_metrics_and_discovery_streams(table) -> None:
    worker = Identity(seat_id="core_ab12cd34", tenant_id="acme", role="worker")
    assert _decide(table, worker, "LPUSH", "acme:wake:{05b5b66f-c966-4679-8471-33d5cbbfc7d3}:result", "1").allowed
    assert _decide(table, worker, "SET", "acme:result:done:{05b5b66f-c966-4679-8471-33d5cbbfc7d3}", "1").allowed
    assert not _decide(table, worker, "LPUSH", "globex:wake:{05b5b66f-c966-4679-8471-33d5cbbfc7d3}:result", "1").allowed
    assert _decide(table, worker, "SETEX", "acme:worker:metrics:core_ab12cd34:motet_tool_requests_total", "60", "1").allowed
    assert not _decide(table, worker, "SETEX", "acme:worker:metrics:core_other:x", "60", "1").allowed
    assert _decide(table, worker, "SADD", "acme:worker:metrics:index", "core_ab12cd34").allowed
    # Discovery streams: only those named by its own seat id.
    stream = "acme:discovery:mcp:core_ab12cd34:mcp-weather-project-discovery-tenant:default-requests"
    assert _decide(table, worker, "XADD", stream, "*", "r", "1").allowed
    assert not _decide(table, worker, "XADD", stream.replace("acme", "globex"), "*", "r", "1").allowed
    assert not _decide(table, worker, "XADD", stream.replace("core_ab12cd34", "core_other01"), "*", "r", "1").allowed
    assert not _decide(table, worker, "XADD", stream.replace("core_ab12cd34", "mcp-tenant-acme"), "*", "r", "1").allowed


def test_a_worker_hears_its_tenants_mcp_signals_and_no_seat_publishes_them(table) -> None:
    from motet.core.mcp.server_control import signals_channel

    channel = signals_channel("acme")
    assert channel == "acme:mcp:signals"  # the string the rules build
    assert _decide(table, SEAT, "SUBSCRIBE", channel).allowed
    assert not _decide(table, SEAT, "SUBSCRIBE", signals_channel("globex")).allowed
    # Only the platform publishes there.
    assert not _decide(table, SEAT, "PUBLISH", channel, "service_ready:weather").allowed
    bundle = Identity(seat_id="bundle_1", tenant_id="acme", role="bundle", bundle_id="sales", namespace="sales")
    assert not _decide(table, bundle, "SUBSCRIBE", channel).allowed
    assert not _decide(table, bundle, "PUBLISH", channel, "service_ready:weather").allowed


def test_metrics_members_and_counters(table) -> None:
    assert _decide(table, SEAT, "SADD", "acme:worker:metrics:index", "core_ab12cd34:motet_model_latency_seconds").allowed
    assert not _decide(table, SEAT, "SADD", "acme:worker:metrics:index", "core_other:motet_model_latency_seconds").allowed
    assert not _decide(table, SEAT, "EXPIRE", "acme:worker:metrics:index", "1").allowed
    assert not _decide(table, SEAT, "EXPIRE", "acme:worker:ready", "1").allowed
    assert _decide(table, SEAT, "HINCRBY", "acme:routing:analysis_decisions:2026-09-25", "fast_path", "1").allowed
    assert not _decide(table, SEAT, "HINCRBY", "globex:routing:analysis_decisions:2026-09-25", "fast_path", "1").allowed


def test_a_seat_adds_only_itself_to_its_tenants_sets_and_runs_its_own_discovery_streams(table) -> None:
    assert _decide(table, SEAT, "SADD", "acme:worker:registered", "core_ab12cd34").allowed
    assert not _decide(table, SEAT, "SADD", "acme:worker:registered", "core_other01").allowed
    assert not _decide(table, SEAT, "PUBLISH", "acme:manager:mcp-tenant-acme:signals", "ready").allowed
    assert _decide(table, SEAT, "XADD", "acme:discovery:mcp:core_ab12cd34:mcp-playwright-requests", "*", "a", "1").allowed


def _lease_registry(monkeypatch: pytest.MonkeyPatch, session) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry",
                        lambda: SimpleNamespace(verify_lease=lambda token: session))


def test_a_bundle_seat_lease_is_the_bundle_role_with_its_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats.registry import SeatLeaseSession
    from motet.core.valkey_gateway.auth import Authenticator

    _lease_registry(monkeypatch, SeatLeaseSession(seat_id="bundle_1", role="bundle", tenant_id="acme",
                                                  host_id="docker-local", bundle_id="sales"))
    ident = Authenticator("enforce").authenticate("bundle_1", "sl_token")
    assert ident is not None and ident.role == "bundle" and ident.bundle_id == "sales"

    engine = RuleEngine()
    # Of its tenant's bundle registry, its own bundle's rows and the generation: read only.
    own = engine.matching_rule(ident, "acme:bundle_registry:install:sales")
    assert (own.pattern, own.access) == ("{T}:bundle_registry:install:{B}", READ_ONLY)
    assert engine.matching_rule(ident, "acme:bundle_registry:pkg:sales:v1").access == READ_ONLY
    assert engine.matching_rule(ident, "acme:bundle_registry:gen").access == READ_ONLY
    assert engine.matching_rule(ident, "acme:bundle_registry:loaded:bundle_1").access == "rw"
    for other in ("acme:bundle_registry:install:crm", "acme:bundle_registry:pkg:crm:v1", "acme:bundle_registry:installs",
                  "acme:bundle_registry:loaded:core_w1", "acme:bundle_registry:hosted"):
        assert engine.matching_rule(ident, other).access == DENY
    assert engine.matching_rule(ident, "globex:bundle_registry:install:sales") is None
    assert engine.matching_rule(ident, "acme:discovery:mcp:mcp-tenant-acme:req").access == DENY
    assert engine.matching_rule(ident, "acme:worker.bundle_1").pattern == "{T}:worker.{S}"


def test_a_bundle_seat_lease_without_a_bundle_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats.registry import SeatLeaseSession
    from motet.core.valkey_gateway.auth import Authenticator

    _lease_registry(monkeypatch, SeatLeaseSession(seat_id="bundle_1", role="bundle", tenant_id="acme",
                                                  host_id="docker-local"))
    assert Authenticator("enforce").authenticate("bundle_1", "sl_token") is None


def test_a_lease_for_the_platform_tenant_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """``platform`` holds the platform's own state; no seat's session is ever its tenant."""
    from motet.core.distributed.seats.registry import SeatLeaseSession
    from motet.core.valkey_gateway.auth import Authenticator

    _lease_registry(monkeypatch, SeatLeaseSession(seat_id="core_p_1", role="worker", tenant_id="platform",
                                                  host_id="docker-local"))
    assert Authenticator("enforce").authenticate("core_p_1", "sl_token") is None


def test_a_lease_of_a_role_with_no_gateway_rules_is_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats.registry import SeatLeaseSession
    from motet.core.valkey_gateway.auth import Authenticator

    for role in ("manager", "workspace"):
        _lease_registry(monkeypatch, SeatLeaseSession(seat_id="manager_acme", role=role, tenant_id="acme",
                                                      host_id="docker-local"))
        assert Authenticator("enforce").authenticate("manager_acme", "sl_token") is None


def test_a_claim_is_a_worker_whatever_its_id_says_in_log_mode_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """``manager_acme`` claims nothing by its name: its tenant is the one routing trusts for that id."""
    from types import SimpleNamespace

    from motet.core.valkey_gateway.auth import Authenticator

    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry",
                        lambda: SimpleNamespace(get=lambda seat_id: None))
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service",
                        lambda: SimpleNamespace(get_worker_info=lambda worker_id: None))
    trusted = {"manager_acme": "", "core_ab12cd34": "acme"}
    monkeypatch.setattr("motet.core.distributed.worker_tenancy.routing_tenant",
                        lambda worker_id, assigned: trusted[worker_id])
    assert Authenticator("log").authenticate("manager_acme", "claim") == Identity(
        seat_id="manager_acme", tenant_id="", role="worker", source="claim")
    assert Authenticator("log").authenticate("core_ab12cd34", "claim") == Identity(
        seat_id="core_ab12cd34", tenant_id="acme", role="worker", source="claim")
    assert Authenticator("enforce").authenticate("core_ab12cd34", "claim") is None


def test_a_seat_may_reclaim_only_on_its_own_tenants_worker_streams(table) -> None:
    """The reclaim script deletes only the undelivered entry holding the caller's waiter id (a random capability)."""
    from motet.core.distributed.command_reclaim import RECLAIM_UNDELIVERED_SCRIPT, RECLAIM_UNDELIVERED_SHA
    from motet.core.valkey_gateway.server import default_script_allowlist

    assert RECLAIM_UNDELIVERED_SHA in default_script_allowlist()
    engine = _engine(script_allowlist=default_script_allowlist())
    ask = lambda stream: _decide(table, SEAT, "EVALSHA", RECLAIM_UNDELIVERED_SHA, "1", stream, "motet", "w1",  # noqa: E731
                                 engine=engine)
    assert ask("acme:worker.acme_other").allowed
    assert ask("worker.platform").allowed
    assert not ask("globex:worker.globex_1").allowed
    assert _decide(table, SEAT, "EVAL", RECLAIM_UNDELIVERED_SCRIPT, "1", "acme:worker.acme_other", "motet", "w1",
                   engine=engine).allowed
    # Another allowlisted script is not a reclaim: it gets no dispatch-stream pass.
    lock_sha = next(iter(default_script_allowlist() - {RECLAIM_UNDELIVERED_SHA}))
    assert not _decide(table, SEAT, "EVALSHA", lock_sha, "1", "acme:worker.acme_other", "x", engine=engine).allowed


def test_the_gateway_opens_no_valkey_client_before_it_can_reach_tenants() -> None:
    """A client opened while the settings load reads the platform's Valkey alone, for as long as the process runs.

    The dispatch check then finds no tenant's worker and refuses every call from a worker to another or to a
    bundle's seat. A process of its own, as the gateway starts, with the Valkey URL its container has.
    """
    program = """
import motet.core.distributed.redis_manager as redis_manager
from motet.core.valkey_gateway import __main__, processes
from motet.core.valkey_gateway.server import Gateway, GatewayConfig
gateway = Gateway(GatewayConfig.from_env())
assert redis_manager._redis_manager is None, "a Valkey client was opened before the tenant resolver was set"
from motet.core.distributed.plane_router import RoutingClient, set_tenant_url_resolver
set_tenant_url_resolver(gateway.tenant_url)
assert isinstance(redis_manager.get_sync_redis_client("worker_readiness"), RoutingClient)
"""
    env = {name: value for name, value in os.environ.items() if not name.startswith("MOTET_")}
    ran = subprocess.run([sys.executable, "-c", program], env={**env, "MOTET_REDIS_URL": "redis://127.0.0.1:1/0"},
                         capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr[-2000:]


def test_the_conversation_inbox_is_the_workers_and_not_a_bundles(table) -> None:
    """Its scripts pass on the tenant's own keys; a bundle's code can neither read a person's inbox nor write to it."""
    from motet.core.distributed.inbox_scripts import SCRIPTS
    from motet.core.valkey_gateway.server import default_script_allowlist

    engine = _engine(script_allowlist=default_script_allowlist())
    bundle = Identity(seat_id="bundle_ab12cd34", tenant_id="acme", role="bundle", bundle_id="sales", namespace="sales")
    names = ("active_turn", "inbox", "waiting", "queue", "queue_held", "message_turns", "taken:l1")
    keys = [f"acme:conversation:c1:{name}" for name in names]
    for script in SCRIPTS:
        assert _decide(table, SEAT, "EVAL", script, str(len(keys)), *keys, "x", engine=engine).allowed
        assert not _decide(table, SEAT, "EVAL", script, "1", "globex:conversation:c1:inbox", engine=engine).allowed
        assert not _decide(table, bundle, "EVAL", script, str(len(keys)), *keys, "x", engine=engine).allowed
    for key in (*keys, "acme:conversation:waiting_index"):
        assert not _decide(table, bundle, "DEL", key, engine=engine).allowed, key


def test_a_seat_reads_its_tenants_bundle_registry_and_never_writes_it(table) -> None:
    """The install row names the version and the package row its hash: a seat that could write them could run anything."""
    tenant = SEAT.tenant_id
    assert _decide(table, SEAT, "GET", f"{tenant}:bundle_registry:install:sales").allowed
    assert _decide(table, SEAT, "GET", f"{tenant}:bundle_registry:pkg:sales:v1").allowed
    assert _decide(table, SEAT, "SMEMBERS", f"{tenant}:bundle_registry:installs").allowed
    assert not _decide(table, SEAT, "SET", f"{tenant}:bundle_registry:install:sales", "{}").allowed
    assert not _decide(table, SEAT, "SADD", f"{tenant}:bundle_registry:installs", "sales").allowed
    assert not _decide(table, SEAT, "DEL", f"{tenant}:bundle_registry:pkg:sales:v1").allowed
    # Another tenant's registry, and the keys the single registry used, are not a seat's to read.
    assert not _decide(table, SEAT, "GET", "globex:bundle_registry:install:sales").allowed
    assert not _decide(table, SEAT, "HGETALL", "bundle:sales:registry").allowed
    assert not _decide(table, SEAT, "SMEMBERS", "bundle:_hosted").allowed


def test_there_is_no_task_locator(table) -> None:
    assert not _decide(table, SEAT, "GET", "motet:task:live:t-1a2b").allowed
    assert _decide(table, SEAT, "GET", "acme:task:live:t-1a2b").allowed



# --- an MCP server seat that serves its own stream link ---

MCP_SEAT = Identity(seat_id="mcp_0a1b2c3d4e", tenant_id="acme", role="mcp_server")
OWN_LINK = "acme:mcp:mcp_0a1b2c3d4e:mcp-weather-tenant-acme-"


def test_an_mcp_server_seat_lease_is_its_own_role(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats.registry import SeatLeaseSession
    from motet.core.valkey_gateway.auth import Authenticator

    _lease_registry(monkeypatch, SeatLeaseSession(seat_id="mcp_0a1b2c3d4e", role="mcp_server", tenant_id="acme",
                                                  host_id="docker-local"))
    ident = Authenticator("enforce").authenticate("mcp_0a1b2c3d4e", "sl_token")
    assert ident is not None and (ident.role, ident.tenant_id) == ("mcp_server", "acme")
    # Another seat's id with this lease is nobody.
    assert Authenticator("enforce").authenticate("core_ab12cd34", "sl_token") is None


def test_an_mcp_server_seat_that_claims_is_never_read_as_a_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.valkey_gateway.auth import Authenticator

    record = SimpleNamespace(role="mcp_server", tenant_id="acme", fields={})
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry",
                        lambda: SimpleNamespace(get=lambda seat_id: record))
    ident = Authenticator("log").authenticate("mcp_0a1b2c3d4e", "claim")
    assert ident is not None and (ident.role, ident.tenant_id) == ("mcp_server", "acme")


@pytest.mark.parametrize("words", [
    ["XADD", OWN_LINK + "responses", "MAXLEN", "~", "200", "*", "f", "v"],
    ["XREADGROUP", "GROUP", "g", "c", "COUNT", "10", "BLOCK", "1000", "STREAMS", OWN_LINK + "requests", ">"],
    ["XREADGROUP", "GROUP", "g", "c", "STREAMS", OWN_LINK + "requests", OWN_LINK + "link", ">", ">"],
    ["XGROUP", "CREATE", OWN_LINK + "link", "g", "0", "MKSTREAM"],
    ["XACK", OWN_LINK + "link", "g", "1-0"],
    ["XDEL", OWN_LINK + "link", "1-0"],
    ["EXPIRE", OWN_LINK + "requests", "1800"],
    ["PERSIST", OWN_LINK + "requests"],
    # A discovery instance's link (a version listed for its publish) sits under its own segment.
    ["XGROUP", "CREATE", "acme:discovery:mcp:mcp_0a1b2c3d4e:mcp-weather-project-discovery-tenant:publish-b26-link",
     "g", "0", "MKSTREAM"],
    ["XADD", "acme:discovery:mcp:mcp_0a1b2c3d4e:mcp-weather-project-discovery-tenant:publish-b26-state",
     "MAXLEN", "1", "*", "life", "l", "state", "open"],
    ["PING"],
])
def test_an_mcp_server_seat_reads_and_writes_the_streams_of_its_own_link(table, words) -> None:
    assert _decide(table, MCP_SEAT, *words).allowed


@pytest.mark.parametrize("words", [
    # Another seat's link, streams under another routing prefix, another tenant's.
    ["XADD", "acme:mcp:mcp_ffffffffff:mcp-weather-tenant-acme-requests", "*", "f", "v"],
    ["XREADGROUP", "GROUP", "g", "c", "STREAMS", OWN_LINK + "requests",
     "acme:mcp:mcp-tenant-acme:mcp-github-user-acme-default-u1-requests", ">", ">"],
    ["XADD", "globex:mcp:mcp_0a1b2c3d4e:mcp-weather-tenant-globex-requests", "*", "f", "v"],
    ["XADD", "acme:discovery:mcp:mcp_ffffffffff:mcp-weather-project-discovery-tenant:publish-b26-requests", "*", "f", "v"],
    ["XADD", "acme:discovery:mcp:mcp-tenant-acme:mcp-weather-project-discovery-tenant:default-requests", "*", "f", "v"],
    # The tenant's working set, which every other seat role may use.
    ["GET", "acme:mem:conversation:c1"],
    ["XRANGE", "acme:task:t1:events", "-", "+"],
    ["HGETALL", "acme:mcp:installed"],
    ["XRANGE", "acme:lockbox:uses", "-", "+"],
    # A worker's command stream: the dispatch check that lets a seat reach its tenant's workers.
    ["XADD", "acme:worker.acme_core_1", "*", "f", "v"],
    ["XADD", "worker.platform", "*", "f", "v"],
    # Its own keys, with a command outside streams.
    ["SET", OWN_LINK + "requests", "v"],
    ["DEL", OWN_LINK + "requests"],
    # No pub/sub, scan, script, search or roster.
    ["SUBSCRIBE", "acme:events:channel"],
    ["PUBLISH", "acme:events:channel", "m"],
    ["PSUBSCRIBE", "acme:*"],
    ["SCAN", "0", "MATCH", "acme:mcp:mcp_0a1b2c3d4e:*"],
    ["EVAL", "return 1", "1", OWN_LINK + "requests"],
    ["SADD", "acme:worker:ready", "mcp_0a1b2c3d4e"],
    ["FT.SEARCH", "imf_memory_vectors_idx:acme", "*"],
    ["MULTI"],
    ["KEYS", "*"],
    ["FLUSHALL"],
])
def test_an_mcp_server_seat_reaches_nothing_but_its_own_link(table, words) -> None:
    decision = _decide(table, MCP_SEAT, *words)
    assert not decision.allowed, words


def test_an_mcp_server_seat_with_no_tenant_reaches_no_key(table) -> None:
    blank = Identity(seat_id="mcp_0a1b2c3d4e", tenant_id="", role="mcp_server")
    assert not _decide(table, blank, "XADD", ":mcp:mcp_0a1b2c3d4e:mcp-weather-tenant-acme-requests", "*", "f", "v").allowed
    assert _decide(table, blank, "PING").allowed


def test_no_other_role_gains_the_mcp_server_rows(table) -> None:
    # A worker reaches a link's streams through its tenant's working set;
    # a bundle seat is refused them by nothing new.
    assert _decide(table, SEAT, "XADD", OWN_LINK + "requests", "*", "f", "v").allowed
    engine = RuleEngine()
    assert engine.matching_rule(SEAT, OWN_LINK + "requests").pattern == "{T}:*"
