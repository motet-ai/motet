"""
Motet - Seats API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The seat endpoints read the registry joined with the cached
    observation and each seat's readiness row, and dispatch the tenant
    verbs to the lifecycle worker through the shared dispatch. A platform
    admin (``motet-admin`` in ``operator``) acts as the platform: the
    envelope carries tenant ``platform``, project ``default`` and the
    admin as principal. A tenant admin reads and ensures only its own
    tenant's seats, without hosts, snapshots, links, leases or the domain
    record, and may not name a seat; everything else needs
    the platform role. The platform route reports the members' rows and
    the role's streams. A failed command answers 500. One seat's release
    is a platform admin's only: the command's answer is 200 with the
    outcome, 404 for an unknown seat, 409 with the reason for a refusal
    and 503 for a failure; the tenant release takes ``include_valkey``
    (keep 0, else 422). An organization's seat budget is read by its admin
    or a platform admin, with its refusals of the last week, and reading it
    does not wake an organization whose Valkey sleeps.

Dependencies:
    - motet.interfaces.api.v1.seats: the router, mounted on a bare FastAPI
      app with get_authenticated_principal overridden
    - motet.core.distributed.seats.registry: SeatRegistry over
      MemorySeatStore, SeatHost, set_seat_registry
    - motet.core.tenancy.tenant_domains.TenantDomainRecord, with
      TenantDomainRegistry and tenant_ready_seats monkeypatched
    - motet.core.workers.worker_utils.PLATFORM_TARGET
    - global_invoker.execute_command, monkeypatched to capture the command
      and target

Usage:
    pytest tests/unit/interfaces/api/test_seats_api.py -q

Notes:
    - The registry fixture seeds one host, a worker and a media seat for acme,
      and a fresh observation listing the worker.
    - ADMIN, ACME_ADMIN (tenant-admin of acme) and ACME_USER principals
      drive the 403 checks on every path.
    - The readiness rows are a stand-in (``views._live_rows``): core_w1 is
      ready and running one command.
    - TestVerbs._capture returns the captured command and target so the
      tests can assert the verb's data and the caller's identity.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry, set_seat_registry
from motet.core.tenancy.tenant_domains import TenantDomainRecord
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.core.workers.worker_utils import PLATFORM_TARGET
from motet.interfaces.api.v1.seats import router as seats_router

ADMIN = Principal(id="admin-user", roles=["motet-admin"], tenant_id="operator")
ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="acme")
ACME_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme")


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(seats_router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://fc:9400")
    reg.upsert_host(SeatHost(host_id="fc-host-1", agent_url="http://fc:9400"))
    reg.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1", snapshot_id="tenant-acme-1")
    reg.record_start("media_acme", role="media", tenant_id="acme", host_id="fc-host-1")
    reg.record_observation("fc-host-1", {"running_seat_ids": ["core_w1"], "vault_mode": "lease"})
    domain = TenantDomainRecord(tenant_id="acme", status="ready", desired_workers=1, idle_ttl_seconds=120)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry", lambda: SimpleNamespace(get_domain=lambda tid: domain if tid == "acme" else None))
    monkeypatch.setattr("motet.core.distributed.seats.tenant.tenant_ready_seats", lambda tid: ["core_w1"])
    import time

    live = SimpleNamespace(state=SimpleNamespace(value="ready"), active_commands=1, max_concurrency=4, serves=["core"],
                           last_heartbeat=time.time(), motet_version="0.5.0")
    monkeypatch.setattr("motet.core.distributed.seats.views._live_rows", lambda: {"core_w1": live})
    yield reg
    set_seat_registry(None)


class TestReads:
    def test_admin_required(self, registry: SeatRegistry) -> None:
        for path in ("/api/v1/seats", "/api/v1/seats/hosts", "/api/v1/seats/core_w1", "/api/v1/tenants/acme/seats"):
            assert _client(ACME_USER).get(path).status_code == 403, path

    def test_list_get_and_filters(self, registry: SeatRegistry) -> None:
        client = _client(ADMIN)
        body = client.get("/api/v1/seats").json()
        assert body["count"] == 2 and {s["seat_id"]: s["observed"] for s in body["seats"]} == {"core_w1": "running", "media_acme": "missing"}
        assert client.get("/api/v1/seats", params={"role": "media"}).json()["count"] == 1
        seat = client.get("/api/v1/seats/core_w1").json()["seat"]
        assert seat["role"] == "worker" and seat["observed"] == "running" and "lease_hash" not in seat
        assert client.get("/api/v1/seats/nope").status_code == 404

    def test_hosts_and_tenant_views(self, registry: SeatRegistry) -> None:
        client = _client(ADMIN)
        hosts = client.get("/api/v1/seats/hosts").json()["hosts"]
        assert hosts[0]["host_id"] == "fc-host-1" and hosts[0]["observation_fresh"] is True and hosts[0]["intended_running"] == 2
        tenant = client.get("/api/v1/tenants/ACME/seats").json()
        assert tenant["tenant_id"] == "acme" and tenant["idle_ttl_seconds"] == 120 and tenant["ready_workers"] == ["core_w1"]
        assert sorted(tenant["by_role"]) == ["media", "worker"]
        assert client.get("/api/v1/tenants/nobody/seats").status_code == 404

    def test_hosts_are_added_and_drained_through_the_api(self, registry: SeatRegistry) -> None:
        client = _client(ADMIN)
        added = client.post("/api/v1/seats/hosts", json={"host_id": "fc-host-2", "agent_url": "http://10.0.1.12:9400/"})
        assert added.status_code == 201, added.text
        assert (added.json()["agent_url"], added.json()["state"], added.json()["observation"]) == ("http://10.0.1.12:9400", "active", None)
        assert [h["host_id"] for h in client.get("/api/v1/seats/hosts").json()["hosts"]] == ["fc-host-1", "fc-host-2"]
        drained = client.patch("/api/v1/seats/hosts/fc-host-2", json={"state": "draining"})
        assert drained.status_code == 200 and drained.json()["state"] == "draining"
        assert client.patch("/api/v1/seats/hosts/nobody", json={"state": "active"}).status_code == 404
        assert client.post("/api/v1/seats/hosts", json={"host_id": "bad id", "agent_url": "x"}).status_code == 422
        assert client.patch("/api/v1/seats/hosts/fc-host-2", json={"state": "gone"}).status_code == 422


    def test_each_seat_has_its_label_and_live_row(self, registry: SeatRegistry) -> None:
        seats = {s["seat_id"]: s for s in _client(ADMIN).get("/api/v1/seats").json()["seats"]}
        assert (seats["core_w1"]["label"], seats["media_acme"]["label"]) == ("Core", "Media")
        live = seats["core_w1"]["live"]
        assert (live["state"], live["active_commands"], live["max_concurrency"], live["serves"]) == ("ready", 1, 4, ["core"])
        assert seats["media_acme"]["live"] is None  # no readiness row was given for it

    def test_a_tenant_admin_reads_its_own_seats_without_the_platforms_detail(self, registry: SeatRegistry) -> None:
        client = _client(ACME_ADMIN)
        view = client.get("/api/v1/tenants/acme/seats")
        assert view.status_code == 200, view.text
        body = view.json()
        assert body["domain"] is None and body["ready_workers"] == ["core_w1"] and body["idle_ttl_seconds"] == 120
        worker = {s["seat_id"]: s for s in body["seats"]}["core_w1"]
        assert (worker["host_id"], worker["snapshot_id"], worker["has_lease"], worker["link"]) == ("", "", False, None)
        assert worker["label"] == "Core" and worker["live"]["state"] == "ready" and worker["observed"] == "running"
        assert client.get("/api/v1/tenants/globex/seats").status_code == 403
        for path in ("/api/v1/seats", "/api/v1/seats/hosts", "/api/v1/seats/core_w1", "/api/v1/seats/platform"):
            assert client.get(path).status_code == 403, path

    def test_the_platform_route_reports_members_and_streams(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        member = {"member": "platform-a", "worker_id": "platform_a", "heartbeat_age_seconds": 1.2, "joined_at": 5.0,
                  "lanes": {"wake": {"budget": 128, "inflight": 2, "peak": 3}}, "backlog": 0, "commands_ok": True}
        monkeypatch.setattr("motet.core.workers.platform_member.platform_status",
                            lambda: {"status": "ok", "heartbeat_age_seconds": 1.2, "members_live": 1, "members": [member]})
        monkeypatch.setattr("motet.core.workers.platform_member.platform_streams",
                            lambda: [{"stream": "worker.platform:wake", "lag": 4, "pending": 2, "groups": 1}])
        body = _client(ADMIN).get("/api/v1/seats/platform").json()
        assert body["status"] == "ok" and body["members"][0]["lanes"]["wake"]["inflight"] == 2
        assert body["streams"] == [{"stream": "worker.platform:wake", "lag": 4, "pending": 2, "groups": 1}]


class TestVerbs:
    def _capture(self, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
        captured: Dict[str, Any] = {}

        def fake_execute(command: Any, target: Any = None, *_a: Any, **_k: Any) -> Dict[str, Any]:
            captured["command"] = command
            captured["target"] = target
            return {"status": "completed", "data": {"tenant_id": "acme", "ok": True}}

        monkeypatch.setattr("motet.core.workers.global_invoker.execute_command", fake_execute)
        return captured

    def test_release_dispatches_the_release_command_with_the_callers_identity(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        captured = self._capture(monkeypatch)
        response = _client(ADMIN).post("/api/v1/tenants/acme/seats/release", json={"keep": 1, "reason": "maintenance"})
        assert response.status_code == 200, response.text
        assert response.json()["result"] == {"tenant_id": "acme", "ok": True}
        command = captured["command"]
        assert captured["target"] == PLATFORM_TARGET
        assert command.get_command_type() == "core.release_tenant_seats"
        # A platform admin acts as the platform, never as acme or its own operator tenant.
        assert (command.distributed_context.tenant_id, command.distributed_context.project_id) == ("platform", "default")
        assert command.distributed_context.principal_id == "admin-user"
        assert command.data.tenant_id == "acme" and command.data.keep == 1 and command.data.reason == "maintenance"
        assert command.data.requested_by == "admin-user"

    def test_move_dispatches_the_move_command(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        captured = self._capture(monkeypatch)
        response = _client(ADMIN).post("/api/v1/tenants/acme/seats/move", json={"host_id": "fc-host-2", "push_wait_seconds": 30})
        assert response.status_code == 200, response.text
        command = captured["command"]
        assert captured["target"] == PLATFORM_TARGET and command.get_command_type() == "core.move_tenant_seats"
        assert (command.data.tenant_id, command.data.host_id, command.data.push_wait_seconds, command.data.requested_by) == ("acme", "fc-host-2", 30.0, "admin-user")
        assert _client(ACME_USER).post("/api/v1/tenants/acme/seats/move", json={}).status_code == 403

    def test_ensure_dispatches_the_ensure_command(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        captured = self._capture(monkeypatch)
        response = _client(ADMIN).post("/api/v1/tenants/acme/seats/ensure", json={"worker_id": "core_w9", "timeout_seconds": 90})
        assert response.status_code == 200, response.text
        command = captured["command"]
        assert command.get_command_type() == "core.ensure_tenant_seat"
        assert command.data.tenant_id == "acme" and command.data.worker_id == "core_w9" and command.data.timeout_seconds == 90
        assert "wake_manager" not in type(command.data).model_fields

    def test_a_tenant_admin_ensures_its_own_seats_as_itself(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        captured = self._capture(monkeypatch)
        client = _client(ACME_ADMIN)
        response = client.post("/api/v1/tenants/acme/seats/ensure", json={"timeout_seconds": 90})
        assert response.status_code == 200, response.text
        command = captured["command"]
        assert command.get_command_type() == "core.ensure_tenant_seat" and command.data.tenant_id == "acme"
        assert (command.distributed_context.tenant_id, command.distributed_context.principal_id) == ("acme", "acme-admin")
        assert client.post("/api/v1/tenants/acme/seats/ensure", json={"worker_id": "core_other"}).status_code == 403
        assert client.post("/api/v1/tenants/globex/seats/ensure", json={}).status_code == 403
        assert _client(ACME_USER).post("/api/v1/tenants/acme/seats/ensure", json={}).status_code == 403
        assert client.post("/api/v1/tenants/acme/seats/release", json={}).status_code == 403

    def test_verbs_are_admin_only_and_a_failed_command_is_a_500(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        assert _client(ACME_USER).post("/api/v1/tenants/acme/seats/release", json={}).status_code == 403
        with patch("motet.core.workers.global_invoker.execute_command", return_value={"status": "error", "message": "lifecycle worker down"}):
            response = _client(ADMIN).post("/api/v1/tenants/acme/seats/release", json={})
        assert response.status_code == 500 and "lifecycle worker down" in response.json()["detail"]

    def test_the_answer_is_the_commands_data_inside_either_envelope(self, registry: SeatRegistry) -> None:
        """The invoker may answer with the ``completed`` wrapper around the response envelope."""
        wrapped = {"status": "completed", "result": {"status": "success", "data": {"tenant_id": "acme", "ok": True}}}
        with patch("motet.core.workers.global_invoker.execute_command", return_value=wrapped):
            response = _client(ADMIN).post("/api/v1/tenants/acme/seats/release", json={})
        assert response.status_code == 200 and response.json()["result"] == {"tenant_id": "acme", "ok": True}
        failed = {"status": "completed", "result": {"status": "error", "error": {"type": "X", "message": "host gone"}}}
        with patch("motet.core.workers.global_invoker.execute_command", return_value=failed):
            response = _client(ADMIN).post("/api/v1/tenants/acme/seats/release", json={})
        assert response.status_code == 500 and "host gone" in response.json()["detail"]


class TestOneSeatRelease:
    """``POST /api/v1/seats/{seat_id}/release``: the command's answer as HTTP, platform admins only."""

    def _answer(self, monkeypatch: pytest.MonkeyPatch, data: Any) -> Dict[str, Any]:
        captured: Dict[str, Any] = {}

        def fake_execute(command: Any, target: Any = None, *_a: Any, **_k: Any) -> Any:
            captured["command"], captured["target"] = command, target
            if isinstance(data, BaseException):
                raise data
            return {"status": "completed", "data": data}

        monkeypatch.setattr("motet.core.workers.global_invoker.execute_command", fake_execute)
        return captured

    def test_only_a_platform_admin_releases_a_seat(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        captured = self._answer(monkeypatch, {"status": "released"})
        for who in (ACME_ADMIN, ACME_USER):
            assert _client(who).post("/api/v1/seats/core_w1/release", json={}).status_code == 403
        assert "command" not in captured

    def test_a_release_dispatches_core_release_seat_as_the_platform(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        captured = self._answer(monkeypatch, {"status": "released", "seat_id": "core_w1", "tenant_id": "acme", "role": "worker",
                                              "outcome": "hibernated", "changed": True, "seconds": 2.5, "workers": {"hibernated": "core_w1"}})
        response = _client(ADMIN).post("/api/v1/seats/core_w1/release", json={"reason": "bench", "valkey_wait_seconds": 10})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["seat_id"], body["tenant_id"], body["role"], body["outcome"], body["changed"]) == ("core_w1", "acme", "worker", "hibernated", True)
        assert body["result"] == {"workers": {"hibernated": "core_w1"}} and body["seconds"] == 2.5 and body["valkey"] is None
        command = captured["command"]
        assert captured["target"] == PLATFORM_TARGET and command.get_command_type() == "core.release_seat"
        assert (command.distributed_context.tenant_id, command.distributed_context.principal_id) == ("platform", "admin-user")
        assert (command.data.seat_id, command.data.reason, command.data.requested_by, command.data.valkey_wait_seconds) == (
            "core_w1", "bench", "admin-user", 10.0)

    def test_a_valkeys_sleep_is_its_own_field_beside_the_outcome(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        self._answer(monkeypatch, {"status": "released", "seat_id": "valkey_0123456789", "tenant_id": "acme", "role": "valkey",
                                   "outcome": "hibernated", "changed": True,
                                   "valkey": {"status": "asleep", "changed": True, "waited_s": 28.0}})
        body = _client(ADMIN).post("/api/v1/seats/valkey_0123456789/release", json={}).json()
        assert body["outcome"] == "hibernated" and body["valkey"] == {"status": "asleep", "changed": True, "waited_s": 28.0}
        assert "valkey" not in body["result"]

    def test_unknown_is_404_and_refused_is_409_with_the_reason(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        self._answer(monkeypatch, {"status": "unknown", "seat_id": "core_x", "reason": "no seat 'core_x' in the registry"})
        missing = _client(ADMIN).post("/api/v1/seats/core_x/release", json={})
        assert missing.status_code == 404 and "core_x" in missing.json()["detail"]
        self._answer(monkeypatch, {"status": "refused", "seat_id": "media_acme", "reason": "its workers run: core_w1 (release them first)"})
        refused = _client(ADMIN).post("/api/v1/seats/media_acme/release", json={})
        assert refused.status_code == 409 and refused.json()["detail"].startswith("its workers run")

    def test_a_failure_is_503_never_a_release(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        with patch("motet.core.workers.global_invoker.execute_command", return_value={"status": "error", "message": "host unreachable"}):
            failed = _client(ADMIN).post("/api/v1/seats/core_w1/release", json={})
        assert failed.status_code == 503 and "host unreachable" in failed.json()["detail"]
        self._answer(monkeypatch, {"status": "who knows"})
        assert _client(ADMIN).post("/api/v1/seats/core_w1/release", json={}).status_code == 503

    def test_the_tenant_release_takes_include_valkey_for_platform_admins_only(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        captured = self._answer(monkeypatch, {"tenant_id": "acme", "valkey": {"status": "asleep"}})
        response = _client(ADMIN).post("/api/v1/tenants/acme/seats/release", json={"include_valkey": True, "valkey_wait_seconds": 30})
        assert response.status_code == 200, response.text
        assert response.json()["result"]["valkey"] == {"status": "asleep"}
        data = captured["command"].data
        assert (data.include_valkey, data.valkey_wait_seconds, data.keep) == (True, 30.0, 0)
        assert _client(ACME_ADMIN).post("/api/v1/tenants/acme/seats/release", json={"include_valkey": True}).status_code == 403
        captured.clear()
        both = _client(ADMIN).post("/api/v1/tenants/acme/seats/release", json={"include_valkey": True, "keep": 1})
        assert both.status_code == 422 and "keep must be 0" in both.json()["detail"] and "command" not in captured

    def test_a_tenant_release_without_include_valkey_sends_what_it_did(self, monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
        captured = self._answer(monkeypatch, {"tenant_id": "acme"})
        assert _client(ADMIN).post("/api/v1/tenants/acme/seats/release", json={"keep": 1}).status_code == 200
        assert captured["command"].data.include_valkey is False and captured["command"].data.keep == 1


# --- the snapshot inventory ---------------------------------------------------------------------------------------


@pytest.fixture()
def inventory(memory_records: Dict[str, Any], registry: SeatRegistry) -> Any:
    from motet.core.distributed.seats.snapshot_record import BUCKET, SeatSnapshotRow

    record = memory_records["seat_snapshots"]
    reg_host = SeatHost(host_id="dev-ovh-seat-2", agent_url="http://10.99.0.2:9400")
    registry.upsert_host(reg_host)

    def put(sid: str, host: str, tenant: str, role: str = "worker", size: int = 0, **kw: Any) -> None:
        record.put(SeatSnapshotRow(snapshot_id=sid, host_id=host, alias=sid.rsplit("-", 1)[0], tenant_id=tenant,
                                   role=role, size_bytes=size or None, created_at=float(sid.rsplit("-", 1)[1]), **kw))

    put("tenant-acme-1791399000", "fc-host-1", "acme", size=300, seat_id="core_w1")
    put("tenant-acme-1791399000", BUCKET, "acme", pushed_at=1791399100.0)
    put("media-media_acme-1791399050", "fc-host-1", "acme", role="media", size=200)
    put("tenant-globex-1791398000", "dev-ovh-seat-2", "globex", size=500)
    put("tenant-globex-1791397000", "dev-ovh-seat-2", "globex", size=1, gone_at=1791398001.0)
    return record


def test_the_snapshot_routes_are_admin_only(inventory: Any) -> None:
    user = _client(ACME_USER)
    for path in ("/api/v1/seats/snapshots", "/api/v1/seats/snapshots/summary", "/api/v1/seats/hosts/fc-host-1/drain"):
        assert user.get(path).status_code == 403, path


def test_the_inventory_lists_copies_with_filters_and_is_not_read_as_a_seat_id(inventory: Any) -> None:
    client = _client(ADMIN)
    body = client.get("/api/v1/seats/snapshots").json()
    assert body["count"] == 4 and body["snapshots"][0]["snapshot_id"] == "media-media_acme-1791399050"
    bucket = client.get("/api/v1/seats/snapshots", params={"host_id": ""}).json()["snapshots"]
    assert [(s["snapshot_id"], s["in_bucket"]) for s in bucket] == [("tenant-acme-1791399000", True)]
    workers = client.get("/api/v1/seats/snapshots", params={"tenant_id": "acme", "role": "worker"}).json()
    assert sorted(s["host_id"] for s in workers["snapshots"]) == ["", "fc-host-1"]
    assert client.get("/api/v1/seats/snapshots", params={"include_gone": "true"}).json()["count"] == 5


def test_the_summary_sums_hosts_tenants_and_the_bucket(inventory: Any) -> None:
    body = _client(ADMIN).get("/api/v1/seats/snapshots/summary").json()
    hosts = {h["host_id"]: h for h in body["hosts"]}
    assert (hosts["fc-host-1"]["count"], hosts["fc-host-1"]["bytes"]) == (2, 500)
    assert hosts["fc-host-1"]["by_role"] == {"worker": {"count": 1, "bytes": 300}, "media": {"count": 1, "bytes": 200}}
    # Largest first; a tie goes by tenant id.
    assert [(t["tenant_id"], t["bytes"], t["hosts"]) for t in body["tenants"]] == [
        ("acme", 500, ["fc-host-1"]), ("globex", 500, ["dev-ovh-seat-2"])]
    assert body["bucket"] == {"count": 1, "tenants": 1}


def test_draining_a_host_names_the_versions_only_it_holds(inventory: Any) -> None:
    client = _client(ADMIN)
    body = client.get("/api/v1/seats/hosts/fc-host-1/drain").json()
    assert (body["count"], body["bytes"], body["safe_elsewhere"]) == (2, 500, 1)
    assert [s["snapshot_id"] for s in body["only_here"]] == ["media-media_acme-1791399050"]
    assert body["only_here_tenants"] == ["acme"]
    assert client.get("/api/v1/seats/hosts/nope/drain").status_code == 404


def test_an_organizations_seat_budget_is_read_by_its_admin_and_never_wakes_it(
    registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.distributed.seats import seat_budget

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain",
                        lambda tid: SimpleNamespace(tenant_id=tid, tier="standard", seat_budget_gib=8,
                                                    seat_budget_limit_gib=0))

    def _asleep(*_a: Any, **_k: Any) -> Dict[str, int]:
        raise RuntimeError("ASLEEP tenant acme's Valkey sleeps")

    monkeypatch.setattr(seat_budget, "fixed_seats_mib", _asleep)
    seat_budget._record_refusal(registry, seat_budget.SeatBudgetFull(
        tenant_id="acme", role="mcp_server", need_mib=2048, held_mib=7424, budget_mib=8192, what="playwright"),
        seat_id="mcp_1", size_class="large")
    seat_budget._record_refusal(registry, seat_budget.SeatBudgetFull(
        tenant_id="globex", role="workspace", need_mib=1024, held_mib=1, budget_mib=2), seat_id="w", size_class="")

    view = _client(ACME_ADMIN).get("/api/v1/tenants/acme/seats/budget")
    assert view.status_code == 200, view.text
    body = view.json()
    assert body["budget_mib"] == 8192 and body["held_mib"] == 2048 + 2048  # a worker and the media seat, at their roles' class
    assert body["fixed_mib"] is None and body["fixed"] is None  # its Valkey sleeps: not woken to count its packages
    assert body["refusals_7d"] == 1 and body["refusals"][0]["what"] == "playwright"
    assert _client(ACME_USER).get("/api/v1/tenants/acme/seats/budget").status_code == 403
    assert _client(ACME_ADMIN).get("/api/v1/tenants/globex/seats/budget").status_code == 403
    assert _client(ADMIN).get("/api/v1/tenants/globex/seats/budget").json()["refusals_7d"] == 1
