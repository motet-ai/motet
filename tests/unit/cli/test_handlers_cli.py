"""
Motet - Handlers CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet handlers`` calls ``/api/v1/handlers`` with the
    tenant when one is named: ``list`` prints one line per handler (with
    why its batches waited), the tenant's counters and the removed
    handlers still kept, ``pause`` / ``resume`` PATCH ``paused``,
    ``replay`` POSTs the batch ids (none: every dead batch).

Dependencies:
    - motet_sdk.cli.handlers: the group
    - click.testing: CliRunner

Usage:
    pytest tests/unit/cli/test_handlers_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.handlers import handlers_group

ROW = {"id": "shop:review", "paused": False, "kinds": ["core.tool_execution_completed"], "run_as": "shop/reviewer",
       "delivered": 7, "failed_tries": 1, "dead_letter": 0, "queued": 2, "retrying": 0, "in_flight": 1}


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        if url.endswith("/replay"):
            return _Resp({"handler_id": "shop:review", "replayed": 2})
        if method == "PATCH":
            return _Resp({**ROW, "paused": kwargs["json"]["paused"]})
        return _Resp({"tenant_id": "acme", "handlers": [ROW], "stream_backlog": 3, "dropped_depth": 1})

    monkeypatch.setattr("motet_sdk.cli.handlers.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.handlers.get_api_headers", lambda: {})
    return seen


def test_list_pause_resume_replay(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(handlers_group, ["list", "--tenant-id", "acme", "--api-url", "http://x"])
    assert out.exit_code == 0 and "shop:review" in out.output and "delivered=7" in out.output
    assert "stream backlog 3" in out.output and calls[0]["params"] == {"tenant_id": "acme"}

    assert "paused" in runner.invoke(handlers_group, ["pause", "shop:review", "--api-url", "http://x"]).output
    assert calls[1]["method"] == "PATCH" and calls[1]["url"] == "http://x/api/v1/handlers/shop:review"
    assert calls[1]["json"] == {"paused": True} and calls[1]["params"] is None
    runner.invoke(handlers_group, ["resume", "shop:review", "--api-url", "http://x"])
    assert calls[2]["json"] == {"paused": False}

    out = runner.invoke(handlers_group, ["replay", "shop:review", "--batch", "b1", "--batch", "b2", "--api-url", "http://x"])
    assert "2 batch(es)" in out.output and calls[3]["json"] == {"batch_ids": ["b1", "b2"]}
    runner.invoke(handlers_group, ["replay", "shop:review", "--api-url", "http://x"])
    assert calls[4]["json"] == {"batch_ids": None}


def test_list_shows_why_batches_waited_and_the_removed_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    held = {**ROW, "held_waking": 1, "held_invoke_rate": 4, "last_held_reason": "waking", "last_held_at": 1791700000.0}
    removed = {"id": "shop:old", "bundle_id": "shop", "handler": "old", "removed_at": 1791700000.0,
               "kept_until": 1794292000.0, "delivered": 12, "dead_letter": 2, "dropped_removed": 3}
    monkeypatch.setattr("motet_sdk.cli.handlers.api_request", lambda *a, **kw: _Resp(
        {"tenant_id": "acme", "handlers": [held], "stream_backlog": 0, "dropped_depth": 0, "held_publish_rate": 5,
         "removed": [removed]}))
    monkeypatch.setattr("motet_sdk.cli.handlers.get_api_headers", lambda: {})
    out = CliRunner().invoke(handlers_group, ["list", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert "held_waking=1 held_invoke_rate=4 last_held=waking@2026-10-11T06:26:40Z" in out.output
    assert "held by a publish rate 5" in out.output
    assert "Removed, counters and dead letter kept (1):" in out.output
    assert "shop:old" in out.output and "dead=2" in out.output and "dropped_removed=3" in out.output
