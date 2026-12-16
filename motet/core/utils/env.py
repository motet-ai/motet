"""
Motet - Environment Variable Readers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    One reading of boolean, integer and float environment variables for the
    runtime, and the same boolean rule for flags that arrive as stored or
    request values. A flag is true for ``1``, ``true``, ``yes`` or ``on`` and
    false for ``0``, ``false``, ``no`` or ``off`` (trimmed, any case); an unset,
    blank or unrecognised value is the caller's default. ``parse_flag`` applies
    that rule to any value: a ``bool`` is itself, bytes decode as UTF-8, the
    numbers ``0`` and ``1`` are false and true, and any other number or type is
    the default. A number that does not parse logs ``env_value_invalid`` and is
    the default.

    The stack's kind (``MOTET_STACK_KIND``: ``developer`` or ``production``;
    anything else, or unset, is ``production``) decides whether debug mode
    exists at all: ``debug_mode()`` is ``MOTET_DEBUG_MODE`` on a developer
    stack and always false on a production one, and every reader of debug
    mode asks it. ``enforce_stack_policy`` refuses a production process that
    has ``MOTET_DEBUG_MODE``, ``MOTET_MCP_REMOTE_ALLOW_PRIVATE`` or
    ``MOTET_LOG_CONTENT`` on (the API and the workers call it at start).

Dependencies:
    - os: process environment
    - structlog: the warning for an unparseable number

Usage:
    from motet.core.utils.env import debug_mode, env_flag, env_float, env_int, parse_flag

    if debug_mode():                                    # developer stacks only
        ...
    audit_on = env_flag("MOTET_AUDIT_ENABLED", default=True)
    max_age = env_int("MOTET_MCP_DRAFT_MAX_AGE_HOURS", 24)
    revoked = parse_flag(record.get("revoked"))       # stored hash field
    force = parse_flag(claims.get("force"), None)      # None when not given

Notes:
    - Values are read on every call, so a test can set or clear a variable
      with monkeypatch and the next call sees it.
    - Imports nothing from motet, so any module (including the Valkey
      gateway) can use it without widening its import surface.
"""

from __future__ import annotations

import os
from typing import Any, Optional, overload

import structlog

logger = structlog.get_logger(__name__)

TRUTHY = frozenset({"1", "true", "yes", "on"})
FALSY = frozenset({"0", "false", "no", "off"})


@overload
def parse_flag(value: Any, default: bool = False) -> bool: ...


@overload
def parse_flag(value: Any, default: None) -> Optional[bool]: ...


def parse_flag(value: Any, default: Optional[bool] = False) -> Optional[bool]:
    """A value as a flag: a bool is itself, ``0``/``1`` and truthy/falsy words decide, anything else is ``default``.

    Strings and bytes are trimmed and lowercased; ``None``, blank and
    unrecognised text, numbers other than ``0`` and ``1``, and other types
    are ``default``. Pass ``default=None`` to keep "not given" apart from
    false.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value) if value in (0, 1) else default
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if not isinstance(value, str):
        return default
    raw = value.strip().lower()
    if raw in TRUTHY:
        return True
    if raw in FALSY:
        return False
    return default


def env_flag(name: str, default: bool = False) -> bool:
    """Read a boolean flag: truthy and falsy words decide, anything else is ``default``."""
    return parse_flag(os.environ.get(name), default)


def env_int(name: str, default: int) -> int:
    """Read an integer; unset or blank is ``default``, and so is a value that does not parse."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("env_value_invalid", env_var=name, raw_value=raw, expected="int", default=default)
        return default


def env_float(name: str, default: float) -> float:
    """Read a float; unset or blank is ``default``, and so is a value that does not parse."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("env_value_invalid", env_var=name, raw_value=raw, expected="float", default=default)
        return default


STACK_DEVELOPER = "developer"
STACK_PRODUCTION = "production"


class StackPolicyError(RuntimeError):
    """A production stack started with ``MOTET_DEBUG_MODE`` on."""


def stack_kind() -> str:
    """``developer`` when ``MOTET_STACK_KIND`` says so; ``production`` otherwise, unset or unknown included."""
    raw = (os.environ.get("MOTET_STACK_KIND") or "").strip().lower()
    return STACK_DEVELOPER if raw == STACK_DEVELOPER else STACK_PRODUCTION


def debug_mode() -> bool:
    """Debug mode: ``MOTET_DEBUG_MODE`` on a developer stack; never on a production stack."""
    return stack_kind() == STACK_DEVELOPER and env_flag("MOTET_DEBUG_MODE")


def enforce_stack_policy(process: str) -> None:
    """Refuse to run ``process`` on a production stack with a developer-only setting on (``StackPolicyError``).

    Those are ``MOTET_DEBUG_MODE``, ``MOTET_MCP_REMOTE_ALLOW_PRIVATE``
    (private and ``http`` remote MCP servers, a local stack's own) and
    ``MOTET_LOG_CONTENT`` (a person's content in log lines).
    """
    if stack_kind() != STACK_PRODUCTION:
        return
    for setting in ("MOTET_DEBUG_MODE", "MOTET_MCP_REMOTE_ALLOW_PRIVATE", "MOTET_LOG_CONTENT"):
        if env_flag(setting):
            logger.critical("stack_policy_refused", process=process, stack_kind=STACK_PRODUCTION,
                            reason=f"{setting} is on in a production stack")
            raise StackPolicyError(
                f"{process}: {setting} is on in a production stack. It is for developer stacks "
                "(MOTET_STACK_KIND=developer); turn it off here.")


__all__ = [
    "FALSY", "STACK_DEVELOPER", "STACK_PRODUCTION", "TRUTHY", "StackPolicyError", "debug_mode",
    "enforce_stack_policy", "env_flag", "env_float", "env_int", "parse_flag", "stack_kind",
]
