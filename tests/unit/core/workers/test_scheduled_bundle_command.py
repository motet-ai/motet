"""
Motet - Scheduled Bundle Command Fire Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    A schedule fires on whichever worker takes ``imf.commands.schedule``,
    usually the platform worker, which holds none of a tenant's bundles. The
    fire builds a tenant bundle command it does not hold from the schedule
    tenant's install of the bundle as a proxy (routed to the worker that
    runs the bundle), registers nothing, and still fails a name that
    tenant's install does not have, or whose catalog holds no describe
    descriptor for it.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: the bundle registries' store
    - tests.fixtures.bundle_installs: install_bundle
    - motet.core.workers.schedule_tasks: _deserialize_scheduled
    - motet.core.bundles.installed_commands: installed_command_proxy

Usage:
    pytest tests/unit/core/workers/test_scheduled_bundle_command.py -q

Notes:
    - cred-reader is a hosted bundle: its catalog holds the command
      descriptor describe produced at publish (``hosted_descriptors``).
"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest

from motet.core.bundles.hosted_proxies import is_hosted_proxy
from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY
from motet.core.bundles.installed_commands import installed_command_proxy
from motet.core.commands.command_type_registry import command_type_registry
from motet.core.workers import schedule_tasks
from tests.fixtures.bundle_installs import install_bundle
from tests.fixtures.memory_redis import MemoryRedis

TICK = "cred-reader.tick"
TICK_SCHEMA = {"type": "object", "properties": {"counter": {"type": "string"}}}


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    redis = MemoryRedis()
    install_bundle(redis, "cred-reader", "v1", tenants=["globex"], hosted=True, catalog={
        "commands": [TICK],
        HOSTED_DESCRIPTORS_KEY: [{"kind": "command", "name": TICK, "description": "Count one scheduled run",
                                  "schema": TICK_SCHEMA}],
    })
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis)
    assert command_type_registry.get(TICK) is None
    return redis


def _transport(tenant_id: str, command_type: str = TICK) -> str:
    envelope: Dict[str, Any] = {
        "command_type": command_type, "command_id": "fire-1", "task_id": "task-1",
        "tenant_id": tenant_id, "principal_id": "globex-user", "project_id": "default", "conversation_id": "c1",
    }
    return json.dumps({"envelope": envelope, "payload": {"counter": "ticks1"}})


def test_a_tenant_bundle_command_fires_as_a_proxy_and_registers_nothing(catalog: MemoryRedis) -> None:
    command = schedule_tasks._deserialize_scheduled(_transport("globex"), TICK, "globex")
    assert command.get_command_type() == TICK
    assert is_hosted_proxy(type(command))
    assert command.distributed_context.tenant_id == "globex"
    assert command.distributed_context.principal_id == "globex-user"
    assert command.data.model_dump()["counter"] == "ticks1"
    assert command_type_registry.get(TICK) is None


def test_another_tenants_install_does_not_serve_the_name(catalog: MemoryRedis) -> None:
    assert installed_command_proxy("acme", TICK, catalog) is None
    with pytest.raises(ValueError, match="Unknown command type"):
        schedule_tasks._deserialize_scheduled(_transport("acme"), TICK, "acme")


def test_core_and_unlisted_names_get_no_proxy(catalog: MemoryRedis) -> None:
    assert installed_command_proxy("globex", "core.not_a_command", catalog) is None
    assert installed_command_proxy("globex", "cred-reader.not_listed", catalog) is None
    assert installed_command_proxy("globex", "cred-reader", catalog) is None
    assert installed_command_proxy("", TICK, catalog) is None


def test_a_catalog_without_describe_descriptors_serves_no_command(catalog: MemoryRedis) -> None:
    """Names from source are not descriptors: nothing describes that code, so nothing runs it."""
    install_bundle(catalog, "cred-reader", "v2", tenants=["initech"], catalog={
        "commands": [TICK]})
    assert installed_command_proxy("initech", TICK, catalog) is None
    with pytest.raises(ValueError, match="Unknown command type"):
        schedule_tasks._deserialize_scheduled(_transport("initech"), TICK, "initech")
