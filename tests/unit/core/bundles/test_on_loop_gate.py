"""
Motet - on_loop Gate Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-03

Description:
    Unit tests for the BlockBuster on_loop harness helper.

Dependencies:
    - pytest
    - motet.core.bundles.on_loop_gate
"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest

from motet.core.bundles.on_loop_gate import run_on_loop_check


def test_run_on_loop_check_requires_blockbuster() -> None:
    with patch.dict(sys.modules, {"blockbuster": None}):
        with pytest.raises(RuntimeError, match="blockbuster is required"):
            run_on_loop_check(lambda: None)


def test_run_on_loop_check_uses_blockbuster() -> None:
    activator = MagicMock()
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=None)
    ctx.__exit__ = MagicMock(return_value=False)
    activator.activate.return_value = ctx
    fake_mod = MagicMock()
    fake_mod.BlockBuster.return_value = activator

    with patch.dict(sys.modules, {"blockbuster": fake_mod}):
        assert run_on_loop_check(lambda: 7) == 7
    ctx.__enter__.assert_called_once()
    ctx.__exit__.assert_called_once()


def test_real_blockbuster_raises_on_blocking_call() -> None:
    """The real library must fail a blocking body at the offending call."""
    blockbuster = pytest.importorskip("blockbuster")

    def body() -> None:
        import time

        time.sleep(0.01)

    with pytest.raises(blockbuster.BlockingError):
        run_on_loop_check(body)


def test_real_blockbuster_passes_nonblocking_body() -> None:
    pytest.importorskip("blockbuster")
    assert run_on_loop_check(lambda: 7) == 7
