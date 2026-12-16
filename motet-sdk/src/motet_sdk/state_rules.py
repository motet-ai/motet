"""
Motet SDK - The rules every motet.state implementation applies

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    What makes a ``motet.state`` key and value acceptable: a key is a
    non-empty string of at most ``MAX_KEY_LENGTH`` characters; a value is
    JSON-serializable and at most ``MAX_VALUE_BYTES`` (256 KB) once
    serialized as UTF-8 JSON.

    Pure: no I/O, no runtime. The seat's ``motet.state`` helper, the test
    double (``motet_sdk.testing.MemoryState``) and the local runtime
    (``motet_sdk.local_runtime``) all ask these functions, so a value
    refused on a laptop is refused on a seat with the same message.

Dependencies:
    - json: the value's serialized form and size

Usage:
    from motet_sdk.state_rules import state_key, state_payload

    name = state_key("plan")             # "plan", or ValueError
    payload = state_payload({"a": 1})    # '{"a": 1}', TypeError or ValueError

Notes:
    - ``state_payload`` returns the JSON text it measured, so a caller
      stores exactly what was checked.
    - Store anything larger as an artifact and keep its id in state.
"""

from __future__ import annotations

import json
from typing import Any

MAX_KEY_LENGTH = 512
MAX_VALUE_BYTES = 256 * 1024


def state_key(key: Any) -> str:
    """``key`` when it is a usable state key; ValueError otherwise."""
    if not isinstance(key, str) or not key:
        raise ValueError("a state key is a non-empty string")
    if len(key) > MAX_KEY_LENGTH:
        raise ValueError(f"a state key is at most {MAX_KEY_LENGTH} characters")
    return key


def state_payload(value: Any) -> str:
    """``value`` as the JSON text state stores; TypeError when it is not JSON, ValueError when too large."""
    try:
        payload = json.dumps(value)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"a state value must be JSON-serializable: {exc}") from exc
    size = len(payload.encode("utf-8"))
    if size > MAX_VALUE_BYTES:
        raise ValueError(
            f"a state value is at most {MAX_VALUE_BYTES} bytes of JSON; this one is {size}. "
            "Store it as an artifact and keep its id in state"
        )
    return payload


__all__ = ["MAX_KEY_LENGTH", "MAX_VALUE_BYTES", "state_key", "state_payload"]
