"""
Motet - User grants: carriage, inheritance, minting and refresh

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Pins how a grant travels (ADR-0158 slice 2): inside the encrypted
    command-data blob and nowhere else (not the transport envelope, not a
    plain data read, not an unencrypted store); back onto the context on
    the worker; to children for the same user only; minted for a root
    command of a product tenant's user when grants are on; re-minted when
    about to expire, never from a grant this platform did not sign;
    stripped before a delayed schedule is stored.

Dependencies:
    - motet.core.distributed.redis_command_data_manager (with a stand-in key service)
    - motet.core.commands.builtin.tool (a real command to serialize)
    - motet.core.security.user_grant_dispatch / user_grants / invoker_context

Usage:
    pytest tests/unit/core/security/test_user_grant_carriage.py -q
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Dict, List, Optional
from unittest.mock import Mock

import msgpack
import pytest

from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.security import user_grant_dispatch as dispatch
from motet.core.security.user_grants import GrantKeyRing, mint_user_grant, verify_user_grant
from motet.core.workers import invoker_context as ic

pytestmark = pytest.mark.unit
NOW = 1_790_000_000.0


@pytest.fixture(autouse=True)
def _revocations(monkeypatch: pytest.MonkeyPatch):
    """The revocation store in memory (the platform reads it in Valkey)."""
    from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr("motet.core.security.user_grant_revocations._redis", lambda: store)
    return store


class _KeyService:
    """Wraps DEKs in the clear: enough for the envelope to encrypt the payload for real."""

    def wrap_key(self, dek: bytes, tenant_id: str) -> Dict[str, Any]:
        return {"wrapped_key": base64.b64encode(dek).decode(), "iv": base64.b64encode(b"wrapiv123456").decode(),
                "tenant_id": tenant_id, "encryption_version": "aes-256-gcm-v1"}

    def unwrap_key(self, blob: Dict[str, Any]) -> bytes:
        return base64.b64decode(blob["wrapped_key"])


def _manager(encrypt: bool = True):
    from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager

    redis = Mock()
    manager = RedisCommandDataManager(redis_client=redis, ttl_seconds=3600, enable_encryption=encrypt)
    manager._encryption_service = _KeyService()
    return manager, redis


def _command(tenant: str = "acme", principal: str = "u1", **kwargs):
    return tool_execution(task_id="t1", tenant_id=tenant, principal_id=principal,
                          data=ToolExecutionData(tool_name="core.current_time", parameters={}), **kwargs)


@pytest.fixture()
def ring() -> GrantKeyRing:
    return GrantKeyRing.generate()


@pytest.fixture()
def grants_on(monkeypatch: pytest.MonkeyPatch, ring: GrantKeyRing) -> GrantKeyRing:
    monkeypatch.setattr(dispatch, "user_grant_mode", lambda *_a: "log")
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_key_ring", lambda **_k: ring)
    return ring


def test_the_grant_is_encrypted_beside_the_data_and_only_a_grant_aware_read_returns_it(ring) -> None:
    manager, redis = _manager()
    raw = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="c1").reveal()
    key = manager.store_command_data("c1", {"x": 1}, tenant_id="acme", project_id="default", user_grant=raw)
    stored = redis.setex.call_args[0][2]
    assert raw.encode() not in stored and msgpack.unpackb(stored, raw=False)["encrypted"] is True
    redis.get.return_value = stored
    assert manager.retrieve_command_data(key, tenant_id="acme", project_id="default") == {"x": 1}
    assert manager.retrieve_command_data_and_grant(key, tenant_id="acme", project_id="default") == ({"x": 1}, raw)


def test_a_grant_is_never_stored_unencrypted(ring) -> None:
    manager, redis = _manager(encrypt=False)
    raw = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="c1").reveal()
    manager.store_command_data("c1", {"x": 1}, tenant_id="acme", project_id="default", user_grant=raw)
    assert raw.encode() not in redis.setex.call_args[0][2]


def test_the_transport_never_carries_the_grant_and_the_worker_gets_it_back(monkeypatch, ring) -> None:
    store: Dict[str, Any] = {}

    class _Manager:
        def store_command_data(self, command_id: str, data: Dict[str, Any], **kwargs: Any) -> str:
            store[command_id] = (data, kwargs.get("user_grant"))
            return f"acme:cmd:data:{command_id}"

        def retrieve_command_data_and_grant(self, key: str, *, tenant_id: Optional[str], project_id: Optional[str]):
            return store[key.rsplit(":", 1)[1]]

    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager", lambda: _Manager())
    # A small payload would ride inline; a command with a grant still goes to the encrypted store.
    monkeypatch.setattr("motet.core.config.Config.redis_command_size_threshold_bytes", 10_000_000, raising=False)
    command = _command()
    grant = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root=command.command_id)
    command.distributed_context.user_grant = grant
    transport = command.serialize_for_transport()
    assert grant.reveal() not in transport and "_redis_data_key" in json.loads(transport)["envelope"]
    restored = type(command).deserialize_from_transport(transport)
    assert restored.distributed_context.user_grant == grant


def test_a_stored_grant_that_is_malformed_makes_the_payload_unreadable(monkeypatch, ring) -> None:
    from motet.core.security.record_errors import RecordUnreadable

    store: Dict[str, Any] = {}

    class _Manager:
        def store_command_data(self, command_id: str, data: Dict[str, Any], **kwargs: Any) -> str:
            store[command_id] = (data, "not-a-jwt")
            return f"acme:cmd:data:{command_id}"

        def retrieve_command_data_and_grant(self, key: str, tenant_id: Optional[str] = None, project_id: Optional[str] = None):
            return store[key.rsplit(":", 1)[1]]

    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager", lambda: _Manager())
    command = _command()
    command.distributed_context.user_grant = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root=command.command_id)
    transport = command.serialize_for_transport()
    with pytest.raises(RecordUnreadable):
        type(command).deserialize_from_transport(transport)


def test_a_child_carries_its_parents_grant_only_for_the_same_user(ring) -> None:
    grant = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="parent")
    token = ic.set_current_user_grant(grant)
    try:
        assert _command().distributed_context.user_grant == grant
        assert _command(principal="u2").distributed_context.user_grant is None
        assert _command(tenant="globex").distributed_context.user_grant is None
    finally:
        ic.reset_current_user_grant(token)
    assert _command().distributed_context.user_grant is None  # nothing executing: nothing to inherit


def test_a_root_command_for_a_tenants_user_gets_a_grant_naming_it(grants_on) -> None:
    command = _command()
    command.distributed_context.metadata = {"principal_roles": ["user"]}
    dispatch.ensure_root_grant(command)
    claims = verify_user_grant(command.distributed_context.user_grant, grants_on.jwks())
    assert (claims.tenant_id, claims.principal_id, claims.root, claims.roles) == ("acme", "u1", command.command_id, ["user"])


@pytest.mark.parametrize("case", ["off", "child", "platform", "system", "seat"])
def test_no_grant_is_minted_when_it_should_not_be(grants_on, monkeypatch, case) -> None:
    command = _command(tenant="platform" if case == "platform" else "acme",
                       principal={"system": "system", "seat": "seat:core_w1"}.get(case, "u1"))
    if case == "off":
        monkeypatch.setattr(dispatch, "user_grant_mode", lambda *_a: "off")
    token = ic._current_command_id.set("parent-cmd") if case == "child" else None
    try:
        dispatch.ensure_root_grant(command)
    finally:
        if token is not None:
            ic._current_command_id.reset(token)
    assert command.distributed_context.user_grant is None


def test_a_seat_never_mints(grants_on, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    command = _command()
    assert dispatch.mint_for(command) is False and command.distributed_context.user_grant is None


def test_a_grant_about_to_expire_is_re_minted_with_the_same_claims(grants_on) -> None:
    import time

    command = _command()
    old = mint_user_grant(grants_on, tenant_id="acme", principal_id="u1", root="r1", roles=["user"],
                          now=time.time() - 14 * 60)  # a minute left
    command.distributed_context.user_grant = old
    dispatch.refresh_if_due(command)
    fresh = command.distributed_context.user_grant
    assert fresh != old
    claims = verify_user_grant(fresh, grants_on.jwks())
    assert (claims.tenant_id, claims.principal_id, claims.root, claims.roles) == ("acme", "u1", "r1", ["user"])


def test_a_grant_this_platform_did_not_sign_is_never_re_signed(grants_on) -> None:
    import time

    forged = mint_user_grant(GrantKeyRing.generate(), tenant_id="acme", principal_id="admin", root="r1",
                             now=time.time() - 14 * 60)
    command = _command()
    command.distributed_context.user_grant = forged
    dispatch.refresh_if_due(command)
    assert command.distributed_context.user_grant == forged  # left as it came; the checks refuse it


def test_a_delayed_schedule_is_stored_without_a_grant(ring) -> None:
    from datetime import datetime, timezone

    from motet.core.commands.distributed import ScheduleType
    from motet.core.orchestration.scheduling.manager import ScheduledCommandManager

    command = _command()
    command.distributed_context.user_grant = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r")
    command.distributed_context.schedule_type = ScheduleType.DELAYED
    command.distributed_context.scheduled_at = datetime.fromtimestamp(NOW, tz=timezone.utc)
    stored = []
    manager = ScheduledCommandManager.__new__(ScheduledCommandManager)
    manager.storage = Mock(store_schedule=lambda schedule: stored.append(schedule) or True,
                           count_live=lambda *_a, **_k: 0)
    manager.schedule_command(command, made_by="u1")
    assert "user_grant" not in stored[0].metadata["distributed_context"]


def test_a_seat_refreshes_through_the_exchange_and_keeps_its_grant_when_it_cannot(monkeypatch, ring) -> None:
    import time

    import httpx

    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "http://10.0.0.1:8000/api/v1/vault/resolve")
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_seat_lease")
    old = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1", now=time.time() - 14 * 60)
    fresh = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1")
    posts = []

    def _post(url, json=None, headers=None, timeout=None):
        posts.append((url, json, headers))
        return Mock(raise_for_status=lambda: None, json=lambda: {"grant": fresh.reveal(), "expires_at": 0})

    monkeypatch.setattr(httpx, "post", _post)
    command = _command()
    command.distributed_context.user_grant = old
    dispatch.refresh_if_due(command)
    assert command.distributed_context.user_grant == fresh
    assert posts == [("http://10.0.0.1:8000/api/v1/grants/exchange", {"grant": old.reveal()},
                      {"Authorization": "Bearer sl_seat_lease"})]

    def _down(*_a, **_k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", _down)
    command.distributed_context.user_grant = old
    dispatch.refresh_if_due(command)
    assert command.distributed_context.user_grant == old  # the child starts on what it had; the check decides


def _journal(monkeypatch, command_id: str, *, status: str = "resuming", principal: str = "u1", scopes=("t1",)) -> None:
    node = {"status": status, "transport": json.dumps({"envelope": {
        "tenant_id": "acme", "principal_id": principal, "cancel_scopes": list(scopes)}})}
    monkeypatch.setattr("motet.core.commands.continuation.load_node",
                        lambda cid, tenant=None: node if cid == command_id and tenant == "acme" else None)


def test_a_resumed_slice_gets_its_expired_grant_re_minted_while_its_journal_is_live(grants_on, monkeypatch) -> None:
    import time

    command = _command()
    command.distributed_context.resume_epoch = 1
    expired = mint_user_grant(grants_on, tenant_id="acme", principal_id="u1", root=command.command_id,
                              now=time.time() - 3600)
    command.distributed_context.user_grant = expired
    _journal(monkeypatch, "someone-else")          # no journal for this command: left as it came
    dispatch.remint_for_resume(command)
    assert command.distributed_context.user_grant == expired
    _journal(monkeypatch, command.command_id)
    dispatch.remint_for_resume(command)
    fresh = verify_user_grant(command.distributed_context.user_grant, grants_on.jwks())
    assert fresh.root == command.command_id and fresh.principal_id == "u1"


@pytest.mark.parametrize("case", ["other_principal", "completed", "still_suspended", "not_a_resume", "forged"])
def test_a_resume_re_mint_needs_its_own_live_journal_and_a_real_grant(grants_on, monkeypatch, case) -> None:
    import time

    command = _command()
    command.distributed_context.resume_epoch = 0 if case == "not_a_resume" else 1
    signer = GrantKeyRing.generate() if case == "forged" else grants_on
    expired = mint_user_grant(signer, tenant_id="acme", principal_id="u1", root=command.command_id, now=time.time() - 3600)
    command.distributed_context.user_grant = expired
    _journal(monkeypatch, command.command_id, principal="u2" if case == "other_principal" else "u1",
             status={"completed": "completed", "still_suspended": "suspended"}.get(case, "resuming"))
    dispatch.remint_for_resume(command)
    assert command.distributed_context.user_grant == expired


def test_a_slice_resumed_away_from_its_grants_seat_gets_the_grant_bound_here(grants_on, monkeypatch) -> None:
    """A slice suspended on one seat can resume on another: a grant bound to the first seat's lease is re-minted
    for this process (no lease on a whole-fleet one), with the chain and its clock kept, while its journal is live."""
    from motet.core.security.user_grants import lease_confirmation

    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    command = _command()
    command.distributed_context.resume_epoch = 1
    started = int(time.time() - 600)
    elsewhere = mint_user_grant(grants_on, tenant_id="acme", principal_id="u1", root=command.command_id,
                                bundle="roundtable", cnf=lease_confirmation("sl_first_seat"), root_issued_at=started,
                                chain="first-jti")
    command.distributed_context.user_grant = elsewhere
    _journal(monkeypatch, "someone-else")
    dispatch.remint_for_resume(command)
    assert command.distributed_context.user_grant == elsewhere   # no live journal: left for the check to refuse
    _journal(monkeypatch, command.command_id)
    dispatch.remint_for_resume(command)
    fresh = verify_user_grant(command.distributed_context.user_grant, grants_on.jwks())
    assert (fresh.cnf, fresh.bundle, fresh.chain, fresh.root_issued_at) == (None, "roundtable", "first-jti", started)


def test_a_seat_asks_the_exchange_to_move_a_grant_bound_to_another_seat(grants_on, monkeypatch) -> None:
    from motet.core.security.user_grants import lease_confirmation

    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_this_seat")
    asked: List[Dict[str, Any]] = []
    moved = mint_user_grant(grants_on, tenant_id="acme", principal_id="u1", root="r", cnf=lease_confirmation("sl_this_seat"))

    def exchange(grant, **kwargs):
        asked.append(kwargs)
        return moved

    monkeypatch.setattr(dispatch, "_exchange_on_seat", exchange)
    command = _command()
    command.distributed_context.resume_epoch = 2
    own = mint_user_grant(grants_on, tenant_id="acme", principal_id="u1", root=command.command_id,
                          cnf=lease_confirmation("sl_this_seat"))
    command.distributed_context.user_grant = own
    dispatch.remint_for_resume(command)                 # bound here, time left: nothing to ask
    assert asked == [] and command.distributed_context.user_grant == own
    command.distributed_context.user_grant = mint_user_grant(
        grants_on, tenant_id="acme", principal_id="u1", root=command.command_id, cnf=lease_confirmation("sl_other_seat"))
    dispatch.remint_for_resume(command)
    assert asked == [{"resume_command_id": command.command_id}] and command.distributed_context.user_grant == moved


def test_a_resume_re_mint_keeps_the_chain_and_restarts_its_clock(grants_on, monkeypatch) -> None:
    """A resumable command past its chain's day is re-minted at its resume even with time left on its grant, and
    the chain it belongs to (what a revocation names) is kept."""
    import time

    from motet.core.security.user_grants import GRANT_CHAIN_MAX_SECONDS

    command = _command()
    command.distributed_context.resume_epoch = 1
    old_chain = mint_user_grant(grants_on, tenant_id="acme", principal_id="u1", root=command.command_id,
                                root_issued_at=int(time.time() - GRANT_CHAIN_MAX_SECONDS - 60), chain="first-jti")
    command.distributed_context.user_grant = old_chain
    _journal(monkeypatch, command.command_id)
    dispatch.remint_for_resume(command)
    fresh = verify_user_grant(command.distributed_context.user_grant, grants_on.jwks())
    assert fresh.chain == "first-jti" and time.time() - fresh.root_issued_at < 60
