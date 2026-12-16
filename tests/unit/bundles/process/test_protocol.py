"""
Motet - Bundle process protocol tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The wire between a bundle seat's runtime and its bundle process: frames
    (header, JSON, byte attachments, the size limit), JSON-RPC message
    shapes and ids, named errors beside their codes and the SDK exceptions
    they map to, the interface description's validator, and the coverage
    tests that hold the SDK's remote context and the runtime's servicer to
    the description: every upcall the context makes is in it, every
    call the runtime makes is served by the host, and every method in it
    has a handler on the side that receives it.

Dependencies:
    - motet_sdk.process: wire, interface, errors, remote_context, host
    - motet.core.bundles.process: servicer, session

Usage:
    pytest tests/unit/bundles/process/test_protocol.py -q

Notes:
    - The SDK's ``MotetContext`` Protocol is the author surface; the
      remote context must cover every member of it.
"""

from __future__ import annotations

import inspect
import io
import re
from typing import Any, Dict, List

import pytest
from pydantic import BaseModel

from motet_sdk import MotetContext as MotetContextProtocol
from motet_sdk.models import ApplyExecutionError, CommandExecutionError, GatherExecutionError
from motet_sdk.process import errors, wire
from motet_sdk.process.interface import interface, validate, validate_params, validate_result
from motet_sdk.process.remote_context import RemoteMotetContext, command_name


# --- frames ---


class _Sock:
    """A socket double over bytes."""

    def __init__(self, data: bytes = b"") -> None:
        self._buf = io.BytesIO(data)

    def recv(self, n: int) -> bytes:
        return self._buf.read(n)


def test_a_frame_carries_json_and_its_bytes_as_attachments() -> None:
    message = wire.request("artifacts.put", {"call": "c1", "payload": b"\x00\x01binary", "meta": {"tags": [b"x"]}}, 7)

    encoded = wire.encode_frame(message)
    header = encoded[: wire.HEADER.size]
    json_len, blob_len = wire.HEADER.unpack(header)

    assert blob_len == len(b"\x00\x01binary") + 1
    assert b"binary" not in encoded[wire.HEADER.size: wire.HEADER.size + json_len]
    decoded = wire.read_frame(_Sock(encoded))
    assert decoded == message
    assert isinstance(decoded["params"]["payload"], bytes)


def test_two_frames_on_one_socket_are_read_in_order_and_eof_is_none() -> None:
    a = wire.notification("stream.token", {"call": "c", "token": "a"})
    b = wire.result_reply(3, {"data": 1}, more=True)
    sock = _Sock(wire.encode_frame(a) + wire.encode_frame(b))

    assert wire.read_frame(sock) == a
    assert wire.read_frame(sock) == b
    assert wire.read_frame(sock) is None


def test_a_frame_over_the_limit_is_refused_on_both_sides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wire, "MAX_FRAME_BYTES", 64)
    with pytest.raises(wire.FrameError):
        wire.encode_frame(wire.request("call", {"data": "x" * 100}, 1))
    huge = wire.HEADER.pack(1000, 0) + b"{"
    with pytest.raises(wire.FrameError):
        wire.read_frame(_Sock(huge))


def test_a_truncated_frame_is_an_error_not_a_hang() -> None:
    encoded = wire.encode_frame(wire.request("ping", {}, 1))
    with pytest.raises(wire.FrameError):
        wire.read_frame(_Sock(encoded[:-3]))


def test_message_shapes_and_ids() -> None:
    assert wire.is_request(wire.request("ping", {}, 1))
    assert wire.is_notification(wire.notification("cancel", {"call": "c"}))
    assert wire.is_reply(wire.result_reply(1, {}))
    assert wire.is_reply(wire.error_reply(1, wire.E_TIMEOUT, "late"))
    assert not wire.is_notification(wire.request("ping", {}, 0))  # id 0 is an id
    assert wire.result_reply(9, {"x": 1}, more=True)["more"] is True
    assert "more" not in wire.result_reply(9, {"x": 1})


def test_named_errors_carry_stable_codes() -> None:
    reply = wire.error_reply(4, wire.E_PERMISSION, "no", details={"area": "tools"}, traceback="tb")

    assert reply["error"]["code"] == -32001
    assert reply["error"]["data"] == {"name": wire.E_PERMISSION, "details": {"area": "tools"}, "traceback": "tb"}
    assert wire.error_name(reply["error"]) == wire.E_PERMISSION
    assert wire.error_name({"code": -32003}) == wire.E_TIMEOUT
    assert wire.error_name({"code": -32601, "message": "nope"}) == wire.E_PROTOCOL
    assert len({code for code, _ in wire.ERRORS.values()}) == len(wire.ERRORS)
    for name, entry in interface().errors.items():
        assert wire.ERRORS[name][0] == entry["code"], name


# --- errors map to the SDK's exceptions ---


def _error(name: str, details: Dict[str, Any] | None = None, message: str = "m") -> Dict[str, Any]:
    return wire.error_reply(1, name, message, details=details, traceback="Traceback...")["error"]


def test_command_failures_keep_their_types() -> None:
    base = {"error_type": "ValueError", "message": "bad", "details": {"k": 1}, "recoverable": False,
            "command_type": "core.x", "command_id": "cmd"}
    plain = errors.exception_for_error(_error(wire.E_COMMAND_FAILED, base))
    gather = errors.exception_for_error(_error(wire.E_COMMAND_FAILED, {**base, "partial_results": [1, {"_error": True}]}))
    apply = errors.exception_for_error(_error(wire.E_COMMAND_FAILED, {**base, "total_inputs": 3, "successful": 0, "failed": 3}))

    assert type(plain) is CommandExecutionError and plain.error_type == "ValueError" and plain.command_id == "cmd"
    assert isinstance(gather, GatherExecutionError) and gather.partial_results == [1, {"_error": True}]
    assert isinstance(apply, ApplyExecutionError) and (apply.total_inputs, apply.failed) == (3, 3)


def test_the_other_named_errors_map_to_their_exceptions() -> None:
    refused = errors.exception_for_error(_error(wire.E_PERMISSION, {"bundle_id": "b", "area": "tools", "reason": "r"}))
    assert isinstance(refused, PermissionError) and isinstance(refused, errors.BundlePermissionRefused)
    assert (refused.bundle_id, refused.area) == ("b", "tools")
    assert isinstance(errors.exception_for_error(_error(wire.E_SUSPENDED)), errors.CallSuspended)
    assert isinstance(errors.exception_for_error(_error(wire.E_CANCELLED)), errors.CallCancelled)
    assert isinstance(errors.exception_for_error(_error(wire.E_TIMEOUT)), errors.CallTimeout)
    assert isinstance(errors.exception_for_error(_error(wire.E_PROCESS_GONE)), errors.ProcessGone)
    helper = errors.exception_for_error(_error(wire.E_HELPER, {"exception": "ValueError", "message": "unknown scope"}))
    assert type(helper) is ValueError and str(helper) == "unknown scope" and helper.remote_traceback == "Traceback..."
    unknown = errors.exception_for_error(_error(wire.E_HELPER, {"exception": "WeirdError", "message": "x"}))
    assert isinstance(unknown, errors.RemoteError) and unknown.name == wire.E_HELPER
    protocol = errors.exception_for_error({"code": -32601, "message": "method not found"}, method="zap")
    assert isinstance(protocol, errors.ProtocolError) and "zap" in str(protocol)


def test_call_suspended_is_not_caught_by_except_exception() -> None:
    with pytest.raises(errors.CallSuspended):
        try:
            raise errors.CallSuspended()
        except Exception:  # pragma: no cover - the point is that this does not run
            raise AssertionError("except Exception caught CallSuspended")


def test_an_exception_becomes_a_call_failed_error_with_its_traceback() -> None:
    try:
        raise KeyError("missing")
    except KeyError as exc:
        name, message, details, tb = errors.error_from_exception(exc)
    assert name == wire.E_CALL_FAILED
    assert details == {"exception": "KeyError", "message": "'missing'"}
    assert "KeyError" in tb and "raise KeyError" in tb


# --- the interface description and its validator ---


def test_the_description_names_the_protocol_and_every_upcall_carries_a_call_id() -> None:
    spec = interface()
    assert (spec.protocol, spec.version) == (wire.PROTOCOL_NAME, wire.PROTOCOL_VERSION)
    for name in spec.names(direction="bundle>runtime", kind="request"):
        if name == "ready":
            continue
        params = spec.methods[name]["params"]
        assert "call" in params["required"], name
    assert spec.is_streamed("events.observe") and not spec.is_streamed("state.get")
    assert spec.frame["max_bytes"] == wire.MAX_FRAME_BYTES
    assert (spec.frame["stream_window"], spec.frame["ack_every"]) == (wire.STREAM_WINDOW, wire.ACK_EVERY)


def test_the_validator_covers_the_schema_features_the_description_uses() -> None:
    assert validate_params("state.get", {"call": "c1", "key": "k", "scope": "project"}) == []
    assert validate_params("state.get", {"key": "k"}) == ["params: missing 'call'"]
    assert validate_params("state.get", {"call": "", "key": "k"}) == ["params.call: shorter than 1"]
    assert validate_params("state.get", {"call": "c", "key": 3}) == ["params.key: expected string, got int"]
    assert validate_params("state.get", {"call": "c", "key": "k", "extra": 1}) == ["params: unexpected member 'extra'"]
    assert validate_params("call", {"call": "c", "kind": "job", "name": "n", "data": {}, "context": {}})[0].startswith("params.kind: not one of")
    assert validate_params("nope", {}) == ["unknown method 'nope'"]
    assert validate_result("state.keys", {"keys": ["a", 1]}) == ["result.keys[1]: expected string, got int"]
    assert validate_result("cancel", {}) == ["cancel is a notification and has no result"]
    assert validate_params("state.set", {"call": "c", "key": "k", "value": b"bytes"}) == []
    assert validate({"$bytes": [0, 4]}, {"$ref": "#/definitions/bytes"}) == []
    assert validate({"$bytes": [0]}, {"$ref": "#/definitions/bytes"}) == ["$.$bytes: fewer than 2 items"]
    assert validate(True, {"type": "integer"}) == ["$: expected integer, got bool"]
    assert validate_result("commands.get", {"command": None}) == []
    assert validate_result("commands.get", {"command": {"name": "x"}}) == ["result.command: matches none of the allowed shapes"]


# --- coverage: the description, the remote context, the host and the servicer agree ---


def _upcalls_made_by(source: str) -> List[str]:
    """Every method name a module passes to _upcall / _upcall_stream / _notify / self._up / self._notify."""
    names = set(re.findall(r"""(?:_up|_upcall|_upcall_stream|_notify)\(\s*["']([a-z_.]+)["']""", source))
    return sorted(names)


def test_the_remote_context_makes_only_upcalls_the_description_lists() -> None:
    import motet_sdk.process.remote_context as module

    made = _upcalls_made_by(inspect.getsource(module))
    spec = interface()
    listed = set(spec.names(direction="bundle>runtime"))
    unknown = [m for m in made if m not in listed]
    assert unknown == [], unknown
    # Every bundle>runtime method but ready and log is reachable from the context.
    unreached = [m for m in spec.names(direction="bundle>runtime") if m not in made and m not in ("ready", "log", "more.ack")]
    assert unreached == [], unreached


def test_a_tool_descriptor_names_the_bundle_the_runtime_resolved() -> None:
    """Which bundle serves a name is the installed catalog's answer, carried in the descriptor; never read from it."""
    from motet_sdk.process.remote_context import RemoteToolInfo

    assert RemoteToolInfo.from_descriptor({"name": "sales.reports.weekly"}).bundle_id is None
    assert RemoteToolInfo.from_descriptor({"name": "core.web_search"}).bundle_id is None
    assert RemoteToolInfo.from_descriptor({"name": "motet_admin.get_worker_summary"}).bundle_id is None
    assert RemoteToolInfo.from_descriptor({"name": "x.y", "bundle_id": "z"}).bundle_id == "z"


def test_the_servicer_serves_every_upcall_and_notification_in_the_description() -> None:
    import motet.core.bundles.process.servicer as module

    source = inspect.getsource(module)
    spec = interface()
    served = set(re.findall(r"""method\s*==\s*["']([a-z_.]+)["']""", source))
    served |= set(re.findall(r"""method in \(([^)]*)\)""", source) and
                  sum((re.findall(r"""["']([a-z_.]+)["']""", group) for group in re.findall(r"""method in \(([^)]*)\)""", source)), []))
    missing = [m for m in spec.names(direction="bundle>runtime") if m not in served and m not in ("ready", "more.ack")]
    assert missing == [], missing


def test_the_host_serves_every_call_the_runtime_makes() -> None:
    import motet_sdk.process.host as module

    source = inspect.getsource(module)
    spec = interface()
    served = set(re.findall(r"""method\s*==\s*["']([a-z_.]+)["']""", source))
    missing = [m for m in spec.names(direction="runtime>bundle") if m not in served and m not in ("more.ack",)]
    assert missing == [], missing


def test_the_remote_context_covers_the_sdk_protocol() -> None:
    members = [n for n in vars(MotetContextProtocol) if not n.startswith("_")]
    missing = [n for n in members if not hasattr(RemoteMotetContext, n)]
    assert missing == []
    for name in ("do", "join", "apply", "maybe", "dispatch", "observe_events", "stream_event", "stream_token", "add_warning"):
        wanted = [p for p in inspect.signature(getattr(MotetContextProtocol, name)).parameters if p != "self"]
        actual = [p for p in inspect.signature(getattr(RemoteMotetContext, name)).parameters if p != "self"]
        assert actual[: len(wanted)] == wanted or set(wanted) <= set(actual), f"{name}: {actual} != {wanted}"


def test_command_names_come_from_functions_handles_and_strings() -> None:
    from motet_sdk.process.remote_context import RemoteCommandHandle

    def fn() -> None: ...

    fn.__command_type__ = "sales.forecast"  # type: ignore[attr-defined]
    assert command_name(fn) == "sales.forecast"
    assert command_name(RemoteCommandHandle({"name": "core.help"})) == "core.help"
    assert command_name("hosted-demo.format_table") == "hosted-demo.format_table"
    with pytest.raises(TypeError):
        command_name(object())


class Data(BaseModel):
    """A command's data, at module level so a string annotation resolves."""

    n: int = 1


def test_the_sdk_decorators_register_under_the_active_namespace() -> None:
    from motet_sdk import motet
    from motet_sdk.motet_namespace import active_namespace, clear_registrations, registered_commands, registered_tools

    clear_registrations("probe")
    with active_namespace("probe"):
        @motet.command(timeout_seconds=9, resumable=True, description="Counts")
        def count(data: Data, motet: Any) -> dict:
            return {"n": data.n}

        @motet.tool(description="Adds", name="add", schema=Data, category="math", keywords=["sum"], default_timeout_seconds=3)
        def add(params: dict) -> dict:
            return params

    assert count.__command_type__ == "probe.count"  # type: ignore[attr-defined]
    spec = registered_commands()["probe.count"]
    assert (spec.data_class, spec.timeout_seconds, spec.resumable, spec.description, spec.takes_context) == (Data, 9, True, "Counts", True)
    tool = registered_tools()["probe.add"]
    assert (tool.category, tool.schema, tool.options["keywords"]) == ("math", Data, ["sum"])
    assert count(Data(n=2), None) == {"n": 2}  # the function is unchanged
    clear_registrations("probe")
    assert "probe.count" not in registered_commands()
