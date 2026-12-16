"""
Motet - Deploy Child Refusal Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    A deploy command that runs validate or publish as a child keeps the
    child's refusal a refusal. ``motet.do`` raises the child's failure as
    ``CommandExecutionError``; when the child refused (``BundleDeployError``:
    a failed lint, a bundle whose code does not import in its image) the
    parent raises ``BundleDeployError`` again with the child's message and
    its details (lint errors included), and the deploy route answers that
    422 with the reason. Any other failure is raised as it is, and the route
    answers it 500.

Dependencies:
    - pytest, FastAPI's HTTPException
    - motet.core.bundles.deploy: _do_child
    - motet.interfaces.api.v1.deploy: _command_data

Usage:
    pytest tests/unit/bundles/test_deploy_child_refusal.py -q

Notes:
    - The envelopes are built as the command decorator builds them: the
      raised exception's class name is the error type, its attributes are
      under ``error.details``.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest
from fastapi import HTTPException

from motet.core.bundles.deploy import _do_child
from motet.core.bundles.deploy_models import BundleDeployError
from motet.core.commands.response_models import CommandExecutionError
from motet.interfaces.api.v1.deploy import _command_data

DESCRIBE_FAILED = ("Bundle describe failed: describe failed in motet/bundle-x (exit 3): "
                   "ModuleNotFoundError: No module named 'structlog'")


class _Motet:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def do(self, command: Any, data: Any = None) -> Any:
        raise self.error


def _child_error(error_type: str, message: str, raised: Dict[str, Any]) -> CommandExecutionError:
    return CommandExecutionError(error_type=error_type, message=message, details={"details": raised},
                                 recoverable=False, command_type="core.publish_bundle", command_id="c-1")


def _envelope(exc: Exception) -> Dict[str, Any]:
    return {"status": "error", "error": {"type": type(exc).__name__, "message": str(exc),
                                         "details": {"details": getattr(exc, "details", {})}}}


def test_a_childs_refusal_is_raised_again_as_a_refusal_and_answers_422() -> None:
    child = _child_error("BundleDeployError", DESCRIBE_FAILED,
                         {"bundle_id": "x", "cause": "ModuleNotFoundError: No module named 'structlog'"})
    with pytest.raises(BundleDeployError) as raised:
        _do_child(_Motet(child), object(), {})
    assert str(raised.value) == DESCRIBE_FAILED and raised.value.details["cause"].startswith("ModuleNotFoundError")
    with pytest.raises(HTTPException) as answered:
        _command_data(_envelope(raised.value), operation="Upload")
    assert answered.value.status_code == 422 and answered.value.detail == DESCRIBE_FAILED


def test_a_childs_lint_errors_reach_the_answer() -> None:
    lint = [{"file": "commands/hello.py", "line": 3, "message": "imports motet"}]
    child = _child_error("BundleDeployError", "Lint failed", {"lint_errors": lint})
    with pytest.raises(BundleDeployError) as raised:
        _do_child(_Motet(child), object(), {})
    with pytest.raises(HTTPException) as answered:
        _command_data(_envelope(raised.value), operation="Upload")
    assert answered.value.status_code == 422 and "commands/hello.py:3 imports motet" in answered.value.detail


def test_any_other_child_failure_is_raised_as_it_is_and_answers_500() -> None:
    child = _child_error("RuntimeError", "registry unavailable", {})
    with pytest.raises(CommandExecutionError) as raised:
        _do_child(_Motet(child), object(), {})
    assert raised.value is child
    with pytest.raises(HTTPException) as answered:
        _command_data(_envelope(raised.value), operation="Upload")
    assert answered.value.status_code == 500
