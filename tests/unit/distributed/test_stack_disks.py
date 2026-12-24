"""
Motet - Workspace Stack Disk Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The platform has the host export each pinned image stack's disk. A
    backend that exports no disks (Docker) and a bundle exec image (its
    publish exports it) ask for nothing; a pinned stack's image is asked
    for once per process, and a failed build is asked for again. The boot
    pass asks for every pinned stack, an operator-pinned one included, and
    skips the unpinned. A workspace start on a stack's own image (a deploy's
    new ``code`` pin, a pinned ``python-office``) has the disk built before
    the host is asked to start, and a start refused after a failed build
    names that build's error. Each ask holds the disk's lock across platform
    members: an ask waits while another member exports, and one that cannot
    take the lock in time is a failed build that never reaches the host.

Dependencies:
    - motet.core.distributed.seats.stack_disks: ensure_stack_disk, prebuild_stack_disks
    - motet.core.distributed.seats.tenant: ensure_workspace_seat, bundle_disk_name
    - FirecrackerSeatBackend with _request and build_bundle_disk patched to a
      fake host, over a SeatRegistry on MemorySeatStore
    - tests.fixtures.memory_redis.MemoryRedis: the tenant's workspace tombstones

Usage:
    pytest tests/unit/distributed/test_stack_disks.py -q

Notes:
    - The memo of built refs is process-wide; an autouse fixture clears it.
    - Stack pins are set with monkeypatch.setenv, as a host ``.env`` would.
    - The per-disk Redis lock is an in-memory table (``_Locks``), and the
      tenant's workspace tombstones a restored, empty ``MemoryRedis``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set
from unittest.mock import Mock

import pytest

from motet.core.distributed.seats import registry as sr
from motet.core.distributed.seats import stack_disks
from motet.core.distributed.seats import tenant as ts
from motet.core.distributed.seats import workspace_tombstones
from motet.core.distributed.seats.backends import Capability
from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend
from motet.core.execution.image_stacks import pinned_image_ref
from motet.core.records.change_log import built_marker_key
from motet.core.workers.concurrency_primitives import WorkerEvent, WorkerThread
from tests.fixtures.memory_redis import MemoryRedis

OFFICE = "registry.example/motet/python-office@sha256:" + "cd" * 32
CODE = "registry.example/motet/code-stack:0123abcd"
BUNDLE_IMAGE = "registry.example/acme/reports@sha256:" + "ab" * 32
TUPLE = dict(tenant_id="acme", conversation_id="conv-1", bundle_id="", skill_name="", image_stack="python-office")


class _Host:
    """A fake host's disk export: records each ask and answers success unless told to fail."""

    capabilities = frozenset({Capability.BUNDLE_DISK})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self) -> None:
        self.asked: List[str] = []
        self.fail: str = ""

    def build_bundle_disk(self, oci_image_ref: str, *, size_class: str = "", packages_only: bool = False) -> Dict[str, Any]:
        self.asked.append(oci_image_ref)
        if self.fail:
            return {"success": False, "error": self.fail}
        return {"success": True, "file": ts.bundle_disk_name(oci_image_ref), "changed": True, "pushed": None}


class _Locks:
    """The per-disk Redis lock as a table of held keys."""

    def __init__(self) -> None:
        self.held: Set[str] = set()

    def acquire(self, ref: str) -> Optional[Mock]:
        key = stack_disks.stack_disk_lock_key(ref)
        if key in self.held:
            return None
        self.held.add(key)
        return Mock(release_sync=lambda: self.held.discard(key))


@pytest.fixture(autouse=True)
def locks(monkeypatch: pytest.MonkeyPatch) -> _Locks:
    for key in ("MOTET_IMAGE_STACK_PYTHON_OFFICE", "MOTET_IMAGE_STACK_PYTHON_BROWSER", "MOTET_IMAGE_STACK_CODE"):
        monkeypatch.delenv(key, raising=False)
    table = _Locks()
    monkeypatch.setattr(stack_disks, "_acquire_disk_lock", table.acquire)
    monkeypatch.setattr(stack_disks, "_LOCK_POLL_S", 0.01)
    stack_disks.forget_built()
    yield table
    stack_disks.forget_built()


def test_nothing_is_asked_of_a_backend_that_exports_no_disks_or_for_a_bundle_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_OFFICE", OFFICE)
    docker = Mock(capabilities=frozenset())
    assert stack_disks.ensure_stack_disk(docker, OFFICE) is None
    docker.build_bundle_disk.assert_not_called()
    host = _Host()
    assert stack_disks.ensure_stack_disk(host, BUNDLE_IMAGE) is None  # its publish exports it
    assert stack_disks.ensure_stack_disk(host, "") is None
    assert host.asked == []


def test_a_pinned_stacks_disk_is_asked_for_once_and_a_failed_build_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_OFFICE", OFFICE)
    host = _Host()
    host.fail = "pull access denied"
    assert stack_disks.ensure_stack_disk(host, OFFICE) == {"success": False, "error": "pull access denied"}
    host.fail = ""
    assert stack_disks.ensure_stack_disk(host, f" {OFFICE} ")["file"] == ts.bundle_disk_name(OFFICE)
    assert stack_disks.ensure_stack_disk(host, OFFICE) is None  # seen built in this process
    assert host.asked == [OFFICE, OFFICE]


def test_a_host_that_cannot_be_reached_is_a_failed_build_not_a_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_OFFICE", OFFICE)
    host = _Host()
    host.build_bundle_disk = Mock(side_effect=ConnectionError("refused"))  # type: ignore[method-assign]
    answer = stack_disks.ensure_stack_disk(host, OFFICE)
    assert answer is not None and answer["success"] is False and "refused" in answer["error"]


def test_an_ask_waits_while_another_member_exports_the_same_disk(monkeypatch: pytest.MonkeyPatch, locks: _Locks) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_CODE", CODE)
    other = locks.acquire(CODE)  # another platform member's boot pass is exporting
    host = _Host()
    answers: List[Any] = []
    done = WorkerEvent()

    def _ask() -> None:
        answers.append(stack_disks.ensure_stack_disk(host, CODE))
        done.set()

    WorkerThread(target=_ask, daemon=True).start()
    assert not done.wait(0.2) and host.asked == []  # nothing reaches the host while the export runs
    other.release_sync()
    assert done.wait(5)
    assert host.asked == [CODE] and answers[0]["success"]  # the host finds it up to date
    assert locks.held == set()


def test_a_lock_held_past_the_wait_is_a_failed_build_that_asks_nothing(monkeypatch: pytest.MonkeyPatch, locks: _Locks) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_CODE", CODE)
    monkeypatch.setattr(stack_disks, "_LOCK_WAIT_S", 0.0)
    locks.acquire(CODE)
    host = _Host()
    answer = stack_disks.ensure_stack_disk(host, CODE)
    assert answer is not None and answer["success"] is False and "held its lock" in answer["error"]
    assert host.asked == []


def test_a_host_error_still_frees_the_lock(monkeypatch: pytest.MonkeyPatch, locks: _Locks) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_CODE", CODE)
    host = _Host()
    host.build_bundle_disk = Mock(side_effect=ConnectionError("refused"))  # type: ignore[method-assign]
    assert stack_disks.ensure_stack_disk(host, CODE)["success"] is False
    assert locks.held == set()


def test_the_boot_pass_asks_for_every_pinned_stack_and_skips_the_unpinned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_OFFICE", OFFICE)
    monkeypatch.setenv("MOTET_IMAGE_STACK_CODE", CODE)  # the deployer's content-hash pin
    monkeypatch.setenv("MOTET_IMAGE_STACK_TEAM_R", OFFICE)  # an operator stack on the same image: one disk
    host = _Host()
    answers = stack_disks.prebuild_stack_disks(host)
    assert sorted(host.asked) == sorted([CODE, OFFICE, pinned_image_ref("python-minimal")])
    assert {a["image_stack"] for a in answers} == {"code", "python-minimal", "python-office"}
    assert all(a["success"] for a in answers)
    assert stack_disks.prebuild_stack_disks(host) == [] and len(host.asked) == 3  # a second pass asks nothing
    assert stack_disks.prebuild_stack_disks(Mock(capabilities=frozenset())) == []


@pytest.fixture()
def registry() -> sr.SeatRegistry:
    reg = sr.SeatRegistry(sr.MemorySeatStore())
    sr.set_seat_registry(reg)
    yield reg
    sr.set_seat_registry(None)


@pytest.fixture()
def backend(monkeypatch: pytest.MonkeyPatch, registry: sr.SeatRegistry) -> FirecrackerSeatBackend:
    """A Firecracker backend whose host records disk exports and starts, in order."""
    fc = FirecrackerSeatBackend(base_url="http://host:9400", token="t")
    events: list = []
    fc.fail_build = ""  # type: ignore[attr-defined]
    fc.refuse_start = ""  # type: ignore[attr-defined]

    def _build(oci_image_ref: str, *, size_class: str = "", packages_only: bool = False) -> Dict[str, Any]:
        events.append(("build", oci_image_ref))
        if fc.fail_build:  # type: ignore[attr-defined]
            return {"success": False, "error": fc.fail_build}  # type: ignore[attr-defined]
        return {"success": True, "file": ts.bundle_disk_name(oci_image_ref), "changed": True}

    def _request(payload: Dict[str, Any], first: Any = None) -> Dict[str, Any]:
        events.append(("start", payload.get("bundle")))
        if fc.refuse_start:  # type: ignore[attr-defined]
            return {"success": False, "error": fc.refuse_start}  # type: ignore[attr-defined]
        return {"success": True, "method": "firecracker", "snapshot_id": "workspace-python-office-1",
                "link": {"host": "10.77.3.2", "port": 7788, "secret": "s3", "proof": "tls-psk"}, "volume_id": payload["volume_id"]}

    monkeypatch.setattr(fc, "build_bundle_disk", _build)
    monkeypatch.setattr(fc, "_request", _request)
    fc.events = events  # type: ignore[attr-defined]
    lifecycle = Mock()
    lifecycle._backend = fc
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    # The tenant's workspace tombstones, restored and empty: its own Valkey, not whatever the process Valkey holds.
    tombstones = MemoryRedis()
    tombstones.set(built_marker_key(TUPLE["tenant_id"]), "1")
    monkeypatch.setattr(workspace_tombstones, "_client", lambda: tombstones)
    return fc


def test_a_pinned_python_office_workspace_has_its_disk_built_before_the_start(
    monkeypatch: pytest.MonkeyPatch, backend: FirecrackerSeatBackend,
) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_OFFICE", OFFICE)
    answer = ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1", oci_image_ref=OFFICE)
    disk = ts.bundle_disk_name(OFFICE)
    assert backend.events == [("build", OFFICE), ("start", disk)]  # type: ignore[attr-defined]
    assert answer["bundle"] == disk and answer["link"]["host"] == "10.77.3.2"
    backend.events.clear()  # type: ignore[attr-defined]
    ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1", oci_image_ref=OFFICE)
    assert backend.events == [("start", disk)]  # type: ignore[attr-defined]


def test_a_redeployed_code_pin_needs_no_enable_firecracker(monkeypatch: pytest.MonkeyPatch, backend: FirecrackerSeatBackend) -> None:
    # deploy-app re-pinned code to a new content hash; the worker seat sends that ref.
    monkeypatch.setenv("MOTET_IMAGE_STACK_CODE", CODE)
    ts.ensure_workspace_seat(**{**TUPLE, "image_stack": "code"}, owner_seat_id="core_w1", oci_image_ref=CODE)
    assert backend.events == [("build", CODE), ("start", ts.bundle_disk_name(CODE))]  # type: ignore[attr-defined]


def test_a_bundle_image_workspace_asks_for_no_build(monkeypatch: pytest.MonkeyPatch, backend: FirecrackerSeatBackend) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_OFFICE", OFFICE)
    ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1", oci_image_ref=BUNDLE_IMAGE)
    assert backend.events == [("start", ts.bundle_disk_name(BUNDLE_IMAGE))]  # type: ignore[attr-defined]


def test_a_failed_build_still_tries_the_start_and_a_refusal_names_the_build_error(
    monkeypatch: pytest.MonkeyPatch, backend: FirecrackerSeatBackend,
) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_OFFICE", OFFICE)
    backend.fail_build = "bundle disk built but not pushed: s3 down"  # type: ignore[attr-defined]
    # The disk is on this host though the push failed: the start goes on.
    assert ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1", oci_image_ref=OFFICE)["link"]
    backend.fail_build = "pull access denied"  # type: ignore[attr-defined]
    backend.refuse_start = "bundle disk 'x' is not on this host"  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError, match="not on this host.*python-office stack disk was not built: pull access denied"):
        ts.ensure_workspace_seat(**TUPLE, owner_seat_id="core_w1", oci_image_ref=OFFICE)
