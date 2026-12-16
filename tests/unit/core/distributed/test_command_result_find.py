"""
Motet - Command Result Find and Retrieve Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The command data manager reads a stored result two ways. ``find_`` is
    for a caller that may be asking before the result exists: an absent key
    answers None without a log line. ``retrieve_`` is for a caller that
    knows it was written: an absent key raises CommandResultMissing (command
    data: CommandDataMissing). A blob that is stored but does not open
    raises RecordUnreadable from every reader and logs
    ``stored_record_unreadable``: bytes that are not MsgPack, another
    command's blob under this key (wrong AAD), a DEK that unwraps to another
    key (wrong key). A key that cannot be fetched is an outage and
    propagates as EncryptionError. Covered for the outcome, the generic
    sealed result blob, command data and a ``cmd:meta`` update.

    Every read binds the tenant and project the caller passes: a blob
    sealed for one project does not open when read for another, even though
    the blob's plaintext metadata names its own project, and a read without
    a tenant or project raises ValueError before anything is read.

Dependencies:
    - tests.fixtures.sealed_command_store: real envelopes over a binary in-memory store

Usage:
    pytest tests/unit/core/distributed/test_command_result_find.py -q
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List

import pytest
import structlog

from motet.core.distributed.redis_command_data_manager import CommandDataMissing, CommandResultMissing
from motet.core.security.encryption_service import EncryptionError
from motet.core.security.record_errors import RecordUnreadable
from tests.fixtures.sealed_command_store import PROJECT, TENANT, SealedCommandStore

pytestmark = pytest.mark.unit

OUTCOME = {"status": "completed", "command_id": "c1", "result": {"status": "success", "data": {"v": 1}}}


def _unreadable_logged(logs: List[Dict[str, Any]]) -> Dict[str, Any]:
    (line,) = [e for e in logs if e["event"] == "stored_record_unreadable"]
    assert line["log_level"] == "error" and line["reason"] and line["key"]
    return line


def test_find_answers_none_for_an_absent_key_without_logging() -> None:
    store = SealedCommandStore()
    with structlog.testing.capture_logs() as logs:
        assert store.manager.find_command_result("cmd:result:c1", tenant_id=TENANT, project_id=PROJECT) is None
        assert store.manager.find_command_wait_outcome("c1", tenant_id=TENANT, project_id=PROJECT) is None
    assert [entry for entry in logs if entry.get("log_level") in ("error", "warning")] == []


def test_retrieve_raises_missing_for_an_absent_key() -> None:
    store = SealedCommandStore()
    with pytest.raises(CommandResultMissing, match="not found or expired"):
        store.manager.retrieve_command_result("cmd:result:c1", tenant_id=TENANT, project_id=PROJECT)
    with pytest.raises(CommandResultMissing, match="not found or expired"):
        store.manager.retrieve_command_wait_outcome("c1", tenant_id=TENANT, project_id=PROJECT)
    with pytest.raises(CommandDataMissing, match="not found or expired"):
        store.manager.retrieve_command_data("cmd:data:c1", tenant_id=TENANT, project_id=PROJECT)


def test_a_stored_outcome_reads_back() -> None:
    store = SealedCommandStore()
    store.put_outcome("c1", OUTCOME)
    assert store.manager.find_command_wait_outcome("c1", tenant_id=TENANT, project_id=PROJECT) == OUTCOME
    assert store.manager.retrieve_command_wait_outcome("c1", tenant_id=TENANT, project_id=PROJECT) == OUTCOME


def _wrong_aad(store: SealedCommandStore) -> None:
    store.put_outcome("other", {**OUTCOME, "command_id": "other"})
    store.misplace("outcome", "other", "c1")


def _wrong_key(store: SealedCommandStore) -> None:
    store.put_outcome("c1", OUTCOME)
    store.rekey()


def _malformed(store: SealedCommandStore) -> None:
    store.put_outcome("c1", OUTCOME)
    store.corrupt("outcome", "c1")


SPOILERS: Dict[str, Callable[[SealedCommandStore], None]] = {
    "wrong_aad": _wrong_aad, "wrong_key": _wrong_key, "malformed": _malformed,
}


@pytest.mark.parametrize("spoil", sorted(SPOILERS))
@pytest.mark.parametrize("reader", ["find_command_wait_outcome", "retrieve_command_wait_outcome"])
def test_an_outcome_that_does_not_open_is_unreadable_never_absent(spoil: str, reader: str) -> None:
    store = SealedCommandStore()
    SPOILERS[spoil](store)
    with structlog.testing.capture_logs() as logs, pytest.raises(RecordUnreadable) as raised:
        getattr(store.manager, reader)("c1", tenant_id=TENANT, project_id=PROJECT)
    assert not isinstance(raised.value, (ValueError, KeyError))
    assert raised.value.store == "command_result" and raised.value.tenant_id == TENANT
    assert raised.value.key == store.key("outcome", "c1")
    if spoil != "malformed":
        assert "wrong key or AAD" in raised.value.reason
    _unreadable_logged(logs)


@pytest.mark.parametrize("reader", ["find_command_wait_outcome", "retrieve_command_wait_outcome"])
def test_a_key_that_cannot_be_fetched_is_an_outage_not_unreadable(reader: str) -> None:
    store = SealedCommandStore()
    store.put_outcome("c1", OUTCOME)
    store.outage()
    with structlog.testing.capture_logs() as logs, pytest.raises(EncryptionError, match="Failed to fetch KEK"):
        getattr(store.manager, reader)("c1", tenant_id=TENANT, project_id=PROJECT)
    assert [e for e in logs if e["event"] == "stored_record_unreadable"] == []


@pytest.mark.parametrize("spoil", ["wrong_aad", "wrong_key", "malformed"])
def test_command_data_that_does_not_open_is_unreadable(spoil: str) -> None:
    store = SealedCommandStore()
    if spoil == "wrong_aad":
        store.put_data("other", {"x": 1})
        store.misplace("data", "other", "c1")
    else:
        store.put_data("c1", {"x": 1})
        store.rekey() if spoil == "wrong_key" else store.corrupt("data", "c1")
    with pytest.raises(RecordUnreadable) as raised:
        store.manager.retrieve_command_data_and_grant("cmd:data:c1", tenant_id=TENANT, project_id=PROJECT)
    assert raised.value.store == "command_data"


def test_command_data_outage_propagates() -> None:
    store = SealedCommandStore()
    store.put_data("c1", {"x": 1})
    store.outage()
    with pytest.raises(EncryptionError):
        store.manager.retrieve_command_data("cmd:data:c1", tenant_id=TENANT, project_id=PROJECT)


def test_a_cmd_meta_update_over_an_envelope_that_does_not_open_raises_unreadable() -> None:
    from motet.core.security.aad_helpers import compute_cmd_meta_aad
    from motet.core.security.envelope_helper import envelope_encrypt_bytes

    store = SealedCommandStore()
    sealed_for_other = envelope_encrypt_bytes(
        payload_bytes=b'{"executed_at": "x"}', tenant_id=TENANT, encryption_service=store.keys, context="cmd_meta",
        aad=compute_cmd_meta_aad(command_id="other", tenant_id=TENANT, project_id="default"),
    ).envelope
    key = store.key("meta", "c1")
    store.kv.hset(key, mapping={"command_id": "c1", "tenant_id": TENANT, "project_id": "default",
                                "status": "executing", "_envelope": json.dumps(sealed_for_other)})
    with pytest.raises(RecordUnreadable) as raised:
        store.manager.update_command_metadata("c1", tenant_id=TENANT, status="completed")
    assert raised.value.store == "cmd_meta"
    # Nothing was written over it.
    assert store.kv.hgetall(key)["status"] == "executing"


@pytest.mark.parametrize("kind", ["data", "result", "outcome"])
def test_a_blob_sealed_for_one_project_does_not_open_for_another(kind: str) -> None:
    store = SealedCommandStore()
    manager = store.manager
    if kind == "data":
        store.put_data("c1", {"x": 1}, project="proj-a")
        read = lambda project: manager.retrieve_command_data(  # noqa: E731
            "cmd:data:c1", tenant_id=TENANT, project_id=project)
        expected: Any = {"x": 1}
    elif kind == "result":
        store.put_result("c1", {"v": 1}, project="proj-a")
        read = lambda project: manager.retrieve_command_result(  # noqa: E731
            "cmd:result:c1", tenant_id=TENANT, project_id=project)
        expected = {"v": 1}
    else:
        store.put_outcome("c1", OUTCOME, project="proj-a")
        read = lambda project: manager.find_command_wait_outcome(  # noqa: E731
            "c1", tenant_id=TENANT, project_id=project)
        expected = OUTCOME
    # The blob names its own project in plaintext; the read never takes it from there.
    assert store.kv.get(store.key(kind, "c1")) and b"proj-a" in store.kv.get(store.key(kind, "c1"))
    assert read("proj-a") == expected
    with pytest.raises(RecordUnreadable, match="wrong key or AAD") as raised:
        read("proj-b")
    assert raised.value.key == store.key(kind, "c1")


@pytest.mark.parametrize("missing", ["project_id", "tenant_id"])
@pytest.mark.parametrize("reader", [
    "retrieve_command_data", "retrieve_command_data_and_grant", "find_command_result",
    "retrieve_command_result", "find_command_wait_outcome", "retrieve_command_wait_outcome",
])
def test_a_read_without_a_tenant_or_project_raises_and_reads_nothing(reader: str, missing: str) -> None:
    store = SealedCommandStore()
    store.put_data("c1", {"x": 1})
    store.put_result("c1", {"v": 1})
    store.put_outcome("c1", OUTCOME)
    key = {"retrieve_command_data": "cmd:data:c1", "retrieve_command_data_and_grant": "cmd:data:c1",
           "find_command_result": "cmd:result:c1", "retrieve_command_result": "cmd:result:c1"}.get(reader, "c1")
    reads: List[str] = []
    real_get = store.manager._get_bytes
    store.manager._get_bytes = lambda k, t=None: (reads.append(k), real_get(k, t))[1]  # type: ignore[method-assign]
    scope = {"tenant_id": TENANT, "project_id": PROJECT, missing: None}
    with pytest.raises(ValueError, match=f"{missing} is required to read") as raised:
        getattr(store.manager, reader)(key, **scope)
    assert not isinstance(raised.value, (CommandDataMissing, CommandResultMissing))
    assert reads == []
    # Omitting the argument altogether is a call error, never a guess.
    with pytest.raises(TypeError):
        getattr(store.manager, reader)(key, tenant_id=TENANT)


def test_errors_are_not_value_errors_for_unreadable() -> None:
    assert issubclass(CommandResultMissing, ValueError) and issubclass(CommandDataMissing, ValueError)
    assert not issubclass(RecordUnreadable, (ValueError, KeyError))
