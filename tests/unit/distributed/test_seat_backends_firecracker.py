"""
Motet - Firecracker Lifecycle Backend Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Covers the firecracker lifecycle backend: factory selection via
    MOTET_LIFECYCLE_BACKEND, webhook payloads for start / stop / restart /
    hibernate / tenant-seat operations, shelf handle bookkeeping in Redis,
    the agent token, seat
    registry writes on every start, stop and hibernate, lease delivery
    with a start, and error mapping to the { success, method, error }
    result shape.

Dependencies:
    - motet.core.distributed.seats.backends
    - motet.core.distributed.seats.backends_docker
    - motet.core.distributed.seats.backends_firecracker

Usage:
    pytest tests/unit/distributed/test_seat_backends_firecracker.py -q

Notes:
    - The autouse seat_registry fixture installs an in-memory SeatRegistry
      and sets MOTET_LIFECYCLE_FC_BASE_URL; every backend seat operation
      records into it.
    - The capture fixture patches portal_request and keeps the last method,
      url, payload and headers; captured["response"] is the agent's answer.
    - _FakeResponse raises httpx.HTTPStatusError at status >= 400 so the
      error mapping is exercised without a socket.
    - running_seat_ids is None, not empty, when the host cannot answer.
    - A call that raises names its type and wrapped cause in the log and
      the result; every agent call uses the agent pool, whose keep-alive
      is held below the host agent's (read from its source, not imported).
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

import httpx
import pytest

import motet.core.distributed.seats.backends_docker as docker_mod
import motet.core.distributed.seats.backends_firecracker as fc_mod
from motet.core.distributed.seats.backends import get_lifecycle_backend
from motet.core.distributed.seats.backends_firecracker import (
    FirecrackerSeatBackend,
)
from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.shelf_keys import volume_copy


class _FakeResponse:
    def __init__(self, payload: Dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.content = b"x"
        self.text = str(payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "error",
                request=httpx.Request("POST", "http://agent/lifecycle"),
                response=httpx.Response(self.status_code, text=self.text),
            )

    def json(self) -> Dict[str, Any]:
        return self._payload


@pytest.fixture(autouse=True)
def seat_registry(monkeypatch):
    """Every backend seat operation records into the seat registry; tests get an in-memory one."""
    from motet.core.distributed.seats import registry as sr

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://kvm:9400")
    registry = sr.SeatRegistry(sr.MemorySeatStore())
    sr.set_seat_registry(registry)
    yield registry
    sr.set_seat_registry(None)


@pytest.fixture()
def capture(monkeypatch) -> Dict[str, Any]:
    """Patch portal_request; captured['payload'] holds the last POST body."""
    captured: Dict[str, Any] = {"payload": None, "response": {"success": True}}

    def _fake_request(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        captured["method"] = method
        captured["url"] = url
        payload = kwargs.get("json")
        # The grant mode rides on every leased start; kept apart so payload assertions stay about the seat.
        captured["grant_mode"] = payload.pop("grant_mode", None) if isinstance(payload, dict) else None
        # So does the seat config on a worker or bundle start.
        captured["seat_config"] = payload.pop("seat_config", None) if isinstance(payload, dict) else None
        # And the seat's shelf key on every start of a tenant's seat (its own tests below).
        captured["shelf_key"] = payload.pop("shelf_key", None) if isinstance(payload, dict) else None
        captured["payload"] = payload
        captured["headers"] = kwargs.get("headers") or {}
        return _FakeResponse(dict(captured["response"]))

    monkeypatch.setattr(fc_mod, "portal_request", _fake_request)
    return captured


class TestFactorySelection:
    def test_env_selects_firecracker(self, monkeypatch) -> None:
        from motet.core.distributed.seats.backends_fleet import FirecrackerSeatFleet
        from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry

        monkeypatch.setenv("MOTET_LIFECYCLE_BACKEND", "firecracker")
        monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://kvm:9400")
        set_seat_registry(SeatRegistry(MemorySeatStore()))
        try:
            backend = get_lifecycle_backend()
            assert isinstance(backend, FirecrackerSeatFleet)  # one host from the env, behind the fleet
            hosts = backend.backends()
            assert list(hosts) == ["fc-host-1"] and isinstance(hosts["fc-host-1"], FirecrackerSeatBackend)
            assert hosts["fc-host-1"]._url == "http://kvm:9400/lifecycle" and hosts["fc-host-1"].registry_host_id == "fc-host-1"
        finally:
            set_seat_registry(None)

    def test_missing_base_url_falls_back_to_docker(self, monkeypatch) -> None:
        monkeypatch.setenv("MOTET_LIFECYCLE_BACKEND", "firecracker")
        monkeypatch.delenv("MOTET_LIFECYCLE_FC_BASE_URL", raising=False)
        backend = get_lifecycle_backend()
        assert isinstance(backend, docker_mod.DockerSeatBackend)

    def test_timeout_env(self, monkeypatch) -> None:
        monkeypatch.setenv("MOTET_LIFECYCLE_BACKEND", "firecracker")
        monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://kvm:9400")
        monkeypatch.setenv("MOTET_LIFECYCLE_FC_TIMEOUT", "42")
        backend = get_lifecycle_backend()
        assert backend.timeout_seconds == 42  # the fleet's, handed to every per-host backend


class TestProtocolVerbs:
    def test_start_worker_restores_blank(self, capture) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        result = backend.start_seat(SeatStart(role="worker", seat_id="fc_blank_1", blank=True))
        assert result["success"] is True
        assert result["method"] == "firecracker"
        assert result["shelf"] == "blank"
        assert capture["payload"] == {
            "seat_id": "fc_blank_1",
            "action": "start",
            "shelf": "blank",
        }

    def test_stop_worker_terminates(self, capture) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.stop_seat("fc_blank_1", timeout_seconds=11)
        assert capture["payload"] == {
            "seat_id": "fc_blank_1",
            "action": "stop",
            "timeout_seconds": 11,
        }

    def test_restart_worker(self, capture) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.restart_seat("fc_blank_1")
        assert capture["payload"] == {"seat_id": "fc_blank_1", "action": "restart"}

    def test_error_maps_to_result_shape(self, monkeypatch) -> None:
        def _boom(*_args: Any, **_kwargs: Any) -> _FakeResponse:
            raise ConnectionError("agent unreachable")

        monkeypatch.setattr(fc_mod, "portal_request", _boom)
        backend = FirecrackerSeatBackend("http://kvm:9400")
        result = backend.start_seat(SeatStart(role="worker", seat_id="fc_blank_1", blank=True))
        assert result["success"] is False
        assert result["method"] == "firecracker"
        assert "agent unreachable" in result["error"]


class TestShelfOperations:
    def test_a_start_of_a_role_the_platform_has_no_seat_for_is_refused_before_any_host_is_asked(self, capture) -> None:
        with pytest.raises(ValueError, match="unknown seat role 'manager'"):
            SeatStart(role="manager", seat_id="manager_acme", tenant_id="acme")
        assert capture["payload"] is None

    def test_worker_starts_carry_the_tenants_slot_count(self, capture, monkeypatch) -> None:
        """ADR-0151 slots_per_worker reaches the seat with its wake, on both shelves."""
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.start_seat(SeatStart(role="worker", seat_id="core_a1", blank=True, concurrency=200))
        assert capture["payload"] == {"seat_id": "core_a1", "action": "start", "shelf": "blank", "concurrency": 200}
        backend.start_seat(SeatStart(role="worker", seat_id="core_a1", blank=True))
        assert "concurrency" not in capture["payload"]
        backend.start_seat(SeatStart(role="worker", seat_id="core_a2", tenant_id="acme", concurrency=50))
        assert capture["payload"]["shelf"] == "tenant" and capture["payload"]["concurrency"] == 50
        backend.start_seat(SeatStart(role="worker", seat_id="core_a2", tenant_id="acme"))
        assert "concurrency" not in capture["payload"]

    def test_start_mcp_server_seat_payload_and_link(self, capture, seat_registry) -> None:
        """The MCP server seat's link (its secret) is the point of the call; the response mapping must keep it."""
        capture["response"] = {
            "success": True,
            "snapshot_id": "mcp-server-weather-1",
            "slot": 4,
            "shelf": "mcp_server",
            "link": {"host": "10.77.4.0", "port": 7788},
            "timings": {"restore_s": 0.09},
        }
        backend = FirecrackerSeatBackend("http://kvm:9400")
        result = backend.start_seat(SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme", options={"service_id": "weather", "instance_key": "weather:acme:default"}))
        assert seat_registry.verify_lease(capture["payload"].pop("vault_lease")).role == "mcp_server"
        assert capture["payload"] == {
            "seat_id": "mcp_1",
            "action": "start",
            "shelf": "mcp_server",
            "service_id": "weather",
            "instance_key": "weather:acme:default",
            "tenant_id": "acme",
            "stream_link": True,
        }
        assert result["success"] is True
        assert result["link"] == {"host": "10.77.4.0", "port": 7788}
        assert result["snapshot_id"] == "mcp-server-weather-1"

    def test_hibernate_records_the_snapshot_on_the_registry_record_and_nowhere_else(self, capture, seat_registry) -> None:
        """ADR-0154 §4: the registry is the one owner of the handle."""
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "blank-9"}
        backend.start_seat(SeatStart(role="worker", seat_id="fc_acme_1", blank=True, tenant_id="acme"))
        assert backend.tenant_snapshot_id("acme") is None  # nothing hibernated yet: a blank is minted
        capture["response"] = {"success": True, "snapshot_id": "tenant-acme", "shelf": "tenant"}
        result = backend.hibernate_seat("fc_acme_1", tenant_id="acme")
        assert result["snapshot_id"] == "tenant-acme"
        assert capture["payload"]["hibernate"] is True and capture["payload"]["tenant_id"] == "acme"
        record = seat_registry.get("fc_acme_1")
        assert record.state == "hibernated" and record.snapshot_id == "tenant-acme" and record.snapshot_host == "fc-host-1"
        assert backend.tenant_snapshot_id("acme") == "tenant-acme"

    def test_a_hibernate_carries_what_the_run_used_to_its_usage_stop_entry(self, capture, seat_registry) -> None:
        """The host's answer names the run's peak and OOM kills; the registry's stop entry carries them (dev-ovh
        2026-11-08: the answer's fields were dropped here, so audit.seat_usage never saw them)."""
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "blank-9"}
        backend.start_seat(SeatStart(role="worker", seat_id="fc_acme_1", blank=True, tenant_id="acme"))
        capture["response"] = {"success": True, "snapshot_id": "tenant-acme", "shelf": "tenant", "oom_kills": 1,
                               "guest_mem_mib": {"memtotal": 1991, "memavailable": 1707, "peak": 138}}
        result = backend.hibernate_seat("fc_acme_1", tenant_id="acme")
        assert result["guest_mem_mib"]["peak"] == 138 and result["oom_kills"] == 1
        stops = [e for e in seat_registry.store.streams["platform:seats:usage:platform"] if e.get("stop")]
        assert (stops[-1]["peak_mib"], stops[-1]["oom_kills"], stops[-1]["quiesce_mib"]) == ("138", "1", "284")

    def test_a_leased_start_carries_the_grant_mode_and_the_public_keys_when_grants_are_on(self, capture, seat_registry, monkeypatch) -> None:
        jwks = {"keys": [{"kty": "OKP", "crv": "Ed25519", "x": "abc", "kid": "k1"}]}
        monkeypatch.setattr("motet.core.security.user_grant_keys.grant_jwks", lambda **_k: jwks)
        backend = FirecrackerSeatBackend("http://kvm:9400")
        monkeypatch.setattr("motet.core.security.user_grant_dispatch.user_grant_mode", lambda *_a: "off")
        backend.start_seat(SeatStart(role="worker", seat_id="fc_acme_2", tenant_id="acme"))
        # The mode goes on every wake, off included: a snapshot keeps the env it was cut with.
        assert capture["grant_mode"] == "off" and "grant_jwks" not in capture["payload"]
        # The tenant's own mode: the start asks for the mode of the tenant it wakes the seat for.
        monkeypatch.setattr("motet.core.security.user_grant_dispatch.user_grant_mode",
                            lambda tenant=None: "enforce" if tenant == "acme" else "off")
        backend.start_seat(SeatStart(role="worker", seat_id="fc_acme_3", tenant_id="acme"))
        assert capture["grant_mode"] == "enforce" and capture["payload"]["grant_jwks"] == jwks

    def test_worker_starts_carry_the_control_planes_seat_config(self, capture, seat_registry, monkeypatch) -> None:
        """A seat's golden has RAG off and no artifact store; the platform's settings go with every worker
        and bundle wake, never an MCP server seat's. Store settings and lease credentials only with a seat role."""
        from motet.core.config import Config

        monkeypatch.setenv("MOTET_ARTIFACT_RAG_ENABLED", "true")
        monkeypatch.setenv("MOTET_ARTIFACT_RAG_TOP_K", "7")
        monkeypatch.setenv("MOTET_ARTIFACT_STORE_BACKEND", "s3")
        monkeypatch.setenv("MOTET_ARTIFACT_STORE_S3_BUCKET", "dev-artifacts")
        monkeypatch.setenv("MOTET_ARTIFACT_STORE_S3_ACCESS_KEY_ID", "AKIAPLATFORM")
        monkeypatch.delenv("MOTET_SEAT_ARTIFACT_ROLE_ARN", raising=False)
        for name in [key for key in os.environ if key.startswith("MOTET_IMAGE_STACK_")]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("MOTET_IMAGE_STACK_CODE", "123456789012.dkr.ecr.us-east-1.amazonaws.com/dev/code-stack:abc123")
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.start_seat(SeatStart(role="worker", seat_id="fc_acme_2", tenant_id="acme"))
        sent = capture["seat_config"]
        assert sent["artifact_rag_enabled"] is True and sent["artifact_rag_top_k"] == 7
        # The seat resolves the code stack to the image the platform pinned (and exported as a disk).
        assert sent["image_stack_code"] == "123456789012.dkr.ecr.us-east-1.amazonaws.com/dev/code-stack:abc123"
        # no role: no store; stack_kind and debug_mode are the platform's (environment values)
        assert set(sent) == ({name for name in Config.model_fields if name.startswith("artifact_rag_")}
                             | {"debug_mode", "stack_kind", "image_stack_code"})

        monkeypatch.setenv("MOTET_SEAT_ARTIFACT_ROLE_ARN", "arn:aws:iam::123456789012:role/dev-seat-artifacts")
        backend.start_seat(SeatStart(role="worker", seat_id="fc_blank_1", blank=True))
        sent = capture["seat_config"]
        assert sent["artifact_store_backend"] == "s3" and sent["artifact_store_s3_bucket"] == "dev-artifacts"
        assert sent["artifact_store_s3_credential_source"] == "seat_lease"
        assert not any(name in sent for name in ("artifact_store_s3_access_key_id", "artifact_store_s3_secret_access_key",
                                                 "artifact_store_s3_session_token"))  # keys never ride a start
        backend.start_seat(SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme",
                                     options={"service_id": "weather", "instance_key": "weather:acme:default"}))
        assert capture["seat_config"] is None

    def test_start_tenant_seat_names_the_tenant_not_the_recorded_handle(self, capture, seat_registry) -> None:
        """The host resolves ``tenant-{id}`` to its newest version. A handle naming a snapshot that
        is gone would otherwise be refused outright and wedge the tenant (dev-ec2), the same trap
        every wake has."""
        seat_registry.record_start("fc_acme_1", role="worker", tenant_id="acme", host_id="fc-host-1")
        seat_registry.record_release("fc_acme_1", "hibernated", snapshot_id="tenant-acme")
        backend = FirecrackerSeatBackend("http://kvm:9400")
        result = backend.start_seat(SeatStart(role="worker", seat_id="fc_acme_2", tenant_id="acme"))
        assert result["success"] is True
        assert result["shelf"] == "tenant"
        # The start carries the seat's lease.
        assert seat_registry.verify_lease(capture["payload"].pop("vault_lease")).tenant_id == "acme"
        assert capture["payload"] == {
            "seat_id": "fc_acme_2",
            "action": "start",
            "shelf": "tenant",
            "tenant_id": "acme",
        }
        assert backend.tenant_snapshot_id("acme") == "tenant-acme"  # still recorded, still reported

    def test_forgetting_a_stale_handle_retires_the_hibernated_records(self, capture, seat_registry) -> None:
        seat_registry.record_start("fc_acme_1", role="worker", tenant_id="acme", host_id="fc-host-1")
        seat_registry.record_release("fc_acme_1", "hibernated", snapshot_id="tenant-acme-gone")
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.forget_tenant_snapshot("acme")
        assert backend.tenant_snapshot_id("acme") is None and seat_registry.get("fc_acme_1") is None


class TestAgentToken:
    def test_bearer_header_sent_when_token_configured(self, capture) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400", token="s3cret")
        backend.start_seat(SeatStart(role="worker", seat_id="fc_blank_1", blank=True))
        assert capture["headers"]["Authorization"] == "Bearer s3cret"

    def test_no_header_without_token(self, capture) -> None:
        FirecrackerSeatBackend("http://kvm:9400").start_seat(SeatStart(role="worker", seat_id="fc_blank_1", blank=True))
        assert "Authorization" not in capture["headers"]

    def test_factory_reads_token_env(self, monkeypatch) -> None:
        from motet.core.distributed.seats.backends import get_lifecycle_backend

        monkeypatch.setenv("MOTET_LIFECYCLE_BACKEND", "firecracker")
        monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://kvm:9400")
        monkeypatch.setenv("MOTET_LIFECYCLE_FC_TOKEN", "from-env")
        backend = get_lifecycle_backend()
        assert backend.token == "from-env"  # the fleet's, handed to every per-host backend


class TestStartTimings:
    def test_timings_pass_through(self, capture) -> None:
        capture["response"] = {
            "success": True,
            "snapshot_id": "blank-1726400000",
            "timings": {"copy": "reflink", "rootfs_copy_s": 0.05},
        }
        result = FirecrackerSeatBackend("http://kvm:9400").start_seat(SeatStart(role="worker", seat_id="fc_blank_1", blank=True))
        assert result["timings"]["copy"] == "reflink"


def test_running_seat_ids_reads_the_host_shelf(monkeypatch) -> None:
    from motet.core.distributed.seats import backends_firecracker as fc_mod

    seen = {}

    class _Resp:
        content = b"x"

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {"seats": [
                {"seat_id": "core_a1", "running": True},
                {"seat_id": "core_dead", "running": False},
                {"seat_id": "media_1", "running": True},
            ]}

    def _get(method, url, **kwargs):
        seen["method"], seen["url"], seen["auth"] = method, url, kwargs.get("headers", {}).get("Authorization")
        return _Resp()

    monkeypatch.setattr(fc_mod, "portal_request", _get)
    backend = fc_mod.FirecrackerSeatBackend("http://host:9400", token="t0k")
    assert backend.running_seat_ids() == {"core_a1", "media_1"}
    assert seen == {"method": "GET", "url": "http://host:9400/shelf", "auth": "Bearer t0k"}


def test_running_seat_ids_is_none_when_the_host_cannot_answer(monkeypatch) -> None:
    from motet.core.distributed.seats import backends_firecracker as fc_mod

    def _boom(*_a, **_k):
        raise OSError("connection refused")

    monkeypatch.setattr(fc_mod, "portal_request", _boom)
    assert fc_mod.FirecrackerSeatBackend("http://host:9400").running_seat_ids() is None


class TestSeatRegistryHooks:
    """Vault note §6a: every start, stop and hibernate is a registry write, for all three kinds."""

    def test_each_kind_of_start_is_recorded(self, capture, seat_registry, monkeypatch) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "blank-9", "slot": 1}
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", blank=True, tenant_id="acme", concurrency=100))
        # Recorded, and sent: the host scopes the seat's fabric to its tenant (the blank golden has none).
        assert capture["payload"]["tenant_id"] == "acme" and capture["payload"]["shelf"] == "blank"
        capture["response"] = {"success": True, "snapshot_id": "tenant-acme-1"}
        backend.start_seat(SeatStart(role="worker", seat_id="core_w2", tenant_id="acme", concurrency=50))
        capture["response"] = {"success": True, "snapshot_id": "media-7"}
        backend.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
        capture["response"] = {"success": True, "snapshot_id": "mcp-server-github-3", "link": {"host": "10.77.4.2", "port": 7788}}
        backend.start_seat(SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme", options={"service_id": "github", "instance_key": "github:acme:default:u1"}))

        seats = {r.seat_id: r for r in seat_registry.list(tenant_id="acme")}
        assert {sid: r.role for sid, r in seats.items()} == {
            "core_w1": "worker", "core_w2": "worker", "media_1": "media", "mcp_1": "mcp_server",
        }
        assert (seats["core_w1"].slots, seats["core_w1"].snapshot_id, seats["core_w1"].host_id) == (100, "blank-9", "fc-host-1")
        mcp_server_seat = seats["mcp_1"]
        # No seat owns it: the workers that call it share it.
        assert mcp_server_seat.owner == "" and mcp_server_seat.service_id == "github"
        assert mcp_server_seat.link == {"host": "10.77.4.2", "port": 7788}
        assert seat_registry.get_host("fc-host-1").agent_url == "http://kvm:9400"

    def test_a_failed_start_records_nothing_and_an_idempotent_ensure_keeps_the_record(self, capture, seat_registry) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": False, "error": "no golden"}
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", blank=True, tenant_id="acme"))
        assert seat_registry.get("core_w1") is None
        capture["response"] = {"success": True, "snapshot_id": "mcp-server-github-3", "link": {"host": "10.77.4.2", "port": 7788}}
        backend.start_seat(SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme", options={"service_id": "github", "instance_key": "k"}))
        created = seat_registry.get("mcp_1").created_at
        capture["response"] = {"success": True, "note": "already_running", "snapshot_id": "mcp-server-github-3"}
        backend.start_seat(SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme", options={"service_id": "github", "instance_key": "k"}))
        assert seat_registry.get("mcp_1").created_at == created and seat_registry.get("mcp_1").link is not None

    def test_hibernate_keeps_the_record_and_a_quiesce_timeout_drops_it(self, capture, seat_registry, monkeypatch) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "blank-9"}
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", blank=True, tenant_id="acme"))
        token = seat_registry.issue_lease("core_w1")
        capture["response"] = {"success": True, "snapshot_id": "tenant-acme-17"}
        backend.hibernate_seat("core_w1", "acme")
        record = seat_registry.get("core_w1")
        assert (record.state, record.snapshot_id) == ("hibernated", "tenant-acme-17")
        assert seat_registry.verify_lease(token) is None
        # The host terminated the seat instead of snapshotting it (quiesce timeout): nothing to come back to.
        # The agent answers that as a failure (vm.stop_seat), and the record still goes.
        capture["response"] = {"success": True, "snapshot_id": "media-7"}
        backend.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
        capture["response"] = {"success": False, "note": "quiesce_timeout_terminated", "error": "no quiesce marker"}
        backend.hibernate_seat("media_1", "acme")
        assert seat_registry.get("media_1") is None

    def test_a_quiesce_timeout_that_kept_the_volume_leaves_the_record_stopped(self, capture, seat_registry) -> None:
        """A tenant Valkey whose guest never quiesced: the host kept its volume, so the next start is on its data."""
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "valkey.small-1"}
        backend.start_seat(SeatStart(role="valkey", seat_id="valkey_ab12", tenant_id="acme",
                                     options={"volume_id": "valkey_ab12", "size_class": "small", "valkey_password": "p"}))
        capture["response"] = {"success": True, "note": "quiesce_timeout_stopped", "outcome": "stopped",
                               "error": "no quiesce marker", "volume_id": "valkey_ab12", "snapshot_id": "valkey.small-1"}
        answer = backend.hibernate_seat("valkey_ab12", "acme", force=True)
        assert answer["outcome"] == "stopped"
        record = seat_registry.get("valkey_ab12")
        assert record is not None and record.state == "stopped"

    def test_a_volume_seat_whose_vm_is_gone_keeps_its_record_stopped(self, capture, seat_registry) -> None:
        """A tenant Valkey whose VM its host no longer runs: the record stays, with its host, for the next start."""
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "valkey.small-1"}
        backend.start_seat(SeatStart(role="valkey", seat_id="valkey_ab12", tenant_id="acme",
                                     options={"volume_id": "valkey_ab12", "size_class": "small", "valkey_password": "p"}))
        host = seat_registry.get("valkey_ab12").host_id
        capture["response"] = {"success": True, "note": "not_running"}
        answer = backend.hibernate_seat("valkey_ab12", "acme", force=True)
        assert answer["outcome"] == "stopped"
        record = seat_registry.get("valkey_ab12")
        assert record is not None and record.state == "stopped" and record.host_id == host
        assert record.fields["volume_id"] == "valkey_ab12"

    @pytest.mark.parametrize("answer", [
        {"success": False, "note": "quiesce_timeout_terminated", "error": "no quiesce marker"},
        {"success": True, "note": "not_running"},
    ])
    def test_a_hibernate_without_a_snapshot_stops_the_seats_the_seat_owned(self, monkeypatch, seat_registry,
                                                                          answer) -> None:
        """A seat whose hibernate ended with no snapshot is gone: a seat it owned must not stay up bound to it."""
        backend = FirecrackerSeatBackend("http://kvm:9400")
        requests: list = []
        replies = {"stop": {"success": True}}

        def _request(payload):
            requests.append(dict(payload))
            if payload.get("action") == "stop" and payload.get("hibernate"):
                return dict(answer)
            return replies.get(payload.get("action"), {"success": True, "snapshot_id": "s", "link": {"host": "h", "port": 7788}})

        monkeypatch.setattr(backend, "_request", _request)
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))
        seat_registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1",
                                   owner="core_w1")
        requests.clear()
        backend.hibernate_seat("core_w1", "acme")
        assert [(r["seat_id"], r["action"], bool(r.get("hibernate"))) for r in requests] == [
            ("core_w1", "stop", True), ("workspace_1", "stop", False)]
        assert seat_registry.list(tenant_id="acme") == []

    def test_a_hibernate_that_wrote_a_snapshot_stops_no_seat_the_seat_owned(
            self, monkeypatch, seat_registry) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        requests: list = []

        def _request(payload):
            requests.append(dict(payload))
            if payload.get("hibernate"):
                return {"success": True, "snapshot_id": "tenant-acme-1791400000"}
            return {"success": True, "snapshot_id": "s", "link": {"host": "h", "port": 7788}}

        monkeypatch.setattr(backend, "_request", _request)
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))
        seat_registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1",
                                   owner="core_w1")
        requests.clear()
        backend.hibernate_seat("core_w1", "acme")
        assert [r["seat_id"] for r in requests] == ["core_w1"]
        assert seat_registry.get("workspace_1").state == "running"

    def test_terminating_a_seat_takes_the_seats_it_owned_along(self, monkeypatch, seat_registry) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        requests: list = []

        def _request(payload):
            requests.append(dict(payload))
            return {"success": True, "snapshot_id": "s", "link": {"host": "h", "port": 7788}}

        monkeypatch.setattr(backend, "_request", _request)
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))
        for n in (1, 2):
            seat_registry.record_start(f"workspace_{n}", role="workspace", tenant_id="acme", host_id="fc-host-1",
                                       owner="core_w1")
        requests.clear()
        backend.stop_seat("core_w1")
        assert [(r["seat_id"], r["action"]) for r in requests] == [
            ("core_w1", "stop"), ("workspace_1", "stop"), ("workspace_2", "stop"),
        ]
        assert seat_registry.list(tenant_id="acme") == []

    def test_a_registry_failure_fails_a_start_and_never_a_stop(self, capture, monkeypatch) -> None:
        from motet.core.distributed.seats import registry as sr

        class _Broken:
            def __getattr__(self, name):
                raise RuntimeError("redis down")

        sr.set_seat_registry(_Broken())
        backend = FirecrackerSeatBackend("http://kvm:9400")
        assert backend.stop_seat("core_w1")["success"] is True
        # The registry issues the lease, so its failure is the start's.
        with pytest.raises(RuntimeError, match="redis down"):
            backend.start_seat(SeatStart(role="worker", seat_id="core_w2", blank=True, tenant_id="acme"))

    def test_reconcile_reports_drift_between_registry_and_host(self, capture, seat_registry, monkeypatch) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "blank-9"}
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", blank=True, tenant_id="acme"))
        backend.start_seat(SeatStart(role="worker", seat_id="core_w2", blank=True, tenant_id="acme"))
        shelf = {
            "seats": [
                {"seat_id": "core_w1", "running": True, "shelf": "tenant", "slot": 3},
                {"seat_id": "core_stray", "running": True, "shelf": "blank", "slot": 4},
                {"seat_id": "core_old", "running": False},
            ],
            "snapshots": [{"snapshot_id": "blank-1", "bake_stale": False}, {"snapshot_id": "tenant-acme-1", "bake_stale": True}],
            "cpu_shares": {"core_w1": 100}, "admission": {"committed_ratio": 1.4},
        }
        monkeypatch.setattr(backend, "shelf_status", lambda: shelf)
        assert backend.reconcile_seat_registry(act=False) == {
            "host_id": "fc-host-1", "running_on_host": 2, "running_seat_ids": ["core_stray", "core_w1"],
            "missing_on_host": ["core_w2"], "unknown_to_registry": ["core_stray"], "leases_revoked": [],
            # The shelf's warm snapshots, for the fleet's inventory sync (these are goldens and untenanted).
            "warm_snapshots": [],
        }
        assert seat_registry.get("core_w2") is not None  # report only when asked not to act
        # ADR-0154 §10: the shelf summary is cached on the host for the seat surfaces.
        observation = seat_registry.host_observation("fc-host-1")
        assert observation["running_seat_ids"] == ["core_stray", "core_w1"]
        assert observation["snapshot_count"] == 2 and observation["stale_snapshot_count"] == 1
        assert observation["snapshot_ids"] == ["blank-1", "tenant-acme-1"]
        assert observation["admission"] == {"committed_ratio": 1.4} and [s["seat_id"] for s in observation["seats"]] == ["core_w1", "core_stray"]
        assert seat_registry.observed_state(seat_registry.get("core_w1")) == "running"
        assert seat_registry.observed_state(seat_registry.get("core_w2")) == "missing"
        monkeypatch.setattr(backend, "shelf_status", lambda: None)
        assert backend.reconcile_seat_registry() is None  # cannot tell is not "nothing runs"

    def test_an_acting_reconcile_retires_records_terminates_orphans_and_removes_ghost_rows(self, capture, seat_registry, monkeypatch) -> None:
        """Queue item 3: an agent restart kills every seat; two minutes later the registry, the
        roster and the host agree again, and no command routes into a dead seat."""
        from types import SimpleNamespace

        from motet.core.distributed.seats import registry as sr

        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "blank-9"}
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", blank=True, tenant_id="acme"))  # will be gone from the host
        backend.start_seat(SeatStart(role="worker", seat_id="core_w2", blank=True, tenant_id="acme"))  # still running
        backend.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))  # gone
        seat_registry.record_start(
            "ws_orphan", role="workspace", tenant_id="acme", host_id="fc-host-1", owner="core_w1",
            service_id="python-minimal", instance_key="conv:c1",
        )
        monkeypatch.setattr(sr.SeatRegistry, "RECONCILE_GRACE_SECONDS", 0.0)
        shelf = {"seats": [{"seat_id": "core_w2", "running": True}, {"seat_id": "ws_orphan", "running": True}], "snapshots": []}
        monkeypatch.setattr(backend, "shelf_status", lambda: shelf)
        rows = {
            "core_w1": SimpleNamespace(worker_id="core_w1", lifecycle_backend="firecracker"),
            "core_w2": SimpleNamespace(worker_id="core_w2", lifecycle_backend="firecracker"),
            "core_compose": SimpleNamespace(worker_id="core_compose", lifecycle_backend=None),  # a plain Compose worker
        }
        removed: list = []
        readiness = SimpleNamespace(all_workers_by_scope=lambda: {"": rows}, remove_worker_in_scope=lambda wid, scope: removed.append(wid))
        monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
        stopped: list = []
        monkeypatch.setattr(backend, "stop_seat", lambda seat_id, timeout_seconds=30: (stopped.append(seat_id), seat_registry.record_discard(seat_id))[1])

        seat_registry.record_start("core_old", role="worker", tenant_id="acme", host_id="fc-host-1")
        seat_registry.record_release("core_old", "hibernated", snapshot_id="tenant-acme-gone")
        seat_registry.record_start("core_kept", role="worker", tenant_id="acme", host_id="fc-host-1")
        seat_registry.record_release("core_kept", "hibernated", snapshot_id="tenant-acme-9")
        shelf["snapshots"] = [{"snapshot_id": "tenant-acme-9"}, {"snapshot_id": "blank-9"}]
        report = backend.reconcile_seat_registry()
        assert report["retired"] == ["core_w1", "media_1"]
        assert report["hibernated_retired"] == ["core_old"] and seat_registry.get("core_kept").state == "hibernated"
        assert report["orphans"] == ["ws_orphan"] and report["orphans_terminated"] == ["ws_orphan"] and stopped == ["ws_orphan"]
        assert report["rows_removed"] == ["core_w1"] and removed == ["core_w1"]  # the running seat's row and the Compose row stay
        assert seat_registry.get("core_w1") is None and seat_registry.get("core_w2") is not None
        assert seat_registry.get("ws_orphan") is None


class TestLeaseDelivery:
    """Vault note §6a, phase 2: the lease exists before the seat does and rides its start."""

    @staticmethod
    def _backend() -> FirecrackerSeatBackend:
        return FirecrackerSeatBackend("http://kvm:9400")

    def test_worker_and_side_seat_starts_carry_a_live_lease(self, capture, seat_registry, monkeypatch) -> None:
        backend = self._backend()
        capture["response"] = {"success": True, "snapshot_id": "blank-9"}
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", blank=True, tenant_id="acme", concurrency=100))
        token = capture["payload"]["vault_lease"]
        session = seat_registry.verify_lease(token)
        assert (session.seat_id, session.role, session.tenant_id) == ("core_w1", "worker", "acme")
        assert seat_registry.get("core_w1").state == "running" and seat_registry.get("core_w1").slots == 100
        backend.start_seat(SeatStart(role="worker", seat_id="core_w2", tenant_id="acme"))
        assert seat_registry.verify_lease(capture["payload"]["vault_lease"]).seat_id == "core_w2"
        backend.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
        assert seat_registry.verify_lease(capture["payload"]["vault_lease"]).role == "media"

    def test_an_mcp_server_seats_start_carries_a_lease_the_seat_reads_its_streams_with(self, capture, seat_registry, monkeypatch) -> None:
        backend = self._backend()
        capture["response"] = {"success": True, "snapshot_id": "mcp-server-github-3",
                               "link": {"host": "h", "port": 7788, "secret": "s"}}
        start = SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme",
                          options={"service_id": "github", "instance_key": "k", "stream_link": True})

        backend.start_seat(start)

        assert capture["payload"]["stream_link"] is True
        session = seat_registry.verify_lease(capture["payload"]["vault_lease"])
        assert (session.seat_id, session.role, session.tenant_id) == ("mcp_1", "mcp_server", "acme")
        record = seat_registry.get("mcp_1")
        # No seat owns it: the workers that call it share it.
        assert record.state == "running" and not record.owner

        # A second worker's ensure of the running seat reserves nothing: the seat keeps its lease.
        capture["response"] = {"success": True, "note": "already_running", "snapshot_id": "mcp-server-github-3",
                               "link": {"host": "h", "port": 7788, "secret": "s"}}
        backend.start_seat(start)

        assert "vault_lease" not in capture["payload"] and capture["payload"]["stream_link"] is True
        assert seat_registry.get("mcp_1").lease_hash == record.lease_hash

    def test_an_mcp_server_seat_that_died_is_started_again_with_a_fresh_lease(self, capture, seat_registry, monkeypatch) -> None:
        """Found on dev-ovh: the VM was killed, the record still said running under a live lease, and every start was refused."""
        backend = self._backend()
        capture["response"] = {"success": True, "snapshot_id": "mcp-server.small-1", "link": {"host": "h", "port": 7788, "secret": "s"}}
        start = SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme",
                          options={"service_id": "github", "instance_key": "k", "stream_link": True})
        backend.start_seat(start)
        first = seat_registry.get("mcp_1").lease_hash
        sent: list = []

        def _request(payload: Dict[str, Any]) -> Dict[str, Any]:
            sent.append(dict(payload))
            if "vault_lease" not in payload:
                return {"success": False, "error": "a stream-link seat needs the Valkey gateway, its lease and its tenant"}
            return {"success": True, "snapshot_id": "mcp-server.small-1", "link": {"host": "h", "port": 7788, "secret": "s2"}}

        monkeypatch.setattr(backend, "_request", _request)

        result = backend.start_seat(start)

        assert result["success"] and len(sent) == 2 and "vault_lease" not in sent[0]
        assert seat_registry.verify_lease(sent[1]["vault_lease"]).seat_id == "mcp_1"
        assert seat_registry.get("mcp_1").lease_hash != first

    def test_a_failed_start_kills_the_reserved_lease(self, capture, seat_registry, monkeypatch) -> None:
        backend = self._backend()
        capture["response"] = {"success": False, "error": "no golden"}
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", blank=True, tenant_id="acme"))
        assert seat_registry.verify_lease(capture["payload"]["vault_lease"]) is None
        assert seat_registry.get("core_w1") is None


class TestShelfBeyondOneHost:
    def test_a_snapshot_hint_rides_every_kind_of_start(self, capture) -> None:
        backend = FirecrackerSeatBackend(base_url="http://kvm:9400")
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme", snapshot_hint="tenant-acme-1726400300"))
        assert capture["payload"]["snapshot_hint"] == "tenant-acme-1726400300" and capture["payload"]["shelf"] == "tenant"
        backend.start_seat(SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme", snapshot_hint="mcp-server-playwright-i-abc-1726400302", options={"service_id": "playwright", "instance_key": "k"}))
        assert capture["payload"]["snapshot_hint"] == "mcp-server-playwright-i-abc-1726400302"
        backend.start_seat(SeatStart(role="workspace", seat_id="workspace_1", tenant_id="acme", snapshot_hint="workspace-ws-1-1726400303", options={"image_stack": "ws", "volume_id": "ws-1", "workspace_key": "wk", "owner_seat_id": "core_w1"}))
        assert capture["payload"]["snapshot_hint"] == "workspace-ws-1-1726400303"
        backend.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme", snapshot_hint="media-media_1-1726400304"))
        assert capture["payload"]["snapshot_hint"] == "media-media_1-1726400304" and capture["payload"]["shelf"] == "media"
        backend.start_seat(SeatStart(role="device_broker", seat_id="broker_1", tenant_id="acme", snapshot_hint="device_broker-broker_1-1726400305"))
        assert capture["payload"]["snapshot_hint"] == "device_broker-broker_1-1726400305"
        assert capture["payload"]["shelf"] == "device_broker" and capture["payload"]["instance_key"] == "broker_1"
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))
        assert "snapshot_hint" not in capture["payload"]

    def test_every_seat_start_the_fleet_hints_takes_the_hint(self, capture) -> None:
        """The fleet adds ``snapshot_hint`` when it restores a seat's warm version; every role's start sends it on."""
        backend = FirecrackerSeatBackend("http://kvm:9400")
        starts = [
            SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"),
            SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "b", "image_ref": "r@sha256:1", "namespace": "b"}),
            SeatStart(role="media", seat_id="media_1", tenant_id="acme"),
            SeatStart(role="device_broker", seat_id="broker_1", tenant_id="acme"),
            SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme",
                      options={"service_id": "s", "instance_key": "k"}),
            SeatStart(role="workspace", seat_id="workspace_1", tenant_id="acme",
                      options={"image_stack": "py", "volume_id": "v", "workspace_key": "k", "owner_seat_id": "core_w1"}),
        ]
        for start in starts:
            backend.start_seat(start.with_hint(f"{start.role}-version-1"))
            assert capture["payload"]["snapshot_hint"] == f"{start.role}-version-1", start.role

    def test_push_snapshot_asks_the_host_and_waits(self, capture) -> None:
        backend = FirecrackerSeatBackend(base_url="http://kvm:9400", token="t")
        capture["response"] = {"success": True, "queued": ["tenant-acme-1726400300"], "idle": True, "pushed": True, "volume_pushed": False}
        answer = backend.push_snapshot("tenant-acme-1726400300", volume_id="ws-1", wait_seconds=30.0)
        assert capture["url"] == "http://kvm:9400/shelf/push" and capture["headers"]["Authorization"] == "Bearer t"
        assert capture["payload"] == {"snapshot_id": "tenant-acme-1726400300", "volume_id": "ws-1", "wait_seconds": 30.0}
        assert answer["pushed"] is True and answer["volume_pushed"] is False

    def test_no_answer_from_the_agent_is_host_unreachable(self, monkeypatch) -> None:
        def _down(*_a: Any, **_k: Any) -> Any:
            raise ConnectionError("connect failed")

        monkeypatch.setattr(fc_mod, "portal_request", _down)
        backend = FirecrackerSeatBackend(base_url="http://kvm:9400")
        assert backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))["note"] == "host_unreachable"
        assert backend.push_snapshot("tenant-acme-1")["note"] == "host_unreachable"

    def test_a_hibernate_of_a_seat_the_host_does_not_run_keeps_its_hibernated_record(self, capture, seat_registry) -> None:
        backend = FirecrackerSeatBackend(base_url="http://kvm:9400")
        registry = seat_registry
        registry.record_start("media_1", role="media", tenant_id="acme", host_id="fc-host-1")
        registry.record_release("media_1", "hibernated", snapshot_id="media-media_1-1726400300")
        capture["response"] = {"success": True, "note": "not_running"}
        backend.hibernate_seat("media_1", "acme")  # a second release of an idle tenant
        record = registry.get("media_1")
        assert record is not None and record.state == "hibernated" and record.snapshot_id == "media-media_1-1726400300"

    def test_a_stop_on_one_host_never_retires_the_record_of_a_seat_now_on_another(self, capture, seat_registry) -> None:
        # After a fail-over a seat's stable id (an MCP server seat's) names its replacement on fc-host-1;
        # the fence stops the leftover on dev-seat-2 through dev-seat-2's backend.
        seat_registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="fc-host-1")
        leftover_host = FirecrackerSeatBackend(base_url="http://b:9400")
        leftover_host.registry_host_id = "dev-seat-2"
        capture["response"] = {"success": True}
        leftover_host.stop_seat("mcp_1")
        record = seat_registry.get("mcp_1")
        assert record is not None and record.host_id == "fc-host-1" and record.state == "running"
        # The seat's own host still retires it.
        own = FirecrackerSeatBackend(base_url="http://a:9400")
        own.registry_host_id = "fc-host-1"
        own.stop_seat("mcp_1")
        assert seat_registry.get("mcp_1") is None

    def test_the_observation_lists_what_the_bucket_has(self) -> None:
        shelf = {
            "seats": [],
            "snapshots": [
                {"snapshot_id": "tenant-acme-1", "pushed": True, "bake_stale": False},
                {"snapshot_id": "tenant-acme-2", "pushed": False, "bake_stale": True},
                {"snapshot_id": "blank-1", "pushed": False},
            ],
            "shelf_sync": {"configured": True, "queued": 1, "busy": "version:tenant-acme-2", "done": 4, "errors": {}},
            "valkey_handoffs": ["acme"],
        }
        observation = FirecrackerSeatBackend.shelf_observation(shelf)
        assert observation["pushed_snapshot_ids"] == ["tenant-acme-1"] and observation["stale_snapshot_ids"] == ["tenant-acme-2"]
        assert observation["shelf_sync"]["queued"] == 1
        assert observation["valkey_handoffs"] == ["acme"]  # the fleet hands off again a sleeping Valkey missing from it
        # An agent that does not list its goldens says nothing of them: None, not "all recut".
        assert observation["stale_goldens"] is None
        assert FirecrackerSeatBackend.shelf_observation({**shelf, "stale_goldens": ["blank"]})["stale_goldens"] == ["blank"]
        # The workspace volumes the host holds, by the bytes each takes on its disk.
        held = FirecrackerSeatBackend.shelf_observation({**shelf, "volumes": [
            {"volume_id": "ws-acme-1", "size_bytes": 5 << 30, "allocated_bytes": 812646400}]})
        assert held["volume_bytes"] == {"ws-acme-1": 812646400} and observation["volume_bytes"] == {}

    def test_the_observation_lists_the_hosts_goldens_by_kind_and_class(self) -> None:
        shelf = {"seats": [], "snapshots": [
            {"snapshot_id": "bundle.large-1", "kind": "bundle", "size_class": "large", "bake_stale": True},
            {"snapshot_id": "mcp-server.small-1", "kind": "mcp_server", "size_class": "small"},
            {"snapshot_id": "tenant-acme-1", "kind": "tenant", "tenant_id": "acme"},
        ]}
        assert FirecrackerSeatBackend.shelf_observation(shelf)["goldens"] == [
            {"snapshot_id": "bundle.large-1", "kind": "bundle", "size_class": "large", "stale": True},
            {"snapshot_id": "mcp-server.small-1", "kind": "mcp_server", "size_class": "small", "stale": False},
        ]


class TestLeaseSurvivesAReEnsure:
    """An ensure of a seat that already runs must not reserve again: that would drop the running
    seat's lease and leave its record in ``starting``."""

    def _backend(self, seat_registry):
        backend = FirecrackerSeatBackend(base_url="http://kvm:9400")
        backend.registry_host_id = "fc-host-1"
        return backend

    def test_an_ensure_of_a_running_seat_keeps_its_lease_and_its_record(self, capture, seat_registry) -> None:
        backend = self._backend(seat_registry)
        seat_registry.reserve("media_1", role="media", tenant_id="acme", host_id="fc-host-1")
        seat_registry.record_start("media_1", role="media", tenant_id="acme", host_id="fc-host-1")
        before = seat_registry.get("media_1")
        assert before.state == "running" and before.lease_hash
        capture["response"] = {"success": True, "note": "already_running"}
        backend.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
        assert "vault_lease" not in capture["payload"]
        after = seat_registry.get("media_1")
        assert (after.state, after.lease_hash) == ("running", before.lease_hash)
        assert after.generation == before.generation + 1

    def test_a_stale_running_record_is_retired_and_the_start_retried_with_a_fresh_lease(self, capture, seat_registry, monkeypatch) -> None:
        backend = self._backend(seat_registry)
        seat_registry.reserve("media_1", role="media", tenant_id="acme", host_id="fc-host-1")
        seat_registry.record_start("media_1", role="media", tenant_id="acme", host_id="fc-host-1")
        old_hash = seat_registry.get("media_1").lease_hash
        payloads = []

        def _fake(method, url, **kwargs):
            payloads.append(dict(kwargs.get("json") or {}))
            body = {"success": True} if "vault_lease" in (kwargs.get("json") or {}) else {"success": False, "error": "carries none"}
            return _FakeResponse(body)

        monkeypatch.setattr(fc_mod, "portal_request", _fake)
        result = backend.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
        assert result["success"] is True and len(payloads) == 2 and "vault_lease" in payloads[1]
        record = seat_registry.get("media_1")
        assert record.state == "running" and record.lease_hash and record.lease_hash != old_hash


class TestAValkeyRunningUnderAReleasedRecordIsTakenBack:
    """G543: the platform was killed while a tenant Valkey's start was in flight. The host finished the start,
    the record stayed hibernated, and the next ensure's ``already_running`` only touched it: the Valkey ran
    for days with no idle release, so its volume was never uploaded. The answer now records the start."""

    _OPTIONS = {"volume_id": "valkey_ab12", "size_class": "small", "valkey_password": "p"}
    _SERVICE = {"host": "10.77.0.9", "port": 6379, "gateway": {"host": "10.40.0.1", "port": 6390, "db": 0}}

    def _hibernated(self, capture, seat_registry, host_id: str = "fc-host-1") -> FirecrackerSeatBackend:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.registry_host_id = "fc-host-1"
        seat_registry.record_start("valkey_ab12", role="valkey", tenant_id="acme", host_id=host_id,
                                   fields={"volume_id": "valkey_ab12", "size_class": "small"})
        seat_registry.record_release("valkey_ab12", "hibernated", snapshot_id="valkey-valkey_ab12-1797523928")
        return backend

    def test_an_already_running_answer_for_a_record_released_here_records_the_start(self, capture, seat_registry) -> None:
        backend = self._hibernated(capture, seat_registry)
        capture["response"] = {"success": True, "note": "already_running", "snapshot_id": "valkey-valkey_ab12-1797523928",
                               "service": self._SERVICE}
        backend.start_seat(SeatStart(role="valkey", seat_id="valkey_ab12", tenant_id="acme", options=self._OPTIONS))
        record = seat_registry.get("valkey_ab12")
        assert (record.state, record.host_id) == ("running", "fc-host-1")
        assert record.fields["volume_id"] == "valkey_ab12" and record.fields["service_host"] == "10.77.0.9"
        assert record.fields["gateway_port"] == "6390"

    def test_an_already_running_answer_for_a_record_released_on_another_host_only_touches_it(self, capture, seat_registry) -> None:
        backend = self._hibernated(capture, seat_registry, host_id="fc-host-2")
        before = seat_registry.get("valkey_ab12")
        capture["response"] = {"success": True, "note": "already_running", "service": self._SERVICE}
        backend.start_seat(SeatStart(role="valkey", seat_id="valkey_ab12", tenant_id="acme", options=self._OPTIONS))
        after = seat_registry.get("valkey_ab12")
        assert (after.state, after.host_id, after.snapshot_id) == ("hibernated", "fc-host-2", before.snapshot_id)
        assert volume_copy(seat_registry, "valkey_ab12").host == ""  # what runs here never becomes the volume's newest copy
        assert after.generation == before.generation + 1

    def test_an_already_running_answer_for_a_running_record_only_touches_it(self, capture, seat_registry) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.registry_host_id = "fc-host-1"
        capture["response"] = {"success": True, "snapshot_id": "valkey.small-1", "service": self._SERVICE}
        backend.start_seat(SeatStart(role="valkey", seat_id="valkey_ab12", tenant_id="acme", options=self._OPTIONS))
        before = seat_registry.get("valkey_ab12")
        capture["response"] = {"success": True, "note": "already_running", "service": self._SERVICE}
        backend.start_seat(SeatStart(role="valkey", seat_id="valkey_ab12", tenant_id="acme", options=self._OPTIONS))
        after = seat_registry.get("valkey_ab12")
        assert (after.state, after.run_started_at) == ("running", before.run_started_at)
        assert after.generation == before.generation + 1


class TestATimedOutStartIsNotAnUnreachableHost:
    """Review item 20: a read timeout was reported as host_unreachable, so a fleet started the
    same seat on the next host while the first finished it, and the reservation was deleted."""

    def test_a_connect_failure_is_unreachable_and_a_read_timeout_is_timed_out(self, monkeypatch, seat_registry) -> None:
        import httpx

        backend = FirecrackerSeatBackend(base_url="http://kvm:9400")
        for exc, note in ((httpx.ConnectError("refused"), "host_unreachable"), (httpx.ConnectTimeout("slow connect"), "host_unreachable"),
                          (httpx.ReadTimeout("slow restore"), "timed_out"), (ValueError("odd"), None)):
            def _raise(*_a, _exc=exc, **_k):
                raise _exc
            monkeypatch.setattr(fc_mod, "portal_request", _raise)
            assert backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme")).get("note") == note

    def test_a_timed_out_start_keeps_its_reservation_until_the_reconcile_settles_it(self, monkeypatch, seat_registry) -> None:
        import httpx

        backend = FirecrackerSeatBackend(base_url="http://kvm:9400")
        backend.registry_host_id = "fc-host-1"

        def _slow(*_a, **_k):
            raise httpx.ReadTimeout("slow restore")

        monkeypatch.setattr(fc_mod, "portal_request", _slow)
        assert backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))["note"] == "timed_out"
        assert backend.start_seat(SeatStart(role="worker", seat_id="core_w2", tenant_id="acme"))["note"] == "timed_out"
        assert seat_registry.get("core_w1").state == "starting"  # not deleted while the host may still finish it
        monkeypatch.setattr(type(seat_registry), "RECONCILE_GRACE_SECONDS", 0.0)
        report = seat_registry.reconcile("fc-host-1", ["core_w1"], act=True)
        assert report["starting_promoted"] == ["core_w1"] and report["starting_abandoned"] == ["core_w2"]
        assert seat_registry.get("core_w1").state == "running" and seat_registry.get("core_w2") is None



class TestBundleSeats:
    IMAGE = "reg.example/motet-bundle-worker-sales@sha256:" + "a" * 64

    def test_a_bundle_seat_start_names_its_shelf_disk_bundle_and_lease(self, capture, seat_registry) -> None:
        from motet.core.bundles.hosting import bundle_packages_disk_name

        backend = FirecrackerSeatBackend("http://kvm:9400")
        result = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", concurrency=3, options={"bundle_id": "sales", "image_ref": self.IMAGE, "namespace": "sales", "namespace": "sales"}))
        assert result["success"] is True
        session = seat_registry.verify_lease(capture["payload"].pop("vault_lease"))
        assert session.role == "bundle" and session.bundle_id == "sales" and session.tenant_id == "acme"
        assert session.namespace == "sales"  # the gateway grants this namespace's state
        disk = bundle_packages_disk_name(self.IMAGE)
        assert capture["payload"] == {
            "seat_id": "bundle_1", "action": "start", "shelf": "bundle", "tenant_id": "acme",
            "instance_key": "bundle_1", "bundle": disk, "bundle_id": "sales", "concurrency": 3,
        }
        record = seat_registry.get("bundle_1")
        assert record.role == "bundle" and record.instance_key == "bundle_1"
        fields = dict(record.fields)
        # The wrapped shelf key the start carried (test_seat_shelf_keys.py) rides with the record's fields.
        assert json.loads(fields.pop("shelf_key"))["key_id"] == capture["shelf_key"]["key_id"]
        assert fields == {"bundle_id": "sales", "image_ref": self.IMAGE, "bundle_disk": disk, "namespace": "sales"}

    def test_the_packages_disk_is_named_apart_from_a_full_export(self) -> None:
        from motet.core.bundles.hosting import bundle_disk_name, bundle_packages_disk_name

        assert bundle_packages_disk_name(self.IMAGE) != bundle_disk_name(self.IMAGE)
        assert bundle_packages_disk_name(self.IMAGE) == bundle_disk_name(self.IMAGE + "#packages")
        assert bundle_packages_disk_name("") == ""

    def test_a_hibernate_names_the_quiesce_wait_its_caller_asks_for(self, capture, seat_registry) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": self.IMAGE, "namespace": "sales"}))
        capture["response"] = {"success": True, "snapshot_id": "bundle-bundle_1-1726400000"}
        backend.hibernate_seat("bundle_1", "acme", force=True, quiesce_wait_seconds=15)
        assert capture["payload"] == {"seat_id": "bundle_1", "action": "stop", "hibernate": True, "tenant_id": "acme",
                                      "force_front": True, "quiesce_wait_seconds": 15.0}

    def test_a_bundle_seat_hibernates_and_its_packages_disk_is_built_on_request(self, capture, seat_registry) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": self.IMAGE, "namespace": "sales"}))
        capture["response"] = {"success": True, "snapshot_id": "bundle-bundle_1-1726400000"}
        backend.hibernate_seat("bundle_1", "acme")
        assert capture["payload"] == {"seat_id": "bundle_1", "action": "stop", "hibernate": True, "tenant_id": "acme"}
        record = seat_registry.get("bundle_1")
        assert record.state == "hibernated" and record.snapshot_id == "bundle-bundle_1-1726400000"
        backend.build_bundle_disk(self.IMAGE, packages_only=True)
        assert capture["url"].endswith("/bundles/build") and capture["payload"]["packages_only"] is True

    def test_retiring_a_running_bundle_seat_terminates_it_and_drops_its_record(self, capture, seat_registry) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": self.IMAGE, "namespace": "sales"}))

        out = backend.discard_seat("bundle_1")

        assert out["success"] and out["outcome"] == "discarded" and out["snapshot_id"] == ""
        assert capture["payload"] == {"seat_id": "bundle_1", "action": "stop", "timeout_seconds": 30}
        assert seat_registry.get("bundle_1") is None

    def test_retiring_a_shelved_bundle_seat_forgets_the_snapshot_its_record_names(
        self, capture, seat_registry, monkeypatch
    ) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": self.IMAGE, "namespace": "sales"}))
        capture["response"] = {"success": True, "snapshot_id": "bundle-bundle_1-1726400000"}
        backend.hibernate_seat("bundle_1", "acme")
        forgotten = []
        monkeypatch.setattr(backend, "forget_snapshot", lambda sid, volume_id="", **_: forgotten.append(sid) or {"success": True})
        capture["response"] = {"success": True, "note": "not_running"}

        out = backend.discard_seat("bundle_1")

        assert out["success"] and out["snapshot_forgotten"]
        assert forgotten == ["bundle-bundle_1-1726400000"]
        assert seat_registry.get("bundle_1") is None

    def test_retiring_a_seat_that_started_from_the_golden_reports_the_golden_kept(
        self, capture, seat_registry, monkeypatch
    ) -> None:
        """The record of a seat that never hibernated names the golden; the host keeps it (dev, 2026-09-29)."""
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"success": True, "snapshot_id": "bundle-1790712089"}
        backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": self.IMAGE, "namespace": "sales"}))
        monkeypatch.setattr(backend, "forget_snapshot", lambda sid, volume_id="", **_: {"success": True, "note": "golden_kept"})
        capture["response"] = {"success": True}

        out = backend.discard_seat("bundle_1")

        assert out["success"] and out["outcome"] == "discarded"
        assert out["snapshot_forgotten"] is False and out["snapshot_note"] == "golden_kept"
        assert seat_registry.get("bundle_1") is None

    def test_a_retire_the_host_refuses_keeps_the_record(self, capture, seat_registry) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": self.IMAGE, "namespace": "sales"}))
        capture["response"] = {"success": False, "error": "agent busy"}

        out = backend.discard_seat("bundle_1")

        assert not out["success"] and "agent busy" in out["error"]
        assert seat_registry.get("bundle_1") is not None


class TestSeatLogTail:
    def test_the_tail_asks_the_agent_for_the_named_seats(self, capture) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        capture["response"] = {"lines": [{"line": "hello", "rt": 2.5}, "not a line"], "host_time": 3.0}
        lines = backend.seat_log_tail(["bundle_1", "core_w_1"], after=1.25, limit=200)
        assert lines == [{"line": "hello", "rt": 2.5}]
        assert capture["method"] == "GET"
        assert capture["url"] == "http://kvm:9400/seats/logs?seat_ids=bundle_1%2Ccore_w_1&after=1.25&limit=200"

    def test_a_host_that_cannot_answer_raises(self, monkeypatch) -> None:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        monkeypatch.setattr(fc_mod, "portal_request", lambda *a, **k: _FakeResponse({}, status_code=503))
        with pytest.raises(httpx.HTTPStatusError):
            backend.seat_log_tail(["bundle_1"], after=0.0, limit=10)


class TestTenantValkeySeats:
    """A tenant's own Valkey: the password goes to the host only; the record keeps where the gateway reaches it."""

    def test_the_start_sends_the_password_and_records_the_service_but_never_the_password(
        self, capture, seat_registry
    ) -> None:
        from motet.core.distributed.seats.roles import valkey_seat_id

        backend = FirecrackerSeatBackend("http://kvm:9400")
        seat_id = valkey_seat_id("acme")
        capture["response"] = {"success": True, "snapshot_id": "valkey.small-1", "size_class": "small",
                               "service": {"host": "10.77.6.2", "port": 6379}}
        start = SeatStart(role="valkey", seat_id=seat_id, tenant_id="acme",
                          options={"volume_id": seat_id, "valkey_password": "pw-acme"})
        assert "pw-acme" not in repr(start)
        result = backend.start_seat(start)
        assert capture["payload"] == {
            "seat_id": seat_id, "action": "start", "shelf": "valkey", "tenant_id": "acme", "volume_id": seat_id,
            "size_class": "small", "valkey_password": "pw-acme", "volume_local": True,
        }
        assert result["service"] == {"host": "10.77.6.2", "port": 6379}
        record = seat_registry.get(seat_id)
        assert record.role == "valkey" and record.size_class == "small"
        assert {k: record.fields[k] for k in ("volume_id", "service_host", "service_port")} == {
            "volume_id": seat_id, "service_host": "10.77.6.2", "service_port": "6379"}
        assert "pw-acme" not in repr(record) and "valkey_password" not in record.fields

    def test_a_start_without_its_password_or_volume_is_refused_before_any_host(self) -> None:
        with pytest.raises(ValueError, match="needs valkey_password"):
            SeatStart(role="valkey", seat_id="valkey_1", tenant_id="acme", options={"volume_id": "valkey_1"})
        with pytest.raises(ValueError, match="needs volume_id"):
            SeatStart(role="valkey", seat_id="valkey_1", tenant_id="acme", options={"valkey_password": "pw"})


class TestAResetCallNamesItsCause:
    """2026-12-03 dev-ovh: about one wake in 100 failed with ``error=`` empty. httpx's ReadError from a reset
    socket has no text of its own; the cause, the type and the traceback must reach the log and the result."""

    @staticmethod
    def _reset(*_a: Any, **_k: Any) -> _FakeResponse:
        # The shape seen against uvicorn: httpx.ReadError('') from httpcore.ReadError('') from the reset.
        import httpcore

        try:
            try:
                raise ConnectionResetError(104, "Connection reset by peer")
            except ConnectionResetError as reset:
                raise httpcore.ReadError("") from reset
        except httpcore.ReadError as inner:
            raise httpx.ReadError("") from inner

    def test_the_log_and_the_result_name_the_type_and_the_cause(self, monkeypatch) -> None:
        from structlog.testing import capture_logs

        monkeypatch.setattr(fc_mod, "portal_request", self._reset)
        backend = FirecrackerSeatBackend("http://kvm:9400")
        with capture_logs() as logs:
            result = backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))
        assert result["success"] is False and "note" not in result
        assert result["error"] == "ReadError (from ConnectionResetError: [Errno 104] Connection reset by peer)"
        entry = next(e for e in logs if e["event"] == "lifecycle_firecracker_backend_exception")
        assert entry["error_type"] == "ReadError" and entry["exc_info"] is True
        assert "ConnectionResetError" in entry["error"] and entry["action"] == "start"

    def test_an_exception_with_text_keeps_it(self) -> None:
        assert fc_mod._describe(ValueError("odd")) == "ValueError: odd"
        assert fc_mod._describe(TimeoutError()) == "TimeoutError"
        try:
            raise httpx.ReadError("")
        except httpx.ReadError as bare:
            assert fc_mod._describe(bare) == "ReadError"


class TestAgentKeepAlive:
    """The agent (uvicorn) closes an idle connection after its keep-alive; at equal values a start can go out on a
    connection being closed and fail with a reset. The runtime's pool must let go of it first."""

    def test_every_agent_call_uses_the_agent_pool(self, monkeypatch) -> None:
        seen: list = []

        def _fake(method: str, url: str, **kwargs: Any) -> _FakeResponse:
            seen.append(kwargs.get("limits"))
            return _FakeResponse({"success": True, "seats": []})

        monkeypatch.setattr(fc_mod, "portal_request", _fake)
        backend = FirecrackerSeatBackend("http://kvm:9400")
        backend.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))
        backend.running_seat_ids()
        assert seen and all(limits is fc_mod.AGENT_LIMITS for limits in seen)
        assert fc_mod.AGENT_LIMITS.keepalive_expiry == fc_mod.AGENT_KEEPALIVE_SECONDS

    def test_the_pool_lets_go_before_the_agent_closes(self) -> None:
        import ast
        from pathlib import Path

        main = Path(__file__).resolve().parents[3] / "hosting" / "firecracker" / "src" / "motet_firecracker" / "main.py"
        tree = ast.parse(main.read_text())
        agent = next(node.value.value for node in tree.body if isinstance(node, ast.Assign)
                     and any(getattr(t, "id", None) == "KEEP_ALIVE_SECONDS" for t in node.targets))
        assert "timeout_keep_alive=KEEP_ALIVE_SECONDS" in main.read_text()
        # A margin of seconds, not a hair: a busy worker loop can be late by hundreds of milliseconds.
        assert fc_mod.AGENT_KEEPALIVE_SECONDS <= agent - 2
