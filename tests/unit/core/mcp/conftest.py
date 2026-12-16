"""
Motet - MCP Unit Test Fixtures

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Shared pytest fixtures and collection hooks for the MCP unit tests: an
    autouse patch of get_redis_client so no MCP unit test reaches a real
    Redis, and a hook that marks performance / concurrency / stress tests
    slow.

Dependencies:
    - pytest: fixtures, markers, and collection hooks
    - unittest.mock: AsyncMock / MagicMock behind the Redis patch
    - motet.core.distributed.redis_manager.get_redis_client: patched for every test

Usage:
    pytest tests/unit/core/mcp -q

Notes:
    - mock_redis_manager is autouse: no MCP unit test reaches a real Redis
      through get_redis_client; tests needing a sync client patch it themselves.
      It patches through monkeypatch, so a test's own monkeypatch of
      get_redis_client unwinds on the same stack and nothing leaks past the test.
    - pytest_collection_modifyitems adds the slow marker to tests named
      performance / concurrent / stress.
"""

import pytest
from unittest.mock import MagicMock, AsyncMock


@pytest.fixture(autouse=True)
def mock_redis_manager(monkeypatch):
    """Automatically mock Redis manager for all tests.

    Patches through ``monkeypatch`` so a test that monkeypatches
    ``get_redis_client`` again unwinds on the same undo stack. A separate
    ``patch()`` context would exit before ``monkeypatch`` undoes (the parent
    conftest's autouse fixture sets ``monkeypatch`` up first), and the test's
    undo would then put this MagicMock back for every later test.
    """
    mock_client = AsyncMock()
    mock_client.ping.return_value = True
    mock_get_client = MagicMock(return_value=mock_client)
    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_redis_client", mock_get_client
    )
    yield mock_client


def pytest_collection_modifyitems(config, items):
    """Mark performance / concurrency / stress tests slow."""
    for item in items:
        if any(keyword in item.name.lower() for keyword in ["performance", "concurrent", "stress"]):
            item.add_marker(pytest.mark.slow)
