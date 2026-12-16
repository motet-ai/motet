"""
Motet - Test helpers for an organization's own Lockbox services

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Writes an organization's record of a service into a Valkey stand-in
    the way the tenant catalog projection does
    (``{tenant}:tenant:catalog_services``), so a test reads it through the
    one reader (``lockbox_services.service_definition``). The helper most
    tests need is a remote MCP server's sign-in, defined from its sign-in
    record (``remote_oauth.sign_in_record``) as setting the server up does.

Dependencies:
    - motet.core.security.lockbox_services: the record, the remote definition and the projected key

Usage:
    from tests.fixtures.org_services import define_remote_sign_in, use_services_redis

    redis = use_services_redis(monkeypatch)            # the reader reads this MemoryRedis
    entry = define_remote_sign_in(redis, "acme", "linear", record)   # "org_linear"

Notes:
    - ``use_services_redis`` also writes the tenant's catalog revision
      marker, so a service with no record reads as not narrowed.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping

import pytest

from tests.fixtures.memory_redis import MemoryRedis


def use_services_redis(monkeypatch: pytest.MonkeyPatch, redis: Any = None, *,
                       tenants: tuple = ("acme",)) -> Any:
    """Make the reader read the organization's records from ``redis`` (a new ``MemoryRedis`` when None)."""
    from motet.core.tenancy.tenant_projection import revision_key

    found = redis if redis is not None else MemoryRedis()
    for tenant in tenants:
        found.set(revision_key(tenant), "1")
    monkeypatch.setattr("motet.core.security.lockbox_services._redis", lambda: found)
    return found


def define_service(redis: Any, tenant_id: str, service_id: str, definition: Mapping[str, Any], *,
                   mcp_server: str = "", revision: int = 1) -> str:
    """Project the organization's own definition of ``service_id``; the id."""
    from motet.core.security.lockbox_services import OrganizationRecord, services_key

    stored = OrganizationRecord(service_id=service_id, definition=dict(definition), revision=revision,
                                mcp_server=mcp_server)
    redis.hset(services_key(tenant_id), service_id, stored.to_json())
    return service_id


def define_remote_sign_in(redis: Any, tenant_id: str, server_id: str, record: Mapping[str, Any], *,
                          revision: int = 1) -> str:
    """Project a remote MCP server's sign-in as the organization's definition, from its sign-in record; its entry."""
    from motet.core.security.lockbox_services import remote_definition, remote_entry_id

    return define_service(redis, tenant_id, remote_entry_id(server_id), remote_definition(server_id, record),
                          mcp_server=server_id, revision=revision)


def remote_record(base: str = "https://auth.example", *, scopes: Any = ("issues:read",)) -> Dict[str, Any]:
    """A remote server's sign-in record with no client secret, for tests that never reach the provider."""
    return {"resource": "https://mcp.example/mcp", "issuer": base, "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token", "revocation_endpoint": f"{base}/revoke", "scopes": list(scopes),
            "client": {"method": "dynamic", "client_id": "dyn-1", "client_secret": "",
                       "token_endpoint_auth_method": "none"},
            "redirect_uri": "https://motet.example/api/v1/oauth/callback"}


__all__ = ["define_remote_sign_in", "define_service", "remote_record", "use_services_redis"]
