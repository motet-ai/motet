"""
Motet - Workspace Seats Control-Plane Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Workspace seats on the control plane: names, ensure, release, park and
    retirement. A workspace's three names derive from its tuple and
    nothing else; the bundle disk is named by the pinned image ref; ensure
    records a workspace seat with the tuple on the record and returns the
    link (a warm snapshot coming back is an attach), and only one that names
    the link's proof: an answer without it fails the ensure;
    a release names its
    generation and one outrun by a newer ensure never reaches the host;
    the idle pass parks a tenant's workspace seats and retires hibernated
    ones past their lifetime, forgetting the snapshot on the host so the
    volume can follow; it drops the memory file of a workspace parked with
    one (managed processes ran) after its TTL, keeping the volume and
    waking it from the golden the host names, and skips a busy seat; a
    stopped workspace's record names no disk, and its next ensure starts it
    on its stack's current disk while a hibernated one keeps its own; a
    bundle publish asks the host for the bundle's
    disk and never fails on it. An ensure and a release take the seat's
    own lock, so two runs on one seat never interleave, and the idle retire
    skips a seat that is busy. A fresh workspace is keyed on its call and
    marked on its record; its start and its forget tell the host the volume
    is fresh (blank, never in the bucket); a discard stops it, then forgets its volume (the
    host keeps the golden), under the seat's lock after the generation
    check; the idle pass discards leftover fresh workspaces whatever their
    state, and a release discards a fresh one instead of parking it. A
    conversation delete discards its own workspace and each skill's (and
    nobody else's) after writing its tombstone: a call running in one
    loses its seat and its re-ensure is refused, a parked or already
    discarded one is a success, and a discard that is busy or fails is
    retried by the idle pass from the tombstone, whatever the state. The
    delete also discards the tenant's MCP server seats scoped to the
    conversation, running or hibernated with their warm snapshots, and no
    other conversation's or tenant-wide instance's; a seat already gone is
    a success and a failed discard is named in the report and logged.

Dependencies:
    - motet.core.distributed.seats.tenant: workspace_names,
      bundle_disk_name, ensure_workspace_seat, release_workspace_seat,
      discard_workspace_seat
    - motet.core.distributed.seats.workspace_tombstones: the deleted
      conversations, on a MemoryRedis
    - motet.core.distributed.tenant_idle: _release_workspace_seats,
      retire_idle_workspaces
    - motet.core.bundles.deploy._export_bundle_disk
    - FirecrackerSeatBackend with _request patched to a fake host, over a
      SeatRegistry on MemorySeatStore

Usage:
    pytest tests/unit/distributed/test_workspace_seats.py -q

Notes:
    - The backend fixture installs a Mock lifecycle service whose _backend
      is the fake and records every payload in fc.sent.
    - KEY is the workspace identity (tenant, conversation, bundle, skill);
      TUPLE adds the image stack an ensure starts it on. The link secret
      from the host never lands on the record.
    - MOTET_WORKSPACE_RETIRE_TTL_S sets the retirement lifetime.
"""

from __future__ import annotations

from typing import Any, Dict
from unittest.mock import Mock

import pytest

from motet.core.distributed import tenant_idle
from motet.core.distributed.seats import registry as sr
from motet.core.distributed.seats import tenant as ts
from motet.core.distributed.seats import workspace_tombstones, workspace_usage
from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend
from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

KEY = dict(tenant_id="acme", conversation_id="conv-1", bundle_id="reports", skill_name="build")
TUPLE = dict(KEY, image_stack="python-office")


@pytest.fixture(autouse=True)
def tombstones(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """The deleted-conversation tombstones and the usage reports on an in-memory Redis (every ensure reads them)."""
    redis = mark_records_whole(MemoryRedis())
    monkeypatch.setattr(workspace_tombstones, "_client", lambda: redis)
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    return redis


@pytest.fixture()
def registry() -> sr.SeatRegistry:
    reg = sr.SeatRegistry(sr.MemorySeatStore())
    sr.set_seat_registry(reg)
    yield reg
    sr.set_seat_registry(None)


@pytest.fixture()
def backend(monkeypatch: pytest.MonkeyPatch, registry: sr.SeatRegistry) -> FirecrackerSeatBackend:
    """A Firecracker backend whose host answers a start with a link and the volume it bound."""
    fc = FirecrackerSeatBackend(base_url="http://host:9400", token="t")
    sent: list = []

    def _request(payload: Dict[str, Any], first: Any = None) -> Dict[str, Any]:
        sent.append(payload)
        if payload["action"] == "start":
            return {"success": True, "method": "firecracker", "shelf": "workspace", "snapshot_id": "workspace-python-office-1",
                    "link": {"host": "10.77.3.2", "port": 7788, "secret": "s3", "proof": "tls-psk"}, "volume_id": payload["volume_id"]}
        return {"success": True, "method": "firecracker", "snapshot_id": f"workspace-{payload['seat_id']}-2"}

    monkeypatch.setattr(fc, "_request", _request)
    fc.sent = sent  # type: ignore[attr-defined]
    lifecycle = Mock()
    lifecycle._backend = fc
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    return fc


def test_the_three_names_come_from_the_tuple_and_nothing_else() -> None:
    names = ts.workspace_names(**KEY)
    again = ts.workspace_names(**{**KEY, "tenant_id": "ACME "})  # the tenant is normalised
    assert names == again
    assert names["seat_id"] == f"workspace_{names['workspace_key']}" and len(names["workspace_key"]) == 12
    assert names["volume_id"] == f"ws-acme-{names['workspace_key']}"  # an operator can read the tenant off the shelf
    other = ts.workspace_names(**{**KEY, "conversation_id": "conv-2"})
    assert other["workspace_key"] != names["workspace_key"]
    # The conversation workspace (no bundle or skill) is its own, beside each skill's.
    conversation = ts.workspace_names(**{**KEY, "bundle_id": "", "skill_name": ""})
    assert conversation["workspace_key"] not in (names["workspace_key"], other["workspace_key"])


def test_the_bundle_disk_is_named_by_the_pinned_image_ref() -> None:
    name = ts.bundle_disk_name("registry/acme/reports@sha256:" + "ab" * 32)
    assert name.startswith("bundle-") and name.endswith(".sqsh") and len(name) == len("bundle-") + 16 + len(".sqsh")
    assert ts.bundle_disk_name(" registry/acme/reports@sha256:" + "ab" * 32 + " ") == name  # whitespace is not identity
    assert ts.bundle_disk_name("") == ""


def test_ensure_records_the_workspace_seat_with_its_tuple_and_returns_the_link(backend: FirecrackerSeatBackend, registry: sr.SeatRegistry) -> None:
    ref = "registry/acme/reports@sha256:" + "ab" * 32
    answer = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1", oci_image_ref=ref)
    names = ts.workspace_names(**KEY)
    assert answer["seat_id"] == names["seat_id"] and answer["volume_id"] == names["volume_id"]
    assert answer["link"]["host"] == "10.77.3.2" and answer["generation"] == 1
    assert answer["bundle"] == ts.bundle_disk_name(ref)
    start = backend.sent[0]
    assert start["shelf"] == "workspace" and start["service_id"] == "python-office" and start["volume_id"] == names["volume_id"]
    assert start["bundle"] == ts.bundle_disk_name(ref)  # the host binds this disk at start
    assert start["fresh_volume"] is False  # a kept workspace's volume may be in the bucket
    record = registry.get(names["seat_id"])
    assert record.role == "workspace" and record.owner == "core_w1" and record.instance_key == names["workspace_key"]
    assert record.fields == {"conversation_id": "conv-1", "bundle_id": "reports", "skill_name": "build",
                             "image_stack": "python-office", "volume_id": names["volume_id"],
                             "bundle_disk": ts.bundle_disk_name(ref), "call_id": "", "size_class": "small",
                             "workspace_id": ""}
    assert start["size_class"] == "small"  # a skill workspace whose bundle asks for no class
    # The secret stays off the registry; the protocol the link speaks is kept with the address.
    assert record.link == {"host": "10.77.3.2", "port": 7788, "proof": "tls-psk"}


@pytest.mark.parametrize("link", [
    {"host": "10.77.3.2", "port": 7788, "secret": "s3"},
    {"host": "10.77.3.2", "port": 7788, "secret": "s3", "proof": "plaintext"},
    {"host": "10.77.3.2", "port": 7788, "proof": "tls-psk"},
], ids=["no_proof", "another_protocol", "no_secret"])
def test_an_ensure_whose_link_names_no_proof_fails_and_hands_nothing_out(
        backend: FirecrackerSeatBackend, monkeypatch: pytest.MonkeyPatch, link: Dict[str, Any]) -> None:
    """No owner gets a link it would not dial; nothing restarts the seat (the deploy's roll moves live seats)."""
    from motet.core.execution.workspace_seat_client import LinkUnproven

    sent: list = []

    def _request(payload: Dict[str, Any], first: Any = None) -> Dict[str, Any]:
        sent.append(payload)
        return {"success": True, "method": "firecracker", "shelf": "workspace", "snapshot_id": "ws-1", "link": link,
                "volume_id": payload["volume_id"]}

    monkeypatch.setattr(backend, "_request", _request)
    with pytest.raises(LinkUnproven, match="names no proof"):
        ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    assert [p["action"] for p in sent] == ["start"]


def test_a_workspaces_record_says_which_accounts_its_last_ensure_gave_it_and_an_ordinary_ensure_writes_nothing(
        backend: FirecrackerSeatBackend, registry: sr.SeatRegistry) -> None:
    names = ts.workspace_names(**KEY)
    writes: list = []
    set_fields = registry.set_fields
    registry.set_fields = lambda seat_id, fields: writes.append(dict(fields)) or set_fields(seat_id, fields)  # type: ignore[method-assign]

    # A workspace that acts as no one: nothing is written for it, at its first ensure or a later one.
    ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1", network={"mode": "hosts", "hosts": ["api.deepl.com"]})
    assert writes == [] and "accounts" not in registry.get(names["seat_id"]).fields

    given = {"mode": "open", "proxied": True, "entries": ["linear", "github"]}
    ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1", network=given)
    record = registry.get(names["seat_id"])
    assert record.fields["accounts"] == "github,linear" and writes == [{"accounts": "github,linear"}]
    assert record.fields["conversation_id"] == "conv-1"  # the start's own fields stay

    # The person took it back: the next ensure's record carries none, with no write for it.
    ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    assert "accounts" not in registry.get(names["seat_id"]).fields and len(writes) == 1

    # A seat that kept running keeps its record across an ensure: one that already says so is left alone,
    # and one that had some and has none now is marked, once.
    github = {"network": {"mode": "open", "proxied": True, "entries": ["github"]}}
    registry.set_fields(names["seat_id"], {"accounts": "github"})
    ts._record_workspace_accounts(registry, registry.get(names["seat_id"]), github)
    assert len(writes) == 2
    ts._record_workspace_accounts(registry, registry.get(names["seat_id"]), {})
    assert registry.get(names["seat_id"]).fields["accounts"] == ts.WORKSPACE_NO_ACCOUNTS and len(writes) == 3
    ts._record_workspace_accounts(registry, registry.get(names["seat_id"]), {})
    assert len(writes) == 3
    # The record's reader is beside its writer: the marker and an absent field both read as none.
    assert ts.record_accounts(registry.get(names["seat_id"]).fields) == []
    assert ts.record_accounts({"accounts": "github,linear"}) == ["github", "linear"] and ts.record_accounts({}) == []


def test_only_a_proxied_network_names_accounts_and_only_plain_names_are_kept() -> None:
    assert ts.ensure_accounts({}) == []
    assert ts.ensure_accounts({"network": {"mode": "open", "entries": ["github"]}}) == []  # not behind its proxy
    assert ts.ensure_accounts({"network": {"mode": "open", "proxied": True}}) == []
    named = {"mode": "open", "proxied": True, "entries": ["github", "github", "Not A Name", "a,b", 7, ""]}
    assert ts.ensure_accounts({"network": named}) == ["github"]


def test_a_workspace_runs_in_its_skills_approved_size_class_or_its_kinds(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.bundles import exec_approval

    asked: list = []
    monkeypatch.setattr(exec_approval, "installed_size_class",
                        lambda client, tenant, bundle: asked.append((tenant, bundle)) or "medium")
    ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    assert asked == [("acme", "reports")] and backend.sent[-1]["size_class"] == "medium"
    assert registry.get(ts.workspace_names(**KEY)["seat_id"]).fields["size_class"] == "medium"
    # The conversation workspace is medium and asks no install; a skill with no bundle is small.
    ts.ensure_workspace_seat(**{**TUPLE, "bundle_id": "", "skill_name": ""}, owner_seat_id="core_w1")
    assert backend.sent[-1]["size_class"] == "medium" and len(asked) == 1
    ts.ensure_workspace_seat(**{**TUPLE, "bundle_id": "", "skill_name": "notes"}, owner_seat_id="core_w1")
    assert backend.sent[-1]["size_class"] == "small" and len(asked) == 1


def test_a_fresh_workspace_is_keyed_on_its_call_never_on_a_conversation() -> None:
    fresh = ts.workspace_names(**{**KEY, "conversation_id": ""}, call_id="cmd-1")
    assert fresh == ts.workspace_names(**KEY, call_id="cmd-1")  # the call takes the conversation slot
    assert fresh != ts.workspace_names(**KEY, call_id="cmd-2") != ts.workspace_names(**KEY)
    # A conversation id may not take the call prefix, so it can never name a call's workspace.
    with pytest.raises(ValueError, match="takes the workspace prefix .call:."):
        ts.workspace_names(**{**KEY, "conversation_id": "call:cmd-1"})


def test_the_owning_worker_seat_may_ask_the_platform_for_a_discard() -> None:
    from motet.core.workers.components import PLATFORM_COMMANDS
    from motet.core.workers.routing.filters.tenant import SEAT_REQUEST_COMMANDS

    assert "core.discard_workspace_seat" in PLATFORM_COMMANDS & SEAT_REQUEST_COMMANDS
    assert "core.discard_conversation_workspaces" in PLATFORM_COMMANDS & SEAT_REQUEST_COMMANDS  # its delete


def _fresh(backend: FirecrackerSeatBackend, call_id: str = "cmd-1") -> Dict[str, Any]:
    return ts.ensure_workspace_seat(**{**TUPLE, "conversation_id": ""}, owner_seat_id="core_w1", call_id=call_id)


@pytest.fixture()
def forgets(backend: FirecrackerSeatBackend, monkeypatch: pytest.MonkeyPatch) -> list:
    """The host's /shelf/forget, which keeps a golden (the unversioned alias) and drops the named volume."""
    calls: list = []

    def _forget(snapshot_id: str, volume_id: str = "", *, fresh_volume: bool = False) -> Dict[str, Any]:
        calls.append((snapshot_id, volume_id) + (("fresh",) if fresh_volume else ()))
        golden = snapshot_id.rsplit("-", 1)[0] in ("workspace-python-office",)
        return {"success": True, "snapshot_id": snapshot_id, "volume_deleted": bool(volume_id),
                **({"note": "golden_kept"} if golden else {})}

    monkeypatch.setattr(backend, "forget_snapshot", _forget)
    return calls


def test_discard_stops_the_seat_then_forgets_its_volume_and_never_the_golden(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list
) -> None:
    ensured = _fresh(backend)
    assert backend.sent[0]["fresh_volume"] is True  # blank on the host, never looked for in the bucket
    record = registry.get(ensured["seat_id"])
    assert ts.is_fresh_workspace(record) and record.fields["call_id"] == "cmd-1"
    assert record.snapshot_id == "workspace-python-office-1"  # it started from the stack's golden
    backend.sent.clear()
    answer = ts.discard_workspace_seat(seat_id=ensured["seat_id"], tenant_id="acme", generation=ensured["generation"])
    assert answer["success"] is True and answer["volume_deleted"] is True and answer["snapshot_forgotten"] is False
    assert backend.sent == [{"seat_id": ensured["seat_id"], "action": "stop", "timeout_seconds": 30}]  # the stop first
    # The host keeps the golden and drops the volume, which it is told was never pushed.
    assert forgets == [("workspace-python-office-1", ensured["volume_id"], "fresh")]
    assert registry.get(ensured["seat_id"]) is None  # the record is retired
    again = ts.discard_workspace_seat(seat_id=ensured["seat_id"], tenant_id="acme")
    assert again["note"] == "already_discarded" and len(forgets) == 1


def test_a_discard_whose_forget_fails_keeps_the_record_for_the_next(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensured = _fresh(backend)
    monkeypatch.setattr(backend, "forget_snapshot", lambda sid, volume_id="", **_: {"success": False, "error": "host busy"})
    failed = ts.discard_workspace_seat(seat_id=ensured["seat_id"], tenant_id="acme")
    assert failed["success"] is False and "host busy" in failed["error"]
    record = registry.get(ensured["seat_id"])
    assert record is not None and record.state == sr.STATE_HIBERNATED and ts.is_fresh_workspace(record)


def test_a_discard_checks_the_generation_and_the_tenant_under_the_seats_own_lock(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list, seat_locks: Dict[str, Any]
) -> None:
    first = _fresh(backend)
    second = _fresh(backend)  # an ensure retried within the call: a newer generation
    key = ts.seat_lock_key(first["seat_id"])
    seat_locks["__taken__"].clear()
    backend.sent.clear()
    stale = ts.discard_workspace_seat(seat_id=first["seat_id"], tenant_id="acme", generation=first["generation"])
    assert stale["note"] == "superseded_by_a_newer_ensure" and backend.sent == [] and forgets == []
    assert seat_locks["__taken__"] == [key] and key not in seat_locks  # taken and let go
    with pytest.raises(PermissionError, match="not a workspace of tenant"):
        ts.discard_workspace_seat(seat_id=first["seat_id"], tenant_id="globex")
    seat_locks[key] = "an ensure"
    with pytest.raises(RuntimeError, match="already in progress"):
        ts.discard_workspace_seat(seat_id=first["seat_id"], tenant_id="acme", generation=second["generation"])
    assert backend.sent == [] and registry.get(first["seat_id"]) is not None


def test_the_idle_pass_discards_leftover_fresh_workspaces_whatever_their_state(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list, seat_locks: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_WORKSPACE_RETIRE_TTL_S", str(7 * 86400))
    running = _fresh(backend, "cmd-1")
    parked = _fresh(backend, "cmd-2")
    # Hibernated by hand (a release would discard it): a fresh record in any state is the sweep's.
    backend.hibernate_seat(parked["seat_id"], "acme")
    kept = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    created = registry.get(running["seat_id"]).created_at
    # Inside the grace a call may still be using it: kept.
    assert tenant_idle.retire_idle_workspaces(now=created + 60)["retired"] == []
    busy = _fresh(backend, "cmd-3")
    seat_locks[ts.seat_lock_key(busy["seat_id"])] = "its call's discard"
    report = tenant_idle.retire_idle_workspaces(now=created + tenant_idle.FRESH_WORKSPACE_GRACE_S + 1)
    assert sorted(report["retired"]) == sorted([running["seat_id"], parked["seat_id"]])
    assert "busy" in report["errors"][busy["seat_id"]]  # the next pass's
    assert registry.get(running["seat_id"]) is None and registry.get(parked["seat_id"]) is None
    assert registry.get(kept["seat_id"]).state == sr.STATE_RUNNING  # a kept workspace lives by its TTL
    assert [r.seat_id for r in registry.list(role="workspace") if ts.is_fresh_workspace(r)] == [busy["seat_id"]]


def test_a_tenant_release_discards_its_fresh_workspaces_and_parks_the_rest(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list
) -> None:
    fresh = _fresh(backend)
    kept = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    report = tenant_idle._release_workspace_seats("acme", backend)  # each released: the fresh one is discarded
    assert sorted(report["released"]) == sorted([fresh["seat_id"], kept["seat_id"]]) and report["errors"] == {}
    assert registry.get(fresh["seat_id"]) is None and forgets == [("workspace-python-office-1", fresh["volume_id"], "fresh")]
    assert registry.get(kept["seat_id"]).state == sr.STATE_HIBERNATED


def test_a_superseded_release_never_reaches_the_host(backend: FirecrackerSeatBackend, registry: sr.SeatRegistry) -> None:
    first = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    second = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")  # a second ensure: a new generation
    assert second["generation"] == first["generation"] + 1
    backend.sent.clear()
    stale = ts.release_workspace_seat(seat_id=first["seat_id"], tenant_id="acme", generation=first["generation"])
    assert stale["note"] == "superseded_by_a_newer_ensure" and backend.sent == []
    ts.release_workspace_seat(seat_id=first["seat_id"], tenant_id="acme", generation=second["generation"])
    assert backend.sent[-1]["action"] == "stop" and backend.sent[-1]["hibernate"] is True
    assert registry.get(first["seat_id"]).state == sr.STATE_HIBERNATED


def test_the_idle_pass_parks_a_tenants_workspaces_and_retires_the_ones_past_their_lifetime(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensured = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    parked = tenant_idle._release_workspace_seats("acme", backend)
    assert parked == {"released": [ensured["seat_id"]], "errors": {}, "kept_awake": []}
    record = registry.get(ensured["seat_id"])
    assert record.state == sr.STATE_HIBERNATED and record.snapshot_id.startswith("workspace-")

    forgotten: list = []
    monkeypatch.setattr(backend, "forget_snapshot", lambda sid, volume_id="", **_: forgotten.append((sid, volume_id)) or {"success": True})
    now = record.updated_at + 3 * 86400
    monkeypatch.setenv("MOTET_WORKSPACE_RETIRE_TTL_S", str(7 * 86400))
    assert tenant_idle.retire_idle_workspaces(now=now)["retired"] == []  # three days idle: kept
    report = tenant_idle.retire_idle_workspaces(now=record.updated_at + 8 * 86400)
    assert report["retired"] == [ensured["seat_id"]] and forgotten == [(record.snapshot_id, ensured["volume_id"])]  # the volume goes with it
    assert registry.get(ensured["seat_id"]) is None or registry.get(ensured["seat_id"]).state != sr.STATE_HIBERNATED


def test_a_workspace_retires_a_ttl_after_it_parked_a_fresh_one_after_its_grace_and_a_running_one_not_yet(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry,
) -> None:
    kept = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    fresh = _fresh(backend)
    now = registry.get(kept["seat_id"]).updated_at
    running = registry.get(kept["seat_id"])
    assert tenant_idle.workspace_retires_at(running, ttl=86400, now=now) is None  # it parks when idle first
    tenant_idle._release_workspace_seats("acme", backend)
    parked = registry.get(kept["seat_id"])
    assert tenant_idle.workspace_retires_at(parked, ttl=86400, now=now) == parked.updated_at + 86400
    assert tenant_idle.workspace_retires_at(parked, ttl=0, now=now) is None  # a TTL of 0 keeps them
    made = registry.get(fresh["seat_id"])
    assert tenant_idle.workspace_retires_at(made, ttl=86400, now=now) == made.created_at + tenant_idle.FRESH_WORKSPACE_GRACE_S


def test_a_discard_forgets_the_workspaces_usage_and_the_idle_pass_prunes_reports_with_no_record(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backend, "forget_snapshot", lambda sid, volume_id="", **_: {"success": True})
    kept = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    other = ts.ensure_workspace_seat(**{**TUPLE, "skill_name": "other"}, owner_seat_id="core_w1")
    for seat_id in (kept["seat_id"], other["seat_id"], "workspace_gone"):
        workspace_usage.note_usage("acme", seat_id, {"used_bytes": 1 << 20, "total_bytes": 2 << 30}, now=10.0)
    assert ts.discard_workspace_seat(seat_id=kept["seat_id"], tenant_id="acme")["success"]
    assert set(workspace_usage.read_usage("acme")) == {other["seat_id"], "workspace_gone"}
    tenant_idle.retire_idle_workspaces()
    assert workspace_usage.read_usage("acme") == {
        other["seat_id"]: workspace_usage.WorkspaceUsage(used_bytes=1 << 20, total_bytes=2 << 30, at=10.0)}


def test_the_idle_pass_drops_a_parked_workspaces_memory_file_after_its_ttl_and_keeps_the_volume(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, monkeypatch: pytest.MonkeyPatch,
    seat_locks: Dict[str, Any],
) -> None:
    """A workspace released with managed processes running parks with a memory file (the host's warm version).
    After MOTET_WORKSPACE_MEMORY_TTL_S the file goes, the volume stays, and the record wakes from the golden."""
    ensured = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    warm = f"workspace-{ensured['volume_id']}-1726400900"
    host_request = backend._request
    monkeypatch.setattr(backend, "_request", lambda payload, first=None: (
        {"success": True, "method": "firecracker", "snapshot_id": warm, "processes": 1}
        if payload["action"] == "stop" else host_request(payload)))
    tenant_idle._release_workspace_seats("acme", backend)
    record = registry.get(ensured["seat_id"])
    assert record.snapshot_id == warm and ts.holds_memory_file(record)
    forgotten: list = []
    monkeypatch.setattr(backend, "forget_snapshot", lambda sid, volume_id="", **_: forgotten.append((sid, volume_id)) or {
        "success": True, "snapshot_id": sid, "golden": "workspace-1726400000"})
    monkeypatch.setenv("MOTET_WORKSPACE_MEMORY_TTL_S", str(86400))
    assert tenant_idle.drop_memory_files(now=record.updated_at + 3600)["dropped"] == []  # an hour: kept
    seat_locks[ts.seat_lock_key(ensured["seat_id"])] = "an ensure"
    busy = tenant_idle.drop_memory_files(now=record.updated_at + 86400 + 1)
    assert busy["dropped"] == [] and "busy" in busy["errors"][ensured["seat_id"]] and forgotten == []
    del seat_locks[ts.seat_lock_key(ensured["seat_id"])]
    report = tenant_idle.drop_memory_files(now=record.updated_at + 86400 + 1)
    assert report["dropped"] == [ensured["seat_id"]] and forgotten == [(warm, "")]  # the volume is not named
    after = registry.get(ensured["seat_id"])
    assert after.state == sr.STATE_STOPPED and after.snapshot_id == ""  # it wakes from the golden with its volume
    assert not ts.holds_memory_file(after) and after.fields["volume_id"] == ensured["volume_id"]
    assert tenant_idle.drop_memory_files(now=record.updated_at + 9 * 86400)["dropped"] == []  # once
    # A record that woke or moved on meanwhile is left alone: the change names the version it expects.
    assert registry.mark_stopped(ensured["seat_id"], warm) is None


def test_a_stopped_workspace_names_no_disk_and_starts_on_its_stacks_current_one(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stack rebuilt while its workspace slept: the stopped record names no disk (the runtime bucket's retention
    may remove the old one), and the next ensure starts it on the stack's current disk with its volume, no
    release first and no warm version hinted. A hibernated record keeps its disk until its memory file goes."""
    old_ref, new_ref = "registry/code-stack:v1", "registry/code-stack:v2"
    old_disk, new_disk = ts.bundle_disk_name(old_ref), ts.bundle_disk_name(new_ref)
    conversation = {**TUPLE, "bundle_id": "", "skill_name": "", "image_stack": "code"}
    ensured = ts.ensure_workspace_seat(**conversation, owner_seat_id="core_w1", oci_image_ref=old_ref)
    seat_id = ensured["seat_id"]
    assert registry.get(seat_id).fields["bundle_disk"] == old_disk
    host_request = backend._request
    monkeypatch.setattr(backend, "_request", lambda payload, first=None: (
        {"success": True, "method": "firecracker", "note": "workspace_terminated", "outcome": "stopped",
         "snapshot_id": "workspace.medium-1", "volume_id": ensured["volume_id"]}
        if payload["action"] == "stop" else host_request(payload)))
    assert backend.hibernate_seat(seat_id, "acme")["outcome"] == sr.STATE_STOPPED
    stopped = registry.get(seat_id)
    assert stopped.state == sr.STATE_STOPPED and stopped.snapshot_id == ""
    assert "bundle_disk" not in stopped.fields and stopped.fields["volume_id"] == ensured["volume_id"]

    backend.sent.clear()
    again = ts.ensure_workspace_seat(**conversation, owner_seat_id="core_w1", oci_image_ref=new_ref)
    assert [p["action"] for p in backend.sent] == ["start"]  # nothing to release: it was not running
    start = backend.sent[0]
    assert start["bundle"] == new_disk and start["volume_id"] == ensured["volume_id"] and "snapshot_hint" not in start
    assert again["bundle"] == new_disk and registry.get(seat_id).fields["bundle_disk"] == new_disk

    # Hibernated with a memory file (managed processes ran): the record keeps the disk its version ran on,
    # and drops it with the memory file.
    warm = f"workspace-{ensured['volume_id']}-1726400900"
    monkeypatch.setattr(backend, "_request", lambda payload, first=None: (
        {"success": True, "method": "firecracker", "snapshot_id": warm, "processes": 1}
        if payload["action"] == "stop" else host_request(payload)))
    assert backend.hibernate_seat(seat_id, "acme")["outcome"] == sr.STATE_HIBERNATED
    assert registry.get(seat_id).fields["bundle_disk"] == new_disk
    assert registry.mark_stopped(seat_id, warm) is not None
    assert "bundle_disk" not in registry.get(seat_id).fields
    # What a Docker backend keeps a stopped seat by stays.
    registry.record_start(seat_id, role="workspace", tenant_id="acme", host_id="h1",
                          fields={"volume_id": ensured["volume_id"], "bundle_disk": new_disk})
    registry.record_release(seat_id, sr.STATE_STOPPED, fields={"container": "motet-ws-1"})
    assert registry.get(seat_id).fields == {"volume_id": ensured["volume_id"], "container": "motet-ws-1"}


def test_a_publish_asks_the_firecracker_host_for_the_bundles_disk_and_never_fails_on_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bundle exec image is pinned first; the disk export is the host's job and a failure there is reported,
    not a failed publish (workers pull the pinned image as before)."""
    from motet.core.bundles import deploy as deploy_mod

    from motet.core.distributed.seats.backends import Capability

    asked: list = []
    backend = Mock()
    backend.capabilities = frozenset({Capability.BUNDLE_DISK})
    backend.build_bundle_disk = lambda ref, size_class="": asked.append((ref, size_class)) or {"success": True, "file": "bundle-abc.sqsh", "changed": True, "pushed": {"uploaded": ["bundle-abc.sqsh"]}}
    lifecycle = Mock()
    lifecycle._backend = backend
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    ref = "reg/acme/reports@sha256:" + "ab" * 32
    image = deploy_mod._disk_image({"type": "skills", "exec": {"oci_image_ref": ref, "x-seat": {"size_class": "medium"}}})
    answer = deploy_mod._export_bundle_disk("reports", *image)
    assert answer["success"] is True and asked == [(ref, "medium")]
    assert deploy_mod._export_bundle_disk("reports", "reg/acme/reports:latest") is None  # unpinned: nothing to export
    assert deploy_mod._export_bundle_disk("reports", *deploy_mod._disk_image({"type": "skills"})) is None
    # An mcp bundle's disk is its server's pinned image, at the server's size class.
    server = "reg/motet-mcp-weather@sha256:" + "cd" * 32
    assert deploy_mod._disk_image({"type": "mcp", "server": {"exec_image": server, "x-seat": {"size_class": "large"}}}) \
        == (server, "large")
    backend.build_bundle_disk = lambda ref, size_class="": (_ for _ in ()).throw(RuntimeError("host down"))
    failed = deploy_mod._export_bundle_disk("reports", ref)
    assert failed["success"] is False and "host down" in failed["error"]
    docker = Mock(spec=["capabilities"])  # a backend without the capability
    docker.capabilities = frozenset()
    lifecycle._backend = docker
    assert deploy_mod._export_bundle_disk("reports", ref) is None

    def unreachable():
        raise RuntimeError("lifecycle service down")

    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", unreachable)
    down = deploy_mod._export_bundle_disk("reports", ref)
    assert down["success"] is False and "lifecycle backend unavailable" in down["error"]  # reported, not "nothing to do"


@pytest.fixture()
def seat_locks(monkeypatch: pytest.MonkeyPatch) -> Dict[str, str]:
    """Each seat's own lock as a dict (key -> holder): taken, released, and refused while held."""
    held: Dict[str, str] = {}
    taken: list = []

    class _Lock:
        def __init__(self, key: str) -> None:
            self.key = key

        def release_sync(self) -> None:
            held.pop(self.key, None)

    def _acquire(seat_id: str, ttl_seconds: int):
        key = ts.seat_lock_key(seat_id)
        taken.append(key)
        if key in held:
            return None
        held[key] = "me"
        return _Lock(key)

    monkeypatch.setattr(ts, "_acquire_one_seat_lock", _acquire)
    monkeypatch.setattr(ts, "_LINKED_SEAT_LOCK_WAIT_S", 0.0)
    monkeypatch.setattr(ts, "_DELETE_LOCK_WAIT_S", 0.0)
    held_view: Dict[str, Any] = held
    held_view["__taken__"] = taken  # type: ignore[assignment]
    return held_view


def test_a_workspace_seats_ensure_and_release_take_the_seats_own_lock(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, seat_locks: Dict[str, Any]
) -> None:
    """Two runs on one seat never interleave; another seat of the tenant is never held up by it."""
    names = ts.workspace_names(**KEY)
    key = ts.seat_lock_key(names["seat_id"])
    first = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    assert seat_locks["__taken__"] == [key] and key not in seat_locks  # taken and let go
    seat_locks[key] = "another member"  # a release or ensure of this seat is running elsewhere
    backend.sent.clear()
    with pytest.raises(RuntimeError, match="already in progress"):
        ts.release_workspace_seat(seat_id=first["seat_id"], tenant_id="acme", generation=first["generation"])
    with pytest.raises(RuntimeError, match="already in progress"):
        ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    assert backend.sent == []  # nothing reached the host while the seat was held
    other = ts.ensure_workspace_seat(**{**TUPLE, "conversation_id": "conv-2"}, owner_seat_id="core_w1")
    assert other["seat_id"] != first["seat_id"]  # another seat goes ahead


def test_the_idle_retire_skips_a_workspace_whose_seat_is_busy(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, monkeypatch: pytest.MonkeyPatch, seat_locks: Dict[str, Any]
) -> None:
    ensured = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    tenant_idle._release_workspace_seats("acme", backend)
    record = registry.get(ensured["seat_id"])
    forgotten: list = []
    monkeypatch.setattr(backend, "forget_snapshot", lambda sid, volume_id="", **_: forgotten.append(sid) or {"success": True})
    monkeypatch.setenv("MOTET_WORKSPACE_RETIRE_TTL_S", str(7 * 86400))
    seat_locks[ts.seat_lock_key(ensured["seat_id"])] = "an ensure waking it"
    report = tenant_idle.retire_idle_workspaces(now=record.updated_at + 8 * 86400)
    assert report["retired"] == [] and "busy" in report["errors"][ensured["seat_id"]] and forgotten == []
    assert registry.get(ensured["seat_id"]).state == sr.STATE_HIBERNATED


# --- a conversation delete ---

CODE = dict(tenant_id="acme", conversation_id="conv-1", bundle_id="", skill_name="", image_stack="code")
SKILL_A = dict(TUPLE)
SKILL_B = dict(TUPLE, skill_name="chart")


def _conversation_workspaces() -> Dict[str, Dict[str, Any]]:
    """conv-1's code workspace and two skill workspaces, beside another conversation's and another tenant's."""
    made = {name: ts.ensure_workspace_seat(**tup, owner_seat_id="core_w1")
            for name, tup in (("code", CODE), ("skill_a", SKILL_A), ("skill_b", SKILL_B),
                              ("other_conversation", dict(CODE, conversation_id="conv-2")),
                              ("other_tenant", dict(CODE, tenant_id="globex")))}
    return made


def test_a_conversation_delete_discards_its_own_and_each_skills_workspace_and_no_other(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list
) -> None:
    made = _conversation_workspaces()
    backend.sent.clear()
    report = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    mine = [made[k] for k in ("code", "skill_a", "skill_b")]
    assert report["success"] is True and report["errors"] == {}
    assert sorted(report["discarded"]) == sorted(w["seat_id"] for w in mine)
    # Each seat stopped, then its volume forgotten (the golden kept); its record retired.
    assert sorted(p["seat_id"] for p in backend.sent if p["action"] == "stop") == sorted(w["seat_id"] for w in mine)
    assert sorted(v for _snap, v in forgets) == sorted(w["volume_id"] for w in mine)
    assert all(registry.get(w["seat_id"]) is None for w in mine)
    for other in ("other_conversation", "other_tenant"):
        assert registry.get(made[other]["seat_id"]).state == sr.STATE_RUNNING
    assert workspace_tombstones.is_conversation_deleted("acme", "conv-1")
    assert not workspace_tombstones.is_conversation_deleted("globex", "conv-1")  # a tombstone is the tenant's


def test_a_delete_while_a_call_runs_stops_its_seat_and_the_calls_re_ensure_is_refused(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list
) -> None:
    running = ts.ensure_workspace_seat(**CODE, owner_seat_id="core_w1")  # a call holds this link (no lock)
    report = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    assert report["discarded"] == [running["seat_id"]] and registry.get(running["seat_id"]) is None
    # The call's link breaks; its stale-link retry re-ensures, which must not make the workspace again.
    backend.sent.clear()
    with pytest.raises(ts.ConversationDeleted, match="was deleted"):
        ts.ensure_workspace_seat(**CODE, owner_seat_id="core_w1")
    with pytest.raises(ts.ConversationDeleted):  # nor a fresh one in the deleted conversation
        ts.ensure_workspace_seat(**CODE, owner_seat_id="core_w1", call_id="cmd-9")
    assert backend.sent == [] and registry.list(role="workspace") == []
    ts.ensure_workspace_seat(**dict(CODE, conversation_id="conv-2"), owner_seat_id="core_w1")  # others are not held


def test_a_delete_of_a_released_or_already_discarded_workspace_succeeds(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list
) -> None:
    parked = ts.ensure_workspace_seat(**CODE, owner_seat_id="core_w1")
    ts.release_workspace_seat(seat_id=parked["seat_id"], tenant_id="acme", generation=parked["generation"])
    assert registry.get(parked["seat_id"]).state == sr.STATE_HIBERNATED
    reset = ts.ensure_workspace_seat(**SKILL_A, owner_seat_id="core_w1")
    ts.discard_workspace_seat(seat_id=reset["seat_id"], tenant_id="acme")  # the person reset it before the delete
    forgets.clear()
    report = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    assert report == {"success": True, "discarded": [parked["seat_id"]], "errors": {}, "mcp_server_seats_discarded": []}
    assert [volume for _snapshot, volume in forgets] == [parked["volume_id"]]
    assert registry.list(role="workspace") == []
    # A conversation that never ran code has nothing to discard.
    assert ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-3"])["discarded"] == []


def test_a_delete_whose_discard_is_busy_or_fails_is_retried_by_the_idle_pass_whatever_the_state(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list, seat_locks: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from structlog.testing import capture_logs

    monkeypatch.setenv("MOTET_WORKSPACE_RETIRE_TTL_S", str(7 * 86400))
    busy = ts.ensure_workspace_seat(**CODE, owner_seat_id="core_w1")
    failing = ts.ensure_workspace_seat(**SKILL_A, owner_seat_id="core_w1")
    seat_locks[ts.seat_lock_key(busy["seat_id"])] = "an ensure waking it"
    real_forget = backend.forget_snapshot
    monkeypatch.setattr(backend, "forget_snapshot",
                        lambda sid, volume_id="", **kw: {"success": False, "error": "host busy"} if volume_id == failing["volume_id"]
                        else real_forget(sid, volume_id, **kw))
    with capture_logs() as logs:
        report = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    assert report["success"] is False and report["discarded"] == []
    assert "busy" in report["errors"][busy["seat_id"]] and "host busy" in report["errors"][failing["seat_id"]]
    assert [e["log_level"] for e in logs if e["event"] == "conversation_workspaces_discard_failed"] == ["error"]
    assert registry.get(busy["seat_id"]).state == sr.STATE_RUNNING  # the busy one was never touched

    # The next idle pass, long before any TTL: both go, running or not.
    del seat_locks[ts.seat_lock_key(busy["seat_id"])]
    monkeypatch.setattr(backend, "forget_snapshot", real_forget)
    swept = tenant_idle.retire_idle_workspaces(now=registry.get(busy["seat_id"]).updated_at + 60)
    assert sorted(swept["retired"]) == sorted([busy["seat_id"], failing["seat_id"]]) and swept["errors"] == {}
    assert registry.list(role="workspace") == []


# --- a conversation delete: its MCP server seats ---


def _mcp_seat(registry: sr.SeatRegistry, instance_key: str, *, tenant_id: str = "acme", hibernated: bool = False) -> str:
    """An MCP server seat of ``instance_key``, running (from its golden) or hibernated on its warm snapshot."""
    seat_id = ts.mcp_server_seat_id(instance_key, tenant_id)
    registry.record_start(seat_id, role="mcp_server", tenant_id=tenant_id, host_id="fc-host-1", owner=f"manager_{tenant_id}",
                          service_id="playwright", instance_key=instance_key, snapshot_id="mcp-server-golden")
    if hibernated:
        registry.record_release(seat_id, sr.STATE_HIBERNATED, snapshot_id=f"mcp-server-playwright-i-{seat_id}-1")
    return seat_id


def _mcp_seats(registry: sr.SeatRegistry) -> Dict[str, str]:
    """conv-1's running browser and hibernated GitHub seat, beside another conversation's, a tenant-wide and another tenant's."""
    base = "playwright:default:production:user-123"
    return {
        "running": _mcp_seat(registry, f"{base}:conversation:conv-1"),
        "hibernated": _mcp_seat(registry, "github:default:production:user-123:conversation:conv-1", hibernated=True),
        "other_conversation": _mcp_seat(registry, f"{base}:conversation:conv-2", hibernated=True),
        "tenant_wide": _mcp_seat(registry, "github:default:production"),
        "other_tenant": _mcp_seat(registry, f"{base}:conversation:conv-1", tenant_id="globex"),
    }


def test_a_conversation_delete_discards_its_running_and_hibernated_mcp_server_seats_and_no_other(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list
) -> None:
    seats = _mcp_seats(registry)
    backend.sent.clear()
    report = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    mine = [seats["running"], seats["hibernated"]]
    assert report["success"] is True and report["errors"] == {}
    assert sorted(report["mcp_server_seats_discarded"]) == sorted(mine)
    # Each stopped on its host, then its snapshot forgotten (the warm one holds the chat's state); records gone.
    assert sorted(p["seat_id"] for p in backend.sent if p["action"] == "stop") == sorted(mine)
    assert (f"mcp-server-playwright-i-{seats['hibernated']}-1", "") in forgets
    assert all(registry.get(seat_id) is None for seat_id in mine)
    assert registry.get(seats["other_conversation"]).state == sr.STATE_HIBERNATED
    for kept in ("tenant_wide", "other_tenant"):
        assert registry.get(seats[kept]).state == sr.STATE_RUNNING
    # A second delete finds them gone: nothing to do, a success.
    again = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    assert again["success"] is True and again["mcp_server_seats_discarded"] == []


def test_an_mcp_server_seat_already_gone_is_a_success_and_another_tenants_is_refused(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list
) -> None:
    gone = ts.discard_mcp_server_seat(seat_id="mcp_0000000000", tenant_id="acme")
    assert gone == {"success": True, "note": "already_discarded", "seat_id": "mcp_0000000000"}
    theirs = _mcp_seat(registry, "playwright:x:conversation:conv-1", tenant_id="globex")
    with pytest.raises(PermissionError, match="not an MCP server seat of tenant"):
        ts.discard_mcp_server_seat(seat_id=theirs, tenant_id="acme")
    assert registry.get(theirs) is not None


def test_a_failed_mcp_server_seat_discard_is_reported_and_logged(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list, seat_locks: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from structlog.testing import capture_logs

    seats = _mcp_seats(registry)
    seat_locks[ts.seat_lock_key(seats["running"])] = "its manager releasing it"
    real_request = backend._request
    monkeypatch.setattr(backend, "_request", lambda payload, first=None: {"success": False, "error": "host refused"}
                        if payload.get("seat_id") == seats["hibernated"] else real_request(payload))
    with capture_logs() as logs:
        report = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    assert report["success"] is False and report["mcp_server_seats_discarded"] == []
    assert "busy" in report["errors"][seats["running"]] and "host refused" in report["errors"][seats["hibernated"]]
    failed = [e for e in logs if e["event"] == "conversation_workspaces_discard_failed"]
    assert len(failed) == 1 and failed[0]["log_level"] == "error"
    assert registry.get(seats["running"]).state == sr.STATE_RUNNING  # the busy one was never touched
    assert registry.get(seats["hibernated"]).state == sr.STATE_HIBERNATED  # kept for a later discard


def test_the_mcp_instance_keys_conversation_is_its_suffix() -> None:
    assert ts.conversation_of_instance_key("playwright:default:production:u:conversation:abc") == "abc"
    assert ts.conversation_of_instance_key("github:default:production") == ""
    assert ts.conversation_of_instance_key("svc:acme:task:t1") == ""


def test_the_idle_pass_still_retires_by_ttl_when_the_tombstones_are_unreadable(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, forgets: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = _fresh(backend)

    def _down(tenant_id: str, *, now: float) -> set:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(workspace_tombstones, "deleted_conversations", _down)
    report = tenant_idle.retire_idle_workspaces(now=registry.get(fresh["seat_id"]).created_at
                                                + tenant_idle.FRESH_WORKSPACE_GRACE_S + 1)
    assert report["retired"] == [fresh["seat_id"]] and "valkey down" in report["errors"]["tombstones:acme"]


def test_a_tombstone_past_its_keep_is_trimmed(tombstones: MemoryRedis) -> None:
    workspace_tombstones.mark_conversations_deleted("acme", ["old"], now=1000.0)
    later = 1000.0 + workspace_tombstones.TOMBSTONE_KEEP_S + 1
    assert not workspace_tombstones.is_conversation_deleted("acme", "old", now=later)
    workspace_tombstones.mark_conversations_deleted("acme", ["new", ""], now=later)
    assert workspace_tombstones.deleted_conversations("acme", now=later) == {"new"}
    assert tombstones.zscore(workspace_tombstones.tombstone_key("acme"), "old") is None  # trimmed on the write


def test_a_new_kept_workspace_is_refused_with_the_cause_once_the_tenant_uses_its_storage(
    backend: FirecrackerSeatBackend, registry: sr.SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.tenancy import tenant_domains

    domain = {"acme": tenant_domains.TenantDomainRecord(tenant_id="acme", workspace_storage_gib=1)}
    monkeypatch.setattr(tenant_domains, "get_tenant_domain", lambda tid: domain[tid])
    first = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")
    workspace_usage.note_usage("acme", first["seat_id"], {"used_bytes": 1 << 30, "total_bytes": 2 << 30})
    with pytest.raises(ts.WorkspaceStorageFull, match=r"workspaces hold 1\.00 GiB of its 1\.00 GiB; reset a workspace"):
        ts.ensure_workspace_seat(**{**TUPLE, "skill_name": "other"}, owner_seat_id="core_w1")
    # The workspace already made wakes, and a fresh one (one call, never held) runs.
    assert ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1")["seat_id"] == first["seat_id"]
    assert _fresh(backend)["seat_id"]
    # The tenant admin's limit is the storage once it is under the plan; a report under it lets a new one in.
    domain["acme"] = tenant_domains.TenantDomainRecord(tenant_id="acme", workspace_storage_gib=5,
                                                       workspace_storage_limit_gib=2)
    assert tenant_domains.effective_workspace_storage_bytes(domain["acme"]) == 2 << 30
    assert ts.ensure_workspace_seat(**{**TUPLE, "skill_name": "other"}, owner_seat_id="core_w1")["seat_id"]


def test_workspace_storage_is_the_plan_the_platform_default_or_the_admins_lower_limit(monkeypatch) -> None:
    from motet.core.tenancy.tenant_domains import TenantDomainRecord, effective_workspace_storage_bytes

    monkeypatch.delenv("MOTET_WORKSPACE_STORAGE_GIB", raising=False)
    assert effective_workspace_storage_bytes(None) == 20 << 30
    assert effective_workspace_storage_bytes(TenantDomainRecord(tenant_id="a", workspace_storage_gib=50)) == 50 << 30
    limited = TenantDomainRecord(tenant_id="a", workspace_storage_gib=50, workspace_storage_limit_gib=10)
    assert effective_workspace_storage_bytes(limited) == 10 << 30
    monkeypatch.setenv("MOTET_WORKSPACE_STORAGE_GIB", "8")
    assert effective_workspace_storage_bytes(TenantDomainRecord(tenant_id="a")) == 8 << 30
