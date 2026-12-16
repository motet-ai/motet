"""
Motet - MotetStack memory and vector store errors (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    A memory or vector store that is on but fails to build is broken, not
    off: ``MotetStack`` leaves the attribute None and records why in
    ``memory_error`` / ``vector_error`` (logged ``memory_init_failed`` /
    ``vector_init_failed``), with no in-memory stand-in. The stack's memory
    manager then refuses a vector recall with ``VectorMemoryBroken``. Vector
    memory turned off leaves both None with no error.

Dependencies:
    - motet.core.stack: MotetStack, the module's store builders
    - motet.core.memory.manager: VectorMemoryBroken
    - structlog.testing: captured log events

Usage:
    pytest tests/unit/core/test_stack_memory_errors.py -q

Notes:
    - The orchestrator is replaced with a Mock and its async initialize is
      not run, so no Redis is reached.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import structlog

from motet.core.config import Config
from motet.core.memory.manager import VectorMemoryBroken


def _build_stack(config: Config, **kwargs: Any) -> Any:
    from motet.core.stack import MotetStack

    with patch("motet.core.stack.DistributedOrchestrator", MagicMock()), \
            patch("motet.core.utils.async_helpers.run_async_safe", lambda _coro: None):
        return MotetStack(config, **kwargs)


def _embed(_text: str) -> list:
    return [0.0, 0.0, 0.0]


def test_a_memory_store_that_fails_to_build_is_broken_not_replaced() -> None:
    with patch("motet.core.stack.store_registry.build", side_effect=ConnectionError("valkey down")), \
            structlog.testing.capture_logs() as logs:
        stack = _build_stack(Config(enable_memory=True))

    assert stack.memory is None
    assert stack.memory_error == "ConnectionError: valkey down"
    assert [e for e in logs if e["event"] == "memory_init_failed" and e["log_level"] == "error"]


def test_a_vector_store_that_fails_to_build_is_broken_and_the_manager_refuses_recall() -> None:
    with patch("motet.core.stack.build_memory_vector_store", side_effect=RuntimeError("index create refused")), \
            structlog.testing.capture_logs() as logs:
        stack = _build_stack(Config(enable_vector_memory=True), embedding_fn=_embed, embedding_dim=3)

    assert stack.vector is None
    assert stack.vector_error == "RuntimeError: index create refused"
    assert stack.memory is not None and stack.memory_error is None
    assert [e for e in logs if e["event"] == "vector_init_failed" and e["log_level"] == "error"]

    ctx = SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada", conversation_id="c1",
                          metadata={})
    with pytest.raises(VectorMemoryBroken, match="index create refused"):
        stack.memory_manager.hybrid_retrieve("where do I live", motet_context=ctx)


def test_vector_memory_off_has_no_store_and_no_error() -> None:
    stack = _build_stack(Config(enable_vector_memory=False))

    assert stack.vector is None and stack.vector_error is None
    assert stack.memory is not None and stack.memory_error is None
