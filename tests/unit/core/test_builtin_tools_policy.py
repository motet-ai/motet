"""
Motet - Provider Builtin Tools Policy Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    Unit tests for _apply_builtin_tools in the model commands module. Covers the
    explicit "no tools" contract: a caller passing tools=[] (as opposed to
    tools=None) must not receive provider built-in tools (server-side
    web_search), because the merged tool definition silently re-arms tools and
    bills ~2.5k prompt tokens per call on Anthropic. This is the contract the
    adaptive no-tools fast path relies on.

    A request made for a tenant never gets the provider's web search
    attached (it would bypass the tool policy, approvals, machine checks and
    the action record); the agent uses core.web_search, whose own request
    names the unified schema and keeps the provider's search.

Dependencies:
    - pytest: Test framework
    - unittest.mock: Patching of the builtin tools policy resolution

Usage:
    pytest tests/unit/core/test_builtin_tools_policy.py

Notes:
    - _resolve_builtin_tools_policy is patched so tests exercise the merge
      logic without needing adapter capabilities or env-based tool policy.
"""

from unittest.mock import MagicMock, patch

from motet.core.commands.builtin.model import _apply_builtin_tools


def _call(*, request_tools_explicitly_empty: bool, builtin_names, tenant_id=None, canonical_tools=None):
    with patch(
        "motet.core.commands.builtin.model._resolve_builtin_tools_policy",
        return_value=([], builtin_names, True),
    ):
        return _apply_builtin_tools(
            provider="anthropic",
            model_name="claude-opus-4.8",
            canonical_tools=canonical_tools,
            cfg=MagicMock(),
            route_override=None,
            adapter=MagicMock(),
            adapter_name="anthropic:messages",
            spec=MagicMock(),
            request_enable_tools=None,
            request_tools_explicitly_empty=request_tools_explicitly_empty,
            tenant_id=tenant_id,
        )


def test_explicit_empty_tools_suppresses_provider_builtins() -> None:
    """tools=[] means no tools at all — server web_search must not be merged."""
    merged, enabled, names, configured = _call(
        request_tools_explicitly_empty=True,
        builtin_names=["anthropic.web_search"],
    )
    assert merged == []
    assert enabled is False
    assert names == []
    assert configured is False


def test_default_path_still_merges_web_search() -> None:
    """tools=None keeps the ADR-0064 unified web_search merge intact."""
    merged, enabled, names, _configured = _call(
        request_tools_explicitly_empty=False,
        builtin_names=["anthropic.web_search"],
    )
    assert enabled is True
    assert names == ["web_search"]
    assert [getattr(t, "name", None) for t in merged] == ["web_search"]


def test_a_tenants_request_never_gets_the_providers_search() -> None:
    """The agent searches through core.web_search, where the organization's gates see it."""
    merged, enabled, names, _ = _call(request_tools_explicitly_empty=False,
                                      builtin_names=["anthropic.web_search"], tenant_id="acme")
    assert merged == [] and enabled is False and names == []


def test_core_web_search_keeps_the_providers_search_by_naming_it() -> None:
    """core.web_search's own request names the unified schema; it is passed through for a tenant."""
    from motet.core.models.adapters.provider_builtin_tools import get_unified_web_search_schema

    schema = get_unified_web_search_schema()
    merged, _, _, _ = _call(request_tools_explicitly_empty=False, builtin_names=["anthropic.web_search"],
                            tenant_id="acme", canonical_tools=[schema])
    assert [t.name for t in merged] == ["web_search"]
