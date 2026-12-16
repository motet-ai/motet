"""
Motet - Native Chat Memory Distributed Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    After a native chat turn dispatched to a Taskiq worker, the shared Redis
    memory store holds the turn's episodes (its transcript row), which the
    HTTP process reads back through the conversation GET.

Dependencies:
    - tests.integration.conftest: native_chat_client, ready workers, Redis reset
    - Taskiq workers with MOTET_ENABLE_MEMORY=true and Redis backend

Usage:
    docker compose -f tests/docker-compose.test.yml --profile workers up -d worker-1
    docker compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/memory/test_memory_integration.py -v -m distributed

Notes:
    - Uses a unique conversation_id so the history holds this turn only
    - mock-small echoes ``You said: <prompt>``
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.distributed,
    pytest.mark.requires_redis,
]


@pytest.fixture(autouse=True)
def _async_redis(isolated_async_redis):
    """Chat and the conversation GET both talk to Redis on this test's loop."""


@pytest.fixture(autouse=True)
def _workers(ready_workers):
    """Skip unless a Taskiq worker is ready."""


async def test_a_worker_turn_stores_its_episodes(native_chat_client) -> None:
    """A completed worker chat turn stores its transcript row, which the HTTP process reads back."""
    conversation_id = f"dist-mem-{uuid.uuid4().hex[:12]}"
    prompt = "hello there from distributed memory"
    chat = await native_chat_client.post(
        "/api/v1/chat",
        json={
            "messages": [{"role": "user", "content": prompt}],
            "conversation_id": conversation_id,
            "stream": False,
        },
    )
    assert chat.status_code == 200, chat.text
    body = chat.json()
    assert prompt in (body.get("content") or ""), body

    got = await native_chat_client.get(f"/api/v1/conversations/{conversation_id}")
    assert got.status_code == 200, got.text
    history = got.json().get("history") or []
    assert [item["role"] for item in history] == ["user", "assistant"], history
    assert history[0]["content"] == prompt
    assert prompt in history[1]["content"] or "You said:" in history[1]["content"], history
