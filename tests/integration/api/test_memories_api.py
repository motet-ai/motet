"""
Motet - Memories API integration tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    The memories API against the Docker test stack (Valkey, Postgres, a
    catalogued service account): a person remembers a fact (``POST
    /facts``, written to them in the second person), lists it (``GET
    /facts``), edits it (the old fact is kept as superseded) and forgets it
    with the cascade (``DELETE /facts/{id}``); a tenant admin sees the
    person's facts as counts without text (``GET /facts/summary``) and as
    metadata (``GET /facts/people/{id}``); unauthenticated requests are
    refused; and the routes over raw memory rows do not exist.

Dependencies:
    - pytest, httpx (ASGI transport over ``create_app``)
    - tests.fixtures.catalog_projects: a service account in a catalogued project
    - motet.core.security.service_accounts: the token

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        pytest tests/integration/api/test_memories_api.py -q

Notes:
    - A fact write indexes the fact on a worker before it answers; without
      workers the write answers 500 or 503 and the flow is skipped.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator

import httpx
import pytest

from motet.core.distributed.redis_manager import get_sync_redis_client
from motet.core.security.service_accounts import ServiceAccountManager
from motet.interfaces.http import create_app
from tests.fixtures.catalog_projects import create_catalogued_service_account

pytestmark = pytest.mark.integration


@contextmanager
def with_env(values: Dict[str, str]) -> Iterator[None]:
    old: Dict[str, Any] = {}
    try:
        for key, value in values.items():
            old[key] = os.environ.get(key)
            os.environ[key] = value
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture
def headers() -> Iterator[Dict[str, str]]:
    """A tenant admin's service account in its own tenant."""
    redis_client = get_sync_redis_client("test_memories_api")
    manager = ServiceAccountManager(redis_client)
    tenant = f"mem-api-{uuid.uuid4().hex[:8]}"
    token = create_catalogued_service_account(
        manager, name="test-memories-api", tenant_id=tenant, project_id="production",
        roles=["tenant-admin", "user"], created_by="test@example.com", expires_days=1,
    )
    yield {"X-API-Key": "test-key", "Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    manager.revoke_service_account(token)


def _env() -> Dict[str, str]:
    return {
        "MOTET_API_KEY": "test-key",
        "MOTET_REDIS_URL": os.getenv("MOTET_REDIS_URL", "redis://localhost:6379/0"),
        "MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS": "false",
        "MOTET_ENABLE_MEMORY": "true",
        "MOTET_MEMORY_BACKEND": "redis",
    }


def _run(flow: Any) -> None:
    with with_env(_env()):
        app = create_app()

        async def _go() -> None:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                         timeout=120) as client:
                await flow(client)

        asyncio.run(_go())


def test_a_person_remembers_edits_and_forgets_a_fact(headers: Dict[str, str]) -> None:
    """Write, list, edit (supersede) and forget with the cascade, through the fact routes."""
    city = f"Lisbon-{uuid.uuid4().hex[:6]}"

    async def flow(client: httpx.AsyncClient) -> None:
        stored = await client.post("/api/v1/memories/facts", headers=headers, json={
            "text": f"The user lives in {city}", "kind": "profile", "subject": "home city"})
        if stored.status_code in (500, 503):
            pytest.skip(f"Workers unavailable to index the fact: {stored.status_code} {stored.text}")
        assert stored.status_code == 200, stored.text
        fact = stored.json()["fact"]
        assert fact["text"] == f"You live in {city}"
        assert fact["source"] == "user_stated" and fact["status"] == "current"

        listed = await client.get("/api/v1/memories/facts", headers=headers)
        assert listed.status_code == 200, listed.text
        assert [f["id"] for f in listed.json()["facts"] if f["owner"] == "you"] == [fact["id"]]

        edited = await client.patch(f"/api/v1/memories/facts/{fact['id']}", headers=headers,
                                    json={"text": "I live in Porto now"})
        assert edited.status_code == 200, edited.text
        new_fact = edited.json()["fact"]
        # A fact is stored addressed to the person, whatever person the edit was written in.
        assert new_fact["id"] != fact["id"] and new_fact["text"] == "You live in Porto now"
        assert [s["id"] for s in edited.json()["superseded"]] == [fact["id"]]

        everything = (await client.get("/api/v1/memories/facts", headers=headers)).json()["facts"]
        assert {f["id"]: f["status"] for f in everything if f["owner"] == "you"} == {
            new_fact["id"]: "current", fact["id"]: "superseded"}

        gone = await client.delete(f"/api/v1/memories/facts/{new_fact['id']}", headers=headers)
        assert gone.status_code == 200, gone.text
        assert gone.json()["deleted"] == 2
        assert [c["id"] for c in gone.json()["cascaded"]] == [fact["id"]]
        left = (await client.get("/api/v1/memories/facts", headers=headers)).json()["facts"]
        assert [f for f in left if f["owner"] == "you"] == []

    _run(flow)


def test_an_admin_sees_counts_and_metadata_without_text(headers: Dict[str, str]) -> None:
    """The summary and a person's metadata carry kinds, sources and dates, never a fact's text."""
    secret = f"walnut-{uuid.uuid4().hex[:6]}"

    async def flow(client: httpx.AsyncClient) -> None:
        stored = await client.post("/api/v1/memories/facts", headers=headers, json={
            "text": f"I am allergic to {secret}", "kind": "profile", "subject": "allergy"})
        if stored.status_code in (500, 503):
            pytest.skip(f"Workers unavailable to index the fact: {stored.status_code} {stored.text}")
        assert stored.status_code == 200, stored.text

        summary = await client.get("/api/v1/memories/facts/summary", headers=headers)
        assert summary.status_code == 200, summary.text
        assert secret not in summary.text
        people = summary.json()["people"]
        assert len(people) == 1 and people[0]["current"] == 1
        person = people[0]["principal_id"]

        meta = await client.get(f"/api/v1/memories/facts/people/{person}", headers=headers)
        assert meta.status_code == 200, meta.text
        assert secret not in meta.text and "allergy" not in meta.text
        assert meta.json()["facts"][0]["kind"] == "profile"

    _run(flow)


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/v1/memories/facts"),
    ("POST", "/api/v1/memories/facts"),
    ("GET", "/api/v1/memories/facts/summary"),
])
def test_fact_routes_need_a_sign_in(method: str, path: str) -> None:
    async def flow(client: httpx.AsyncClient) -> None:
        response = await client.request(method, path, json={"text": "x"} if method == "POST" else None)
        assert response.status_code == 401, response.text

    _run(flow)


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/v1/memories"),
    ("GET", "/api/v1/memories/browse"),
    ("GET", "/api/v1/memories/stats"),
    ("GET", "/api/v1/memories/inspect"),
    ("GET", "/api/v1/memories/search?q=x"),
    ("GET", "/api/v1/memories/vector/list"),
    ("POST", "/api/v1/memories/search/eval"),
    ("POST", "/api/v1/memories/store"),
    ("POST", "/api/v1/memories/find"),
    ("POST", "/api/v1/memories/tag"),
    ("POST", "/api/v1/memories/forget"),
    ("POST", "/api/v1/memories/clear"),
    ("POST", "/api/v1/memories/consolidate"),
])
def test_there_is_no_route_over_raw_memory_rows(headers: Dict[str, str], method: str, path: str) -> None:
    async def flow(client: httpx.AsyncClient) -> None:
        response = await client.request(method, path, headers=headers, json={} if method == "POST" else None)
        assert response.status_code in (404, 405), f"{method} {path}: {response.status_code} {response.text}"

    _run(flow)
