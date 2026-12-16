"""
Motet - Seat artifact credentials: issue, fetch, and what a seat's start carries

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    Pins how a Firecracker seat reaches its tenant's artifacts: the API
    assumes the seat role with a session policy that reaches only the
    tenant's prefix, a tenant id that could widen it is refused, the seat's
    provider fetches with its lease and keeps the answer until five
    minutes before expiry, the transport picks that provider only in
    ``seat_lease`` mode, and the platform's start sends store settings
    (never keys) only with a seat role on an S3 store.

Dependencies:
    - motet.core.artifacts.seat_credentials, motet.core.artifacts.s3_transport
    - motet.core.seat_config

Usage:
    pytest tests/unit/core/artifacts/test_seat_credentials.py -q
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.artifacts import seat_credentials as sc
from motet.core.artifacts.s3_transport import _obstore_credential_provider
from motet.core.config import Config
from motet.core.seat_config import is_seat_config_field, seat_config

pytestmark = pytest.mark.unit

ROLE = "arn:aws:iam::123456789012:role/dev-seat-artifacts"


def _config(**overrides: Any) -> Config:
    base = {"artifact_store_backend": "s3", "artifact_store_s3_bucket": "dev-artifacts",
            "artifact_store_s3_region": "us-east-1", "seat_artifact_role_arn": ROLE}
    return Config(**{**base, **overrides})


class _Sts:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def assume_role(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(kwargs)
        return {"Credentials": {"AccessKeyId": "ASIA1", "SecretAccessKey": "s3cret", "SessionToken": "tok",
                                "Expiration": datetime.fromtimestamp(time.time() + 3600, timezone.utc)}}


def test_the_session_policy_reaches_one_tenants_objects_and_lists_only_under_them() -> None:
    sts = _Sts()
    issued = sc.issue_seat_credentials("acme", seat_id="core_ab12/cd34", config=_config(), sts_client=sts)
    call = sts.calls[0]
    policy = json.loads(call["Policy"])
    objects, listing = policy["Statement"]
    assert objects["Resource"] == "arn:aws:s3:::dev-artifacts/artifacts/tenant/acme/*"
    assert set(objects["Action"]) == {"s3:GetObject", "s3:PutObject", "s3:DeleteObject"}
    assert listing["Resource"] == "arn:aws:s3:::dev-artifacts"
    assert listing["Condition"] == {"StringLike": {"s3:prefix": "artifacts/tenant/acme/*"}}
    assert call["RoleArn"] == ROLE and call["DurationSeconds"] == 3600
    assert call["RoleSessionName"] == "seat-core_ab12-cd34"  # the seat, in STS's alphabet
    assert issued["prefix"] == "artifacts/tenant/acme/" and issued["bucket"] == "dev-artifacts"
    assert issued["session_token"] == "tok" and issued["expires_at"] > time.time() + 3000


@pytest.mark.parametrize("tenant", ["", "acme/other", "*", "acme*", "ACME", "a b", "../x"])
def test_a_tenant_id_that_could_widen_the_prefix_is_refused(tenant: str) -> None:
    sts = _Sts()
    with pytest.raises(sc.SeatCredentialError):
        sc.issue_seat_credentials(tenant, seat_id="core_a1", config=_config(), sts_client=sts)
    assert sts.calls == []


@pytest.mark.parametrize("overrides", [{"seat_artifact_role_arn": None}, {"artifact_store_backend": "redis"}])
def test_nothing_is_issued_without_a_seat_role_on_an_s3_store(overrides: Dict[str, Any]) -> None:
    with pytest.raises(sc.SeatCredentialError, match="issues no seat artifact credentials"):
        sc.issue_seat_credentials("acme", seat_id="core_a1", config=_config(**overrides), sts_client=_Sts())


def test_an_sts_refusal_is_a_seat_credential_error() -> None:
    class _Refusing:
        def assume_role(self, **_k: Any) -> Dict[str, Any]:
            raise RuntimeError("AccessDenied")

    with pytest.raises(sc.SeatCredentialError, match="STS refused"):
        sc.issue_seat_credentials("acme", seat_id="core_a1", config=_config(), sts_client=_Refusing())


def test_the_seat_asks_beside_its_resolve_url_with_its_lease_and_keeps_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "https://dev.example/api/v1/vault/resolve")
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    expires = [time.time() + 3600]
    posts: List[tuple] = []

    def _post(url: str, headers: Dict[str, str], timeout: float) -> Any:
        posts.append((url, headers["Authorization"]))
        body = {"access_key_id": "ASIA1", "secret_access_key": "s", "session_token": "t", "expires_at": expires[0],
                "bucket": "b", "prefix": "artifacts/tenant/acme/"}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

    monkeypatch.setattr("httpx.post", _post)
    provider = sc.SeatLeaseCredentialProvider()
    first = provider()
    assert posts == [("https://dev.example/api/v1/artifacts/seat-credentials", "Bearer sl_lease")]
    assert first["token"] == "t" and first["expires_at"].tzinfo is not None
    assert provider() is first and len(posts) == 1  # kept while more than five minutes are left
    provider._expires_at = time.time() + sc.REFRESH_MARGIN_SECONDS - 1
    provider()
    assert len(posts) == 2  # refetched near expiry


def test_a_seat_without_a_lease_cannot_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "https://dev.example/api/v1/vault/resolve")
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    with pytest.raises(sc.SeatCredentialError, match="no vault lease"):
        sc.SeatLeaseCredentialProvider()()


def test_the_transport_uses_the_lease_provider_only_in_seat_lease_mode() -> None:
    seat = SimpleNamespace(artifact_store_s3_credential_source="seat_lease", artifact_store_s3_access_key_id=None)
    assert isinstance(_obstore_credential_provider(seat), sc.SeatLeaseCredentialProvider)
    lab = SimpleNamespace(artifact_store_s3_credential_source="default", artifact_store_s3_access_key_id="motet-dev")
    assert _obstore_credential_provider(lab) is None  # static keys stay on the store config


def test_a_start_carries_store_settings_only_with_a_seat_role_and_never_keys() -> None:
    keys = {"artifact_store_s3_access_key_id": "AKIA", "artifact_store_s3_secret_access_key": "s",
            "artifact_store_s3_session_token": "t"}
    without = seat_config(_config(seat_artifact_role_arn=None, **keys))
    assert not any(name.startswith("artifact_store_") for name in without)
    assert "artifact_rag_enabled" in without
    with_role = seat_config(_config(**keys))
    assert with_role["artifact_store_backend"] == "s3" and with_role["artifact_store_s3_credential_source"] == "seat_lease"
    assert not set(keys) & set(with_role)
    assert all(is_seat_config_field(name) for name in with_role)
    assert not any(is_seat_config_field(name) for name in keys)
