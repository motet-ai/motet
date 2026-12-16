"""
Motet - User grant revocations: disabled principals and revoked grants

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Pins the revocation store and the places that honour it: a disabled
    principal gets no mint, no refresh, no resume re-mint and no resolve on
    its behalf; a revoked grant is refused at the exchange and the resolve
    until it would have expired; the denylist entry expires with the grant;
    a store that cannot be read refuses rather than passes.

Dependencies:
    - motet.core.security.user_grant_revocations, user_grant_dispatch, user_grant_check
    - tests.fixtures.memory_redis.MemoryRedis (the store in memory)

Usage:
    pytest tests/unit/core/security/test_user_grant_revocations.py -q
"""

from __future__ import annotations

import time

import pytest

from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.security import user_grant_check as check
from motet.core.security import user_grant_dispatch as dispatch
from motet.core.security import user_grant_revocations as rev
from motet.core.security.user_grants import GrantKeyRing, mint_user_grant, verify_user_grant
from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

pytestmark = pytest.mark.unit


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    memory = mark_records_whole(MemoryRedis())
    monkeypatch.setattr(rev, "_redis", lambda: memory)
    return memory


@pytest.fixture()
def ring(monkeypatch: pytest.MonkeyPatch) -> GrantKeyRing:
    ring = GrantKeyRing.generate()
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_key_ring", lambda **_k: ring)
    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", lambda: ring.jwks())
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "enforce")
    return ring


def _command():
    return tool_execution(task_id="t1", tenant_id="acme", principal_id="u1",
                          data=ToolExecutionData(tool_name="core.current_time", parameters={}))


def test_a_disabled_principal_is_refused_until_enabled(store, ring) -> None:
    claims = verify_user_grant(mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r"), ring.jwks())
    assert rev.refusal_for(claims) is None
    assert rev.disable_principal("acme", "u1") is True
    assert rev.disable_principal("acme", "u1") is False  # already disabled: nothing changed
    assert rev.refusal_for(claims) == "principal_disabled" and rev.disabled_principals("acme") == ["u1"]
    assert rev.principal_refusal("globex", "u1") is None  # per tenant
    assert rev.enable_principal("acme", "u1") is True
    assert rev.enable_principal("acme", "u1") is False  # was not disabled
    assert rev.refusal_for(claims) is None


def test_a_revoked_grant_is_denied_until_it_would_have_expired(store, ring) -> None:
    grant = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r")
    claims = verify_user_grant(grant, ring.jwks())
    rev.revoke_grant("acme", claims.jti, claims.expires_at)
    assert rev.refusal_for(claims) == "grant_revoked"
    ttl = store.ttl(f"acme:user_grants:revoked:{claims.jti}")
    assert claims.expires_at - time.time() < ttl <= claims.expires_at - time.time() + 121
    rev.revoke_grant("acme", "old-jti", time.time() - 3600)  # already dead: nothing written
    assert not store.exists("acme:user_grants:revoked:old-jti")


def test_a_store_that_cannot_be_read_refuses(monkeypatch, ring) -> None:
    def _down():
        raise ConnectionError("valkey down")

    monkeypatch.setattr(rev, "_redis", _down)
    claims = verify_user_grant(mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r"), ring.jwks())
    assert rev.refusal_for(claims) == "revocation_unknown"
    assert rev.principal_refusal("acme", "u1") == "revocation_unknown"


def test_a_disabled_principal_gets_no_mint_no_refresh_and_no_resolve(store, ring) -> None:
    rev.disable_principal("acme", "u1")
    command = _command()
    assert dispatch.mint_for(command) is False and command.distributed_context.user_grant is None
    old = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r", now=time.time() - 14 * 60)
    command.distributed_context.user_grant = old
    dispatch.refresh_if_due(command)
    assert command.distributed_context.user_grant == old
    live = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r").reveal()
    assert check.check_resolve_grant(live, tenant_id="acme", principal_id="u1", lease_hash=None,
                                     credential_key="google_oauth_token", seat_id="core_w1") == "user grant refused: principal_disabled"
