"""
Motet - User grant token: the redacted type and unverified claim reads

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The part of user grants every process imports: the token type the
    command context carries, and the claim reads the invoker uses to decide
    inheritance and refresh. Standard library only, so a process whose image
    has no JWT library (the scheduler) can
    load command types and pass grants along. Signing and verification live
    in ``user_grants`` and need PyJWT.

Dependencies:
    - base64 / json (stdlib): the claims segment of a compact JWT

Usage:
    from motet.core.security.user_grant_token import UserGrantToken, needs_refresh, unverified_claims

    token = UserGrantToken(compact_jwt)
    unverified_claims(token)["tid"]     # routing decisions only, never trust

Notes:
    - ``UserGrantToken`` prints as ``<redacted>`` (repr, str, format, pydantic
      serialization); ``reveal()`` gives the compact JWT.
    - ``unverified_claims`` does not check the signature: use it to route,
      never to authorize. ``user_grants.verify_user_grant`` authorizes.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Dict, Optional

GRANT_REFRESH_BEFORE_SECONDS = 120
# The header a seat presents its current command's grant in when it resolves
# a credential on a user's behalf.
USER_GRANT_HEADER = "X-Motet-User-Grant"


class UserGrantError(Exception):
    """A grant that does not verify; ``reason`` is a short code for logs and counters."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


class UserGrantToken:
    """A compact grant JWT that never prints: repr, str and format give ``<redacted>``."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or value.count(".") != 2:
            raise UserGrantError("malformed", "a grant is a compact JWT")
        self._value = value

    def reveal(self) -> str:
        """The compact JWT, for the payload that carries it and for verification."""
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return "<redacted>"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, UserGrantToken) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        def _coerce(value: Any) -> "UserGrantToken":
            return value if isinstance(value, UserGrantToken) else UserGrantToken(value)

        return core_schema.no_info_plain_validator_function(
            _coerce, serialization=core_schema.plain_serializer_function_ser_schema(lambda _v: "<redacted>")
        )


def raw_grant(token: Any) -> str:
    """The compact JWT of a token or a string."""
    return token.reveal() if isinstance(token, UserGrantToken) else str(token or "")


def unverified_claims(token: Any) -> Dict[str, Any]:
    """The grant's claims without verifying it: for routing decisions only (inheritance, refresh), never trust."""
    parts = raw_grant(token).split(".")
    if len(parts) != 3:
        return {}
    try:
        segment = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(segment.encode("ascii")))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def seconds_left(token: Any, *, now: Optional[float] = None) -> float:
    """Seconds until the grant expires (negative once expired or unreadable), read without verifying."""
    try:
        exp = float(unverified_claims(token).get("exp") or 0)
    except (TypeError, ValueError):
        return -1.0
    if not exp:
        return -1.0
    return exp - (time.time() if now is None else now)


def needs_refresh(token: Any, *, now: Optional[float] = None) -> bool:
    """True when a grant about to be copied to a child has under two minutes left."""
    return seconds_left(token, now=now) < GRANT_REFRESH_BEFORE_SECONDS


__all__ = [
    "GRANT_REFRESH_BEFORE_SECONDS", "USER_GRANT_HEADER", "UserGrantError", "UserGrantToken", "needs_refresh", "raw_grant",
    "seconds_left", "unverified_claims",
]
