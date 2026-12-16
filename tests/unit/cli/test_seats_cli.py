"""
Motet - Seats CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``motet seats``: each verb calls the matching admin endpoint, the
    list and tenant views print one line per seat, and release asks before
    it acts unless told not to. ``release`` takes a seat id (a seat role's
    prefix, the same list as the role table) or a tenant id (``--tenant``
    forces it); ``--include-valkey`` goes with a tenant at keep 0 and the
    command fails unless the answer says the Valkey sleeps.

Dependencies:
    - motet_sdk.cli.seats: the seats_group Click group (list, hosts, get,
      tenant, release, ensure)
    - click.testing.CliRunner: drives the verbs and captures their output
    - api fixture: replaces api_request and get_api_headers with a table of
      canned responses keyed by (method, url) and records every call

Usage:
    pytest tests/unit/cli/test_seats_cli.py -q

Notes:
    - The api fixture returns the call log; assertions read query params and
      JSON bodies from it, so a verb that posts more than it was asked fails.
    - release answers "n" with Aborted and no POST; --yes skips the prompt.
    - _seat builds a registry row with the fields the views print.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.seats import seats_group

API = "http://localhost:8000"


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def _seat(seat_id: str, role: str, **extra: Any) -> Dict[str, Any]:
    return {"seat_id": seat_id, "role": role, "tenant_id": "acme", "state": "running", "observed": "running", "host_id": "fc-host-1", "snapshot_id": f"{role}-1", **extra}


@pytest.fixture()
def api(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []
    responses = {
        ("GET", f"{API}/api/v1/seats"): {"seats": [_seat("core_w1", "worker"), _seat("mcp_1", "mcp_server", service_id="weather"), _seat("workspace_1", "workspace", owner="core_w1")], "count": 3},
        ("GET", f"{API}/api/v1/seats/hosts"): {"hosts": [{"host_id": "fc-host-1", "state": "active", "agent_url": "http://fc:9400", "intended_running": 2, "observation": {"running_seat_ids": ["core_w1"], "vault_mode": "lease", "admission": {"committed_ratio": 1.5}}, "observation_age_seconds": 40, "observation_fresh": True}]},
        ("GET", f"{API}/api/v1/seats/core_w1"): {"seat": _seat("core_w1", "worker")},
        ("GET", f"{API}/api/v1/tenants/acme/seats"): {"tenant_id": "acme", "desired_workers": 2, "ready_workers": ["core_w1"], "idle_ttl_seconds": None, "idle_for_seconds": None, "by_role": {"worker": [_seat("core_w1", "worker")]}},
        ("POST", f"{API}/api/v1/tenants/acme/seats/release"): {"status": "success", "result": {"hibernated": "core_w1"}},
        ("POST", f"{API}/api/v1/tenants/globex/seats/release"): {"status": "success", "result": {
            "valkey": {"status": "refused", "reason": "undrained: 2 entries"}}},
        ("POST", f"{API}/api/v1/tenants/core_odd/seats/release"): {"status": "success", "result": {
            "valkey": {"status": "asleep", "outcome": "hibernated"}}},
        ("POST", f"{API}/api/v1/seats/core_w1/release"): {"seat_id": "core_w1", "outcome": "hibernated", "changed": True},
        ("POST", f"{API}/api/v1/seats/valkey_0123456789/release"): {"seat_id": "valkey_0123456789", "outcome": "hibernated", "changed": True,
                                                                     "valkey": {"status": "asleep"}},
        ("POST", f"{API}/api/v1/seats/hosts"): {"host_id": "fc-host-2", "state": "active", "agent_url": "http://10.0.1.12:9400"},
        ("PATCH", f"{API}/api/v1/seats/hosts/fc-host-2"): {"host_id": "fc-host-2", "state": "draining", "agent_url": "http://10.0.1.12:9400"},
        ("POST", f"{API}/api/v1/tenants/acme/seats/ensure"): {"status": "success", "result": {"worker_id": "core_w1"}},
        ("POST", f"{API}/api/v1/tenants/acme/seats/move"): {"status": "success", "result": {"target": "fc-host-2", "moved": ["core_w1"]}},
        ("GET", f"{API}/api/v1/seats/snapshots"): {"snapshots": [
            {"snapshot_id": "tenant-acme-1791399000", "host_id": "fc-host-1", "in_bucket": False, "role": "worker", "tenant_id": "acme",
             "size_bytes": 337 << 20, "pushed_at": 1791399100.0, "gone_at": None},
            {"snapshot_id": "tenant-acme-1791399000", "host_id": "", "in_bucket": True, "role": "worker", "tenant_id": "acme",
             "size_bytes": None, "pushed_at": 1791399100.0, "gone_at": None}], "count": 2},
        ("GET", f"{API}/api/v1/seats/snapshots/summary"): {
            "hosts": [{"host_id": "fc-host-1", "count": 18, "bytes": 5524 << 20, "by_role": {"worker": {"count": 6, "bytes": 2 << 30}}}],
            "tenants": [{"tenant_id": "acme", "count": 9, "bytes": 3 << 30, "hosts": ["fc-host-1"]}],
            "bucket": {"count": 299, "tenants": 64}},
        ("GET", f"{API}/api/v1/seats/platform"): {
            "status": "ok", "heartbeat_age_seconds": 0.8, "members_live": 1,
            "members": [{"member": "platform-a", "worker_id": "platform_a", "heartbeat_age_seconds": 0.8,
                         "lanes": {"wake": {"budget": 128, "inflight": 2, "peak": 5}}, "backlog": 0, "missing_commands": []}],
            "streams": [{"stream": "worker.platform:wake", "lag": 3, "pending": 2, "groups": 1}]},
        ("GET", f"{API}/api/v1/seats/hosts/dev-ovh-seat-2/drain"): {
            "host_id": "dev-ovh-seat-2", "count": 59, "bytes": 17 << 30, "safe_elsewhere": 58,
            "only_here": [{"snapshot_id": "tenant-wc-001-1791400000", "role": "worker", "tenant_id": "wc-001"}],
            "only_here_tenants": ["wc-001"]},
    }

    def _fake(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append({"method": method, "url": url, **kwargs})
        return _Resp(responses[(method, url)])

    monkeypatch.setattr("motet_sdk.cli.seats.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.seats.api_request", _fake)
    return calls


def test_list_prints_a_line_per_seat_and_passes_filters(api: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(seats_group, ["list", "--tenant", "acme", "--role", "mcp_server", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert api[0]["params"] == {"tenant_id": "acme", "role": "mcp_server"}
    assert "mcp_1" in result.output and "service=weather" in result.output and "owner=core_w1" in result.output
    assert "3 seat(s)" in result.output


def test_hosts_and_get_and_tenant(api: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    hosts = runner.invoke(seats_group, ["hosts", "--api-url", API])
    assert hosts.exit_code == 0 and "fc-host-1" in hosts.output and "vault=lease" in hosts.output and "40s ago" in hosts.output
    got = runner.invoke(seats_group, ["get", "core_w1", "--api-url", API])
    assert got.exit_code == 0 and '"seat_id": "core_w1"' in got.output
    tenant = runner.invoke(seats_group, ["tenant", "acme", "--api-url", API])
    assert tenant.exit_code == 0 and "idle_ttl=never" in tenant.output and "worker:" in tenant.output


def test_host_add_and_host_state_call_the_hosts_routes(api: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    added = runner.invoke(seats_group, ["host-add", "fc-host-2", "http://10.0.1.12:9400", "--api-url", API])
    assert added.exit_code == 0, added.output
    post = [c for c in api if c["method"] == "POST"][-1]
    assert post["url"].endswith("/api/v1/seats/hosts") and post["json"] == {"host_id": "fc-host-2", "agent_url": "http://10.0.1.12:9400", "state": "active"}
    drained = runner.invoke(seats_group, ["host-state", "fc-host-2", "draining", "--api-url", API])
    assert drained.exit_code == 0, drained.output
    patch = [c for c in api if c["method"] == "PATCH"][-1]
    assert patch["url"].endswith("/api/v1/seats/hosts/fc-host-2") and patch["json"] == {"state": "draining"}


def test_release_confirms_then_posts(api: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    aborted = runner.invoke(seats_group, ["release", "acme", "--api-url", API], input="n\n")
    assert aborted.exit_code == 0 and "Aborted" in aborted.output and not [c for c in api if c["method"] == "POST"]
    done = runner.invoke(seats_group, ["release", "acme", "--keep", "1", "--yes", "--api-url", API])
    assert done.exit_code == 0, done.output
    post = [c for c in api if c["method"] == "POST"][-1]
    assert post["url"].endswith("/api/v1/tenants/acme/seats/release") and post["json"] == {"keep": 1, "reason": "operator", "timeout_seconds": 600}
    assert '"hibernated": "core_w1"' in done.output


def _posts(api: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [c for c in api if c["method"] == "POST"]


def test_release_of_a_seat_id_posts_to_the_seat(api: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    aborted = runner.invoke(seats_group, ["release", "core_w1", "--api-url", API], input="n\n")
    assert aborted.exit_code == 0 and "Aborted" in aborted.output and not _posts(api)
    done = runner.invoke(seats_group, ["release", "core_w1", "--yes", "--reason", "bench", "--api-url", API])
    assert done.exit_code == 0, done.output
    post = _posts(api)[-1]
    assert post["url"] == f"{API}/api/v1/seats/core_w1/release"
    assert post["json"] == {"reason": "bench", "valkey_wait_seconds": 120.0, "timeout_seconds": 600}
    assert '"outcome": "hibernated"' in done.output
    slept = runner.invoke(seats_group, ["release", "valkey_0123456789", "--yes", "--valkey-wait-seconds", "5", "--api-url", API])
    assert slept.exit_code == 0 and _posts(api)[-1]["json"]["valkey_wait_seconds"] == 5.0


def test_tenant_flags_on_a_seat_id_are_a_usage_error(api: List[Dict[str, Any]]) -> None:
    for flags in (["--keep", "1"], ["--include-valkey"]):
        result = CliRunner().invoke(seats_group, ["release", "core_w1", *flags, "--yes", "--api-url", API])
        assert result.exit_code == 2 and "--tenant" in result.output
    assert not _posts(api)


def test_tenant_says_an_id_with_a_seat_prefix_is_a_tenant(api: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(seats_group, ["release", "core_odd", "--tenant", "--include-valkey", "--yes", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert _posts(api)[-1]["url"] == f"{API}/api/v1/tenants/core_odd/seats/release"


def test_include_valkey_sends_the_flag_and_fails_when_the_valkey_stays_up(api: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    assert runner.invoke(seats_group, ["release", "acme", "--include-valkey", "--keep", "1", "--yes", "--api-url", API]).exit_code == 2
    assert not _posts(api)
    stays = runner.invoke(seats_group, ["release", "globex", "--include-valkey", "--yes", "--api-url", API])
    assert _posts(api)[-1]["json"] == {"keep": 0, "reason": "operator", "timeout_seconds": 600, "include_valkey": True,
                                       "valkey_wait_seconds": 120.0}
    assert stays.exit_code == 1 and "undrained: 2 entries" in stays.output
    # An answer that does not say the Valkey sleeps is not taken for one that does.
    unsaid = runner.invoke(seats_group, ["release", "acme", "--include-valkey", "--yes", "--api-url", API])
    assert unsaid.exit_code == 1 and "does not say it sleeps" in unsaid.output


def test_the_seat_prefixes_are_the_role_tables() -> None:
    from motet.core.distributed.seats.roles import SEAT_ROLES
    from motet_sdk.cli.seats import SEAT_ID_PREFIXES

    assert sorted(SEAT_ID_PREFIXES) == sorted(spec.prefix for spec in SEAT_ROLES.values())


def test_ensure_posts_only_what_was_asked(api: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(seats_group, ["ensure", "acme", "--api-url", API])
    assert result.exit_code == 0, result.output
    post = [c for c in api if c["method"] == "POST"][-1]
    assert post["json"] == {"timeout_seconds": 360}


def test_move_confirms_then_posts_the_target(api: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    aborted = runner.invoke(seats_group, ["move", "acme", "--api-url", API], input="n\n")
    assert aborted.exit_code == 0 and "Aborted" in aborted.output and not [c for c in api if c["method"] == "POST"]
    done = runner.invoke(seats_group, ["move", "acme", "--host", "fc-host-2", "--yes", "--api-url", API])
    assert done.exit_code == 0, done.output
    post = [c for c in api if c["method"] == "POST"][-1]
    assert post["url"].endswith("/api/v1/tenants/acme/seats/move")
    assert post["json"] == {"host_id": "fc-host-2", "reason": "operator", "push_wait_seconds": 120.0, "timeout_seconds": 900}


def test_snapshots_lists_copies_and_sums_hosts_and_tenants(api: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    listed = runner.invoke(seats_group, ["snapshots", "--tenant", "acme", "--api-url", API])
    assert listed.exit_code == 0, listed.output
    assert api[-1]["params"] == {"tenant_id": "acme"}
    assert "(bucket)" in listed.output and "pushed" in listed.output and "0.3 GiB" in listed.output
    summary = runner.invoke(seats_group, ["snapshots", "--summary", "--api-url", API])
    assert summary.exit_code == 0, summary.output
    assert "fc-host-1" in summary.output and "worker=6/2.0 GiB" in summary.output
    assert "299 versions for 64 tenants" in summary.output and "acme" in summary.output


def test_drain_names_the_versions_only_the_host_holds(api: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(seats_group, ["drain", "dev-ovh-seat-2", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert "59 versions, 17.0 GiB; 58 also on another host or in the bucket" in result.output
    assert "tenants wc-001" in result.output and "tenant-wc-001-1791400000" in result.output


def test_platform_prints_each_member_and_stream(api: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(seats_group, ["platform", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert "status=ok members_live=1" in result.output and "wake=2/128 (peak 5)" in result.output
    assert "worker.platform:wake" in result.output and "waiting=3 delivered=2" in result.output
