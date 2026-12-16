"""
Motet - MCP stream link: the key, the envelope, and which key a stream's entries use

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The parts of a stream link both ends share: the key derived from the
    seat's secret, the sealed envelope, the table of held keys, and the
    rule that a held link's streams are sealed and opened under the link's
    key and never the organization's.

Dependencies:
    - pytest
    - motet.core.mcp.stream_link, motet.core.mcp.stream_encryption,
      motet.core.mcp.protocol

Usage:
    pytest tests/unit/core/mcp/test_stream_link.py -q

Notes:
    - No Valkey: these tests stop at the fields an XADD would carry.
    - The organization's encryption service is replaced by one that fails
      the test when asked, wherever a link's key must be the only key.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from motet.core.mcp.protocol import MCPRequestMessage, StreamType, Visibility, generate_stream_name
from motet.core.mcp.stream_encryption import decode_mcp_stream_fields, encode_mcp_stream_fields
from motet.core.mcp.stream_link import (
    LINK_ALG,
    derive_link_key,
    forget_link_key,
    hold_link_key,
    is_link_envelope,
    link_key_for_stream,
    open_link_entry,
    seal_link_entry,
)
from motet.core.security.record_errors import RecordUnreadable

PREFIX = "mcp_0123456789"


def _stream(stream_type: StreamType = StreamType.REQUESTS, prefix: str = PREFIX) -> str:
    return generate_stream_name("weather", Visibility.TENANT, "weather:acme", stream_type, routing_prefix=prefix,
                                bus_tenant_id="acme")


def _request() -> MCPRequestMessage:
    return MCPRequestMessage(id="req-1", service_id="weather", instance_key="weather:acme", tenant_id="acme",
                             project_id="default",
                             jsonrpc_request={"jsonrpc": "2.0", "id": "req-1", "method": "tools/call",
                                              "params": {"name": "forecast", "arguments": {"city": "Boston"}}})


@pytest.fixture
def held():
    key = derive_link_key("the-seats-secret", "weather:acme")
    hold_link_key(PREFIX, key)
    yield key
    forget_link_key(PREFIX)


@pytest.fixture
def no_tenant_key(monkeypatch):
    def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a stream link's entries must not use the organization's key")

    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", _fail)


def _decode(fields: dict, stream: str) -> Any:
    return decode_mcp_stream_fields(
        stream_name=stream, envelope_json=fields["_envelope"], message_type=fields["message_type"],
        request_id=fields["request_id"], tenant_id=fields["tenant_id"], project_id=fields["project_id"],
        service_id=fields["service_id"],
    )


def test_the_key_depends_on_the_secret_and_on_the_instance():
    key = derive_link_key("secret-a", "weather:acme")

    assert len(key) == 32
    assert key == derive_link_key("secret-a", "weather:acme")
    assert key != derive_link_key("secret-b", "weather:acme")
    assert key != derive_link_key("secret-a", "weather:globex")


@pytest.mark.parametrize("secret, instance_key", [("", "weather:acme"), ("secret", "")])
def test_a_key_needs_a_secret_and_an_instance(secret, instance_key):
    with pytest.raises(ValueError):
        derive_link_key(secret, instance_key)


def test_an_envelope_opens_only_under_its_key_and_its_associated_data():
    key = derive_link_key("secret", "weather:acme")
    envelope = seal_link_entry(key, b"aad", b"payload")

    assert is_link_envelope(envelope) and json.loads(envelope)["alg"] == LINK_ALG
    assert open_link_entry(key, b"aad", envelope) == b"payload"
    with pytest.raises(ValueError, match="does not open"):
        open_link_entry(key, b"other aad", envelope)
    with pytest.raises(ValueError, match="does not open"):
        open_link_entry(derive_link_key("other", "weather:acme"), b"aad", envelope)
    with pytest.raises(ValueError):
        open_link_entry(key, b"aad", '{"alg": "something-else"}')
    assert seal_link_entry(key, b"aad", b"payload") != envelope  # a fresh nonce each time


def test_a_held_key_is_found_by_any_stream_of_its_link_and_no_other(held):
    for stream_type in (StreamType.REQUESTS, StreamType.RESPONSES, StreamType.LINK, StreamType.EVENTS):
        assert link_key_for_stream(_stream(stream_type)) == held
    assert link_key_for_stream(_stream(prefix="mcp-tenant-acme")) is None
    assert link_key_for_stream("acme:worker.core_1") is None


def test_a_links_stream_is_sealed_and_opened_under_the_links_key_alone(held, no_tenant_key):
    stream = _stream()

    fields = encode_mcp_stream_fields(stream_name=stream, message=_request(), tenant_id="acme",
                                      project_id="default", message_type="requests")

    assert is_link_envelope(fields["_envelope"]) and "Boston" not in json.dumps(fields)
    assert {fields["request_id"], fields["service_id"], fields["tenant_id"]} == {"req-1", "weather", "acme"}
    assert _decode(fields, stream)["jsonrpc_request"]["params"]["arguments"] == {"city": "Boston"}


def test_an_entry_moved_to_another_stream_of_the_link_does_not_open(held, no_tenant_key):
    fields = encode_mcp_stream_fields(stream_name=_stream(), message=_request(), tenant_id="acme",
                                      project_id="default", message_type="requests")

    with pytest.raises(RecordUnreadable):
        _decode(fields, _stream(StreamType.LINK))


def test_a_links_entry_is_unreadable_to_a_process_that_holds_no_key(held, no_tenant_key):
    stream = _stream()
    fields = encode_mcp_stream_fields(stream_name=stream, message=_request(), tenant_id="acme",
                                      project_id="default", message_type="requests")
    forget_link_key(PREFIX)

    with pytest.raises(RecordUnreadable):
        _decode(fields, stream)


def test_an_entry_not_sealed_for_the_link_is_refused_on_a_links_stream(held, no_tenant_key):
    with pytest.raises(RecordUnreadable):
        decode_mcp_stream_fields(stream_name=_stream(), envelope_json='{"v": 1, "ciphertext": "x"}',
                                 message_type="requests", request_id="req-1", tenant_id="acme",
                                 project_id="default", service_id="weather")


def test_the_link_stream_type_is_part_of_a_stream_name():
    assert _stream(StreamType.LINK) == f"acme:mcp:{PREFIX}:mcp-weather-tenant-acme-link"
