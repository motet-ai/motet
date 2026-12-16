"""
Motet - User grants: format, minting and verification

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    Pins the grant format: a minted grant verifies against the public JWKS
    and names its tenant, principal, root and roles; the checks refuse
    another algorithm, an unknown key, a wrong audience, expiry past the
    120 s skew, and a tenant, principal, root, bundle or lease that does not
    match; a verify-only ring cannot mint; the token never prints; rotation
    keeps the previous key verifying; the lease hash matches the seat
    registry's.

Dependencies:
    - motet.core.security.user_grants
    - PyJWT / cryptography (to forge the tokens the checks must refuse)

Usage:
    pytest tests/unit/core/security/test_user_grants.py -q
"""

from __future__ import annotations

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, Field

from motet.core.security import user_grants as ug
from motet.core.security.user_grants import (
    GrantKeyRing,
    UserGrantError,
    UserGrantToken,
    mint_user_grant,
    verify_user_grant,
)

pytestmark = pytest.mark.unit
NOW = 1_790_000_000.0


def _grant(ring: GrantKeyRing, **overrides):
    kwargs = dict(tenant_id="acme", principal_id="u1", root="cmd-1", roles=["user", "admin"], now=NOW)
    kwargs.update(overrides)
    return mint_user_grant(ring, **kwargs)


def test_a_minted_grant_verifies_against_the_public_keys_and_says_who_the_work_is_for() -> None:
    ring = GrantKeyRing.generate()
    claims = verify_user_grant(_grant(ring), ring.jwks(), tenant_id="acme", principal_id="u1", root="cmd-1", now=NOW + 60)
    assert (claims.tenant_id, claims.principal_id, claims.root, claims.roles) == ("acme", "u1", "cmd-1", ["admin", "user"])
    assert claims.expires_at - claims.issued_at == ug.GRANT_TTL_SECONDS and not claims.service and claims.jti
    jwks = ring.jwks()
    assert [k["kid"] for k in jwks["keys"]] == [ring.kid] and "d" not in jwks["keys"][0]  # public only


@pytest.mark.parametrize("want, reason", [
    ({"tenant_id": "globex"}, "tid_mismatch"),
    ({"principal_id": "u2"}, "sub_mismatch"),
    ({"root": "cmd-2"}, "root_mismatch"),
    ({"bundle": "b1"}, "bundle_mismatch"),
])
def test_each_named_claim_must_match(want, reason) -> None:
    ring = GrantKeyRing.generate()
    with pytest.raises(UserGrantError) as err:
        verify_user_grant(_grant(ring), ring.jwks(), now=NOW, **want)
    assert err.value.reason == reason


def test_expiry_allows_the_snapshot_clock_skew_and_no_more() -> None:
    ring = GrantKeyRing.generate()
    grant = _grant(ring)
    verify_user_grant(grant, ring.jwks(), now=NOW + ug.GRANT_TTL_SECONDS + ug.GRANT_LEEWAY_SECONDS - 1)
    with pytest.raises(UserGrantError) as err:
        verify_user_grant(grant, ring.jwks(), now=NOW + ug.GRANT_TTL_SECONDS + ug.GRANT_LEEWAY_SECONDS + 1)
    assert err.value.reason == "expired"


def test_another_algorithm_an_unknown_key_or_an_external_audience_is_refused() -> None:
    ring = GrantKeyRing.generate()
    claims = {"iss": ug.GRANT_ISSUER, "aud": ug.GRANT_AUDIENCE, "tid": "acme", "sub": "u1", "root": "r", "jti": "j",
              "iat": int(NOW), "exp": int(NOW) + 900}
    hs = jwt.encode(claims, "secret" * 8, algorithm="HS256", headers={"kid": ring.kid})
    other = jwt.encode(claims, Ed25519PrivateKey.generate(), algorithm="EdDSA", headers={"kid": "someone-else"})
    external = jwt.encode({**claims, "aud": "motet-ai-stack"}, ring.signing_key, algorithm="EdDSA", headers={"kid": ring.kid})
    reasons = []
    for token in (hs, other, external):
        with pytest.raises(UserGrantError) as err:
            verify_user_grant(token, ring.jwks(), now=NOW)
        reasons.append(err.value.reason)
    assert reasons == ["bad_alg", "unknown_kid", "invalid"]


def test_a_narrowed_grant_works_only_for_the_seat_whose_lease_it_names() -> None:
    ring = GrantKeyRing.generate()
    cnf = ug.lease_confirmation("sl_lease_of_seat_a")
    grant = _grant(ring, bundle="b1", cnf=cnf)
    verify_user_grant(grant, ring.jwks(), bundle="b1", cnf=cnf, now=NOW)
    for presented in (ug.lease_confirmation("sl_lease_of_seat_b"), None):
        with pytest.raises(UserGrantError) as err:
            verify_user_grant(grant, ring.jwks(), bundle="b1", cnf=presented, now=NOW)
        assert err.value.reason == "cnf_mismatch"


def test_a_verifier_cannot_mint_and_a_grant_needs_its_identity() -> None:
    ring = GrantKeyRing.generate()
    verifier = GrantKeyRing.from_jwks(ring.jwks())
    with pytest.raises(UserGrantError) as err:
        _grant(verifier)
    assert err.value.reason == "no_signing_key"
    with pytest.raises(UserGrantError) as err:
        _grant(ring, principal_id="")
    assert err.value.reason == "incomplete"


def test_rotation_keeps_the_previous_key_verifying_for_the_overlap() -> None:
    old = GrantKeyRing.generate()
    old_grant = _grant(old)
    new = GrantKeyRing.from_pem(GrantKeyRing.generate().private_pem(), previous=old.jwks()["keys"])
    assert sorted(k["kid"] for k in new.jwks()["keys"]) == sorted([old.kid, new.kid])
    verify_user_grant(old_grant, new.jwks(), now=NOW)
    verify_user_grant(_grant(new), new.jwks(), now=NOW)
    assert GrantKeyRing.from_pem(new.private_pem()).kid == new.kid  # the kid follows the key


def test_the_token_never_prints_and_stays_out_of_a_models_dump() -> None:
    grant = _grant(GrantKeyRing.generate())
    raw = grant.reveal()
    assert repr(grant) == str(grant) == f"{grant}" == "<redacted>" and raw not in f"{[grant]}"

    class _Context(BaseModel):
        tenant_id: str
        user_grant: UserGrantToken | None = Field(default=None, exclude=True, repr=False)

    ctx = _Context(tenant_id="acme", user_grant=raw)
    assert isinstance(ctx.user_grant, UserGrantToken) and ctx.user_grant.reveal() == raw
    assert raw not in repr(ctx) and raw not in ctx.model_dump_json() and "user_grant" not in ctx.model_dump()


def test_refresh_is_due_under_two_minutes_left() -> None:
    grant = _grant(GrantKeyRing.generate())
    assert not ug.needs_refresh(grant, now=NOW + ug.GRANT_TTL_SECONDS - 121)
    assert ug.needs_refresh(grant, now=NOW + ug.GRANT_TTL_SECONDS - 119)
    assert ug.seconds_left("not.a.jwt") < 0


def test_the_lease_hash_is_the_seat_registrys() -> None:
    from motet.core.distributed.seats.registry import lease_hash

    assert ug.lease_confirmation("sl_abc") == lease_hash("sl_abc")


def test_command_types_load_without_a_jwt_library() -> None:
    """dev-ec2 2026-09-26: the scheduler image has no PyJWT, and importing the command context
    pulled it in; the scheduler crash-looped and no scheduled task ran."""
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['jwt'] = None\n"
        "import motet.core.commands.distributed\n"
        "from motet.core.commands.distributed_types import DistributedCommandContext\n"
        "from motet.core.security.user_grant_token import UserGrantToken, unverified_claims, needs_refresh\n"
        "c = DistributedCommandContext(task_id='t', tenant_id='acme', user_grant='e30.eyJ0aWQiOiJhY21lIn0.sig')\n"
        "assert unverified_claims(c.user_grant) == {'tid': 'acme'} and needs_refresh(c.user_grant)\n"
        "print('OK')\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and done.stdout.strip().endswith("OK"), done.stderr[-2000:]


def test_a_chain_starts_at_its_first_mint_and_is_too_old_a_day_later() -> None:
    from motet.core.security.user_grants import GRANT_CHAIN_MAX_SECONDS, chain_too_old

    ring = GrantKeyRing.generate()
    first = verify_user_grant(mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1", now=1000), ring.jwks(),
                              now=1000)
    assert first.root_issued_at == 1000
    again = verify_user_grant(mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1", now=5000,
                                              root_issued_at=first.root_issued_at), ring.jwks(), now=5000)
    assert again.root_issued_at == 1000 and again.issued_at == 5000
    assert not chain_too_old(again, now=1000 + GRANT_CHAIN_MAX_SECONDS)
    assert chain_too_old(again, now=1001 + GRANT_CHAIN_MAX_SECONDS)
