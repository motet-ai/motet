"""
Motet - Snapshot-Unsafe State Registry Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    A warm snapshot holds no live socket and no minted identity. Each
    module that owns a snapshot-unsafe singleton registers its reset with
    ``snapshot_state``: resets run in registration order and report what
    they dropped, one failing reset does not keep the rest frozen in, and
    registering a name again replaces it. The last test is the guard: a
    module-level singleton in a Redis-touching module under motet/core is
    registered or listed in NOT_REGISTERED with a stated reason.

Dependencies:
    - motet.core.distributed.snapshot_state: register_snapshot_unsafe,
      registered, reset_snapshot_unsafe
    - OWNERS: the modules imported so their registration runs on import
    - re / pathlib: the guard scans motet/core/**/*.py for ``_name = None``
      singletons in files that mention redis

Usage:
    pytest tests/unit/distributed/test_snapshot_state.py -q

Notes:
    - The registry fixture swaps ss._resets for a fresh dict.
    - Async resets are awaited by reset_snapshot_unsafe.
    - A new singleton in a module that mentions redis fails the guard until
      it registers a reset or is excused in NOT_REGISTERED with a reason.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

from motet.core.distributed import snapshot_state as ss


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> dict:
    fresh: dict = {}
    monkeypatch.setattr(ss, "_resets", fresh)
    return fresh


def test_resets_run_in_registration_order_and_report_what_they_dropped(registry: dict) -> None:
    ran: list[str] = []
    ss.register_snapshot_unsafe("held", lambda: ran.append("held") or True)
    ss.register_snapshot_unsafe("empty", lambda: ran.append("empty") or False)

    async def pool() -> bool:
        ran.append("pool")
        return True

    ss.register_snapshot_unsafe("pool", pool)
    assert ss.registered() == ["held", "empty", "pool"]
    assert ss.reset_snapshot_unsafe() == ["held", "pool"]
    assert ran == ["held", "empty", "pool"]


def test_one_failing_reset_does_not_keep_the_rest_frozen_in(registry: dict) -> None:
    ran: list[str] = []

    def dead_socket() -> bool:
        raise ConnectionResetError("peer closed")

    ss.register_snapshot_unsafe("dead", dead_socket)
    ss.register_snapshot_unsafe("next", lambda: ran.append("next") or True)
    assert ss.reset_snapshot_unsafe() == ["next"] and ran == ["next"]


def test_registering_a_name_again_replaces_it(registry: dict) -> None:
    ss.register_snapshot_unsafe("x", lambda: False)
    ss.register_snapshot_unsafe("x", lambda: True)
    assert ss.registered() == ["x"] and ss.reset_snapshot_unsafe() == ["x"]


OWNERS = {
    "motet.core.distributed.redis_manager": "redis_manager",
    "motet.core.distributed.worker_readiness": "readiness_service",
    "motet.core.workers.event_observer_manager": "event_observers",
    "motet.core.workers.events": "event_bus",
    "motet.core.workers.taskiq_app": "taskiq_broker_pool",
    "motet.core.distributed.redis_command_data_manager": "command_data_manager",
    "motet.core.workers.command_invoker": "invoker_node",
    "motet.core.mcp.client": "mcp_client",
    "motet.core.artifacts.redis_artifact_store": "artifact_store",
    "motet.core.observability.trace_store": "trace_redis",
    "motet.core.distributed.seats.registry": "seat_registry",
    "motet.core.distributed.seats.lifecycle": "seat_lifecycle_service",
    "motet.core.cost.cost_tracking_service": "cost_tracking_service",
    "motet.core.security.oauth_manager": "oauth_manager",
    "motet.core.cost.budget_enforcer": "budget_enforcer",
    "motet.core.tools.portal_http": "portal_http",
    "motet.core.security.encrypted_payload_store": "encrypted_payload_stores",
    "motet.core.security.vault_record": "vault_record",
    "motet.core.records.catalog": "catalog_pool",
    "motet.core.models.adapters.async_sdk": "sdk_clients",
}


def test_every_owner_registers_its_singleton_on_import() -> None:
    for module, name in OWNERS.items():
        importlib.import_module(module)
        assert name in ss.registered(), f"{module} did not register {name!r}"
    assert "kick_broker" in ss.registered()


# Module-level singletons that touch Redis-adjacent modules but need no
# reset at a snapshot, each with the reason. A new entry here needs one too.
NOT_REGISTERED = {
    "motet/core/security/vault_client.py": "dropped by _scrub_wake_secrets (a lease is a secret, not a client)",
    "motet/core/security/encryption_service.py": "dropped by _scrub_wake_secrets with the vault client",
    "motet/core/security/vault_cache_observer.py": "no client of its own",
    "motet/core/agents/registry.py": "config only, no client",
    "motet/core/cost/budget_record.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/models/provider_policy.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/memory/policy.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/oversight/tool_policy.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/oversight/approvals.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/oversight/action_record.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/oversight/checks.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/oversight/provider_tools.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/surfaces/record.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/distributed/seats/host_record.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/distributed/seats/snapshot_record.py": "the record holds no connection; each call borrows the (registered) catalog pool",
    "motet/core/workers/sync_portal.py": "a thread pool, no socket",
    "motet/core/config.py": (
        "the process's shared settings: a function of its environment and working directory, "
        "which a restore does not change; a wake that sets a variable is seen at the next read"
    ),
    "motet/core/workers/tasks.py": (
        "the worker context outlives a snapshot: a wake rebinds its redis client and observer manager "
        "(seat entry _rebind_context_redis), and the discovery store resolves its client per use; "
        "the local inference client (a private manager) is built only on a Compose GPU worker, never in a snapshot"
    ),
    "motet/core/workers/parent_coordinator.py": "threads and stop events; shutdown_parent_coordination runs before the registry at quiesce",
    "motet/core/workers/mcp_watcher.py": "the watcher's pid and thread; stop_mcp_watcher runs before the registry at quiesce, and its pubsub sockets register as mcp_watcher_pubsub",
    "motet/core/execution/workspace_seat_client.py": "the owner side of a workspace link; a worker seat re-ensures after a restore",
    "motet/core/distributed/seats/backends_docker.py": "the platform container's Compose project name, a string read once; the Docker backend never runs in a snapshotted guest",
    "motet/core/developer_docs/vector_index.py": (
        "the documentation index a seat read from its tenant's copy: the same public data in every tenant, "
        "held with the key it was read from and no client; its version is read again within a minute of a wake"
    ),
}

_SINGLETON = re.compile(
    r"^_[a-z_]+\s*(?::\s*Optional\[[^\]]+\])?\s*=\s*None\s*$"  # a lazily built module global
    r"|^[a-z_]+\s*(?::\s*RecordSlot\[[^\]]+\])?\s*=\s*RecordSlot\(",  # a process record slot
    re.M,
)


def test_a_singleton_in_a_redis_touching_module_is_registered_or_excused() -> None:
    root = Path(__file__).resolve().parents[3] / "motet" / "core"
    unaccounted: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parents[1]).as_posix()
        if "/tests/" in rel:
            continue
        text = path.read_text()
        if "redis" not in text.lower() or not _SINGLETON.search(text):
            continue
        if "register_snapshot_unsafe(" in text or rel in NOT_REGISTERED:
            continue
        unaccounted.append(f"{rel}: {[m.group(0).split()[0] for m in _SINGLETON.finditer(text)]}")
    assert not unaccounted, "register a reset in snapshot_state or excuse it in NOT_REGISTERED:\n" + "\n".join(unaccounted)


def test_the_portal_http_pool_is_closed_and_dropped_for_a_snapshot() -> None:
    """A warm restore must not reuse a keep-alive connection (the vault resolve rides this pool)."""
    import asyncio

    from motet.core.tools import portal_http

    portal_http.reset_portal_http_clients()

    async def _open_then_drop() -> tuple:
        client = portal_http._get_client(None)
        dropped = await portal_http._drop_for_snapshot()
        return client, dropped, await portal_http._drop_for_snapshot()

    client, dropped, again = asyncio.run(_open_then_drop())
    assert dropped is True and client.is_closed and again is False
