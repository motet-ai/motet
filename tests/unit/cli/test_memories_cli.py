"""
Motet - Memories CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Unit tests for ``motet memories``: the person's fact commands
    (list with its client-side filters, remember, edit, confirm, forget)
    and the tenant admin commands (summary, person, view, export,
    forget-person, project list/remember/forget, policy show) over the
    memories API's fact routes.

Dependencies:
    - pytest: Test framework
    - click.testing: CliRunner
    - motet_sdk.cli.memories: memories_group

Usage:
    pytest tests/unit/cli/test_memories_cli.py
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.memories import memories_group

API = "http://localhost:8000"
BASE = f"{API}/api/v1/memories"


class _Resp:
    """Simple response stub with JSON payload."""

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def _capture_api(monkeypatch: pytest.MonkeyPatch, payload: Any) -> List[Dict[str, Any]]:
    """Patch memories CLI HTTP helpers and capture requests."""

    calls: List[Dict[str, Any]] = []

    def fake_api_request(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append({"method": method, "url": url, **kwargs})
        return _Resp(payload)

    monkeypatch.setattr("motet_sdk.cli.memories.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.memories.api_request", fake_api_request)
    return calls


def _fact(fact_id: str, text: str, **fields: Any) -> Dict[str, Any]:
    return {"id": fact_id, "text": text, "kind": "knowledge", "source": "user_stated", "status": "current",
            "owner": "you", "pinned": False, "created_at": "2026-10-12T09:00:00Z", "conflicts_with": [], **fields}


FACTS = {
    "facts": [
        _fact("f-1", "I live in Lisbon", kind="profile", subject="home city"),
        _fact("f-2", "I prefer short answers", kind="preference", source="inferred", status="held",
              conflicts_with=["f-9"]),
        _fact("f-3", "Acme ships on Fridays", source="admin", owner="organization"),
    ],
    "count": 3,
    "tenant_id": "acme",
    "project_id": "default",
    "principal_id": "u1",
}


def _invoke(args: List[str], **kwargs: Any) -> Any:
    return CliRunner().invoke(memories_group, [*args, "--api-url", API], **kwargs)


# ---------------------------------------------------------------------------
# The person's facts
# ---------------------------------------------------------------------------


def test_list_gets_facts_and_prints_them(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, FACTS)

    result = _invoke(["list"])

    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == f"{BASE}/facts"
    assert calls[0]["params"] == {"include_superseded": "false", "include_project": "true"}
    assert "[home city] I live in Lisbon" in result.output
    assert "(contradicts f-9)" in result.output
    assert "Acme ships on Fridays" in result.output
    assert "3 fact(s) in acme/default" in result.output


def test_list_filters_client_side(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture_api(monkeypatch, FACTS)

    result = _invoke(["list", "--contains", "LISBON", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [f["id"] for f in payload["facts"]] == ["f-1"]
    assert payload["count"] == 1

    result = _invoke(["list", "--kind", "preference", "--status", "held", "--json"])
    assert [f["id"] for f in json.loads(result.output)["facts"]] == ["f-2"]

    result = _invoke(["list", "--source", "admin", "--json"])
    assert [f["id"] for f in json.loads(result.output)["facts"]] == ["f-3"]


def test_list_superseded_status_and_no_project(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {**FACTS, "facts": []})

    result = _invoke(["list", "--status", "superseded", "--no-project"])

    assert result.exit_code == 0, result.output
    assert calls[0]["params"] == {"include_superseded": "true", "include_project": "false"}
    assert "No facts." in result.output


def test_remember_posts_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"fact": _fact("f-4", "I'm vegetarian"), "superseded": [
        {"id": "f-0", "content": "I eat meat"}], "duplicate_of": None})

    result = _invoke(["remember", "--text", "I'm vegetarian", "--kind", "preference", "--subject", "diet",
                      "--entity", "tofu", "--entity", "seitan", "--pin"])

    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == f"{BASE}/facts"
    assert calls[0]["json"] == {"text": "I'm vegetarian", "kind": "preference", "subject": "diet",
                                "entities": ["tofu", "seitan"], "pinned": True}
    assert "Remembered f-4: I'm vegetarian" in result.output
    assert "replaced f-0: I eat meat" in result.output


def test_remember_defaults_and_duplicate(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"fact": _fact("f-1", "I live in Lisbon"), "superseded": [],
                                       "duplicate_of": "f-1"})

    result = _invoke(["remember", "--text", "I live in Lisbon"])

    assert result.exit_code == 0, result.output
    assert calls[0]["json"] == {"text": "I live in Lisbon", "kind": "knowledge"}
    assert "Already remembered as f-1" in result.output


def test_edit_patches_only_given_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"fact": _fact("f-1", "I live in Porto"), "superseded": []})

    result = _invoke(["edit", "f-1", "--text", "I live in Porto", "--no-pin"])

    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "PATCH"
    assert calls[0]["url"] == f"{BASE}/facts/f-1"
    assert calls[0]["json"] == {"text": "I live in Porto", "pinned": False}
    assert "Updated f-1" in result.output


def test_edit_requires_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {})

    result = _invoke(["edit", "f-1"])

    assert result.exit_code == 2
    assert "Nothing to change" in result.output
    assert calls == []


def test_confirm_patches_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"fact": _fact("f-2", "I prefer short answers", source="user_confirmed")})

    result = _invoke(["confirm", "f-2"])

    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "PATCH"
    assert calls[0]["url"] == f"{BASE}/facts/f-2"
    assert calls[0]["json"] == {"confirm": True}
    assert "Confirmed f-2" in result.output


def test_forget_deletes_each_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"deleted": 2, "ids": ["x"], "vector_deleted": 2,
                                       "cascaded": [{"id": "old"}]})

    result = _invoke(["forget", "f-1", "f/2"])

    assert result.exit_code == 0, result.output
    assert [c["method"] for c in calls] == ["DELETE", "DELETE"]
    assert [c["url"] for c in calls] == [f"{BASE}/facts/f-1", f"{BASE}/facts/f%2F2"]
    assert "Forgot f-1: 2 deleted, 1 older fact(s) with it" in result.output


def test_forget_needs_an_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {})

    result = _invoke(["forget"])

    assert result.exit_code == 2
    assert calls == []


@pytest.mark.parametrize("old", ["store", "store-dir", "find", "tag", "clear", "vector-list", "inspect",
                                 "consolidate", "retrieve", "retrieval-eval", "eval"])
def test_old_commands_are_gone(old: str) -> None:
    assert old not in memories_group.commands


# ---------------------------------------------------------------------------
# Tenant admins
# ---------------------------------------------------------------------------


def test_admin_summary_passes_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {
        "tenant_id": "acme", "project_id": "p1",
        "people": [{"principal_id": "u1", "total": 3, "current": 2, "held": 0, "superseded": 1,
                    "last_at": "2026-10-11T08:00:00Z"}],
        "project": {"total": 1, "current": 1, "superseded": 0},
        "principals": {"u1": {"principal_id": "u1", "email": "u1@acme.localhost"}},
        "truncated": False,
    })

    result = _invoke(["admin", "summary", "--tenant-id", "acme", "--project-id", "p1"])

    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == f"{BASE}/facts/summary"
    assert calls[0]["params"] == {"tenant_id": "acme", "project_id": "p1"}
    assert "u1@acme.localhost" in result.output
    assert "total=3 current=2" in result.output
    assert "project facts: total=1" in result.output


def test_admin_person_has_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    meta = {k: v for k, v in _fact("f-1", "secret").items() if k != "text"}
    calls = _capture_api(monkeypatch, {"facts": [meta], "count": 1, "tenant_id": "acme", "project_id": "default",
                                       "principal_id": "u1"})

    result = _invoke(["admin", "person", "u1"])

    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == f"{BASE}/facts/people/u1"
    assert calls[0]["params"] == {}
    assert "f-1" in result.output
    assert "1 fact(s) of u1" in result.output


def test_admin_view_posts_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {**FACTS, "facts": FACTS["facts"][:1], "count": 1})

    result = _invoke(["admin", "view", "u1", "--reason", "Support ticket 4411", "--fact-id", "f-1",
                      "--current-only", "--tenant-id", "acme"])

    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == f"{BASE}/facts/people/u1/view"
    assert calls[0]["params"] == {"tenant_id": "acme"}
    assert calls[0]["json"] == {"reason": "Support ticket 4411", "include_superseded": False, "fact_ids": ["f-1"]}
    assert "I live in Lisbon" in result.output


def test_admin_view_requires_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {})

    result = _invoke(["admin", "view", "u1"])

    assert result.exit_code == 2
    assert calls == []


def test_admin_export_emits_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"principal_id": "u1", "facts": []})

    result = _invoke(["admin", "export", "u1", "--reason", "The person asked"])

    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == f"{BASE}/facts/people/u1/export"
    assert calls[0]["json"] == {"reason": "The person asked"}
    assert json.loads(result.output)["principal_id"] == "u1"


def test_admin_forget_person_all(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"deleted": 4, "ids": [], "vector_deleted": 4, "cascaded": 1})

    result = _invoke(["admin", "forget-person", "u1", "--all", "--reason", "Account closed", "--yes"])

    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == f"{BASE}/facts/people/u1/forget"
    assert calls[0]["json"] == {"reason": "Account closed", "all": True}
    assert "Forgot 4 fact(s) of u1 (1 older ones with them)" in result.output


def test_admin_forget_person_fact_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"deleted": 1, "cascaded": 0})

    result = _invoke(["admin", "forget-person", "u1", "--fact-id", "f-1", "--reason", "Asked", "--yes"])

    assert result.exit_code == 0, result.output
    assert calls[0]["json"] == {"reason": "Asked", "fact_ids": ["f-1"]}


@pytest.mark.parametrize("extra", [[], ["--all", "--fact-id", "f-1"]])
def test_admin_forget_person_needs_one_target(monkeypatch: pytest.MonkeyPatch, extra: List[str]) -> None:
    calls = _capture_api(monkeypatch, {})

    result = _invoke(["admin", "forget-person", "u1", *extra, "--reason", "Asked", "--yes"])

    assert result.exit_code == 2
    assert "--fact-id" in result.output
    assert calls == []


def test_admin_forget_person_aborts_without_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {})

    result = _invoke(["admin", "forget-person", "u1", "--all", "--reason", "Asked"], input="n\n")

    assert result.exit_code != 0
    assert calls == []


def test_admin_project_list_remember_forget(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {**FACTS, "facts": FACTS["facts"][2:], "count": 1, "principal_id": None})
    result = _invoke(["admin", "project", "list", "--project-id", "p1"])
    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == f"{BASE}/facts/project"
    assert calls[0]["params"] == {"project_id": "p1", "include_superseded": "false"}
    assert "Acme ships on Fridays" in result.output

    calls = _capture_api(monkeypatch, {"fact": _fact("f-5", "Support hours are 9-5", owner="organization")})
    result = _invoke(["admin", "project", "remember", "--text", "Support hours are 9-5", "--subject", "hours"])
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == f"{BASE}/facts/project"
    assert calls[0]["json"] == {"text": "Support hours are 9-5", "kind": "knowledge", "subject": "hours"}
    assert "Remembered project fact f-5" in result.output

    calls = _capture_api(monkeypatch, {"deleted": 1, "cascaded": []})
    result = _invoke(["admin", "project", "forget", "f-5", "--tenant-id", "acme"])
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "DELETE"
    assert calls[0]["url"] == f"{BASE}/facts/project/f-5"
    assert calls[0]["params"] == {"tenant_id": "acme"}


def test_admin_policy_show(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"tenant_id": "acme", "policy": {}, "effective": {"memory": True}})

    result = _invoke(["admin", "policy", "show", "--agent-id", "core.default", "--project-id", "p1"])

    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == f"{BASE}/policy"
    assert calls[0]["params"] == {"project_id": "p1", "agent_id": "core.default"}
    assert json.loads(result.output)["effective"] == {"memory": True}
