"""
Motet - Async Provider SDK Bridge

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Await official async provider SDKs from sync adapter methods. On a Taskiq
    command portal this uses the worker loop (no default thread-pool cap).
    Without a portal, run_async_safe reuses this thread's loop so stream
    create / iterate / close stay together. Sync fakes used in unit tests
    pass through unchanged. Official clients are cached per credentials
    and event loop only while a command portal is open, at most
    ``MOTET_SDK_CLIENT_CACHE_SIZE`` (256) per SDK, least recently used
    dropped first; a tenant key's clients are dropped when its vault row
    changes (``note_key_owner`` / ``evict_clients_of``), so a rotated or
    removed key is never reused and two tenants never share a client.

Dependencies:
    - motet.core.utils.async_helpers: run_async_safe
    - inspect: awaitable detection
    - threading: client-cache lock (lookup only; not held across SDK calls)
    - collections.OrderedDict: the bounded least-recently-used cache
    - motet.core.distributed.snapshot_state: drops the cache before a seat snapshot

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
      loop that first used the client, so a cached client is reused only on
      the loop it was built on; a seat restored from a snapshot runs on a new
      loop and builds new clients. A snapshot drops every cached client
      (``sdk_clients`` in ``snapshot_state``). Off-portal awaits reuse one
      loop so a stream can be read after it is created.
    - A call to an address someone configured (a model endpoint, or a key
      with its own ``base_url``) passes ``endpoint_ranges`` and goes through
      ``endpoint_client``.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import threading
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional, Sequence, Set, Tuple

import structlog

from motet.core.utils.async_helpers import run_async_safe
from motet.core.utils.env import env_int
from motet.core.workers.sync_portal import has_command_portal

logger = structlog.get_logger(__name__)

_client_lock = threading.Lock()
# Each family's clients, least recently used first; at most CLIENT_CACHE_SIZE each.
_openai_clients: "OrderedDict[Any, Any]" = OrderedDict()
_anthropic_clients: "OrderedDict[Any, Any]" = OrderedDict()
_gemini_clients: "OrderedDict[Any, Any]" = OrderedDict()
# Whose key each cached client was built with: a key's SHA-256 -> owners
# ("{tenant}:{provider}"), so a changed or removed tenant key drops its clients.
_key_owners: Dict[str, Set[str]] = {}

CLIENT_CACHE_SIZE = env_int("MOTET_SDK_CLIENT_CACHE_SIZE", 256)


def _families() -> Tuple["OrderedDict[Any, Any]", ...]:
    return (_openai_clients, _anthropic_clients, _gemini_clients)


def _key_hash(api_key: Optional[str]) -> str:
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()


def reset_sdk_client_cache() -> None:
    """Drop cached official clients (unit tests that swap SDK stubs)."""
    with _client_lock:
        for cache in _families():
            cache.clear()
        _key_owners.clear()


def note_key_owner(api_key: Optional[str], owner: str) -> None:
    """Remember that ``api_key`` is ``owner``'s (``{tenant}:{provider}``), so its clients go when that key changes."""
    if not api_key or not owner:
        return
    with _client_lock:
        _key_owners.setdefault(_key_hash(api_key), set()).add(owner)


def evict_clients_of(owner: str) -> int:
    """Drop every cached client built with a key ``owner`` held; how many were dropped."""
    with _client_lock:
        hashes = {h for h, owners in _key_owners.items() if owner in owners}
        dropped = 0
        for cache in _families():
            for key in [k for k in cache if _key_hash(k[0] if isinstance(k, tuple) else k) in hashes]:
                cache.pop(key, None)
                dropped += 1
        for h in hashes:
            _key_owners[h].discard(owner)
            if not _key_owners[h]:
                _key_owners.pop(h, None)
    if dropped:
        logger.info("sdk_clients_evicted", owner=owner, clients=dropped)
    return dropped


def await_sdk(value: Any) -> Any:
    """Await an SDK coroutine, or return a sync result unchanged."""
    if inspect.isawaitable(value):
        return run_async_safe(value)
    return value


def _cached_or_build(cache: "OrderedDict[Any, Any]", key: Any, factory: Any) -> Any:
    """Reuse ``factory()`` on a command portal's own loop (least recently used dropped past the bound); fresh off-portal.

    A client keeps the loop it was built on: its connection pool belongs to that loop, so a
    client from another loop (a seat restored from a snapshot runs on a new one) is built again.
    """
    if not has_command_portal():
        return factory()
    loop = asyncio._get_running_loop()
    with _client_lock:
        held = cache.get(key)
        if held is not None and held[0] is loop:
            cache.move_to_end(key)
            return held[1]
        client = factory()
        cache[key] = (loop, client)
        cache.move_to_end(key)
        while len(cache) > max(1, CLIENT_CACHE_SIZE):
            cache.popitem(last=False)
        return client


_ENDPOINT_CONNECT_SECONDS = 10.0


def sdk_client_policy() -> Dict[str, Any]:
    """``timeout`` and ``max_retries`` for a provider SDK client, from Config (not the SDK defaults)."""
    from motet.core.config import get_config

    cfg = get_config()
    return {
        "timeout": float(getattr(cfg, "model_request_timeout_seconds", 120.0)),
        "max_retries": int(getattr(cfg, "model_sdk_max_retries", 2)),
    }


def _guarded(endpoint_ranges: Optional[Sequence[str]], policy: Dict[str, Any]) -> Dict[str, Any]:
    """``http_client`` and the connect timeout for a configured address; nothing for a provider's own.

    ``endpoint_ranges`` is None for a provider's own address. Otherwise the client
    connects only to public addresses and to those ranges, and follows no redirect.
    """
    if endpoint_ranges is None:
        return {}
    from motet.core.models.endpoint_addresses import parse_private_ranges
    from motet.core.models.endpoint_client import guarded_http_client

    import openai

    # A typed-in address may answer nothing; give up on connecting long before a reply would time out.
    timeout = openai.Timeout(policy["timeout"], connect=min(_ENDPOINT_CONNECT_SECONDS, policy["timeout"]))
    return {"http_client": guarded_http_client(parse_private_ranges(list(endpoint_ranges)), timeout=policy["timeout"]),
            "timeout": timeout}


def _frozen_ranges(endpoint_ranges: Optional[Sequence[str]]) -> Optional[Tuple[str, ...]]:
    return None if endpoint_ranges is None else tuple(endpoint_ranges)


def build_async_openai(
    *,
    api_key: Optional[str],
    base_url: Optional[str] = None,
    organization: Optional[str] = None,
    project: Optional[str] = None,
    default_headers: Optional[Dict[str, str]] = None,
    endpoint_ranges: Optional[Sequence[str]] = None,
) -> Any:
    """Construct or reuse the official AsyncOpenAI client, with Motet's timeout and retry policy."""
    try:
        from openai import AsyncOpenAI
    except Exception as exc:
        raise RuntimeError("openai package not available") from exc

    def _build() -> Any:
        policy = sdk_client_policy()
        kwargs: Dict[str, Any] = {"api_key": api_key, **policy, **_guarded(endpoint_ranges, policy)}
        if base_url:
            kwargs["base_url"] = base_url
        if organization:
            kwargs["organization"] = organization
        if project:
            kwargs["project"] = project
        if default_headers:
            kwargs["default_headers"] = dict(default_headers)
        return AsyncOpenAI(**kwargs)

    # The headers can carry the sign-in, so they are part of whose client this is.
    key = (api_key, base_url or None, organization or None, project or None,
           tuple(sorted((default_headers or {}).items())), _frozen_ranges(endpoint_ranges))
    return _cached_or_build(_openai_clients, key, _build)


def build_async_anthropic(
    *,
    api_key: Optional[str],
    default_headers: Optional[Dict[str, str]] = None,
    base_url: Optional[str] = None,
    endpoint_ranges: Optional[Sequence[str]] = None,
) -> Any:
    """Construct or reuse the official AsyncAnthropic client."""
    try:
        from anthropic import AsyncAnthropic
    except Exception as exc:
        raise RuntimeError("anthropic package not available") from exc
    header_items = tuple(sorted((default_headers or {}).items()))

    def _build() -> Any:
        policy = sdk_client_policy()
        kwargs: Dict[str, Any] = {"api_key": api_key, "default_headers": default_headers, **policy,
                                  **_guarded(endpoint_ranges, policy)}
        if base_url:
            kwargs["base_url"] = base_url
        return AsyncAnthropic(**kwargs)

    key = (api_key, header_items, base_url or None, _frozen_ranges(endpoint_ranges))
    return _cached_or_build(_anthropic_clients, key, _build)


def build_gemini_client(*, api_key: Optional[str]) -> Any:
    """Construct or reuse the official google-genai client."""
    try:
        from google import genai
    except Exception as exc:
        raise RuntimeError("google-genai package not available") from exc
    return _cached_or_build(
        _gemini_clients,
        (api_key,),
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


# --- snapshot hygiene ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    """Forget every cached client, so a snapshot keeps no provider connection; a restored seat builds new ones."""
    with _client_lock:
        held = any(_families())
        for cache in _families():
            cache.clear()
        _key_owners.clear()
    return held


register_snapshot_unsafe("sdk_clients", _drop_for_snapshot)

