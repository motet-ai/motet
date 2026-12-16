"""
Motet - Artifacts API: seat artifact credentials

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Pins POST /api/v1/artifacts/seat-credentials: only a seat lease
    authenticates; the tenant is the lease's, never the request's; only
    worker and bundle seats get credentials; the endpoint is absent (404)
    when the platform names no seat artifact role.

Dependencies:
    - motet.interfaces.api.v1.artifacts, motet.interfaces.api.shared.auth
    - motet.core.distributed.seats.registry (leases)

Usage:
    pytest tests/unit/interfaces/api/test_seat_artifact_credentials.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException

from motet.core.distributed.seats import registry as sr
from motet.interfaces.api.shared.auth import get_seat_lease_principal
from motet.interfaces.api.v1 import artifacts as artifacts_api

pytestmark = pytest.mark.unit


def _request(token: Optional[str]) -> SimpleNamespace:
    return SimpleNamespace(headers={"authorization": f"Bearer {token}"} if token else {}, query_params={})


@pytest.fixture()
def registry():
    registry = sr.SeatRegistry(sr.MemorySeatStore())
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    registry.record_start("core_b1", role="bundle", tenant_id="globex", host_id="h1")
    sr.set_seat_registry(registry)
    yield registry
    sr.set_seat_registry(None)


@pytest.fixture()
def issued(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """The seat role is set; issuing records who asked instead of calling STS."""
    calls: List[Dict[str, Any]] = []
    monkeypatch.setenv("MOTET_ARTIFACT_STORE_BACKEND", "s3")
    monkeypatch.setenv("MOTET_ARTIFACT_STORE_S3_BUCKET", "dev-artifacts")
    monkeypatch.setenv("MOTET_SEAT_ARTIFACT_ROLE_ARN", "arn:aws:iam::123456789012:role/dev-seat-artifacts")

    def _issue(tenant_id: str, *, seat_id: str) -> Dict[str, Any]:
        calls.append({"tenant_id": tenant_id, "seat_id": seat_id})
        return {"access_key_id": "ASIA1", "secret_access_key": "s", "session_token": "t", "expires_at": 1.0,
                "bucket": "dev-artifacts", "prefix": f"artifacts/tenant/{tenant_id}/"}

    monkeypatch.setattr("motet.core.artifacts.seat_credentials.issue_seat_credentials", _issue)
    return calls


async def _ask(registry, seat: str) -> artifacts_api.SeatArtifactCredentialsResponse:
    principal = await get_seat_lease_principal(_request(registry.issue_lease(seat)))
    return await artifacts_api.seat_artifact_credentials(principal)


@pytest.mark.asyncio
async def test_a_worker_and_a_bundle_seat_get_their_own_tenants_prefix(registry, issued) -> None:
    worker = await _ask(registry, "core_w1")
    bundle = await _ask(registry, "core_b1")
    assert worker.prefix == "artifacts/tenant/acme/" and bundle.prefix == "artifacts/tenant/globex/"
    assert issued == [{"tenant_id": "acme", "seat_id": "core_w1"}, {"tenant_id": "globex", "seat_id": "core_b1"}]


@pytest.mark.asyncio
async def test_a_seat_of_a_role_that_reads_no_artifacts_gets_none(registry, issued) -> None:
    from motet.core.types import Principal

    mcp_seat = Principal(id="seat:mcp_1", tenant_id="acme", roles=["seat", "seat:mcp_server"],
                         claims={"auth_type": "seat_lease", "seat_role": "mcp_server", "seat_id": "mcp_1"})
    with pytest.raises(HTTPException) as refused:
        await artifacts_api.seat_artifact_credentials(mcp_seat)
    assert refused.value.status_code == 403 and issued == []


@pytest.mark.asyncio
async def test_without_a_seat_role_the_endpoint_is_absent(registry, issued, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_SEAT_ARTIFACT_ROLE_ARN")
    with pytest.raises(HTTPException) as absent:
        await _ask(registry, "core_w1")
    assert absent.value.status_code == 404 and issued == []


@pytest.mark.asyncio
async def test_only_a_seat_lease_authenticates(registry) -> None:
    for token in (None, "not-a-lease"):
        with pytest.raises(HTTPException) as refused:
            await get_seat_lease_principal(_request(token))
        assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_an_sts_refusal_is_a_502(registry, issued, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.artifacts.seat_credentials import SeatCredentialError

    def _refuse(tenant_id: str, *, seat_id: str) -> Dict[str, Any]:
        raise SeatCredentialError("STS refused the seat artifact role: ClientError")

    monkeypatch.setattr("motet.core.artifacts.seat_credentials.issue_seat_credentials", _refuse)
    with pytest.raises(HTTPException) as failed:
        await _ask(registry, "core_w1")
    assert failed.value.status_code == 502
