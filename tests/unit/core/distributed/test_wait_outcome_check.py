"""
Motet - Wait-outcome existence check tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    ``has_command_wait_outcome`` answers whether a child's outcome is stored.
    An outage raises instead of answering "nothing stored": its caller would
    otherwise write a synthesized failure over a real outcome.

Dependencies:
    - pytest
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/distributed/test_wait_outcome_check.py -q

Notes:
    - Encryption is off; the check reads only whether a body exists.
"""

from __future__ import annotations

import pytest

from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager
from tests.fixtures.memory_redis import MemoryRedis


def test_a_stored_outcome_is_found_and_a_missing_one_is_not() -> None:
    redis = MemoryRedis()
    manager = RedisCommandDataManager(redis_client=redis, enable_encryption=False)
    redis.set("acme:cmd:outcome:c1", b"{}")
    assert manager.has_command_wait_outcome("c1", tenant_id="acme") is True
    assert manager.has_command_wait_outcome("c2", tenant_id="acme") is False


def test_an_outage_raises_rather_than_answering_nothing_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = RedisCommandDataManager(redis_client=MemoryRedis(), enable_encryption=False)

    def down(*_a, **_k):
        raise ConnectionError("valkey unreachable")

    monkeypatch.setattr("motet.core.distributed.redis_manager.portal_redis_call", down)
    with pytest.raises(ConnectionError):
        manager.has_command_wait_outcome("c1", tenant_id="acme")
