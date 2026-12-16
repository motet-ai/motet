"""
Motet - Tests for the use a sign-in gives its own server, at the definition it was made at

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A sign-in to a remote MCP server's entry is consent for that server in
    the project it was made from (``oauth._allow_own_server``). After the
    organization changes the server's sign-in, a member's use waits; signing
    in again is their answer, for the definition the sign-in's state started
    at, so the use must carry that definition's stamp and stand again.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: the organization's Valkey

Usage:
    pytest tests/unit/interfaces/api/test_oauth_own_server_use.py -q

Notes:
    - The definition is stubbed; no vault or OAuth manager is used.
"""

from __future__ import annotations

from typing import Any

import pytest

from motet.core.security import lockbox_services as services
from motet.core.security import lockbox_uses as uses
from motet.interfaces.api.v1 import oauth as oauth_api
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr(services, "is_own_sign_in", lambda definition: False)
    monkeypatch.setattr(services, "service_definition", lambda entry, tenant, **_k: object())
    monkeypatch.setattr(services, "own_server", lambda entry, tenant: "linear")
    return client


def _stamp(revision: int) -> Any:
    return services.ServiceStamp(generation="g1", revision=revision)


def test_signing_in_again_after_a_change_brings_back_the_servers_use(redis: MemoryRedis,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services, "current_stamp", lambda *a, **k: _stamp(1))
    uses.set_use("acme", "org_linear", "default", "ada", "mcp:linear")
    before = uses.record("acme", "org_linear", "default", "ada", "mcp:linear")
    assert services.ServiceStamp.given(before) == _stamp(1)
    # The admin changes the sign-in: revision 2. The member signs in again, from a state started at 2.
    monkeypatch.setattr(services, "current_stamp", lambda *a, **k: _stamp(2))
    assert services.changed_since(before, _stamp(2))
    oauth_api._allow_own_server("org_linear", "acme", "default", "ada", {**_stamp(2).fields()})
    after = uses.record("acme", "org_linear", "default", "ada", "mcp:linear")
    assert not services.changed_since(after, _stamp(2)) and uses.in_use(after)


def test_a_platform_sign_in_writes_no_stamp(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services, "own_server", lambda entry, tenant: "github")
    oauth_api._allow_own_server("github", "acme", "default", "ada", {**services.PLATFORM_STAMP.fields()})
    found = uses.record("acme", "github", "default", "ada", "mcp:github")
    assert uses.in_use(found) and services.USE_REVISION_FIELD not in found
