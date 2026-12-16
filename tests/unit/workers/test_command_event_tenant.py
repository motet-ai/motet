"""
Motet - Command event tenant tests: a command publishes as its own tenant

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    ``motet.publish_event`` / ``motet.events.publish`` through the real
    ``EventBus``: on the platform worker, which runs commands for several tenants, an event that
    names another tenant is refused and never reaches that tenant's
    channel; an event that names no tenant goes to the command's tenant
    channel; a seat still speaks only on its home channel. Covers runtime
    command code and bundle code (a manifest that declares ``events:
    publish``).

Dependencies:
    - motet.core.commands.context: MotetContext.publish_event
    - motet.core.workers.events: EventBus (channel choice, seat override)

Usage:
    pytest tests/unit/workers/test_command_event_tenant.py -q
"""

from __future__ import annotations

from typing import List, Optional

import pytest

from motet.core.commands.context import MotetContext
from motet.core.workers.events import EventBus

pytestmark = pytest.mark.unit


class _Redis:
    def __init__(self) -> None:
        self.published: List[str] = []
        self.appended: List[str] = []

    def publish(self, channel: str, payload: str) -> int:
        self.published.append(channel)
        return 1

    def xadd(self, key: str, fields: dict, **_kw: object) -> str:
        self.appended.append(key)
        return "1-0"

    def pipeline(self, transaction: bool = True) -> "_Pipe":
        return _Pipe(self)


class _Pipe:
    """Runs each call at once; ``execute`` returns nothing more."""

    def __init__(self, redis: _Redis) -> None:
        self._redis = redis

    def publish(self, channel: str, payload: str) -> "_Pipe":
        self._redis.publish(channel, payload)
        return self

    def xadd(self, key: str, fields: dict, **kw: object) -> "_Pipe":
        self._redis.xadd(key, fields, **kw)
        return self

    def execute(self) -> list:
        return []


@pytest.fixture()
def bus(monkeypatch: pytest.MonkeyPatch) -> EventBus:
    monkeypatch.setattr("motet.core.workers.events.portal_redis_call", lambda op, **kw: op(kw["sync_client"]))
    event_bus = EventBus()
    event_bus._redis = _Redis()
    return event_bus


@pytest.fixture()
def platform_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform worker: it serves the whole fleet."""
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")


@pytest.fixture(autouse=True)
def _sales_may_publish(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Bundle ``sales`` declares ``events: publish``."""
    from motet.core.bundles import bundle_reload, permissions

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    (tmp_path / "sales").mkdir()
    (tmp_path / "sales" / "manifest.yaml").write_text(
        "format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1.0.0'\npermissions:\n  events: publish\n"
    )
    permissions._declared_cache.clear()


def _context(bus: EventBus, tenant_id: str = "acme", bundle_id: Optional[str] = "sales") -> MotetContext:
    return MotetContext(
        worker_context={"event_bus": bus},
        task_id="t1", command_id="c1", tenant_id=tenant_id, project_id="default",
        principal_id="user-1", conversation_id="conv-1", bundle_id=bundle_id,
    )


@pytest.mark.parametrize("bundle_id", ["sales", None])
@pytest.mark.parametrize("event", [
    {"kind": "order_placed", "data": {"tenant_id": "globex"}},
    {"kind": "order_placed", "tenant_id": "globex"},
    {"kind": "order_placed", "tenant_id": "globex", "data": {"id": 1}},
])
def test_on_the_platform_worker_an_event_naming_another_tenant_never_reaches_its_channel(
    bus: EventBus, platform_worker: None, bundle_id: Optional[str], event: dict,
) -> None:
    motet = _context(bus, bundle_id=bundle_id)

    with pytest.raises(PermissionError, match="publishes as tenant 'acme'.*names tenant 'globex'"):
        motet.events.publish(event)
    with pytest.raises(PermissionError):
        motet.publish_event(event)

    assert bus._redis.published == []
    assert "globex:events:channel" not in bus._redis.published


@pytest.mark.parametrize("event", [
    {"kind": "order_placed", "data": {"id": 1}},
    {"kind": "order_placed"},
    {"kind": "order_placed", "data": {"id": 1, "tenant_id": "acme"}},
    {"kind": "order_placed", "data": {"id": 1, "tenant_id": " ACME "}},
])
def test_on_the_platform_worker_an_event_goes_to_the_commands_tenant(bus: EventBus, platform_worker: None, event: dict) -> None:
    motet = _context(bus)
    original = {k: (dict(v) if isinstance(v, dict) else v) for k, v in event.items()}

    motet.events.publish(event)

    assert bus._redis.published == ["acme:events:channel"]
    assert bus._redis.appended == ["acme:events:stream"]  # the bundle's own event can trigger handlers
    assert bus._event_history[-1].data["tenant_id"] == "acme"
    assert event == original  # the caller's event is not changed


def test_runtime_command_events_without_a_tenant_go_to_the_commands_tenant(bus: EventBus, platform_worker: None) -> None:
    """The reasoning and workflow step events runtime code publishes name no tenant."""
    motet = _context(bus, bundle_id=None)

    motet.publish_event({"kind": "reasoning_step", "task_id": "t1", "source": "reasoning", "step": 1})

    assert bus._redis.published == ["acme:events:channel"]


def test_a_command_with_no_tenant_publishes_on_the_platform_channel_and_names_none(bus: EventBus, platform_worker: None) -> None:
    motet = _context(bus, tenant_id="", bundle_id=None)

    motet.publish_event({"kind": "breaker", "data": {}})
    with pytest.raises(PermissionError, match="has no tenant"):
        motet.publish_event({"kind": "breaker", "data": {"tenant_id": "globex"}})

    assert bus._redis.published == ["motet:events:channel"]


def test_a_seat_speaks_only_on_its_home_channel(bus: EventBus, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "acme")
    motet = _context(bus)

    motet.events.publish({"kind": "order_placed", "data": {"id": 1}})
    # Runtime code publishing on the bus directly: the seat keeps its home channel.
    bus.publish({"kind": "mcp.instance_created", "data": {"tenant_id": "discovery-tenant"}})
    with pytest.raises(PermissionError):
        motet.events.publish({"kind": "order_placed", "data": {"tenant_id": "globex"}})

    assert bus._redis.published == ["acme:events:channel", "acme:events:channel"]


def test_the_refusal_comes_before_the_bus_even_without_one() -> None:
    motet = MotetContext(worker_context={}, task_id="t1", command_id="c1", tenant_id="acme",
                         project_id="default", principal_id="user-1", bundle_id="sales")

    with pytest.raises(PermissionError):
        motet.publish_event({"kind": "x", "data": {"tenant_id": "globex"}})
    motet.publish_event({"kind": "x"})  # nowhere to publish; not an error


def test_a_replaying_body_publishes_nothing_and_is_not_refused(bus: EventBus, platform_worker: None,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    motet = _context(bus)
    monkeypatch.setattr(type(motet), "replaying", property(lambda self: True), raising=False)

    motet.publish_event({"kind": "x", "data": {"tenant_id": "globex"}})

    assert bus._redis.published == []
