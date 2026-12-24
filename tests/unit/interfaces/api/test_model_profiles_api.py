"""
Motet - Model profile API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    An organization's model profile routes every member's model calls, so
    only its admins write it: ``PUT /api/v1/models/profiles/{name}`` is 403
    for a member and stores nothing. A member still reads it.

Dependencies:
    - motet.interfaces.api.v1.models: the router, on a bare FastAPI app
    - motet.core.models.profiles: the store, kept in a dict here

Usage:
    pytest tests/unit/interfaces/api/test_model_profiles_api.py -q

Notes:
    - The principal is overridden per client; no token is checked.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal

MEMBER = Principal(id="bob", roles=["user"], tenant_id="acme")
TENANT_ADMIN = Principal(id="ada", roles=["tenant-admin"], tenant_id="acme")
BODY = {"provider_defaults": {"openai": {"adapter": "chat_completions"}}}


@pytest.fixture()
def stored(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    rows: Dict[str, Any] = {}

    async def _store(*, profile: Any) -> None:
        rows[f"{profile.tenant_id}:{profile.name}"] = profile

    async def _load(*, tenant_id: str, profile_name: str) -> Any:
        return rows.get(f"{tenant_id}:{profile_name}")

    monkeypatch.setattr("motet.core.models.profiles.store_model_profile", _store)
    monkeypatch.setattr("motet.core.models.profiles.load_model_profile", _load)
    return rows


def _client(principal: Principal) -> TestClient:
    from motet.interfaces.api.v1.models import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def test_a_member_cannot_write_the_organizations_model_profile(stored: Dict[str, Any]) -> None:
    response = _client(MEMBER).put("/api/v1/models/profiles/default", json=BODY)
    assert response.status_code == 403, response.text
    assert stored == {}


def test_an_admin_writes_it_and_a_member_reads_it(stored: Dict[str, Any]) -> None:
    assert _client(TENANT_ADMIN).put("/api/v1/models/profiles/default", json=BODY).status_code == 200
    read = _client(MEMBER).get("/api/v1/models/profiles/default")
    assert read.status_code == 200 and read.json()["provider_defaults"]["openai"]["adapter"] == "chat_completions"
