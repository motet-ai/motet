"""
Motet - Seat logs: reads, the logs API, and retention

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    ``read_seat_logs`` returns one tenant's lines in a window, oldest first
    across chunks and seats, filtered by role, source and commands, with
    the tenant's seat runs merged as platform lifecycle lines (left out of a
    user's read), paged with a cursor; a chunk uploaded before the window
    is never read. ``GET /api/v1/logs``: a user reads their own commands'
    lines, a tenant admin the tenant's, a platform admin any tenant's (the
    read recorded) and the operator channel; no tenant is 400, no prefix
    503. Retention deletes day prefixes past each tenant's days and the
    operator channel's; a deleted tenant's logs go; a sleeping tenant's
    days come from its stored domain record. ``live_seat_logs`` asks
    the host of each running or just-stopped seat, keeps only the tenant's
    lines, orders them by the host's receive time and names a host that
    did not answer; ``GET /api/v1/logs/live`` keeps the same scopes and
    says where logs are not kept (503, docker logs).

Dependencies:
    - pytest, fastapi.testclient; motet.core.observability.seat_logs; motet.interfaces.api.v1.logs

Usage:
    pytest tests/unit/core/observability/test_seat_logs_read.py -q

Notes:
    - ``_Bucket`` holds gzipped chunks with upload times and counts reads.
"""

from __future__ import annotations

import gzip
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.observability import seat_logs
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal

T0 = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc).timestamp()
DAY = "2026-10-07"


class _Bucket:
    def __init__(self) -> None:
        self.objects: Dict[str, tuple] = {}
        self.reads: List[str] = []

    def put_chunk(self, key: str, lines: List[Dict[str, Any]], uploaded: float) -> None:
        body = gzip.compress("".join(json.dumps(line) + "\n" for line in lines).encode())
        self.objects[key] = (body, uploaded)

    def list_objects(self, prefix: str) -> List[Dict[str, Any]]:
        return [{"key": k, "size": len(v[0]), "last_modified": v[1]} for k, v in sorted(self.objects.items())
                if k.startswith(prefix)]

    def list_keys(self, prefix: str) -> List[str]:
        return [k for k in sorted(self.objects) if k.startswith(prefix)]

    def get(self, key: str) -> bytes:
        self.reads.append(key)
        return self.objects[key][0]

    def delete(self, key: str) -> None:
        self.objects.pop(key)


def _line(t: float, seat: str, line: str, **kw: Any) -> Dict[str, Any]:
    return {"t": t, "tenant": "acme", "seat": seat, "role": kw.pop("role", "bundle"), "host": "fc-host-1",
            "source": kw.pop("source", "bundle"), "stream": kw.pop("stream", "stdout"), "line": line, **kw}


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> _Bucket:
    monkeypatch.setenv("MOTET_SEAT_LOGS_S3", "s3://artifacts/runtime/seat-logs")
    return _Bucket()


def _fill(bucket: _Bucket) -> None:
    base = f"runtime/seat-logs/tenant/acme/{DAY}"
    bucket.put_chunk(f"{base}/bundle_1/1-fc-host-1-00001.jsonl.gz",
                     [_line(T0 + 10, "bundle_1", "b1 first", command_id="cmd-1"),
                      _line(T0 + 30, "bundle_1", "b1 second", command_id="cmd-2")], uploaded=T0 + 60)
    bucket.put_chunk(f"{base}/core_w_1/1-fc-host-1-00001.jsonl.gz",
                     [_line(T0 + 20, "core_w_1", "mcp says hi", role="manager", source="mcp", stream="stderr")],
                     uploaded=T0 + 61)
    bucket.put_chunk(f"{base}/core_old/1-fc-host-1-00001.jsonl.gz",
                     [_line(T0 - 4000, "core_old", "long ago")], uploaded=T0 - 3900)


RUNS = [{"seat_id": "bundle_1", "role": "bundle", "host_id": "fc-host-1", "size_class": "medium", "mem_mib": 1024,
         "wake": "warm", "wake_seconds": 0.71, "started_at": T0 + 5, "stopped_at": T0 + 40, "stop": "hibernated"}]


def test_a_window_reads_oldest_first_across_seats_with_runs_merged(bucket: _Bucket) -> None:
    _fill(bucket)
    page = seat_logs.read_seat_logs("acme", since=T0, until=T0 + 3600, transport=bucket, runs=RUNS)
    assert [(line["source"], line["line"]) for line in page["lines"]] == [
        ("platform", "seat run started on fc-host-1 (warm wake, 0.71s, medium 1024 MiB)"),
        ("bundle", "b1 first"), ("mcp", "mcp says hi"), ("bundle", "b1 second"),
        ("platform", "seat run ended (hibernated)")]
    assert not any("core_old" in key for key in bucket.reads)  # uploaded before the window
    only = seat_logs.read_seat_logs("acme", since=T0, until=T0 + 3600, transport=bucket, runs=RUNS,
                                    command_ids={"cmd-2"})
    assert [line["line"] for line in only["lines"]] == ["b1 second"]  # a user's read: no lifecycle
    mcp = seat_logs.read_seat_logs("acme", since=T0, until=T0 + 3600, transport=bucket, runs=RUNS, source="mcp")
    assert [line["line"] for line in mcp["lines"]] == ["mcp says hi"]


def test_pages_follow_the_cursor(bucket: _Bucket) -> None:
    _fill(bucket)
    first = seat_logs.read_seat_logs("acme", since=T0, until=T0 + 3600, transport=bucket, runs=RUNS, limit=2)
    second = seat_logs.read_seat_logs("acme", since=T0, until=T0 + 3600, transport=bucket, runs=RUNS, limit=2,
                                      cursor=first["next_cursor"])
    third = seat_logs.read_seat_logs("acme", since=T0, until=T0 + 3600, transport=bucket, runs=RUNS, limit=2,
                                     cursor=second["next_cursor"])
    seen = [line["line"] for page in (first, second, third) for line in page["lines"]]
    assert seen[1:4] == ["b1 first", "mcp says hi", "b1 second"] and len(seen) == 5 and third["next_cursor"] is None
    with pytest.raises(ValueError):
        seat_logs.read_seat_logs("acme", since=T0, until=T0 + 8 * 86400, transport=bucket, runs=[])


def test_retention_deletes_days_past_each_tenants_and_the_operators(bucket: _Bucket, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_SEAT_LOG_OPERATOR_RETENTION_DAYS", "5")
    for channel, tenant, day in (("tenant", "acme", "2026-09-30"), ("tenant", "acme", "2026-10-06"),
                                 ("tenant", "globex", "2026-09-30"), ("operator", "acme", "2026-09-30"),
                                 ("operator", "acme", "2026-10-06")):
        bucket.put_chunk(f"runtime/seat-logs/{channel}/{tenant}/{day}/s/1-h-00001.jsonl.gz", [], uploaded=T0)
    report = seat_logs.apply_retention({"acme": 3, "globex": 30}, now=T0, transport=bucket)
    assert sorted(report["deleted"]) == ["operator/acme/2026-09-30", "tenant/acme/2026-09-30"]
    assert seat_logs.delete_tenant_seat_logs("acme", transport=bucket) == 2
    assert list(bucket.objects) == ["runtime/seat-logs/tenant/globex/2026-09-30/s/1-h-00001.jsonl.gz"]


def test_a_tenant_the_listing_lost_is_pruned_by_its_stored_setting_or_not_at_all(bucket: _Bucket, monkeypatch) -> None:
    """A tenant with logs that the map does not name (asleep since the listing, or the asleep set unreadable) is
    asked of its stored record before the default is used; when that cannot be read nothing of its is deleted."""
    monkeypatch.delenv("MOTET_SEAT_LOG_RETENTION_DAYS", raising=False)
    monkeypatch.setenv("MOTET_SEAT_LOG_OPERATOR_RETENTION_DAYS", "400")
    for tenant in ("globex", "initech", "gone"):
        bucket.put_chunk(f"runtime/seat-logs/tenant/{tenant}/2026-09-01/s/1-h-00001.jsonl.gz", [], uploaded=T0)

    def missing(tenant: str):
        if tenant == "initech":
            raise RuntimeError("record store unreachable")
        return {"globex": 90}.get(tenant)  # "gone" has no domain: the default applies

    report = seat_logs.apply_retention({}, now=T0, transport=bucket, missing=missing)
    assert sorted(report["deleted"]) == ["tenant/gone/2026-09-01"]  # 35 days old: past the 14-day default only
    assert report["unknown"] == ["initech"]
    assert sorted(bucket.objects) == ["runtime/seat-logs/tenant/globex/2026-09-01/s/1-h-00001.jsonl.gz",
                                      "runtime/seat-logs/tenant/initech/2026-09-01/s/1-h-00001.jsonl.gz"]


def test_a_tenants_retention_is_its_own_or_the_default_within_bounds(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.delenv("MOTET_SEAT_LOG_RETENTION_DAYS", raising=False)
    assert seat_logs.effective_seat_log_retention_days(None) == 14
    assert seat_logs.effective_seat_log_retention_days(SimpleNamespace(seat_log_retention_days=1)) == 3
    assert seat_logs.effective_seat_log_retention_days(SimpleNamespace(seat_log_retention_days=400)) == 90


def test_a_sleeping_tenants_retention_comes_from_its_stored_domain(monkeypatch) -> None:
    from types import SimpleNamespace

    from motet.core.distributed import tenant_valkey_sleep

    monkeypatch.delenv("MOTET_SEAT_LOG_RETENTION_DAYS", raising=False)
    monkeypatch.setattr(tenant_valkey_sleep, "asleep_tenants", lambda **_: frozenset({"globex"}))
    stored: List[List[str]] = []
    domains = SimpleNamespace(
        # The listing leaves out a tenant whose Valkey sleeps; its stored record has its setting.
        list_domains=lambda: [SimpleNamespace(tenant_id="acme", seat_log_retention_days=3)],
        stored_domains=lambda ids: stored.append(list(ids)) or {
            "globex": SimpleNamespace(tenant_id="globex", seat_log_retention_days=60)},
    )
    assert seat_logs.tenant_retention_days(domains) == {"acme": 3, "globex": 60}  # not the 14-day default
    assert stored == [["globex"]]  # only the sleeping tenant's record is read


class _OpenTenants:
    """Every organization at with_reason (the default)."""

    def get_tenant(self, tenant_id: str) -> Any:
        from motet.core.tenancy.admin_data_access import AdminDataAccess

        return SimpleNamespace(admin_data_access=AdminDataAccess.WITH_REASON)


USER = Principal(id="acme-user", roles=["user"], tenant_id="acme", project_id="default")
TENANT_ADMIN = Principal(id="acme-lead", roles=["user", "tenant-admin"], tenant_id="acme", project_id="default")
PLATFORM_ADMIN = Principal(id="motet-admin", roles=["motet-admin"], tenant_id="operator", project_id="default")


def _get(principal: Principal, params: Optional[Dict[str, str]] = None, *, located: bool = True) -> tuple:
    import motet.interfaces.api.v1.logs as logs_module

    app = FastAPI()
    app.include_router(logs_module.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    calls: List[Dict[str, Any]] = []
    reads: List[tuple] = []

    def _read(tenant_id: str, **kw: Any) -> Dict[str, Any]:
        calls.append({"tenant_id": tenant_id, **kw})
        return {"lines": [_line(T0 + 1, "bundle_1", "hello", command_id="cmd-1")], "next_cursor": None,
                "truncated": False}

    with patch("motet.core.observability.seat_logs.read_seat_logs", side_effect=_read), \
            patch("motet.core.observability.seat_logs.seat_logs_location",
                  return_value=("artifacts", "runtime/seat-logs") if located else None), \
            patch("motet.core.observability.seat_logs.principal_command_ids", return_value={"cmd-1"}), \
            patch("motet.core.observability.seat_logs.command_owners", return_value={"cmd-1": ("acme-user", "default")}), \
            patch("motet.core.tenancy.tenant_registry.TenantRegistry", _OpenTenants), \
            patch("motet.core.privacy.grants.get_grant_record", lambda: SimpleNamespace(active_for=lambda *a: [])), \
            patch("motet.core.audit.reader.record_admin_read", side_effect=lambda *a: reads.append(a)):
        response = TestClient(app).get("/api/v1/logs", params=params or {})
    return response, calls, reads


def test_a_user_reads_only_their_own_commands_lines() -> None:
    response, calls, reads = _get(USER)
    assert response.status_code == 200 and response.json()["lines"][0]["line"] == "hello"
    assert calls[0]["tenant_id"] == "acme" and calls[0]["command_ids"] == {"cmd-1"} and reads == []
    assert response.json()["lines"][0]["time"].endswith("Z")
    assert _get(USER, {"command_id": "someone-elses"})[0].status_code == 403
    assert _get(USER, {"channel": "operator"})[0].status_code == 403
    assert _get(USER, {"tenant_id": "globex"})[0].status_code == 403


def test_a_tenant_admin_reads_the_tenant_and_a_platform_admin_any_tenant() -> None:
    response, calls, _ = _get(TENANT_ADMIN, {"source": "mcp"})
    assert calls[0]["command_ids"] is None and calls[0]["source"] == "mcp"
    # acme-user's bundle line is content: an admin without a case or reason sees it counted, not shown.
    assert response.status_code == 200, response.text
    assert response.json()["lines"] == [] and response.json()["withheld"] == 1
    assert response.json()["withheld_why"] == "reason_needed"
    assert _get(PLATFORM_ADMIN)[0].status_code == 400  # no tenant selected
    response, calls, reads = _get(PLATFORM_ADMIN, {"tenant_id": "acme", "channel": "operator"})
    assert response.status_code == 200 and calls[0]["channel"] == "operator"
    assert reads == [("motet-admin", "acme", "api.seat_log_read")]
    assert _get(TENANT_ADMIN, located=False)[0].status_code == 503


class _Record:
    def __init__(self, seat_id: str, host_id: str, *, role: str = "bundle", state: str = "running",
                 updated_at: float = 0.0) -> None:
        self.seat_id, self.host_id, self.role, self.state, self.updated_at = seat_id, host_id, role, state, updated_at


class _Registry:
    def __init__(self, records: List[_Record]) -> None:
        self.records = records

    def list(self, *, tenant_id: str) -> List[_Record]:
        return list(self.records) if tenant_id == "acme" else []


class _Host:
    def __init__(self, lines: List[Dict[str, Any]], fail: bool = False) -> None:
        self.lines, self.fail, self.asked = lines, fail, []

    def seat_log_tail(self, seat_ids: List[str], *, after: float, limit: int) -> List[Dict[str, Any]]:
        self.asked.append((seat_ids, after, limit))
        if self.fail:
            raise ConnectionError("no route to host")
        return [line for line in self.lines if line["rt"] > after]


def test_the_live_tail_asks_each_host_of_the_tenants_seats_and_orders_by_receipt() -> None:
    import time as _time

    now = _time.time()
    registry = _Registry([
        _Record("bundle_1", "fc-host-1"), _Record("core_w_1", "fc-host-2", role="manager"),
        _Record("core_gone", "fc-host-1", state="hibernated", updated_at=now - 30),  # just stopped: asked
        _Record("core_old", "fc-host-1", state="hibernated", updated_at=now - 3600),  # long stopped: not
        _Record("core_lost", "fc-host-3"),
    ])
    host1 = _Host([_line(T0 - 300, "bundle_1", "guest clock behind", rt=now - 4),
                   _line(T0, "bundle_1", "someone else's", rt=now - 3, tenant="globex"),
                   _line(T0, "core_gone", "hibernated", rt=now - 2, source="host", stream="lifecycle")])
    host2 = _Host([_line(T0, "core_w_1", "mcp line", rt=now - 1, role="manager", source="mcp", command_id="cmd-9")])
    page = seat_logs.live_seat_logs("acme", after=now - 10, registry=registry,
                                    backends={"fc-host-1": host1, "fc-host-2": host2, "fc-host-3": _Host([], fail=True)})
    assert [line["line"] for line in page["lines"]] == ["guest clock behind", "hibernated", "mcp line"]
    assert host1.asked[0][0] == ["bundle_1", "core_gone"] and page["seats"] == 4
    assert page["last_t"] == now - 1 and page["unreachable_hosts"] == ["fc-host-3"] and page["skipped"] == 0
    # The next poll from last_t gets nothing old; filters and the limit apply.
    assert seat_logs.live_seat_logs("acme", after=page["last_t"], registry=registry,
                                    backends={"fc-host-1": host1, "fc-host-2": host2})["lines"] == []
    only = seat_logs.live_seat_logs("acme", after=now - 10, command_ids={"cmd-9"}, registry=registry,
                                    backends={"fc-host-1": host1, "fc-host-2": host2})
    assert [line["line"] for line in only["lines"]] == ["mcp line"]
    newest = seat_logs.live_seat_logs("acme", after=now - 10, limit=1, role="bundle", registry=registry,
                                      backends={"fc-host-1": host1})
    assert [line["line"] for line in newest["lines"]] == ["hibernated"] and newest["skipped"] == 1


def test_the_live_route_keeps_the_scopes_and_says_where_logs_are_not_kept() -> None:
    import motet.interfaces.api.v1.logs as logs_module

    def _live(principal: Principal, params: Optional[Dict[str, str]] = None, *, located: bool = True) -> tuple:
        app = FastAPI()
        app.include_router(logs_module.router)
        app.dependency_overrides[get_authenticated_principal] = lambda: principal
        calls: List[Dict[str, Any]] = []

        def _tail(tenant_id: str, **kw: Any) -> Dict[str, Any]:
            calls.append({"tenant_id": tenant_id, **kw})
            return {"lines": [_line(T0 + 1, "bundle_1", "live hello", command_id="cmd-1", rt=T0 + 3)],
                    "last_t": T0 + 3, "skipped": 0, "unreachable_hosts": [], "seats": 1}

        with patch("motet.core.observability.seat_logs.live_seat_logs", side_effect=_tail), \
                patch("motet.core.observability.seat_logs.seat_logs_location",
                      return_value=("artifacts", "runtime/seat-logs") if located else None), \
                patch("motet.core.observability.seat_logs.principal_command_ids", return_value={"cmd-1"}), \
            patch("motet.core.observability.seat_logs.command_owners", return_value={"cmd-1": ("acme-user", "default")}), \
            patch("motet.core.tenancy.tenant_registry.TenantRegistry", _OpenTenants), \
            patch("motet.core.privacy.grants.get_grant_record", lambda: SimpleNamespace(active_for=lambda *a: [])), \
                patch("motet.core.audit.reader.record_admin_read", side_effect=lambda *a: None):
            response = TestClient(app).get("/api/v1/logs/live", params=params or {})
        return response, calls

    response, calls = _live(USER, {"after": str(T0)})
    body = response.json()
    assert response.status_code == 200 and body["lines"][0]["line"] == "live hello" and body["last_t"] == T0 + 3
    assert calls[0]["after"] == T0 and calls[0]["command_ids"] == {"cmd-1"}
    assert _live(USER, {"command_id": "someone-elses"})[0].status_code == 403
    assert _live(USER, {"tenant_id": "globex"})[0].status_code == 403
    _, calls = _live(TENANT_ADMIN, {"source": "egress"})
    assert calls[0]["command_ids"] is None and calls[0]["source"] == "egress"
    missing = _live(TENANT_ADMIN, located=False)[0]
    assert missing.status_code == 503 and "docker logs" in missing.json()["detail"]
