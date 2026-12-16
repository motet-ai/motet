"""
Motet - Tests: MCP server control and status

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A tenant's disabled MCP servers: kept in a set in its Valkey,
    left out of its installed servers, announced to its running workers on
    the tenant's signal channel, refused a new seat, and their running
    seats marked ended. A server's status is read from what is installed,
    disabled and running. An organization's trust in a server to change
    its tools: off until set, kept across an upgrade, and a change of it
    audited first, its seats ended and its workers told.

Dependencies:
    - tests.fixtures.memory_redis: an in-memory Valkey
    - motet.core.bundles.bundle_registry: packages and installs

Usage:
    pytest tests/unit/core/mcp/test_server_control.py -q
"""

from __future__ import annotations

from typing import Any, List

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import mcp_installs
from motet.core.mcp import server_control, tool_lists
from motet.core.mcp.server_control import seats_ended_at
from tests.fixtures.memory_redis import MemoryRedis

SERVER = {"transport": "stdio", "command": "mcp-weather", "exec_image": f"weather@sha256:{'ab' * 32}"}
TOOLS = [{"name": "forecast", "description": "A forecast.", "inputSchema": {"type": "object"}}]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    mcp_installs._cache.clear()
    catalog = {"type": "mcp", "namespace": "weather", "server": dict(SERVER),
               "server_tools": {"tools": TOOLS, "version": f"v1:sha256:{'ab' * 32}:2"}}
    registry.publish_package(store, owner="platform", name="weather", bundle_version="v1", artifact_bytes=None,
                             catalog=catalog, mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(store, tenant_id="acme", publisher="platform", name="weather", bundle_version="v1")
    mcp_installs.publish_installed(store, "acme")
    return store


@pytest.fixture
def sent(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    signals: List[Any] = []

    def _publish(channel: str, message: str) -> None:
        assert channel == server_control.signals_channel("acme") == "acme:mcp:signals"
        signals.append(message)

    monkeypatch.setattr(redis, "publish", _publish, raising=False)
    return signals


def test_a_disabled_server_leaves_the_installed_servers_and_comes_back_when_enabled(redis: MemoryRedis,
                                                                                    sent: List[Any]) -> None:
    assert "weather" in mcp_installs.installed_mcp_services("acme", fresh=True)
    assert server_control.set_disabled("acme", "weather", True) is True
    assert server_control.disabled_servers("acme") == {"weather"}
    assert mcp_installs.installed_mcp_services("acme", fresh=True) == {}
    assert seats_ended_at("acme", "weather") > 0
    assert sent == ["service_removed:weather"]
    assert server_control.set_disabled("acme", "weather", True) is False  # already disabled
    # The platform's next pass writes the same thing: the set is where the state is kept.
    assert mcp_installs.installed_changes(redis, "acme") == ([], [])
    assert server_control.set_disabled("acme", "weather", False) is True
    assert "weather" in mcp_installs.installed_mcp_services("acme", fresh=True)
    assert sent == ["service_removed:weather", "service_ready:weather"]


def test_a_seat_for_a_disabled_server_is_refused(redis: MemoryRedis, sent: List[Any]) -> None:
    server_control.refuse_disabled("acme", "weather")
    server_control.set_disabled("acme", "weather", True)
    with pytest.raises(server_control.ServerDisabled, match="weather is disabled"):
        server_control.refuse_disabled("acme", "weather")
    server_control.refuse_disabled("globex", "weather")


def test_a_restart_records_the_moment_its_seats_stopped_being_wanted(redis: MemoryRedis, sent: List[Any]) -> None:
    assert seats_ended_at("acme", "weather") == 0.0
    assert server_control.end_seats("acme", "weather", at=1700000000.0) == 1700000000.0
    assert seats_ended_at("acme", "weather") == 1700000000.0
    assert redis.ttl(server_control.seats_end_key("acme", "weather")) <= server_control.SEATS_END_TTL_SECONDS
    assert sent == []  # a restart changes nothing a worker registered


def test_a_servers_status_is_read_from_what_is_installed_and_running(
        redis: MemoryRedis, sent: List[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    running = [SimpleNamespace(service_id="weather", seat_id="mcp_1", owner=""),
               SimpleNamespace(service_id="weather", seat_id="mcp_0", owner=""),
               SimpleNamespace(service_id="other", seat_id="mcp_9", owner="")]
    registry_stub = SimpleNamespace(list=lambda **kw: list(running))
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: registry_stub)
    [row] = server_control.server_statuses("acme")
    assert (row.service_id, row.status, row.instance_ids) == ("weather", "running", ["mcp_0", "mcp_1"])
    assert row.tool_names == ["forecast"] and row.transport == "stdio" and row.healthy
    running.clear()
    assert server_control.server_statuses("acme")[0].status == "not_started"
    server_control.set_disabled("acme", "weather", True)
    [row] = server_control.server_statuses("acme")
    assert (row.status, row.disabled, row.healthy) == ("disabled", True, False)
    assert "manager_id" not in type(row).model_fields and "pids" not in type(row).model_fields


def test_a_sleeping_tenant_has_no_statuses_and_is_not_woken(redis: MemoryRedis, sent: List[Any],
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    import redis as redis_lib

    def _asleep(*a: Any, **k: Any) -> Any:
        raise redis_lib.exceptions.ResponseError("ASLEEP tenant 'acme''s Valkey is asleep")

    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services", _asleep)
    assert server_control.server_statuses("acme") == []

    def _broken(*a: Any, **k: Any) -> Any:
        raise RuntimeError("the registry is unreadable")

    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services", _broken)
    with pytest.raises(RuntimeError, match="unreadable"):
        server_control.server_statuses("acme")


def test_a_call_of_a_disabled_servers_tool_says_it_is_turned_off(redis: MemoryRedis, sent: List[Any]) -> None:
    from motet.core.commands.builtin.tool import _server_is_disabled
    from motet.core.mcp.gallery import disabled_answer

    assert _server_is_disabled("mcp.weather.forecast", "acme") is False
    server_control.set_disabled("acme", "weather", True)
    assert _server_is_disabled("mcp.weather.forecast", "acme") is True
    assert _server_is_disabled("mcp.github.search", "acme") is False
    answer = disabled_answer("mcp.weather.forecast")
    assert answer["status"] == "error" and answer["executed"] is False and "not_installed" not in answer
    assert "turned off" in answer["error"] and "turn it back on" in answer["error"]


# --- the organization's trust in a server to change its tools while it runs ---


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    from motet.core.mcp import tenant_server_admin as admin

    rows: List[Any] = []
    monkeypatch.setattr(admin, "audit", lambda kind, tenant, server, actor, detail: rows.append(
        (kind, tenant, server, actor, detail)))
    return rows


def test_trust_is_off_until_the_organization_turns_it_on_and_an_upgrade_keeps_it(redis: MemoryRedis) -> None:
    assert registry.get_install(redis, "acme", "weather").trust_changes is False
    assert "trust_changes" not in mcp_installs.installed_mcp_services("acme", fresh=True)["weather"]
    assert registry.set_trust_changes(redis, "acme", "weather", True) is True
    assert registry.set_trust_changes(redis, "acme", "weather", True) is False
    assert registry.set_trust_changes(redis, "acme", "nothing", True) is None
    # A newer version, or the same one reviewed again, keeps the organization's choice.
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="weather", bundle_version="v1",
                             tools_off=[])
    assert registry.get_install(redis, "acme", "weather").trust_changes is True


def test_turning_trust_on_or_off_is_audited_tells_the_workers_and_ends_no_seat(
        redis: MemoryRedis, sent: List[Any], audits: List[Any]) -> None:
    from motet.core.mcp import tenant_server_admin as admin
    from motet.core.mcp.tool_lists import service_version, tool_view_key
    from motet.core.mcp.tool_review import TRUST_ALL, review_for_installed

    version = service_version({**SERVER, "bundle_version": "v1"})
    redis.set(tool_view_key("weather", "acme"), '{"version": "%s", "tools": []}' % version)
    tool_lists.store_tool_view("weather", version, [], tenant_id="acme", principal_id="ada")

    assert admin.set_trust_changes("acme", "weather", True, actor="acme-admin") is True

    entry = mcp_installs.installed_mcp_services("acme", fresh=True)["weather"]
    assert entry["trust_changes"] is True and (review_for_installed(entry) or {})["trust"] == TRUST_ALL
    assert [(kind, actor) for kind, _t, _s, actor, _d in audits] == [(admin.AUDIT_TRUST_SET, "acme-admin")]
    assert audits[0][4].endswith(": on")
    # The running server stays: its seat swaps its hold at each worker's next call.
    assert redis.get(server_control.seats_end_key("acme", "weather")) is None
    assert sent == ["service_ready:weather"]
    assert redis.get(tool_view_key("weather", "acme")) is None  # the view kept under the other rule is dropped
    assert not redis.exists(tool_lists.person_views_key("weather", "acme"))  # and each person's

    # Saying the same again changes nothing and writes no row.
    assert admin.set_trust_changes("acme", "weather", True, actor="acme-admin") is False
    assert len(audits) == 1 and sent == ["service_ready:weather"]

    assert admin.set_trust_changes("acme", "weather", False, actor="other-admin") is True
    assert "trust_changes" not in mcp_installs.installed_mcp_services("acme", fresh=True)["weather"]
    assert (audits[1][0], audits[1][3]) == (admin.AUDIT_TRUST_SET, "other-admin") and "off" in audits[1][4]
    assert redis.get(server_control.seats_end_key("acme", "weather")) is None
    assert sent == ["service_ready:weather"] * 2


def test_the_audit_row_comes_first_and_a_server_not_installed_is_refused(
        redis: MemoryRedis, sent: List[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import tenant_server_admin as admin

    def _no_audit(*_args: Any) -> None:
        raise RuntimeError("the audit record is down")

    monkeypatch.setattr(admin, "audit", _no_audit)
    with pytest.raises(RuntimeError, match="audit record"):
        admin.set_trust_changes("acme", "weather", True, actor="acme-admin")
    assert registry.get_install(redis, "acme", "weather").trust_changes is False and sent == []
    with pytest.raises(admin.TenantServerError) as refused:
        admin.set_trust_changes("acme", "nothing", True, actor="acme-admin")
    assert refused.value.status == 404


def test_an_uninstalled_servers_views_go_with_it(redis: MemoryRedis) -> None:
    from motet.core.mcp import tenant_server_admin as admin

    redis.set(tool_lists.tool_view_key("weather", "acme"), '{"version": "v", "tools": []}')
    tool_lists.store_tool_view("weather", "v", [], tenant_id="acme", principal_id="ada")
    tool_lists.store_tool_view("other", "v", [], tenant_id="acme", principal_id="ada")
    admin.clear_tool_views("acme", "weather")
    assert not redis.exists(tool_lists.tool_view_key("weather", "acme"))
    assert not redis.exists(tool_lists.person_views_key("weather", "acme"))
    assert redis.exists(tool_lists.person_views_key("other", "acme"))


def test_a_server_whose_last_start_failed_says_so_until_an_instance_runs_or_it_is_restarted(
        redis: MemoryRedis, sent: List[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.mcp import start_failures

    running: List[Any] = []
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry",
                        lambda: SimpleNamespace(list=lambda **kw: list(running)))
    monkeypatch.setattr("motet.core.security.connection_health.needs_reconnect", lambda tenant_id, **_k: [
        {"server_id": "weather", "principal_id": who} for who in ("ada", "bob", "ada")])
    start_failures.record_failed_start("acme", "weather", "weather:acme:ada", "weather did not start: exit 1")
    [row] = server_control.server_statuses("acme")
    assert (row.status, row.healthy, row.failed_instances, row.last_error) == (
        "failed", False, 1, "weather did not start: exit 1")
    assert row.last_failed_at and row.needs_sign_in == 2
    # Its seat is up, but the server in it is the one that did not start: nothing serves.
    running.append(SimpleNamespace(service_id="weather", seat_id="mcp_0", owner="", instance_key="weather:acme:ada"))
    [row] = server_control.server_statuses("acme")
    assert (row.status, row.healthy, row.instance_count) == ("failed", False, 1)
    # Another person's instance runs: the server runs, and still says one instance did not start.
    running.append(SimpleNamespace(service_id="weather", seat_id="mcp_1", owner="", instance_key="weather:acme:bob"))
    [row] = server_control.server_statuses("acme")
    assert (row.status, row.healthy, row.failed_instances) == ("running", True, 1)
    running.clear()
    server_control.end_seats("acme", "weather")  # a restart: what failed before says nothing about the next start
    [row] = server_control.server_statuses("acme")
    assert (row.status, row.failed_instances, row.last_error) == ("not_started", 0, None)


def test_turning_a_servers_questions_off_is_audited_kept_across_a_review_and_read_by_the_workers(
        redis: MemoryRedis, sent: List[Any], audits: List[Any]) -> None:
    from motet.core.mcp import tenant_server_admin as admin

    assert "questions_off" not in mcp_installs.installed_mcp_services("acme", fresh=True)["weather"]
    assert admin.set_questions("acme", "weather", False, actor="acme-admin") is True
    assert admin.set_questions("acme", "weather", False, actor="acme-admin") is False  # already off: no second row
    assert mcp_installs.installed_mcp_services("acme", fresh=True)["weather"]["questions_off"] is True
    assert len(audits) == 1 and "mcp_server.questions_set" in str(audits[0])
    # A newer version, or the same one reviewed again, keeps the organization's choice.
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="weather", bundle_version="v1",
                             tools_off=[])
    assert registry.get_install(redis, "acme", "weather").questions_off is True
    assert admin.set_questions("acme", "weather", True, actor="acme-admin") is True
    assert "questions_off" not in mcp_installs.installed_mcp_services("acme", fresh=True)["weather"]
    with pytest.raises(admin.TenantServerError):
        admin.set_questions("acme", "nothing", False, actor="acme-admin")


def test_people_who_must_sign_in_again_are_counted_by_the_entry_the_server_uses(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote server's sign-in is the organization's org_<server>: its marks are under that entry, so its count
    reads them there, and the server's own id counts nothing on its own."""
    from types import SimpleNamespace

    remote = {"transport": "remote", "visibility": "user",
              "remote": {"url": "https://mcp.supabase.com/mcp", "auth": "oauth"}}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services",
                        lambda tenant_id, fresh=False: {"supabase": {"config": remote}})
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry",
                        lambda: SimpleNamespace(list=lambda **kw: []))
    monkeypatch.setattr("motet.core.security.connection_health.needs_reconnect", lambda tenant_id, **_k: [
        {"server_id": "org_supabase", "principal_id": "ada"}, {"server_id": "org_supabase", "principal_id": "bob"},
        {"server_id": "supabase", "principal_id": "cy"}])
    [row] = server_control.server_statuses("acme")
    assert (row.service_id, row.needs_sign_in, row.auth_type) == ("supabase", 2, "none")
