"""
Motet - Redis Decode Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-01

Description:
    Shared helpers for normalizing Redis return types into Python-native types.
    Redis clients may return `bytes` for keys and values depending on configuration
    (decode_responses, client library defaults, etc.). Every module that reads a
    Redis reply as text uses these instead of its own decode helper.

Dependencies:
    - typing: Type hints

Usage:
    from motet.core.utils.redis_decode import (
        decode_bytes, normalize_redis_mapping, redis_text, stream_field_text,
    )

    raw = redis.hgetall("some:key")
    fields = normalize_redis_mapping(raw)
    envelope_json = fields.get("_envelope", "")
    member = redis_text(redis.spop("some:set"))  # "" when the set was empty
    event = stream_field_text(entry_fields, "event")  # str or bytes field keys

Notes:
    - Keys are always normalized to `str`.
    - `bytes` values are decoded as UTF-8 with replacement to avoid exceptions.
    - Imports nothing from motet, so the Valkey gateway can use it without
      widening its import surface.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping


def redis_text(value: Any) -> str:
    """A Redis reply as text: ``None`` is ``""``, bytes decode as UTF-8 (replacing bad bytes), anything else is ``str()``."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)


def decode_bytes(value: Any) -> Any:
    """Decode bytes as UTF-8 (replacing bad bytes); any other value comes back unchanged."""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return value


def stream_field(fields: Any, key: str) -> Any:
    """A stream entry's field by ``str`` or ``bytes`` key; ``None`` when absent or ``fields`` is not a dict."""
    if not isinstance(fields, dict):
        return None
    value = fields.get(key)
    if value is None:
        value = fields.get(key.encode("utf-8"))
    return value


def stream_field_text(fields: Any, key: str) -> str:
    """A stream entry's field as text (``""`` when absent)."""
    return redis_text(stream_field(fields, key))


def normalize_redis_mapping(data: Mapping[Any, Any]) -> Dict[str, Any]:
    """
    Normalize a Redis-returned mapping into a dict[str, Any]:
    - keys are coerced to str
    - bytes values are decoded to str
    - all other values are preserved as-is
    """
    out: Dict[str, Any] = {}
    for k, v in (data or {}).items():
        out[redis_text(k)] = decode_bytes(v)
    return out


def normalize_redis_str_mapping(data: Mapping[Any, Any]) -> Dict[str, str]:
    """
    Normalize a Redis-returned mapping into a dict[str, str] by coercing
    both keys and values to strings.
    """
    out: Dict[str, str] = {}
    for k, v in (data or {}).items():
        out[redis_text(k)] = redis_text(v)
    return out


__all__ = [
    "decode_bytes",
    "normalize_redis_mapping",
    "normalize_redis_str_mapping",
    "redis_text",
    "stream_field",
    "stream_field_text",
]
