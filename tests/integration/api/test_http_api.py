"""
Motet - HTTP Health and Removed-Route Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-04

Description:
    In-process checks for /health, /health/vector, /metrics, /api/v1/tools,
    and removed memory summarize routes. Chat dispatch lives in the Lane C
    suite (test_distributed_system_full / test_chat_api) so this file does
    not hang Lane B on agent_turn teardown.

Dependencies:
    - motet.interfaces.http: create_app
    - httpx: ASGI transport

Usage:
    pytest tests/integration/api/test_http_api.py -v
"""

from __future__ import annotations

import os

import httpx
import pytest

from motet.interfaces.http import create_app


async def _get_json(client, method: str, url: str, **kwargs):
    r = await client.request(method, url, **kwargs)
    return r.status_code, r.json()


@pytest.mark.integration
async def test_health_metrics_and_tools():
    """Health, metrics, and local tool schemas respond without a worker wait."""
    os.environ["MOTET_RATE_LIMIT_PER_MINUTE"] = "0"
    os.environ["MOTET_MODEL_PROVIDER"] = "mock"
    os.environ["MOTET_ENABLE_VECTOR_MEMORY"] = "false"
    os.environ.setdefault("MOTET_API_KEY", "test-key")
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    headers = {"X-API-Key": os.environ.get("MOTET_API_KEY", "test-key")}
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=15) as client:
        status, data = await _get_json(client, "GET", "/health")
        assert status == 200
        assert data.get("status") == "ok"
        assert isinstance(data.get("components"), dict)

        status, vdata = await _get_json(client, "GET", "/health/vector")
        assert status == 200
        assert "enabled" in vdata and "healthy" in vdata

        r = await client.get("/metrics")
        assert r.status_code == 200 and "motet_requests_total" in r.text

        status, tools_data = await _get_json(client, "GET", "/api/v1/tools", headers=headers)
        assert status in [200, 401]
        if status == 200:
            assert isinstance(tools_data, dict)
            math_key = next(
                (
                    k
                    for k in tools_data
                    if k == "math_eval" or (isinstance(k, str) and k.endswith("math_eval"))
                ),
                None,
            )
            assert math_key is not None, f"math_eval not found in tools keys: {list(tools_data.keys())[:10]}"
            assert isinstance(tools_data[math_key], dict)
            assert "schema" in tools_data[math_key]


@pytest.mark.integration
async def test_summarize_endpoints_removed():
    """Removed summarize routes stay 404."""
    os.environ.setdefault("MOTET_API_KEY", "test-key")
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    headers = {"X-API-Key": os.environ.get("MOTET_API_KEY", "test-key")}
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=10) as client:
        r = await client.post("/api/v1/memories/summarize", headers=headers)
        assert r.status_code == 404
        r = await client.get("/api/v1/memories/summaries", headers=headers)
        assert r.status_code == 404
