"""
Motet - Valkey gateway: the key-family inventory

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Every key family the runtime uses, with what a seat of each role may do
    to it: for a key of its own tenant (or its own seat) and for
    the same key seen from a seat of another tenant. The gateway's rule
    table is what enforces access; this inventory is what it is checked
    against. The verification harness runs every family through the rule
    engine (unit test, with the recorded ``COMMAND`` table) and through a
    real gateway in ``enforce`` mode (Docker integration suite), and the
    coverage checks fail when a rule row, a registered key prefix
    (``tenant_keys``) or a live key shape has no family here.

    Every family is on one plane (``Family.plane``): a tenant's, whose
    keys start with the tenant, or the platform's; ``planes.plane_of``
    places a key with it.

    A family is a key pattern: ``{T}`` the tenant, ``{S}`` the seat (worker)
    id, ``{B}`` a bundle seat's bundle,
    ``{N}`` that bundle's namespace, ``*`` any id (a probe puts
    ``p1`` there; a live key matches it as a glob). Access is one
    of ``deny``, ``read`` (EXISTS allowed, DEL refused), ``rw`` (both),
    ``append`` (XADD only, with the server's entry id and no trim that
    shortens the stream) or ``counter`` (HINCRBY only).

Dependencies:
    - motet.core.valkey_gateway.rules: Identity, RuleEngine (the table under test)

Usage:
    from motet.core.valkey_gateway.inventory import FAMILIES, ROLES, probes, unclassified_shapes

    for family in FAMILIES:
        for role in ROLES:
            for probe in probes(family, role, tenant="t1", seat="s1", foreign=False):
                ...
    python -m motet.core.valkey_gateway.inventory redis://host:6379/1   # shapes of a live keyspace with no family

Notes:
    - ``owner`` decides what another tenant's seat gets: ``tenant`` and
      ``seat`` families are refused to it (unless ``foreign`` says
      otherwise), ``shared`` families give it the same access as the owner.
    - A ``seat`` family is also refused to another seat of the same tenant.
    - Dispatch to other workers' streams and the own-member fleet sets are
      checked by the gateway's own tests, not here.
"""

from __future__ import annotations

import fnmatch
import re
import sys
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

DENY = "deny"
READ = "read"
RW = "rw"
APPEND = "append"
COUNTER = "counter"
#: Set one hash field and nothing else: no read, no delete.
RECORD = "record"
ROLES: Tuple[str, ...] = ("worker", "bundle")
# The bundle a probe's bundle seat serves (``{B}``), and its namespace (``{N}``).
PROBE_BUNDLE = "b1"
PROBE_NAMESPACE = "n1"


def _all(access: str) -> Dict[str, str]:
    return {role: access for role in ROLES}


@dataclass(frozen=True)
class Family:
    """One key family: a sample key and what each role may do to it."""

    key: str
    owner: str  # tenant | seat | shared
    own: Mapping[str, str]
    foreign: Optional[Mapping[str, str]] = None
    prefix: str = ""  # the tenant_keys prefix it stands for, when it has one
    note: str = ""

    @property
    def plane(self) -> str:
        """``tenant`` when the key starts with its tenant (``{T}:``), else ``platform``."""
        return "tenant" if self.key.startswith("{T}:") else "platform"

    def access_for(self, role: str, *, foreign: bool) -> str:
        if not foreign:
            return self.own.get(role, DENY)
        if self.foreign is not None:
            return self.foreign.get(role, DENY)
        return self.own.get(role, DENY) if self.owner == "shared" else DENY


def _tenant(logical: str, access: str = RW, *, prefix: str = "", note: str = "", **own: str) -> Family:
    return Family(f"{{T}}:{logical}", "tenant", {**_all(access), **own}, prefix=prefix, note=note)


FAMILIES: Tuple[Family, ...] = (
    # --- Tenant data a seat never touches ---
    _tenant("vault:*", DENY, prefix="vault:", note="vault rows under the tenant KEK"),
    _tenant("artifacts:reindex", DENY, prefix="artifacts:",
            note="the platform's queue of the tenant's artifacts to reindex after a lost Valkey"),
    _tenant("user_grants:*", DENY, prefix="user_grants:", note="disabled principals and revoked user grants"),
    _tenant("device_registry:*", DENY, prefix="device_registry:", note="the device registry: device records and hashed tokens"),
    _tenant("seats:*", DENY, prefix="seats:", note="seat run entries: the seat registry appends, the platform ingests them"),
    _tenant("schedules:*", DENY, note="schedules: the platform holds them; a seat asks it"),
    _tenant("previews:*", RW, prefix="previews:", bundle=DENY,
            note="workspace previews and their tickets: a worker's preview tool writes them"),
    # --- Tenant data a seat reads ---
    _tenant("tenant:domain", READ, prefix="tenant:domain", note="the platform's projection of the domain record"),
    _tenant("tenant:catalog_*", READ, prefix="tenant:catalog_",
            note="the projection's revision and the materialized discovery-catalog version"),
    _tenant("budget:config:*", READ, note="limits are the platform's"),
    _tenant("devices:keys:*", READ, prefix="devices:keys:",
            note="devices' public keys: the platform registers and revokes, the broker seat reads"),
    _tenant("devices:rules:*", READ, prefix="devices:rules:",
            note="each person's command rules for a device: the platform writes them, turns and the broker read them"),
    _tenant("devices:*", RW, prefix="devices:",
            note="which devices are connected (the relay), what each offers (the broker) and the device each "
                 "conversation used last (the broker); a turn reads them"),
    _tenant("policy:memory*", READ, prefix="policy:",
            note="the organization's memory policy and its revision: the platform projects them"),
    _tenant("policy:tools*", READ, note="the organization's tool policy and its revision: the platform projects them"),
    _tenant("policy:oversight*", READ,
            note="where the organization keeps the action record, and its admin data access: the platform projects it"),
    _tenant("surfaces:*", READ, prefix="surfaces:",
            note="the tenant's surfaces, agent surface overrides and their revision: the platform projects them"),
    _tenant("bundle_names", READ, note="which installed bundle serves each name: the platform writes it"),
    _tenant("mcp:installed", READ, note="the tenant's installed MCP servers: the platform writes it"),
    _tenant("mcp:disabled", READ, note="the MCP servers the tenant's admin turned off: the platform writes it"),
    _tenant("bundle_registry:loaded:{S}", RW, note="the seat's own report: what it loaded"),
    _tenant("bundle_registry:loaded:other", READ, bundle=DENY, note="another seat's report"),
    _tenant("bundle_registry:gen", READ, note="the generation every worker converges on"),
    _tenant("bundle_registry:installs", READ, prefix="bundle_registry:", bundle=DENY,
            note="the tenant's bundle registry: the platform writes it"),
    _tenant("bundle_registry:install:other", READ, bundle=DENY, note="another bundle's install, for a bundle seat"),
    _tenant("bundle_registry:install:{B}", READ, note="a bundle seat reads its own bundle's install"),
    _tenant("bundle_registry:pkg:{B}:v1", READ, note="and its own bundle's package versions"),
    _tenant("bundle_registry:versions:{B}", READ),
    _tenant("bundle_registry:*", READ, bundle=DENY,
            note="the rest of the tenant's registry (packages, history, images, claims, the projection's revision)"),
    # --- Append only ---
    _tenant("audit:events", APPEND, prefix="audit:"),
    _tenant("activity:entries", APPEND, prefix="activity:",
            note="the activity record: entries (content sealed) and tombstones; the platform ingests them"),
    _tenant("approvals:requests", APPEND, prefix="approvals:",
            note="approval requests (arguments sealed); the platform ingests them"),
    _tenant("checks:outcomes", APPEND, prefix="checks:",
            note="machine check outcomes (metadata only); the platform ingests them"),
    _tenant("approvals:decided:*", READ, note="what approvers approved for a resumed task: the API writes it"),
    _tenant("tenant:diagnostics", READ, prefix="tenant:diagnostics",
            note="where a case's diagnostics part records more: the platform projects it"),
    # --- The tenant's working set ---
    _tenant("mem:*", prefix="mem:"),
    _tenant("tidx:*", prefix="tidx:", note="the sealed term index of memories, exchanges and artifact chunks"),
    _tenant("memvec:*", prefix="memvec:"),
    _tenant("memory:summary_due", prefix="memory:", note="conversations waiting for their summary"),
    _tenant("memory:extraction_health", note="extraction model failures in a row, the last code and times"),
    _tenant("openai_compat:*", prefix="openai_compat:"),
    _tenant("model_profiles:*", prefix="model_profiles:"),
    _tenant("fd:*", prefix="fd:"),
    _tenant("fd_blob", READ, prefix="fd_blob", note="the tenant's copy of the platform catalog blob"),
    _tenant("fd_blob:version", READ, note="the version of that copy, written after it"),
    _tenant("docs_index", READ, prefix="docs_index", note="the tenant's copy of the platform's documentation index"),
    _tenant("docs_index:version", READ, note="the version of that copy, written after it"),
    _tenant("function_discovery:*", prefix="function_discovery:"),
    _tenant("cmd:data:*", prefix="cmd:data:"),
    _tenant("cmd:outcome:*", prefix="cmd:outcome:"),
    _tenant("cmd:meta:*", prefix="cmd:meta:"),
    _tenant("cmd:continuation:*", note="a suspended resumable command's node"),
    _tenant("cmd:journal:*", note="a resumable command's journal of its children"),
    _tenant("cmd:*", note="the other command keys: once marks, spawn and workflow isolates, workflow runs"),
    *(_tenant(f"conversation:*:{name}", bundle=DENY,
              note="a conversation's running turn, the messages sent to it and its queue: not a bundle's")
      for name in ("active_turn", "inbox", "waiting", "queue", "queue_held", "message_turns", "suspended_turns",
                   "unanswered", "taken:*", "work:*")),
    _tenant("conversation:waiting_index", bundle=DENY, note="conversations with waiting turns or queued messages"),
    _tenant("conversation:*", prefix="conversation:"),
    _tenant("conv:*"),
    _tenant("turn_checkpoint:*", prefix="turn_checkpoint:"),
    _tenant("spawn_wait:*", prefix="spawn_wait:",
            note="a turn waiting on its sub-agents' approvals: the sealed fan-in, their results, the done marks"),
    _tenant("workflow_checkpoint:*", prefix="workflow_checkpoint:", note="checkpoints, interaction index, paused runs"),
    _tenant("workflow_control:*", prefix="workflow_control:"),
    _tenant("workflow_runs:by_task:*", prefix="workflow_runs:", note="a task's workflow runs"),
    _tenant("art:*", prefix="art:"),
    _tenant("idx:art:*", prefix="idx:art:"),
    _tenant("meta:art:*", prefix="meta:art:"),
    _tenant("budget:*", prefix="budget:"),
    _tenant("cost:model_usage:{T}", APPEND, prefix="cost:", note="cost events: the platform ingests them"),
    _tenant("changes:{T}", APPEND, prefix="changes:", note="the change log of live data: the platform ingests it"),
    _tenant("changes:other", DENY, note="any other change stream under the tenant"),
    _tenant("kv:built", DENY, prefix="kv:", note="the change log's rebuild marker"),
    _tenant("tenant_valkey:epoch", DENY, prefix="tenant_valkey:",
            note="the sleep count the tenant's Valkey was put to sleep at: its wake's fence against a stale copy"),
    _tenant("tenant_valkey:migrations", DENY, prefix="tenant_valkey:",
            note="the stored-data migration generation the tenant's Valkey has had: its wake's check for pending ones"),
    _tenant("cost:other", DENY, note="the cost record is the platform's"),
    _tenant("events:stream", APPEND, note="the durable event stream: a seat appends, the platform matches it"),
    _tenant("events:*", prefix="events:"),
    _tenant("handlers:*", DENY, prefix="handlers:",
            note="event handler delivery: handlers' control, queues, dead letters (the platform's)"),
    _tenant("webhooks:*", DENY, prefix="webhooks:", note="webhook sources, their counters and seen deliveries (the API's)"),
    _tenant("task:*", prefix="task:"),
    _tenant("wake:*", prefix="wake:", note="a parked waiter's cancel and result wake lists"),
    _tenant("result:done:*", prefix="result:done:", note="a waiter's sticky result-done marker"),
    _tenant("stream:*", prefix="stream:", note="streams a command names (task_stream_key)"),
    _tenant("tasks:live:*", prefix="tasks:live:"),
    _tenant("workspace:usage", prefix="workspace:usage", bundle=DENY,
            note="each kept workspace's reported disk use and last call: the owning worker writes it"),
    _tenant("workspace:own", prefix="workspace:own", bundle=DENY,
            note="the people's own workspace records: the API writes them, a worker reads one at a call"),
    _tenant("workspace:attached", prefix="workspace:attached", bundle=DENY,
            note="which own workspace each conversation works in: written only for the person"),
    _tenant("workspace:keep_awake", prefix="workspace:keep_awake", bundle=DENY,
            note="the workspaces people keep running: the API writes them, the platform ends them"),
    _tenant("workspace:holds", prefix="workspace:holds", bundle=DENY,
            note="the hold each kept workspace's proxy took, which the platform renews: the worker that sent it "
                 "writes it"),
    _tenant("workspace:*", prefix="workspace:", note="the tenant's deleted conversations, whose workspaces go"),
    _tenant("artifact_chunk:*", prefix="artifact_chunk:"),
    _tenant("user_wf:*", prefix="user_wf:"),
    _tenant("mcp:*", prefix="mcp:"),
    _tenant("connections:*", prefix="connections:",
            note="connections that need reconnecting: a refused refresh is marked here"),
    _tenant("refused_runs", RECORD, prefix="refused_runs", bundle=DENY,
            note="a schedule's runs refused an account for want of approval: the worker that ran the fire records "
                 "one (HSET only), the API reads them for the schedule's row; a bundle seat neither"),
    _tenant("lockbox:*", READ, prefix="lockbox:", bundle=DENY,
            note="lockbox use records (a person's and the organization's), the organization's shares "
                 "(lockbox:shares) and refused calls (lockbox:org_refused), and check markers: the API writes them, "
                 "a worker seat reads them, a bundle seat does neither"),
    _tenant("bundle_state:{N}:*", prefix="bundle_state:",
            note="a namespace's key-value state (motet.state): a bundle seat's own namespace"),
    _tenant("bundle_state:other:*", bundle=DENY, note="another namespace's state, for a bundle seat"),
    _tenant("platform_catalog:*", READ, prefix="platform_catalog:",
            note="the tenant's copy of the platform's workflows and the preview relay's announcement"),
    _tenant("lock:*", prefix="lock:", note="the tenant's locks: a workflow run's resume lease, bundle discovery"),
    _tenant("tool_shortlist:*", note="a conversation's sticky tool names"),
    _tenant("prompt_cache_probe:*", note="a conversation's prompt-cache probe digests"),
    _tenant("routing:analysis_decisions:*", note="daily counts of conversation-analysis routing decisions"),
    # --- The platform's locks ---
    Family("lock:platform:*", "shared", _all(DENY), note="the platform's locks and leases"),
    _tenant("roster", READ, prefix="roster", note="the tenant's workers, published by the platform"),
    _tenant("roster:*", READ, note="the roster's version, the tenant's copy of the platform group (what its seats "
            "read) and its version, and the publisher's temporary hashes"),
    # --- A tenant seat's own keys, under its tenant ---
    Family("{T}:worker.{S}", "seat", _all(RW), prefix="worker.", note="its command stream"),
    Family("{T}:autoclaim:motet:worker.{S}", "seat", _all(RW), note="its stream's idle-reclaim lock"),
    Family("{T}:worker:registration:{S}", "seat", _all(RW), prefix="worker:"),
    Family("{T}:worker:tools:{S}", "seat", _all(RW)),
    Family("{T}:worker:utilization:{S}", "seat", _all(RW)),
    Family("{T}:worker:metrics:{S}:*", "seat", _all(RW)),
    _tenant("worker:ready", DENY, note="the tenant's ready seats: a seat adds or removes only itself"),
    _tenant("worker:registered", DENY, note="the tenant's registered seats: own-member set"),
    _tenant("worker:metrics:index", DENY, note="the tenant's metrics index: own-member set"),
    _tenant("worker.other", DENY, note="another seat's command stream: XADD and reclaim through the dispatch check"),
    _tenant("autoclaim:motet:worker.other", DENY, note="another seat's stream bookkeeping"),
    # --- A blank-pool seat's own keys (no tenant yet) ---
    # A seat's own stream and rows while it is a blank-pool process (unprefixed); its claim moves them
    # under its tenant. Its lease may name the tenant already, so any seat holds its own.
    Family("worker.{S}", "seat", _all(RW), note="a blank-pool process's command stream"),
    Family("autoclaim:motet:worker.{S}", "seat", _all(RW)),
    Family("worker:registration:{S}", "seat", _all(RW), prefix="worker:", note="a blank-pool process's rows"),
    Family("worker:tools:{S}", "seat", _all(RW)),
    Family("worker:utilization:{S}", "seat", _all(RW)),
    Family("worker:metrics:{S}:*", "seat", _all(RW)),
    Family("{T}:discovery:mcp:{S}:*", "seat", {"worker": RW}, prefix="discovery:",
           note="discovery streams of services the worker runs itself; a bundle seat runs none"),
    # --- Platform data a seat reads ---
    Family("motet:roster:_platform", "shared", _all(READ), note="a blank-pool process's view; a claimed seat reads its copy"),
    Family("motet:roster:ver:_platform", "shared", _all(READ)),
    # --- The platform's alone ---
    Family("motet:vault:*", "shared", _all(DENY), prefix="motet:vault:"),
    Family("motet:auth:*", "shared", _all(DENY), prefix="motet:auth:"),
    Family("motet:seats:*", "shared", _all(DENY), note="the seat registry and leases"),
    Family("motet:device_registry:*", "shared", _all(DENY), note="device token locators: the relay's"),
    Family("motet:preview_session:*", "shared", _all(DENY), prefix="motet:preview_session:",
           note="preview sessions: the preview relay's"),
    Family("motet:tenant:index", "shared", _all(DENY), prefix="motet:tenant:index"),
    Family("motet:tenant:disabled", "shared", _all(DENY), prefix="motet:tenant:disabled"),
    Family("motet:tenant:deleting:*", "shared", _all(DENY), prefix="motet:tenant:deleting:",
           note="a tenant delete in progress: what it must still clear once its catalog rows are gone"),
    Family("motet:project:deleting:*", "shared", _all(DENY), prefix="motet:project:deleting:",
           note="a project delete in progress: the conversations and owners it found, kept until it succeeds"),
    Family("motet:tenant:valkey:*", "shared", _all(DENY), prefix="motet:tenant:valkey:",
           note="where each tenant's own Valkey runs: the platform's map (tenant_valkeys)"),
    Family("motet:tenant_valkey_wakes", "shared", _all(DENY), prefix="motet:tenant_valkey_wakes",
           note="tenants whose sleeping Valkey a gateway holds commands for: the platform wakes each"),
    Family("motet:tenant_valkey_waking:*", "shared", _all(DENY), prefix="motet:tenant_valkey_waking:",
           note="the platform worker waking a tenant's Valkey now: another that pops the same request drops it"),
    Family("motet:tenant_valkey_silent:*", "shared", _all(DENY), prefix="motet:tenant_valkey_silent:",
           note="a running tenant Valkey that did not answer the last answer check: silent again, it is restarted"),
    Family("motet:tenant_valkey_fence:*", "shared", _all(DENY), prefix="motet:tenant_valkey_fence:",
           note="each tenant Valkey's last sleep count: a wake that finds its Valkey behind it discards the copy"),
    Family("motet:tenant_valkey_asleep", "shared", _all(DENY), prefix="motet:tenant_valkey_asleep",
           note="the tenants whose Valkey sleeps: a hint the platform's passes over every tenant skip by"),
    Family("motet:tenant_valkey_front:*", "shared", _all(DENY), prefix="motet:tenant_valkey_front:",
           note="a tenant Valkey in use at its gateway (expires after the sleep grace): the platform's sleep check"),
    Family("motet:tenant_valkey_wake_log", "shared", _all(DENY), prefix="motet:tenant_valkey_wake_log",
           note="every tenant Valkey wake and its cause (a capped stream): what finish-deploy reads"),
    Family("motet:deploy:window", "shared", _all(DENY), prefix="motet:deploy:window",
           note="the open deploy's start and the tenants asleep then: finish-deploy names any it woke"),
    Family("motet:platform_job:last_run:*", "shared", _all(DENY), prefix="motet:platform_job:last_run:",
           note="when a platform job with a minimum gap last ran: a scheduler's start does not run it again early"),
    Family("motet:schedule_stops:*", "shared", _all(DENY), prefix="motet:schedule_stops:",
           note="schedules that ended failed, queued per person to mail, and when each was last mailed"),
    Family("motet:data_migrations:generation", "shared", _all(DENY), prefix="motet:data_migrations:",
           note="the stored-data migration generation the stack has applied: what a waking tenant compares with"),
    Family("motet:data_migrations:catch_up_tried", "shared", _all(DENY),
           note="when the platform's pass last tried to catch up each tenant with pending stored-data migrations"),
    Family("motet:data_migrations:catch_up_failed", "shared", _all(DENY),
           note="why each tenant's last catch-up failed: what finish-deploy prints"),
    Family("motet:artifacts:reindex_*", "shared", _all(DENY),
           note="the tenants whose reindex queue holds work (a hint) and when it was last checked"),
    Family("motet:catalog:*", "shared", _all(DENY), prefix="motet:catalog:",
           note="the catalog projections' sentinels: the platform's reconcile alone"),
    Family("motet:roster:index", "shared", _all(DENY)),
    Family("motet:roster:changes", "shared", _all(DENY), note="fleet processes signal the publisher"),
    Family("motet:roster:published_at", "shared", _all(DENY)),
    Family("motet:roster:*", "shared", _all(DENY), note="the publisher's temporary hashes"),
    Family("motet:schedules:*", "shared", _all(DENY)),
    Family("motet:ratelimit:*", "shared", _all(DENY), prefix="motet:ratelimit:"),
    Family("motet:trace:*", "shared", _all(DENY), prefix="motet:trace:"),
    Family("motet:events:*", "shared", _all(DENY), prefix="motet:events:"),
    Family("healthcheck:*", "shared", _all(DENY), prefix="healthcheck:"),
    Family("worker:ready", "shared", _all(DENY), note="blank-pool and platform seats: own-member set"),
    Family("worker:metrics:index", "shared", _all(DENY), note="own-member set"),
    Family("worker:registered", "shared", _all(DENY), note="own-member set"),
    Family("command_processing", "shared", _all(DENY), note="shared Taskiq queue: the platform's"),
    Family("default", "shared", _all(DENY), note="shared Taskiq queue: the platform's"),
    Family("event_delivery", "shared", _all(DENY), note="shared Taskiq queue: the platform's"),
    Family("worker_management", "shared", _all(DENY), note="shared Taskiq queue: the platform's"),
    Family("invoker_nodes", "shared", _all(DENY), note="the fleet's invoker table; seats do not write it"),
    Family("motet:platform:members*", "shared", _all(DENY), note="the platform role's live members"),
    Family("motet:fd:*", "shared", _all(DENY), prefix="motet:fd:", note="the platform discovery catalog: its index docs"),
    Family("motet:function_discovery:*", "shared", _all(DENY), prefix="motet:function_discovery",
           note="the platform catalog's manifest and source intents; seats read their tenant's blob copy"),
    Family("motet:fd_blob:*", "shared", _all(DENY), note="the platform catalog blob and its version; seats read their tenant's copy"),
    Family("motet:docs_index:*", "shared", _all(DENY),
           note="the documentation index, its version and its sections' vectors; seats read their tenant's copy"),
    Family("motet:audit:ingest:*", "shared", _all(DENY), note="the audit ingest's scan, housekeeping and pass gates"),
    Family("motet:alarms:*", "shared", _all(DENY), note="raised platform alarms"),
    Family("motet:bundle_installs:*", "shared", _all(DENY), note="every tenant's bundle installs, for the platform"),
    Family("motet:bundle_publishers", "shared", _all(DENY)),
    Family("motet:bundle_image_owners", "shared", _all(DENY)),
    Family("motet:build_registry:*", "shared", _all(DENY),
           note="the build registry's pushes under way, unused images and clean-up lock: platform workers only"),
    Family("platform:*", "shared", _all(DENY),
           note="the platform tenant's own keys (its commands, wakes, counters): platform plane"),
    Family("discovery-tenant:*", "shared", _all(DENY),
           note="the MCP discovery identity's own keys (its KEK's vault rows): platform plane; seats read the KEK "
                "through the vault's /resolve"),
)


@dataclass(frozen=True)
class Probe:
    """One command against one key, and whether the gateway must let it through."""

    command: Tuple[str, ...]
    allowed: bool


def _probe_commands(key: str, access: str) -> List[Tuple[Tuple[str, ...], bool]]:
    read = access in (READ, RW)
    cases: List[Tuple[Tuple[str, ...], bool]] = [(("EXISTS", key), read), (("DEL", key), access == RW)]
    if access == APPEND:
        cases.append((("XADD", key, "*", "probe", "1"), True))
        # An append only: no trim that would empty the stream, and no entry id of the sender's.
        cases.append((("XADD", key, "MAXLEN", "0", "*", "probe", "1"), False))
        cases.append((("XADD", key, "MINID", "0-1", "*", "probe", "1"), False))
        cases.append((("XADD", key, "18446744073709551615-18446744073709551615", "probe", "1"), False))
    if access == COUNTER:
        cases.append((("HINCRBY", key, "probe", "1"), True))
    if access == RECORD:
        cases.append((("HSET", key, "probe", "1"), True))
    return cases


def instantiate(template: str, *, tenant: str, seat: str, bundle: str = PROBE_BUNDLE,
                namespace: str = PROBE_NAMESPACE) -> str:
    """A concrete key of ``template``: placeholders filled, each ``*`` the id ``p1``."""
    return (template.replace("{T}", tenant).replace("{S}", seat)
            .replace("{B}", bundle).replace("{N}", namespace).replace("*", "p1"))


def probes(family: Family, role: str, *, tenant: str, seat: str, foreign: bool) -> List[Probe]:
    """The probes for ``family``'s key of (tenant, seat), seen by a seat of ``role``.

    ``foreign`` says whether the seat asking is another tenant's.
    """
    key = instantiate(family.key, tenant=tenant, seat=seat)
    return [Probe(cmd, ok) for cmd, ok in _probe_commands(key, family.access_for(role, foreign=foreign))]


def sibling_probes(family: Family, role: str, *, tenant: str, seat: str) -> List[Probe]:
    """Probes of a ``seat`` family's key of ``seat``, asked by another seat of the same tenant: all refused."""
    key = instantiate(family.key, tenant=tenant, seat=seat)
    return [Probe(cmd, False) for cmd, _ in _probe_commands(key, RW)]


def glob(family: Family) -> str:
    """``family`` as a glob over live keys (any tenant or seat)."""
    return re.sub(r"\{[TSBN]\}", "*", family.key)


def unclassified_shapes(keys: Iterable[str]) -> Dict[str, int]:
    """Shapes of ``keys`` no family covers, with counts: the live coverage check."""
    globs = [glob(f) for f in FAMILIES]
    missing: Dict[str, int] = {}
    for key in keys:
        if any(fnmatch.fnmatchcase(key, g) for g in globs):
            continue
        shape = ":".join("*" if re.search(r"\d|^[0-9a-f-]{8,}$", seg) else seg for seg in key.split(":"))
        missing[shape] = missing.get(shape, 0) + 1
    return missing


def _main(argv: Sequence[str]) -> int:
    import redis

    if len(argv) != 2:
        print("usage: python -m motet.core.valkey_gateway.inventory <redis-url>", file=sys.stderr)
        return 2
    client = redis.Redis.from_url(argv[1], decode_responses=True)
    missing = unclassified_shapes(client.scan_iter(count=1000))
    for shape, count in sorted(missing.items()):
        print(f"{count:6d}  {shape}")
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))


__all__ = ["APPEND", "COUNTER", "DENY", "RECORD", "FAMILIES", "Family", "PROBE_BUNDLE", "PROBE_NAMESPACE", "Probe", "READ", "ROLES", "RW",
           "glob", "instantiate", "probes", "sibling_probes", "unclassified_shapes"]
