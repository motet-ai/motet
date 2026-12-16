"""
Motet — unit test fixtures for motet.core

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    Shared fixtures for ``tests/unit/core/``. ``in_memory_command_data`` keeps command-data storage in a dict so tests
    that build or join commands never write encrypted payloads through the
    process Redis and tenant vault.

Dependencies:
    - pytest
    - motet.core.distributed: ``get_redis_command_data_manager`` is swapped
      by ``in_memory_command_data``

Usage:
    Collected automatically under ``tests/unit/core/``. Request the store
    fixture by name::

        def test_gather(in_memory_command_data):
            gather = GatherCommand.create(commands=[child], tenant_id="t", ...)
            assert in_memory_command_data.stored

Notes:
    - Command transport serialization stores every command's data (the size
      threshold defaults to 0) and encrypts it with the tenant KEK from the
      vault. Against a live Redis that holds another master key's KEK rows
      (a local dev stack) that raises, so routing and composition tests
      request ``in_memory_command_data`` instead of reaching Redis at all.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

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
