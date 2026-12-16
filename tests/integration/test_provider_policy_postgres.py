"""
Motet - Provider policy record integration tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    ``catalog.provider_policies`` on real Postgres: a policy written is read
    back as written, each write and delete moves the owner's
    ``provider_policy`` revision, the effective policy combines the default
    row and a tenant's, and the projection lands in Valkey at tenant
    revision plus default revision.

Dependencies:
    - Postgres at MOTET_POSTGRES_URL and Valkey at MOTET_REDIS_URL (the Docker test stack)
    - motet.core.models.provider_policy: PostgresProviderPolicyRecord, effective, projection

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_provider_policy_postgres.py -q

Notes:
    - Each test uses its own tenant id; the platform default row is shared,
      so the default test restores what it found.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("MOTET_POSTGRES_URL is not set (run in the Docker test stack)", allow_module_level=True)


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def record(monkeypatch: pytest.MonkeyPatch):
    from motet.core.models.provider_policy import PostgresProviderPolicyRecord
    from motet.core.records.postgres import PostgresPool

    pool = PostgresPool(PG, name="provider_policy_it")
    yield PostgresProviderPolicyRecord(pool)
    pool.close()


def test_a_policy_round_trips_and_moves_its_revision(record) -> None:
    from motet.core.models.provider_policy import Allowance, PolicyDocument, ProviderTerms

    tenant = f"pp-it-{uuid.uuid4().hex[:8]}"
    doc = PolicyDocument(providers={"openai": ProviderTerms(platform_fallback=False)},
                         allowance=Allowance(usd=25, period="once", on_exhausted="warn"), own_keys_only=["xai"])
    assert record.get(tenant) is None and record.revision(tenant) == 0
    record.put(tenant, doc, actor="it")
    assert record.get(tenant) == doc and record.revision(tenant) == 1
    assert record.delete(tenant) is True and record.get(tenant) is None and record.revision(tenant) == 2
    assert (tenant, 2) in record.revisions()


def test_the_effective_policy_and_its_projection(record) -> None:
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.models.provider_policy import (
        DEFAULT_OWNER, PolicyDocument, ProviderTerms, project_policy, projected_revision, record_effective,
        revision_key,
    )
    from motet.core.utils.redis_decode import redis_text

    tenant = f"pp-it-{uuid.uuid4().hex[:8]}"
    before = record.get(DEFAULT_OWNER)
    try:
        record.put(DEFAULT_OWNER, PolicyDocument(markup_pct=7), actor="it")
        record.put(tenant, PolicyDocument(default=ProviderTerms(platform_fallback=False)), actor="it")
        policy = record_effective(record, tenant)
        assert policy.markup_pct == 7.0 and not any(policy.fallback.values())
        redis = get_sync_redis_client("pp_it")
        assert project_policy(redis, record, tenant) is True
        assert int(redis_text(redis.get(revision_key(tenant)))) == projected_revision(record, tenant)
    finally:
        if before is not None:
            record.put(DEFAULT_OWNER, before, actor="it")
        else:
            record.delete(DEFAULT_OWNER)
        record.delete(tenant)
