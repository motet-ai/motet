"""
Motet - Unit-test package fixtures

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Package-wide autouse helpers for ``tests/unit/``. Each unit test gets a
    fresh in-memory record in every record family
    (``tests/fixtures/record_families.py``: the vault, service accounts,
    tenants, bundle registries, schedules, budgets), so none needs Postgres;
    each slot's session record (``tests/conftest.py``) is put back afterwards.
    A test reaches one through its named fixture (``memory_schedule_record``
    and the like) or all of them through ``memory_records``.

Dependencies:
    - pytest
    - tests.fixtures.record_families: the per-test records

Usage:
    Collected automatically under ``tests/unit/`` — no imports required.

Notes:
    The API's cached project statuses are dropped before each test, since
    they were read from another test's catalog, and so is the index of which
    bundle serves a name (``motet.core.bundles.bundle_names``).

    A worker's tenant assignment is put back after each test: claiming or
    adopting a tenant (``worker_assignment.claim_tenant_assignment``,
    ``adopt_seat_assignment``) sets the cached assignment, its environment
    variables and the seat log's tenant directly, not through monkeypatch,
    and a later test (in whatever order xdist runs it) would read that
    tenant as its own.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, Iterator

import pytest

from motet.core.memory.floors import Floors


@pytest.fixture(autouse=True)
def memory_records() -> Iterator[Dict[str, Any]]:
    """A fresh in-memory record for every record family in each unit test (no Postgres).

    The API's cached project statuses, identity providers and principal
    cut-offs are dropped too: they were read from another test's catalog.
    """
    from tests.fixtures.record_families import memory_records as _installed

    projects = sys.modules.get("motet.interfaces.api.shared.projects")
    if projects is not None:
        projects.forget_project_status()
    providers = sys.modules.get("motet.core.security.identity_providers")
    if providers is not None:
        providers.forget_providers()
    cutoffs = sys.modules.get("motet.core.security.principal_cutoffs")
    if cutoffs is not None:
        cutoffs.forget_cutoffs()
    with _installed() as records:
        yield records


@pytest.fixture
def _memory_vault_record(memory_records: Dict[str, Any]) -> Any:
    return memory_records["vault"]


@pytest.fixture
def memory_service_account_record(memory_records: Dict[str, Any]) -> Any:
    return memory_records["service_account"]


@pytest.fixture
def memory_tenant_catalog(memory_records: Dict[str, Any]) -> Any:
    return memory_records["tenant"]


@pytest.fixture
def memory_bundle_record(memory_records: Dict[str, Any]) -> Any:
    return memory_records["bundle"]


@pytest.fixture
def memory_schedule_record(memory_records: Dict[str, Any]) -> Any:
    return memory_records["schedule"]


@pytest.fixture
def memory_budget_record(memory_records: Dict[str, Any]) -> Any:
    return memory_records["budget"]


#: The floors the unit suite's memory tests run against. The vector stand-ins in these tests score facts by a
#: bag-of-words cosine (unrelated pairs near 0, related ones 0.4 to 0.6), so the floors are on that scale, not
#: the stack's model's; a test about a real model's set names it (``floors_for``).
UNIT_FLOORS = Floors(
    recall_min_similarity=0.30, forget_min_similarity=0.40, forget_match_margin=0.10,
    weak_match_below=0.35, weak_match_min_similarity=0.20,
    search_min_similarity=0.35, search_min_score=0.30, anchor_min_similarity=0.35,
)


@pytest.fixture(autouse=True)
def _unit_floors(monkeypatch):
    """Memory's floors are the unit suite's set (``UNIT_FLOORS``) unless a test asks for a model's."""
    from motet.core.memory import floors as _floors

    monkeypatch.setattr(_floors, "_for_configured", lambda _model: UNIT_FLOORS)


@pytest.fixture(autouse=True)
def _fresh_bundle_names():
    """Each test reads which bundle serves a name afresh (``bundle_names`` caches per tenant)."""
    from motet.core.bundles import bundle_names

    bundle_names.invalidate()
    yield
    bundle_names.invalidate()


@pytest.fixture(autouse=True)
def _fresh_audit_partitions():
    """Each test's first audit or cost write asks for its month's partition (the store remembers months per process)."""
    store = sys.modules.get("motet.core.audit.store")
    if store is not None:
        store.forget_partitions()
    yield


#: What claiming or adopting a tenant sets outside monkeypatch, besides the cached assignment and the seat log's tenant.
_ASSIGNMENT_ENV = ("MOTET_WORKER_ASSIGNED_TENANT_ID", "MOTET_WORKER_BLANK_POOL", "MOTET_MCP_MANAGER_ID",
                   "MOTET_MCP_ENABLED")
_NOT_LOADED = object()


@pytest.fixture(autouse=True)
def _restore_worker_assignment() -> Iterator[None]:
    """Each test starts with the worker assignment the one before it started with (none of its tenant).

    Only modules already imported are read, so a test that checks what an import pulls in sees no difference.
    """
    env = {name: os.environ.get(name) for name in _ASSIGNMENT_ENV}
    assignment_mod = sys.modules.get("motet.core.workers.worker_assignment")
    log_mod = sys.modules.get("motet.core.seat.tenant_log")
    assignment = assignment_mod._assignment if assignment_mod is not None else _NOT_LOADED
    log_tenant = log_mod._tenant if log_mod is not None else _NOT_LOADED
    yield
    for name, value in env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    assignment_mod = sys.modules.get("motet.core.workers.worker_assignment")
    if assignment_mod is not None:
        assignment_mod._assignment = assignment_mod._UNRESOLVED if assignment is _NOT_LOADED else assignment
    log_mod = sys.modules.get("motet.core.seat.tenant_log")
    if log_mod is not None:
        log_mod.set_tenant(None if log_tenant is _NOT_LOADED else log_tenant)
