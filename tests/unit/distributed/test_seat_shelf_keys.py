"""
Motet - Seat Shelf Key Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The platform's half of sealing a seat's warm snapshot in the bucket: one
    shelf key per seat alias, minted on the first start and wrapped under
    the tenant's KEK with an AAD that binds the tenant, the alias and the
    key id. A start carries the unwrapped key (never the KEK) and the
    record keeps the wrapped form; a re-start and a tenant's other workers
    get the same key; a key that does not open for its tenant or alias is
    refused; a KEK outage sends no key; a volume role takes its key from
    the bucket's manifest and never replaces one that does not open; a
    move's push carries the record's key. A tenant Valkey's key is minted
    and opened while that Valkey sleeps (the vault reads its tenant's KEK
    from the record), on any host and by any platform process. A push a
    host owes after an agent restart gets its record's key from the host
    observation; one no record can key is dropped on the host.

Dependencies:
    - motet.core.distributed.seats.shelf_keys: the module under test
    - motet.core.security.encryption_service: the real wrap and unwrap, with a test KEK in its cache
    - motet.core.distributed.seats.backends_firecracker: the start payload and the record
    - tests.fixtures.memory_vault, tests.fixtures.asleep_valkey: the real vault, with acme's Valkey asleep

Usage:
    pytest tests/unit/distributed/test_seat_shelf_keys.py -q

Notes:
    - The KEK is fixed test bytes in the service's cache; no vault is read.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

import motet.core.distributed.seats.backends_firecracker as fc_mod
from motet.core.distributed.seats import shelf_keys as sk
from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend
from motet.core.distributed.seats.roles import SeatStart
from motet.core.security.tenant_key_versions import KeyRow, fingerprint

KEK = bytes(range(100, 132))
OTHER_KEK = bytes(range(1, 33))


class _Response:
    def __init__(self, body: Dict[str, Any]) -> None:
        self._body, self.content, self.status_code, self.text = body, b"{}", 200, json.dumps(body)

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Dict[str, Any]:
        return dict(self._body)


def _service(keks: Dict[str, bytes]) -> Any:
    from motet.core.security.encryption_service import EncryptionService

    from motet.core.security.vault_service import CredentialAccessResponse

    rows = {f"encryption:tenant:{tenant_id}": KeyRow(key=kek).to_data() for tenant_id, kek in keks.items()}
    vault = MagicMock()
    # A wrap under a key no version of the row records makes the service read the row again once.
    vault.retrieve_credential.side_effect = lambda request: CredentialAccessResponse(
        success=request.credential_key in rows, credential_data=rows.get(request.credential_key),
        error_message=None if request.credential_key in rows else "Credential not found")
    service = EncryptionService(vault_service=vault)
    for tenant_id, kek in keks.items():
        service._key_cache[tenant_id] = (KeyRow(key=kek), time.monotonic())
    return service


@pytest.fixture()
def service(monkeypatch: pytest.MonkeyPatch) -> Any:
    svc = _service({"acme": KEK, "globex": OTHER_KEK})
    monkeypatch.setattr("motet.core.security.encryption_service._encryption_service", svc)
    return svc


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> Any:
    from motet.core.distributed.seats import registry as sr

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://kvm:9400")
    reg = sr.SeatRegistry(sr.MemorySeatStore())
    sr.set_seat_registry(reg)
    yield reg
    sr.set_seat_registry(None)


@pytest.fixture()
def wire(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """Every body the backend sends the host agent, as JSON text and as sent."""
    sent: Dict[str, Any] = {"bodies": [], "texts": [], "urls": [], "by_path": {},
                            "response": {"success": True, "snapshot_id": "tenant-acme-1"}}

    def _fake(method: str, url: str, **kwargs: Any) -> _Response:
        body = kwargs.get("json")
        sent["bodies"].append(json.loads(json.dumps(body)))
        sent["texts"].append(json.dumps(body))
        sent["urls"].append(url)
        for suffix, answer in (sent.get("by_path") or {}).items():
            if url.endswith(suffix):
                return _Response(answer)
        return _Response(sent["response"])

    monkeypatch.setattr(fc_mod, "portal_request", _fake)
    return sent


def test_a_minted_key_opens_only_for_its_tenant_and_alias(service: Any) -> None:
    grant = sk.mint("acme", "worker|acme", service=service)
    assert len(grant.key) == sk.KEY_BYTES and len(grant.key_id) == 16
    assert base64.b64encode(grant.key).decode() not in repr(grant)
    opened = sk.open_stored(grant.stored(), "acme", "worker|acme", service=service)
    assert opened.key == grant.key and opened.key_id == grant.key_id
    with pytest.raises(sk.ShelfKeyMismatch):
        sk.open_stored(grant.stored(), "acme", "bundle|acme|bundle_1", service=service)  # moved to another seat
    with pytest.raises(sk.ShelfKeyMismatch):
        sk.open_stored(grant.stored(), "globex", "worker|acme", service=service)  # another tenant's KEK
    forged = {**json.loads(grant.stored()), "key_id": "ffffffffffffffff"}
    with pytest.raises(sk.ShelfKeyMismatch):
        sk.open_stored(json.dumps(forged), "acme", "worker|acme", service=service)  # the id is bound too
    with pytest.raises(sk.ShelfKeyMismatch):
        sk.open_stored("not json", "acme", "worker|acme", service=service)


def test_a_key_opens_after_its_tenant_kek_is_rotated(service: Any) -> None:
    grant = sk.mint("acme", "worker|acme", service=service)
    new_kek = bytes(range(200, 232))
    service._key_cache["acme"] = (KeyRow(key=new_kek, version=2, derivation_version=1,
                                         versions={1: fingerprint(KEK)}), time.monotonic())
    service._version_cache[("acme", 1)] = (KEK, time.monotonic())  # the rotation keeps the old one
    assert sk.open_stored(grant.stored(), "acme", "worker|acme", service=service).key == grant.key


def test_the_alias_follows_what_the_host_names_a_seats_versions_by() -> None:
    assert sk.alias_for_payload({"shelf": "tenant", "tenant_id": "acme"}) == "worker|acme"
    assert sk.alias_for_payload({"shelf": "blank", "tenant_id": "acme"}) == "worker|acme"
    assert sk.alias_for_payload({"shelf": "blank"}) == ""  # a blank for nobody: no key
    assert sk.alias_for_payload({"shelf": "tenant", "tenant_id": "platform"}) == ""
    assert sk.alias_for_payload({"shelf": "mcp_server", "tenant_id": "acme", "service_id": "weather",
                                 "instance_key": "weather:acme:default"}) == "mcp_server|acme|weather|weather:acme:default"
    assert sk.alias_for_payload({"shelf": "workspace", "tenant_id": "acme", "service_id": "stack",
                                 "instance_key": "wk", "volume_id": "ws-1"}) == "workspace|acme|ws-1"
    assert sk.alias_for_payload({"shelf": "valkey", "tenant_id": "acme", "volume_id": "vk"}) == "valkey|acme|vk"
    assert sk.alias_for_payload({"shelf": "bundle", "tenant_id": "acme", "instance_key": "bundle_1"}) == "bundle|acme|bundle_1"


def test_a_start_carries_the_key_and_the_record_keeps_only_the_wrapped_form(
    service: Any, registry: Any, wire: Dict[str, Any],
) -> None:
    backend = FirecrackerSeatBackend("http://kvm:9400")
    result = backend.start_seat(SeatStart(role="worker", seat_id="core_a1", tenant_id="acme"))
    assert result["success"] is True and fc_mod.SHELF_KEY_RESULT not in result
    sent = wire["bodies"][-1]["shelf_key"]
    key = base64.b64decode(sent["key"])
    assert len(key) == 32 and sent["wrapped"]["key_id"] == sent["key_id"]
    assert sent["wrapped"]["tenant_id"] == "acme" and sent["wrapped"]["alias"] == "worker|acme"
    stored = registry.get("core_a1").fields[sk.SHELF_KEY_FIELD]
    assert json.loads(stored) == sent["wrapped"] and sent["key"] not in stored
    assert sk.SHELF_KEY_FIELD not in registry.get("core_a1").public_dict()["fields"]
    # The same seat started again, and the tenant's other worker, get the same key.
    backend.start_seat(SeatStart(role="worker", seat_id="core_a1", tenant_id="acme"))
    assert wire["bodies"][-1]["shelf_key"]["key_id"] == sent["key_id"]
    backend.start_seat(SeatStart(role="worker", seat_id="core_a2", tenant_id="acme"))
    assert wire["bodies"][-1]["shelf_key"]["key_id"] == sent["key_id"]
    assert base64.b64decode(wire["bodies"][-1]["shelf_key"]["key"]) == key
    # Another seat identity gets its own key.
    backend.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
    assert wire["bodies"][-1]["shelf_key"]["key_id"] != sent["key_id"]


def test_the_host_agent_never_sees_a_kek(service: Any, registry: Any, wire: Dict[str, Any]) -> None:
    backend = FirecrackerSeatBackend("http://kvm:9400")
    backend.start_seat(SeatStart(role="worker", seat_id="core_a1", tenant_id="acme"))
    backend.start_seat(SeatStart(role="valkey", seat_id="valkey_acme", tenant_id="acme",
                                 options={"volume_id": "valkey_acme", "valkey_password": "pw"}))
    for text in wire["texts"]:
        for form in (KEK.hex(), base64.b64encode(KEK).decode(), KEK.decode("latin-1")):
            assert form not in text
    for body in wire["bodies"]:
        assert base64.b64decode(body["shelf_key"]["key"]) != KEK
        assert set(body["shelf_key"]) == {"key_id", "key", "wrapped"}
        assert "kek" not in json.dumps(body["shelf_key"]["wrapped"]).replace("kek_fingerprint_sha256", "")


def test_a_kek_outage_sends_no_key_and_the_start_goes_on(
    service: Any, registry: Any, wire: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.security.encryption_service import EncryptionError

    def _down(*a: Any, **k: Any) -> Any:
        raise EncryptionError("vault unreachable")

    monkeypatch.setattr(service, "wrap_key", _down)
    seen = []
    monkeypatch.setattr(sk.logger, "error", lambda event, **kw: seen.append((event, kw)))
    backend = FirecrackerSeatBackend("http://kvm:9400")
    assert backend.start_seat(SeatStart(role="worker", seat_id="core_a1", tenant_id="acme"))["success"] is True
    assert "shelf_key" not in wire["bodies"][-1]
    assert seen and seen[0][0] == "shelf_key_unavailable" and seen[0][1]["stage"] == "wrap"
    assert sk.SHELF_KEY_FIELD not in registry.get("core_a1").fields


def test_a_stored_key_that_does_not_open_is_replaced_for_a_cache_and_never_for_a_volume(
    service: Any, registry: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors = []
    monkeypatch.setattr(sk.logger, "error", lambda event, **kw: errors.append(event))
    foreign = sk.mint("globex", "worker|globex", service=service).stored()
    registry.record_start("core_a1", role="worker", tenant_id="acme", host_id="h1", fields={sk.SHELF_KEY_FIELD: foreign})
    replaced = sk.resolve_for_start(registry, {"seat_id": "core_a1", "shelf": "tenant", "tenant_id": "acme"},
                                    service=service)
    assert replaced is not None and replaced.key_id != json.loads(foreign)["key_id"] and "shelf_key_mismatch" in errors
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="h1",
                          fields={"volume_id": "vk", sk.SHELF_KEY_FIELD: foreign})
    payload = {"seat_id": "valkey_acme", "shelf": "valkey", "tenant_id": "acme", "volume_id": "vk"}
    assert sk.resolve_for_start(registry, payload, service=service) is None  # its volume fails; nothing replaced
    assert registry.get("valkey_acme").fields[sk.SHELF_KEY_FIELD] == foreign


def test_a_volume_role_takes_its_key_from_the_bucket_and_a_bucket_outage_sends_none(service: Any, registry: Any) -> None:
    first = sk.mint("acme", "workspace|acme|ws-1", service=service)
    # What the host wrote into the volume's manifest: {v, key_id, wrapped}.
    sealed = {"v": 1, "key_id": first.key_id, "wrapped": first.stored_dict()}
    payload = {"seat_id": "ws_9", "shelf": "workspace", "tenant_id": "acme", "volume_id": "ws-1"}
    found = sk.resolve_for_start(registry, payload, service=service, volume_seal=lambda vid: sk.stored_from_seal(sealed))
    assert found is not None and found.key == first.key
    # No sealed copy in the bucket: a new key.
    fresh = sk.resolve_for_start(registry, payload, service=service, volume_seal=lambda vid: None)
    assert fresh is not None and fresh.key_id != first.key_id

    registry.store.delete(sk.mint_slot_key("workspace|acme|ws-1"))  # the key just minted is held there for a while

    def _down(vid: str) -> Any:
        raise RuntimeError("bucket unreachable")

    assert sk.resolve_for_start(registry, payload, service=service, volume_seal=_down) is None
    # A one-call workspace's volume is never in the bucket: not asked.
    assert sk.resolve_for_start(registry, {**payload, "fresh_volume": True}, service=service, volume_seal=_down) is not None


def test_a_start_with_a_hint_takes_the_key_of_the_record_that_holds_that_version(service: Any, registry: Any) -> None:
    older = sk.mint("acme", "worker|acme", service=service)
    newer = sk.mint("acme", "worker|acme", service=service)
    for seat_id, grant, version in (("core_a1", older, "tenant-acme-1726400100"), ("core_a2", newer, "tenant-acme-1726400200")):
        registry.record_start(seat_id, role="worker", tenant_id="acme", host_id="h1",
                              fields={sk.SHELF_KEY_FIELD: grant.stored()})
        registry.record_release(seat_id, "hibernated", snapshot_id=version)
    payload = {"seat_id": "core_a3", "shelf": "tenant", "tenant_id": "acme", "snapshot_hint": "tenant-acme-1726400100"}
    assert sk.resolve_for_start(registry, payload, service=service).key_id == older.key_id


def test_the_record_keeps_its_key_across_a_reserve_and_a_restart(registry: Any) -> None:
    registry.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="h1",
                          fields={sk.SHELF_KEY_FIELD: "wrapped-1", "bundle_id": "sales"})
    registry.record_release("bundle_1", "hibernated", snapshot_id="bundle-bundle_1-1726400100")
    registry.reserve("bundle_1", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    assert registry.get("bundle_1").fields[sk.SHELF_KEY_FIELD] == "wrapped-1"
    registry.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    assert registry.get("bundle_1").fields[sk.SHELF_KEY_FIELD] == "wrapped-1"
    registry.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="h1",
                          fields={sk.SHELF_KEY_FIELD: "wrapped-2"})
    assert registry.get("bundle_1").fields[sk.SHELF_KEY_FIELD] == "wrapped-2"
    registry.record_discard("bundle_1")  # a discard retires the key with the record
    assert registry.get("bundle_1") is None


def test_a_running_seats_re_ensure_records_the_key_it_was_given(service: Any, registry: Any, wire: Dict[str, Any]) -> None:
    registry.record_start("media_1", role="media", tenant_id="acme", host_id="fc-host-1", instance_key="media_1")
    wire["response"] = {"success": True, "note": "already_running", "snapshot_id": "media-1"}
    FirecrackerSeatBackend("http://kvm:9400").start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
    stored = registry.get("media_1").fields.get(sk.SHELF_KEY_FIELD)
    assert stored and json.loads(stored)["key_id"] == wire["bodies"][-1]["shelf_key"]["key_id"]


def test_a_moves_push_is_sealed_under_the_records_key(service: Any, registry: Any, wire: Dict[str, Any]) -> None:
    grant = sk.mint("acme", "workspace|acme|ws-1", service=service)
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "ws-1", sk.SHELF_KEY_FIELD: grant.stored()})
    registry.record_release("workspace_1", "stopped")
    wire["response"] = {"success": True, "volume_pushed": True}
    backend = FirecrackerSeatBackend("http://kvm:9400")
    backend.push_snapshot("", volume_id="ws-1", wait_seconds=1.0, record=registry.get("workspace_1"))
    body = wire["bodies"][-1]
    assert body["alias"] == "workspace-ws-1" and body["shelf_key"]["key_id"] == grant.key_id
    assert base64.b64decode(body["shelf_key"]["key"]) == grant.key
    # A record with no key pushes with none: the host pushes nothing.
    registry.record_start("workspace_2", role="workspace", tenant_id="acme", host_id="fc-host-1", fields={"volume_id": "ws-2"})
    backend.push_snapshot("", volume_id="ws-2", wait_seconds=1.0, record=registry.get("workspace_2"))
    assert "shelf_key" not in wire["bodies"][-1]


def test_a_moves_target_is_asked_to_fetch_under_the_records_key_and_the_confirmed_generation(
        service: Any, registry: Any, wire: Dict[str, Any]) -> None:
    grant = sk.mint("acme", "valkey|acme|valkey_acme", service=service)
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "valkey_acme", sk.SHELF_KEY_FIELD: grant.stored()})
    registry.record_release("valkey_acme", "stopped")
    record = registry.get("valkey_acme")
    target = FirecrackerSeatBackend("http://kvm2:9400")
    target.registry_host_id = "fc-host-2"
    asked = len(wire["bodies"])
    # Nothing confirmed in the bucket: there is no newest copy to fetch, and the host is not asked.
    assert target.pull_ahead("", volume_id="valkey_acme", record=record, wait_seconds=5.0)["note"] == "nothing_to_pull"
    assert len(wire["bodies"]) == asked
    sk.note_volume_push(registry, "valkey_acme", "queued", 3, seat_id="valkey_acme", host_id="fc-host-1")
    sk.confirm_volume_seal(registry, "valkey_acme", 3, seat_id="valkey_acme")
    wire["response"] = {"success": True, "volume": "present"}
    assert target.pull_ahead("v-1", volume_id="valkey_acme", record=record, wait_seconds=5.0)["success"]
    body = wire["bodies"][-1]
    assert (body["snapshot_id"], body["volume_id"], body["alias"]) == ("v-1", "valkey_acme", "valkey-valkey_acme")
    assert body["volume_seal_gen"] == 3 and body["shelf_key"]["key_id"] == grant.key_id


def test_a_bucket_manifests_seal_rebuilds_the_records_key(service: Any) -> None:
    """The inventory's bucket row carries the key the manifest names, so a rebuilt record opens its versions."""
    grant = sk.mint("acme", "worker|acme", service=service)
    stored = sk.stored_from_seal({"v": 1, "key_id": grant.key_id, "wrapped": grant.stored_dict()})
    assert sk.open_stored(stored, "acme", "worker|acme", service=service).key == grant.key
    assert sk.stored_from_seal(None) == "" and sk.stored_from_seal({"v": 1}) == ""


def test_a_key_survives_two_kek_rotations_because_each_start_rewraps_it(
    service: Any, registry: Any, wire: Dict[str, Any],
) -> None:
    import hashlib

    backend = FirecrackerSeatBackend("http://kvm:9400")
    start = SeatStart(role="valkey", seat_id="valkey_acme", tenant_id="acme",
                      options={"volume_id": "valkey_acme", "valkey_password": "pw"})
    backend.start_seat(start)
    first = wire["bodies"][-1]["shelf_key"]
    keks = [KEK, bytes(range(40, 72)), bytes(range(150, 182))]
    for version, (old, new) in enumerate(zip(keks, keks[1:]), start=1):
        # A rotation: the new KEK current, the one before kept as a version (the older ones not read here).
        service._key_cache["acme"] = (KeyRow(key=new, version=version + 1, derivation_version=1,
                                             versions={n + 1: fingerprint(k) for n, k in enumerate(keks[:version])}),
                                      time.monotonic())
        service._version_cache.clear()
        service._version_cache[("acme", version)] = (old, time.monotonic())
        backend.start_seat(start)
        sent = wire["bodies"][-1]["shelf_key"]
        assert sent["key_id"] == first["key_id"] and sent["key"] == first["key"]  # the same key
        stored = json.loads(registry.get("valkey_acme").fields[sk.SHELF_KEY_FIELD])
        assert stored["kek_fingerprint_sha256"] == hashlib.sha256(new).hexdigest()  # wrapped again under the new KEK
        assert sent["wrapped"]["kek_fingerprint_sha256"] == stored["kek_fingerprint_sha256"]  # and so the next manifests
    # Only the current KEK is read: the key opens from the record, wrapped again under it.
    service._version_cache.clear()
    assert sk.key_for_record(registry.get("valkey_acme"), service=service).key == base64.b64decode(first["key"])


def _valkey_start(seat_id: str = "valkey_acme", volume_id: str = "vk-acme") -> SeatStart:
    return SeatStart(role="valkey", seat_id=seat_id, tenant_id="acme",
                     options={"volume_id": volume_id, "valkey_password": "pw"})


def test_a_volumes_generations_go_with_every_start_and_a_release_makes_one_pending_until_a_host_confirms_it(
    service: Any, registry: Any, wire: Dict[str, Any],
) -> None:
    backend = FirecrackerSeatBackend("http://kvm:9400")
    sk.confirm_volume_seal(registry, "vk-acme", 3)
    wire["response"] = {"success": True, "snapshot_id": "valkey.xsmall-1", "service": {"host": "10.77.6.2", "port": 6379}}
    backend.start_seat(_valkey_start())
    assert wire["bodies"][-1]["volume_seal_gen"] == 3 and "volume_seal_pending" not in wire["bodies"][-1]
    # The release answers the generation its push goes up at: pending, not confirmed.
    wire["response"] = {"success": True, "outcome": "stopped", "volume_id": "vk-acme",
                        "volume_push": {"state": "queued", "volume_id": "vk-acme", "gen": 4}}
    backend.stop_seat("valkey_acme")
    assert sk.volume_seal_state(registry, "vk-acme") == (3, 4)
    # Until a host confirms it, a start holds the bucket to 3..4: the push may have failed.
    wire["response"] = {"success": True, "snapshot_id": "valkey.xsmall-1", "service": {"host": "10.77.6.2", "port": 6379}}
    backend.start_seat(_valkey_start())
    assert (wire["bodies"][-1]["volume_seal_gen"], wire["bodies"][-1]["volume_seal_pending"]) == (3, 4)
    # A host's /shelf reports the volume as the bucket's sealed copy at 4: confirmed.
    wire["by_path"] = {"/shelf": {"seats": [], "snapshots": [], "volumes": [
        {"volume_id": "vk-acme", "pushed": True, "sealed_gen": 4}, {"volume_id": "ws-x", "sealed_gen": 0}]}}
    observation = backend.observe_host()
    assert observation is not None and observation["sealed_volumes"] == {"vk-acme": 4}
    assert sk.volume_seal_state(registry, "vk-acme") == (4, 0)
    wire["by_path"] = {}
    backend.start_seat(_valkey_start())
    assert wire["bodies"][-1]["volume_seal_gen"] == 4 and "volume_seal_pending" not in wire["bodies"][-1]
    # An ``unchanged`` release names the copy already there: it confirms.
    sk.note_volume_push(registry, "vk-acme", "queued", 5)
    sk.note_volume_push(registry, "vk-acme", "unchanged", 5)
    assert sk.volume_seal_state(registry, "vk-acme") == (5, 0)
    # A host reporting an older copy confirms nothing.
    sk.confirm_volume_seal(registry, "vk-acme", 2)
    assert sk.volume_seal_state(registry, "vk-acme") == (5, 0)


def test_a_new_seat_record_for_the_same_volume_keeps_its_generations(service: Any, registry: Any, wire: Dict[str, Any]) -> None:
    """The generations are the volume's, not the record's: a discarded record or a re-mint does not reset them."""
    backend = FirecrackerSeatBackend("http://kvm:9400")
    sk.confirm_volume_seal(registry, "ws-1", 7, seat_id="")
    registry.record_start("ws_old", role="workspace", tenant_id="acme", host_id="fc-host-1", fields={"volume_id": "ws-1"})
    registry.record_discard("ws_old")  # the record goes, the volume stays
    backend.start_seat(SeatStart(role="workspace", seat_id="ws_new", tenant_id="acme",
                                 options={"image_stack": "code", "volume_id": "ws-1", "workspace_key": "k",
                                          "owner_seat_id": "core_1"}))
    assert wire["bodies"][-1]["volume_seal_gen"] == 7
    # A volume with none recorded sends none (the host then takes the bucket's own generation).
    backend.start_seat(SeatStart(role="workspace", seat_id="ws_other", tenant_id="acme",
                                 options={"image_stack": "code", "volume_id": "ws-2", "workspace_key": "k2",
                                          "owner_seat_id": "core_1"}))
    assert "volume_seal_gen" not in wire["bodies"][-1]
    # Valkey lost the volume's entry: the copy a record keeps stands in.
    sk.note_volume_push(registry, "ws-1", "queued", 8, seat_id="ws_new")
    registry.store.delete(sk.volume_seal_key("ws-1"))
    assert sk.volume_seal_state(registry, "ws-1", registry.get("ws_new")) == (7, 8)


def test_a_discard_that_drops_the_volume_forgets_its_generations(service: Any, registry: Any, wire: Dict[str, Any]) -> None:
    sk.confirm_volume_seal(registry, "ws-1", 3)
    registry.record_start("ws_1", role="workspace", tenant_id="acme", host_id="fc-host-1", fields={"volume_id": "ws-1"})
    wire["response"] = {"success": True, "volume_deleted": True}
    FirecrackerSeatBackend("http://kvm:9400").discard_seat("ws_1")
    assert sk.volume_seal_state(registry, "ws-1") == (0, 0)


def test_the_fences_discard_keeps_the_volumes_copy_and_generations_for_a_blank_restart(
    service: Any, registry: Any, wire: Dict[str, Any],
) -> None:
    """A tenant Valkey refused as stale: its snapshot goes, its volume's bucket copy and generation stay, and the
    restart is blank, never pulled, and pushes above the copy it replaces."""
    backend = FirecrackerSeatBackend("http://kvm:9400")
    sk.confirm_volume_seal(registry, "valkey_acme", 31)
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="fc-host-1",
                          snapshot_id="valkey-valkey_acme-1797783150", fields={"volume_id": "valkey_acme"})
    wire["response"] = {"success": True}
    backend.discard_seat("valkey_acme", "valkey_acme", keep_volume_history=True)
    forget = wire["bodies"][-1]
    assert forget["snapshot_id"] == "valkey-valkey_acme-1797783150" and not forget.get("volume_id")
    assert sk.volume_seal_state(registry, "valkey_acme") == (31, 0) and registry.get("valkey_acme") is None
    backend.start_seat(SeatStart(role="valkey", seat_id="valkey_acme", tenant_id="acme", snapshot_hint="valkey-old",
                                 options={"volume_id": "valkey_acme", "valkey_password": "pw", "fresh_volume": True}))
    start = wire["bodies"][-1]
    assert start["fresh_volume"] is True and "snapshot_hint" not in start and start["volume_seal_gen"] == 31
    # A discard without it drops the volume and its generations, as before.
    sk.confirm_volume_seal(registry, "valkey_acme", 31)
    wire["response"] = {"success": True, "volume_deleted": True}
    backend.discard_seat("valkey_acme", "valkey_acme")
    assert wire["bodies"][-1]["volume_id"] == "valkey_acme" and sk.volume_seal_state(registry, "valkey_acme") == (0, 0)


def test_a_release_that_pushed_nothing_for_want_of_a_key_is_pushed_under_the_records_key(
    service: Any, registry: Any, wire: Dict[str, Any],
) -> None:
    grant = sk.mint("acme", "valkey|acme|vk-acme", service=service)
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "vk-acme", sk.SHELF_KEY_FIELD: grant.stored()})
    sk.confirm_volume_seal(registry, "vk-acme", 2)
    wire["response"] = {"success": True, "outcome": "stopped", "volume_id": "vk-acme",
                        "volume_push": {"state": "no_key", "volume_id": "vk-acme"}}
    wire["by_path"] = {"/shelf/push": {"success": True, "volume_push": {"state": "queued", "volume_id": "vk-acme",
                                                                        "gen": 3}}}
    FirecrackerSeatBackend("http://kvm:9400").stop_seat("valkey_acme")
    assert wire["urls"][-1].endswith("/shelf/push")
    push = wire["bodies"][-1]
    assert push["volume_id"] == "vk-acme" and push["alias"] == "valkey-vk-acme" and push["volume_seal_gen"] == 2
    assert push["shelf_key"]["key_id"] == grant.key_id
    assert sk.volume_seal_state(registry, "vk-acme") == (2, 3)  # pending until a host confirms the upload


def test_two_first_starts_of_one_alias_at_once_share_one_key(service: Any, registry: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    first = sk.resolve_for_start(registry, {"seat_id": "core_a1", "shelf": "tenant", "tenant_id": "acme"}, service=service)
    assert first is not None
    # A second start that read the mint slot before the first one set it: its own mint loses the compare-and-set.
    real_get = registry.store.get
    calls = {"n": 0}

    def _get_missing_once(key: str) -> Any:
        if key == sk.mint_slot_key("worker|acme") and calls["n"] == 0:
            calls["n"] += 1
            return None
        return real_get(key)

    monkeypatch.setattr(registry.store, "get", _get_missing_once)
    second = sk.resolve_for_start(registry, {"seat_id": "core_a2", "shelf": "tenant", "tenant_id": "acme"}, service=service)
    assert second is not None and second.key_id == first.key_id and second.key == first.key and calls["n"] == 1


@pytest.fixture()
def vault(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The real vault on a MemoryRedis and the in-memory record, with acme's KEK minted while its Valkey is awake."""
    from motet.core.security.encryption_service import EncryptionService
    from motet.core.workers import events as events_module
    from tests.fixtures.memory_vault import memory_vault

    monkeypatch.setattr(events_module.global_bus, "publish", lambda event: None)
    vault_service = memory_vault(monkeypatch)[0]
    EncryptionService(vault_service=vault_service).get_tenant_key("acme")
    return vault_service


def _platform_process(vault: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A platform process's encryption service with nothing cached (a worker that never read acme's KEK)."""
    from motet.core.security.encryption_service import EncryptionService

    svc = EncryptionService(vault_service=vault)
    monkeypatch.setattr("motet.core.security.encryption_service._encryption_service", svc)
    return svc


def test_a_tenant_valkeys_key_is_minted_and_opened_while_that_valkey_sleeps(
    vault: Any, registry: Any, wire: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures.asleep_valkey import AsleepValkey

    vault.redis = AsleepValkey(vault.redis, {"acme"})  # the start below is the one that wakes it
    _platform_process(vault, monkeypatch)
    start = SeatStart(role="valkey", seat_id="valkey_acme", tenant_id="acme",
                      options={"volume_id": "valkey_acme", "valkey_password": "pw"})
    assert FirecrackerSeatBackend("http://kvm:9400").start_seat(start)["success"] is True
    minted = wire["bodies"][-1]["shelf_key"]
    assert minted["wrapped"]["alias"] == "valkey|acme|valkey_acme" and minted["wrapped"]["tenant_id"] == "acme"
    registry.record_release("valkey_acme", "hibernated", snapshot_id="valkey-valkey_acme-1795239691")

    # Woken again, on another host, by another platform process that never read acme's KEK: the same key.
    other = _platform_process(vault, monkeypatch)
    assert FirecrackerSeatBackend("http://kvm-2:9400").start_seat(start)["success"] is True
    assert wire["urls"][-1].startswith("http://kvm-2:9400")
    again = wire["bodies"][-1]["shelf_key"]
    assert again["key_id"] == minted["key_id"] and again["key"] == minted["key"]
    assert sk.key_for_record(registry.get("valkey_acme"), service=other).key == base64.b64decode(minted["key"])
    assert vault.redis.refused and all("pipeline" in r for r in vault.redis.refused)  # nothing written to it


def test_a_valkey_key_minted_while_asleep_opens_only_for_its_tenant_and_alias(
    vault: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.security.encryption_service import EncryptionService
    from tests.fixtures.asleep_valkey import AsleepValkey

    EncryptionService(vault_service=vault).get_tenant_key("globex")
    vault.redis = AsleepValkey(vault.redis, {"acme", "globex"})
    svc = _platform_process(vault, monkeypatch)
    grant = sk.mint("acme", "valkey|acme|valkey_acme", service=svc)
    assert sk.open_stored(grant.stored(), "acme", "valkey|acme|valkey_acme", service=svc).key == grant.key
    with pytest.raises(sk.ShelfKeyMismatch):
        sk.open_stored(grant.stored(), "globex", "valkey|acme|valkey_acme", service=svc)  # another tenant's KEK
    with pytest.raises(sk.ShelfKeyMismatch):
        sk.open_stored(grant.stored(), "acme", "valkey|acme|valkey_other", service=svc)  # another volume


def test_a_non_valkey_seat_still_reads_its_tenant_kek_through_its_awake_valkey(
    vault: Any, registry: Any, wire: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker's start reads its tenant's domain first, which waits for the wake: its KEK comes through Valkey."""
    _platform_process(vault, monkeypatch)

    def _not_here(*a: Any, **k: Any) -> Any:
        raise AssertionError("a worker's KEK read went round its Valkey")

    monkeypatch.setattr(vault, "_read_record_only", _not_here)
    assert FirecrackerSeatBackend("http://kvm:9400").start_seat(
        SeatStart(role="worker", seat_id="core_a1", tenant_id="acme"))["success"] is True
    assert wire["bodies"][-1]["shelf_key"]["wrapped"]["alias"] == "worker|acme"
    assert vault.redis.exists("acme:vault:credential:encryption:tenant:acme")  # read through Valkey and kept there


def test_a_volume_start_whose_stored_keys_all_fail_says_so(
    service: Any, registry: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list = []
    monkeypatch.setattr(sk.logger, "error", lambda event, **kw: errors.append((event, kw)))
    foreign = sk.mint("globex", "valkey|globex|vk", service=service).stored()
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="h1",
                          fields={"volume_id": "vk", sk.SHELF_KEY_FIELD: foreign})
    payload = {"seat_id": "valkey_acme", "shelf": "valkey", "tenant_id": "acme", "volume_id": "vk"}
    assert sk.resolve_for_start(registry, payload, service=service, volume_seal=lambda vid: None) is None
    last = errors[-1]
    assert last[0] == "shelf_key_unavailable" and last[1]["stage"] == "none_opens" and last[1]["sources"] == ["record"]


def test_an_owed_push_gets_its_records_key_and_one_no_record_can_key_is_dropped(
    service: Any, registry: Any, wire: Dict[str, Any],
) -> None:
    """After an agent restart the host owes pushes it has no key for: the observation sends each its record's key."""
    grant = sk.mint("acme", "workspace|acme|ws-1", service=service)
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "ws-1", sk.SHELF_KEY_FIELD: grant.stored()})
    registry.record_release("workspace_1", "stopped")
    sk.note_volume_push(registry, "ws-1", "queued", 2)  # the release's push, which the restart dropped
    registry.record_start("workspace_3", role="workspace", tenant_id="acme", host_id="fc-host-2",
                          fields={"volume_id": "ws-3", sk.SHELF_KEY_FIELD: grant.stored()})
    registry.record_release("workspace_3", "stopped")
    registry.record_start("workspace_4", role="workspace", tenant_id="acme", host_id="fc-host-1", fields={"volume_id": "ws-4"})
    registry.record_release("workspace_4", "stopped")
    # A workspace started again on this host while its push was owed: its own release pushes it.
    registry.record_start("workspace_5", role="workspace", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "ws-5", sk.SHELF_KEY_FIELD: grant.stored()})
    owed = [
        {"kind": "volume", "ident": "ws-1", "seat_id": "workspace_1", "due": True, "submitted_at": 11.5},
        {"kind": "volume", "ident": "ws-2", "seat_id": "gone", "due": True, "submitted_at": 12.5},
        {"kind": "volume", "ident": "ws-3", "seat_id": "workspace_3", "due": True, "submitted_at": 13.5},
        {"kind": "volume", "ident": "ws-4", "seat_id": "workspace_4", "due": True, "submitted_at": 14.5},
        {"kind": "volume", "ident": "ws-5", "seat_id": "workspace_5", "due": True, "submitted_at": 15.5},
        {"kind": "volume", "ident": "ws-9", "seat_id": "workspace_1", "due": False},  # waiting out its retry time
    ]
    wire["by_path"] = {
        "/shelf": {"seats": [], "snapshots": [], "volumes": [],
                   "shelf_sync": {"configured": True, "owed": {"count": 6, "waiting_for_key": 6, "due": 5, "entries": owed}}},
        "/shelf/push": {"success": True, "queued_now": ["volume:ws-1"],
                        "volume_push": {"state": "queued", "volume_id": "ws-1", "gen": 3}},
        "/shelf/owed/drop": {"success": True, "dropped": True},
    }
    observation = FirecrackerSeatBackend("http://kvm:9400").observe_host()
    assert observation is not None
    # The cached observation keeps the counts, not the list.
    assert observation["shelf_sync"]["owed"] == {"count": 6, "waiting_for_key": 6, "due": 5}
    sent = [(url.rsplit(":9400", 1)[-1], body) for url, body in zip(wire["urls"], wire["bodies"])]
    pushes = [body for path, body in sent if path == "/shelf/push"]
    assert len(pushes) == 1 and pushes[0]["volume_id"] == "ws-1" and pushes[0]["seat_id"] == "workspace_1"
    assert pushes[0]["shelf_key"]["key_id"] == grant.key_id
    assert (pushes[0]["volume_seal_gen"], pushes[0]["volume_seal_pending"]) == (0, 2)
    assert sk.volume_seal_state(registry, "ws-1")[1] == 3  # the retry's generation is pending until a host confirms it
    drops = {body["ident"]: (body["reason"], body["submitted_at"]) for path, body in sent if path == "/shelf/owed/drop"}
    assert drops == {"ws-2": ("no record", 12.5), "ws-3": ("the seat lives on fc-host-2", 13.5),
                     "ws-4": ("the record holds no shelf key", 14.5), "ws-5": ("the seat is running", 15.5)}


def test_an_owed_push_the_host_did_not_take_is_not_counted_as_sent(
    service: Any, registry: Any, wire: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key that does not open reaches the host as none: the answer queues nothing, and that is not a send."""
    grant = sk.mint("acme", "workspace|acme|ws-1", service=service)
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "ws-1", sk.SHELF_KEY_FIELD: grant.stored()})
    registry.record_release("workspace_1", "stopped")
    events: List[str] = []
    monkeypatch.setattr(fc_mod.logger, "info", lambda event, **kw: events.append(f"info:{event}"))
    monkeypatch.setattr(fc_mod.logger, "warning", lambda event, **kw: events.append(f"warning:{event}"))
    shelf = {"seats": [], "snapshots": [], "volumes": [], "shelf_sync": {"owed": {"entries": [
        {"kind": "volume", "ident": "ws-1", "seat_id": "workspace_1", "due": True, "submitted_at": 1.5}]}}}
    for push_answer, expected in (
        ({"success": True, "queued_now": [], "volume_push": {"state": "no_key", "volume_id": "ws-1"}}, "warning:shelf_owed_key_not_sent"),
        ({"success": True, "queued_now": [], "already_queued": ["volume:ws-1"]}, "info:shelf_owed_key_sent"),
        ({"success": True, "queued_now": ["volume:ws-1"], "volume_push": {"state": "queued", "volume_id": "ws-1", "gen": 2}},
         "info:shelf_owed_key_sent"),
    ):
        events.clear()
        wire["by_path"] = {"/shelf": shelf, "/shelf/push": push_answer}
        FirecrackerSeatBackend("http://kvm:9400").observe_host()
        assert expected in events, (push_answer, events)


# --- which host's copy of a volume is the newest (``VolumeCopy``) ---


def _hosts(registry: Any, **states: str) -> None:
    from motet.core.distributed.seats.registry import SeatHost

    for name, state in states.items():
        registry.upsert_host(SeatHost(host_id=name.replace("_", "-"), agent_url=f"http://{name}:9400", state=state))


def test_the_entry_says_which_hosts_copy_is_the_newest(registry: Any) -> None:
    assert sk.volume_copy(registry, "vk").newest_on("h1")  # nothing was ever recorded: whoever has a file
    before, claimed = sk.claim_volume(registry, "vk", "h1")
    assert claimed == sk.VolumeCopy(host="h1", open=True) and claimed.newest_on("h1") and not claimed.newest_on("h2")
    sk.unclaim_volume(registry, "vk", before, claimed)
    assert sk.volume_copy(registry, "vk") == before
    # A release: the host's copy is the newest until its upload is confirmed, then the bucket's is.
    sk.claim_volume(registry, "vk", "h1")
    sk.note_volume_push(registry, "vk", "queued", 1, host_id="h1")
    assert sk.volume_copy(registry, "vk") == sk.VolumeCopy(gen=0, pending=1, host="h1")
    sk.confirm_volume_seal(registry, "vk", 1)
    assert sk.volume_copy(registry, "vk") == sk.VolumeCopy(gen=1) and not sk.volume_copy(registry, "vk").newest_on("h1")
    # A confirmation while the seat runs again leaves the claim; a release that wrote nothing gives it up.
    sk.claim_volume(registry, "vk", "h2")
    sk.confirm_volume_seal(registry, "vk", 1)
    assert sk.volume_copy(registry, "vk") == sk.VolumeCopy(gen=1, host="h2", open=True)
    sk.note_volume_push(registry, "vk", "unchanged", 1, host_id="h2")
    assert sk.volume_copy(registry, "vk") == sk.VolumeCopy(gen=1)
    # An answer noted after the push it names was confirmed changes nothing newer.
    sk.claim_volume(registry, "vk", "h2")
    sk.confirm_volume_seal(registry, "vk", 2)
    sk.note_volume_push(registry, "vk", "queued", 2, host_id="h2")
    assert sk.volume_copy(registry, "vk") == sk.VolumeCopy(gen=2)
    # Only the host that holds the claim can drop it, and an entry changed since is not put back.
    before, claimed = sk.claim_volume(registry, "vk", "h1")
    sk.drop_volume_claim(registry, "vk", "h2")
    assert sk.volume_copy(registry, "vk") == claimed
    sk.claim_volume(registry, "vk", "h2")
    sk.unclaim_volume(registry, "vk", before, claimed)
    assert sk.volume_copy(registry, "vk").host == "h2"
    sk.drop_volume_claim(registry, "vk", "h2")
    assert sk.volume_copy(registry, "vk") == sk.VolumeCopy(gen=2)


def test_a_start_is_refused_where_the_newest_copy_is_not_unless_its_host_is_lost(
        service: Any, registry: Any, wire: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _hosts(registry, fc_host_1="active", h2="active")
    sk.confirm_volume_seal(registry, "vk-acme", 3)
    sk.claim_volume(registry, "vk-acme", "h2")
    backend = FirecrackerSeatBackend("http://kvm:9400")
    answer = backend.start_seat(_valkey_start())
    assert (answer["success"], answer["note"], answer["volume_host"]) == (False, "volume_elsewhere", "h2")
    assert wire["bodies"] == [] and sk.volume_copy(registry, "vk-acme").host == "h2"  # nothing was asked of the host
    # Its host given up on: the bucket's copy, and what the lost host may still upload ranks below this seat's.
    errors: list = []
    monkeypatch.setattr(fc_mod.logger, "error", lambda event, **kw: errors.append((event, kw)))
    _hosts(registry, h2="lost")
    assert backend.start_seat(_valkey_start())["success"]
    body = wire["bodies"][-1]
    assert (body["volume_seal_gen"], body["volume_seal_pending"], body["volume_local"]) == (3, 4, False)
    assert sk.volume_copy(registry, "vk-acme") == sk.VolumeCopy(gen=3, pending=4, host="fc-host-1", open=True)
    assert [(e, kw["lost_host"]) for e, kw in errors] == [("volume_newest_copy_lost", "h2")]


@pytest.mark.parametrize("note, stays", [("no_capacity", False), ("host_unreachable", False), ("timed_out", True)])
def test_a_start_that_never_ran_leaves_the_newest_copy_where_it_was(
        service: Any, registry: Any, wire: Dict[str, Any], note: str, stays: bool) -> None:
    sk.confirm_volume_seal(registry, "vk-acme", 3)
    wire["response"] = {"success": False, "note": note, "error": note}
    assert not FirecrackerSeatBackend("http://kvm:9400").start_seat(_valkey_start())["success"]
    assert (sk.volume_copy(registry, "vk-acme").host == "fc-host-1") is stays  # an unanswered start may have run


@pytest.mark.parametrize("note, found", [("no_capacity", False), ("timed_out", True)])
def test_a_volume_seats_first_start_is_recorded_before_it_is_sent(
        service: Any, registry: Any, wire: Dict[str, Any], note: str, found: bool) -> None:
    """Its answer may be lost and the seat run on: the record is where its host, volume and shelf key are found again."""
    wire["response"] = {"success": False, "note": note, "error": note}
    FirecrackerSeatBackend("http://kvm:9400").start_seat(_valkey_start())
    record = registry.get("valkey_acme")
    assert (record is not None) is found
    if record is not None:
        assert (record.state, record.host_id, record.fields["volume_id"]) == ("stopped", "fc-host-1", "vk-acme")
        grant = sk.key_for_record(record, service=service)  # what a push of the volume is asked for under
        assert grant is not None and grant.key_id == wire["bodies"][0]["shelf_key"]["key_id"]


def test_a_volume_seat_running_where_its_last_start_went_is_recorded_there(
        service: Any, registry: Any, wire: Dict[str, Any]) -> None:
    """Released on a host since lost, then started here by a call that was never answered: the next start finds it running."""
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="fc-host-9", fields={"volume_id": "vk-acme"})
    registry.record_release("valkey_acme", "stopped")
    sk.claim_volume(registry, "vk-acme", "fc-host-1")
    wire["response"] = {"success": True, "note": "already_running"}
    FirecrackerSeatBackend("http://kvm:9400").start_seat(_valkey_start())
    record = registry.get("valkey_acme")
    assert (record.state, record.host_id) == ("running", "fc-host-1")


def test_a_volume_entry_that_cannot_be_read_fails_the_start(
        service: Any, registry: Any, wire: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fc_mod, "volume_copy", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("valkey down")))
    answer = FirecrackerSeatBackend("http://kvm:9400").start_seat(_valkey_start())
    assert not answer["success"] and answer["note"] == "volume_seal_unavailable" and wire["bodies"] == []


def test_a_push_that_finds_nothing_newer_on_the_host_leaves_the_buckets_copy_the_newest(
        service: Any, registry: Any, wire: Dict[str, Any]) -> None:
    grant = sk.mint("acme", "workspace|acme|ws-1", service=service)
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "ws-1", sk.SHELF_KEY_FIELD: grant.stored()})
    registry.record_release("workspace_1", "stopped")
    record, backend = registry.get("workspace_1"), FirecrackerSeatBackend("http://kvm:9400")
    for answer in ({"volume_pushed": True, "volume_note": "in_bucket"},
                   {"volume_pushed": True, "volume_note": "superseded",
                    "volume_push": {"state": "superseded", "volume_id": "ws-1", "gen": 1}}):
        sk.confirm_volume_seal(registry, "ws-1", 2)
        sk.claim_volume(registry, "ws-1", "fc-host-1")
        wire["response"] = {"success": True, **answer}
        backend.push_snapshot("", volume_id="ws-1", record=record)
        assert sk.volume_copy(registry, "ws-1") == sk.VolumeCopy(gen=2)
    # One that landed while it waited is confirmed at the generation the host says is in the bucket, not the planned one.
    sk.claim_volume(registry, "ws-1", "fc-host-1")
    wire["response"] = {"success": True, "volume_pushed": True, "volume_sealed_gen": 3,
                        "volume_push": {"state": "queued", "volume_id": "ws-1", "gen": 3}}
    backend.push_snapshot("", volume_id="ws-1", record=record, wait_seconds=5)
    assert sk.volume_copy(registry, "ws-1") == sk.VolumeCopy(gen=3)
