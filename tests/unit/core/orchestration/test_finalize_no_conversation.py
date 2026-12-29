"""
Motet - A turn sent without a conversation stores nothing (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``core.finalize_turn`` for a chat request with no ``conversation_id``
    writes no transcript row, queues no memory work and reports no failure:
    there is no conversation to keep the exchange in.

Dependencies:
    - motet.core.orchestration.turn.phases: finalize_turn

Usage:
    pytest tests/unit/core/orchestration/test_finalize_no_conversation.py -q
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from motet.core.commands.command_data_classes import FinalizeTurnData
from motet.core.orchestration.turn import phases
from motet.core.types import Message


@pytest.mark.parametrize("conversation_id", [None, ""])
def test_a_turn_without_a_conversation_stores_nothing_and_reports_no_failure(monkeypatch, conversation_id) -> None:
    motet = MagicMock(conversation_id=conversation_id, task_id="t-1")
    monkeypatch.setattr(phases, "get_motet_context", lambda: motet)
    monkeypatch.setattr("motet.core.conversations.ownership.authorize_motet_conversation_access", lambda *a, **k: None)
    log = MagicMock()
    monkeypatch.setattr(phases, "logger", log)
    finalize = getattr(phases.finalize_turn, "__wrapped__", phases.finalize_turn)
    out = finalize(FinalizeTurnData(messages=[Message(role="user", content="hi")], assistant_response="hello",
                                    store_conversation=True, update_memory=True))
    assert out["conversation_stored"] is False and "conversation_error" not in out
    motet.memory.store_row.assert_not_called()
    motet.dispatch.assert_not_called()
    motet.add_warning.assert_not_called()
    log.error.assert_not_called()
