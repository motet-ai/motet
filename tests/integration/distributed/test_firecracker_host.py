"""
Motet - Firecracker Host Agent Live Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    The restore contract asserted against a *serving*
    ``motet-firecracker`` on a KVM host: blank restore, hibernate into
    the tenant shelf, tenant restore from that snapshot and clone-of-two,
    expressed as assertions that can fail a run.

    The tests talk to the agent's wire contract only (``/healthz``,
    ``/shelf``, ``POST /lifecycle``). Calling an MCP tool through an MCP
    server seat needs a Redis-connected Motet client and stays in the lab
    (``fc_probe.py mcp-list``).

Dependencies:
    - requests: agent HTTP calls
    - a KVM host running ``motet-firecracker serve`` with ``golden blank``
      on its shelf

Usage:
    MOTET_FC_AGENT_URL=http://127.0.0.1:9400 \\
    MOTET_FC_HOST_TOKEN=... \\
    pytest -m requires_kvm tests/integration/distributed/test_firecracker_host.py -q

    # Env knobs:
    #   MOTET_FC_TEST_TENANT       tenant id for shelf entries (default fctest,
    #                              so a real tenant's warm snapshots are untouched)
    #   MOTET_FC_TEST_MAX_START_S  restore budget per start (default 60; reflink
    #                              hosts do it in 2-4 s, sparse-copy hosts ~50 s)
    #   MOTET_FC_TEST_TIMEOUT_S    per-call and per-test ceiling (default 900)
    #   MOTET_FC_TEST_LEASE        the vault lease each start carries (default sl_fctest)

Notes:
    - Skips as a module unless ``MOTET_FC_AGENT_URL`` is set and the agent
      answers ``/healthz``. Never collected into the unit lane.
    - The agent refuses a worker start with no vault lease, and no control
      plane issues one here, so the starts carry a made-up one. The vault and
      the Valkey gateway refuse it: serve the agent without
      ``MOTET_FC_GUEST_REDIS_GATEWAY_URL`` so a seat can reach Valkey.
    - Seat ids are ``core_fc_test_*`` and are
      stopped before and after the module so a failed run leaves no VM.
    - Hibernates write ``tenant-{tenant}-{ts}``
      shelf entries; ``motet-firecracker gc`` keeps the newest per alias.
    - Steps build on each other in file order. A step whose prerequisite
      failed skips instead of cascading.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional

import pytest
import requests

# Not ``distributed``: that marker makes the conftest demand a Compose
# stack, and this suite only needs the host agent.
pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_kvm,
    pytest.mark.slow,
]

AGENT_URL = os.environ.get("MOTET_FC_AGENT_URL", "").rstrip("/")
AGENT_TOKEN = os.environ.get("MOTET_FC_HOST_TOKEN") or os.environ.get(
    "MOTET_LIFECYCLE_FC_TOKEN", ""
)
TENANT = os.environ.get("MOTET_FC_TEST_TENANT", "fctest")
LEASE = os.environ.get("MOTET_FC_TEST_LEASE", "sl_fctest")
MAX_START_S = float(os.environ.get("MOTET_FC_TEST_MAX_START_S", "60"))
CALL_TIMEOUT_S = int(os.environ.get("MOTET_FC_TEST_TIMEOUT_S", "900"))

BLANK_1 = "core_fc_test_1"
BLANK_2 = "core_fc_test_2"
TENANT_SEAT = "core_fc_test_1"
ALL_SEATS = (BLANK_1, BLANK_2)

# pytest-timeout takes the closest marker; the conftest appends a 120 s
# one per item, so each test carries its own longer ceiling.
long_running = pytest.mark.timeout(CALL_TIMEOUT_S)

if not AGENT_URL:
    pytest.skip(
        "MOTET_FC_AGENT_URL unset; these run against a serving motet-firecracker",
        allow_module_level=True,
    )


# --- agent client -----------------------------------------------------------


class Agent:
    """Thin client for the host agent's wire contract."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url
        self.session = requests.Session()
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def healthz(self) -> Dict[str, Any]:
        resp = self.session.get(f"{self.base_url}/healthz", timeout=10)
        resp.raise_for_status()
        return resp.json()

    def shelf(self) -> Dict[str, Any]:
        resp = self.session.get(f"{self.base_url}/shelf", timeout=30)
        resp.raise_for_status()
        return resp.json()

    def lifecycle(self, **body: Any) -> Dict[str, Any]:
        resp = self.session.post(
            f"{self.base_url}/lifecycle", json=body, timeout=CALL_TIMEOUT_S
        )
        resp.raise_for_status()
        return resp.json()

    def start(
        self,
        worker_id: str,
        *,
        shelf: str,
        tenant_id: str = "",
        snapshot_id: str = "",
    ) -> Dict[str, Any]:
        return self.lifecycle(
            seat_id=worker_id,
            action="start",
            shelf=shelf,
            tenant_id=tenant_id,
            snapshot_id=snapshot_id,
            vault_lease=LEASE,
            timeout_seconds=300,
        )

    def stop(
        self, worker_id: str, *, hibernate: bool = False, tenant_id: str = ""
    ) -> Dict[str, Any]:
        return self.lifecycle(
            seat_id=worker_id,
            action="stop",
            hibernate=hibernate,
            tenant_id=tenant_id,
            timeout_seconds=300 if hibernate else 60,
        )

    def stop_all(self) -> None:
        for worker_id in ALL_SEATS:
            try:
                self.stop(worker_id)
            except requests.RequestException:
                pass

    def running(self) -> Dict[str, Dict[str, Any]]:
        return {
            seat["seat_id"]: seat
            for seat in self.shelf().get("seats", [])
            if seat.get("running")
        }

    def snapshot(self, snapshot_id: str) -> Optional[Dict[str, Any]]:
        for rec in self.shelf().get("snapshots", []):
            if rec.get("snapshot_id") == snapshot_id:
                return rec
        return None

    def aliases(self) -> set:
        return {rec.get("alias") for rec in self.shelf().get("snapshots", [])}


@pytest.fixture(scope="module")
def agent() -> Agent:
    client = Agent(AGENT_URL, AGENT_TOKEN)
    try:
        health = client.healthz()
    except requests.RequestException as exc:
        pytest.skip(f"motet-firecracker not reachable at {AGENT_URL}: {exc}")
    if health.get("status") != "ok":
        pytest.skip(f"agent unhealthy: {health}")
    client.stop_all()
    yield client
    client.stop_all()


# Results of earlier steps for later ones. A missing key means the
# earlier step failed; the dependent step skips instead of failing twice.
_state: Dict[str, Any] = {}


def _need(key: str) -> Any:
    if key not in _state:
        pytest.skip(f"prerequisite step '{key}' did not complete")
    return _state[key]


def _timed(fn, *args, **kwargs):
    started = time.monotonic()
    result = fn(*args, **kwargs)
    return result, time.monotonic() - started


def _assert_ok(result: Dict[str, Any], what: str) -> None:
    assert result.get("success") is True, f"{what} failed: {result}"
    assert result.get("method") == "firecracker"


# --- tests (file order matters) --------------------------------------------


@long_running
def test_healthz_says_only_that_the_agent_is_up(agent: Agent) -> None:
    assert agent.healthz() == {"status": "ok"}


@long_running
def test_shelf_has_the_blank_golden(agent: Agent) -> None:
    snapshots = agent.shelf().get("snapshots", [])
    aliases = {rec.get("alias") for rec in snapshots}
    assert None not in aliases, (
        "shelf records carry no `alias`: the serving agent predates the "
        f"versioned shelf; restart it on current code (ids: {[r.get('snapshot_id') for r in snapshots]})"
    )
    missing = {"blank"} - aliases
    assert not missing, (
        f"goldens missing from shelf: {sorted(missing)}; run "
        f"`motet-firecracker golden blank` (aliases: {sorted(aliases)})"
    )


@long_running
def test_blank_restore_comes_up_within_budget(agent: Agent) -> None:
    result, elapsed = _timed(agent.start, BLANK_1, shelf="blank")
    _assert_ok(result, "blank restore")
    assert result.get("shelf") == "blank"
    assert isinstance(result.get("slot"), int)
    assert result.get("note") != "already_running"
    timings = result.get("timings") or {}
    assert {"copy", "restore_s", "listen_s"} <= set(timings), (
        f"start response has no per-stage timings ({timings}); the serving "
        "agent predates them, restart it on current code"
    )
    assert elapsed <= MAX_START_S, f"blank restore took {elapsed:.1f}s: {timings}"
    running = agent.running()
    assert BLANK_1 in running and running[BLANK_1]["shelf"] == "blank"
    _state["blank_slot"] = result["slot"]


@long_running
def test_second_start_is_idempotent(agent: Agent) -> None:
    _need("blank_slot")
    result = agent.start(BLANK_1, shelf="blank")
    _assert_ok(result, "repeat start")
    assert result.get("note") == "already_running"
    assert result.get("slot") == _state["blank_slot"]


@long_running
def test_hibernate_writes_versioned_tenant_snapshot(agent: Agent) -> None:
    _need("blank_slot")
    result = agent.stop(TENANT_SEAT, hibernate=True, tenant_id=TENANT)
    _assert_ok(result, "hibernate")
    assert result.get("note") != "quiesce_timeout_terminated", result
    snapshot_id = result.get("snapshot_id") or ""
    assert snapshot_id.startswith(f"tenant-{TENANT}-"), result
    assert result.get("shelf") == "tenant"
    record = agent.snapshot(snapshot_id)
    assert record is not None, f"{snapshot_id} not listed on the shelf"
    assert record["kind"] == "tenant" and record["tenant_id"] == TENANT
    assert record["alias"] == f"tenant-{TENANT}"
    assert TENANT_SEAT not in agent.running()
    _state["tenant_snapshot"] = snapshot_id


@long_running
def test_tenant_restore_uses_the_new_snapshot(agent: Agent) -> None:
    snapshot_id = _need("tenant_snapshot")
    result, elapsed = _timed(agent.start, TENANT_SEAT, shelf="tenant", tenant_id=TENANT)
    _assert_ok(result, "tenant restore")
    assert result.get("shelf") == "tenant"
    assert result.get("snapshot_id") == snapshot_id, (
        "tenant restore resolved a different version than the one just written"
    )
    assert elapsed <= MAX_START_S, f"tenant restore took {elapsed:.1f}s: {result.get('timings')}"
    seat = agent.running().get(TENANT_SEAT)
    assert seat and seat["tenant_id"] == TENANT and seat["snapshot_id"] == snapshot_id
    _assert_ok(agent.stop(TENANT_SEAT), "stop tenant seat")
    assert TENANT_SEAT not in agent.running()


@long_running
def test_clone_of_two_blank_seats_in_distinct_slots(agent: Agent) -> None:
    first = agent.start(BLANK_1, shelf="blank")
    second = agent.start(BLANK_2, shelf="blank")
    _assert_ok(first, "clone seat 1")
    _assert_ok(second, "clone seat 2")
    assert first["slot"] != second["slot"], "two seats restored into one slot"
    assert first["snapshot_id"] == second["snapshot_id"], "clones must share one golden"
    running = agent.running()
    assert {BLANK_1, BLANK_2} <= set(running)
    _assert_ok(agent.stop(BLANK_1), "stop clone 1")
    _assert_ok(agent.stop(BLANK_2), "stop clone 2")
    assert not {BLANK_1, BLANK_2} & set(agent.running())


@long_running
def test_stop_of_unknown_seat_is_not_an_error(agent: Agent) -> None:
    result = agent.stop("core_fc_test_never_started")
    _assert_ok(result, "stop unknown")
    assert result.get("note") == "not_running"
