"""
Motet - Tenant key versions and rotation tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The key row's fields (``tenant_key_versions.KeyRow``) and the two
    rotations (``tenant_key_rotation``) against a vault held in a dict:

    - a row with the key alone is version 1, deriving from itself; a
      derivation version past the key's own is refused;
    - ``kek_tenant`` names the tenant of the current row and of a kept
      version, and nothing else;
    - a routine rotation keeps the replaced key as ``:v{n}``, writes the
      new key as version n+1 and leaves the derivation version; everything
      wrapped before still opens, and new wraps are under the new key;
    - a second routine rotation after a failure reuses the kept row that
      holds the same key, and refuses one that holds another;
    - an emergency rotation moves the derivation version and records
      ``rekey_from``; another rotation is refused until ``finish_rekey``;
    - the emergency path releases the tenant, clears its stamp, records the
      pending re-key step under the seat lock, then runs the catch-up.

Dependencies:
    - motet.core.security.tenant_key_versions, motet.core.security.tenant_key_rotation
    - motet.core.security.encryption_service: EncryptionService over the dict vault

Usage:
    pytest tests/unit/core/security/test_tenant_key_rotation.py -q
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from motet.core.security import tenant_key_rotation as rotation
from motet.core.security.encryption_service import EncryptionService
from motet.core.security.tenant_key_versions import KeyRow, fingerprint, kek_tenant
from motet.core.security.vault_service import CredentialAccessResponse

pytestmark = pytest.mark.unit


class DictVault:
    """A vault service holding rows in a dict, ``if_absent`` honoured."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.writes: List[str] = []
        self.sync_redis_client = SimpleNamespace(exists=lambda key: 0)

    def retrieve_credential(self, request: Any) -> CredentialAccessResponse:
        data = self.rows.get(request.credential_key)
        if data is None:
            return CredentialAccessResponse(success=False, error_message="Credential not found")
        return CredentialAccessResponse(success=True, credential_data=dict(data))

    def store_credential(self, *, credential_id: str, credential_data: Dict[str, Any], if_absent: bool = False,
                         **_kw: Any) -> bool:
        if if_absent and credential_id in self.rows:
            return False
        self.rows[credential_id] = dict(credential_data)
        self.writes.append(credential_id)
        return True


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> EncryptionService:
    monkeypatch.delenv("MOTET_VAULT_RESOLVE_URL", raising=False)
    released: List[str] = []
    lock = SimpleNamespace(release_sync=lambda: released.append("released"))
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **_kw: lock)
    vault = DictVault()
    key = AESGCM.generate_key(bit_length=256)
    vault.rows["encryption:tenant:acme"] = {"key": base64.b64encode(key).decode("ascii")}
    return EncryptionService(vault_service=vault)


# --- the row ----------------------------------------------------------------------


def test_a_row_with_the_key_alone_is_version_one_and_derives_from_itself() -> None:
    key = bytes(range(32))
    row = KeyRow.from_data({"key": base64.b64encode(key).decode()}, credential_id="encryption:tenant:acme")
    assert (row.key, row.version, row.derivation_version, row.versions, row.rekey_from) == (key, 1, 1, {}, None)
    assert row.version_of(fingerprint(key)) == 1 and row.version_of("other") is None
    later = KeyRow(key=bytes(32), version=3, derivation_version=2, versions={1: "f1", 2: "f2"}, rekey_from=1)
    again = KeyRow.from_data(later.to_data(), credential_id="encryption:tenant:acme")
    assert again == later and again.version_of("f2") == 2
    with pytest.raises(ValueError):
        KeyRow.from_data({**later.to_data(), "derivation_version": 4}, credential_id="encryption:tenant:acme")
    with pytest.raises(ValueError):
        KeyRow.from_data({"key": base64.b64encode(b"short").decode()}, credential_id="encryption:tenant:acme")


def test_kek_tenant_names_the_tenant_of_a_current_row_and_of_a_kept_version() -> None:
    assert kek_tenant("encryption:tenant:acme") == "acme"
    assert kek_tenant("encryption:tenant:acme:v3") == "acme"
    assert kek_tenant("encryption:tenant:acme:previous") == "acme:previous"  # never a kept version
    assert kek_tenant("encryption:tenant:acme:v0") == "acme:v0"
    assert kek_tenant("github_token") is None


# --- routine ------------------------------------------------------------------------


def test_a_routine_rotation_keeps_the_old_key_and_everything_still_opens(service: EncryptionService) -> None:
    dek = AESGCM.generate_key(bit_length=256)
    old_wrap = service.wrap_key(dek, "acme")
    old_key = service.get_tenant_key("acme")

    result = rotation.rotate_tenant_key("acme", reason="yearly", encryption_service=service)

    assert (result.previous_version, result.version, result.derivation_version, result.emergency) == (1, 2, 1, False)
    rows = service.vault.rows
    assert base64.b64decode(rows["encryption:tenant:acme:v1"]["key"]) == old_key
    current = KeyRow.from_data(rows["encryption:tenant:acme"], credential_id="encryption:tenant:acme")
    assert current.version == 2 and current.derivation_version == 1 and current.versions == {1: fingerprint(old_key)}
    assert current.key != old_key and current.rekey_from is None
    # The kept version was written before the current row changed.
    assert service.vault.writes == ["encryption:tenant:acme:v1", "encryption:tenant:acme"]
    # A process that has not seen the rotation yet, and one that has, both open the old wrap.
    fresh = EncryptionService(vault_service=service.vault)
    assert fresh.unwrap_key(old_wrap) == dek and service.unwrap_key(old_wrap) == dek
    new_wrap = service.wrap_key(dek, "acme")
    assert new_wrap["kek_fingerprint_sha256"] == fingerprint(current.key)
    assert fresh.unwrap_key(new_wrap) == dek
    # Search keys stay on version 1.
    assert service.derivation_key("acme") == (1, old_key)


def test_a_second_rotation_keeps_both_and_a_rerun_reuses_its_kept_row(service: EncryptionService) -> None:
    rotation.rotate_tenant_key("acme", reason="one", encryption_service=service)
    two = service.tenant_key_row("acme", fresh=True)
    # A run that wrote :v2 and failed before the current row: the next run reuses :v2.
    service.vault.rows["encryption:tenant:acme:v2"] = {"key": base64.b64encode(two.key).decode(), "version": 2}
    rotation.rotate_tenant_key("acme", reason="two", encryption_service=service)
    three = service.tenant_key_row("acme", fresh=True)
    assert three.version == 3 and set(three.versions) == {1, 2}
    assert service.version_key("acme", 2) == two.key
    # A kept row that holds another key refuses: nothing is rotated.
    service.vault.rows["encryption:tenant:acme:v3"] = {"key": base64.b64encode(bytes(32)).decode(), "version": 3}
    with pytest.raises(rotation.RotationRefused, match="already holds another key"):
        rotation.rotate_tenant_key("acme", reason="three", encryption_service=service)
    assert service.tenant_key_row("acme", fresh=True).version == 3


def test_a_seat_cannot_rotate(service: EncryptionService) -> None:
    service._lease_mode = True
    assert not service.holds_the_vault
    with pytest.raises(rotation.RotationRefused, match="on the platform"):
        rotation.write_rotation("acme", emergency=False, encryption_service=service)


def test_a_rotation_is_refused_while_another_runs(service: EncryptionService, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", lambda **_kw: None)
    with pytest.raises(rotation.RotationRefused, match="another rotation"):
        rotation.write_rotation("acme", emergency=False, encryption_service=service)


# --- emergency ------------------------------------------------------------------------


def test_an_emergency_rotation_moves_the_derivation_and_blocks_another_until_the_rekey(
    service: EncryptionService,
) -> None:
    old_key = service.get_tenant_key("acme")
    old, new = rotation.write_rotation("acme", emergency=True, encryption_service=service)
    assert (old.version, new.version, new.derivation_version, new.rekey_from) == (1, 2, 2, 1)
    assert service.derivation_key("acme") == (2, new.key)
    assert service.version_key("acme", 1) == old_key  # the re-key step reads the old version
    with pytest.raises(rotation.RotationRefused, match="re-key step"):
        rotation.write_rotation("acme", emergency=False, encryption_service=service)
    with pytest.raises(rotation.RotationRefused, match="no longer current"):
        rotation.finish_rekey("acme", 3, encryption_service=service)
    assert rotation.finish_rekey("acme", 2, encryption_service=service) is True
    done = service.tenant_key_row("acme", fresh=True)
    assert done.rekey_from is None and done.derivation_version == 2 and done.key == new.key
    assert rotation.finish_rekey("acme", 2, encryption_service=service) is False
    rotation.write_rotation("acme", emergency=False, encryption_service=service)  # allowed again


def test_the_emergency_path_releases_clears_the_stamp_and_records_the_rekey_under_the_seat_lock(
    service: EncryptionService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.data_migrations.runner import REKEY_ID

    steps: List[str] = []
    record = SimpleNamespace(add_pending=lambda migration, tenants: steps.append(f"pending {migration} {tenants}"))

    def release_and_run(tid: str, work: Any, *, reason: str, all_released: bool, workspace_memory: bool) -> Any:
        assert all_released  # a seat left running refuses the rotation
        assert workspace_memory is False  # no managed process resumes holding the old workspace authority
        steps.append(f"release {tid} ({reason})")
        result = work()
        steps.append("seat lock released")
        return {"released": ["worker_1"]}, result

    def catch_up(ctx: Any, rec: Any, tid: str, *, only: Any) -> Any:
        assert rec is record and only == [REKEY_ID]  # the step alone, not the tenant's other pending rows
        steps.append(f"catch up {tid}")
        return SimpleNamespace(ran=[REKEY_ID], left=[], failure=None, skipped=None)

    monkeypatch.setattr("motet.core.distributed.tenant_idle.release_and_run", release_and_run)
    monkeypatch.setattr("motet.core.data_migrations.catch_up.catch_up_tenant", catch_up)
    monkeypatch.setattr("motet.core.data_migrations.runner.stack_context", lambda: SimpleNamespace())
    monkeypatch.setattr(rotation, "_clear_stamp", lambda tid: steps.append(f"stamp cleared {tid}"))
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.valkey_asleep", lambda tid: False)
    lease = SimpleNamespace(release_sync=lambda: steps.append("lease released"))
    monkeypatch.setattr("motet.core.data_migrations.catch_up.take_lease",
                        lambda tid: steps.append("lease taken") or lease)
    write = rotation.write_rotation
    monkeypatch.setattr(rotation, "write_rotation",
                        lambda tid, **kw: steps.append("rows written") or write(tid, **kw))

    result = rotation.rotate_tenant_key("acme", emergency=True, reason="leak", encryption_service=service,
                                       record=record)

    assert steps == ["lease taken", "lease released",  # looked at before any seat is released
                     "release acme (key rotation: leak)", "lease taken", "stamp cleared acme",
                     f"pending {REKEY_ID} ['acme']", "rows written", "lease released", "seat lock released",
                     "catch up acme"]
    assert result.emergency and result.derivation_version == 2 and result.rekey_ran == [REKEY_ID]
    assert result.released == {"released": ["worker_1"]} and result.rekey_unfinished is None
    assert not result.resumed and not result.rekey_failed


def _emergency_fakes(monkeypatch: pytest.MonkeyPatch, *, lease: Any) -> None:
    monkeypatch.setattr("motet.core.distributed.tenant_idle.release_and_run",
                        lambda tid, work, **_kw: ({}, work()))
    monkeypatch.setattr("motet.core.data_migrations.catch_up.take_lease", lambda tid: lease)
    monkeypatch.setattr(rotation, "_clear_stamp", lambda tid: None)
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.valkey_asleep", lambda tid: False)


def test_an_emergency_rotation_cut_short_after_its_rows_has_left_the_rekey_pending(
    service: EncryptionService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.data_migrations.runner import REKEY_ID

    pending: List[str] = []
    record = SimpleNamespace(add_pending=lambda migration, tenants: pending.append(migration))
    released: List[str] = []
    _emergency_fakes(monkeypatch, lease=SimpleNamespace(release_sync=lambda: released.append("lease")))
    write = rotation.write_rotation

    def cut_short(tid: str, **kw: Any) -> Any:
        write(tid, **kw)
        raise ConnectionError("the process died here")

    monkeypatch.setattr(rotation, "write_rotation", cut_short)
    with pytest.raises(ConnectionError):
        rotation.rotate_tenant_key("acme", emergency=True, reason="leak", encryption_service=service, record=record)
    assert service.tenant_key_row("acme", fresh=True).rekey_from == 1
    assert pending == [REKEY_ID] and released == ["lease", "lease"]  # the step runs at the next wake


def test_an_emergency_rotation_is_refused_while_a_catch_up_holds_the_lease(
    service: EncryptionService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending: List[str] = []
    record = SimpleNamespace(add_pending=lambda migration, tenants: pending.append(migration))
    _emergency_fakes(monkeypatch, lease=None)
    with pytest.raises(rotation.RotationRefused, match="migration lease"):
        rotation.rotate_tenant_key("acme", emergency=True, reason="leak", encryption_service=service, record=record)
    row = service.tenant_key_row("acme", fresh=True)
    assert (row.version, row.rekey_from, pending) == (1, None, [])


def test_an_emergency_rotation_refused_releases_no_seat(
    service: EncryptionService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: List[str] = []
    record = SimpleNamespace(add_pending=lambda *_a: None)
    _emergency_fakes(monkeypatch, lease=SimpleNamespace(release_sync=lambda: None))
    monkeypatch.setattr("motet.core.distributed.tenant_idle.release_and_run",
                        lambda tid, work, **_kw: released.append(tid) or ({}, work()))
    monkeypatch.setattr("motet.core.data_migrations.catch_up.take_lease", lambda tid: None)
    with pytest.raises(rotation.RotationRefused, match="migration lease"):
        rotation.rotate_tenant_key("acme", emergency=True, reason="again", encryption_service=service, record=record)
    assert released == []


def test_an_emergency_rotation_after_an_unfinished_rekey_finishes_it_and_makes_no_key(
    service: EncryptionService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one way to finish the step where tenants do not sleep: no wake there runs a pending row."""
    from motet.core.data_migrations.runner import REKEY_ID

    steps: List[str] = []
    record = SimpleNamespace(add_pending=lambda migration, tenants: steps.append(f"pending {migration}"))
    _emergency_fakes(monkeypatch, lease=SimpleNamespace(release_sync=lambda: None))
    monkeypatch.setattr("motet.core.distributed.tenant_idle.release_and_run",
                        lambda tid, work, **_kw: steps.append("released") or ({}, work()))
    monkeypatch.setattr(rotation, "_clear_stamp", lambda tid: steps.append("stamp cleared"))
    monkeypatch.setattr("motet.core.data_migrations.runner.stack_context", lambda: SimpleNamespace())

    def catch_up(ctx: Any, rec: Any, tid: str, *, only: Any) -> Any:
        steps.append("re-key")
        rotation.finish_rekey(tid, 2, encryption_service=service)
        return SimpleNamespace(ran=[REKEY_ID], left=[], failure=None, skipped=None)

    monkeypatch.setattr("motet.core.data_migrations.catch_up.catch_up_tenant", catch_up)
    _, left = rotation.write_rotation("acme", emergency=True, encryption_service=service)  # its step never ran
    with pytest.raises(rotation.RotationRefused, match="an emergency rotation finishes it"):
        rotation.rotate_tenant_key("acme", reason="yearly", encryption_service=service)  # a routine one still waits

    result = rotation.rotate_tenant_key("acme", emergency=True, reason="finish", encryption_service=service,
                                       record=record)

    assert steps == ["released", "stamp cleared", f"pending {REKEY_ID}", "re-key"]
    assert result.resumed and (result.previous_version, result.version, result.derivation_version) == (2, 2, 2)
    row = service.tenant_key_row("acme", fresh=True)
    assert row.key == left.key and row.rekey_from is None and sorted(row.versions) == [1]


def test_an_emergency_rotation_is_refused_when_a_seat_does_not_release(
    service: EncryptionService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.distributed.tenant_idle import SeatsNotReleased

    pending: List[str] = []
    record = SimpleNamespace(add_pending=lambda migration, tenants: pending.append(migration))
    _emergency_fakes(monkeypatch, lease=SimpleNamespace(release_sync=lambda: None))

    def kept(tid: str, work: Any, **_kw: Any) -> Any:
        raise SeatsNotReleased(tid, {"core_1": "hibernate timed out"})

    monkeypatch.setattr("motet.core.distributed.tenant_idle.release_and_run", kept)
    with pytest.raises(rotation.RotationRefused, match="core_1: hibernate timed out; nothing was rotated"):
        rotation.rotate_tenant_key("acme", emergency=True, reason="leak", encryption_service=service, record=record)
    row = service.tenant_key_row("acme", fresh=True)
    assert (row.version, row.rekey_from, pending) == (1, None, [])


def test_an_org_that_slept_is_put_back_to_sleep(service: EncryptionService, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.data_migrations.runner import REKEY_ID

    steps: List[str] = []
    record = SimpleNamespace(add_pending=lambda *_a: None)
    _emergency_fakes(monkeypatch, lease=SimpleNamespace(release_sync=lambda: None))
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.valkey_asleep", lambda tid: True)
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.wake", lambda tid: steps.append("wake"))
    monkeypatch.setattr("motet.core.data_migrations.catch_up.resleep", lambda tid: steps.append("sleep") or "asleep")
    monkeypatch.setattr("motet.core.data_migrations.catch_up.catch_up_tenant",
                        lambda ctx, rec, tid, *, only: steps.append("re-key") or SimpleNamespace(
                            ran=[REKEY_ID], left=[], skipped=None, failure=None))
    monkeypatch.setattr("motet.core.data_migrations.runner.stack_context", lambda: SimpleNamespace())
    rotation.rotate_tenant_key("acme", emergency=True, reason="leak", encryption_service=service, record=record)
    assert steps == ["wake", "re-key", "sleep"]


def test_an_emergency_rekey_that_fails_is_reported_and_left_pending(
    service: EncryptionService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.data_migrations.runner import REKEY_ID, MigrationFailed

    record = SimpleNamespace(add_pending=lambda *_a: None)
    _emergency_fakes(monkeypatch, lease=SimpleNamespace(release_sync=lambda: None))
    monkeypatch.setattr("motet.core.data_migrations.catch_up.catch_up_tenant",
                        lambda ctx, rec, tid, *, only: SimpleNamespace(ran=[], left=[REKEY_ID], skipped=None,
                                                                       failure=MigrationFailed(REKEY_ID, "boom")))
    monkeypatch.setattr("motet.core.data_migrations.runner.stack_context", lambda: SimpleNamespace())
    result = rotation.rotate_tenant_key("acme", emergency=True, reason="leak", encryption_service=service,
                                       record=record)
    assert result.rekey_unfinished == f"{REKEY_ID}: boom" and result.rekey_failed
    assert result.rekey_left == [REKEY_ID]


def test_the_command_passes_who_asked_and_answers_a_refusal_as_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import tenancy
    from motet.core.commands.command_data_classes import RotateTenantKeyData

    monkeypatch.setattr(tenancy, "require_platform_caller", lambda motet, name: None)
    monkeypatch.setattr(tenancy, "_require_platform_worker", lambda name: None)
    calls: List[Any] = []

    def rotate(tenant_id: str, *, emergency: bool, reason: str) -> rotation.RotationResult:
        calls.append((tenant_id, emergency, reason))
        if emergency:
            raise rotation.RotationRefused("core_1: hibernate timed out; nothing was rotated")
        return rotation.RotationResult(tenant_id="acme", emergency=False, previous_version=1, version=2,
                                       derivation_version=1)

    monkeypatch.setattr(rotation, "rotate_tenant_key", rotate)
    body = tenancy.rotate_tenant_key.__wrapped__
    done = body(RotateTenantKeyData(tenant_id="acme", reason="yearly", requested_by="ops-1"), SimpleNamespace())
    assert done["status"] == "rotated" and done["version"] == 2 and calls == [("acme", False, "yearly (ops-1)")]
    refused = body(RotateTenantKeyData(tenant_id="Acme", emergency=True), SimpleNamespace())
    assert refused == {"status": "refused", "tenant_id": "acme",
                       "reason": "core_1: hibernate timed out; nothing was rotated"}
    assert calls[-1] == ("Acme", True, "operator")


def test_the_api_answer_has_every_field_of_a_rotation_result() -> None:
    from motet.interfaces.api.v1.tenants import TenantKeyRotateResponse

    result = rotation.RotationResult(tenant_id="acme", emergency=True, previous_version=1, version=2,
                                     derivation_version=2)
    assert set(TenantKeyRotateResponse.model_fields) == set(result.as_dict())
    assert TenantKeyRotateResponse.model_validate(result.as_dict()).resumed is False
