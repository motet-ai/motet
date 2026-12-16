"""
Motet - Running Workspace Link Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    How the platform reaches a workspace seat it did not start, without
    waking it: ``FirecrackerSeatBackend.running_link`` asks its host's
    ``GET /seats/{seat_id}/link`` with the agent token and answers None for
    anything but a running workspace or a host that does not answer; the
    fleet asks only the host the seat's record names; and
    ``running_workspace_link`` checks the record is the tenant's workspace
    seat, prefers the host's routable address and never starts anything.

Dependencies:
    - motet.core.distributed.seats.backends_firecracker: the per-host backend
    - motet.core.distributed.seats.backends_fleet: the fleet's routing
    - motet.core.distributed.seats.lifecycle: ``running_workspace_link``
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore

Usage:
    pytest tests/unit/distributed/test_running_workspace_link.py -q

Notes:
    - No host is reached: ``portal_request`` is patched, and the fleet's
      per-host backends are stand-ins that fail on any start.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest

from motet.core.distributed.seats import backends_firecracker as fc_mod
from motet.core.distributed.seats import backends_fleet as fleet_mod
from motet.core.distributed.seats.lifecycle import running_workspace_link
from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry, set_seat_registry

pytestmark = pytest.mark.unit

SLOT_LINK = {"host": "10.77.4.2", "port": 7788, "secret": "life-secret", "proof": "tls-psk"}
ROUTABLE_LINK = {**SLOT_LINK, "routable": {"host": "10.8.0.3", "port": 21008}}


class _Resp:
    def __init__(self, body: Dict[str, Any], status_code: int = 200) -> None:
        self._body, self.status_code, self.content = body, status_code, b"x"

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("refused", request=httpx.Request("GET", "http://h/x"),
                                        response=httpx.Response(self.status_code))

    def json(self) -> Dict[str, Any]:
        return self._body


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> SeatRegistry:
    monkeypatch.delenv("MOTET_LIFECYCLE_FC_BASE_URL", raising=False)
    monkeypatch.delenv("MOTET_LIFECYCLE_FC_HOSTS", raising=False)
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _asked(monkeypatch: pytest.MonkeyPatch, answer: Any) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def _request(method: str, url: str, **kwargs: Any) -> Any:
        calls.append({"method": method, "url": url, "auth": kwargs.get("headers", {}).get("Authorization"),
                      "timeout": kwargs.get("timeout")})
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(fc_mod, "portal_request", _request)
    return calls


# --- one Firecracker host ---

def test_a_host_asks_its_agent_for_the_running_link_with_the_agent_token(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _asked(monkeypatch, _Resp({"running": True, "link": ROUTABLE_LINK}))
    backend = fc_mod.FirecrackerSeatBackend("http://seat-host:9400", token="agent-t0k")
    assert backend.running_link("workspace_ab12") == ROUTABLE_LINK
    assert [(c["method"], c["url"], c["auth"]) for c in calls] == [
        ("GET", "http://seat-host:9400/seats/workspace_ab12/link", "Bearer agent-t0k")]
    assert calls[0]["timeout"].read == backend.RUNNING_LINK_TIMEOUT_SECONDS  # a read, not a start's minutes


@pytest.mark.parametrize("answer", [
    _Resp({"running": False, "note": "not_running"}),
    _Resp({"running": False, "note": "starting"}),
    _Resp({"running": True, "link": {"host": "10.77.4.2", "port": 7788}}),  # no secret: nothing to dial with
    _Resp({}, status_code=401),
    OSError("connection refused"),
])
def test_a_host_that_has_no_running_workspace_or_does_not_answer_is_none(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    calls = _asked(monkeypatch, answer)
    assert fc_mod.FirecrackerSeatBackend("http://seat-host:9400").running_link("workspace_ab12") is None
    assert [c["method"] for c in calls] == ["GET"]  # one question, and never a POST /lifecycle


# --- the fleet ---

class _Host:
    def __init__(self, host: SeatHost, link: Optional[Dict[str, Any]]) -> None:
        self.registry_host_id, self.registry_agent_url, self.link = host.host_id, host.agent_url, link
        self.asked: List[str] = []

    def running_link(self, seat_id: str) -> Optional[Dict[str, Any]]:
        self.asked.append(seat_id)
        return self.link

    def start_seat(self, *_a: Any, **_k: Any) -> Any:
        pytest.fail("a link question started a seat")


def _fleet(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch, links: Dict[str, Any]) -> fleet_mod.FirecrackerSeatFleet:
    for host_id in links:
        registry.upsert_host(SeatHost(host_id=host_id, agent_url=f"http://{host_id}:9400"))
    fleet = fleet_mod.FirecrackerSeatFleet(timeout_seconds=30, token="t")
    monkeypatch.setattr(fleet, "backend_for",
                        lambda host: fleet._backends.setdefault(host.host_id, _Host(host, links.get(host.host_id))))
    return fleet


def _workspace(registry: SeatRegistry, seat_id: str = "workspace_ab12", *, host_id: str = "seat-2", tenant_id: str = "acme",
               role: str = "workspace") -> None:
    registry.record_start(seat_id, role=role, tenant_id=tenant_id, host_id=host_id, owner="core_w1")


def test_the_fleet_asks_only_the_host_the_record_names(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet = _fleet(registry, monkeypatch, {"seat-1": None, "seat-2": ROUTABLE_LINK})
    _workspace(registry, host_id="seat-2")
    assert fleet.running_link("workspace_ab12") == ROUTABLE_LINK
    hosts = fleet.backends()
    assert hosts["seat-2"].asked == ["workspace_ab12"] and hosts["seat-1"].asked == []


def test_the_fleet_answers_none_for_a_seat_it_does_not_place(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet = _fleet(registry, monkeypatch, {"seat-1": ROUTABLE_LINK})
    assert fleet.running_link("workspace_unknown") is None  # no record: no default host is asked
    _workspace(registry, host_id="seat-gone")
    assert fleet.running_link("workspace_ab12") is None
    assert fleet.backends()["seat-1"].asked == []


# --- running_workspace_link ---

def test_the_platform_gets_the_routable_address_and_the_secret(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet = _fleet(registry, monkeypatch, {"seat-2": ROUTABLE_LINK})
    _workspace(registry)
    assert running_workspace_link("acme", "workspace_ab12", backend=fleet) == {
        "host": "10.8.0.3", "port": 21008, "secret": "life-secret", "proof": "tls-psk", "host_id": "seat-2"}


def test_a_host_without_a_link_port_base_answers_the_slot_address(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet = _fleet(registry, monkeypatch, {"seat-2": SLOT_LINK})
    _workspace(registry)
    assert running_workspace_link("acme", "workspace_ab12", backend=fleet) == {
        "host": "10.77.4.2", "port": 7788, "secret": "life-secret", "proof": "tls-psk", "host_id": "seat-2"}


def test_the_selected_backend_is_asked_when_none_is_given(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: List[str] = []
    backend = SimpleNamespace(running_link=lambda seat_id: asked.append(seat_id) or dict(SLOT_LINK, host="motet-seat-workspace_ab12"))
    monkeypatch.setattr("motet.core.distributed.seats.backends.get_lifecycle_backend", lambda: backend)
    _workspace(registry, host_id="local")
    link = running_workspace_link("acme", "workspace_ab12")
    assert link is not None and link["host"] == "motet-seat-workspace_ab12" and asked == ["workspace_ab12"]


def test_a_seat_that_is_not_the_tenants_workspace_is_never_asked_about(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet = _fleet(registry, monkeypatch, {"seat-2": ROUTABLE_LINK})
    _workspace(registry, "core_w1", role="worker")
    _workspace(registry, "workspace_other", tenant_id="globex")
    assert running_workspace_link("acme", "workspace_missing", backend=fleet) is None
    assert running_workspace_link("acme", "core_w1", backend=fleet) is None
    assert running_workspace_link("acme", "workspace_other", backend=fleet) is None
    assert fleet.backends()["seat-2"].asked == []


def test_a_seat_that_does_not_run_or_a_host_that_fails_is_none(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    _workspace(registry)
    assert running_workspace_link("acme", "workspace_ab12", backend=SimpleNamespace(running_link=lambda _s: None)) is None

    def _boom(_seat_id: str) -> Any:
        raise RuntimeError("host gone")

    assert running_workspace_link("acme", "workspace_ab12", backend=SimpleNamespace(running_link=_boom)) is None
    assert running_workspace_link("acme", "workspace_ab12",
                                  backend=SimpleNamespace(running_link=lambda _s: {"host": "h", "secret": "s"})) is None


def test_an_unreadable_registry_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down() -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry",
                        lambda: SimpleNamespace(get=lambda _s: _down()))
    backend = SimpleNamespace(running_link=lambda _s: pytest.fail("asked without a record"))
    assert running_workspace_link("acme", "workspace_ab12", backend=backend) is None
