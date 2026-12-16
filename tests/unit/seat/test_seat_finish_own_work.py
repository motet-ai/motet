"""
Motet - A hibernating worker seat finishes its own work before it stops listening

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-15

Description:
    After the host asks for a hibernate the seat keeps listening while a
    command runs in it, so the children its commands send still run here.
    It stops listening once the count has stayed at zero for the quiet
    window, at once when nothing runs, and at the drain budget at the
    latest; the receiver's own drain gets what is left of the budget. A
    wait that fails still stops listening.

Dependencies:
    - motet.core.seat.worker: ``_finish_own_work_then_stop``
    - motet.core.workers.own_work: the command count, set directly

Usage:
    pytest tests/unit/seat/test_seat_finish_own_work.py -q
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.seat import worker
from motet.core.workers import own_work

pytestmark = pytest.mark.unit


def _run(budget_s: float, during: Any = None) -> SimpleNamespace:
    """Arm the finishing wait, signal the hibernate, run ``during`` beside it; what happened."""
    receiver = SimpleNamespace(wait_tasks_timeout=99.0)
    out = SimpleNamespace(receiver=receiver, stopped_after=None)

    async def _main() -> None:
        seen, stop = asyncio.Event(), asyncio.Event()
        task = asyncio.ensure_future(worker._finish_own_work_then_stop(seen, stop, [receiver], budget_s))
        loop = asyncio.get_running_loop()
        started = loop.time()
        seen.set()
        if during is not None:
            await during()
        await asyncio.wait_for(stop.wait(), timeout=budget_s + 2)
        out.stopped_after = loop.time() - started
        await task

    asyncio.run(_main())
    return out


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "_OWN_WORK_POLL_S", 0.01)
    monkeypatch.setattr(worker, "_OWN_WORK_QUIET_S", 0.05)
    monkeypatch.setitem(own_work._state, "running", 0)


def test_a_seat_with_nothing_running_stops_listening_at_once() -> None:
    out = _run(5.0)
    assert out.stopped_after < 0.05
    assert out.receiver.wait_tasks_timeout > 4.9


def test_the_seat_listens_until_its_commands_and_their_children_finish(capsys) -> None:
    parent = own_work.counting()  # the parent turn
    parent.__enter__()

    async def _work() -> None:
        await asyncio.sleep(0.05)
        with own_work.counting():  # its child, read from the seat's own stream
            await asyncio.sleep(0.05)
        parent.__exit__(None, None, None)

    out = _run(5.0, _work)
    assert 0.1 <= out.stopped_after < 1.0
    lines: List[str] = capsys.readouterr().out.splitlines()
    assert any("FINISHING_OWN_WORK running=1" in line for line in lines)
    assert any("FINISHED_OWN_WORK" in line and "running=0" in line for line in lines)


def test_a_command_that_does_not_finish_is_left_to_the_receiver_at_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(own_work._state, "running", 1)
    out = _run(0.2)
    assert 0.2 <= out.stopped_after < 1.0
    assert out.receiver.wait_tasks_timeout == 0.0


def test_a_finishing_wait_that_fails_still_stops_listening(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """Otherwise the seat keeps listening and the host kills it at its quiesce timeout instead of a snapshot."""
    def _broken() -> int:
        raise RuntimeError("count unreadable")

    monkeypatch.setattr(own_work, "running_commands", _broken)
    out = _run(5.0)
    assert out.stopped_after < 0.5
    assert "FINISHING_OWN_WORK_FAILED RuntimeError: count unreadable" in capsys.readouterr().out

