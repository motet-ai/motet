"""
Motet - A vault row opens only where it was stored

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    What someone who can write vault rows, in the record or in their Valkey
    copy, but does not hold the master key can do with them: a ciphertext
    moved to another organization, another id or another owner, or a row
    whose scope, owner, project or expiry is changed beside it, is refused
    as unreadable and never decrypted for the caller.

Dependencies:
    - tests.fixtures.memory_vault: a vault service on an in-memory Valkey

Usage:
    pytest tests/unit/core/security/test_vault_row_binding.py -q
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

import pytest

from motet.core.security.record_errors import RecordUnreadable
from motet.core.security.vault_service import (
    BOUND_FIELDS,
    CredentialAccessRequest,
    CredentialMetadata,
    CredentialScope,
    CredentialType,
)
from tests.fixtures.memory_vault import memory_vault

SECRET = {"api_key": "acme-secret"}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, _memory_vault_record: Any) -> Any:
    vault, redis = memory_vault(monkeypatch)
    return vault, redis, _memory_vault_record


def _store(vault: Any, credential_id: str, tenant_id: str, data: Dict[str, Any], *, principal_id: str = "alice",
           scope: CredentialScope = CredentialScope.PRINCIPAL, **extra: Any) -> None:
    assert vault.store_credential(credential_id=credential_id, credential_data=data, credential_type=CredentialType.API_KEY,
                                  scope=scope, principal_id=principal_id, tenant_id=tenant_id, **extra)


def _read(vault: Any, credential_id: str, tenant_id: str, principal_id: str = "alice",
          project_id: Optional[str] = None) -> Any:
    return vault.retrieve_credential(CredentialAccessRequest(
        principal_id=principal_id, tenant_id=tenant_id, project_id=project_id, credential_key=credential_id))


def test_another_organizations_ciphertext_does_not_open_in_the_record(world: Any) -> None:
    vault, redis, record = world
    _store(vault, "crm", "acme", SECRET)
    _store(vault, "mine", "globex", {"api_key": "own"}, principal_id="mallory")
    stolen = record.rows[("acme", "crm")].encrypted_data
    record.rows[("globex", "mine")] = replace(record.rows[("globex", "mine")], encrypted_data=stolen)
    redis._data.clear()

    with pytest.raises(RecordUnreadable):
        _read(vault, "mine", "globex", "mallory")
    assert _read(vault, "crm", "acme").credential_data == SECRET


def test_another_organizations_ciphertext_does_not_open_in_the_valkey_copy(world: Any) -> None:
    vault, redis, record = world
    _store(vault, "crm", "acme", SECRET)
    _store(vault, "mine", "globex", {"api_key": "own"}, principal_id="mallory")
    assert _read(vault, "mine", "globex", "mallory").success and _read(vault, "crm", "acme").success
    redis.hset("globex:vault:credential:mine", mapping=redis.hgetall("acme:vault:credential:crm"))

    with pytest.raises(RecordUnreadable):
        _read(vault, "mine", "globex", "mallory")


def test_a_row_moved_whole_to_another_home_or_id_does_not_open(world: Any) -> None:
    vault, redis, record = world
    _store(vault, "encryption:tenant:acme", "acme", SECRET, scope=CredentialScope.GLOBAL)
    row = record.rows[("acme", "encryption:tenant:acme")]
    for home, credential_id in (("globex", "encryption:tenant:acme"), ("globex", "anything"), ("acme", "anything")):
        record.rows[(home, credential_id)] = replace(row, home=home, credential_id=credential_id)
        with pytest.raises(RecordUnreadable):
            _read(vault, credential_id, home)


@pytest.mark.parametrize("fields", [
    {"scope": "global"},
    {"principal_id": "mallory"},
    {"scope": "tenant"},
    {"scope": "project", "project_id": "p1"},
])
def test_a_row_relabelled_for_another_caller_does_not_open(world: Any, fields: Dict[str, str]) -> None:
    """The scope check passes for the changed label, and the ciphertext still refuses."""
    vault, redis, record = world
    _store(vault, "crm", "acme", SECRET)
    assert not _read(vault, "crm", "acme", "mallory", "p1").success  # refused while the label is true
    row = record.rows[("acme", "crm")]
    record.rows[("acme", "crm")] = replace(row, metadata={**row.metadata, **fields})
    redis._data.clear()

    with pytest.raises(RecordUnreadable):
        _read(vault, "crm", "acme", "mallory", "p1")


def test_an_expiry_moved_later_does_not_open_the_row(world: Any) -> None:
    vault, redis, record = world
    _store(vault, "crm", "acme", SECRET, expires_at=datetime.utcnow() + timedelta(hours=1))
    row = record.rows[("acme", "crm")]
    record.rows[("acme", "crm")] = replace(
        row, metadata={**row.metadata, "expires_at": (datetime.utcnow() + timedelta(days=9)).isoformat()})
    redis._data.clear()
    with pytest.raises(RecordUnreadable):
        _read(vault, "crm", "acme")


def test_ids_that_look_like_numbers_open_from_the_record_and_from_the_copy(world: Any) -> None:
    """The binding is over the fields as stored: an owner ``007`` is not the number 7."""
    vault, redis, _ = world
    _store(vault, "crm", "0042", SECRET, principal_id="007", project_id="1.50", scope=CredentialScope.GLOBAL)
    for source in ("record", "valkey"):
        found = _read(vault, "crm", "0042", "007")
        assert found.credential_data == SECRET and found.row_source == source


def test_every_field_the_vault_keeps_is_bound_or_named_here_as_not(world: Any) -> None:
    """A new metadata field is a decision: bound when a read decides on it, listed here when it does not."""
    unbound = {"credential_id", "created_at", "tags", "description"}  # the id is bound by the row's place
    assert set(CredentialMetadata.model_fields) == set(BOUND_FIELDS) | unbound
