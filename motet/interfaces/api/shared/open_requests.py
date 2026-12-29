"""
Motet - API: how many requests a stop would lose

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    Counts what this API process is in the middle of and nobody could pick
    up again: ordinary requests, streams with no way to resume (the
    OpenAI-compatible API's, a bundle validation's) and jobs the process
    itself finishes. A hosted deploy starts the new API beside the old one,
    sends new requests to it, and asks the old one for this number until it
    is 0 before stopping it.

    A resumable stream is not counted once its response has started. A
    client reattaches to a turn's or a task's stream
    (``GET /api/v1/tasks/{task_id}/events``) and to the page event stream,
    which never ends by itself.

Dependencies:
    - asyncio: the server's one event loop, on which every count changes

Usage:
    from motet.interfaces.api.shared.open_requests import OpenRequests, open_request_count, work_to_finish

    app.add_middleware(OpenRequests)        # the public app
    with work_to_finish():                  # a job that outlives its request
        await run_job()
    open_request_count()                    # GET /open-requests on the internal app

Notes:
    - Added as the outermost middleware, so a request counts from its first
      byte to its response's last.
    - WebSockets are not counted: their clients reconnect.
"""

from __future__ import annotations

import contextlib
from typing import Any, Awaitable, Callable, Dict, Iterator, MutableMapping

Message = MutableMapping[str, Any]

# Motet's own event streams can be resumed, but for a bundle validation's. Any other
# (the OpenAI-compatible API's, under a prefix of its own) is lost when it is cut.
_OWN_API = "/api/v1/"
_LOST_WHEN_CUT = "/api/v1/deploy/"

_open: Dict[str, int] = {"count": 0}


def open_request_count() -> int:
    """Requests and jobs under way that a stop would lose."""
    return _open["count"]


@contextlib.contextmanager
def work_to_finish() -> Iterator[Callable[[], None]]:
    """Count the block as work a stop would lose; the yielded call ends that early."""
    _open["count"] += 1
    counted = True

    def done() -> None:
        nonlocal counted
        if counted:
            counted = False
            _open["count"] -= 1

    try:
        yield done
    finally:
        done()


def _is_event_stream(message: Message) -> bool:
    return any(name.lower() == b"content-type" and value.startswith(b"text/event-stream")
               for name, value in message.get("headers") or ())


class OpenRequests:
    """ASGI middleware that counts each HTTP request until its response ends, or until it becomes a resumable stream."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Callable[[], Awaitable[Message]],
                       send: Callable[[Message], Awaitable[None]]) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        resumable = path.startswith(_OWN_API) and not path.startswith(_LOST_WHEN_CUT)
        with work_to_finish() as done:
            async def counted_send(message: Message) -> None:
                if resumable and message["type"] == "http.response.start" and _is_event_stream(message):
                    done()
                await send(message)

            await self.app(scope, receive, counted_send)


__all__ = ["OpenRequests", "open_request_count", "work_to_finish"]
