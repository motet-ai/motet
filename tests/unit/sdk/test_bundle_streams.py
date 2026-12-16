"""
Motet - Bundle stream rules and activity labels in the SDK

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    One stream policy (``motet_sdk.streams``) holds everywhere bundle code
    writes: Motet's frame names and another task's response stream are
    refused, ``token`` and the bundle's own names are not, and the TTL is
    held to a minute through a day. ``MockMotetContext`` with a bundle and
    the local runtime refuse what a seat refuses. A command's
    ``activity=`` label is checked by the decorator, carried in its
    descriptor, reported by both lints, and registered on the seat; a bad
    one never reaches the runtime's decorator. A tool's live output
    (``motet.tool_output``) is held to the shells' budget by the mock, the
    local runtime and the runtime context, which writes it only inside a
    tool call. A tool's ``presentation={"activity": ...}`` label gets the
    command label's checks and reaches the registry the start frame reads.

Dependencies:
    - motet_sdk.streams, motet_sdk.motet_namespace, motet_sdk.process.host
    - motet_sdk.testing.MockMotetContext, motet_sdk.local_runtime.LocalRuntime
    - motet_sdk.bundle_build.contract, motet.core.bundles.bundle_lint
    - motet.core.bundles.process.registration, motet.core.tools.presentation

Usage:
    pytest tests/unit/sdk/test_bundle_streams.py -q
"""

from __future__ import annotations

import ast
import shutil
from pathlib import Path
from typing import Any

import pytest

from motet_sdk.streams import (
    activity_label_problem,
    bundle_stream_ttl,
    response_stream_task,
    stream_refusal,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
PROBE = REPO_ROOT / "tests" / "bundles" / "local-probe"


def test_the_stream_policy() -> None:
    def refused(event: str, key: Any = None) -> bool:
        return bool(stream_refusal(event, tenant_id="acme", task_id="t1", stream_key=key))

    assert all(refused(name) for name in ("end", "suspended", "error", "reasoning_step", "tool_output",
                                         "activity", "command_start", "agentic_loop_iteration"))
    assert not refused("token") and not refused("rows_loaded")
    assert refused("progress", "acme:task:t2:response") and refused("progress", "task:t2:response:loop")
    assert not refused("progress", "acme:task:t1:response:loop") and not refused("progress", "sales:t1:events")
    assert response_stream_task("acme:task:t9:response", "acme") == "t9"
    assert response_stream_task("acme:stream:x", "acme") is None
    assert [bundle_stream_ttl(t) for t in (1, 3600, 10**9)] == [60, 3600, 86400]


def test_the_activity_label_rule() -> None:
    assert activity_label_problem("Looking up orders") == ""
    assert activity_label_problem("") == "is empty"
    assert "limit is 80" in activity_label_problem("x" * 81)
    assert "plain text" in activity_label_problem("line one\nline two")
    assert "plain text" in activity_label_problem("<b>bold</b>")
    assert activity_label_problem(3) == "must be a string"


def test_a_mock_context_with_a_bundle_refuses_what_a_seat_refuses() -> None:
    from motet_sdk.testing import MockMotetContext

    mock = MockMotetContext(bundle_id="sales", tenant_id="acme", task_id="t1")
    mock.stream_event("progress", step=1)
    mock.stream_token("hello")
    with pytest.raises(PermissionError, match="Motet's own frames"):
        mock.stream_event("end", content="Done.")
    with pytest.raises(PermissionError, match="another task"):
        mock.stream_token("x", stream_key="acme:task:t2:response")
    assert [e["event_type"] for e in mock.stream_events] == ["progress"] and mock.stream_tokens == ["hello"]
    MockMotetContext(tenant_id="acme", task_id="t1").stream_event("end")  # runtime code: no bundle, no rule


def test_the_local_runtime_refuses_what_a_seat_refuses(tmp_path: Path) -> None:
    from motet_sdk.local_runtime import LocalRuntime

    bundle = tmp_path / "local-probe"
    shutil.copytree(PROBE, bundle)
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        rt.serve_notification("stream.event", {"call": "c1", "event_type": "end", "fields": {}})
        rt.serve_notification("stream.token", {"call": "c1", "token": "x", "stream_key": "local:task:other:response"})
        rt.serve_notification("stream.event", {"call": "c1", "event_type": "progress", "fields": {"step": 1}})
        rt.serve_notification("stream.ensure", {"call": "c1", "ttl_seconds": 1})
        assert [u.outcome for u in rt.upcalls if u.method.startswith("stream.")] == ["refused", "refused"]
        assert [e["method"] for e in rt.stream_events] == ["stream.event", "stream.ensure"]
        assert rt.stream_events[-1]["ttl_seconds"] == 60 and rt.tokens == []


def test_the_decorator_checks_and_describes_the_label() -> None:
    from motet_sdk import motet
    from motet_sdk import motet_namespace
    from motet_sdk.process import host

    with motet_namespace.active_namespace("shop"):
        @motet.command(activity="  Looking up orders ")
        def find_orders(data: Any, motet: Any) -> dict:
            """Find orders."""
            return {}

        with pytest.raises(ValueError, match="activity=.*'shop.bad'.*plain text"):
            @motet.command(activity="two\nlines")
            def bad(data: Any, motet: Any) -> dict:
                """Bad."""
                return {}

    described = {d["name"]: d for d in host.describe("shop", "shop")["commands"]}
    assert described["shop.find_orders"]["activity"] == "Looking up orders"


def test_both_lints_report_a_bad_label() -> None:
    from motet.core.bundles.bundle_lint import _lint_bundle_contract
    from motet_sdk.bundle_build.contract import command_activity_errors

    source = '''
from motet_sdk import motet

@motet.command(activity="Looking up orders")
def ok(data, motet): ...

@motet.command(activity=LABEL)
def computed(data, motet): ...

@motet.command(activity="x" * 3)
def expression(data, motet): ...

@motet.command(activity="<i>loud</i>")
def markup(data, motet): ...
'''
    tree = ast.parse(source)
    messages = [e["message"] for e in command_activity_errors("commands/a.py", tree)]
    assert [m.split("'")[1] for m in messages] == ["computed", "expression", "markup"]
    assert "string literal" in messages[0] and "plain text" in messages[2]
    platform = [e.message for e in _lint_bundle_contract("commands/a.py", tree)]
    assert sum("activity" in m for m in platform) == 3


def test_the_seat_registers_the_label_and_drops_a_bad_one() -> None:
    from motet.core.bundles.process.registration import register_command
    from motet.core.commands.command_type_registry import command_type_registry

    base = {"kind": "command", "description": "Find.", "schema": {}, "scope_keys": ["*:*:*:*"]}
    try:
        register_command("shop", {**base, "name": "shop.labelled", "activity": "Looking up orders"}, None)
        register_command("shop", {**base, "name": "shop.mislabelled", "activity": "a\nb"}, None)
        labelled = command_type_registry.get("shop.labelled").implementation
        mislabelled = command_type_registry.get("shop.mislabelled").implementation
        assert labelled._config.activity == "Looking up orders"
        assert mislabelled._config.activity is None
    finally:
        for name in ("shop.labelled", "shop.mislabelled"):
            command_type_registry.unregister(name)


def test_the_tool_output_budget_keeps_pieces_small_and_stops_at_the_cap() -> None:
    from motet_sdk.streams import ToolOutputBudget, keep_tail

    assert keep_tail("abc") == ("abc", 0) and keep_tail("é" * 3000)[1] > 0
    budget = ToolOutputBudget()
    first = budget.take("stdout", "x" * 5000)
    assert len(first) == 1 and len(first[0]["text"]) == 4096 and first[0]["skipped"] == 904
    sent = [m for _ in range(300) for m in budget.take("stdout", "y" * 4096)]
    assert sent[-1] == {"truncated": True} and budget.truncated
    assert budget.take("stdout", "more") == []


def test_the_mock_and_the_local_runtime_hold_tool_output_to_the_budget(tmp_path: Path) -> None:
    from motet_sdk.local_runtime import LocalRuntime
    from motet_sdk.testing import MockMotetContext

    mock = MockMotetContext(bundle_id="shop", tenant_id="acme", task_id="t1")
    mock.tool_output("building...\n")
    mock.tool_output("warning\n", stream="stderr")
    assert [(o["stream"], o["text"]) for o in mock.tool_outputs] == [("stdout", "building...\n"), ("stderr", "warning\n")]
    with pytest.raises(ValueError, match="stdout, stderr"):
        mock.tool_output("x", stream="video")

    bundle = tmp_path / "local-probe"
    shutil.copytree(PROBE, bundle)
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        rt.serve_notification("tool_output.send", {"call": "c1", "stream": "stdout", "text": "x" * 5000, "skipped": 0})
        rt.serve_notification("tool_output.send", {"call": "c1", "truncated": True})
        rt.serve_notification("tool_output.send", {"call": "c1", "stream": "stdout", "text": "late"})
        assert [len(o.get("text", "")) for o in rt.tool_output] == [4096, 0]
        assert rt.tool_output[-1] == {"truncated": True}


def test_runtime_code_writes_tool_output_only_inside_a_tool_call() -> None:
    import json

    from motet.core.commands.context import MotetContext, _clear_motet_context, _set_motet_context
    from motet.core.tools.tool_output import running_tool_call

    motet = MotetContext(redis=None, worker_context={}, task_id="t1", command_id="c1", tenant_id="acme",
                         project_id="default")
    frames: list = []
    motet.stream_event = lambda event_type, stream_key=None, **fields: frames.append(json.loads(fields["data"]))  # type: ignore[method-assign]
    _set_motet_context(motet)
    try:
        motet.tool_output("ignored")  # no tool call: nowhere to show it
        with running_tool_call("core.demo", "call-1", None):
            motet.tool_output("hello\n")
    finally:
        _clear_motet_context()
    assert [(f["tool_call_id"], f["text"]) for f in frames] == [("call-1", "hello\n")]


def test_the_decorator_checks_and_describes_a_tool_label() -> None:
    from motet_sdk import motet
    from motet_sdk import motet_namespace
    from motet_sdk.process import host

    with motet_namespace.active_namespace("shop"):
        @motet.tool(description="Find orders.",
                    presentation={"activity": " Looking up orders ", "observation_clip": "head"})
        def find_orders(params: dict) -> dict:
            return {}

        @motet.tool(description="Ping.")
        def ping(params: dict) -> dict:
            return {}

        with pytest.raises(ValueError, match="presentation=.*'shop.bad_tool'.*80"):
            @motet.tool(description="Bad.", presentation={"activity": "x" * 81})
            def bad_tool(params: dict) -> dict:
                return {}

    described = {d["name"]: d for d in host.describe("shop", "shop")["tools"]}
    assert described["shop.find_orders"]["presentation"] == {
        "activity": "Looking up orders", "observation_clip": "head"}
    assert "activity" not in described["shop.ping"]["presentation"]


def test_both_lints_report_a_bad_tool_label() -> None:
    from motet.core.bundles.bundle_lint import _lint_bundle_contract
    from motet_sdk.bundle_build.contract import tool_activity_errors

    source = '''
from motet_sdk import motet

@motet.tool(description="d", presentation={"activity": "Looking up orders"})
def ok(params): ...

@motet.tool(description="d", presentation=PRESENTATION)
def elsewhere(params): ...

@motet.tool(description="d", presentation={"activity": LABEL})
def computed(params): ...

@motet.tool(description="d", presentation={"activity": "two\\nlines"})
def two_lines(params): ...
'''
    tree = ast.parse(source)
    messages = [e["message"] for e in tool_activity_errors("tools/a.py", tree)]
    assert [m.split("'")[1] for m in messages] == ["computed", "two_lines"]
    assert "string literal" in messages[0] and "plain text" in messages[1]
    platform = [e.message for e in _lint_bundle_contract("tools/a.py", tree)]
    assert sum("presentation" in m for m in platform) == 2


def test_the_seat_registers_a_tool_label_the_start_frame_reads() -> None:
    from motet.core.bundles.process.registration import register_tool
    from motet.core.tools import registry as tool_registry
    from motet.core.tools.presentation import tool_activity_label

    base = {"kind": "tool", "description": "Find.", "schema": {}, "scope_keys": ["*:*:*:*"]}
    try:
        register_tool("shop", {**base, "name": "shop.labelled", "presentation": {"activity": "Looking up orders"}})
        register_tool("shop", {**base, "name": "shop.mislabelled", "presentation": {"activity": "<b>x</b>"}})
        register_tool("shop", {**base, "name": "shop.plain"})
        assert tool_activity_label(tool_registry, "shop.labelled") == "Looking up orders"
        assert tool_activity_label(tool_registry, "shop.mislabelled") is None
        assert tool_activity_label(tool_registry, "shop.plain") is None
    finally:
        for name in ("shop.labelled", "shop.mislabelled", "shop.plain"):
            tool_registry.unregister(name)
