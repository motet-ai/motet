"""
Motet - Bundle MCP Services Lint Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A bundle whose ``config/mcp.yaml`` (or ``.yml``) lists ``services:`` is
    refused, with the reason, by the SDK's contract check
    (``motet_sdk.bundle_build.contract.mcp_service_errors``), by the
    runtime's lint gate (``_lint_bundle``) and by the per-file lint publish
    and upload run (``_collect_lint_errors``). A ``config/mcp.yaml`` without
    services passes. ``motet bundle lint``'s step reports the finding
    once when both linters find it.

Dependencies:
    - motet.core.bundles.bundle_lint: the runtime lint
    - motet_sdk.bundle_build.contract / check: the SDK's checks

Usage:
    pytest tests/unit/bundles/test_bundle_mcp_services_lint.py -q
"""

from __future__ import annotations

from typing import Dict

import pytest

from motet.core.bundles.bundle_lint import _collect_lint_errors, _lint_bundle
from motet_sdk.bundle_build import check
from motet_sdk.bundle_build.contract import MCP_SERVICES_RULE, contract_errors, mcp_service_errors

pytestmark = pytest.mark.unit

MANIFEST = b"format_version: '1'\ntype: app\nnamespace: demo\nname: demo\nversion: '0.1.0'\npermissions: {}\n"
MCP_SERVICES = b"""services:
  - service_id: weather
    transport: stdio
    command: npx
    args: ["-y", "weather-mcp"]
"""


def _files(mcp_name: str = "config/mcp.yaml", mcp: bytes = MCP_SERVICES) -> Dict[str, bytes]:
    return {"manifest.yaml": MANIFEST, mcp_name: mcp}


@pytest.mark.parametrize("name", ["config/mcp.yaml", "config/mcp.yml"])
def test_contract_refuses_bundle_mcp_services(name: str) -> None:
    errors = mcp_service_errors(_files(name))
    assert [(e["file"], e["severity"], e["message"]) for e in errors] == [(name, "error", MCP_SERVICES_RULE)]
    assert "mcp.<bundle>.<service>.<tool>" in MCP_SERVICES_RULE
    assert any(e["message"] == MCP_SERVICES_RULE for e in contract_errors(_files(name)))


def test_mcp_yaml_without_services_passes() -> None:
    assert mcp_service_errors(_files(mcp=b"services: []\n")) == []
    assert mcp_service_errors(_files(mcp=b"# nothing\n")) == []
    assert mcp_service_errors({"manifest.yaml": MANIFEST}) == []


def test_runtime_lint_gate_refuses_bundle_mcp_services() -> None:
    passed, errors = _lint_bundle(_files())
    assert not passed
    assert [e.message for e in errors if e.file == "config/mcp.yaml" and e.severity == "error"] == [MCP_SERVICES_RULE]


def test_publish_lint_refuses_bundle_mcp_services() -> None:
    errors = _collect_lint_errors(_files())
    assert [e.message for e in errors if e.severity == "error"] == [MCP_SERVICES_RULE]


def test_cli_lint_step_reports_the_refusal_once(monkeypatch: pytest.MonkeyPatch) -> None:
    platform = {"name": "lint", "ok": False, "where": "this interpreter",
                "errors": [e.model_dump() for e in _lint_bundle(_files())[1]]}
    monkeypatch.setattr(check, "_platform_lint", lambda files, image=None: dict(platform))
    step = check.lint(_files())
    assert not step["ok"]
    assert [e["message"] for e in step["errors"]].count(MCP_SERVICES_RULE) == 1


def test_lint_without_mcp_config_is_unchanged() -> None:
    passed, errors = _lint_bundle({"manifest.yaml": MANIFEST})
    assert passed, [e.message for e in errors]
    assert not any(e.message == MCP_SERVICES_RULE for e in errors)
