"""
Motet - User grants: the per-tenant mode

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-26

Description:
    Pins the tenant record's ``user_grant_mode`` and who reads it: the
    record keeps it across an upsert that does not mention it and refuses a
    value that is not off / log / enforce; a whole-fleet process uses the
    tenant's mode when set and MOTET_USER_GRANT_MODE otherwise; a seat reads
    its environment (set from its wake); the acceptance check and minting
    both follow the command's tenant, so enforcement rolls out tenant by
    tenant.

Dependencies:
    - motet.core.tenancy.tenant_domains: TenantDomainRegistry, tenant_user_grant_mode
    - motet.core.security.user_grant_dispatch, user_grant_check
    - tests.fixtures.memory_redis.MemoryRedis (the domain record and the revocation store)

Usage:
    pytest tests/unit/core/security/test_user_grant_tenant_mode.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Dict

import pytest

from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.security import user_grant_check as check
from motet.core.security import user_grant_dispatch as dispatch
from motet.core.security.user_grants import GrantKeyRing
from motet.core.tenancy import tenant_domains as td
from motet.core.tenancy.tenant_domains import TenantDomainRegistry, TenantDomainValidationError
from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

pytestmark = pytest.mark.unit


@pytest.fixture()
def modes(monkeypatch: pytest.MonkeyPatch) -> Dict[str, str]:
    """Each tenant's recorded mode, as the cached domain lookup would return it; the platform default is off."""
    recorded: Dict[str, str] = {}
    monkeypatch.setattr(td, "_lookup_domain", lambda tid: (
        (SimpleNamespace(user_grant_mode=recorded[tid]), False) if tid in recorded else (None, False)))
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "off")
    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr("motet.core.security.user_grant_revocations._redis", lambda: store)
    return recorded


def _command(tenant: str = "acme"):
    return tool_execution(task_id="t1", tenant_id=tenant, principal_id="u1",
                          data=ToolExecutionData(tool_name="core.current_time", parameters={}))


def test_the_record_keeps_its_mode_and_refuses_an_unknown_one(monkeypatch) -> None:
    monkeypatch.setattr(td, "invalidate_domain_cache", lambda _tid: None)
    registry = TenantDomainRegistry(redis_client=MemoryRedis())
    assert registry.upsert_domain(tenant_id="acme").user_grant_mode == ""
    assert registry.upsert_domain(tenant_id="acme", user_grant_mode="Enforce").user_grant_mode == "enforce"
    assert registry.upsert_domain(tenant_id="acme", tier="pro").user_grant_mode == "enforce"  # not mentioned: kept
    assert registry.get_domain("acme").to_dict()["user_grant_mode"] == "enforce"
    with pytest.raises(TenantDomainValidationError):
        registry.upsert_domain(tenant_id="acme", user_grant_mode="strict")
    assert registry.upsert_domain(tenant_id="acme", user_grant_mode="").user_grant_mode == ""  # back to the default


def test_a_platform_process_uses_the_tenants_mode_and_else_the_default(modes, monkeypatch) -> None:
    modes["acme"] = "enforce"
    modes["globex"] = ""
    assert dispatch.user_grant_mode("acme") == "enforce"
    assert dispatch.user_grant_mode("globex") == "off" and dispatch.user_grant_mode("initech") == "off"
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "log")
    assert dispatch.user_grant_mode("globex") == "log" and dispatch.user_grant_mode() == "log"
    modes["globex"] = "off"
    assert dispatch.user_grant_mode("globex") == "off"  # a tenant can opt out of the default too


def test_a_seat_reads_its_environment_not_the_tenant_record(modes, monkeypatch) -> None:
    modes["acme"] = "enforce"
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    monkeypatch.setattr(td, "_lookup_domain", lambda _t: pytest.fail("a seat does not read tenant records"))
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "log")  # what its wake set
    assert dispatch.user_grant_mode("acme") == "log"


def test_the_check_and_the_mint_follow_the_commands_tenant(modes, monkeypatch) -> None:
    ring = GrantKeyRing.generate()
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_key_ring", lambda **_k: ring)
    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", lambda: ring.jwks())
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    modes["acme"] = "enforce"
    assert check.check_command_grant(_command("acme")) == "user grant refused: missing"
    assert check.check_command_grant(_command("globex")) is None  # the default (off) checks nothing
    acme, globex = _command("acme"), _command("globex")
    assert dispatch.mint_for(acme) is True and check.check_command_grant(acme) is None
    assert dispatch.mint_for(globex) is False and globex.distributed_context.user_grant is None
    assert check.check_resolve_grant(None, tenant_id="acme", principal_id="u1", lease_hash=None,
                                     credential_key="k", seat_id="s") == "user grant refused: missing"
    assert dispatch.needs_a_calling_grant("u1", "acme") and not dispatch.needs_a_calling_grant("u1", "globex")
