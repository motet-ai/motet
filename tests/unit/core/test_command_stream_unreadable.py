"""
Motet - Command stream frames and cmd:meta envelopes that do not open

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    A command stream frame or a ``cmd:meta`` envelope that is there but
    does not decrypt is never skipped or read as absent:

    - the decode helpers raise ``RecordUnreadable`` (store
      ``command_stream`` / ``cmd_meta``, logged ``stored_record_unreadable``)
      for a frame sealed for another event (wrong AAD), under a key that no
      longer opens it (wrong key) or with a malformed envelope, and let a
      key outage raise ``EncryptionError``;
    - the chat turn's stream consumer ends the stream with an ``error``
      event, code ``record_unreadable``, at the first such frame (a skipped
      ``end`` would hang the stream, a skipped ``token`` would cut the
      reply);
    - the OpenAI-compatible stream raises it to its caller.

Dependencies:
    - motet.core.security.envelope_decode_helpers, encrypted_stream_codec
    - motet.core.orchestration.orchestrator: DistributedOrchestrator._consume_command_stream
    - motet.interfaces.api.openai_compat.streaming: consume_task_events
    - tests.fixtures.sealed_command_store.KeyService: the stand-in key service

Usage:
    pytest tests/unit/core/test_command_stream_unreadable.py -q
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Tuple

import pytest
from structlog.testing import capture_logs

from motet.core.distributed.tenant_keys import task_response_stream
from motet.core.security.aad_helpers import compute_cmd_meta_aad, compute_command_stream_aad
from motet.core.security.encrypted_stream_codec import encode_encrypted_message_data
from motet.core.security.encryption_service import EncryptionError
from motet.core.security.envelope_decode_helpers import decode_cmd_meta_envelope, decode_command_stream_envelope
from motet.core.security.record_errors import RecordUnreadable
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

TENANT, PROJECT, TASK, COMMAND = "acme", "default", "task-1", "cmd-1"
STREAM = task_response_stream(TENANT, TASK)


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> KeyService:
    service = KeyService()
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: service)
    return service


def _frame(event: str, payload: Dict[str, Any], *, sealed_for_event: str = "") -> Dict[str, str]:
    """A stream entry for ``event``; ``sealed_for_event`` seals it under another event's AAD."""
    aad = compute_command_stream_aad(stream_key=STREAM, event=sealed_for_event or event, task_id=TASK,
                                     command_id=COMMAND, tenant_id=TENANT, project_id=PROJECT)
    fields = encode_encrypted_message_data(message_data=payload, tenant_id=TENANT, project_id=PROJECT,
                                           context="command_stream", aad=aad)
    return {**{k: str(v) for k, v in fields.items()}, "event": event, "command_id": COMMAND}


def _decode(fields: Dict[str, str]) -> Dict[str, Any]:
    return decode_command_stream_envelope(envelope_json=fields["_envelope"], stream_key=STREAM, event=fields["event"],
                                          task_id=TASK, command_id=COMMAND, tenant_id=TENANT, project_id=PROJECT)


# --- the decode helpers ---


def test_a_frame_that_opens_decodes(keys: KeyService) -> None:
    assert _decode(_frame("token", {"data": "hi"})) == {"data": "hi"}


@pytest.mark.parametrize("how", ["wrong_aad", "wrong_key", "malformed"])
def test_a_frame_that_does_not_open_is_unreadable(keys: KeyService, how: str) -> None:
    fields = _frame("token", {"data": "hi"}, sealed_for_event="end" if how == "wrong_aad" else "")
    if how == "wrong_key":
        keys.rekeyed = True
    if how == "malformed":
        fields["_envelope"] = "{not json"
    with capture_logs() as logs, pytest.raises(RecordUnreadable) as raised:
        _decode(fields)
    assert raised.value.store == "command_stream" and raised.value.tenant_id == TENANT
    assert [e["store"] for e in logs if e["event"] == "stored_record_unreadable"] == ["command_stream"]


def test_a_key_outage_on_a_frame_is_not_unreadable(keys: KeyService) -> None:
    fields = _frame("token", {"data": "hi"})
    keys.down = True
    with pytest.raises(EncryptionError, match="Failed to fetch KEK"):
        _decode(fields)


@pytest.mark.parametrize("how", ["wrong_aad", "wrong_key"])
def test_a_cmd_meta_envelope_that_does_not_open_is_unreadable(keys: KeyService, how: str) -> None:
    import json

    from motet.core.security.envelope_helper import envelope_encrypt_bytes

    sealed_for = "other" if how == "wrong_aad" else COMMAND
    envelope = envelope_encrypt_bytes(payload_bytes=b'{"a": 1}', tenant_id=TENANT, encryption_service=keys,
                                      context="cmd_meta",
                                      aad=compute_cmd_meta_aad(command_id=sealed_for, tenant_id=TENANT,
                                                               project_id=PROJECT)).envelope
    if how == "wrong_key":
        keys.rekeyed = True
    with pytest.raises(RecordUnreadable) as raised:
        decode_cmd_meta_envelope(envelope_json=json.dumps(envelope), command_id=COMMAND, tenant_id=TENANT,
                                 project_id=PROJECT)
    assert raised.value.store == "cmd_meta" and raised.value.key == f"cmd:meta:{COMMAND}"


# --- the consumers ---


class _Stream:
    """An async client whose task stream holds ``entries`` (read once)."""

    def __init__(self, entries: List[Tuple[str, Dict[str, str]]]) -> None:
        self._entries = entries
        self.closed = False

    async def xread(self, streams: Dict[str, str], count: int = 25, block: int = 1000) -> Any:
        entries, self._entries = self._entries, []
        return [(STREAM, entries)] if entries else []

    async def close(self) -> None:
        self.closed = True


def _entries() -> List[Tuple[str, Dict[str, str]]]:
    return [
        ("1-0", _frame("token", {"data": "Hel"})),
        ("2-0", _frame("token", {"data": "lo"}, sealed_for_event="end")),  # does not open here
        ("3-0", _frame("end", {"content": "Hello"})),
    ]


@pytest.mark.asyncio
async def test_the_turn_stream_ends_with_record_unreadable_at_a_frame_that_does_not_open(
        keys: KeyService, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.orchestration.orchestrator import DistributedOrchestrator

    stream = _Stream(_entries())
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_redis_client", lambda *_a, **_k: stream)
    orch = DistributedOrchestrator.__new__(DistributedOrchestrator)
    orch.state = None
    orch.event_bus = None

    async def _no_publish(_event: Dict[str, Any]) -> None:
        return None

    orch._maybe_publish_event = _no_publish  # type: ignore[method-assign]
    turn = asyncio.create_task(asyncio.sleep(0))
    events = [ev async for ev in orch._consume_command_stream(TASK, "conv-1", turn, tenant_id=TENANT)]

    assert [ev["event"] for ev in events] == ["token", "error"]
    assert events[1]["code"] == "record_unreadable" and events[1]["retryable"] is False
    assert stream.closed


@pytest.mark.asyncio
async def test_the_openai_compatible_stream_raises_at_a_frame_that_does_not_open(
        keys: KeyService, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.openai_compat.streaming import consume_task_events

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_redis_client",
                        lambda *_a, **_k: _Stream(_entries()))
    command = asyncio.create_task(asyncio.sleep(0))
    seen: List[str] = []
    with pytest.raises(RecordUnreadable):
        async for item in consume_task_events(TASK, command, tenant_id=TENANT):
            seen.append(item["event"])
    assert seen == ["token"]
