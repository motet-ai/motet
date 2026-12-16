"""
Motet - Live Tool Output Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-28

Description:
    ``motet.core.tools.tool_output``: outside a call marked by
    ``running_tool_call`` there is no sink; inside one, each piece of output
    is a ``tool_output`` event on the call's stream, tagged with the tool
    and its ``tool_call_id``, and ``truncated`` says once that the live
    view stopped short. A stream write that fails is logged, never raised.

Dependencies:
    - motet.core.tools.tool_output
    - motet.core.commands.context (get_motet_context_optional patched)

Usage:
    pytest tests/unit/core/tools/test_tool_output.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from motet.core.commands import context as motet_context
from motet.core.tools.tool_output import running_tool_call, tool_output_sink


class _Motet:
    def __init__(self, fail: bool = False) -> None:
        self.events: List[Dict[str, Any]] = []
        self.fail = fail

    def stream_event(self, name: str, **fields: Any) -> None:
        if self.fail:
            raise ConnectionError("stream down")
        self.events.append({"name": name, "stream_key": fields.get("stream_key"), **json.loads(fields["data"])})


@pytest.fixture
def motet(monkeypatch: pytest.MonkeyPatch) -> _Motet:
    ctx = _Motet()
    monkeypatch.setattr(motet_context, "get_motet_context_optional", lambda: ctx)
    return ctx


def test_there_is_no_sink_outside_a_tool_call(motet: _Motet) -> None:
    assert tool_output_sink() is None


def test_each_piece_of_output_is_a_tool_output_event_for_the_call(motet: _Motet) -> None:
    with running_tool_call("core.code_shell", "call-1", "acme:task:t1:response"):
        sink = tool_output_sink()
        assert sink is not None
        sink("stdout", "building\n")
        sink("stderr", "")  # nothing to say: no event
        sink("stdout", "done\n", skipped=900)
        sink.truncated()
    assert tool_output_sink() is None  # the mark ends with the call
    assert motet.events == [
        {"name": "tool_output", "stream_key": "acme:task:t1:response", "tool_name": "core.code_shell",
         "tool_call_id": "call-1", "stream": "stdout", "text": "building\n", "skipped": 0},
        {"name": "tool_output", "stream_key": "acme:task:t1:response", "tool_name": "core.code_shell",
         "tool_call_id": "call-1", "stream": "stdout", "text": "done\n", "skipped": 900},
        {"name": "tool_output", "stream_key": "acme:task:t1:response", "tool_name": "core.code_shell",
         "tool_call_id": "call-1", "truncated": True},
    ]


def test_a_failed_stream_write_never_fails_the_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(motet_context, "get_motet_context_optional", lambda: _Motet(fail=True))
    with running_tool_call("core.skill_shell", "call-2"):
        sink = tool_output_sink()
        assert sink is not None
        sink("stdout", "x")
        sink.truncated()


def test_no_sink_without_a_command_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(motet_context, "get_motet_context_optional", lambda: None)
    with running_tool_call("core.code_shell", "call-3"):
        assert tool_output_sink() is None
