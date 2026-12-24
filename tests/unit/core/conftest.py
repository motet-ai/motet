"""
Motet — unit test fixtures for motet.core

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    Shared fixtures for ``tests/unit/core/``. ``in_memory_command_data`` keeps command-data storage in a dict so tests
    that build or join commands never write encrypted payloads through the
    process Redis and tenant vault. ``user_workflow_catalog`` keeps every
    tenant's saved (``user.*``) workflows in a dict, the one record every
    workflow lookup reads.

Dependencies:
    - pytest
    - motet.core.distributed: ``get_redis_command_data_manager`` is swapped
      by ``in_memory_command_data``
    - motet.core.workflow.user_catalog: its catalog reads and writes are
      swapped by ``user_workflow_catalog``

Usage:
    Collected automatically under ``tests/unit/core/``. Request the store
    fixture by name::

        def test_gather(in_memory_command_data):
            gather = GatherCommand.create(commands=[child], tenant_id="t", ...)
            assert in_memory_command_data.stored

        def test_share(user_workflow_catalog):
            run_workflow_builder(mode="register", ...)
            assert user_workflow_catalog.rows["acme"]

Notes:
    - Command transport serialization stores every command's data (the size
      threshold defaults to 0) and encrypts it with the tenant KEK from the
      vault. Against a live Redis that holds another master key's KEK rows
      (a local dev stack) that raises, so routing and composition tests
      request ``in_memory_command_data`` instead of reaching Redis at all.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import pytest


class InMemoryCommandDataManager:
    """Dict-backed stand-in for ``RedisCommandDataManager`` store/retrieve."""

    def __init__(self) -> None:
        self.stored: Dict[str, Dict[str, Any]] = {}

    def store_command_data(
        self,
        command_id: str,
        data: Dict[str, Any],
        command_timeout_seconds: Optional[int] = None,
        command_type: str = "unknown",
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> str:
        key = f"command:data:{tenant_id or 'platform'}:{command_id}"
        self.stored[key] = data
        return key

    def retrieve_command_data(
        self, key: str, *, tenant_id: Optional[str], project_id: Optional[str]
    ) -> Dict[str, Any]:
        return self.stored[key]

    def retrieve_command_data_and_grant(
        self, key: str, *, tenant_id: Optional[str], project_id: Optional[str]
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        return self.stored[key], None


@pytest.fixture
def in_memory_command_data(monkeypatch: pytest.MonkeyPatch) -> InMemoryCommandDataManager:
    """Route command-data storage to a dict for the duration of one test."""
    manager = InMemoryCommandDataManager()
    factory = lambda *_a, **_k: manager  # noqa: E731
    monkeypatch.setattr(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        factory,
    )
    return manager


class InMemoryWorkflowCatalog:
    """Each tenant's saved workflows as ``rows[tenant][workflow_id] = definition dict``."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Dict[str, Any]]] = {}

    def persist(self, workflow: Any, *, tenant_id: Optional[str] = None) -> str:
        payload = workflow.to_dict() if hasattr(workflow, "to_dict") else dict(workflow)
        tid = tenant_id or (payload.get("metadata") or {}).get("tenant_id")
        if not tid:
            raise ValueError("tenant_id is required to persist a user workflow")
        self.rows.setdefault(tid, {})[str(payload["workflow_id"])] = payload
        return f"{tid}:user_wf:{payload['workflow_id']}"

    def delete(self, workflow_id: str, *, tenant_id: Optional[str] = None) -> bool:
        return self.rows.get(tenant_id or "", {}).pop(workflow_id, None) is not None

    def fetch(self, workflow_id: str, *, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        row = self.rows.get(tenant_id or "", {}).get(workflow_id)
        return dict(row) if row is not None else None

    def ids(self, tenant_id: Optional[str] = None) -> list:
        return sorted(self.rows.get(tenant_id or "", {}))


@pytest.fixture()
def user_workflow_catalog(monkeypatch: pytest.MonkeyPatch) -> InMemoryWorkflowCatalog:
    """Saved workflows in a dict: the builder writes it and every lookup reads it."""
    from motet.core.workflow import user_catalog

    catalog = InMemoryWorkflowCatalog()
    monkeypatch.setattr(user_catalog, "persist_user_workflow", catalog.persist)
    monkeypatch.setattr(user_catalog, "delete_user_workflow", catalog.delete)
    monkeypatch.setattr(user_catalog, "fetch_user_workflow_dict", catalog.fetch)
    monkeypatch.setattr(user_catalog, "list_user_workflow_ids", catalog.ids)
    return catalog
