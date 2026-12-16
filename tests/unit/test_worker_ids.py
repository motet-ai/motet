"""
Motet - Worker id tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Every worker id starts with the role it serves (``ROLE_PREFIXES``):
    ``get_worker_id`` keeps an id that names its role and puts ``core_`` on
    one that does not, ``is_valid_worker_id`` accepts only those shapes,
    ``extract_hostname_from_worker_id`` reads the name after the role back,
    and ``role_prefixed`` is the one place the prefixing happens.

Dependencies:
    - motet.core.workers.worker_utils: the id helpers under test

Usage:
    pytest tests/unit/test_worker_ids.py -q

Notes:
    - ``MOTET_WORKER_ID`` is set per test.
"""

from __future__ import annotations

import pytest

from motet.core.workers import worker_utils


def test_get_worker_id_puts_core_on_an_id_that_names_no_role(monkeypatch) -> None:
    monkeypatch.setenv("MOTET_WORKER_ID", "worker1")
    assert worker_utils.get_worker_id() == "core_worker1"


@pytest.mark.parametrize("named", ["core_worker1", "platform_a", "media_1", "bundle_0d84c43e84", "valkey_acme"])
def test_get_worker_id_keeps_an_id_that_names_its_role(monkeypatch, named: str) -> None:
    monkeypatch.setenv("MOTET_WORKER_ID", named)
    assert worker_utils.get_worker_id() == named


def test_is_valid_worker_id_accepts_role_prefixed_ids_only() -> None:
    for good in ("core_worker1", "media_a1b2c3d4", "bundle_0d84c43e84", "mcp_1a2b3c4d5e", "valkey_acme",
                 "broker_1a2b3c4d5e", "workspace_k1", "platform_a"):
        assert worker_utils.is_valid_worker_id(good) is True, good
    for bad in ("other_5a0aaf4d", "manager_acme", "worker1", "core_", "platform", "", None):
        assert worker_utils.is_valid_worker_id(bad) is False, bad  # type: ignore[arg-type]


def test_extract_hostname_from_worker_id() -> None:
    assert worker_utils.extract_hostname_from_worker_id("core_host1") == "host1"
    assert worker_utils.extract_hostname_from_worker_id("platform_a") == "a"
    assert worker_utils.extract_hostname_from_worker_id("other_host1") is None


def test_role_prefixed_is_idempotent_and_takes_a_prefix() -> None:
    assert worker_utils.role_prefixed("worker1") == "core_worker1"
    assert worker_utils.role_prefixed("core_worker1") == "core_worker1"
    assert worker_utils.role_prefixed("media_1") == "media_1"
    assert worker_utils.role_prefixed("1", "media_") == "media_1"
    assert worker_utils.ROLE_PREFIXES[0] == worker_utils.CORE_PREFIX == "core_"
