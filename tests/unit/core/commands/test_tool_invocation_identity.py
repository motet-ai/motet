"""
Motet - Tool Invocation Identity Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    ``core.tool_execution`` and its ToolInvocation record. A call without a
    tenant, project or principal is refused before the tool runs, so no tool
    runs without a record it could store. A service principal (an event
    handler's or schedule's ``run_as``) records its calls in the context's
    project; a call outside a conversation writes no episode (nothing
    replays it; the command's Audit row records it). A record that cannot be written
    leaves the tool's result standing and is reported three ways: the
    ``tool_invocation_persist_failed`` error log with the call's ids, a
    warning on the command envelope, and a tenant seat-log line.

Dependencies:
    - motet.core.commands.builtin.tool: tool_execution, _record_tool_invocation
    - motet.core.memory.manager / inmemory: the real identity check and store
    - motet.core.commands.context: the real MotetContext (identity, warnings)

Usage:
    pytest tests/unit/core/commands/test_tool_invocation_identity.py -q

Notes:
    - The tool body is patched (``_execute_regular_tool``); the persist path,
      MemoryManager and MotetContext are real.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.commands.context import MotetContext
from motet.core.memory.inmemory import InMemoryStore
from motet.core.memory.manager import MemoryManager

pytestmark = pytest.mark.unit


class _BrokenStore(InMemoryStore):
    def upsert(self, item: Any) -> None:
        raise ConnectionError("memory store unreachable")


def _context(
    *,
    tenant_id: str = "acme",
    project_id: str = "default",
    principal_id: str = "acme-user",
    conversation_id: str = "conv-1",
    store: Optional[InMemoryStore] = None,
) -> Tuple[MotetContext, InMemoryStore, List[Tuple[str, Dict[str, Any]]]]:
    store = store if store is not None else InMemoryStore()
    manager = MemoryManager(SimpleNamespace(memory=store, config=None, vector=None))
    stack = SimpleNamespace(config=None, tool_registry=SimpleNamespace(get=lambda name: None), memory_manager=manager)
    motet = MotetContext(
        worker_context={"stack": stack, "memory_manager": manager},
        task_id="task-1",
        conversation_id=conversation_id,
        command_id="cmd-1",
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )
    frames: List[Tuple[str, Dict[str, Any]]] = []
    motet.stream_event = lambda event_type, stream_key=None, **fields: frames.append((event_type, fields))  # type: ignore[method-assign]
    return motet, store, frames


def _run(motet: MotetContext, execute: Any) -> Any:
    with patch.object(tool_mod, "get_motet_context", return_value=motet), patch.object(
        tool_mod, "_execute_regular_tool", side_effect=execute
    ):
        return tool_mod.tool_execution.__wrapped__(
            ToolExecutionData(tool_name="core.current_time", parameters={"timezone": "UTC"}, tool_call_id="call_1")
        )


def _ok(*_a: Any, **_k: Any) -> Dict[str, Any]:
    return {"status": "success", "result": "12:00 UTC"}


def _records(store: InMemoryStore) -> List[Any]:
    return [item for item in store.all() if item.type == "tool_invocation"]


@pytest.mark.parametrize("missing", ["principal_id", "tenant_id", "project_id"])
def test_a_call_without_identity_is_refused_before_the_tool_runs(missing: str) -> None:
    motet, store, frames = _context(**{missing: ""})
    calls: List[Any] = []

    with pytest.raises(ValueError, match=f"core.tool_execution requires {missing}"):
        _run(motet, lambda *a, **k: calls.append(a) or _ok())

    assert calls == []
    assert _records(store) == []
    assert [name for name, _ in frames if name == "tool_execution_failed"]


def test_a_user_call_records_started_then_success_under_its_identity() -> None:
    motet, store, _frames = _context()
    with capture_logs() as logs:
        result = _run(motet, _ok)

    assert result["result"] == "12:00 UTC"
    (row,) = _records(store)
    assert row.id == "tool_invocation:conv-1:call_1"
    assert (row.tenant_id, row.project_id, row.principal_id) == ("acme", "default", "acme-user")
    assert row.metadata["status"] == "success"
    assert motet._warnings == []
    assert not [e for e in logs if e["event"] == "tool_invocation_persist_failed"]


def test_a_service_principal_records_its_call_in_the_contexts_project() -> None:
    """A schedule or handler runs as its ``run_as``; in a conversation its call is recorded there."""
    motet, store, _frames = _context(principal_id="evt-watch/bot", project_id="ops", conversation_id="conv-ops")
    _run(motet, _ok)

    (row,) = _records(store)
    assert (row.tenant_id, row.project_id, row.principal_id) == ("acme", "ops", "evt-watch/bot")
    assert row.id == "tool_invocation:conv-ops:call_1"
    assert motet._warnings == []


def test_a_call_outside_a_conversation_runs_and_writes_no_episode() -> None:
    """An event handler's batch has no conversation (``delivery._invoke_command``): nothing replays it.

    The command's Audit row records the call; the result carries no warning.
    """
    motet, store, _frames = _context(principal_id="evt-watch/bot", conversation_id="")
    # The skip is a debug line; another test's logging setup may filter debug,
    # so read it off the module logger rather than a capture.
    with capture_logs() as logs, patch.object(tool_mod.logger, "debug") as debug:
        result = _run(motet, _ok)

    assert result["result"] == "12:00 UTC"
    assert _records(store) == []
    assert motet._warnings == []
    assert not [e for e in logs if e["event"] == "tool_invocation_persist_failed"]
    skipped = [c.kwargs for c in debug.call_args_list if c.args and c.args[0] == "tool_invocation_not_recorded"]
    assert [kw["reason"] for kw in skipped] == ["no_conversation", "no_conversation"]


def test_a_record_that_cannot_be_written_is_reported_and_the_result_stands() -> None:
    motet, _store, _frames = _context(store=_BrokenStore())
    emitted: List[Tuple[str, Dict[str, Any]]] = []
    with capture_logs() as logs, patch(
        "motet.core.seat.tenant_log.emit", side_effect=lambda line, **kw: emitted.append((line, kw))
    ):
        result = _run(motet, _ok)

    assert result["result"] == "12:00 UTC"
    failed = [e for e in logs if e["event"] == "tool_invocation_persist_failed"]
    assert [e["status"] for e in failed] == ["started", "success"]
    assert all(e["log_level"] == "error" for e in failed)
    first = failed[0]
    assert (first["tool_call_id"], first["command_id"], first["tenant_id"], first["principal_id"]) == (
        "call_1", "cmd-1", "acme", "acme-user",
    )
    assert first["error_type"] == "ConnectionError"
    # One warning on the envelope however many writes failed.
    assert motet._warnings == [tool_mod.TOOL_INVOCATION_NOT_SAVED]
    assert len(emitted) == 2
    line, kw = emitted[0]
    assert "core.current_time record not saved (started)" in line
    assert kw == {"source": "runtime", "stream": "stderr", "command_id": "cmd-1"}


def test_a_failed_tool_with_an_unwritable_record_still_raises_its_own_error() -> None:
    motet, _store, _frames = _context(store=_BrokenStore())

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("tool broke")

    with capture_logs() as logs, patch("motet.core.seat.tenant_log.emit"):
        with pytest.raises(RuntimeError, match="tool broke"):
            _run(motet, boom)

    statuses = [e["status"] for e in logs if e["event"] == "tool_invocation_persist_failed"]
    assert statuses == ["started", "error"]


def test_a_missing_memory_manager_is_a_failed_record_not_a_skip() -> None:
    motet = SimpleNamespace(memory=None, conversation_id="conv-1", task_id="t", command_id="c",
                            tenant_id="acme", project_id="default", principal_id="u", _warnings=[])
    motet.add_warning = motet._warnings.append
    invocation = SimpleNamespace(tool_name="core.current_time", tool_call_id="call_1", status="started",
                                 conversation_id="conv-1")

    with capture_logs() as logs, patch("motet.core.seat.tenant_log.emit"):
        tool_mod._record_tool_invocation(stack=SimpleNamespace(), motet=motet, invocation=invocation)

    (event,) = [e for e in logs if e["event"] == "tool_invocation_persist_failed"]
    assert event["error"] == "Memory manager not available"
    assert motet._warnings == [tool_mod.TOOL_INVOCATION_NOT_SAVED]
