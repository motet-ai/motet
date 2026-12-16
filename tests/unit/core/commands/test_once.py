"""
Motet - Once Cache Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-01

Description:
    Unit coverage for the shared allocate-once string cache used by
    workflow run ids, isolate mint, and spawn child conversations.

Usage:
    pytest tests/unit/core/commands/test_once.py -q
"""

from __future__ import annotations

from typing import Any, Dict
from unittest.mock import Mock

from motet.core.commands.once import (
    decode_once_text,
    get_or_set_once_text,
    load_once_json,
    load_once_text,
    store_once_json,
    store_once_text,
)
from motet.core.commands.suspend_policy import (
    journal_active,
    suspend_waits_if,
)
from motet.core.utils.env import env_flag


class _MemRedis:
    def __init__(self) -> None:
        self._store: Dict[str, bytes] = {}

    def get(self, key: str):
        return self._store.get(key)

    def set(self, key: str, value: Any, ex: Any = None):
        raw = value if isinstance(value, (bytes, bytearray)) else str(value).encode()
        self._store[key] = raw
        return True


def test_decode_once_text_accepts_bytes_and_str() -> None:
    assert decode_once_text(b"abc") == "abc"
    assert decode_once_text(" abc ") == "abc"
    assert decode_once_text(None) is None
    assert decode_once_text(Mock()) is None


def test_get_or_set_once_text_is_stable() -> None:
    redis = _MemRedis()
    calls = {"n": 0}

    def factory() -> str:
        calls["n"] += 1
        return "value-1"

    first = get_or_set_once_text(
        redis, "cmd:wf_run:cmd-1", factory, None, error_label="test"
    )
    again = get_or_set_once_text(
        redis, "cmd:wf_run:cmd-1", factory, None, error_label="test"
    )
    other = get_or_set_once_text(
        redis, "cmd:wf_run:cmd-2", lambda: "value-2", None, error_label="test"
    )
    assert first == "value-1"
    assert again == first
    assert other == "value-2"
    assert calls["n"] == 1


def test_load_store_json_round_trip() -> None:
    redis = _MemRedis()
    store_once_json(
        redis, "cmd:wf_isolate:step", {"id": "iso-1"}, "tenant-a",
        error_label="test",
    )
    assert load_once_json(
        redis, "cmd:wf_isolate:step", "tenant-a", error_label="test"
    ) == {"id": "iso-1"}
    assert load_once_json(
        redis, "cmd:wf_isolate:step", None, error_label="test"
    ) is None
    store_once_text(
        redis, "cmd:wf_isolate:bad", "not-json", "tenant-a", error_label="test"
    )
    assert load_once_json(
        redis, "cmd:wf_isolate:bad", "tenant-a", error_label="test"
    ) is None


def test_load_store_round_trip() -> None:
    redis = _MemRedis()
    store_once_text(
        redis, "cmd:wf_isolate:step", '{"id": "iso-1"}', "tenant-a",
        error_label="test",
    )
    assert load_once_text(
        redis, "cmd:wf_isolate:step", "tenant-a", error_label="test"
    ) == '{"id": "iso-1"}'
    assert load_once_text(
        redis, "cmd:wf_isolate:step", None, error_label="test"
    ) is None


def test_shared_suspend_policy(monkeypatch) -> None:
    monkeypatch.delenv("MOTET_TURN_SUSPEND_WAITS", raising=False)
    assert env_flag("MOTET_TURN_SUSPEND_WAITS") is False
    monkeypatch.setenv("MOTET_TURN_SUSPEND_WAITS", "1")
    assert env_flag("MOTET_TURN_SUSPEND_WAITS") is True

    class _Ctx:
        pass

    ctx = _Ctx()
    assert journal_active(ctx) is False
    assert suspend_waits_if(ctx, "MOTET_TURN_SUSPEND_WAITS") is False
    ctx._continuation_journal = object()
    assert suspend_waits_if(ctx, "MOTET_TURN_SUSPEND_WAITS") is True
    monkeypatch.setenv("MOTET_TURN_SUSPEND_WAITS", "off")
    assert suspend_waits_if(ctx, "MOTET_TURN_SUSPEND_WAITS") is False
