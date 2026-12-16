"""
Motet - Command plumbing readers: unreadable is never absent

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Each reader of a command's sealed data, result, outcome or metadata,
    given a record sealed for another command (wrong AAD) or under a key
    that no longer opens it (wrong key):

    - a worker building a command from its transport raises
      ``RecordUnreadable`` (never "Command payload not available");
    - the debug view names each unreadable part in ``read_errors``
      (``record_unreadable``) and shows absent parts as null with no entry;
      a key outage answers 503, not 404;
    - the debug view reads data and result under the tenant whose keyspace
      holds the command's ``cmd:meta`` row and the row's project: a blob
      sealed for another project is unreadable even though its own
      plaintext metadata names that project;
    - the events stream's result read raises ``RecordUnreadable`` (the
      stream then sends the event with ``result_error``).

Dependencies:
    - tests.fixtures.sealed_command_store: real envelopes that do not open

Usage:
    pytest tests/unit/core/distributed/test_command_readers_unreadable.py -q
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional, Tuple

import pytest
from fastapi import HTTPException

from motet.core.security.aad_helpers import compute_cmd_meta_aad
from motet.core.security.encryption_service import EncryptionError
from motet.core.security.envelope_helper import envelope_encrypt_bytes
from motet.core.security.record_errors import RecordUnreadable
from tests.fixtures.sealed_command_store import PROJECT, TENANT, SealedCommandStore

pytestmark = pytest.mark.unit

UNREADABLE = "record_unreadable"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> SealedCommandStore:
    sealed = SealedCommandStore()
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: sealed.manager)
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: sealed.keys)
    return sealed


def _spoil(store: SealedCommandStore, kind: str, command_id: str, how: str) -> None:
    put = {"data": store.put_data, "result": store.put_result, "outcome": store.put_outcome}[kind]
    body: Any = {"x": 1} if kind == "data" else {"status": "completed", "result": {}}
    if how == "wrong_aad":
        put("another", body)
        store.misplace(kind, "another", command_id)
    else:
        put(command_id, body)
        store.rekey()


def _meta(store: SealedCommandStore, command_id: str, *, sealed_for: str, task_id: str = "t-1") -> Dict[str, str]:
    """A ``cmd:meta`` hash whose envelope is sealed for ``sealed_for``."""
    envelope = envelope_encrypt_bytes(payload_bytes=b'{"inputs_seen": true}', tenant_id=TENANT,
                                      encryption_service=store.keys, context="cmd_meta",
                                      aad=compute_cmd_meta_aad(command_id=sealed_for, tenant_id=TENANT,
                                                               project_id=PROJECT)).envelope
    return {"command_id": command_id, "command_type": "core.tool_execution", "task_id": task_id,
            "tenant_id": TENANT, "project_id": PROJECT, "status": "completed", "_envelope": json.dumps(envelope)}


# --- the worker building a command ---


@pytest.mark.parametrize("how", ["wrong_aad", "wrong_key"])
def test_a_worker_never_reads_unreadable_command_data_as_not_available(store: SealedCommandStore, how: str) -> None:
    from motet.core.commands.distributed import DistributedCommand

    _spoil(store, "data", "c1", how)
    transport = json.dumps({"envelope": {"command_type": "core.tool_execution", "command_id": "c1",
                                         "tenant_id": TENANT, "project_id": PROJECT,
                                         "_redis_data_key": "cmd:data:c1"}})
    with pytest.raises(RecordUnreadable) as raised:
        DistributedCommand.deserialize_from_transport(transport)
    assert raised.value.store == "command_data"


def test_command_data_that_is_not_stored_is_not_available(store: SealedCommandStore) -> None:
    from motet.core.commands.distributed import DistributedCommand

    transport = json.dumps({"envelope": {"command_type": "core.tool_execution", "command_id": "c1",
                                         "tenant_id": TENANT, "project_id": PROJECT,
                                         "_redis_data_key": "cmd:data:c1"}})
    with pytest.raises(ValueError, match="Command payload not available"):
        DistributedCommand.deserialize_from_transport(transport)


# --- the debug view ---


def _debug(monkeypatch: pytest.MonkeyPatch, store: SealedCommandStore, meta: Optional[Dict[str, str]]) -> Any:
    from motet.interfaces.api.v1 import debug

    async def _hgetall(command_id: str) -> Tuple[str, Optional[Dict[str, str]]]:
        return f"{TENANT}:cmd:meta:{command_id}", meta

    monkeypatch.setattr(debug, "_hgetall_cmd_meta", _hgetall)
    # The debug view reads the working state through the shared reader (motet.core.activity.content).
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: store.manager)
    return debug


def _read(debug: Any, command_id: str, *, scope_tenant: Optional[str] = None, caller_tenant: str = TENANT) -> Any:
    from motet.core.types import Principal
    from motet.interfaces.api.shared.scope import ManageAppScope

    staff = Principal(id="ops", roles=["motet-admin"], tenant_id=caller_tenant)
    return asyncio.run(debug.get_command_debug_data(command_id, ManageAppScope(tenant_id=scope_tenant), staff))


@pytest.mark.parametrize("how", ["wrong_aad", "wrong_key"])
def test_the_debug_view_names_every_part_that_does_not_open(
        monkeypatch: pytest.MonkeyPatch, store: SealedCommandStore, how: str) -> None:
    _spoil(store, "data", "c1", "wrong_aad")
    _spoil(store, "outcome", "c1", how)  # wrong_key spoils every part; the result is read from the outcome
    debug = _debug(monkeypatch, store, _meta(store, "c1", sealed_for="other"))
    body = _read(debug, "c1")
    assert body["read_errors"] == {"metadata": UNREADABLE, "command_data": UNREADABLE, "result": UNREADABLE}
    assert body["command_data"] is None and body["result"] is None
    assert body["metadata"]["status"] == "completed" and "_envelope" not in body["metadata"]


def test_the_debug_view_shows_absent_parts_as_null_without_an_error(
        monkeypatch: pytest.MonkeyPatch, store: SealedCommandStore) -> None:
    debug = _debug(monkeypatch, store, None)
    body = _read(debug, "c1")
    assert body["read_errors"] == {} and body["command_data"] is None and body["result"] is None


def test_a_key_outage_in_the_debug_view_is_503_not_404(
        monkeypatch: pytest.MonkeyPatch, store: SealedCommandStore) -> None:
    store.put_outcome("c1", {"status": "completed", "result": {}})
    store.outage()
    meta = {"command_id": "c1", "tenant_id": TENANT, "project_id": PROJECT, "status": "completed"}
    debug = _debug(monkeypatch, store, meta)
    with pytest.raises(HTTPException) as raised:
        _read(debug, "c1")
    assert raised.value.status_code == 503


def test_the_debug_view_reads_parts_under_the_project_cmd_meta_names(
        monkeypatch: pytest.MonkeyPatch, store: SealedCommandStore) -> None:
    store.put_data("c1", {"x": 1})
    store.put_outcome("c1", {"status": "completed", "result": {"v": 1}}, project="another-project")
    debug = _debug(monkeypatch, store, _meta(store, "c1", sealed_for="c1"))
    body = _read(debug, "c1")
    assert body["command_data"] == {"x": 1}
    assert body["read_errors"] == {"result": UNREADABLE} and body["result"] is None


def test_the_debug_view_without_a_project_in_cmd_meta_reads_no_part(
        monkeypatch: pytest.MonkeyPatch, store: SealedCommandStore) -> None:
    store.put_data("c1", {"x": 1})
    meta = {"command_id": "c1", "tenant_id": TENANT, "status": "completed"}
    debug = _debug(monkeypatch, store, meta)
    body = _read(debug, "c1")
    assert body["command_data"] is None and body["result"] is None and body["read_errors"] == {}


def test_the_debug_view_reads_one_tenant_and_records_a_read_of_another(
        monkeypatch: pytest.MonkeyPatch, store: SealedCommandStore) -> None:
    store.put_data("c1", {"x": 1})
    debug = _debug(monkeypatch, store, _meta(store, "c1", sealed_for="c1"))
    rows: list = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope, strict=False: rows.append(
        (envelope, strict)))
    with pytest.raises(HTTPException) as other:  # the command is in TENANT, the read is of "globex"
        _read(debug, "c1", scope_tenant="globex", caller_tenant="operator")
    assert other.value.status_code == 404
    assert rows and rows[-1][0]["tenant_id"] == "globex" and rows[-1][0]["command_type"] == "api.debug_read"
    assert rows[-1][1] is True  # strict: an unrecorded read does not happen
    rows.clear()
    assert _read(debug, "c1", scope_tenant=TENANT, caller_tenant="operator")["command_data"] == {"x": 1}
    assert [r[0]["tenant_id"] for r in rows] == [TENANT]
    rows.clear()
    assert _read(debug, "c1")["command_data"] == {"x": 1} and rows == []  # the caller's own tenant


def test_a_debug_read_of_another_tenant_that_cannot_be_recorded_reads_nothing(
        monkeypatch: pytest.MonkeyPatch, store: SealedCommandStore) -> None:
    store.put_data("c1", {"x": 1})
    debug = _debug(monkeypatch, store, _meta(store, "c1", sealed_for="c1"))

    def _down(envelope: Dict[str, Any], strict: bool = False) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _down)
    with pytest.raises(HTTPException) as raised:
        _read(debug, "c1", scope_tenant=TENANT, caller_tenant="operator")
    assert raised.value.status_code == 503


# --- the events stream ---


@pytest.mark.parametrize("how", ["wrong_aad", "wrong_key"])
def test_the_events_stream_result_read_raises_for_an_outcome_that_does_not_open(
        store: SealedCommandStore, how: str) -> None:
    from motet.interfaces.api.v1.events import completed_command_result

    _spoil(store, "outcome", "c1", how)
    with pytest.raises(RecordUnreadable):
        completed_command_result({"command_id": "c1"}, TENANT, PROJECT)
    assert completed_command_result({"command_id": "absent"}, TENANT, PROJECT) is None


def test_the_events_stream_result_read_outage_is_not_unreadable(store: SealedCommandStore) -> None:
    from motet.interfaces.api.v1.events import completed_command_result

    store.put_outcome("c1", {"status": "completed", "result": {}})
    store.outage()
    with pytest.raises(EncryptionError):
        completed_command_result({"command_id": "c1"}, TENANT, PROJECT)
