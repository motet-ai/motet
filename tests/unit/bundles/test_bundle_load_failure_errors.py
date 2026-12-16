"""
Motet - A failed bundle load reaches the caller

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    When a worker's load of a bundle failed, a call of that bundle's
    command or tool on the worker answers with the load's reason
    (``BundleLoadFailedError``) instead of "Unknown command type" or "not
    found in registry": ``bundle_reload.load_failure_error``, the command
    path (``deserialize_from_transport``), the tool path
    (``_execute_regular_tool``) and the public error a client sees
    (``command_failed``, never the worker id).

Dependencies:
    - motet.core.bundles.bundle_reload, motet.core.bundles.hosting
    - motet.core.commands.distributed, motet.core.commands.builtin.tool, motet.core.commands.public_errors

Usage:
    pytest tests/unit/bundles/test_bundle_load_failure_errors.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from motet.core.bundles import bundle_reload
from motet.core.bundles.hosting import BUNDLE_LOAD_FAILED, BundleLoadFailedError

pytestmark = pytest.mark.unit

REASON = ("bundle process for 'sales' exited with code 1 before it connected: import_failed "
          "error=\"TypeError: _command_register() got an unexpected keyword argument 'required_capabilities'\"")


@pytest.fixture
def failed_sales(monkeypatch: pytest.MonkeyPatch) -> None:
    """This worker holds sales as failed to load, crm as loaded."""
    monkeypatch.setattr(bundle_reload, "_held", {
        "sales": {"bundle_version": "b624cc9dd5ca0162a264", "load_status": bundle_reload.LOAD_FAILED, "error": REASON},
        "crm": {"bundle_version": "v1", "load_status": "loaded"},
    })
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "bundle_1234")
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {"sales.lookup": "sales", "sales.search": "sales", "crm.find": "crm"})


def test_the_failed_bundles_command_and_tool_name_the_load_reason(failed_sales: None) -> None:
    error = bundle_reload.load_failure_error("sales.lookup")
    assert isinstance(error, BundleLoadFailedError)
    assert (error.bundle_id, error.bundle_version, error.worker_id) == ("sales", "b624cc9dd5ca0162a264", "bundle_1234")
    message = str(error)
    assert message.startswith("bundle 'sales' version b624cc9dd5ca failed to load, so sales.lookup cannot run: ")
    assert "required_capabilities" in message and "bundle_1234" not in message
    tool = bundle_reload.load_failure_error("sales.search", "core.tool_execution")
    assert isinstance(tool, BundleLoadFailedError) and "sales.search cannot run" in str(tool)


def test_a_loaded_or_unknown_bundle_and_core_names_get_no_load_error(failed_sales: None) -> None:
    assert bundle_reload.load_failure_error("crm.lookup") is None
    assert bundle_reload.load_failure_error("billing.lookup") is None
    assert bundle_reload.load_failure_error("core.agent_turn") is None
    assert bundle_reload.load_failure_error("sales.skill.runner", "core.tool_execution") is None


def test_the_command_path_raises_the_load_error_not_unknown_type(failed_sales: None) -> None:
    from motet.core.commands.distributed import DistributedCommand

    transport = json.dumps({"envelope": {"command_id": "c1", "command_type": "sales.lookup", "tenant_id": "acme",
                                         "project_id": "default"}, "payload": {}})
    with pytest.raises(BundleLoadFailedError, match="sales.lookup cannot run: .*required_capabilities"):
        DistributedCommand.deserialize_from_transport(transport)
    other = transport.replace("sales.lookup", "billing.lookup")
    with pytest.raises(ValueError, match="Unknown command type: billing.lookup"):
        DistributedCommand.deserialize_from_transport(other)


def test_the_tool_path_raises_the_load_error_not_not_found(failed_sales: None) -> None:
    from motet.core.commands.builtin.tool import _execute_regular_tool

    registry = SimpleNamespace(get=lambda name: None, list_items=lambda: {})
    stack = SimpleNamespace(tool_registry=registry)
    data = SimpleNamespace(tool_name="sales.search", parameters={})
    with pytest.raises(BundleLoadFailedError, match="sales.search cannot run"):
        _execute_regular_tool(data, SimpleNamespace(), stack)  # type: ignore[arg-type]
    data.tool_name = "billing.search"
    with pytest.raises(ValueError, match="not found in registry"):
        _execute_regular_tool(data, SimpleNamespace(), stack)  # type: ignore[arg-type]


def test_a_client_gets_command_failed_with_the_reason(failed_sales: None) -> None:
    from motet.core.commands.public_errors import PublicErrorCode, public_error_for

    error = bundle_reload.load_failure_error("sales.lookup")
    for seen in (error, f"Command execution failed: BundleLoadFailedError: {error}"):
        public: Dict[str, Any] = public_error_for(seen).http_body()
        assert public_error_for(seen).code == PublicErrorCode.COMMAND_FAILED
        assert BUNDLE_LOAD_FAILED in json.dumps(public) and "bundle_1234" not in json.dumps(public)
