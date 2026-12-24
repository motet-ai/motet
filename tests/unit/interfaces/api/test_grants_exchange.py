"""
Motet - User grants API: the seat exchange

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Pins POST /api/v1/grants/exchange: only a seat lease authenticates; a
    seat gets a fresh grant with the same claims for a grant this platform
    signed, for its own tenant, bound to its own lease when bound at all;
    a forged, foreign-tenant, other-seat or service grant is refused; a
    bundle seat exchanges only a grant narrowed to its bundle and bound to
    it, never one it found for another seat; a grant bound to another seat
    moves only with a resume enqueued to the presenting seat; the endpoint
    is absent while grants are off.

Dependencies:
    - motet.interfaces.api.v1.grants, motet.interfaces.api.shared.auth
    - motet.core.distributed.seats.registry (leases), motet.core.security.user_grants

Usage:
    pytest tests/unit/interfaces/api/test_grants_exchange.py -q
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Optional

import pytest
from fastapi import HTTPException

from motet.core.distributed.seats import registry as sr
from motet.core.security.user_grants import GrantKeyRing, lease_confirmation, mint_user_grant, verify_user_grant
from motet.interfaces.api.shared.auth import get_seat_lease_principal
from motet.interfaces.api.v1 import grants as grants_api

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _revocations(monkeypatch: pytest.MonkeyPatch):
    """The revocation store in memory (the platform reads it in Valkey)."""
    from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr("motet.core.security.user_grant_revocations._redis", lambda: store)
    return store


def _request(token: Optional[str]) -> SimpleNamespace:
    return SimpleNamespace(headers={"authorization": f"Bearer {token}"} if token else {}, query_params={})


@pytest.fixture()
def ring(monkeypatch: pytest.MonkeyPatch) -> GrantKeyRing:
    ring = GrantKeyRing.generate()
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_key_ring", lambda **_k: ring)
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.user_grant_mode", lambda *_a: "log")
    return ring


@pytest.fixture()
def registry():
    registry = sr.SeatRegistry(sr.MemorySeatStore())
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="h1")
    sr.set_seat_registry(registry)
    yield registry
    sr.set_seat_registry(None)


async def _exchange(registry, seat: str, grant) -> grants_api.GrantExchangeResponse:
    principal = await get_seat_lease_principal(_request(registry.issue_lease(seat)))
    return await grants_api.exchange_grant(grants_api.GrantExchangeRequest(grant=grant.reveal()), principal)


@pytest.mark.asyncio
async def test_a_seat_gets_a_fresh_grant_with_the_same_claims(ring, registry) -> None:
    held = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1", roles=["user"])
    answer = await _exchange(registry, "core_w1", held)
    fresh = verify_user_grant(answer.grant, ring.jwks())
    old = verify_user_grant(held, ring.jwks())
    assert (fresh.tenant_id, fresh.principal_id, fresh.root, fresh.roles) == ("acme", "u1", "r1", ["user"])
    assert fresh.jti != old.jti and answer.expires_at == fresh.expires_at


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["forged", "other_tenant", "other_seat", "service"])
async def test_a_grant_the_seat_should_not_have_is_refused(ring, registry, case) -> None:
    signer = GrantKeyRing.generate() if case == "forged" else ring
    kwargs = {"tenant_id": "globex" if case == "other_tenant" else "acme", "principal_id": "u1", "root": "r1"}
    if case == "other_seat":
        kwargs["cnf"] = lease_confirmation(registry.issue_lease("core_w2"))
    if case == "service":
        kwargs.update(principal_id="service:acme", service=True)
    with pytest.raises(HTTPException) as err:
        await _exchange(registry, "core_w1", mint_user_grant(signer, **kwargs))
    assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_a_bound_grant_refreshes_for_its_own_seat(ring, registry) -> None:
    token = registry.issue_lease("core_w1")
    held = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1", cnf=lease_confirmation(token))
    principal = await get_seat_lease_principal(_request(token))
    answer = await grants_api.exchange_grant(grants_api.GrantExchangeRequest(grant=held.reveal()), principal)
    assert verify_user_grant(answer.grant, ring.jwks(), cnf=lease_confirmation(token)).cnf == lease_confirmation(token)


@pytest.mark.asyncio
async def test_only_a_seat_lease_authenticates(registry) -> None:
    for token in (None, "dev_device_token", "eyJ.user.jwt"):
        with pytest.raises(HTTPException) as err:
            await get_seat_lease_principal(_request(token))
        assert err.value.status_code == 401


@pytest.mark.asyncio
async def test_the_exchange_is_absent_while_grants_are_off(ring, registry, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.user_grant_mode", lambda *_a: "off")
    with pytest.raises(HTTPException) as err:
        await _exchange(registry, "core_w1", mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1"))
    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_an_expired_grant_is_re_minted_only_for_a_live_suspend_journal(ring, registry, monkeypatch) -> None:
    import json
    import time

    expired = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="cmd-9", now=time.time() - 3600)
    node = {"status": "resuming", "transport": json.dumps({"envelope": {"tenant_id": "acme", "principal_id": "u1"}})}
    monkeypatch.setattr("motet.core.commands.continuation.load_node",
                        lambda cid, tenant=None: node if (cid, tenant) == ("cmd-9", "acme") else None)
    principal = await get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    with pytest.raises(HTTPException) as err:  # expired, no resume named: refused
        await grants_api.exchange_grant(grants_api.GrantExchangeRequest(grant=expired.reveal()), principal)
    assert err.value.status_code == 403
    answer = await grants_api.exchange_grant(
        grants_api.GrantExchangeRequest(grant=expired.reveal(), resume_command_id="cmd-9"), principal)
    assert verify_user_grant(answer.grant, ring.jwks()).root == "cmd-9"
    with pytest.raises(HTTPException) as err:  # a command with no live journal
        await grants_api.exchange_grant(
            grants_api.GrantExchangeRequest(grant=expired.reveal(), resume_command_id="cmd-other"), principal)
    assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_an_admin_disables_a_principal_and_its_grants_stop_renewing(ring, registry, _revocations) -> None:
    from motet.core.types import Principal

    admin = Principal(id="admin-1", roles=["tenant-admin"], tenant_id="acme")
    user = Principal(id="user-9", roles=["user"], tenant_id="acme")
    with pytest.raises(HTTPException) as err:
        await grants_api.disable_principal("u1", tenant_id=None, principal=user)
    assert err.value.status_code == 403
    with pytest.raises(HTTPException) as err:  # a tenant admin acts for its own tenant only
        await grants_api.disable_principal("u1", tenant_id="globex", principal=admin)
    assert err.value.status_code == 403
    platform_admin = Principal(id="root", roles=["motet-admin"], tenant_id="operator")
    elsewhere = await grants_api.disable_principal("u1", tenant_id="globex", principal=platform_admin)
    assert elsewhere.tenant_id == "globex"
    await grants_api.enable_principal("u1", tenant_id="globex", principal=platform_admin)
    state = await grants_api.disable_principal("u1", tenant_id=None, principal=admin)
    assert (state.tenant_id, state.principal_id, state.disabled) == ("acme", "u1", True)
    assert (await grants_api.list_disabled_principals(tenant_id=None, principal=admin)).principals == ["u1"]
    held = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1")
    with pytest.raises(HTTPException) as err:
        await _exchange(registry, "core_w1", held)
    assert err.value.status_code == 403 and "principal_disabled" in err.value.detail
    await grants_api.enable_principal("u1", tenant_id=None, principal=admin)
    assert (await _exchange(registry, "core_w1", held)).grant


@pytest.mark.asyncio
async def test_disabling_and_enabling_write_the_cut_off_the_api_reads_for_a_providers_token(
        _revocations, memory_records) -> None:
    from motet.core.records.postgres import RecordError
    from motet.core.security.principal_cutoffs import REFUSAL_DISABLED, REFUSAL_REVOKED, token_refusal
    from motet.core.types import Principal

    admin = Principal(id="admin-1", roles=["tenant-admin"], tenant_id="acme")
    person = "idp:portal:user-1"
    await grants_api.disable_principal(person, tenant_id=None, principal=admin)
    assert token_refusal("acme", person, issued_at=time.time()) == REFUSAL_DISABLED
    await grants_api.enable_principal(person, tenant_id=None, principal=admin)
    assert token_refusal("acme", person, issued_at=time.time() - 60) == REFUSAL_REVOKED
    # A record that cannot be written is the caller's to retry; commands have stopped by then.
    memory_records["principal_cutoffs"].fail = RecordError("catalog down")
    with pytest.raises(HTTPException) as err:
        await grants_api.disable_principal(person, tenant_id=None, principal=admin)
    assert err.value.status_code == 503
    assert (await grants_api.list_disabled_principals(tenant_id=None, principal=admin)).principals == [person]
    # Nobody disables themself: an admin who did could not sign in to undo it.
    memory_records["principal_cutoffs"].fail = None
    with pytest.raises(HTTPException) as err:
        await grants_api.disable_principal("admin-1", tenant_id=None, principal=admin)
    assert err.value.status_code == 400 and "yourself" in err.value.detail
    assert token_refusal("acme", "admin-1", issued_at=time.time()) is None


@pytest.mark.asyncio
async def test_signing_a_person_out_revokes_their_tokens_and_ends_the_sign_ins_the_stack_holds(
        _revocations, memory_records, monkeypatch) -> None:
    from motet.core.records.postgres import RecordError
    from motet.core.security import sign_in_sessions
    from motet.core.security.principal_cutoffs import REFUSAL_REVOKED, token_refusal
    from motet.core.types import Principal
    from motet.interfaces.api.v1 import auth as auth_api
    from tests.fixtures.memory_redis import MemoryRedis

    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", "unit-test-master-key-0123456789abcdef")
    sign_ins = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: sign_ins)
    known = {"u1": True, "idp:portal:user-1": True, "typo": False}
    monkeypatch.setattr(grants_api, "_seen", lambda tenant_id, principal_id: known.get(principal_id))
    ended_at_provider: list = []

    async def _end(cfg, refresh_tokens):
        ended_at_provider.append(sorted(refresh_tokens))

    monkeypatch.setattr(auth_api, "_end_at_identity_provider", _end)
    browser = sign_in_sessions.start(sign_ins, "u1", "sid-1", "rt-browser", ttl_seconds=1800)
    cli = sign_in_sessions.start(sign_ins, "u1", "sid-2", "rt-cli", ttl_seconds=1800)
    other = sign_in_sessions.start(sign_ins, "u2", "sid-9", "rt-other", ttl_seconds=1800)
    admin = Principal(id="admin-1", roles=["tenant-admin"], tenant_id="acme")
    with pytest.raises(HTTPException) as err:
        await grants_api.sign_out_principal("u1", tenant_id=None, principal=Principal(id="u9", roles=["user"],
                                                                                      tenant_id="acme"))
    assert err.value.status_code == 403

    out = await grants_api.sign_out_principal("u1", tenant_id=None, principal=admin)
    assert (out.tenant_id, out.principal_id, out.signed_out, out.sessions_ended, out.seen) == (
        "acme", "u1", True, 2, True)
    assert token_refusal("acme", "u1", issued_at=time.time() - 60) == REFUSAL_REVOKED
    assert (await grants_api.list_disabled_principals(tenant_id=None, principal=admin)).principals == []
    for handle in (browser, cli):
        with pytest.raises(sign_in_sessions.SignInEnded):
            sign_in_sessions.claim(sign_ins, handle)
    assert sign_in_sessions.claim(sign_ins, other).idp_refresh_token == "rt-other"
    assert ended_at_provider == [["rt-browser", "rt-cli"]]

    # A person an identity provider of the organization signs in has no sign-in here: their tokens are revoked.
    theirs = await grants_api.sign_out_principal("idp:portal:user-1", tenant_id=None, principal=admin)
    assert (theirs.signed_out, theirs.sessions_ended) == (True, 0)
    assert token_refusal("acme", "idp:portal:user-1", issued_at=time.time() - 60) == REFUSAL_REVOKED
    # An id the organization has never seen ends nobody's sign-in, whoever holds that id elsewhere.
    sign_in_sessions.start(sign_ins, "typo", "sid-3", "rt-elsewhere", ttl_seconds=1800)
    unknown = await grants_api.sign_out_principal("typo", tenant_id=None, principal=admin)
    assert (unknown.signed_out, unknown.sessions_ended, unknown.seen) == (True, 0, False)
    assert len(ended_at_provider) == 2 and ended_at_provider[1] == []
    # A stamp that cannot be written ends nothing.
    again = sign_in_sessions.start(sign_ins, "u1", "sid-4", "rt-again", ttl_seconds=1800)
    memory_records["principal_cutoffs"].fail = RecordError("catalog down")
    with pytest.raises(HTTPException) as err:
        await grants_api.sign_out_principal("u1", tenant_id=None, principal=admin)
    assert err.value.status_code == 503
    assert sign_in_sessions.claim(sign_ins, again).idp_refresh_token == "rt-again"


@pytest.mark.asyncio
async def test_disabling_says_whether_the_directory_has_the_principal_and_whether_anything_changed(
        ring, registry, _revocations, monkeypatch) -> None:
    """Any id is disabled (someone already removed can be cut off); the answer says when the id is unknown."""
    from motet.core.security import principal_directory as directory
    from motet.core.types import Principal

    class _Directory(directory.PrincipalDirectory):
        broken = False

        def lookup(self, tenant_ids, principal_ids):
            if self.broken:
                raise RuntimeError("catalog down")
            assert list(tenant_ids) == ["acme"]
            return {i: directory.PrincipalEntry(tenant_id="acme", principal_id=i) for i in principal_ids if i == "u1"}

    admin = Principal(id="admin-1", roles=["tenant-admin"], tenant_id="acme")
    fake = _Directory()
    directory.set_principal_directory(fake)
    try:
        monkeypatch.setenv(directory.CATALOG_DATABASE_URL_ENV, "postgresql://catalog")
        known = await grants_api.disable_principal("u1", tenant_id=None, principal=admin)
        assert (known.disabled, known.changed, known.seen) == (True, True, True)
        again = await grants_api.disable_principal("u1", tenant_id=None, principal=admin)
        assert (again.disabled, again.changed) == (True, False)

        typo = await grants_api.disable_principal("u-typo", tenant_id=None, principal=admin)
        assert (typo.disabled, typo.changed, typo.seen) == (True, True, False)
        assert (await grants_api.list_disabled_principals(tenant_id=None, principal=admin)).principals == ["u-typo", "u1"]

        undone = await grants_api.enable_principal("u-typo", tenant_id=None, principal=admin)
        assert (undone.disabled, undone.changed) == (False, True)
        nothing = await grants_api.enable_principal("u-typo", tenant_id=None, principal=admin)
        assert (nothing.disabled, nothing.changed) == (False, False)

        fake.broken = True  # the directory cannot say: the principal is disabled, and seen is unknown
        assert (await grants_api.disable_principal("u2", tenant_id=None, principal=admin)).seen is None
        monkeypatch.delenv(directory.CATALOG_DATABASE_URL_ENV)
        fake.broken = False
        assert (await grants_api.disable_principal("u3", tenant_id=None, principal=admin)).seen is None
    finally:
        directory.set_principal_directory(None)


@pytest.mark.asyncio
async def test_an_admin_revokes_one_grant_by_its_jti(ring, registry) -> None:
    from motet.core.types import Principal

    admin = Principal(id="admin-1", roles=["tenant-admin"], tenant_id="acme")
    held = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1")
    jti = verify_user_grant(held, ring.jwks()).jti
    assert (await grants_api.revoke_grant(grants_api.GrantRevokeRequest(jti=jti), tenant_id=None, principal=admin)).jti == jti
    with pytest.raises(HTTPException) as err:
        await _exchange(registry, "core_w1", held)
    assert "grant_revoked" in err.value.detail
    other = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1")
    assert (await _exchange(registry, "core_w1", other)).grant  # only that grant


@pytest.mark.asyncio
async def test_a_seat_sending_to_a_bundle_seat_gets_a_grant_narrowed_and_bound_to_it(ring, registry) -> None:
    registry.record_start("bundle_sales", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    registry.record_start("bundle_crm", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "crm"})
    bundle_lease = registry.issue_lease("bundle_sales")
    principal = await get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    held = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1")
    answer = await grants_api.exchange_grant(
        grants_api.GrantExchangeRequest(grant=held.reveal(), target_seat_id="bundle_sales"), principal)
    fresh = verify_user_grant(answer.grant, ring.jwks(), cnf=lease_confirmation(bundle_lease))
    assert fresh.bundle == "sales" and fresh.cnf == lease_confirmation(bundle_lease)
    # From the bundle seat, the narrowed grant never becomes one for another bundle.
    from_bundle = await get_seat_lease_principal(_request(bundle_lease))
    with pytest.raises(HTTPException) as err:
        await grants_api.exchange_grant(
            grants_api.GrantExchangeRequest(grant=answer.grant, target_seat_id="bundle_crm"), from_bundle)
    assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_a_bundle_seat_exchanges_only_its_own_narrowed_bound_grants(ring, registry) -> None:
    """Bundle code can read its tenant's other commands: a grant found there is not one it may exchange."""
    registry.record_start("bundle_sales", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    token = registry.issue_lease("bundle_sales")
    principal = await get_seat_lease_principal(_request(token))
    bound = lease_confirmation(token)

    async def exchange(target: Optional[str] = None, **grant):
        held = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1", **grant)
        body = grants_api.GrantExchangeRequest(grant=held.reveal(), **({"target_seat_id": target} if target else {}))
        return await grants_api.exchange_grant(body, principal)

    # Its own grant (narrowed to its bundle, bound to it) refreshes and re-binds onward, keeping the narrowing.
    fresh = verify_user_grant((await exchange(bundle="sales", cnf=bound)).grant, ring.jwks(), cnf=bound)
    assert (fresh.bundle, fresh.cnf) == ("sales", bound)
    onward = verify_user_grant((await exchange("core_w1", bundle="sales", cnf=bound)).grant, ring.jwks())
    assert onward.bundle == "sales"
    # A worker seat's unbound grant, another bundle's, or an unbound narrowed one: refused, even aimed at itself.
    for target, grant in ((None, {}), ("bundle_sales", {}), (None, {"bundle": "crm", "cnf": bound}),
                          ("bundle_sales", {"bundle": "sales"})):
        with pytest.raises(HTTPException) as err:
            await exchange(target, **grant)
        assert err.value.status_code == 403 and "bundle seat" in err.value.detail


@pytest.mark.asyncio
async def test_an_exchanged_grant_keeps_its_chains_start_and_a_chain_over_a_day_is_refused(ring, registry) -> None:
    import time

    from motet.core.security.user_grants import GRANT_CHAIN_MAX_SECONDS

    first = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1")
    started = verify_user_grant(first, ring.jwks()).root_issued_at
    traded = (await _exchange(registry, "core_w1", first)).grant
    again = (await _exchange(registry, "core_w1", verify_and_wrap(traded))).grant
    assert verify_user_grant(again, ring.jwks()).root_issued_at == started

    # A fresh grant (it has not expired) whose chain began over a day ago: exchanging it again is refused.
    old_chain = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1",
                                root_issued_at=int(time.time() - GRANT_CHAIN_MAX_SECONDS - 60))
    with pytest.raises(HTTPException) as err:
        await _exchange(registry, "core_w1", old_chain)
    assert err.value.status_code == 403 and "chain_too_old" in str(err.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["moved", "no_resume_named", "resumed_elsewhere", "not_resuming", "with_target",
                                  "other_root"])
async def test_a_grant_bound_to_another_seat_moves_only_to_the_seat_its_resume_went_to(
        ring, registry, monkeypatch, case) -> None:
    """A slice suspended on core_w1 resumes on core_w2: its grant, bound to core_w1's lease, is bound to core_w2's
    when the command is resuming and its resume was enqueued to core_w2, keeping its narrowing and chain."""
    import json

    first, second = registry.issue_lease("core_w1"), registry.issue_lease("core_w2")
    held = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="cmd-other" if case == "other_root" else "cmd-9",
                           bundle="roundtable", cnf=lease_confirmation(first))
    node = {"status": "suspended" if case == "not_resuming" else "resuming",
            "resume_worker_id": "core_w1" if case == "resumed_elsewhere" else "core_w2",
            "transport": json.dumps({"envelope": {"tenant_id": "acme", "principal_id": "u1"}})}
    monkeypatch.setattr("motet.core.commands.continuation.load_node",
                        lambda cid, tenant=None: node if (cid, tenant) == ("cmd-9", "acme") else None)
    principal = await get_seat_lease_principal(_request(second))
    request = grants_api.GrantExchangeRequest(
        grant=held.reveal(), resume_command_id="" if case == "no_resume_named" else "cmd-9",
        target_seat_id="core_w1" if case == "with_target" else "")
    if case != "moved":
        with pytest.raises(HTTPException) as err:
            await grants_api.exchange_grant(request, principal)
        assert err.value.status_code == 403 and "cnf_mismatch" in str(err.value.detail)
        return
    fresh = verify_user_grant((await grants_api.exchange_grant(request, principal)).grant, ring.jwks(),
                              cnf=lease_confirmation(second))
    old = verify_user_grant(held, ring.jwks(), cnf=lease_confirmation(first))
    assert (fresh.cnf, fresh.bundle, fresh.root, fresh.chain, fresh.root_issued_at) == (
        lease_confirmation(second), "roundtable", "cmd-9", old.chain, old.root_issued_at)


@pytest.mark.asyncio
async def test_a_resume_starts_a_new_chain(ring, registry, monkeypatch) -> None:
    import json
    import time

    from motet.core.security.user_grants import GRANT_CHAIN_MAX_SECONDS

    long_ago = int(time.time() - GRANT_CHAIN_MAX_SECONDS - 3600)
    expired = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="cmd-9", now=time.time() - 3600,
                              root_issued_at=long_ago)
    node = {"status": "resuming", "transport": json.dumps({"envelope": {"tenant_id": "acme", "principal_id": "u1"}})}
    monkeypatch.setattr("motet.core.commands.continuation.load_node",
                        lambda cid, tenant=None: node if (cid, tenant) == ("cmd-9", "acme") else None)
    principal = await get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    answer = await grants_api.exchange_grant(
        grants_api.GrantExchangeRequest(grant=expired.reveal(), resume_command_id="cmd-9"), principal)
    fresh = verify_user_grant(answer.grant, ring.jwks())
    assert fresh.root_issued_at > long_ago and fresh.chain == verify_user_grant(
        expired, ring.jwks(), allow_expired=True).chain


@pytest.mark.asyncio
async def test_a_resume_is_only_for_a_resuming_journal_and_a_grant_that_needs_it(ring, registry, monkeypatch) -> None:
    import json
    import time

    expired = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="cmd-9", now=time.time() - 3600)
    node = {"status": "suspended", "transport": json.dumps({"envelope": {"tenant_id": "acme", "principal_id": "u1"}})}
    monkeypatch.setattr("motet.core.commands.continuation.load_node",
                        lambda cid, tenant=None: node if (cid, tenant) == ("cmd-9", "acme") else None)
    principal = await get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    with pytest.raises(HTTPException) as err:  # not resuming yet
        await grants_api.exchange_grant(
            grants_api.GrantExchangeRequest(grant=expired.reveal(), resume_command_id="cmd-9"), principal)
    assert err.value.status_code == 403
    node["status"] = "resuming"
    assert (await grants_api.exchange_grant(
        grants_api.GrantExchangeRequest(grant=expired.reveal(), resume_command_id="cmd-9"), principal)).grant
    # A fresh grant whose chain is young: naming a resume is a plain refresh, keeping the chain's clock.
    young = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="cmd-9")
    started = verify_user_grant(young, ring.jwks()).root_issued_at
    answer = await grants_api.exchange_grant(
        grants_api.GrantExchangeRequest(grant=young.reveal(), resume_command_id="cmd-9"), principal)
    assert verify_user_grant(answer.grant, ring.jwks()).root_issued_at == started


@pytest.mark.asyncio
async def test_revoking_the_grant_a_chain_began_with_refuses_every_grant_traded_from_it(ring, registry) -> None:
    from motet.core.types import Principal

    first = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1")
    traded = verify_and_wrap((await _exchange(registry, "core_w1", first)).grant)
    admin = Principal(id="admin", roles=["tenant-admin"], tenant_id="acme", project_id="default")
    await grants_api.revoke_grant(grants_api.GrantRevokeRequest(jti=verify_user_grant(first, ring.jwks()).jti),
                                  tenant_id=None, principal=admin)
    with pytest.raises(HTTPException) as err:
        await _exchange(registry, "core_w1", traded)
    assert err.value.status_code == 403 and "grant_revoked" in str(err.value.detail)


def verify_and_wrap(raw: str):
    from motet.core.security.user_grant_token import UserGrantToken

    return UserGrantToken(raw)


@pytest.mark.asyncio
async def test_revoking_a_root_command_refuses_every_grant_of_its_work_whatever_its_chain(ring, registry) -> None:
    from motet.core.types import Principal

    admin = Principal(id="admin", roles=["tenant-admin"], tenant_id="acme", project_id="default")
    child = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r7", chain="a-child-chain")
    other = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r8")
    answer = await grants_api.revoke_grant(grants_api.GrantRevokeRequest(root_command_id="r7"), tenant_id=None,
                                           principal=admin)
    assert answer.root_command_id == "r7" and answer.jti is None
    with pytest.raises(HTTPException) as err:
        await _exchange(registry, "core_w1", child)
    assert "grant_revoked" in str(err.value.detail)
    assert (await _exchange(registry, "core_w1", other)).grant
    with pytest.raises(HTTPException) as err:
        await grants_api.revoke_grant(grants_api.GrantRevokeRequest(), tenant_id=None, principal=admin)
    assert err.value.status_code == 400
