"""
Motet - Credential Read Audit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    A credential read by a bundle's code leaves one audit row: its type
    names the credential, its parent is the reading command, it never holds
    the value, and an absent credential reads as ``Absent``. Runtime code's
    reads leave nothing.

Dependencies:
    - motet.core.commands.context.helpers.MotetVaultHelper: the read path
    - motet.core.audit.events / store: the event and the row it becomes

Usage:
    pytest tests/unit/audit/test_credential_read_audit.py -q

Notes:
    - The audit stream write is captured; no Valkey.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.audit import events
from motet.core.audit.store import row_from_event
from motet.core.commands.context.helpers import MotetVaultHelper


class _Client:
    def get_credential(self, key: str, ctx: Any, **kw: Any) -> Any:
        return {"token": "s3cret"} if key == "github" else None

    def get_api_key(self, name: str, ctx: Any, **kw: Any) -> Any:
        return "sk-live-123"

    def get_bearer_token(self, name: str, ctx: Any, **kw: Any) -> Any:
        return None


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    monkeypatch.setattr(events, "audit_enabled", lambda: True)
    monkeypatch.setattr(events, "_emit_sync", lambda fields: out.append(dict(fields)))
    return out


def _helper(bundle_id: str, monkeypatch: pytest.MonkeyPatch) -> MotetVaultHelper:
    motet = SimpleNamespace(bundle_id=bundle_id, tenant_id="acme", principal_id="acme-user", project_id="default",
                            task_id="task-1", conversation_id="conv-1", command_id="cmd-parent")
    helper = MotetVaultHelper(motet, _Client())
    # The helper has __slots__: patch the class. The permission check is tested apart.
    monkeypatch.setattr(MotetVaultHelper, "_require", lambda self, name: None)
    monkeypatch.setattr(MotetVaultHelper, "_bound_context", lambda self: None)
    return helper


def test_a_bundles_reads_are_rows_without_values(emitted: List[Dict[str, str]], monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _helper("hosted-demo", monkeypatch)
    assert helper.get_shared_credential("github") == {"token": "s3cret"}
    assert helper.get_credential("missing") is None
    assert helper.get_api_key("weather") == "sk-live-123"
    assert helper.get_bearer_token("slack") is None
    assert [e["command_type"] for e in emitted] == [
        "credential_read:github", "credential_read:bundle:hosted-demo:missing", "credential_read:weather",
        "credential_read:slack",
    ]
    assert [e["error_class"] for e in emitted] == ["", "Absent", "", "Absent"]
    first = emitted[0]
    assert first["parent_command_id"] == "cmd-parent" and first["tenant_id"] == "acme"
    assert first["side"] == "bundle:hosted-demo"
    assert not any("s3cret" in v or "sk-live" in v for e in emitted for v in e.values())
    row = row_from_event(first)
    assert row is not None and row["status"] == "completed" and row["parent_command_id"] == "cmd-parent"
    assert row["command_type"] == "credential_read:github"


@pytest.mark.parametrize("bundle_id", ["", "core"])
def test_runtime_code_reads_leave_no_row(emitted: List[Dict[str, str]], monkeypatch: pytest.MonkeyPatch,
                                          bundle_id: str) -> None:
    _helper(bundle_id, monkeypatch).get_credential("github")
    assert emitted == []
