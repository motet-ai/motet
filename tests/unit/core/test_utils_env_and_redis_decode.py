"""
Motet - Environment Reader and Redis Decode Helper Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-31

Description:
    Unit tests for motet.core.utils.env (env_flag / parse_flag / env_int / env_float, and the
    stack kind: debug mode only on a developer stack, a production stack in debug mode refused) and
    motet.core.utils.redis_decode (redis_text, decode_bytes, stream fields,
    hash normalization).

Dependencies:
    - pytest: monkeypatch for environment variables

Usage:
    pytest tests/unit/core/test_utils_env_and_redis_decode.py -q
"""

from __future__ import annotations

import pytest

from motet.core.utils.env import (
    StackPolicyError,
    debug_mode,
    enforce_stack_policy,
    env_flag,
    env_float,
    env_int,
    parse_flag,
    stack_kind,
)
from motet.core.utils.redis_decode import (
    decode_bytes,
    normalize_redis_mapping,
    normalize_redis_str_mapping,
    redis_text,
    stream_field,
    stream_field_text,
)

FLAG = "MOTET_TEST_UTILS_ENV_FLAG"


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "on"])
def test_truthy_words_are_true_whatever_the_default(monkeypatch, raw: str) -> None:
    monkeypatch.setenv(FLAG, raw)
    assert env_flag(FLAG) is True
    assert env_flag(FLAG, default=True) is True


@pytest.mark.parametrize("raw", ["0", "false", "No", "off "])
def test_falsy_words_are_false_whatever_the_default(monkeypatch, raw: str) -> None:
    monkeypatch.setenv(FLAG, raw)
    assert env_flag(FLAG) is False
    assert env_flag(FLAG, default=True) is False


@pytest.mark.parametrize("raw", [None, "", "  ", "maybe"])
def test_unset_blank_or_unknown_is_the_default(monkeypatch, raw) -> None:
    if raw is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, raw)
    assert env_flag(FLAG) is False
    assert env_flag(FLAG, default=True) is True


@pytest.mark.parametrize("value", [True, 1, 1.0, "1", " Yes ", "ON", b"true"])
def test_parse_flag_true_values(value) -> None:
    assert parse_flag(value) is True
    assert parse_flag(value, None) is True


@pytest.mark.parametrize("value", [False, 0, 0.0, "0", "off", " FALSE ", b"no"])
def test_parse_flag_false_values(value) -> None:
    assert parse_flag(value, default=True) is False
    assert parse_flag(value, None) is False


@pytest.mark.parametrize("value", [None, "", "  ", "maybe", "none", 2, -1, 0.5, [], {"a": 1}])
def test_parse_flag_anything_else_is_the_default(value) -> None:
    assert parse_flag(value) is False
    assert parse_flag(value, default=True) is True
    assert parse_flag(value, None) is None


def test_numbers_parse_or_fall_back(monkeypatch) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    assert env_int(FLAG, 7) == 7 and env_float(FLAG, 1.5) == 1.5
    monkeypatch.setenv(FLAG, " 42 ")
    assert env_int(FLAG, 7) == 42 and env_float(FLAG, 1.5) == 42.0
    monkeypatch.setenv(FLAG, "4.2")
    assert env_int(FLAG, 7) == 7 and env_float(FLAG, 1.5) == 4.2
    monkeypatch.setenv(FLAG, "lots")
    assert env_int(FLAG, 7) == 7 and env_float(FLAG, 1.5) == 1.5


def test_redis_text_and_decode_bytes() -> None:
    assert redis_text(None) == "" and redis_text(b"a\xffb") == "a�b" and redis_text(3) == "3"
    assert decode_bytes(b"x") == "x" and decode_bytes(None) is None and decode_bytes(3) == 3


def test_stream_fields_read_str_or_bytes_keys() -> None:
    assert stream_field({b"event": b"end"}, "event") == b"end"
    assert stream_field_text({b"event": b"end"}, "event") == "end"
    assert stream_field_text({"event": "token"}, "event") == "token"
    assert stream_field_text({}, "event") == "" and stream_field("not a dict", "event") is None


def test_hash_normalization() -> None:
    raw = {b"name": b"acme", b"count": 3}
    assert normalize_redis_mapping(raw) == {"name": "acme", "count": 3}
    assert normalize_redis_str_mapping(raw) == {"name": "acme", "count": "3"}


@pytest.mark.parametrize("kind, expected", [("developer", "developer"), (" Developer ", "developer"),
                                            ("production", "production"), ("", "production"),
                                            ("staging", "production"), (None, "production")])
def test_a_stack_is_production_unless_it_says_developer(monkeypatch: pytest.MonkeyPatch, kind, expected) -> None:
    if kind is None:
        monkeypatch.delenv("MOTET_STACK_KIND", raising=False)
    else:
        monkeypatch.setenv("MOTET_STACK_KIND", kind)
    assert stack_kind() == expected


def test_debug_mode_exists_only_on_a_developer_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DEBUG_MODE", "true")
    monkeypatch.setenv("MOTET_STACK_KIND", "developer")
    assert debug_mode() is True
    enforce_stack_policy("api")  # allowed
    monkeypatch.setenv("MOTET_STACK_KIND", "production")
    assert debug_mode() is False
    with pytest.raises(StackPolicyError, match="production stack"):
        enforce_stack_policy("api")
    monkeypatch.setenv("MOTET_DEBUG_MODE", "false")
    enforce_stack_policy("worker")  # production without debug mode runs


def test_private_remote_mcp_servers_are_refused_on_a_production_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_DEBUG_MODE", raising=False)
    monkeypatch.setenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", "true")
    monkeypatch.setenv("MOTET_STACK_KIND", "developer")
    enforce_stack_policy("api")  # a local developer stack may
    monkeypatch.setenv("MOTET_STACK_KIND", "production")
    with pytest.raises(StackPolicyError, match="MOTET_MCP_REMOTE_ALLOW_PRIVATE"):
        enforce_stack_policy("api")
