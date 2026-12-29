"""
Motet - Open request count tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    What a deploy waits for before it stops an API it has replaced: the
    count of requests a stop would lose. Ordinary requests and streams with
    no way to resume count until they end, whatever ends them; a resumable
    stream counts until its response starts.

Dependencies:
    - pytest
    - motet.interfaces.api.shared.open_requests

Usage:
    pytest tests/unit/interfaces/test_open_requests.py -q

Notes:
    - The middleware is driven as a plain ASGI app, one asyncio.run per test.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from motet.interfaces.api.shared.open_requests import OpenRequests, open_request_count, work_to_finish
from motet.interfaces.internal_http import create_internal_app


def _counts(path: str, content_type: bytes, fails: bool = False) -> List[int]:
    """The count seen before the response, after its headers, and after the request."""
    seen: List[int] = []

    async def app(scope: Dict[str, Any], receive: Any, send: Any) -> None:
        seen.append(open_request_count())
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", content_type)]})
        seen.append(open_request_count())
        if fails:
            raise RuntimeError("the client left")
        await send({"type": "http.response.body", "body": b"x"})

    async def nothing(*_args: Any) -> Dict[str, Any]:
        return {"type": "http.disconnect"}

    try:
        asyncio.run(OpenRequests(app)({"type": "http", "path": path}, nothing, nothing))
    except RuntimeError:
        assert fails
    return [*seen, open_request_count()]


@pytest.mark.parametrize("fails", [False, True])
def test_a_request_counts_until_it_ends(fails: bool) -> None:
    assert _counts("/api/v1/chat", b"application/json", fails) == [1, 1, 0]


@pytest.mark.parametrize(
    "path,resumable",
    [("/api/v1/chat", True), ("/api/v1/events", True), ("/api/v1/tasks/t1/events", True),
     ("/v1/chat/completions", False), ("/my-models/chat/completions", False),
     ("/api/v1/deploy/validate/stream", False)],
)
def test_a_stream_counts_after_it_starts_only_when_nobody_could_resume_it(path: str, resumable: bool) -> None:
    assert _counts(path, b"text/event-stream; charset=utf-8") == [1, 0 if resumable else 1, 0]


def test_work_that_outlives_its_request_counts() -> None:
    with work_to_finish() as done:
        assert open_request_count() == 1
        done()
        done()
        assert open_request_count() == 0
    assert open_request_count() == 0


def test_a_websocket_is_not_counted() -> None:
    seen: List[int] = []

    async def app(scope: Dict[str, Any], receive: Any, send: Any) -> None:
        seen.append(open_request_count())

    asyncio.run(OpenRequests(app)({"type": "websocket", "path": "/api/v1/chat/ws"}, None, None))  # type: ignore[arg-type]
    assert seen == [0]


def test_the_public_app_counts_outside_everything_and_only_the_internal_one_tells() -> None:
    from fastapi.testclient import TestClient

    from motet.interfaces.http import app as public

    assert public.user_middleware[0].cls is OpenRequests
    assert not any(getattr(route, "path", "") == "/open-requests" for route in public.routes)
    with work_to_finish():
        assert TestClient(create_internal_app()).get("/open-requests").json() == {"open": 1}
