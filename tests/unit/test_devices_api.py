"""
Motet - Devices API and device registry tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Registration takes a device's public key and returns its token once,
    the relay's address and CA and the organization's broker public key;
    a malformed key is refused, and so is any registration on a stack with
    no device relay. A person lists and revokes only their own devices.
    The registry stores a token only hashed: a token checks out for its
    device until the device is revoked or its organization disabled; the
    broker reads a device's public key only for the device's owner; a
    revoked device's token, key and presence (offers, online entry) are
    gone.

Dependencies:
    - motet.interfaces.api.v1.devices: the router on a bare FastAPI app
    - motet.core.devices.registry: DeviceRegistry
    - tests.fixtures.memory_redis: MemoryRedis in place of Valkey

Usage:
    pytest tests/unit/test_devices_api.py -q

Notes:
    - The broker public key is faked (``broker_public_key``): the vault is
      ``test_vault_device_broker_key.py``'s.
"""

from __future__ import annotations

import base64
from typing import Any
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.core.devices.keys as broker_keys
import motet.core.devices.registry as registry_mod
from motet.core.devices.registry import DeviceRegistry
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.api.v1.devices import router
from tests.fixtures.memory_redis import MemoryRedis

PUBLIC = base64.b64encode(b"k" * 32).decode()
BROKER = b"B" * 32


@pytest.fixture()
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    fake = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: fake)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda tenant_id: tenant_id == "off")
    monkeypatch.setattr(broker_keys, "broker_public_key", lambda vault, tenant_id: BROKER)
    monkeypatch.setattr("motet.interfaces.api.v1.vault.get_vault_service", lambda: object())
    return fake


def _client(principal_id: str = "alice", tenant_id: str = "acme") -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: Principal(id=principal_id, tenant_id=tenant_id,
                                                                              roles=["user"])
    return TestClient(app)


def test_registration_returns_the_token_once_and_what_the_device_needs(redis: MemoryRedis, tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("MOTET_DEVICE_RELAY_PUBLIC_ADDRESS", "devices.example:6393")
    monkeypatch.setenv("MOTET_DEVICE_RELAY_CA_FILE", str(ca))
    r = _client().post("/api/v1/devices/register", json={"device_name": "laptop", "public_key": PUBLIC})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["device_token"].startswith("ld_") and body["relay_address"] == "devices.example:6393"
    assert body["relay_ca_pem"].startswith("-----BEGIN") and base64.b64decode(body["broker_public_key"]) == BROKER
    assert body["tenant_id"] == "acme" and body["principal_id"] == "alice"
    stored = " ".join(str(v) for v in redis._data.values())  # noqa: SLF001 - the token is never stored
    assert body["device_token"] not in stored


def test_a_bad_key_or_a_stack_without_a_relay_is_refused(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_DEVICE_RELAY_PUBLIC_ADDRESS", raising=False)
    assert _client().post("/api/v1/devices/register", json={"public_key": PUBLIC}).status_code == 503
    monkeypatch.setenv("MOTET_DEVICE_RELAY_PUBLIC_ADDRESS", "localhost:6393")
    short = base64.b64encode(b"k" * 16).decode()
    for bad in ("not base64!", short):
        r = _client().post("/api/v1/devices/register", json={"public_key": bad})
        assert r.status_code == 400, bad


def test_a_person_lists_and_revokes_only_their_own_devices(redis: MemoryRedis) -> None:
    registry = DeviceRegistry()
    mine, _ = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    theirs, _ = registry.register(principal_id="bob", tenant_id="acme", device_name="desktop", public_key=PUBLIC)
    listed = _client().get("/api/v1/devices").json()
    assert [d["device_id"] for d in listed] == [mine.device_id]
    assert (listed[0]["connected"], listed[0]["tools"]) == (False, None)  # registered, never linked
    # Linked: the list says it is connected and what it offered, by tool name.
    from motet.core.devices import presence

    mine_token = registry.register(principal_id="alice", tenant_id="acme", device_name="phone", public_key=PUBLIC)
    presence.mark_online([registry.connect(mine_token[1], mine_token[0].device_id).identity], True)
    presence.write_described("acme", mine_token[0].device_id, ["device_clipboard_read", "device_file_read", "nope"])
    by_name = {d["device_name"]: d for d in _client().get("/api/v1/devices").json()}
    assert by_name["phone"]["connected"] is True and by_name["laptop"]["connected"] is False
    assert by_name["phone"]["tools"] == ["core.device_clipboard_read", "core.device_file_read"]
    assert _client().delete(f"/api/v1/devices/{mine_token[0].device_id}").status_code == 204
    assert _client().delete(f"/api/v1/devices/{theirs.device_id}").status_code == 404
    assert _client().delete(f"/api/v1/devices/{mine.device_id}").status_code == 204
    assert _client().get("/api/v1/devices").json() == []


def test_a_token_checks_out_until_revoked_or_its_organization_is_disabled(redis: MemoryRedis) -> None:
    registry = DeviceRegistry()
    record, token = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    session = registry.connect(token, record.device_id).identity
    assert (session.device_id, session.principal_id, session.tenant_id) == (record.device_id, "alice", "acme")
    assert registry.connect(token + "x", record.device_id) is None
    assert registry.connect("not-a-token", record.device_id) is None
    assert registry.connect(token, "another-device") is None
    assert registry.list_devices("acme", "alice")[0].last_connected_at
    assert registry.revoke("acme", "alice", record.device_id)
    assert registry.connect(token, record.device_id) is None


def test_a_disabled_organizations_device_is_refused(redis: MemoryRedis) -> None:
    registry = DeviceRegistry()
    off, off_token = registry.register(principal_id="carol", tenant_id="off", device_name="x", public_key=PUBLIC)
    assert registry.connect(off_token, off.device_id) is None


def test_each_connect_hands_out_the_next_token_and_using_it_replaces_the_old(redis: MemoryRedis) -> None:
    registry = DeviceRegistry()
    record, first = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    second = registry.connect(first, record.device_id).next_token
    # A welcome the device never received: the token it holds still works and another is handed out.
    third = registry.connect(first, record.device_id).next_token
    assert second != third and second.startswith("ld_")
    # The device connects with the one it kept: that is its token now, the first is replaced.
    fourth = registry.connect(third, record.device_id).next_token
    assert registry.connect(second, record.device_id) is None  # a handed-out token not used is gone
    assert registry.connect(fourth, record.device_id) is not None


def test_a_replaced_token_used_again_revokes_the_device(redis: MemoryRedis) -> None:
    registry = DeviceRegistry()
    record, copied = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    kept = registry.connect(copied, record.device_id).next_token
    following = registry.connect(kept, record.device_id).next_token  # ``copied`` is replaced
    assert registry.connect(copied, record.device_id) is None
    assert registry.get("acme", record.device_id).revoked
    assert registry.connect(following, record.device_id) is None
    assert registry.public_key("acme", "alice", record.device_id) is None


def test_a_device_no_relay_held_for_30_days_is_revoked(redis: MemoryRedis) -> None:
    from datetime import datetime, timedelta, timezone

    registry = DeviceRegistry()
    record, token = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    start = datetime.now(timezone.utc)
    token = registry.connect(token, record.device_id, now=start + timedelta(days=29)).next_token
    token = registry.connect(token, record.device_id, now=start + timedelta(days=58)).next_token
    assert registry.connect(token, record.device_id, now=start + timedelta(days=89)) is None
    assert registry.get("acme", record.device_id).revoked


def test_a_device_that_goes_is_seen_then(redis: MemoryRedis) -> None:
    registry = DeviceRegistry()
    record, _token = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    redis.hset(f"acme:device_registry:meta:{record.device_id}", "last_seen_at", "2020-01-01T00:00:00Z")
    registry.mark_seen("acme", record.device_id)
    assert redis.hget(f"acme:device_registry:meta:{record.device_id}", "last_seen_at") > "2026"
    registry.mark_seen("acme", "no-such-device")
    assert not redis.exists("acme:device_registry:meta:no-such-device")


def test_the_broker_reads_a_key_only_for_its_owner_and_never_after_revocation(redis: MemoryRedis) -> None:
    registry = DeviceRegistry()
    record, _ = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    assert registry.public_key("acme", "alice", record.device_id) == b"k" * 32
    assert registry.public_key("acme", "bob", record.device_id) is None
    registry.revoke("acme", "alice", record.device_id)
    assert registry.public_key("acme", "alice", record.device_id) is None
    with pytest.raises(ValueError):
        registry_mod.decode_public_key(base64.b64encode(b"x" * 31).decode())


def test_a_revoked_device_leaves_no_presence(redis: MemoryRedis) -> None:
    from motet.core.devices import presence

    registry = DeviceRegistry()
    record, token = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    presence.mark_online([registry.connect(token, record.device_id).identity], True)
    presence.write_described("acme", record.device_id, ["device_file_read"])
    assert presence.visible_device_tools("acme", "alice") == {"core.device_file_read"}
    assert registry.revoke("acme", "alice", record.device_id)
    assert presence.visible_device_tools("acme", "alice") == set()
    assert redis.get(presence.offers_key("acme", record.device_id)) is None
    assert redis.zrange(presence.online_key("acme", "alice"), 0, -1) == []


def test_a_person_keeps_their_own_command_rules_for_their_device(redis: MemoryRedis) -> None:
    from motet.core.devices.registry import rules_key

    record, _ = DeviceRegistry().register(principal_id="alice", tenant_id="acme", device_name="laptop",
                                          public_key=PUBLIC)
    rules = f"/api/v1/devices/{record.device_id}/rules"
    added = _client().post(rules, json={"pattern": "git push *", "effect": "ask"})
    assert added.status_code == 201, added.text
    again = _client().post(rules, json={"pattern": "git push *", "effect": "ask"})
    assert again.json()["rule_id"] == added.json()["rule_id"]  # the same rule, once
    assert [(r["pattern"], r["effect"]) for r in _client().get(rules).json()] == [("git push *", "ask")]
    assert _client().post(rules, json={"pattern": "", "effect": "ask"}).status_code == 422
    assert _client().post(rules, json={"pattern": "x", "effect": "approve"}).status_code == 422  # the organization's
    assert _client("bob").get(rules).status_code == 404  # another person's device
    assert _client("bob").post(rules, json={"pattern": "x", "effect": "allow"}).status_code == 404
    assert _client().delete(f"{rules}/{added.json()['rule_id']}").status_code == 204
    assert _client().delete(f"{rules}/{added.json()['rule_id']}").status_code == 404
    _client().post(rules, json={"pattern": "ls *", "effect": "allow"})
    assert DeviceRegistry().revoke("acme", "alice", record.device_id)
    assert redis.hgetall(rules_key("acme", record.device_id)) == {}  # revoking drops them


def _admin_client(roles: list, tenant_id: str = "acme") -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: Principal(id="admin", tenant_id=tenant_id, roles=roles)
    return TestClient(app)


def test_the_organizations_admin_lists_every_live_device_without_keys_or_rules(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.devices.registry import Effect
    from motet.core.devices.presence import mark_online, write_described

    registry = DeviceRegistry()
    laptop, _ = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop", public_key=PUBLIC)
    desk, _ = registry.register(principal_id="bob", tenant_id="acme", device_name="desk", public_key=PUBLIC)
    old, _ = registry.register(principal_id="bob", tenant_id="acme", device_name="old", public_key=PUBLIC)
    registry.revoke("acme", "bob", old.device_id)
    registry.register(principal_id="eve", tenant_id="globex", device_name="theirs", public_key=PUBLIC)
    registry.add_rule("acme", "alice", laptop.device_id, pattern="git push *", effect=Effect.ASK)
    write_described("acme", laptop.device_id, ["device_shell"], shell={"sandboxed": False, "escalation": True})
    mark_online([SimpleNamespace(device_id=laptop.device_id, tenant_id="acme", principal_id="alice")], True)
    monkeypatch.setattr("motet.interfaces.api.v1.devices.resolve_principals", _no_names)

    body = _admin_client(["tenant-admin"]).get("/api/v1/devices/organization").json()
    rows = {d["device_name"]: d for d in body["devices"]}
    assert set(rows) == {"laptop", "desk"}
    assert (rows["laptop"]["connected"], rows["laptop"]["sandboxed"], rows["laptop"]["runs_outside_sandbox"],
            rows["laptop"]["rule_count"]) == (True, False, True, 1)
    assert (rows["desk"]["connected"], rows["desk"]["sandboxed"], rows["desk"]["rule_count"]) == (False, None, 0)
    assert "public_key" not in str(body) and PUBLIC not in str(body) and "git push" not in str(body)


async def _no_names(tenant_ids: Any, principal_ids: Any) -> dict:
    return {}


def test_a_member_cannot_list_the_organizations_devices(redis: MemoryRedis) -> None:
    assert _admin_client(["user"]).get("/api/v1/devices/organization").status_code == 403
    assert _admin_client(["motet-admin"], tenant_id="operator").get("/api/v1/devices/organization").status_code == 400
