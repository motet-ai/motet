"""
Integration tests for the Lockbox API endpoints.

The lockbox is a signed-in person's: every route answers 401 without
credentials and 403 to a service account, which is what the integration
suite authenticates as. The routes' behaviour for a person is covered by
tests/unit/interfaces/api/test_lockbox_api.py.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from motet.interfaces.http import create_app

from .conftest import get_test_env_vars, with_env

ROUTES = [
    ("GET", "/api/v1/lockbox/entries", None),
    ("GET", "/api/v1/lockbox/entries/github", None),
    ("PUT", "/api/v1/lockbox/entries/github", {"token": "not-a-real-token"}),
    ("DELETE", "/api/v1/lockbox/entries/github", None),
    ("PUT", "/api/v1/lockbox/entries/github/uses/mcp:github", {"on": True}),
]


def _statuses(headers: dict) -> list:
    async def run() -> list:
        with with_env(get_test_env_vars()):
            app = create_app()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                found = []
                for method, path, body in ROUTES:
                    response = await client.request(method, path, headers=headers, json=body)
                    found.append((method, path, response.status_code))
                return found

    return asyncio.run(run())


@pytest.mark.integration
def test_the_lockbox_requires_auth():
    """Every lockbox route answers 401 without credentials."""
    for method, path, status in _statuses({}):
        assert status == 401, f"{method} {path}: expected 401 without auth, got {status}"


@pytest.mark.integration
def test_a_service_account_has_no_lockbox(test_headers):
    """A service account is not a person: every lockbox route answers 403 and nothing is stored."""
    for method, path, status in _statuses(test_headers):
        assert status == 403, f"{method} {path}: expected 403 for a service account, got {status}"
