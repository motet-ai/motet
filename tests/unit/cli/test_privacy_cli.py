"""
Motet - Privacy CLI tests: deleting a person's data, and audit retention

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    ``motet privacy delete-person`` asks for everything by default, their
    audit ids included, and ``--keep-*`` leaves a part out; it says the
    stand-in their audit rows get, or that the redaction did not start.
    ``motet tenants audit-retention`` sends the days and says what applies.
    ``motet tenants projects delete`` says the project is gone, or names
    the steps left and exits 1.

Dependencies:
    - click.testing.CliRunner; motet_sdk.cli.privacy, motet_sdk.cli.tenants

Usage:
    pytest tests/unit/cli/test_privacy_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.privacy import privacy_group
from motet_sdk.cli.tenants import tenants_group

API = "http://localhost:8000"


class _Resp:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> Dict[str, Any]:
        return self._payload


def _patch(monkeypatch: pytest.MonkeyPatch, module: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def _request(*args: Any, **kwargs: Any) -> _Resp:
        calls.append({"args": args, **kwargs})
        return _Resp(payload)

    monkeypatch.setattr(f"motet_sdk.cli.{module}.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr(f"motet_sdk.cli.{module}.api_request", _request)
    return calls


DELETED = {"person_id": "ada", "files_deleted": 1, "conversations_deleted": 2, "facts_deleted": 3,
           "accounts_removed": 4, "accounts_failed": 0, "audit_redacted": True, "redacted_id": "redacted-0123"}


def test_delete_person_asks_for_everything_and_names_the_stand_in(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch, "privacy", DELETED)
    result = CliRunner().invoke(privacy_group, ["delete-person", "ada", "--reason", "Account closed", "--yes",
                                                "--api-url", API])
    assert result.exit_code == 0, result.output
    assert calls[0]["json"] == {"reason": "Account closed", "files": True, "conversations": True, "facts": True,
                                "accounts": True, "audit": True}
    assert "1 files, 2 conversations, 3 facts, 4 connected accounts" in result.output
    assert "replaced with redacted-0123" in result.output


def test_keep_audit_ids_leaves_them_and_a_redaction_that_did_not_start_is_said(
        monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch, "privacy", {**DELETED, "audit_redacted": False, "redacted_id": ""})
    kept = CliRunner().invoke(privacy_group, ["delete-person", "ada", "--reason", "Account closed", "--yes",
                                              "--keep-audit-ids", "--keep-files", "--api-url", API])
    assert kept.exit_code == 0, kept.output
    assert calls[0]["json"]["audit"] is False and calls[0]["json"]["files"] is False
    assert "could not be replaced" not in kept.output
    failed = CliRunner().invoke(privacy_group, ["delete-person", "ada", "--reason", "Account closed", "--yes",
                                                "--api-url", API])
    assert "could not be replaced; run the command again" in failed.output


def test_keep_accounts_leaves_them_and_one_that_could_not_be_removed_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch, "privacy", {**DELETED, "accounts_removed": 1, "accounts_failed": 2})
    kept = CliRunner().invoke(privacy_group, ["delete-person", "ada", "--reason", "Account closed", "--yes",
                                              "--keep-accounts", "--api-url", API])
    assert kept.exit_code == 0, kept.output
    assert calls[0]["json"]["accounts"] is False and calls[0]["json"]["facts"] is True
    assert "2 connected accounts could not be removed; run the command again" in kept.output


def test_audit_retention_sends_the_days_and_says_what_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch, "tenants", {"audit_retention_days": 180})
    result = CliRunner().invoke(tenants_group, ["audit-retention", "acme", "180", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert calls[0]["args"][:2] == ("PUT", f"{API}/api/v1/tenants/acme/audit-retention")
    assert calls[0]["json"] == {"days": 180}
    assert "kept 180 days" in result.output
    calls = _patch(monkeypatch, "tenants", {"audit_retention_days": 0})
    assert "the platform default" in CliRunner().invoke(tenants_group, ["audit-retention", "acme", "0",
                                                                        "--api-url", API]).output


def test_project_delete_says_it_is_gone_or_names_the_steps_left(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch, "tenants", {"deleted": True, "errors": []})
    done = CliRunner().invoke(tenants_group, ["projects", "delete", "acme", "research", "--yes", "--api-url", API])
    assert done.exit_code == 0 and "everything it held" in done.output
    assert calls[0]["args"][:2] == ("DELETE", f"{API}/api/v1/tenants/acme/projects/research")
    _patch(monkeypatch, "tenants", {"deleted": False, "errors": ["files: 2 could not be deleted"]})
    left = CliRunner().invoke(tenants_group, ["projects", "delete", "acme", "research", "--yes", "--api-url", API])
    assert left.exit_code == 1 and "files: 2 could not be deleted" in left.output
