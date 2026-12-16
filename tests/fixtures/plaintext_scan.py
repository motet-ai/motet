"""
Motet - Test fixture: find memory text stored in clear

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Scans what a tenant keeps in Valkey for a string that must only ever be
    sealed: every field of every hash, every string, set and sorted-set
    member, and every change-log entry with its payload decoded (the
    change log base64-encodes byte values, which a plain substring check
    would miss). Tests store a fact with a distinctive string and assert
    this finds nothing.

Dependencies:
    - motet.core.records.change_log: the stream key and payload encoding
    - motet.core.utils.redis_decode: bytes to text

Usage:
    from tests.fixtures.plaintext_scan import plaintext_hits

    assert plaintext_hits(redis, tenant_id, "zebra-quokka-7731") == []

Notes:
    - Works on redis-py clients (text or binary) and ``MemoryRedis``.
    - A hit names the key (and field or stream entry) holding the string.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any, Iterable, List, Optional

from motet.core.utils.redis_decode import redis_text


def _texts(value: Any) -> Iterable[str]:
    """``value`` as text, and decoded from base64 when it is base64."""
    text = redis_text(value) if isinstance(value, (bytes, bytearray)) else str(value)
    yield text
    if isinstance(value, (bytes, bytearray)):
        try:
            yield bytes(value).decode("utf-8", errors="ignore")
        except Exception:  # noqa: BLE001 - best effort
            pass
    try:
        yield base64.b64decode(text, validate=True).decode("utf-8", errors="ignore")
    except (binascii.Error, ValueError):
        pass


def _change_entry_texts(fields: dict) -> Iterable[str]:
    fields = {redis_text(k): v for k, v in fields.items()}
    for value in fields.values():
        yield from _texts(value)
    raw = redis_text(fields.get("value", ""))
    try:
        payload = json.loads(raw)
    except ValueError:
        return
    if isinstance(payload, dict):
        for item in payload.values():
            yield from _texts(item)


def plaintext_hits(redis: Any, tenant_id: str, needle: str, *, only: Optional[str] = None) -> List[str]:
    """Where ``needle`` appears in clear among ``tenant_id``'s Valkey keys and change-log entries.

    ``only`` limits the scan to keys (and change-log entries for keys) containing it, e.g. ``"memvec:"``.
    """
    hits: List[str] = []
    for raw in redis.scan_iter(match=f"{tenant_id}:*", count=1000):
        key = redis_text(raw)
        kind = redis_text(redis.type(raw))
        if only and only not in key and kind != "stream":
            continue
        if kind == "hash":
            for field, value in (redis.hgetall(raw) or {}).items():
                if any(needle in t for t in _texts(value)) or needle in redis_text(field):
                    hits.append(f"{key}#{redis_text(field)}")
        elif kind == "string":
            if any(needle in t for t in _texts(redis.get(raw) or b"")):
                hits.append(key)
        elif kind == "set":
            if any(needle in redis_text(m) for m in redis.smembers(raw) or []):
                hits.append(key)
        elif kind == "zset":
            if any(needle in redis_text(m) for m in redis.zrange(raw, 0, -1) or []):
                hits.append(key)
        elif kind == "stream":
            for entry_id, fields in redis.xrange(raw) or []:
                if only and only not in redis_text({redis_text(k): v for k, v in fields.items()}.get("key", "")):
                    continue
                if any(needle in t for t in _change_entry_texts(fields)):
                    hits.append(f"{key}@{redis_text(entry_id)}")
    return hits


__all__ = ["plaintext_hits"]
