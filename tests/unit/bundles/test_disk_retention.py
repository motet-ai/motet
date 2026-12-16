"""
Motet - Bundle disks in use tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    The platform lists every bundle disk a package version in any owner's
    registry names (exec image, mcp server image, hosted worker packages)
    and every pinned stack's, and writes the list to the runtime bucket for
    the host's retention; a read that fails writes nothing.

Dependencies:
    - motet.core.bundles.disk_retention: the list and its write
    - motet.core.bundles.hosting: the disk names
    - tests.unit.conftest: the in-memory bundle record

Usage:
    pytest tests/unit/bundles/test_disk_retention.py -q

Notes:
    - The transport is a recorder; nothing reaches S3.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

import pytest

from motet.core.bundles import disk_retention as dr
from motet.core.bundles.hosting import bundle_disk_name, bundle_packages_disk_name

EXEC = "registry.example/acme/sales@sha256:" + "a" * 64
SERVER = "registry.example/mcp/weather@sha256:" + "b" * 64
WORKER = "registry.example/bundles/crm@sha256:" + "c" * 64
STACK = "registry.example/stacks/python@sha256:" + "d" * 64


class _Transport:
    def __init__(self) -> None:
        self.puts: List[Tuple[str, bytes, str]] = []

    def put(self, key: str, body: bytes, *, content_type: str = "") -> None:
        self.puts.append((key, body, content_type))


def _publish(record: Any, owner: str, name: str, version: str, catalog: Dict[str, Any]) -> None:
    record.write(owner, lambda tx: tx.put_package(name, version, {"name": name, "catalog": catalog}, 1.0))


def test_every_package_version_and_pinned_stack_names_its_disk(memory_bundle_record: Any) -> None:
    _publish(memory_bundle_record, "platform", "sales", "v1", {"exec": {"oci_image_ref": EXEC}})
    _publish(memory_bundle_record, "acme", "weather", "v2", {"type": "mcp", "server": {"exec_image": SERVER}})
    _publish(memory_bundle_record, "acme", "crm", "v3", {"exec": {"worker_image_ref": WORKER}})
    _publish(memory_bundle_record, "acme", "notes", "v4", {"exec": {}})  # names no disk
    disks = dr.bundle_disks_in_use(stack_refs=[STACK])
    assert disks == {bundle_disk_name(EXEC), bundle_disk_name(SERVER), bundle_packages_disk_name(WORKER),
                     bundle_disk_name(STACK)}
    assert bundle_packages_disk_name(WORKER) != bundle_disk_name(WORKER)


def test_the_list_goes_to_the_runtime_bucket(memory_bundle_record: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(memory_bundle_record, "platform", "sales", "v1", {"exec": {"oci_image_ref": EXEC}})
    monkeypatch.setattr("motet.core.distributed.seats.stack_disks.pinned_stack_refs", lambda env=None: {})
    transport = _Transport()
    monkeypatch.delenv("MOTET_FC_RUNTIME_S3", raising=False)
    assert dr.publish_bundle_disks_in_use(transport=transport)["status"] == "skipped" and transport.puts == []
    monkeypatch.setenv("MOTET_FC_RUNTIME_S3", "s3://bkt/runtime/")
    answer = dr.publish_bundle_disks_in_use(transport=transport, now=1800000000.0)
    assert answer == {"status": "success", "disks": 1, "versions": 1, "key": "runtime/retention/bundle-disks.json"}
    key, body, content_type = transport.puts[0]
    assert key == "runtime/retention/bundle-disks.json" and content_type == "application/json"
    assert json.loads(body) == {"at": 1800000000.0, "disks": [bundle_disk_name(EXEC)], "versions": 1}


def test_a_record_that_cannot_be_read_writes_nothing(memory_bundle_record: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_FC_RUNTIME_S3", "s3://bkt/runtime")

    def broken() -> List[Dict[str, Any]]:
        raise RuntimeError("catalog database unreachable")

    monkeypatch.setattr(memory_bundle_record, "all_packages", broken)
    transport = _Transport()
    with pytest.raises(RuntimeError):
        dr.publish_bundle_disks_in_use(transport=transport)
    assert transport.puts == []
