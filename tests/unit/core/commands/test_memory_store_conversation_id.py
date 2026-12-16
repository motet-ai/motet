"""
Motet - Memory Store Conversation Override Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    Unit tests for the trusted conversation_id override on memory_store.
    Metadata conversation_id is ignored; MemoryStoreData.conversation_id is
    honored only for the current conversation or a recorded child of it.
    ``motet.memory.store_row`` (the runtime's conversation-row writer) copies
    a conversation id from metadata or its keyword onto MemoryStoreData.

Dependencies:
    - pytest
    - unittest.mock
    - motet.core.commands.builtin.memory
    - motet.core.commands.command_data_classes.MemoryStoreData

Usage:
    pytest tests/unit/core/commands/test_memory_store_conversation_id.py -q

Notes:
    Lineage is patched so these tests do not need Redis.
"""

from __future__ import annotations

from unittest.mock import Mock, patch

from motet.core.commands.command_data_classes import MemoryStoreData


def _execute_store(mock_motet: Mock, data: MemoryStoreData) -> None:
    from motet.core.commands.builtin.memory import memory_store

    mock_motet.memory.store_memory.return_value = {"id": "m1", "stored_in": ["memory"]}
    with patch("motet.core.commands.builtin.memory.get_motet_context", return_value=mock_motet):
        cmd = memory_store(
            data=data,
            task_id="t",  # type: ignore[call-arg]
            conversation_id="parent-conv",  # type: ignore[call-arg]
            tenant_id="tenant-1",  # type: ignore[call-arg]
        )
        cmd._do_execute({})


def test_helper_copies_metadata_conversation_id_onto_store_data() -> None:
    from motet.core.commands.decorator import MotetContext

    mock_mgr = Mock()
    motet = MotetContext(task_id="task-1", worker_context={"memory_manager": mock_mgr})
    motet.do = Mock(return_value={"memory_id": "m1", "stored": True})
    motet._continuation_state = lambda: object()  # a resumable body: store_row is a journaled command

    motet.memory.store_row(
        "child turn",
        "conversation_transcript",
        metadata={"conversation_id": "iso-child", "agent_id": "core.subagent"},
    )

    data_arg = motet.do.call_args[1].get("data") or motet.do.call_args[0][1]
    assert isinstance(data_arg, MemoryStoreData)
    assert data_arg.conversation_id == "iso-child"


def test_helper_copies_kwargs_conversation_id_onto_store_data() -> None:
    from motet.core.commands.decorator import MotetContext

    mock_mgr = Mock()
    motet = MotetContext(task_id="task-1", worker_context={"memory_manager": mock_mgr})
    motet.do = Mock(return_value={"memory_id": "m1", "stored": True})
    motet._continuation_state = lambda: object()  # a resumable body: store_row is a journaled command

    motet.memory.store_row(
        "note",
        "note",
        conversation_id="iso-child",
    )

    data_arg = motet.do.call_args[1].get("data") or motet.do.call_args[0][1]
    assert data_arg.conversation_id == "iso-child"


def test_memory_store_reapplies_trusted_child_conversation_id() -> None:
    mock_motet = Mock()
    mock_motet.conversation_id = "parent-conv"
    mock_motet.tenant_id = "tenant-1"

    with patch(
        "motet.core.conversations.lineage.parent_conversation_id_of",
        return_value="parent-conv",
    ):
        _execute_store(
            mock_motet,
            MemoryStoreData(
                content="child turn",
                type="conversation_transcript",
                metadata={"conversation_id": "ignored-via-metadata"},
                conversation_id="iso-child",
            ),
        )

    metadata = mock_motet.memory.store_memory.call_args.kwargs.get("metadata") or {}
    assert metadata.get("conversation_id") == "iso-child"


def test_memory_store_strips_metadata_conversation_id_without_field() -> None:
    mock_motet = Mock()
    mock_motet.conversation_id = "parent-conv"
    mock_motet.tenant_id = "tenant-1"

    _execute_store(
        mock_motet,
        MemoryStoreData(
            content="note",
            metadata={"conversation_id": "iso-child", "source": "api"},
        ),
    )

    metadata = mock_motet.memory.store_memory.call_args.kwargs.get("metadata") or {}
    assert "conversation_id" not in metadata
    assert metadata.get("source") == "api"


def test_memory_store_rejects_unrelated_conversation_id() -> None:
    mock_motet = Mock()
    mock_motet.conversation_id = "parent-conv"
    mock_motet.tenant_id = "tenant-1"

    with patch(
        "motet.core.conversations.lineage.parent_conversation_id_of",
        return_value="other-parent",
    ):
        _execute_store(
            mock_motet,
            MemoryStoreData(content="note", conversation_id="unrelated"),
        )

    metadata = mock_motet.memory.store_memory.call_args.kwargs.get("metadata") or {}
    assert "conversation_id" not in metadata
