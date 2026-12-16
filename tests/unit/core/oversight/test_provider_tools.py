"""
Motet - Provider tools setting tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    Whether agents may use the model provider's own tools
    (``motet.core.oversight.provider_tools``):

    - denied with no setting; the most specific setting wins; a change
      writes its Audit row first and reaches the projection;
    - allowed, the tool policy still applies by name (a rule that denies or
      puts a provider tool behind approval keeps it off the request); an
      unreadable policy attaches nothing;
    - the model command attaches the provider's search only where allowed;
    - the calls a provider ran are found in either report shape, once each,
      named ``<provider>.<tool>``, checked flag only (never blocked: they
      ran) and written to the action record where it is on;
    - the members' notice says when agents use the provider's tools.

Dependencies:
    - pytest; tests.fixtures (MemoryRedis, KeyService, memory records)
    - motet.core.oversight (provider_tools, checks, action_record, tool_policy)

Usage:
    pytest tests/unit/core/oversight/test_provider_tools.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from motet.core.activity import record
from motet.core.oversight import action_record, checks, provider_tools, tool_policy
from motet.core.oversight.provider_tools import ProviderToolMode
from motet.core.oversight.tool_policy import Effect
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

AWS = "AKIAIOSFODNN7EXAMPLE"
SEARCH = ["anthropic.web_search"]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> MemoryRedis:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    monkeypatch.setattr(action_record, "_redis", lambda: client)
    monkeypatch.setattr(tool_policy, "_redis", lambda: client)
    monkeypatch.setattr(checks, "_client", lambda: client)
    monkeypatch.setattr(record, "_client", lambda: client)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr("motet.core.workers.core_events.publish_core_event", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope, strict=False: None)
    memory_records["tenant"].seed("acme", "research")
    action_record.forget_cache()
    tool_policy.forget_cache()
    return client


def _motet(**extra: Any) -> SimpleNamespace:
    base = dict(tenant_id="acme", project_id="default", principal_id="ada", conversation_id="c-1", task_id="t-1",
                command_id="cmd-1", replaying=False)
    base.update(extra)
    return SimpleNamespace(**base)


def _allowed(**scope: str) -> List[str]:
    action_record.forget_cache()
    tool_policy.forget_cache()
    return provider_tools.allowed_provider_tools("acme", scope.get("project_id", "default"),
                                                 scope.get("agent_id", "core.default"), SEARCH)


def test_denied_until_allowed_and_the_most_specific_setting_wins(redis: MemoryRedis) -> None:
    assert _allowed() == []
    provider_tools.put_setting("acme", mode=ProviderToolMode.ALLOWED, actor="admin")
    assert _allowed() == SEARCH
    provider_tools.put_setting("acme", mode=ProviderToolMode.DENIED, actor="admin", project_id="research")
    assert _allowed(project_id="research") == [] and _allowed() == SEARCH
    provider_tools.put_setting("acme", mode=ProviderToolMode.ALLOWED, actor="admin", project_id="research",
                               agent_id="sales.bot")
    assert _allowed(project_id="research", agent_id="sales.bot") == SEARCH


def test_allowed_tools_still_pass_the_tool_policy_by_name(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    provider_tools.put_setting("acme", mode=ProviderToolMode.ALLOWED, actor="admin")
    tool_policy.add_rule("acme", tool="anthropic.*", effect=Effect.APPROVE, actor="admin")
    assert _allowed() == []  # a provider tool cannot wait for an approval: it is not attached

    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(tool_policy, "tenant_rules", _down)
    assert _allowed() == []


def test_the_model_command_attaches_the_providers_search_only_where_allowed(redis: MemoryRedis) -> None:
    from motet.core.commands.builtin.model import _apply_builtin_tools

    def apply() -> Any:
        action_record.forget_cache()
        with patch("motet.core.commands.builtin.model._resolve_builtin_tools_policy", return_value=([], SEARCH, True)):
            return _apply_builtin_tools(provider="anthropic", model_name="claude", canonical_tools=None,
                                        cfg=MagicMock(), route_override=None, adapter=MagicMock(),
                                        adapter_name="anthropic:messages", spec=MagicMock(), tenant_id="acme",
                                        project_id="default", agent_id="core.default")

    merged, enabled, _, _ = apply()
    assert merged == [] and enabled is False
    provider_tools.put_setting("acme", mode=ProviderToolMode.ALLOWED, actor="admin")
    merged, enabled, names, _ = apply()
    assert [t.name for t in merged] == ["web_search"] and enabled is True and names == ["web_search"]


def test_provider_calls_are_found_in_either_shape_once_each() -> None:
    calls = provider_tools.provider_calls_from(
        [{"call_id": "s1", "tool_name": "web_search", "kind": "provider", "arguments_json": json.dumps({"query": "x"})},
         {"call_id": "t1", "tool_name": "core.current_time", "arguments": {}}],
        [{"call_id": "s1", "tool_name": "anthropic.web_search", "arguments": {"id": "s1"}},
         {"call_id": None, "tool_name": "openai.web_search",
          "arguments": {"id": "ws_2", "type": "web_search_call", "action": {"query": "y"}}}])
    assert [(c["call_id"], c["tool_name"]) for c in calls] == [("s1", "web_search"), ("ws_2", "openai.web_search")]
    assert calls[0]["arguments"] == {"query": "x"}


def test_a_provider_run_call_is_flagged_never_blocked_and_recorded(redis: MemoryRedis) -> None:
    from motet.core.activity import store

    checks.put_setting("acme", check=checks.Check.SECRETS, mode=checks.Mode.BLOCK, actor="admin")
    action_record.add_scope("acme", actor="admin")
    action_record.forget_cache()
    provider_tools.observe_provider_tools(_motet(), [{"call_id": "s1", "tool_name": "anthropic.web_search",
                                                      "arguments": {"query": f"what is {AWS}"}}],
                                          [{"url": "https://docs.aws.amazon.com", "title": "AWS"}])
    (hit,) = [{k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
               for k, v in f.items()} for _i, f in redis.xrange(checks.stream_key("acme"))]
    assert (hit["verdict"], hit["tool_name"], hit["location"]) == ("flag", "anthropic.web_search", "tool_arguments")
    (raw,) = redis.xrange(record.stream_key("acme"))
    fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
              for k, v in raw[1].items()}
    row = store.row_from_activity_event(raw[0], fields)
    assert row is not None and (row["command_type"], row["tool_name"], row["target"]) == \
        ("provider_tool", "anthropic.web_search", "anthropic")
    row["sealed"] = json.loads(row["sealed"])
    content = store.open_entry(row)
    assert content["data"]["parameters"] == {"query": f"what is {AWS}"}
    assert content["outcome"] == {"citations": [{"url": "https://docs.aws.amazon.com", "title": "AWS"}]}


def test_the_notice_names_provider_tools_where_allowed(redis: MemoryRedis) -> None:
    assert provider_tools.provider_tools_notice("acme", "default") is None
    provider_tools.put_setting("acme", mode=ProviderToolMode.ALLOWED, actor="admin", agent_id="sales.bot")
    notice = provider_tools.provider_tools_notice("acme", "default")
    assert notice is not None and "cannot wait for approval or be blocked" in notice
