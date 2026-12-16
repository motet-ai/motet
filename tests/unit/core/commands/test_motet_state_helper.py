"""
Motet - motet.state helper tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Unit tests for ``MotetStateHelper``: the key each scope builds, that a
    scope's ids come from the command's identity, JSON values (sealed under
    the tenant's key, at most 256 KB), TTLs, the key set behind ``keys()``,
    the change each write logs (a claim only once held), and which bundle
    owns the state inside a tool.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: the in-memory Redis stand-in
    - motet.core.commands.context: MotetContext and the state helper

Usage:
    pytest tests/unit/core/commands/test_motet_state_helper.py -q

Notes:
    - The context wraps the injected client in the portal facade; with no
      command portal open it delegates to the sync client, which is the
      path these tests take.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from motet.core.commands.context import MotetContext
from motet.core.commands.context.state import (
    DEFAULT_CONVERSATION_TTL_SECONDS,

    running_bundle_tool,
)
from motet_sdk.bundle_types import namespace_of
from motet.core.records import change_log
from tests.fixtures.memory_redis import MemoryRedis


def _context(redis: MemoryRedis, **overrides: str) -> MotetContext:
    fields = {
        "tenant_id": "acme",
        "project_id": "sales",
        "principal_id": "user-1",
        "conversation_id": "conv-1",
        "bundle_id": "plan-mode",
    }
    fields.update(overrides)
    fields.setdefault("namespace", fields["bundle_id"])  # each test bundle's namespace is its name
    return MotetContext(redis=redis, task_id="t1", command_id="c1", **fields)


def _held(redis: MemoryRedis, key: str) -> Any:
    """The value Valkey holds at ``key``, opened: it is stored sealed under the tenant's key."""
    from motet.core.security.encrypted_payload_store import IsolationContext, get_sync_encrypted_payload_store

    raw = json.loads(redis.get(key))
    assert set(raw) == {"_envelope", "tenant_id"}
    return get_sync_encrypted_payload_store("bundle_state").decrypt_json(
        key=key, data=raw, isolation=IsolationContext(tenant_id="acme"), context="bundle_state")


def _changes(redis: MemoryRedis) -> List[Dict[str, str]]:
    return [fields for _id, fields in redis.xrange(change_log.stream_key("acme"))]


def test_each_scope_builds_its_own_key() -> None:
    redis = MemoryRedis()
    state = _context(redis).state

    state.set("k", 1, scope="namespace")
    state.set("k", 2)  # project is the default
    state.set("k", 3, scope="user")
    state.set("k", 4, scope="conversation")

    assert _held(redis, "acme:bundle_state:plan-mode:b:k") == 1
    assert _held(redis, "acme:bundle_state:plan-mode:p:sales:k") == 2
    assert _held(redis, "acme:bundle_state:plan-mode:u:sales:user-1:k") == 3
    assert _held(redis, "acme:bundle_state:plan-mode:c:conv-1:k") == 4
    assert [state.get("k", scope=s) for s in ("namespace", "project", "user", "conversation")] == [1, 2, 3, 4]


def test_values_round_trip_as_json_and_absence_is_none() -> None:
    state = _context(MemoryRedis()).state
    value = {"steps": [1, 2, {"done": True}], "title": "plan", "note": None}

    state.set("plan", value)

    assert state.get("plan") == value
    assert state.get("missing") is None


def test_a_value_that_is_not_json_is_refused() -> None:
    state = _context(MemoryRedis()).state

    with pytest.raises(TypeError, match="JSON-serializable"):
        state.set("k", object())


def test_state_is_separate_per_project_user_conversation_and_bundle() -> None:
    redis = MemoryRedis()
    _context(redis).state.set("k", "mine")
    _context(redis).state.set("k", "mine", scope="user")
    _context(redis).state.set("k", "mine", scope="conversation")

    assert _context(redis, project_id="support").state.get("k") is None
    assert _context(redis, principal_id="user-2").state.get("k", scope="user") is None
    assert _context(redis, conversation_id="conv-2").state.get("k", scope="conversation") is None
    assert _context(redis, bundle_id="roundtable").state.get("k") is None
    assert _context(redis, tenant_id="globex").state.get("k") is None
    # The bundle scope is shared by the tenant's projects.
    _context(redis).state.set("shared", 1, scope="namespace")
    assert _context(redis, project_id="support").state.get("shared", scope="namespace") == 1


def test_an_id_with_a_colon_cannot_reach_another_scope_instance() -> None:
    redis = MemoryRedis()
    _context(redis, project_id="a", principal_id="b:c").state.set("k", 1, scope="user")

    assert _context(redis, project_id="a:b", principal_id="c").state.get("k", scope="user") is None
    assert _held(redis, "acme:bundle_state:plan-mode:u:a:b%3Ac:k") == 1


def test_ttl_expires_the_value() -> None:
    redis = MemoryRedis()
    state = _context(redis).state

    state.set("k", 1, ttl_seconds=60)

    assert 0 < redis.ttl("acme:bundle_state:plan-mode:p:sales:k") <= 60
    with pytest.raises(ValueError, match="positive"):
        state.set("k", 1, ttl_seconds=0)


def test_conversation_state_always_expires_with_its_key_set() -> None:
    redis = MemoryRedis()
    state = _context(redis).state
    index = "acme:bundle_state:plan-mode:i:c:conv-1"

    state.set("a", 1, scope="conversation")
    assert 0 < redis.ttl("acme:bundle_state:plan-mode:c:conv-1:a") <= DEFAULT_CONVERSATION_TTL_SECONDS
    assert 0 < redis.ttl(index) <= DEFAULT_CONVERSATION_TTL_SECONDS

    # A shorter-lived key does not shorten the key set.
    state.set("b", 2, ttl_seconds=60, scope="conversation")
    assert redis.ttl(index) > 60

    # A longer-lived key extends it.
    longer = DEFAULT_CONVERSATION_TTL_SECONDS * 2
    state.set("c", 3, ttl_seconds=longer, scope="conversation")
    assert redis.ttl(index) > DEFAULT_CONVERSATION_TTL_SECONDS


def test_keys_lists_by_prefix_and_drops_expired_names() -> None:
    redis = MemoryRedis()
    state = _context(redis).state
    for name in ("docs:a", "docs:b", "issues:1"):
        state.set(name, 1, scope="namespace")

    assert state.keys(scope="namespace") == ["docs:a", "docs:b", "issues:1"]
    assert state.keys(prefix="docs:", scope="namespace") == ["docs:a", "docs:b"]
    assert state.keys(prefix="none", scope="namespace") == []
    assert state.keys() == []  # another scope

    # A value that expired leaves its name in the key set until keys() reads it.
    redis.delete("acme:bundle_state:plan-mode:b:docs:a")
    assert state.keys(prefix="docs:", scope="namespace") == ["docs:b"]
    assert redis.smembers("acme:bundle_state:plan-mode:i:b") == {"docs:b", "issues:1"}


def test_delete_removes_the_value_and_its_name() -> None:
    redis = MemoryRedis()
    state = _context(redis).state
    state.set("k", 1)

    assert state.delete("k") is True
    assert state.delete("k") is False
    assert state.get("k") is None
    assert state.keys() == []


def test_if_absent_stores_once_until_the_value_is_gone() -> None:
    redis = MemoryRedis()
    state = _context(redis).state

    assert state.set("claim", "first", ttl_seconds=60, scope="namespace", if_absent=True) is True
    assert state.set("claim", "second", ttl_seconds=60, scope="namespace", if_absent=True) is False
    assert state.get("claim", scope="namespace") == "first"
    # Another Motet's call meets the same claim in the bundle scope.
    other = _context(redis, project_id="support").state
    assert other.set("claim", "third", scope="namespace", if_absent=True) is False

    assert state.delete("claim", scope="namespace") is True
    assert other.set("claim", "third", scope="namespace", if_absent=True) is True
    assert state.set("plain", 1) is True


def test_a_scope_whose_id_is_missing_raises() -> None:
    redis = MemoryRedis()

    with pytest.raises(ValueError, match="conversation_id"):
        _context(redis, conversation_id="").state.set("k", 1, scope="conversation")
    with pytest.raises(ValueError, match="principal_id"):
        _context(redis, principal_id="").state.get("k", scope="user")
    with pytest.raises(ValueError, match="unknown state scope"):
        _context(redis).state.get("k", scope="tenant")


def test_keys_are_checked() -> None:
    state = _context(MemoryRedis()).state

    with pytest.raises(ValueError, match="non-empty"):
        state.set("", 1)
    with pytest.raises(ValueError, match="at most"):
        state.get("k" * 513)


def test_code_outside_a_bundle_has_no_state() -> None:
    with pytest.raises(RuntimeError, match="belongs to a bundle"):
        _context(MemoryRedis(), bundle_id="").state.get("k")


def test_a_context_without_redis_raises() -> None:
    motet = MotetContext(tenant_id="acme", project_id="sales", bundle_id="plan-mode", namespace="plan-mode")

    with pytest.raises(RuntimeError, match="Redis client"):
        motet.state.get("k")


def test_a_tool_reads_its_own_bundles_state() -> None:
    redis = MemoryRedis()
    # A tool runs inside core.tool_execution: the command's bundle is core.
    motet = _context(redis, bundle_id="core")

    with running_bundle_tool("roundtable-tools", namespace_of("roundtable.transcript")):
        motet.state.set("k", "tool")
        with running_bundle_tool("plan-mode-tools", namespace_of("plan-mode.get_plan")):
            motet.state.set("k", "nested")
        assert motet.state.get("k") == "tool"

    assert _held(redis, "acme:bundle_state:roundtable:p:sales:k") == "tool"
    assert _held(redis, "acme:bundle_state:plan-mode:p:sales:k") == "nested"
    assert motet.state.get("k") is None  # back to the command's bundle


def test_a_core_or_admin_tool_runs_as_the_command() -> None:
    redis = MemoryRedis()
    motet = _context(redis, bundle_id="roundtable")

    for name in ("core.web_search", "motet_admin.get_worker_summary", "mcp.github.list_issues"):
        with running_bundle_tool(None, namespace_of(name)):
            motet.state.set("k", name)

    assert _held(redis, "acme:bundle_state:roundtable:p:sales:k") == "mcp.github.list_issues"


def test_a_value_over_256_kb_is_refused() -> None:
    state = _context(MemoryRedis()).state

    with pytest.raises(ValueError, match="at most 262144 bytes"):
        state.set("big", "x" * (256 * 1024))
    assert state.set("fits", "x" * (256 * 1024 - 2)) is True


def test_a_write_logs_its_sealed_value_and_its_key_set_entry() -> None:
    redis = MemoryRedis()
    state = _context(redis).state

    state.set("plan", {"step": 1}, ttl_seconds=60)
    value, member = _changes(redis)
    sealed = redis.get("acme:bundle_state:plan-mode:p:sales:plan")
    assert (value["kind"], value["family"], value["key"]) == ("string", "bundle_state", "bundle_state:plan-mode:p:sales:plan")
    assert json.loads(value["value"]) == sealed and "step" not in value["value"]  # sealed in the log too
    assert value["expires_at"] and member["expires_at"]
    assert (member["kind"], member["key"], member["member"]) == ("member", "bundle_state:plan-mode:i:p:sales", "plan")

    state.delete("plan")
    gone, forgotten = _changes(redis)[-2:]
    assert (gone["op"], gone["kind"], forgotten["op"], forgotten["member"]) == ("delete", "string", "delete", "plan")


def test_a_claim_is_logged_only_when_it_is_held() -> None:
    redis = MemoryRedis()
    state = _context(redis).state

    assert state.set("claim", "first", ttl_seconds=60, scope="namespace", if_absent=True) is True
    assert len(_changes(redis)) == 2
    assert state.set("claim", "second", ttl_seconds=60, scope="namespace", if_absent=True) is False
    assert len(_changes(redis)) == 2  # a refused claim changes nothing


def test_keys_logs_the_names_it_drops() -> None:
    redis = MemoryRedis()
    state = _context(redis).state
    state.set("a", 1, scope="namespace")
    redis.delete("acme:bundle_state:plan-mode:b:a")  # expired

    assert state.keys(scope="namespace") == []
    forgotten = _changes(redis)[-1]
    assert (forgotten["op"], forgotten["kind"], forgotten["member"]) == ("delete", "member", "a")
