"""
Motet - The hold a workspace's proxy took, kept for a kept-awake workspace's renewal

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    The worker renews nothing: it keeps the hold the seat took with the
    workspace (``workspace_refresh``), and the platform renews it while the
    workspace is kept awake. These tests hold the worker's part to its
    rules:

    - a hold with a sign-in's expiry that the seat answered as the hold in
      force is kept with its origin and earliest expiry
      (``keep_awake.note_hold``);
    - a hold the seat took with nothing to renew is kept as none, which
      clears what was kept; one the seat did not take, a refresh's own
      exchange and a request with no hold change nothing;
    - the link exchange hands a kept workspace's hold to ``delivered``;
    - nothing of the worker's renewal is left: no thread, no pass, no kept
      user grant.

Dependencies:
    - motet.core.execution.workspace_refresh
    - motet.core.execution.workspace_seat_client: the link exchange it hooks

Usage:
    pytest tests/unit/core/execution/test_workspace_refresh.py -q

Notes:
    - ``keep_awake.note_hold`` is replaced by a list.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.execution import workspace_refresh as refresh
from motet.core.execution import workspace_seat_client as client

EXPIRES = "2026-11-20T18:00:00"
LINK = {"host": "10.0.0.9", "port": 7000, "secret": "s3", "seat_id": "ws-1", "tenant_id": "acme",
        "workspace_key": "acme:conversation:c1"}


def _held(hold: str = "h1", expires_at: Any = EXPIRES, value: str = "ya29.value") -> SimpleNamespace:
    row = {"name": "google_workspace", "value": value, "expires_at": expires_at}
    return SimpleNamespace(intercepts={"authority": "PEM", "credentials": [row], "hold": hold},
                           origin=SimpleNamespace(name="origin"))


@pytest.fixture
def noted(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    refresh._reset()
    rows: List[Any] = []
    monkeypatch.setattr("motet.core.distributed.seats.keep_awake.note_hold",
                        lambda tenant, seat, hold, origin, *, expires_at=None: rows.append(
                            (tenant, seat, hold, origin, expires_at)))
    yield rows
    refresh._reset()


def _deliver(hold: str = "h1", *, answered: str = "", result: str = "result", refresh_mark: bool = False) -> None:
    intercepts = {"hold": hold, "credentials": []}
    if refresh_mark:
        intercepts["refresh"] = True
    refresh.delivered(LINK, {"type": "exec", "intercepts": intercepts},
                      {"type": result, "hold": answered or hold, "running": ["web"]})


def test_a_signed_in_hold_the_seat_took_is_kept_with_its_origin_and_expiry(noted) -> None:
    held = _held()
    refresh.expect(held)
    _deliver()
    assert noted == [("acme", "ws-1", "h1", held.origin, refresh._epoch(EXPIRES))]


def test_a_hold_with_nothing_to_renew_clears_what_was_kept(noted) -> None:
    refresh.expect(_held(expires_at=None))  # a token does not expire: nothing to renew
    _deliver()
    assert noted == [("acme", "ws-1", "h1", None, None)]


@pytest.mark.parametrize("why", ["not_answered_as_held", "error", "refresh", "no_hold"])
def test_a_hold_the_seat_did_not_take_or_a_refresh_changes_nothing(noted, why: str) -> None:
    refresh.expect(_held())
    if why == "not_answered_as_held":
        _deliver(answered="older-seat")
    elif why == "error":
        _deliver(result="error")
    elif why == "refresh":
        _deliver(refresh_mark=True)
    else:
        refresh.delivered(LINK, {"type": "read"}, {"type": "result", "running": []})
    assert noted == []


def test_the_link_exchange_hands_a_kept_workspaces_hold_to_delivered(monkeypatch) -> None:
    seen: List[Any] = []
    answers = [{"type": "result", "hold": "h1", "running": []}, {"type": "result", "running": []}]
    monkeypatch.setattr(refresh, "delivered", lambda link, header, answer: seen.append((header, answer)))
    monkeypatch.setattr(client, "get_workspace_seat_broker", lambda: SimpleNamespace(resolve=lambda **kw: LINK))
    monkeypatch.setattr(client, "note_usage", lambda *a, **kw: None)
    monkeypatch.setattr(client, "_exchange", lambda link, header, files, *, timeout_s, on_output=None, until=None:
                        (answers.pop(0), []))
    client._linked_exchange({}, {"type": "exec", "intercepts": {"hold": "h1"}}, (), timeout_s=5)
    client._linked_exchange({}, {"type": "read"}, (), timeout_s=5)
    assert [header["type"] for header, _answer in seen] == ["exec"]


def test_an_expiry_reads_as_utc_when_it_names_no_zone() -> None:
    assert refresh._epoch("2026-11-20T18:00:00") == refresh._epoch("2026-11-20T18:00:00+00:00")
    assert refresh._epoch("") is None and refresh._epoch("soon") is None
    rows = [{"value": "a", "expires_at": "2026-11-20T19:00:00"}, {"value": "b", "expires_at": "2026-11-20T18:00:00"},
            {"value": "", "expires_at": "2026-11-20T17:00:00"}, {"value": "c", "expires_at": None}]
    assert refresh.earliest_expiry(rows) == refresh._epoch("2026-11-20T18:00:00")


def test_nothing_of_the_workers_renewal_is_left() -> None:
    for gone in ("run_due", "following", "_refresh", "_keep_grant", "_loop", "_ensure_thread", "_tracked",
                 "_Tracked", "_thread", "TICK_S", "REFRESH_FOR_S", "GRANT_TRADE_AHEAD_S", "REQUEST_TIMEOUT_S"):
        assert not hasattr(refresh, gone), gone
    source = inspect.getsource(refresh)
    for name in ("WorkerThread", "get_current_user_grant", "set_current_user_grant", "refreshed_grant",
                 "refresh_entries", "_exchange", "user_grant"):
        assert name not in source, name
    refresh.expect(_held())
    assert all(len(entry) == 3 for entry in refresh._pending.values())  # (built at, origin, expiry): no grant
    refresh._reset()
