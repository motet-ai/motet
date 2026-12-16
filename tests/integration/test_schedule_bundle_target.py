"""
Motet - Schedule Bundle Target Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    ``core.schedule`` against the stack's bundle registry (``PostgresBundleRecord``
    and its Valkey projection): a hosted bundle the platform publishes and
    installs for a tenant, which this process does not hold, is scheduled
    by its own command from the describe descriptors in its catalog; the
    fire's deserializer rebuilds it from the same install for that tenant
    and principal; data that does not fit the descriptor's schema is
    refused with the image's ``jsonschema``; after the tenant uninstalls
    the bundle a new schedule is refused by name and the old one's fire
    cannot build its target.
    The command finds the bundle that serves a name in the tenant's name
    index (``{tenant}:bundle_names``), which the platform writes after an
    owner's installs change; the fixture writes it the same way
    (``bundle_names.publish_indexes``) after the install and the uninstall.

Dependencies:
    - Postgres and Valkey from tests/docker-compose.test.yml
    - motet.core.bundles: bundle_record, bundle_registry, bundle_names (the tenant's name index)
    - motet.core.commands.builtin.schedule: ScheduleCommand
    - motet.core.workers.schedule_tasks: _deserialize_scheduled

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_schedule_bundle_target.py -q

Notes:
    - The schedule record is not written: ``ScheduledCommandManager.schedule_command``
      is captured, so the test needs no tenant KEK.
    - Valkey database 13 is shared with the bundle registry integration
      tests; the tenant is unique per test, and its rows and keys and the
      probe bundle's platform rows and keys are deleted afterwards.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any, Dict, Iterator, Tuple
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")
redis_lib = pytest.importorskip("redis")

from motet.core.bundles import bundle_names  # noqa: E402
from motet.core.bundles import bundle_record  # noqa: E402
from motet.core.bundles import bundle_registry as registry  # noqa: E402
from motet.core.bundles.hosted_proxies import is_hosted_proxy  # noqa: E402
from motet.core.commands.builtin.schedule import ScheduleCommand  # noqa: E402
from motet.core.commands.command_data_classes import ScheduleData  # noqa: E402
from motet.core.commands.command_type_registry import command_type_registry  # noqa: E402
from motet.core.commands.response_models import parse_command_envelope  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402
from motet.core.workers import schedule_tasks  # noqa: E402

BUNDLE = "sched-target-probe"
COMMAND = f"{BUNDLE}.tick"
TABLES = {"bundle_packages": "owner", "bundle_installs": "owner", "bundle_history": "owner",
          "bundle_names": "owner", "bundle_claims": "publisher", "bundle_publishers": "owner"}


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import seed_catalog, upgrade

    upgrade(PG)
    seed_catalog(PG)  # the platform tenant row, which owns the platform's registry


@pytest.fixture()
def tenant(monkeypatch: pytest.MonkeyPatch) -> Iterator[Tuple[str, Any]]:
    """A fresh tenant with the probe bundle installed (hosted) from the platform, and the Valkey holding it."""
    tenant_id = f"schedtgt{uuid.uuid4().hex[:8]}"
    pool = PostgresPool(PG, name="schedule-bundle-target-it")
    bundle_record.set_bundle_record(bundle_record.PostgresBundleRecord(pool))
    base = urlsplit(os.environ.get("MOTET_REDIS_URL", "redis://redis:6379/1"))
    valkey = redis_lib.Redis.from_url(urlunsplit(base._replace(path="/13")), decode_responses=True)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: valkey)
    valkey.sadd("motet:tenant:index", tenant_id)  # a tenant: installs read the tenant index
    version = f"v-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(PG, autocommit=True) as conn:  # a registry's owner is a tenant
        conn.execute("INSERT INTO catalog.tenants (tenant_id, name, status, description, created_at, updated_at) "
                     "VALUES (%s, %s, 'active', '', '', '')", (tenant_id, tenant_id))
    registry.publish_package(
        valkey, owner="platform", name=BUNDLE, bundle_version=version, artifact_bytes=None, mode=registry.MODE_HOT,
        catalog={"type": "tools", "namespace": BUNDLE, "commands": [COMMAND], "hosted_descriptors": [{
            "kind": "command", "name": COMMAND, "description": "Count one scheduled run",
            "schema": {"type": "object", "properties": {"counter": {"type": "string"}}, "required": ["counter"]}}]},
    )
    registry.install_package(valkey, tenant_id=tenant_id, publisher="platform", name=BUNDLE, bundle_version=version)
    bundle_names.publish_indexes(valkey, [tenant_id])  # what the platform writes after the tenant's installs change
    try:
        yield tenant_id, valkey
    finally:
        with psycopg.connect(PG, autocommit=True) as conn:
            for table, column in TABLES.items():
                conn.execute(f"DELETE FROM catalog.{table} WHERE {column} = ANY(%s)", ([tenant_id],))
            for table in ("bundle_packages", "bundle_history"):
                conn.execute(f"DELETE FROM catalog.{table} WHERE owner = 'platform' AND name = %s", (BUNDLE,))
            conn.execute("DELETE FROM catalog.revisions WHERE family = 'bundle' AND owner = %s", (tenant_id,))
            conn.execute("DELETE FROM catalog.tenants WHERE tenant_id = %s", (tenant_id,))
        for pattern in (f"*{tenant_id}*", f"*{BUNDLE}*"):
            for key in valkey.scan_iter(pattern):
                valkey.delete(key)
        bundle_record.set_bundle_record(None)
        pool.close()


def _schedule(tenant_id: str, target: str, data: Dict[str, Any]) -> Tuple[Any, Any]:
    """Run ``core.schedule``; its envelope and the target command it would store."""
    stored = []
    command = ScheduleCommand(
        task_id="t-int", tenant_id=tenant_id, principal_id="probe-user",
        data=ScheduleData(target_command_type=target, target_command_data=data, schedule_type="recurring",
                          interval_seconds=60, owner_bundle=BUNDLE),
    )
    with patch("motet.core.orchestration.scheduling.manager.ScheduledCommandManager.schedule_command",
               side_effect=lambda target_command, **_: stored.append(target_command) or "sched-int-1"):
        envelope = parse_command_envelope(command._do_execute({}))
    return envelope, (stored[0] if stored else None)


def _fire_transport(target: Any) -> str:
    """What the record keeps and the fire sends back: the context and the data as JSON."""
    context = target.distributed_context.model_dump(mode="json", exclude={"user_grant"})
    envelope = {**context, "command_type": COMMAND, "command_id": target.command_id, "project_id": "default"}
    return json.dumps({"envelope": envelope, "payload": target.data.model_dump(mode="json")})


def test_an_installed_hosted_bundle_is_scheduled_and_rebuilt_for_its_fire(tenant: Tuple[str, Any]) -> None:
    tenant_id, _valkey = tenant
    assert command_type_registry.get(COMMAND) is None
    envelope, target = _schedule(tenant_id, COMMAND, {"counter": "ticks"})
    assert envelope.status == "success", envelope.error
    assert envelope.data["target_command_type"] == COMMAND
    assert is_hosted_proxy(type(target)) and target.get_command_type() == COMMAND
    assert target.distributed_context.metadata["created_by_bundle"] == BUNDLE

    rebuilt = schedule_tasks._deserialize_scheduled(_fire_transport(target), COMMAND, tenant_id)
    assert rebuilt.get_command_type() == COMMAND
    assert (rebuilt.distributed_context.tenant_id, rebuilt.distributed_context.principal_id) == (tenant_id, "probe-user")
    assert rebuilt.data.model_dump()["counter"] == "ticks"


def test_bad_data_and_an_uninstalled_bundle_are_refused_by_name(tenant: Tuple[str, Any]) -> None:
    tenant_id, valkey = tenant
    envelope, target = _schedule(tenant_id, COMMAND, {"counter": 3})
    assert envelope.status != "success" and target is None
    assert "counter: 3 is not of type 'string'" in str(envelope.error)

    created, target = _schedule(tenant_id, COMMAND, {"counter": "ticks"})
    assert created.status == "success", created.error
    registry.remove_install(valkey, tenant_id, BUNDLE)
    bundle_names.publish_indexes(valkey, [tenant_id])
    bundle_names.invalidate(tenant_id)  # what a worker's bundle sync does on the registry-changed notice
    envelope, refused = _schedule(tenant_id, COMMAND, {"counter": "ticks"})
    assert envelope.status != "success" and refused is None
    assert f"Cannot schedule {BUNDLE}.tick: no bundle tenant '{tenant_id}' installed serves it" in str(envelope.error)
    with pytest.raises(ValueError, match="Unknown command type"):
        schedule_tasks._deserialize_scheduled(_fire_transport(target), COMMAND, tenant_id)
