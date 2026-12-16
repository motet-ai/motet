"""
Motet - ModelStream Cancellation Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    Verifies that `model_stream` stops reading the provider stream when its
    task is cancelled (the stop button or a client disconnect), closes the
    adapter's generator so the provider connection ends, and returns
    finish_reason "cancelled" with what was streamed so far. Also covers the
    throttled cancel probe the stream loop uses.

Dependencies:
    - pytest
    - unittest.mock
    - motet.core.commands.builtin.model: model_stream and _stream_cancel_probe

Usage:
    pytest tests/unit/core/orchestration/test_model_stream_cancel.py -q

Notes:
    - No network, Redis or worker: adapter selection, the adapter, the Redis
      client and the cancel probe are stubbed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import patch

import pytest

import motet.core.commands.builtin.model as model_mod


@dataclass
class _DummyRedisClient:
    def close(self) -> None:
        return None


@dataclass
class _FakeMotet:
    agent: Any = None
    vault: Any = None
    stream_key: str = "task:test:response"
    task_id: str = "task-test"
    command_id: str = "cmd-test"
    tenant_id: str = "tenant-test"
    principal_id: str = "principal-test"
    project_id: str = "default"
    cancel_scopes: List[str] = field(default_factory=list)

    def stream_token(self, _token: str, stream_key: Optional[str] = None) -> None:
        return None

    def flush_token_buffer(self, stream_key: Optional[str] = None) -> None:
        return None

    def stream_event(self, _event_type: str, **_kwargs: Any) -> None:
        return None


class _LongAdapter:
    """Yields many text deltas and records whether its generator was closed."""

    def __init__(self) -> None:
        self.closed = False
        self.yielded = 0

    def stream(self, _req: Any) -> Iterator[Any]:
        from motet.core.types import StopEvent, StopReason, TextDeltaEvent

        try:
            for i in range(1000):
                self.yielded += 1
                yield TextDeltaEvent(text=f"w{i} ")
            yield StopEvent(reason=StopReason.NATURAL_STOP)
        finally:
            self.closed = True


def _run_model_stream(adapter: _LongAdapter, probe: Any) -> Dict[str, Any]:
    from motet.core.commands.builtin.model import model_stream
    from motet.core.commands.command_data_classes import ModelStreamData
    from motet.core.models.adapters.routing import AdapterSelection
    from motet.core.types import Message

    fake_motet = _FakeMotet()
    data = ModelStreamData(
        messages=[Message(role="user", content="write a long essay")],
        stream_key=fake_motet.stream_key,
        model_settings={"provider": "anthropic", "model_name": "claude-3-5-sonnet-latest"},
    )
    selection = AdapterSelection(
        provider="anthropic",
        model_name="claude-3-5-sonnet-latest",
        adapter_name="messages",
        source="request_override",
    )
    with patch.object(model_mod, "get_motet_context", return_value=fake_motet), patch(
        "motet.core.distributed.redis_manager.get_sync_redis_client",
        return_value=_DummyRedisClient(),
    ), patch.object(
        model_mod,
        "_select_adapter_and_effective_model_settings",
        return_value=(selection, dict(data.model_settings or {}), None, None),
    ), patch.object(model_mod, "_resolve_provider_key", return_value=None), patch(
        "motet.core.models.adapters.adapter_registry.build", return_value=adapter
    ), patch.object(model_mod, "_stream_cancel_probe", return_value=probe):
        return model_stream.__wrapped__(data)


def test_model_stream_stops_and_closes_provider_stream_on_cancel() -> None:
    adapter = _LongAdapter()
    calls = {"n": 0}

    def probe() -> bool:
        calls["n"] += 1
        return calls["n"] > 5

    out = _run_model_stream(adapter, probe)

    assert out["finish_reason"] == "cancelled"
    assert adapter.closed is True
    assert adapter.yielded < 10
    assert out["tokens_streamed"] == 5
    assert out["usage_estimated"] is True
    assert out["prompt_tokens"] >= 1
    assert out["completion_tokens"] == len(out["final_content"]) // 4
    assert out["total_tokens"] == out["prompt_tokens"] + out["completion_tokens"]


def test_model_stream_runs_to_the_end_without_cancel() -> None:
    adapter = _LongAdapter()

    out = _run_model_stream(adapter, lambda: False)

    assert out["finish_reason"] == "stop"
    assert adapter.yielded == 1000
    assert out["usage_estimated"] is False
    assert adapter.closed is True


@pytest.mark.parametrize(
    ("probe_result", "expected"),
    [("cancelled", True), ("active", False), ("unknown", False)],
)
def test_cancel_probe_stops_only_on_a_confirmed_cancel(
    monkeypatch: pytest.MonkeyPatch, probe_result: str, expected: bool
) -> None:
    seen: Dict[str, Any] = {}

    def _fake_probe(scopes: Any, tenant_id: Any = None) -> str:
        seen["scopes"] = list(scopes)
        seen["tenant_id"] = tenant_id
        return probe_result

    monkeypatch.setattr(
        "motet.core.distributed.task_control.probe_scopes_cancelled", _fake_probe
    )
    motet = _FakeMotet(task_id="task-9", tenant_id="acme", cancel_scopes=["parent-1"])

    check = model_mod._stream_cancel_probe(motet, interval=0.0)

    assert check() is expected
    assert seen["scopes"] == ["parent-1", "task-9"]
    assert seen["tenant_id"] == "acme"


def test_cancel_probe_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def _fake_probe(scopes: Any, tenant_id: Any = None) -> str:
        calls["n"] += 1
        return "cancelled"

    monkeypatch.setattr(
        "motet.core.distributed.task_control.probe_scopes_cancelled", _fake_probe
    )
    check = model_mod._stream_cancel_probe(_FakeMotet(), interval=60.0)

    assert [check() for _ in range(50)] == [False] * 50
    assert calls["n"] == 0


def test_cancelled_usage_estimate_counts_messages_tools_and_streamed_text() -> None:
    from motet.core.types import Message

    class _Tool:
        def model_dump_json(self) -> str:
            return "x" * 400

    usage = model_mod._estimate_cancelled_usage(
        [Message(role="system", content="s" * 800), Message(role="user", content="u" * 400)],
        "o" * 200,
        tools=[_Tool(), _Tool()],
    )

    assert usage == {"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550}


def test_cancelled_usage_estimate_counts_the_media_parts_of_a_multimodal_message() -> None:
    from motet.core.types import MediaPart, Message, TextPart

    multimodal = Message(role="user", content="ignored when parts are present", content_parts=[
        TextPart(text="t" * 400),
        MediaPart(media_type="image", mime_type="image/png", base64_data="AAAA"),
        MediaPart(media_type="file", mime_type="application/pdf", artifact_id="a1"),
    ])
    usage = model_mod._estimate_cancelled_usage([multimodal], "")
    assert usage["prompt_tokens"] == 100 + 2 * model_mod._MEDIA_PART_TOKENS_ESTIMATE
    assert usage == {"prompt_tokens": 2100, "completion_tokens": 0, "total_tokens": 2100}
