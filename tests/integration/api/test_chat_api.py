"""
Motet - Chat API Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Lane B covers auth and validation for POST /api/v1/chat (no worker dispatch).
    Lane C covers completion, streaming, and conversation_id against Taskiq
    workers via native_chat_client. Do not wrap those in asyncio.run — that
    blocks suite teardown on shutdown_default_executor after agent_turn.

Dependencies:
    - tests.integration.conftest: native_chat_client, ready_workers, SSE helpers
    - motet.interfaces.http: create_app for auth/validation clients
    - httpx: ASGI transport

Usage:
    # Lane B (default test-runner):
    pytest tests/integration/api/test_chat_api.py -m "not distributed"
    # Lane C:
    docker compose -f tests/docker-compose.test.yml --profile workers up -d worker-1
    pytest tests/integration/api/test_chat_api.py -m distributed

Notes:
    - mock-small echoes the user prompt; assert echo, not topic terms
    - Auth/validation tests must not POST a dispatchable chat body
"""

from __future__ import annotations

import os
from contextlib import contextmanager

import httpx
import pytest

from motet.core.distributed.redis_manager import get_sync_redis_client
from motet.core.security.service_accounts import ServiceAccountManager
from motet.interfaces.http import create_app
from tests.integration.conftest import sse_assembled_text, sse_event_names
from tests.fixtures.catalog_projects import create_catalogued_service_account


@contextmanager
def with_env(vars: dict[str, str]):
    """Set process environment for the duration of the block."""
    old = {}
    try:
        for k, v in vars.items():
            old[k] = os.environ.get(k)
            os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture
def test_service_account_token():
    """Create a test service account token for API authentication."""
    redis_client = get_sync_redis_client("test_chat_api")
    sa_manager = ServiceAccountManager(redis_client)

    token = create_catalogued_service_account(sa_manager,
        name="test-chat-api",
        tenant_id="test-tenant",
        project_id="production",
        roles=["tenant-admin", "user"],
        created_by="test@example.com",
        expires_days=1,
    )

    yield token

    sa_manager.revoke_service_account(token)


@pytest.fixture
def test_headers(test_service_account_token):
    """Provide test headers with authentication."""
    return {
        "X-API-Key": "test-key",
        "Authorization": f"Bearer {test_service_account_token}",
        "Content-Type": "application/json",
    }


@pytest.mark.integration
@pytest.mark.distributed
@pytest.mark.requires_redis
async def test_chat_completion(native_chat_client, ready_workers, isolated_async_redis):
    """Non-streaming chat returns mock echo from a worker."""
    prompt = "Hello, what is AI?"
    response = await native_chat_client.post(
        "/api/v1/chat",
        json={"messages": [{"role": "user", "content": prompt}], "stream": False},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert isinstance(data.get("content"), str)
    content = data["content"].lower()
    assert prompt.lower() in content or "you said:" in content


@pytest.mark.integration
@pytest.mark.distributed
@pytest.mark.requires_redis
async def test_chat_completion_streaming(native_chat_client, ready_workers, isolated_async_redis):
    """Streaming chat is SSE and carries the mock echo."""
    prompt = "Hello"
    response = await native_chat_client.post(
        "/api/v1/chat",
        json={"messages": [{"role": "user", "content": prompt}], "stream": True},
    )
    assert response.status_code == 200, response.text
    assert "text/event-stream" in response.headers.get("content-type", "")
    events = sse_event_names(response.text)
    assert "error" not in events, response.text
    assert "token" in events or "end" in events, response.text
    text = sse_assembled_text(response.text)
    assert prompt in text or "You said:" in text, text


@pytest.mark.integration
@pytest.mark.distributed
@pytest.mark.requires_redis
async def test_chat_completion_with_conversation_id(
    native_chat_client, ready_workers, isolated_async_redis
):
    """Chat with conversation_id completes on a worker."""
    prompt = "What is machine learning?"
    response = await native_chat_client.post(
        "/api/v1/chat",
        json={
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "conversation_id": "test-conv-123",
        },
    )
    assert response.status_code == 200, response.text
    content = (response.json().get("content") or "").lower()
    assert content
    assert prompt.lower() in content or "you said:" in content


@pytest.mark.integration
async def test_chat_completion_requires_auth():
    """Chat without credentials is rejected before a worker is involved."""
    with with_env({
        "MOTET_API_KEY": "test-key",
        "MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS": "false",
    }):
        app = create_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=10) as client:
            response = await client.post(
                "/api/v1/chat",
                json={"messages": [{"role": "user", "content": "Hello"}]},
            )
            assert response.status_code == 401, (
                f"Expected 401 without credentials, got {response.status_code}: {response.text}"
            )


@pytest.mark.integration
async def test_chat_completion_empty_messages(test_headers):
    """Missing messages fail validation before a worker is involved."""
    with with_env({
        "MOTET_API_KEY": "test-key",
        "MOTET_REDIS_URL": os.getenv("MOTET_REDIS_URL", "redis://localhost:6379/0"),
        "MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS": "false",
    }):
        app = create_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=10) as client:
            response = await client.post(
                "/api/v1/chat",
                json={},
                headers=test_headers,
            )
            assert response.status_code == 422, (
                f"Expected 422 for missing messages, got {response.status_code}: {response.text}"
            )
