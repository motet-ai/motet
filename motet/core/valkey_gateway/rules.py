"""
Motet - Valkey gateway: identities and the rule table

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Decides, for one authenticated connection, whether a command may run.
    The rules are written against today's key names (no renames) and read
    top to bottom; the first rule whose pattern matches a key decides it.
    Every key a command touches must be allowed, with the access (read or
    write) and, where a rule says so, the command it is limited to.

    Patterns use ``{T}`` for the connection's tenant, ``{S}`` for its seat
    (worker) id, ``{B}`` for a bundle
    seat's bundle and ``{N}`` for that bundle's namespace; ``*`` matches
    any suffix. A bundle seat (role ``bundle``) gets a worker's keys except
    MCP discovery streams; of its tenant's bundle registry only its own
    bundle's rows and the generation; and its namespace's state. Every seat
    reads the tenant's name index (``{T}:bundle_names``), which says which
    installed bundle serves each name; only the platform writes it. Commands that are not about keys (pub/sub channels, SCAN
    patterns, search indexes, scripts, server commands) have their own
    small checks below the table.

    A fleet identity (role ``fleet``: a platform process logged in for one
    tenant's Valkey) skips the table: it is the platform's own code, which
    held that Valkey's password before the gateway carried its traffic. It
    may send any command but the server's own controls (``FLEET_REFUSED``);
    where its keys may go is the router's (``server._route``): its tenant's
    Valkey only, never the platform's.

Dependencies:
    - motet.core.valkey_gateway.commands: CommandSpec, READ / WRITE
    - motet.core.distributed.command_reclaim: the reclaim script a seat may run on its tenant's worker streams
    - motet.core.distributed.dispatch_stamp: the stamp field, and XADD's entry id and trims (``xadd_shape``)
    - motet.core.audit.events / motet.core.event_handlers.keys: the two stream caps an operator sets

Usage:
    engine = RuleEngine(script_allowlist={"<sha1>"})
    decision = engine.decide(identity, args, spec)
    decision.allowed, decision.reason

Notes:
    - A refusal names the rule or key that caused it; ``log`` mode records
      these and the recorded set becomes the allowlist and harness cases.
    - ``Identity.source`` is ``lease`` (a verified seat), ``claim`` (a
      worker id with no lease, accepted only in ``log`` mode), ``fleet`` or
      ``fleet_nowake`` (a fleet login that may not wake a sleeping Valkey).
    - A seat's own stream, Taskiq bookkeeping and roster rows are under its
      tenant (``{T}:worker.{S}``, ``{T}:worker:registration:{S}``, ...); a
      blank-pool seat's are unprefixed. A seat may XADD to another worker's
      stream, and run the command reclaim script on it, only for a worker of
      its own tenant (``{T}:worker.*``) or the platform role (``worker.platform``,
      ``worker.platform:wake``): ``may_dispatch_to``. The script deletes only
      the undelivered entry holding the seat's waiter id.
    - A stream a seat may only append to (a row limited to ``xadd``, another
      worker's stream, the platform role's lanes) takes an XADD that only
      appends (``RuleEngine._append_refusal``): the entry id is ``*``,
      ``MINID`` is refused, and ``MAXLEN`` is no shorter than the row's
      ``cap``, which is what the stream's own writer passes (a worker's
      stream has none, so any trim there is refused). XADD can otherwise
      empty the stream, or refuse every later append with an id at the
      maximum.
    - A seat reads its tenant's bundle registry (``{T}:bundle_registry:*``)
      and writes one row of it, its own report (``loaded:{S}``); a bundle
      seat reads only its own bundle's rows there and the generation.
    - The table is matched as one regex per identity (``RuleEngine._matcher``:
      each applicable row's pattern expanded and translated, the rows as
      alternatives in table order), compiled on the identity's first key and
      kept, so a key costs one regex match however long the table is.
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Pattern, Sequence, Tuple, Union

from motet.core.constants import DEFAULT_FUNCTION_DISCOVERY_INDEX
from motet.core.distributed.command_reclaim import RECLAIM_UNDELIVERED_SCRIPT
from motet.core.distributed.dispatch_stamp import STAMP_FIELD, carries_stamp, xadd_shape

from .commands import WRITE, CommandSpec
from motet.core.utils.redis_decode import redis_text

DENY = "deny"
# A platform process logged in for one tenant's Valkey (``auth.FLEET_PREFIX``).
FLEET_ROLE = "fleet"
# A fleet login that may not wake a sleeping tenant Valkey (``fleet-nowake:<T>``: the platform's sweeps).
FLEET_NOWAKE_SOURCE = "fleet_nowake"
READ_ONLY = "read"
READ_WRITE = "rw"


# An MCP server seat that serves its own stream link (``motet.core.mcp.stream_link``).
MCP_SERVER_ROLE = "mcp_server"


@dataclass(frozen=True)
class Identity:
    """Who a connection is, as the gateway established it."""

    seat_id: str
    tenant_id: str
    role: str = "worker"  # worker | bundle | mcp_server | fleet
    source: str = "lease"  # lease | claim | fleet | fleet_nowake
    # The bundle a bundle seat serves (``{B}`` in the rules); "" for other roles.
    bundle_id: str = ""
    # That bundle's namespace (``{N}``): its motet.state keys; "" for other roles.
    namespace: str = ""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    # The reason with ids and the tenant abstracted: what refusals are grouped by.
    label: str = ""


ALLOW = Decision(True)


@dataclass(frozen=True)
class KeyRule:
    """One row: keys matching ``pattern`` get ``access``; ``commands`` narrows it to those commands."""

    pattern: str
    access: str  # DENY | READ_ONLY | READ_WRITE
    commands: Tuple[str, ...] = ()
    roles: Tuple[str, ...] = ("worker", "bundle")
    note: str = ""
    # For a row limited to ``xadd``: the length the stream's own writer trims it to with each XADD (a number, or
    # the writer's function where an operator sets it). A seat's XADD may pass MAXLEN no shorter (``append_cap``).
    cap: Union[int, Callable[[], int], None] = None

    def applies_to(self, ident: "Identity") -> bool:
        return ident.role in self.roles


def _audit_cap() -> int:
    from motet.core.audit.events import stream_maxlen

    return stream_maxlen()


def _event_stream_cap() -> int:
    from motet.core.event_handlers.keys import stream_maxlen

    return stream_maxlen()


def append_cap(rule: KeyRule) -> Optional[int]:
    """The shortest length an XADD may trim ``rule``'s stream to (None: the row names no cap, so no trim passes)."""
    return rule.cap() if callable(rule.cap) else rule.cap


# Top to bottom; the first matching row decides a key. The ``cap`` of an append-only row repeats its
# writer's own (audit.events, activity.record, oversight.approvals / checks, cost_tracking_service,
# records.change_log, event_handlers.keys): the gateway's unit suite holds each pair together.
WORKER_RULES: Tuple[KeyRule, ...] = (
    # The tenant's copy of what the platform publishes to every tenant (its
    # workflows, the preview relay's announcement): readable, never writable.
    KeyRule("{T}:platform_catalog:*", READ_ONLY, note="the tenant's copy of platform data; the platform writes it"),
    # Tenant data the platform alone reads or writes.
    KeyRule("{T}:vault:*", DENY, note="the vault's row copies (ciphertext); seats resolve through the API"),
    KeyRule("{T}:artifacts:*", DENY, note="the platform's queue of the tenant's artifacts to reindex"),
    KeyRule("{T}:user_grants:*", DENY, note="the grant revocation store; the platform alone reads it"),
    KeyRule("{T}:device_registry:*", DENY, note="the device registry: device records and hashed tokens"),
    KeyRule("{T}:devices:keys:*", READ_ONLY,
            note="devices' public keys: the broker seat reads them; only the platform registers or revokes"),
    KeyRule("{T}:devices:rules:*", READ_ONLY,
            note="each person's command rules for their device: seats hold commands to them; only the platform writes"),
    KeyRule("{T}:seats:*", DENY, note="seat-time metering: the seat registry appends, the platform ingests"),
    KeyRule("{T}:schedules:*", DENY, note="schedules are the platform's (a seat asks it); refused so none appear here"),
    KeyRule("{T}:tenant:*", READ_ONLY, note="the tenant's domain record: readable, never writable"),
    KeyRule("{T}:fd_blob*", READ_ONLY, note="the tenant's copy of the platform catalog blob: the platform writes it"),
    KeyRule("{T}:docs_index*", READ_ONLY,
            note="the tenant's copy of the platform's documentation index: the platform writes it"),
    KeyRule("{T}:budget:config:*", READ_ONLY, note="budget limits: readable, never writable"),
    KeyRule("{T}:policy:*", READ_ONLY, note="the organization's policies (memory): readable, never writable"),
    KeyRule("{T}:surfaces:*", READ_ONLY, note="the tenant's surfaces and agent surface overrides: readable, never writable"),
    # The tenant's bundle registry: what is installed, and at which version.
    # The platform writes it. A seat writes one row of it: what it loaded.
    # A bundle seat reads its own bundle's rows and the generation; never
    # another bundle's.
    KeyRule("{T}:bundle_names", READ_ONLY, note="which installed bundle serves each name: the platform writes it"),
    KeyRule("{T}:bundle_registry:loaded:{S}", READ_WRITE, note="the seat's own report: what it loaded"),
    KeyRule("{T}:bundle_registry:gen", READ_ONLY, roles=("bundle",), note="the generation every worker converges on"),
    KeyRule("{T}:bundle_registry:pkg:{B}:*", READ_ONLY, roles=("bundle",)),
    KeyRule("{T}:bundle_registry:install:{B}", READ_ONLY, roles=("bundle",)),
    KeyRule("{T}:bundle_registry:versions:{B}", READ_ONLY, roles=("bundle",)),
    KeyRule("{T}:bundle_registry:*", DENY, roles=("bundle",), note="another bundle's rows in the tenant's registry"),
    KeyRule("{T}:bundle_registry:*", READ_ONLY, note="the tenant's bundle registry: readable, never writable"),
    # A namespace's key-value state (motet.state): a bundle seat reaches its own namespace's only.
    KeyRule("{T}:bundle_state:{N}:*", READ_WRITE, roles=("bundle",), note="the bundle's namespace's state"),
    KeyRule("{T}:bundle_state:*", DENY, roles=("bundle",), note="another namespace's state"),
    KeyRule("{T}:audit:events", READ_WRITE, commands=("xadd",), cap=_audit_cap, note="audit events: append only"),
    KeyRule("{T}:activity:entries", READ_WRITE, commands=("xadd",), cap=50_000,
            note="the activity record's entries and tombstones (content sealed): append only"),
    KeyRule("{T}:approvals:requests", READ_WRITE, commands=("xadd",), cap=10_000,
            note="approval requests of suspended turns (arguments sealed): append only; the platform ingests them"),
    KeyRule("{T}:checks:outcomes", READ_WRITE, commands=("xadd",), cap=50_000,
            note="machine check outcomes (metadata only): append only; the platform ingests them"),
    KeyRule("{T}:approvals:*", READ_ONLY, note="what approvers approved for a resumed task: never writable by a seat"),
    KeyRule("{T}:cost:model_usage:{T}", READ_WRITE, commands=("xadd",), cap=100_000, note="cost events: append only"),
    KeyRule("{T}:cost:*", DENY, note="the cost record is the platform's"),
    KeyRule("{T}:changes:{T}", READ_WRITE, commands=("xadd",), cap=1_000_000,
            note="the change log of live data: append only"),
    KeyRule("{T}:changes:*", DENY, note="another tenant's change stream"),
    KeyRule("{T}:kv:*", DENY, note="the change log's rebuild marker is the platform's"),
    KeyRule("{T}:tenant_valkey:*", DENY, note="the sleep count the platform fences a wake with"),
    KeyRule("{T}:events:stream", READ_WRITE, commands=("xadd",), cap=_event_stream_cap,
            note="the durable event stream event handlers are matched from: append only"),
    KeyRule("{T}:handlers:*", DENY, note="event handler delivery state is the platform's"),
    KeyRule("{T}:webhooks:*", DENY, note="webhook sources and their counters are the API's"),
    KeyRule("{T}:mcp:installed", READ_ONLY, note="the tenant's installed MCP servers: written by the platform"),
    KeyRule("{T}:mcp:disabled", READ_ONLY, note="the MCP servers the tenant's admin turned off: written by the platform"),
    # A person's lockbox: what they allowed to use each entry, and the marker of an entry's last check.
    # Consent is the person's to give through the API; a seat that could write it could forge it.
    # A schedule's runs refused an account: the fire's worker records one (HSET) and nothing else; the API reads
    # them for the schedule's row. A bundle seat, which runs a bundle's code, could plant a prompt there.
    KeyRule("{T}:refused_runs", DENY, roles=("bundle",), note="a schedule's refused runs: not a bundle's to write"),
    KeyRule("{T}:refused_runs", READ_WRITE, commands=("hset",), roles=("worker",),
            note="a schedule's refused runs: the fire's worker records one, and nothing else"),
    # The organization's lockbox keeps its shares (which service principals an entry is used as) and the calls no
    # share allowed under the same family: an admin's consent is given through the API, never by a seat.
    KeyRule("{T}:lockbox:*", DENY, roles=("bundle",),
            note="lockbox use records, shares and refused calls: not a bundle's to read"),
    KeyRule("{T}:lockbox:*", READ_ONLY,
            note="lockbox use records, the organization's shares and refused calls, and check markers: only the API "
                 "writes them"),
    KeyRule("{T}:previews:*", DENY, roles=("bundle",),
            note="workspace previews and their one-time tickets: the worker's preview tool, the API and the relay"),
    KeyRule("{T}:workspace:usage", DENY, roles=("bundle",),
            note="kept workspaces' disk use, which the tenant's disk cap counts: the owning worker writes it"),
    KeyRule("{T}:workspace:own", DENY, roles=("bundle",),
            note="the people's own workspace records: the API writes them, a worker reads one at a call"),
    KeyRule("{T}:workspace:attached", DENY, roles=("bundle",),
            note="which own workspace each conversation works in: written only for the person"),
    KeyRule("{T}:workspace:keep_awake", DENY, roles=("bundle",),
            note="the workspaces people keep running: the API writes them, the platform ends them"),
    KeyRule("{T}:workspace:holds", DENY, roles=("bundle",),
            note="the hold each kept workspace's proxy took, which the platform renews: the worker that sent it "
                 "writes it"),
    # Which turn runs in a conversation and the messages waiting for it: agent turns run on the tenant's workers,
    # and a bundle's code that could write here would speak as the person.
    *(KeyRule(f"{{T}}:conversation:*:{name}", DENY, roles=("bundle",),
              note="a conversation's running turn, its inbox and its queue: not a bundle's to read or write")
      for name in ("active_turn", "inbox", "waiting", "queue", "queue_held", "message_turns", "suspended_turns",
                   "unanswered", "taken:*", "work:*")),
    KeyRule("{T}:conversation:waiting_index", DENY, roles=("bundle",), note="conversations with waiting turns"),
    # Tool-schema discovery streams of services a worker runs itself (named by its own seat id).
    KeyRule("{T}:discovery:mcp:{S}:*", READ_WRITE, roles=("worker",)),
    KeyRule("{T}:discovery:*", DENY, note="another seat's discovery streams; a bundle seat runs none"),
    # The seat's own command stream, its Taskiq bookkeeping and its roster rows,
    # under its tenant; another seat's are refused (its stream takes only the
    # dispatch check's XADD and reclaim).
    KeyRule("{T}:worker.{S}", READ_WRITE),
    KeyRule("{T}:autoclaim:motet:worker.{S}", READ_WRITE),
    KeyRule("{T}:worker:registration:{S}", READ_WRITE),
    KeyRule("{T}:worker:tools:{S}", READ_WRITE),
    KeyRule("{T}:worker:utilization:{S}", READ_WRITE),
    KeyRule("{T}:worker:metrics:{S}:*", READ_WRITE),
    KeyRule("{T}:worker.*", DENY, note="another worker's command stream: XADD and reclaim through the dispatch check"),
    KeyRule("{T}:autoclaim:*", DENY, note="another worker's stream bookkeeping"),
    KeyRule("{T}:worker:*", DENY, note="another seat's roster rows; the tenant's sets take only the seat's own id"),
    KeyRule("{T}:roster", READ_ONLY, note="the tenant's workers, published by the platform"),
    KeyRule("{T}:roster:*", READ_ONLY, note="the version a router checks before re-reading the roster"),
    KeyRule("{T}:*", READ_WRITE, note="the tenant's working set"),
    # A seat's own stream and rows while it is a blank-pool process (unprefixed, the platform's): a seat
    # started from the blank golden writes them until its claim moves them under its tenant, and its
    # lease names the tenant from the start, so these hold for any seat, keyed by its own id.
    KeyRule("worker.{S}", READ_WRITE),
    KeyRule("autoclaim:motet:worker.{S}", READ_WRITE),
    KeyRule("worker:registration:{S}", READ_WRITE),
    KeyRule("worker:tools:{S}", READ_WRITE),
    KeyRule("worker:utilization:{S}", READ_WRITE),
    KeyRule("worker:metrics:{S}:*", READ_WRITE),
    KeyRule("lock:platform:*", DENY, note="the platform's locks and leases"),
    # Platform data a seat reads.
    KeyRule("motet:roster:_platform", READ_ONLY,
            note="a blank-pool process's view; a claimed seat reads {T}:roster:platform"),
    KeyRule("motet:roster:ver:_platform", READ_ONLY),
)

# An MCP server seat's whole world: the streams of its own link, keyed on its seat id. No row above
# names its role, so every other key matches no rule and is refused.
MCP_SERVER_RULES: Tuple[KeyRule, ...] = (
    KeyRule("{T}:mcp:{S}:*", READ_WRITE, roles=(MCP_SERVER_ROLE,), note="the seat's own stream link"),
    # A discovery instance's streams (a version listed for its publish) sit under their own segment.
    KeyRule("{T}:discovery:mcp:{S}:*", READ_WRITE, roles=(MCP_SERVER_ROLE,),
            note="the seat's own stream link, for a discovery instance"),
)
# What it may send: stream reads and writes and their bookkeeping. No pub/sub, scan, script or search.
MCP_SERVER_COMMANDS = frozenset({
    "xadd", "xread", "xreadgroup", "xack", "xdel", "xlen", "xrange", "xrevrange", "xtrim", "xpending",
    "xclaim", "xautoclaim", "xinfo", "xgroup", "expire", "pexpire", "persist", "ttl", "pttl", "exists", "type",
})
MCP_SERVER_FREE = frozenset({"ping", "echo", "time", "quit", "reset", "command", "command|docs", "command|info",
                             "command|count"})

# Sets a seat may change only for itself (SADD/SREM/SISMEMBER of its own id):
# a tenant's seat its tenant's, a blank-pool seat the unprefixed ones.
OWN_MEMBER_SETS = ("{T}:worker:ready", "{T}:worker:registered", "{T}:worker:metrics:index")
BLANK_MEMBER_SETS = ("worker:ready", "worker:registered", "worker:metrics:index")
RECLAIM_COMMAND = "reclaim"
RECLAIM_UNDELIVERED_SHA = hashlib.sha1(RECLAIM_UNDELIVERED_SCRIPT.encode()).hexdigest()
SERVER_REFUSED = {
    "flushall", "flushdb", "config", "debug", "monitor", "shutdown", "save", "bgsave", "bgrewriteaof",
    "replicaof", "slaveof", "cluster", "failover", "module", "acl", "sync", "psync", "migrate", "restore",
    "swapdb", "move", "lastsave", "latency", "slowlog", "memory", "object|freq", "function", "script|flush",
    "script|kill", "keys",
}
FREE_COMMANDS = {"ping", "echo", "time", "quit", "reset", "info", "command", "command|docs", "command|info",
                 "command|count", "unwatch", "discard", "multi", "exec", "readonly", "readwrite", "wait",
                 "script|load", "script|exists", "lolwut"}
# What a fleet connection may not send: the server's own controls, and what would
# take the gateway's connection over (replication, MONITOR) or off its database.
FLEET_REFUSED = {
    "shutdown", "debug", "monitor", "replicaof", "slaveof", "sync", "psync", "module", "acl", "cluster",
    "failover", "swapdb", "move", "config|set", "config|rewrite", "config|resetstat",
}
SEARCH_INDEX_PATTERNS = (DEFAULT_FUNCTION_DISCOVERY_INDEX + "_{T}", "artifact_chunks:{T}", "imf_memory_vectors_idx:{T}")
SEARCH_READ = {"ft.search", "ft.aggregate", "ft.info", "ft.explain", "ft.profile"}


# Identities whose compiled table a RuleEngine keeps; past it the cache starts over (a host serves far fewer seats).
MAX_CACHED_MATCHERS = 4096


def _expand(pattern: str, ident: Identity) -> Optional[str]:
    if "{B}" in pattern and not ident.bundle_id:
        return None
    if "{N}" in pattern and not ident.namespace:
        return None
    return (pattern.replace("{T}", ident.tenant_id).replace("{S}", ident.seat_id)
            .replace("{B}", ident.bundle_id).replace("{N}", ident.namespace))


def _match(pattern: str, key: str) -> bool:
    if pattern.endswith("*") and "*" not in pattern[:-1]:
        return key.startswith(pattern[:-1])
    return key == pattern if "*" not in pattern else fnmatch.fnmatchcase(key, pattern)


_ID_SEGMENT = re.compile(
    r"^\{?(?:[0-9a-f]{8,}|[0-9a-f-]{32,36}|\d+"
    r"|(?:core|media|bundle|mcp|broker|workspace|platform)_[0-9a-z_-]+|sa[h]?_.+)\}?$",
    re.I,
)


def key_shape(key: str, ident: Identity) -> str:
    """``key`` with the tenant, the seat and id-like segments abstracted, for grouping refusals."""
    parts = []
    for segment in key.split(":"):
        if ident.tenant_id and segment == ident.tenant_id:
            parts.append("{T}")
        elif ident.seat_id and segment == ident.seat_id:
            parts.append("{S}")
        elif _ID_SEGMENT.match(segment):
            parts.append("*")
        else:
            parts.append(segment)
    shape = ":".join(parts)
    if ident.seat_id:
        shape = shape.replace(ident.seat_id, "{S}")
    return shape


def refuse(reason: str, label: str = "") -> Decision:
    return Decision(False, reason, label or reason)


@dataclass
class RuleEngine:
    """The rule table plus the non-key checks, for one gateway process."""

    rules: Tuple[KeyRule, ...] = WORKER_RULES
    script_allowlist: frozenset = frozenset()
    # Whether ``worker_id`` is a worker of ``tenant_id`` (or the platform's): who a seat may dispatch to.
    may_dispatch_to: Callable[[str, str], bool] = field(default=lambda tenant, worker: True)

    # Each identity's table as one anchored regex, built on first use: (the rules, regex, its rows in order).
    _matchers: Dict[Tuple[str, ...], Tuple[Tuple[KeyRule, ...], Pattern[str], Tuple[KeyRule, ...]]] = field(
        default_factory=dict, init=False, repr=False, compare=False)

    def _matcher(self, ident: Identity) -> Tuple[Pattern[str], Tuple[KeyRule, ...]]:
        """``ident``'s rows that apply, expanded, as one regex whose alternatives keep the table's order."""
        cache_key = (ident.role, ident.tenant_id, ident.seat_id, ident.bundle_id, ident.namespace)
        cached = self._matchers.get(cache_key)
        if cached is not None and cached[0] is self.rules:
            return cached[1], cached[2]
        rows: List[KeyRule] = []
        parts: List[str] = []
        for rule in self.rules:
            pattern = _expand(rule.pattern, ident) if rule.applies_to(ident) else None
            if pattern is not None:
                parts.append(f"(?P<r{len(rows)}>{fnmatch.translate(pattern)})")
                rows.append(rule)
        # Alternatives are tried left to right, so the first row that matches the whole key decides it.
        regex = re.compile("|".join(parts) or r"(?!)")
        if len(self._matchers) >= MAX_CACHED_MATCHERS:
            self._matchers.clear()
        self._matchers[cache_key] = (self.rules, regex, tuple(rows))
        return regex, tuple(rows)

    def matching_rule(self, ident: Identity, key: str) -> Optional[KeyRule]:
        """The first row that decides ``key`` for ``ident`` (None: no row matches)."""
        regex, rows = self._matcher(ident)
        found = regex.match(key)
        return rows[int(found.lastgroup[1:])] if found is not None and found.lastgroup else None

    def _dispatch(self, ident: Identity, key: str) -> Optional[Decision]:
        """XADD or reclaim on another worker's stream: its tenant's workers' and the platform role's only.

        None when ``key`` is not another worker's stream (the seat's own is a table row).
        """
        from motet.core.distributed.tenant_keys import parse_worker_stream
        from motet.core.workers.platform_lanes import dispatch_target

        parsed = parse_worker_stream(key)
        if parsed is None or parsed[1] == ident.seat_id:
            return None
        scope, suffix = parsed
        # The platform worker's wake lane (``worker.{id}:wake``) is the platform worker's stream.
        target = dispatch_target(suffix)
        from motet.core.workers.worker_utils import PLATFORM_TARGET

        # Under the seat's tenant, a worker of that tenant; unprefixed, only the platform role.
        reachable = scope == ident.tenant_id if scope else target == PLATFORM_TARGET
        if reachable and self.may_dispatch_to(ident.tenant_id, target):
            return ALLOW
        return refuse(f"stream {key!r} belongs to a worker outside tenant {ident.tenant_id!r}",
                      "dispatch to a worker outside the tenant")

    def _append_refusal(self, ident: Identity, args: Sequence[bytes]) -> Optional[Decision]:
        """Why an XADD to a stream the seat may only append to does more than append, or None.

        Such a stream is a row limited to ``xadd`` or another worker's
        stream (the dispatch check's). XADD's own options can empty it
        (``MAXLEN``, ``MINID``) and an entry id at the maximum refuses
        every later append, so the id must be ``*`` and a trim may only be
        ``MAXLEN`` no shorter than the row's cap. Any other key (the seat's
        own stream, its tenant's working set) is not decided here.
        """
        if len(args) < 2:
            return None
        key = redis_text(args[1])
        cap: Optional[int] = None
        if self._dispatch(ident, key) is None:
            rule = self.matching_rule(ident, key)
            if rule is None or rule.access == DENY or "xadd" not in rule.commands:
                return None
            cap = append_cap(rule)
        shape = xadd_shape(args)
        where = f"stream {key!r} is append-only"
        label = f"{key_shape(key, ident)} is append-only"
        if shape is None:
            return refuse(f"{where}: this XADD names no entry id", f"{label}: no entry id")
        if shape.entry_id != b"*":
            return refuse(f"{where}: the entry id must be '*', not {redis_text(shape.entry_id)!r}",
                          f"{label}: an entry id of the sender's")
        for strategy, threshold in shape.trims:
            if strategy != b"MAXLEN":
                return refuse(f"{where}: XADD may not trim it with {redis_text(strategy)}", f"{label}: MINID")
            try:
                length = int(threshold)
            except ValueError:
                length = -1
            if cap is None or length < cap:
                kept = f"shorter than its cap of {cap}" if cap is not None else "at all (its writer passes no cap)"
                return refuse(f"{where}: XADD may not trim it {kept} (MAXLEN {redis_text(threshold)})",
                              f"{label}: MAXLEN under its cap")
        return None

    def key_decision(self, ident: Identity, key: str, access: str, command: str) -> Decision:
        if command in ("xadd", RECLAIM_COMMAND):
            dispatch = self._dispatch(ident, key)
            if dispatch is not None:
                return dispatch
        rule = self.matching_rule(ident, key)
        if rule is not None:
            if rule.access == DENY:
                return refuse(f"key {key!r} is refused ({rule.note or rule.pattern})", f"refused key {rule.pattern}")
            if rule.commands and command not in rule.commands:
                return refuse(f"key {key!r} allows only {', '.join(rule.commands)}",
                              f"{key_shape(key, ident)} allows only {', '.join(rule.commands)}")
            if access == WRITE and rule.access == READ_ONLY:
                return refuse(f"key {key!r} is read-only for seats", f"{key_shape(key, ident)} is read-only")
            return ALLOW
        return refuse(f"key {key!r} matches no rule", f"no rule for {key_shape(key, ident)}")

    def decide(self, ident: Identity, args: Sequence[bytes], spec: Optional[CommandSpec]) -> Decision:
        if spec is None:
            words = " ".join(redis_text(a) for a in args[:2]).upper() if len(args) > 1 and len(args[1]) < 32 else redis_text(args[0]).upper()
            return refuse(f"unknown command {words!r}")
        name = spec.name
        base = name.split("|", 1)[0]
        if ident.role == FLEET_ROLE:
            if name in FLEET_REFUSED or base in FLEET_REFUSED:
                return refuse(f"command {name!r} is not available through the gateway")
            return ALLOW
        if ident.role == MCP_SERVER_ROLE:
            return self._stream_link_seat(ident, args, spec)
        if name not in FREE_COMMANDS and (
            name in SERVER_REFUSED or base in SERVER_REFUSED or "dangerous" in spec.acl_categories
        ):
            return refuse(f"command {name!r} is not available to seats")
        if base.startswith("ft."):
            return self._search(ident, name, args)
        if base in ("subscribe", "ssubscribe", "publish", "spublish"):
            return self._channels(ident, base, args[1:] if base.endswith("subscribe") else args[1:2])
        if base == "psubscribe":
            return self._patterns(ident, args[1:])
        if base in ("unsubscribe", "punsubscribe", "sunsubscribe"):
            return ALLOW
        if base in ("scan",):
            return self._scan(ident, args)
        if base == "xadd":
            if carries_stamp(args):
                return refuse(f"XADD may not set {STAMP_FIELD.decode()!r}: the gateway writes it")
            more_than_append = self._append_refusal(ident, args)
            if more_than_append is not None:
                return more_than_append
        if base in ("eval", "evalsha", "eval_ro", "evalsha_ro", "fcall", "fcall_ro"):
            decision = self._script(base, args)
            if not decision.allowed:
                return decision
            if self._script_sha(base, args) == RECLAIM_UNDELIVERED_SHA:
                # Pulling back an undelivered command a seat sent: a worker
                # stream it may dispatch to, and the entry holding its waiter id.
                base = RECLAIM_COMMAND
        member_sets = (*OWN_MEMBER_SETS, *BLANK_MEMBER_SETS) if ident.tenant_id else BLANK_MEMBER_SETS
        if base in ("sadd", "srem", "smove", "sismember") and len(args) >= 2 and redis_text(args[1]) in {
            _expand(s, ident) for s in member_sets
        }:
            members = [redis_text(m) for m in args[2:]]
            # A member is the seat's id or ``{seat}:{name}`` (the metrics index).
            others = [m for m in members if m != ident.seat_id and not m.startswith(f"{ident.seat_id}:")]
            if others:
                return refuse(f"{redis_text(args[1])!r}: a seat may add or remove only itself, not {others[0]!r}",
                              f"{redis_text(args[1])!r}: a seat may add or remove only itself")
            return ALLOW
        keys = spec.keys(args)
        if keys is None:
            return refuse(f"cannot determine the keys of {name!r}")
        if not keys:
            return ALLOW if (name in FREE_COMMANDS or "dangerous" not in spec.acl_categories) else Decision(
                False, f"command {name!r} is not available to seats")
        for key, access in keys:
            decision = self.key_decision(ident, redis_text(key), access, base)
            if not decision.allowed:
                return decision
        return ALLOW

    def _stream_link_seat(self, ident: Identity, args: Sequence[bytes], spec: CommandSpec) -> Decision:
        """An MCP server seat: stream commands on its own link's keys, and nothing else."""
        name = spec.name
        base = name.split("|", 1)[0]
        if name in MCP_SERVER_FREE:
            return ALLOW
        if base not in MCP_SERVER_COMMANDS:
            return refuse(f"command {name!r} is not available to an MCP server seat")
        if not ident.tenant_id:
            return refuse("an MCP server seat with no tenant reaches no key")
        if base == "xadd" and carries_stamp(args):
            return refuse(f"XADD may not set {STAMP_FIELD.decode()!r}: the gateway writes it")
        keys = spec.keys(args)
        if not keys:
            return refuse(f"cannot determine the keys of {name!r}")
        for key, _access in keys:
            text = redis_text(key)
            # Its own rows only: never the dispatch check that lets a worker reach another worker's stream.
            if not any(_match(expanded, text) for rule in MCP_SERVER_RULES
                       for expanded in (_expand(rule.pattern, ident),) if expanded is not None):
                return refuse(f"key {text!r} is outside the seat's stream link",
                              f"no rule for {key_shape(text, ident)}")
        return ALLOW

    # --- non-key checks ---

    def _channels(self, ident: Identity, command: str, channels: Iterable[bytes]) -> Decision:
        own = f"{ident.tenant_id}:events:channel"
        # The tenant's MCP signal channel: a worker subscribes; only the platform publishes there.
        signals = f"{ident.tenant_id}:mcp:signals" if ident.tenant_id and ident.role == "worker" else None
        for raw in channels:
            channel = redis_text(raw)
            if channel == own or (channel == signals and command.endswith("subscribe")):
                continue
            if channel == "motet:events:channel" and command.endswith("subscribe"):
                continue
            return refuse(f"channel {channel!r} is outside tenant {ident.tenant_id!r}")
        return ALLOW

    def _patterns(self, ident: Identity, patterns: Iterable[bytes]) -> Decision:
        prefix = f"{ident.tenant_id}:"
        for raw in patterns:
            pattern = redis_text(raw)
            if not pattern.startswith(prefix) or any(c in pattern[:len(prefix)] for c in "*?["):
                return refuse(f"pattern {pattern!r} is outside tenant {ident.tenant_id!r}")
        return ALLOW

    def _scan(self, ident: Identity, args: Sequence[bytes]) -> Decision:
        upper = [a.upper() for a in args]
        if b"MATCH" not in upper:
            return refuse("SCAN without MATCH walks every tenant's keys")
        pattern = redis_text(args[upper.index(b"MATCH") + 1]) if upper.index(b"MATCH") + 1 < len(args) else ""
        literal = pattern.split("*", 1)[0].split("?", 1)[0].split("[", 1)[0]
        # The rows in table order, as the first-match rule reads them: the first row covering the
        # pattern's literal prefix decides it, and a narrower refused row inside the pattern refuses
        # it unless an earlier allowed row already covers that row's keys.
        rows = [(rule, expanded) for rule in self.rules if rule.applies_to(ident)
                for expanded in (_expand(rule.pattern, ident),) if expanded is not None]

        def _base(expanded: str) -> str:
            return expanded[:-1] if expanded.endswith("*") else expanded

        first = next((i for i, (_r, e) in enumerate(rows) if e.endswith("*") and literal.startswith(_base(e))), None)
        if first is None or rows[first][0].access == DENY:
            return refuse(f"SCAN MATCH {pattern!r} is outside the seat's keys")
        for j, (rule, expanded) in enumerate(rows):
            narrower = _base(expanded)
            if rule.access != DENY or not narrower.startswith(literal):
                continue
            shadowed = any(r.access != DENY and e.endswith("*") and narrower.startswith(_base(e))
                           for r, e in rows[:j])
            if not shadowed:
                return refuse(f"SCAN MATCH {pattern!r} reaches refused keys ({rule.pattern})")
        return ALLOW

    def _search(self, ident: Identity, name: str, args: Sequence[bytes]) -> Decision:
        if name not in SEARCH_READ:
            if name == "ft._list":
                return refuse("FT._LIST names every tenant's indexes")
            return refuse(f"{name.upper()} is the platform's (indexes are created at provision)")
        index = redis_text(args[1]) if len(args) > 1 else ""
        allowed = {p.replace("{T}", ident.tenant_id) for p in SEARCH_INDEX_PATTERNS}
        if index in allowed:
            return ALLOW
        return refuse(f"search index {index!r} is not tenant {ident.tenant_id!r}'s")

    @staticmethod
    def _script_sha(base: str, args: Sequence[bytes]) -> str:
        if base.startswith("evalsha"):
            return redis_text(args[1]).lower() if len(args) > 1 else ""
        import hashlib

        return hashlib.sha1(args[1]).hexdigest() if len(args) > 1 else ""

    def _script(self, base: str, args: Sequence[bytes]) -> Decision:
        if base in ("fcall", "fcall_ro"):
            return refuse("functions are not available to seats")
        sha = self._script_sha(base, args)
        if sha in self.script_allowlist:
            return ALLOW
        return refuse(f"script {sha[:12]}… is not on the allowlist")


__all__ = ["ALLOW", "Decision", "Identity", "KeyRule", "MCP_SERVER_COMMANDS", "MCP_SERVER_ROLE", "MCP_SERVER_RULES", "RuleEngine",
           "WORKER_RULES", "append_cap"]
