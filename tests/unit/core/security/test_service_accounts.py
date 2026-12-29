"""
Motet - Service account token tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Creation, verification, revocation and listing of service account
    tokens against an in-memory Redis (``MemoryRedis``) and the per-test
    in-memory record. Pins that the token appears nowhere after creation:
    the record, key names, the metadata ``id`` and listings carry the
    reference (``sah_*``), and a reference never authenticates. The record
    is the source: a lost Valkey loses no account and revives no revoked
    one, and verification stays in Valkey once the copy is filled. An
    account is ``deploy`` scope and 90 days unless asked otherwise, 365
    days at most; a stored row without a scope is refused.

Dependencies:
    - tests.fixtures.memory_redis: in-memory Redis with TTLs and SCAN
    - tests.fixtures.memory_catalog: the record (installed by the unit conftest)
    - motet.core.security.service_accounts: the manager under test

Usage:
    pytest tests/unit/core/security/test_service_accounts.py -q

Notes:
    - The client decodes responses, like the runtime's sync client.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.fixtures.memory_redis import MemoryRedis

from motet.core.security.service_accounts import (
    REF_PREFIX,
    ServiceAccountManager,
    scope_allows,
    token_ref,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def redis():
    return MemoryRedis()


@pytest.fixture
def sa(redis) -> ServiceAccountManager:
    return ServiceAccountManager(redis)


def _create(sa: ServiceAccountManager, name: str = "ci-pipeline", tenant: str = "acme-corp", **kwargs) -> str:
    return sa.create_service_account(
        name=name, tenant_id=tenant, project_id="production", roles=["admin", "ci"],
        created_by="alice@acme.com", **kwargs,
    )


def _everything(redis) -> str:
    """Every key name, hash field, string and set member in the store, as one string."""
    parts = []
    for key in redis.scan_iter("*"):
        parts.append(key)
        kind = redis.type(key)
        if kind == "hash":
            parts += [f"{k}={v}" for k, v in redis.hgetall(key).items()]
        elif kind == "string":
            parts.append(redis.get(key) or "")
        elif kind == "set":
            parts += list(redis.smembers(key))
    return "\n".join(parts)


def _everything_stored(redis, record) -> str:
    """Everything in Valkey and in the record, as one string."""
    rows = [json.dumps({"ref": r.ref, "tenant": r.tenant_id, "fields": r.fields}) for r in record.rows.values()]
    return _everything(redis) + "\n" + "\n".join(rows)


def test_create_stores_the_reference_and_never_the_token(sa, redis, memory_service_account_record) -> None:
    token = _create(sa, facade_mode="passthrough", allowed_models=["openai/gpt-4o-mini"])
    assert token.startswith("sa_") and "ci-pipeline" in token
    ref = token_ref(token)
    assert ref.startswith(REF_PREFIX) and len(ref) == len(REF_PREFIX) + 32
    row = memory_service_account_record.rows[ref]
    assert row.tenant_id == "acme-corp" and row.project_id == "production" and row.fields["id"] == ref
    assert "last_used_at" not in row.fields
    assert not redis.exists(f"motet:auth:service_account_row:{ref}")  # the copy fills on first read
    assert sa.verify_service_account(token) is not None
    assert redis.hget(f"motet:auth:service_account_row:{ref}", "id") == ref
    assert redis.get(f"motet:auth:service_account:{ref}") == "acme-corp"
    assert 0 < redis.ttl(f"motet:auth:service_account_row:{ref}") <= 3600  # the backstop
    assert token not in _everything_stored(redis, memory_service_account_record)


class _NoWrites(MemoryRedis):
    """A Valkey that refuses every write, as one with a full disk does."""

    def pipeline(self, *args, **kwargs):
        raise ConnectionError("MISCONF: no write is taken")


def test_a_create_valkey_refuses_leaves_no_live_row(memory_service_account_record, monkeypatch) -> None:
    from motet.core.records import cache as records_cache

    monkeypatch.setattr(records_cache, "worker_sleep", lambda _seconds: None)
    sa = ServiceAccountManager(_NoWrites())
    with pytest.raises(RuntimeError, match="nothing was kept"):
        _create(sa)
    rows = list(memory_service_account_record.rows.values())
    assert len(rows) == 1 and rows[0].revoked_at is not None and not rows[0].live()
    assert memory_service_account_record.list_active("acme-corp", None) == []


def test_discard_created_revokes_the_row_and_the_token_stops_working(sa, memory_service_account_record) -> None:
    token = _create(sa)
    assert sa.verify_service_account(token) is not None
    assert sa.discard_created(token) is True
    assert sa.verify_service_account(token) is None
    assert not memory_service_account_record.rows[token_ref(token)].live()


def test_create_validation(sa) -> None:
    for kwargs in ({"name": ""}, {"name": "  "}, {"tenant": ""}):
        with pytest.raises(ValueError):
            _create(sa, **kwargs)
    with pytest.raises(ValueError):
        sa.create_service_account(name="x", tenant_id="t", project_id="", roles=[], created_by="a")


def test_verify_authenticates_the_token_and_reports_the_reference(sa, redis, memory_service_account_record) -> None:
    token = _create(sa, force_thinking=True, force_thinking_effort="high", agent_id="cursor.backend")
    meta = sa.verify_service_account(token)
    assert meta is not None
    assert meta.id == token_ref(token)
    assert meta.tenant_id == "acme-corp" and meta.roles == ["admin", "ci"]
    assert meta.force_thinking is True and meta.force_thinking_effort == "high" and meta.agent_id == "cursor.backend"
    assert meta.last_used_at is not None
    assert redis.get(f"motet:auth:service_account_used:{meta.id}")  # Valkey only
    reads = memory_service_account_record.calls["get"]
    assert sa.verify_service_account(token) is not None
    assert memory_service_account_record.calls["get"] == reads  # the second verify stays in Valkey


def test_a_reference_never_authenticates(sa) -> None:
    token = _create(sa)
    ref = token_ref(token)
    assert sa.verify_service_account(ref) is None
    assert sa.verify_service_account("sa_not_a_token") is None
    assert sa.verify_service_account("") is None
    assert sa.verify_service_account("jwt.like.token") is None
    # Management may read by reference, and that does not count as a use.
    meta = sa.get_service_account(ref)
    assert meta is not None and meta.id == ref and meta.last_used_at is None


def test_expired_token_is_refused(sa, redis, memory_service_account_record) -> None:
    import dataclasses

    token = _create(sa)
    ref = token_ref(token)
    past = datetime.now(timezone.utc) - timedelta(days=1)
    memory_service_account_record.rows[ref] = dataclasses.replace(memory_service_account_record.rows[ref], expires_at=past)
    assert sa.verify_service_account(token) is None
    assert sa.get_service_account(ref) is None
    # A cached copy past its expiry is refused too.
    fresh = _create(sa, name="fresh")
    assert sa.verify_service_account(fresh) is not None
    redis.hset(f"motet:auth:service_account_row:{token_ref(fresh)}", "expires_at",
               (datetime.utcnow() - timedelta(days=1)).isoformat())
    assert sa.verify_service_account(fresh) is None


def test_an_unknown_token_is_answered_from_valkey_after_its_first_lookup(sa, redis, memory_service_account_record) -> None:
    unknown = "sa_20261003_nothing_here"
    assert sa.verify_service_account(unknown) is None
    reads = memory_service_account_record.calls["get"]
    assert sa.verify_service_account(unknown) is None
    assert memory_service_account_record.calls["get"] == reads
    assert redis.get(f"motet:auth:service_account:{token_ref(unknown)}") == "-"


def test_revoke_by_reference_or_token(sa, redis, memory_service_account_record) -> None:
    first, second = _create(sa, name="one"), _create(sa, name="two")
    assert sa.verify_service_account(first) is not None  # cached
    assert sa.revoke_service_account(token_ref(first)) is True
    assert sa.verify_service_account(first) is None
    assert sa.revoke_service_account(second) is True
    assert sa.verify_service_account(second) is None
    assert memory_service_account_record.rows[token_ref(first)].revoked_at is not None
    assert memory_service_account_record.rows[token_ref(second)].revoked_at is not None
    assert sa.revoke_service_account(token_ref(first)) is False
    assert sa.revoke_service_account("sah_" + "0" * 32) is False
    assert first not in _everything_stored(redis, memory_service_account_record)
    assert second not in _everything_stored(redis, memory_service_account_record)


def test_a_revocation_survives_the_loss_of_valkey(sa, redis) -> None:
    token = _create(sa)
    assert sa.verify_service_account(token) is not None
    assert sa.revoke_service_account(token) is True
    redis._data.clear()
    redis._expires.clear()
    assert sa.verify_service_account(token) is None


def test_every_account_is_still_verifiable_after_the_loss_of_valkey(sa, redis) -> None:
    tokens = [_create(sa, name=f"n{i}", tenant=t) for i, t in enumerate(("acme-corp", "acme-corp", "globex"))]
    for token in tokens:
        assert sa.verify_service_account(token) is not None
    redis._data.clear()
    redis._expires.clear()
    for token in tokens:
        assert sa.verify_service_account(token) is not None


def test_a_token_from_another_tenant_is_refused_when_a_tenant_is_named(sa) -> None:
    token = _create(sa, tenant="globex")
    assert sa.verify_service_account(token, tenant_id="acme-corp") is None
    assert sa.verify_service_account(token, tenant_id="globex") is not None
    assert sa.verify_service_account(token, tenant_id="acme-corp") is None  # from the cached copy too


def test_list_returns_references_filtered_by_tenant_and_project(sa, redis) -> None:
    a = _create(sa, name="a", tenant="acme-corp")
    b = _create(sa, name="b", tenant="acme-corp")
    c = _create(sa, name="c", tenant="globex")
    assert sa.verify_service_account(a) is not None
    assert {m.id for m in sa.list_service_accounts()} == {token_ref(a), token_ref(b), token_ref(c)}
    assert {m.id for m in sa.list_service_accounts(tenant_id="acme-corp")} == {token_ref(a), token_ref(b)}
    assert sa.list_service_accounts(tenant_id="acme-corp", project_id="staging") == []
    used = {m.id: m.last_used_at for m in sa.list_service_accounts()}
    assert used[token_ref(a)] is not None and used[token_ref(b)] is None
    listed = json.dumps([m.model_dump(mode="json") for m in sa.list_service_accounts()])
    for token in (a, b, c):
        assert token not in listed


def test_revoked_accounts_are_not_listed(sa) -> None:
    keep, drop = _create(sa, name="keep"), _create(sa, name="drop")
    assert sa.revoke_service_account(drop) is True
    assert {m.id for m in sa.list_service_accounts()} == {token_ref(keep)}


def test_an_account_is_deploy_scope_and_90_days_unless_asked(sa) -> None:
    meta = sa.verify_service_account(_create(sa))
    assert meta.scope == "deploy"
    assert timedelta(days=89, hours=23) < meta.expires_at - meta.created_at <= timedelta(days=90)
    longest = sa.verify_service_account(_create(sa, name="api", scope="api", expires_days=365))
    assert longest.scope == "api" and longest.expires_at - longest.created_at == timedelta(days=365)


@pytest.mark.parametrize("kwargs", [{"scope": "admin"}, {"scope": ""}, {"expires_days": 366}, {"expires_days": 0}])
def test_an_unknown_scope_or_a_lifetime_past_365_days_is_refused(sa, kwargs) -> None:
    with pytest.raises(ValueError):
        _create(sa, **kwargs)


def test_a_stored_account_without_a_scope_is_refused(sa, redis, memory_service_account_record) -> None:
    token = _create(sa)
    row = memory_service_account_record.rows[token_ref(token)]
    row.fields.pop("scope")
    assert sa.verify_service_account(token) is None


@pytest.mark.parametrize("scope, path, allowed", [
    ("deploy", "/api/v1/deploy", True), ("deploy", "/api/v1/deploy/", True),
    ("deploy", "/api/v1/deploy/acme.tools/install", True), ("deploy", "/api/v1/identity/me", True),
    ("deploy", "/api/v1/deployx", False), ("deploy", "/api/v1/chat", False), ("deploy", "/v1/chat/completions", False),
    ("deploy", "/api/v1/identity/organizations", False),
    ("api", "/api/v1/chat", True), ("unknown", "/api/v1/deploy", False),
])
def test_scope_allows(scope, path, allowed) -> None:
    assert scope_allows(scope, path) is allowed


@pytest.mark.parametrize("scope, method, path, allowed", [
    ("cost", "GET", "/api/v1/cost/people", True), ("cost", "GET", "/api/v1/cost/summary/by_principal", True),
    ("cost", "GET", "/api/v1/cost/conversation/c1", True), ("cost", "GET", "/api/v1/identity/me", True),
    ("cost", "PUT", "/api/v1/cost/budget", False), ("cost", "GET", "/api/v1/costly", False),
    ("cost", "GET", "/api/v1/cost", False), ("cost", "GET", "/api/v1/people", False),
    ("cost", "POST", "/api/v1/chat", False), ("cost", "POST", "/api/v1/privacy/people/ada/delete-all", False),
    ("cost", "GET", "/api/v1/deploy/packages", False),
    ("erase", "POST", "/api/v1/privacy/people/idp:portal:u1/delete-all", True),
    ("erase", "POST", "/api/v1/privacy/people/ada/delete-all/", True), ("erase", "GET", "/api/v1/identity/me", True),
    ("erase", "GET", "/api/v1/privacy/people/ada/delete-all", False),
    ("erase", "POST", "/api/v1/privacy/people/ada/extra/delete-all", False),
    ("erase", "POST", "/api/v1/privacy/people//delete-all", False),
    ("erase", "GET", "/api/v1/privacy/retention", False), ("erase", "POST", "/api/v1/identity/me", False),
    ("erase", "GET", "/api/v1/cost/people", False), ("erase", "POST", "/api/v1/service-accounts", False),
    ("erase", "DELETE", "/api/v1/tenants/acme", False),
    ("deploy", "POST", "/api/v1/deploy/upload", True), ("api", "DELETE", "/api/v1/anything", True),
])
def test_a_narrow_scope_reaches_its_routes_by_method_and_nothing_else(scope, method, path, allowed) -> None:
    assert scope_allows(scope, path, method) is allowed

