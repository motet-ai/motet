"""
Motet - Async Provider SDK Bridge

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Await official async provider SDKs from sync adapter methods. On a Taskiq
    command portal this uses the worker loop (no default thread-pool cap).
    Without a portal, run_async_safe reuses this thread's loop so stream
    create / iterate / close stay together. Sync fakes used in unit tests
    pass through unchanged. Official clients are cached per credentials
    only while a command portal is open (one Taskiq loop).

Dependencies:
    - motet.core.utils.async_helpers: run_async_safe
    - inspect: awaitable detection
    - threading: client-cache lock (lookup only; not held across SDK calls)

Usage:
    from motet.core.models.adapters.async_sdk import (
        await_sdk,
        build_async_anthropic,
        build_async_openai,
        build_gemini_client,
        iter_sdk_stream,
        sdk_stream_scope,
    )

    client = build_async_openai(api_key=key, base_url=base_url)
    result = await_sdk(client.chat.completions.create(**params))
    for event in iter_sdk_stream(stream):
        process(event)
    with sdk_stream_scope(client.messages.stream(**params)) as stream:
        for event in iter_sdk_stream(stream):
            process(event)

Notes:
    - Adapter complete/stream stay def. Commands stay def.
    - Real AsyncOpenAI / AsyncAnthropic / client.aio return awaitables.
    - Stub clients that return values or sync iterators keep working.
    - Cached clients live for the worker process. Do not close them per call.
    - Cache only on a command portal. httpx pools and anyio locks bind to the
      loop that first used the client. Off-portal awaits reuse one loop so a
      stream can be read after it is created.
"""

from __future__ import annotations

import inspect
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional, Tuple

from motet.core.utils.async_helpers import run_async_safe
from motet.core.workers.sync_portal import has_command_portal

_client_lock = threading.Lock()
_openai_clients: Dict[Tuple[Optional[str], Optional[str]], Any] = {}
_anthropic_clients: Dict[Tuple[Optional[str], Tuple[Tuple[str, str], ...]], Any] = {}
_gemini_clients: Dict[Optional[str], Any] = {}


def reset_sdk_client_cache() -> None:
    """Drop cached official clients (unit tests that swap SDK stubs)."""
    with _client_lock:
        _openai_clients.clear()
        _anthropic_clients.clear()
        _gemini_clients.clear()


def await_sdk(value: Any) -> Any:
    """Await an SDK coroutine, or return a sync result unchanged."""
    if inspect.isawaitable(value):
        return run_async_safe(value)
    return value


def _cached_or_build(cache: Dict[Any, Any], key: Any, factory: Any) -> Any:
    """Reuse ``factory()`` on a command portal; always build fresh off-portal."""
    if not has_command_portal():
        return factory()
    with _client_lock:
        client = cache.get(key)
        if client is not None:
            return client
        client = factory()
        cache[key] = client
        return client


def build_async_openai(*, api_key: Optional[str], base_url: Optional[str] = None) -> Any:
    """Construct or reuse the official AsyncOpenAI client."""
    try:
        from openai import AsyncOpenAI
    except Exception as exc:
        raise RuntimeError("openai package not available") from exc

    def _build() -> Any:
        if base_url:
            return AsyncOpenAI(api_key=api_key, base_url=base_url)
        return AsyncOpenAI(api_key=api_key)

    return _cached_or_build(_openai_clients, (api_key, base_url or None), _build)


def build_async_anthropic(
    *,
    api_key: Optional[str],
    default_headers: Optional[Dict[str, str]] = None,
) -> Any:
    """Construct or reuse the official AsyncAnthropic client."""
    try:
        from anthropic import AsyncAnthropic
    except Exception as exc:
        raise RuntimeError("anthropic package not available") from exc
    header_items = tuple(sorted((default_headers or {}).items()))
    return _cached_or_build(
        _anthropic_clients,
        (api_key, header_items),
        lambda: AsyncAnthropic(api_key=api_key, default_headers=default_headers),
    )


def build_gemini_client(*, api_key: Optional[str]) -> Any:
    """Construct or reuse the official google-genai client."""
    try:
        from google import genai
    except Exception as exc:
        raise RuntimeError("google-genai package not available") from exc
    return _cached_or_build(
        _gemini_clients,
        api_key,
        lambda: genai.Client(api_key=api_key),
    )


def _aclose_quietly(obj: Any) -> None:
    closer = getattr(obj, "aclose", None)
    if closer is None:
        return
    try:
        result = closer()
        if inspect.isawaitable(result):
            await_sdk(result)
    except Exception:
        return


def iter_sdk_stream(stream: Any) -> Iterator[Any]:
    """Yield items from an async or sync SDK stream."""
    stream = await_sdk(stream)
    if hasattr(stream, "__aiter__"):
        agen = stream.__aiter__()
        try:
            while True:
                try:
                    yield await_sdk(agen.__anext__())
                except StopAsyncIteration:
                    break
        finally:
            # Close the iterator only. The stream object may still be used
            # after the loop (Anthropic get_final_message).
            _aclose_quietly(agen)
        return
    for item in stream:
        yield item


@contextmanager
def sdk_stream_scope(cm: Any) -> Iterator[Any]:
    """Enter a sync or async streaming context manager."""
    cm = await_sdk(cm)
    if hasattr(cm, "__aenter__"):
        stream = await_sdk(cm.__aenter__())
        exc_info: tuple[Any, Any, Any] = (None, None, None)
        try:
            yield stream
        except BaseException as exc:
            exc_info = (type(exc), exc, exc.__traceback__)
            suppress = await_sdk(cm.__aexit__(*exc_info))
            if suppress:
                return
            raise
        else:
            await_sdk(cm.__aexit__(*exc_info))
        return
    with cm as stream:
        yield stream
