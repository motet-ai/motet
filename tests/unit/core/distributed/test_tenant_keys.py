"""
Motet - Tenant Redis Key Helper Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    Unit tests for tenant-prefixed Redis keys: ``tenant_key`` /
    ``tenant_or_platform_key``, shared ``motet:`` product keys, the AAD logical
    key, the tenant EventBus channel, task stream / control / live keys,
    named streams kept under ``{tid}:stream:`` (``task_stream_key``),
    reserved and unusable tenant ids, the tenant-scoped family list, vault
    KEK and platform vault rows, command key scans, and tenant-prefixed MCP
    I/O streams (``{tid}:mcp:{manager}:mcp-…``).

Dependencies:
    - pytest
    - motet.core.distributed.tenant_keys

Usage:
    pytest tests/unit/core/distributed/test_tenant_keys.py -q
"""

from __future__ import annotations

import pytest

from motet.core.distributed.tenant_keys import (
    is_task_response_stream,
    task_stream_key,
    TENANT_SCOPED_PREFIXES,
    command_id_from_cmd_key,
    is_reserved_tenant_id,
    is_usable_tenant_id,
    command_key,
    tenant_or_platform_key,
    product_key,
    event_bus_channel,
    EVENT_BUS_LOGICAL_CHANNEL,
    EVENT_BUS_PSUBSCRIBE_PATTERN,
    task_control_key,
    task_live_key,
    task_response_stream,
    task_response_stream_for,
    task_waiters_key,
    tasks_live_index_key,
    stable_aad_logical_key,
    strip_tenant_prefix,
    tenant_key,
)


def test_tenant_key_prefixes_live_logicals_and_is_idempotent() -> None:
    assert tenant_key("acme", "conv:default:p1") == "acme:conv:default:p1"
    assert tenant_key("acme", "acme:conv:default:p1") == "acme:conv:default:p1"
    assert tenant_key("acme", "cmd:meta:abc") == "acme:cmd:meta:abc"
    assert tenant_key("acme", "model_profiles:default") == "acme:model_profiles:default"
    assert tenant_key("acme", "tenant:meta") == "acme:tenant:meta"
    assert tenant_key("acme", "tenant:motet:prod") == "acme:tenant:motet:prod"
    assert tenant_key("acme", "openai_compat:response:r1") == "acme:openai_compat:response:r1"
    assert tenant_key("acme", "auth:service_account:sa_1") == "acme:auth:service_account:sa_1"
    assert tenant_key("acme", "vault:credential:encryption:tenant:acme") == (
        "acme:vault:credential:encryption:tenant:acme"
    )


def test_tenant_key_rejects_empty() -> None:
    with pytest.raises(ValueError, match="tenant_id"):
        tenant_key("", "conv:default:p")
    with pytest.raises(ValueError, match="logical_key"):
        tenant_key("acme", "")


def test_tenant_key_write_shape() -> None:
    assert tenant_key("t1", "conv:f1:p1") == "t1:conv:f1:p1"
    assert tenant_key("t1", "cmd:meta:abc") == "t1:cmd:meta:abc"
    assert tenant_key("t1", "vault:credential:foo") == "t1:vault:credential:foo"
    assert tenant_key("t1", "tenant:meta") == "t1:tenant:meta"


def test_strip_tenant_prefix() -> None:
    assert strip_tenant_prefix("t1", "t1:mem:default:abc") == "mem:default:abc"
    assert strip_tenant_prefix("t1", "mem:default:abc") == "mem:default:abc"


def test_the_aad_binds_the_key_without_its_tenant() -> None:
    assert stable_aad_logical_key("t1:mem:default:abc", "t1") == "mem:default:abc"
    assert stable_aad_logical_key("acme:art:123", "acme") == "art:123"


def test_product_key() -> None:
    assert product_key("events:channel") == "motet:events:channel"
    assert product_key("motet:events:channel") == "motet:events:channel"
    assert product_key("tenant:index") == "motet:tenant:index"
    assert product_key("function_discovery:manifest") == "motet:function_discovery:manifest"
    assert product_key("surface:index") == "motet:surface:index"
    assert product_key("auth:check:ping") == "motet:auth:check:ping"


def test_event_bus_channel() -> None:
    assert EVENT_BUS_LOGICAL_CHANNEL == "events:channel"
    assert EVENT_BUS_PSUBSCRIBE_PATTERN == "*:events:channel"
    assert event_bus_channel("acme") == "acme:events:channel"
    assert event_bus_channel("  acme  ") == "acme:events:channel"
    assert event_bus_channel(None) == "motet:events:channel"
    assert event_bus_channel("") == "motet:events:channel"
    assert event_bus_channel("motet") == "motet:events:channel"
    assert event_bus_channel("default") == "default:events:channel"
    assert event_bus_channel("motet-global") == "motet-global:events:channel"
    # The shared MCP discovery identity is the platform's own: its events go on the platform channel, which the
    # gateway places on the platform plane.
    assert event_bus_channel("discovery-tenant") == "motet:events:channel"


def test_task_key_helpers() -> None:
    assert task_response_stream("acme", "t-1") == "acme:task:t-1:response"
    assert task_response_stream("acme", "t-1", loop_id="loop-a") == (
        "acme:task:t-1:response:loop-a"
    )
    for missing in (None, "", "motet"):
        with pytest.raises(ValueError, match="needs a tenant"):
            task_response_stream(missing, "t-1")
    assert task_control_key("acme", "scope-1") == "acme:task:control:scope-1"
    with pytest.raises(ValueError, match="needs a tenant"):
        task_control_key(None, "scope-1")
    assert task_waiters_key("acme", "scope-1") == "acme:task:waiters:scope-1"
    assert task_live_key("acme", "t-1") == "acme:task:live:t-1"
    assert tasks_live_index_key("acme", "u1") == "acme:tasks:live:u1"
    for no_tenant in (None, ""):
        with pytest.raises(ValueError, match="needs a tenant"):
            tasks_live_index_key(no_tenant, "u1")
    assert is_task_response_stream("acme", "task:t-1:response")
    assert is_task_response_stream("acme", "acme:task:t-1:response")
    assert is_task_response_stream("acme", "acme:task:t-1:response:loop-a")
    assert not is_task_response_stream("acme", "cmd:meta:abc")
    assert not is_task_response_stream("acme", "acme:task:control:scope-1")
    with pytest.raises(ValueError, match="task_id"):
        task_response_stream("acme", "")


def test_a_named_stream_never_reaches_the_tenants_data_keys() -> None:
    # A stream write is XADD + trim + EXPIRE: a caller's name stays a task stream or goes under stream:.
    assert task_stream_key("acme", "task:t-1:response") == "acme:task:t-1:response"
    assert task_stream_key("acme", "acme:task:t-1:response:loop-a") == "acme:task:t-1:response:loop-a"
    assert task_stream_key("acme", "sales:t-1:events") == "acme:stream:sales:t-1:events"
    assert task_stream_key("acme", "acme:sales:t-1:events") == "acme:stream:sales:t-1:events"
    assert task_stream_key("acme", "acme:stream:sales:t-1:events") == "acme:stream:sales:t-1:events"
    for data_key in ("memory:summary_due", "acme:conversation:c1", "mem:fact:f1", "cmd:outcome:x",
                     "task:control:scope-1", "task:waiters:scope-1", "task:live:t-1"):
        assert task_stream_key("acme", data_key).startswith("acme:stream:"), data_key
    with pytest.raises(ValueError, match="needs a tenant"):
        task_stream_key(None, "sales:t-1:events")


def test_task_response_stream_for_ignores_mock_stream_key() -> None:
    class _Ctx:
        stream_key = object()
        tenant_id = "acme"
        task_id = "t-1"

    assert task_response_stream_for(_Ctx()) == "acme:task:t-1:response"

    class _Bare:
        task_id = "t-1"

    with pytest.raises(ValueError, match="needs a tenant"):
        task_response_stream_for(_Bare())

    class _Explicit:
        stream_key = "custom:stream"
        tenant_id = "acme"
        task_id = "t-1"

    assert task_response_stream_for(_Explicit()) == "custom:stream"


def test_tenant_scoped_prefix_set() -> None:
    assert "imf:conv:" not in TENANT_SCOPED_PREFIXES
    assert "imf:vault:" not in TENANT_SCOPED_PREFIXES
    assert "mem:" in TENANT_SCOPED_PREFIXES
    assert "memvec:" in TENANT_SCOPED_PREFIXES
    assert "cmd:meta:" in TENANT_SCOPED_PREFIXES
    assert "cmd:outcome:" in TENANT_SCOPED_PREFIXES
    assert "budget:" in TENANT_SCOPED_PREFIXES
    assert "art:" in TENANT_SCOPED_PREFIXES
    assert "vault:" in TENANT_SCOPED_PREFIXES
    assert "model_profiles:" in TENANT_SCOPED_PREFIXES
    assert "openai_compat:" in TENANT_SCOPED_PREFIXES
    assert "events:" in TENANT_SCOPED_PREFIXES
    assert "task:" in TENANT_SCOPED_PREFIXES
    assert "stream:" in TENANT_SCOPED_PREFIXES
    assert "tasks:live:" in TENANT_SCOPED_PREFIXES
    assert "user_wf:" in TENANT_SCOPED_PREFIXES
    assert "mcp:" in TENANT_SCOPED_PREFIXES
    assert "user_workflow:" not in TENANT_SCOPED_PREFIXES
    assert "user_workflows:" not in TENANT_SCOPED_PREFIXES


def test_usable_tenant_id_rejects_sentinels() -> None:
    assert is_usable_tenant_id("demo")
    assert is_usable_tenant_id("tenant-a")
    assert is_usable_tenant_id("motet-global")
    assert not is_reserved_tenant_id("motet-global")
    assert is_usable_tenant_id("platform")
    assert not is_reserved_tenant_id("platform")
    assert is_reserved_tenant_id("motet")
    assert is_reserved_tenant_id("imf")
    assert is_reserved_tenant_id("worker")
    assert is_reserved_tenant_id("mcp")
    assert not is_usable_tenant_id("motet")
    assert not is_usable_tenant_id("IMF")
    assert not is_usable_tenant_id(None)
    assert not is_usable_tenant_id("")
    assert not is_usable_tenant_id("None")
    assert not is_usable_tenant_id("none")
    assert not is_usable_tenant_id("null")
    assert not is_usable_tenant_id("<MagicMock id='123'>")
    assert not is_usable_tenant_id("encryption:tenant:<MagicMock>")


def test_command_id_from_cmd_keys() -> None:
    assert command_id_from_cmd_key("cmd:meta:abc-123") == "abc-123"
    assert command_id_from_cmd_key("platform:cmd:meta:abc-123") == "abc-123"
    assert command_id_from_cmd_key(b"acme:cmd:data:abc-123", kind="data") == "abc-123"
    assert command_id_from_cmd_key("acme:conv:default:p1") == ""


def test_tenant_or_platform_key_and_family_scan() -> None:
    assert tenant_or_platform_key("", "art:abc") == "platform:art:abc"
    assert tenant_or_platform_key(None, "art:abc") == "platform:art:abc"
    assert tenant_or_platform_key("acme", "art:abc") == "acme:art:abc"
    assert command_key(None, "outcome", "c1") == "platform:cmd:outcome:c1"
    assert command_key("acme", "outcome", "c1") == "acme:cmd:outcome:c1"


def test_mcp_io_stream_physical_key_matches_tenant_glob() -> None:
    """Issue #235: tenant-prefixed MCP I/O keys sit inside ~{tid}:*."""
    from fnmatch import fnmatch

    from motet.core.mcp.protocol import (
        StreamType,
        Visibility,
        generate_stream_name,
    )

    acme = generate_stream_name(
        "weather",
        Visibility.PROJECT,
        "weather:acme:production",
        StreamType.REQUESTS,
        routing_prefix="mcp-local-default",
    )
    other = generate_stream_name(
        "weather",
        Visibility.PROJECT,
        "weather:other:production",
        StreamType.REQUESTS,
        routing_prefix="mcp-local-default",
    )
    assert acme == "acme:mcp:mcp-local-default:mcp-weather-project-acme:production-requests"
    assert fnmatch(acme, "acme:*")
    assert not fnmatch(other, "acme:*")
    assert is_reserved_tenant_id("mcp")
    assert not is_usable_tenant_id("mcp")


def test_platform_shared_credential() -> None:
    from motet.core.distributed.tenant_keys import is_platform_shared_credential

    assert is_platform_shared_credential("openai_api_key")
    assert is_platform_shared_credential("github_personal_token")
    assert is_platform_shared_credential("system_config")
    assert not is_platform_shared_credential("encryption:tenant:demo")
    assert not is_platform_shared_credential("custom_api")
    assert not is_platform_shared_credential("platform:user_grant_key")


def test_normalize_tenant_id_is_the_one_spelling() -> None:
    from motet.core.distributed.tenant_keys import normalize_tenant_id, tenant_key

    assert normalize_tenant_id(" Acme ") == "acme"
    assert normalize_tenant_id("acme") == "acme"
    assert normalize_tenant_id(None) == ""
    assert normalize_tenant_id("") == ""
    # Keys and channels built from either spelling are the same key.
    assert tenant_key(" Acme ", "conv:x") == tenant_key("acme", "conv:x") == "acme:conv:x"
    assert event_bus_channel("ACME") == event_bus_channel("acme")
    assert tenant_or_platform_key("Acme", "task:t") == "acme:task:t"
