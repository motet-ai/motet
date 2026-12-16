"""
Motet - Tenant-Prefixed Redis Keys

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Leading ``{tenant_id}:`` prefix for application Redis keys and pub/sub
    channels so ElastiCache RBAC globs ``~{tenant_id}:*`` / ``&{tenant_id}:*``
    match. Writers store the collapsed logical shape for every tenant-scoped
    application family: no inner tenant (``{tenant}:mem:…``,
    ``{tenant}:conv:…``, ``{tenant}:vault:…``, ``{tenant}:tenant:domain``, …).
    Readers read only that shape.
    Shared control-plane keys use the ``motet:`` product prefix
    (MCP, function discovery, ``motet:tenant:index``). User workflows
    are tenant-scoped (``{tenant}:user_wf:…``, issue #234).
    Tenant EventBus channels are ``{tenant}:events:channel``
    (issue #233); ``motet:events:channel`` is platform-only. Task streams
    and join keys are ``{tenant}:task:…`` (issue #228 slice B); a stream a
    caller names that is not a task response stream is
    ``{tenant}:stream:…`` (``task_stream_key``). MCP I/O
    streams are ``{tenant}:mcp:{seat_id}:mcp-…``, under the id of the MCP
    server seat that serves them, and a local-inference manager's status keys
    are ``{tenant}:manager:{manager_id}:…`` (``manager_key``). Tenant id ``mcp``
    is reserved.

    Tenant KEKs (``vault:`` + ``encryption:tenant:{tid}``) store under
    ``{tid}:vault:…``. Platform secrets (API keys, langfuse, system_config)
    stay shared as ``motet:vault:…``. Hash ``tenant_id`` of ``None`` /
    ``"None"`` is not a tenant.

Dependencies:
    - motet.core.distributed.redis_manager: structured-data store/retrieve
    - motet_sdk.vault_ids: the platform-only and tenant KEK credential ids
    - motet_sdk.streams: the task response stream pattern (``task:{id}:response[:…]``)

Usage:
    from motet.core.distributed.tenant_keys import normalize_tenant_id, tenant_key, product_key

    normalize_tenant_id(" Acme ")  # "acme"
    normalize_tenant_id(None)      # ""

    key = tenant_key("acme", "conv:default:user-1")
    # "acme:conv:default:user-1"
    event_bus_channel("acme")
    # "acme:events:channel"
    event_bus_channel(None)
    # "motet:events:channel"
    task_response_stream("acme", "t-1")
    # "acme:task:t-1:response"
    tenant_key("acme", "vault:credential:encryption:tenant:acme")
    # "acme:vault:credential:encryption:tenant:acme"

    command_id_from_cmd_key("platform:cmd:meta:abc")  # "abc"
    tenant_id_from_cmd_key("acme:cmd:meta:abc")       # "acme"

Notes:
    - Every lock says its plane (``scoped_lock_key``): a tenant's is
      ``{tenant}:lock:{name}``, the platform's ``lock:platform:{name}``; no
      other ``lock:`` key exists.
    - ``normalize_tenant_id`` is the one tenant-id normalizer (strip, lower
      case). Tenant ids are lower-case slugs at creation, so every compare,
      key and lookup goes through it.
    - A tenant's seat's runtime keys, its tenant's fleet sets and its
      command stream carry the tenant first (``seat_key``,
      ``worker_stream_name``: ``{tenant}:worker:registration:{id}``,
      ``{tenant}:worker:ready``, ``{tenant}:worker.{id}``); a blank-pool
      seat's and a platform member's are unprefixed (``seat_scope`` is ""
      for them). Other shared infrastructure keys stay
      unprefixed.
    - Tenant EventBus pub/sub is ``{tenant}:events:channel`` (issue #233).
      A tenant's seat subscribes to its tenant's channel and the platform's;
      a fleet process that is not a worker (the API) uses ``PSUBSCRIBE
      *:events:channel``. SSE subscribes to the caller
      tenant only. Platform events stay on ``motet:events:channel``.
    - Task streams / cancel / live index are ``{tenant}:task:…`` (issue #228
      slice B). Every write to a task response stream sets
      ``TASK_RESPONSE_STREAM_TTL_SECONDS`` with the XADD.
    - MCP I/O streams: physical
      ``{tid}:mcp:{seat_id}:mcp-{service}-{visibility}-{scope}-{type}``,
      and ``{tid}:discovery:mcp:{seat_id}:mcp-…`` for tool-schema
      discovery; ``{seat_id}`` is the MCP server seat that serves the
      stream and ``{tid}`` its tenant. A local-inference manager's keys are
      ``{tid}:manager:{manager_id}:…`` and a tenant's managers are listed
      in ``{tid}:manager:registered``; a manager no tenant owns is the
      platform tenant's.
    - UnifiedRedisManager does not auto-prefix; callers that know tenant_id
      use these helpers.
    - FT.SEARCH isolation remains TAG filters; search bypasses
      key-pattern ACL.
    - ``RESERVED_TENANT_IDS`` blocks catalog slugs that collide with shared
      prefixes (``motet``, ``imf``, ``worker``, ``lock``, …)
      and the MCP I/O family (``mcp``). ``platform`` is the operator
      catalog tenant (same slug as the worker assignment sentinel) and is
      allowed.
      Enforced in ``validate_catalog_id``.
    - A command key is under its tenant (``{tenant}:cmd:{kind}:{id}``); work
      across tenants reads each tenant in turn (``tenant_projection.for_each_tenant``),
      never one SCAN over every tenant.
    - Vault: a tenant KEK row carries its tenant in the credential id
      (``encryption:tenant:{tid}``; ignore hash ``tenant_id=None``). Platform
      vault rows stay shared as unprefixed ``motet:vault:…``
      (``is_platform_shared_credential``).
    - ``TENANT_SCOPED_PREFIXES`` / ``SHARED_KEY_PREFIXES`` list live families
      only (``{family}:…``; ``motet:…``, ``worker:`` / ``lock:``).
      ``SHARED_KEY_PREFIXES`` derives ``RESERVED_TENANT_IDS``; the Valkey
      gateway inventory test checks both lists against its key families.
    - Envelope AAD binds the key without its tenant prefix
      (``stable_aad_logical_key``), e.g. ``mem:{motet}:{id}``.
    - Token lookups with no tenant use a ``motet:`` locator written at
      create time (``GET`` then the tenant key). Callers that have a tenant
      use ``tenant_key``. A vault row's Valkey copy lives at
      ``{tid}:vault:…`` or, for platform credentials and rows the platform
      writes without a tenant, ``motet:vault:…`` (its record is Postgres);
      a reader with a tenant reads only its own
      (``DistributedVaultService._candidate_homes``).
    - ``SHARED_KEK_TENANTS`` names the shared tenant whose KEK the vault's
      ``/resolve`` serves to a seat of another tenant (not a bundle seat).
      ``PLATFORM_OWN_TENANTS`` is it and the platform tenant: the tenants
      whose keys are on the platform plane.
    - ``is_platform_only_credential`` (platform-shared and ``platform:``
      ids) and ``is_tenant_kek_credential`` name the credentials the vault
      API and ``motet.vault`` refuse to tenant writers;
      ``is_provider_credential`` (a tenant's ``provider:{p}`` keys) the ones
      only the providers API writes and only model inference reads, and
      ``is_webhook_secret_credential`` (``webhook:{source}``) the ones only
      the webhooks API writes and only its receiver reads, and
      ``is_mcp_server_credential`` (``mcp_server:{server}:key``) the ones
      only the remote servers API writes and only the worker that starts
      the server reads. They and
      ``PLATFORM_VAULT_CREDENTIAL_IDS`` are defined in
      ``motet_sdk.vault_ids`` and re-exported here, so the SDK's local
      runtime stand-in refuses the same ids. Every image imports this
      module, the scheduler among them with the SDK installed without its
      dependencies, so ``import motet_sdk`` must need nothing outside the
      scheduler's group (``tests/unit/workers/test_image_profiles.py``).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

# The vault ids that belong to the platform: one copy, shared with the SDK's
# local runtime stand-in so a laptop refuses what a seat refuses.
from motet_sdk.vault_ids import (  # noqa: F401 - re-exported for the vault service, API and helper
    DEVICE_BROKER_CREDENTIAL_PREFIX,
    DEVICE_BROKER_KEY_ID,
    MCP_SERVER_CREDENTIAL_PREFIX,
    PLATFORM_PRIVATE_CREDENTIAL_PREFIX,
    PLATFORM_VAULT_CREDENTIAL_IDS,
    PROVIDER_CREDENTIAL_PREFIX,
    TENANT_KEK_CREDENTIAL_PREFIX,
    WEBHOOK_SECRET_PREFIX,
    is_device_broker_credential,
    is_mcp_server_credential,
    is_platform_only_credential,
    is_platform_private_credential,
    is_platform_shared_credential,
    is_provider_credential,
    is_tenant_kek_credential,
    is_webhook_secret_credential,
)
# A task's response stream and its children: one pattern, shared with the SDK's stream rules.
from motet_sdk.streams import TASK_RESPONSE_STREAM

# Shared / infrastructure keys that must NOT receive a tenant prefix.
PRODUCT_PREFIX = "motet:"
# Streams a caller names that are not a task's response stream (``task_stream_key``).
NAMED_STREAM_PREFIX = "stream:"

# The platform's own tenant: its system work and state, no people. Same slug
# as MOTET_WORKER_ASSIGNED_TENANT_ID=platform. Reserved as a *product compute
# domain* (no provision/claim, no seat), but a valid catalog id and Redis
# first segment (``platform:cmd:…``).
PLATFORM_TENANT_ID = "platform"

# What a tenant id may look like: a lower-case slug, the first segment of its keys.
TENANT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

def is_platform_tenant_id(tenant_id: Optional[str]) -> bool:
    """True only for ``platform`` (any spelling ``normalize_tenant_id`` folds to it); an empty tenant is not it."""
    return normalize_tenant_id(tenant_id) == PLATFORM_TENANT_ID


# The staff's organization: ``motet-admin`` is a platform admin only here. A
# product tenant like any other (its own seats, keys and conversations); the
# platform worker seeds it at boot.
OPERATOR_TENANT_ID = "operator"

# The one shared tenant whose KEK a seat may read besides its own: MCP
# discovery instances run as ``discovery-tenant`` (``MCP_DISCOVERY_TENANT_ID``).
# The vault's ``/resolve`` serves it to every seat but a bundle seat.
SHARED_KEK_TENANTS = frozenset({"discovery-tenant"})

# The platform's own tenants: their keys are on the platform plane, not in a tenant Valkey.
PLATFORM_OWN_TENANTS = frozenset({PLATFORM_TENANT_ID, *SHARED_KEK_TENANTS})

SHARED_KEY_PREFIXES: Tuple[str, ...] = (
    "healthcheck:",
    "motet:events:",
    "motet:function_discovery",
    "motet:fd:",
    "motet:fd_blob:",
    "motet:docs_index:",
    "motet:tenant:index",
    "motet:catalog:",
    "motet:ratelimit:",
    "motet:trace:",
    "motet:vault:",
    "motet:auth:",
    "worker:",
    "autoclaim:",
    "lock:",
)

# Tenant-scoped application families. Writers store ``{tenant_id}:{logical}``.
# Platform vault rows under ``motet:vault:`` stay unprefixed (no usable tenant).
TENANT_SCOPED_PREFIXES: Tuple[str, ...] = (
    "mem:",
    "tidx:",
    "memvec:",
    "memory:",
    "policy:",
    "surfaces:",
    "openai_compat:",
    "model_profiles:",
    "tenant:domain",
    "tenant:catalog_",
    "fd:",
    "fd_blob",
    "docs_index",
    "function_discovery:",
    "vault:",
    "cmd:data:",
    "cmd:outcome:",
    "cmd:meta:",
    "conversation:",
    "turn_checkpoint:",
    "workflow_checkpoint:",
    "workflow_control:",
    "workflow_runs:",
    "art:",
    "idx:art:",
    "meta:art:",
    "budget:",
    "cost:",
    "wake:",
    "result:done:",
    "events:",
    "task:",
    "stream:",
    "tasks:live:",
    "workspace:",
    "artifact_chunk:",
    "artifacts:",
    "device_registry:",
    "devices:",
    "previews:",
    "user_wf:",
    "mcp:",
    "manager:",
    "discovery:",
    "audit:",
    "activity:",
    "approvals:",
    "checks:",
    "spawn_wait:",
    "bundle_state:",
    "bundle_registry:",
    "lock:",
    "platform_catalog:",
    "worker:",
    "worker.",
    "roster",
    "handlers:",
    "webhooks:",
    "connections:",
    "lockbox:",
)

# Global catalogs (``motet:tenant:index``, WG IP counter) stay in
# SHARED_KEY_PREFIXES. User workflows are tenant-scoped (issue #234).
# ``oauth:tokens:`` is a vault credential id, not a Redis key family —
# tenant rows live under ``vault:``; platform under ``motet:vault:``.

def _catalog_slug_segment(prefix: str) -> Optional[str]:
    """First path segment of a Redis prefix when it is a valid catalog slug."""
    first = (prefix or "").split(":", 1)[0].strip().lower()
    if not first or not first[0].isalnum():
        return None
    if not all(ch.isalnum() or ch in "-_" for ch in first):
        return None
    return first


# Tenant ids that would collide with shared control-plane keys (``motet:…``,
# ``worker:``, ``lock:``, …) and with ElastiCache globs ``~{tenant_id}:*``.
# ``platform`` is a different first segment (``motet`` is reserved;
# ``platform`` is not). ``mcp`` is the MCP I/O family (``{tid}:mcp:…``);
# it is not a shared prefix, so it is listed here. ``imf`` stays out of the
# tenant namespace. ``assets`` and ``images`` are the folders the bundled
# apps serve their own files from, beside the organization in an address
# (``/manage/<organization>/...``, ``/manage/assets/...``).
_EXTRA_RESERVED_TENANT_IDS: frozenset[str] = frozenset({"mcp", "imf", "assets", "images"})

RESERVED_TENANT_IDS: frozenset[str] = frozenset(
    slug
    for slug in (
        _catalog_slug_segment(PRODUCT_PREFIX),
        *(_catalog_slug_segment(prefix) for prefix in SHARED_KEY_PREFIXES),
    )
    if slug
) | _EXTRA_RESERVED_TENANT_IDS

# Hash values that are not a tenant (``None`` stringified by a hash write).
_UNUSABLE_TENANT_IDS = frozenset({"", "none", "null", "nil", "undefined", "n/a"})


# Logical name used by event_bus_channel. Physical keys are
# ``{tid}:events:channel`` / ``motet:events:channel``.
EVENT_BUS_LOGICAL_CHANNEL = "events:channel"
EVENT_BUS_PSUBSCRIBE_PATTERN = "*:events:channel"


def normalize_tenant_id(tenant_id: Any) -> str:
    """The canonical spelling of a tenant id: stripped and lower case; ``""`` for none.

    Tenant ids are lower-case slugs from creation (``tenant_registry.ID_PATTERN``),
    so every comparison, key and lookup uses this form.
    """
    return str(tenant_id or "").strip().lower()


def is_reserved_tenant_id(tenant_id: Optional[str]) -> bool:
    """True when *tenant_id* collides with a shared Valkey prefix slug."""
    tid = normalize_tenant_id(tenant_id)
    return bool(tid) and tid in RESERVED_TENANT_IDS


def require_tenant_id(tenant_id: Optional[str], *, field: str = "tenant_id") -> str:
    """Return a non-empty tenant id or raise. Does not invent a catch-all tenant."""
    tid = normalize_tenant_id(tenant_id)
    if not tid:
        raise ValueError(f"{field} is required")
    return tid


def is_usable_tenant_id(tenant_id: Optional[str]) -> bool:
    """True when *tenant_id* is a real catalog id, not a sentinel or mock."""
    tid = (tenant_id or "").strip()
    if not tid:
        return False
    if tid.lower() in _UNUSABLE_TENANT_IDS:
        return False
    if is_reserved_tenant_id(tid):
        return False
    if tid.startswith("<") or "MagicMock" in tid:
        return False
    return True


def _product_suffix(logical_key: str) -> str:
    """Strip a leading ``motet:`` product prefix."""
    raw = (logical_key or "").strip()
    if raw.startswith(PRODUCT_PREFIX):
        return raw[len(PRODUCT_PREFIX) :]
    return raw


def product_key(logical_key: str) -> str:
    """Return the shared write key ``motet:{family}:…``."""
    suffix = _product_suffix(logical_key)
    if not suffix:
        raise ValueError("logical_key is required for a product-prefixed Redis key")
    return f"{PRODUCT_PREFIX}{suffix}"


def event_bus_channel(tenant_id: Optional[str] = None) -> str:
    """
    Pub/sub channel for EventBus.

    Usable tenant → ``{tenant_id}:events:channel``. Otherwise the platform
    channel ``motet:events:channel`` (circuit breaker and other no-tenant
    events), and so for the shared MCP discovery identity
    (``SHARED_KEK_TENANTS``): it is no tenant with a Valkey or subscribers of
    its own, and its events (a discovery instance's) are the platform's.
    Issue #233.
    """
    tid = normalize_tenant_id(tenant_id)
    if is_usable_tenant_id(tid) and tid not in SHARED_KEK_TENANTS:
        return tenant_key(tid, EVENT_BUS_LOGICAL_CHANNEL)
    return product_key(EVENT_BUS_LOGICAL_CHANNEL)


def _task_tenant_logical(tenant_id: Optional[str], logical_key: str) -> str:
    """``{tenant}:{logical_key}`` for a task key; a task key without a tenant is refused.

    Every dispatch carries a tenant, so a task key built without one is a
    caller that lost it, and an unprefixed key is outside every seat's keys.
    """
    tid = normalize_tenant_id(tenant_id)
    if not is_usable_tenant_id(tid):
        raise ValueError(f"task key {logical_key!r} needs a tenant (got {tenant_id!r})")
    return tenant_key(tid, logical_key)


# Every XADD to a task response stream (``{tenant}:task:{id}:response`` and
# its ``:{loop_id}`` children) sets this TTL in the same round trip, so a
# stream expires an hour after its last event however it was first written.
TASK_RESPONSE_STREAM_TTL_SECONDS = 3600


def task_response_stream(
    tenant_id: Optional[str],
    task_id: str,
    *,
    loop_id: Optional[str] = None,
) -> str:
    """
    Unified task response stream (ADR-0050 / issue #228 slice B).

    ``{tenant_id}:task:{task_id}:response``; a tenant is required. Optional
    ``loop_id`` appends ``:{loop_id}`` for nested agent / spawn_agents streams.
    Writers expire it ``TASK_RESPONSE_STREAM_TTL_SECONDS`` after each XADD.
    """
    tid = (task_id or "").strip()
    if not tid:
        raise ValueError("task_id is required for a task response stream")
    logical = f"task:{tid}:response"
    extra = (loop_id or "").strip()
    if extra:
        logical = f"{logical}:{extra}"
    return _task_tenant_logical(tenant_id, logical)


def task_stream_key(tenant_id: Optional[str], stream_key: str) -> str:
    """A command stream a caller names (``data.stream_key``, a declared ``stream_key``, ``auto``'s, a per-event key).

    A task response stream (``task:{id}:response``, or a child
    ``task:{id}:response:{loop_id}``) stays where it is under the tenant.
    Any other name goes under ``{tenant}:stream:``: a stream write is an
    XADD with a trim and an EXPIRE, so a caller's name must never reach the
    tenant's data keys (conversations, memory, outcomes, checkpoints).
    ``sales:t1:events`` is ``{tenant}:stream:sales:t1:events``, and so is
    ``{tenant}:sales:t1:events``. A key without a tenant is refused, as task
    keys are.
    """
    key = (stream_key or "").strip()
    if not key:
        raise ValueError("a stream key is required")
    logical = strip_tenant_prefix(tenant_id or "", _task_tenant_logical(tenant_id, key))
    if not TASK_RESPONSE_STREAM.match(logical) and not logical.startswith(NAMED_STREAM_PREFIX):
        logical = f"{NAMED_STREAM_PREFIX}{logical}"
    return _task_tenant_logical(tenant_id, logical)


def is_task_response_stream(tenant_id: Optional[str], stream_key: str) -> bool:
    """Whether a resolved key is a task's response stream or one of its children (``task:{id}:response[:…]``)."""
    return bool(TASK_RESPONSE_STREAM.match(strip_tenant_prefix(normalize_tenant_id(tenant_id), stream_key or "")))



def task_response_stream_for(context: Any, *, loop_id: Optional[str] = None) -> str:
    """
    Unified task stream from a MotetContext-like object.

    Uses ``stream_key`` when it is a non-empty string. Otherwise builds
    ``task_response_stream(tenant_id, task_id)``. Non-string mocks are ignored
    so unit tests that MagicMock MotetContext still get a real key.
    """
    existing = getattr(context, "stream_key", None)
    if isinstance(existing, str) and existing.strip():
        return existing
    tenant = getattr(context, "tenant_id", None)
    if not isinstance(tenant, str):
        tenant = None
    task_id = getattr(context, "task_id", None)
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id is required for a task response stream")
    return task_response_stream(tenant, task_id, loop_id=loop_id)


def task_control_key(tenant_id: Optional[str], scope_id: str) -> str:
    """Sticky cancel key ``{tenant}:task:control:{scope_id}``."""
    sid = (scope_id or "").strip()
    if not sid:
        raise ValueError("scope_id is required for a task control key")
    return _task_tenant_logical(tenant_id, f"task:control:{sid}")


def task_waiters_key(tenant_id: Optional[str], scope_id: str) -> str:
    """Waiter registry ``{tenant}:task:waiters:{scope_id}``."""
    sid = (scope_id or "").strip()
    if not sid:
        raise ValueError("scope_id is required for a task waiters key")
    return _task_tenant_logical(tenant_id, f"task:waiters:{sid}")


def task_wake_key(tenant_id: Optional[str], waiter_id: str, kind: str) -> str:
    """A parked waiter's wake list ``{tenant}:wake:{{waiter}}:{kind}`` (``cancel`` or ``result``).

    The waiter id is hash-tagged so its wake lists and result marker share a slot.
    """
    wid = (waiter_id or "").strip()
    if not wid:
        raise ValueError("waiter_id is required for a wake key")
    return _task_tenant_logical(tenant_id, f"wake:{{{wid}}}:{kind}")


def task_result_done_key(tenant_id: Optional[str], waiter_id: str) -> str:
    """A waiter's sticky result-done marker ``{tenant}:result:done:{{waiter}}``."""
    wid = (waiter_id or "").strip()
    if not wid:
        raise ValueError("waiter_id is required for a result-done key")
    return _task_tenant_logical(tenant_id, f"result:done:{{{wid}}}")


def task_live_key(tenant_id: Optional[str], task_id: str) -> str:
    """Live task meta ``{tenant}:task:live:{task_id}``."""
    tid = (task_id or "").strip()
    if not tid:
        raise ValueError("task_id is required for a task live key")
    return _task_tenant_logical(tenant_id, f"task:live:{tid}")



def tasks_live_index_key(
    tenant_id: Optional[str],
    principal_id: Optional[str] = None,
) -> str:
    """
    Live-task index for a principal.

    ``{tenant_id}:tasks:live:{principal}``; a tenant is required, as for task keys.
    """
    principal = (principal_id or "").strip() or "unknown"
    return _task_tenant_logical(tenant_id, f"tasks:live:{principal}")


def tenant_key(tenant_id: str, logical_key: str) -> str:
    """Return ``{tenant_id}:{logical}``. Idempotent if *logical_key* is already prefixed."""
    tid = normalize_tenant_id(tenant_id)
    key = (logical_key or "").strip()
    if not tid:
        raise ValueError("tenant_id is required for tenant-prefixed Redis keys")
    if not key:
        raise ValueError("logical_key is required for tenant-prefixed Redis keys")
    prefix = f"{tid}:"
    if key.startswith(prefix):
        key = key[len(prefix) :]
    return f"{prefix}{key}"


def strip_tenant_prefix(tenant_id: str, key: str) -> str:
    """Remove a leading ``{tenant_id}:`` when present."""
    tid = normalize_tenant_id(tenant_id)
    prefix = f"{tid}:"
    if tid and (key or "").startswith(prefix):
        return key[len(prefix) :]
    return key


def tenant_or_platform_key(tenant_id: Optional[str], logical_key: str) -> str:
    """``{tenant}:{logical}``, or the platform tenant's ``platform:{logical}`` when there is no tenant."""
    return tenant_key(normalize_tenant_id(tenant_id) or PLATFORM_TENANT_ID, logical_key)


def manager_key(tenant_id: Optional[str], manager_id: str, logical: str) -> str:
    """One of a local-inference manager's keys: ``{tenant}:manager:{manager_id}:{logical}``.

    The tenant is the one the manager serves; a manager no tenant owns is the platform tenant's.
    """
    mid = (manager_id or "").strip()
    if not mid:
        raise ValueError("manager_id is required for a manager key")
    return tenant_or_platform_key(tenant_id, f"manager:{mid}:{logical}")


def manager_registered_key(tenant_id: Optional[str]) -> str:
    """The set of a tenant's managers' status keys: ``{tenant}:manager:registered``."""
    return tenant_or_platform_key(tenant_id, "manager:registered")


# A seat's own runtime keys (registration, tools, utilization, metrics,
# health), its tenant's fleet sets and its command stream carry the seat's
# tenant first. A blank-pool seat and a platform member keep the unprefixed
# names, which are the platform's.
_PLATFORM_SEAT_SCOPES = frozenset({"", PLATFORM_TENANT_ID, "unassigned"})
WORKER_STREAM_PREFIX = "worker."


def seat_scope(tenant_id: Optional[str]) -> str:
    """The tenant a seat's keys go under: its product tenant, or "" (the platform's unprefixed keys)."""
    tid = normalize_tenant_id(tenant_id)
    if tid in _PLATFORM_SEAT_SCOPES or not is_usable_tenant_id(tid):
        return ""
    return tid


def seat_key(tenant_id: Optional[str], logical_key: str) -> str:
    """``{tenant}:{logical}`` for a tenant's seat, ``{logical}`` for a platform or blank one."""
    scope = seat_scope(tenant_id)
    return tenant_key(scope, logical_key) if scope else logical_key


def worker_stream_name(tenant_id: Optional[str], worker_id: str) -> str:
    """A worker's command stream: ``{tenant}:worker.{id}`` for a tenant's seat, ``worker.{id}`` otherwise."""
    wid = (worker_id or "").strip()
    if not wid:
        raise ValueError("worker_id is required for a worker stream")
    return seat_key(tenant_id, f"{WORKER_STREAM_PREFIX}{wid}")


def worker_registration_key(tenant_id: Optional[str], worker_id: str) -> str:
    """A worker's registration hash: ``[{tenant}:]worker:registration:{id}`` (``seat_key``)."""
    return seat_key(tenant_id, f"worker:registration:{worker_id}")


def worker_utilization_key(tenant_id: Optional[str], worker_id: str) -> str:
    """A worker's utilization hash: ``[{tenant}:]worker:utilization:{id}`` (``seat_key``)."""
    return seat_key(tenant_id, f"worker:utilization:{worker_id}")


def parse_worker_stream(name: str) -> Optional[Tuple[str, str]]:
    """``(tenant, suffix)`` of a worker command stream (``acme:worker.core_1`` -> ``("acme", "core_1")``,
    ``worker.platform:wake`` -> ``("", "platform:wake")``); None when ``name`` is not one."""
    text = name or ""
    if text.startswith(WORKER_STREAM_PREFIX):
        return "", text[len(WORKER_STREAM_PREFIX):]
    tenant, sep, rest = text.partition(":")
    if sep and rest.startswith(WORKER_STREAM_PREFIX) and seat_scope(tenant) == tenant:
        return tenant, rest[len(WORKER_STREAM_PREFIX):]
    return None


def command_key(tenant_id: Optional[str], kind: str, command_id: str) -> str:
    """A command's key ``{tenant}:cmd:{kind}:{id}``; a command with no tenant is the platform tenant's."""
    return tenant_or_platform_key(tenant_id, f"cmd:{kind}:{command_id}")


PLATFORM_LOCK_PREFIX = "lock:platform:"


def scoped_lock_key(tenant_id: Optional[str], name: str) -> str:
    """Lock ``name``'s key: ``{tenant}:lock:{name}``, or ``lock:platform:{name}`` with no tenant or the platform's."""
    lock_name = (name or "").strip()
    if not lock_name:
        raise ValueError("a lock name is required")
    tid = normalize_tenant_id(tenant_id)
    if not tid or tid == PLATFORM_TENANT_ID:
        return f"{PLATFORM_LOCK_PREFIX}{lock_name}"
    return tenant_key(tid, f"lock:{lock_name}")


def _as_keys(keys: Union[str, Sequence[str]]) -> Tuple[str, ...]:
    """Normalize a single Redis key or a sequence of keys."""
    if isinstance(keys, str):
        return (keys,) if keys else ()
    return tuple(key for key in keys if key)


def hgetall_or_empty(redis_client: Any, key: str) -> Dict[str, Any]:
    """HGETALL *key*; ``{}`` when it is missing. A failed read raises."""
    return redis_client.hgetall(key) or {}


def smembers_ids(redis_client: Any, key: str) -> List[str]:
    """Decoded SMEMBERS of *key*; ``[]`` when it is missing. A failed read raises."""
    members = redis_client.smembers(key) or set()
    return [decode_redis_id(member) for member in members]


def stable_aad_logical_key(redis_key: str, tenant_id: str) -> str:
    """The name bound into an envelope's AAD: the key without its tenant prefix."""
    return strip_tenant_prefix(tenant_id, redis_key)


async def retrieve_structured_data_tenant(
    client_id: str,
    tenant_id: str,
    logical_key: str,
    format_type: str = "hash",
) -> Optional[Dict[str, Any]]:
    """Read structured data from the tenant-prefixed key."""
    from .redis_manager import retrieve_structured_data

    return await retrieve_structured_data(
        client_id, tenant_key(tenant_id, logical_key), format_type=format_type
    )


def retrieve_structured_data_tenant_sync(
    client_id: str,
    tenant_id: str,
    logical_key: str,
    format_type: str = "hash",
) -> Optional[Dict[str, Any]]:
    """Read structured data from the tenant-prefixed key (sync)."""
    from .redis_manager import retrieve_structured_data_sync

    return retrieve_structured_data_sync(
        client_id, tenant_key(tenant_id, logical_key), format_type=format_type
    )


def first_existing_key(redis_client: Any, keys: Union[str, Sequence[str]]) -> Optional[str]:
    """The first of *keys* that EXISTS (e.g. a tenant's vault row, then the platform's), or None.

    A failed read raises: skipping to the next candidate would answer with
    another scope's row.
    """
    for key in _as_keys(keys):
        if redis_client.exists(key):
            return key
    return None


def decode_redis_id(raw: Any) -> str:
    """Decode a Redis zset/set member that may be bytes or str."""
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def decode_redis_text(raw: Any) -> str:
    """A Redis reply value as text: bytes decoded, a missing value (None) as ``""``."""
    if raw is None:
        return ""
    return decode_redis_id(raw)


def command_id_from_cmd_key(key: Any, kind: str = "meta") -> str:
    """
    Extract command_id from ``{tenant}:cmd:{kind}:{id}`` (or the logical ``cmd:{kind}:{id}``).

    ``str.replace("cmd:meta:", "")`` is wrong on prefixed keys: it leaves the
    tenant prefix in the id and the Tasks view cannot load the command.
    """
    raw = decode_redis_id(key)
    marker = f"cmd:{kind}:"
    idx = raw.find(marker)
    if idx < 0:
        return ""
    return raw[idx + len(marker) :]


def tenant_id_from_cmd_key(key: Any, kind: str = "meta") -> str:
    """The tenant prefix of ``{tenant}:cmd:{kind}:{id}``: the keyspace the record was read from.

    ``""`` for the logical ``cmd:{kind}:{id}``.
    """
    raw = decode_redis_id(key)
    idx = raw.find(f":cmd:{kind}:")
    return raw[:idx] if idx > 0 else ""
