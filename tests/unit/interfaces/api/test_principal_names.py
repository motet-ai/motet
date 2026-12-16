"""
Motet - Principal Names in Audit and Cost Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The principal directory and what Manage's Audit and Cost pages read
    from it. Authentication records a principal's name and email at most
    every few minutes (at once when they change); the audit and cost APIs
    return the names of the ids on a page (and of the person an admin's
    memory View, export or forget touched), scoped to the tenants read;
    ``/api/v1/audit/principals`` finds people by name or email (a user only
    themselves). Also: which audit rows can have seat log lines, the
    budget status (worse of daily and monthly, ``no_limit`` with neither),
    and the tenant purge deleting the directory rows.

Dependencies:
    - motet.core.security.principal_directory: the directory and its write throttle
    - motet.interfaces.api.v1.audit / cost: the routers on a bare FastAPI app
    - motet.core.observability.seat_logs: ``command_may_have_lines``

Usage:
    pytest tests/unit/interfaces/api/test_principal_names.py -q

Notes:
    - The directory is a recording fake; the SQL is checked against a
      recording cursor, not a database.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motet.core.audit import reader
from motet.core.security import principal_directory as directory
from motet.core.security.principal_directory import PrincipalDirectory, PrincipalEntry, PrincipalNote
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal, get_current_principal

T0 = datetime(2026, 10, 8, 13, 0, tzinfo=timezone.utc)

USER = Principal(id="u-1", roles=["user"], tenant_id="acme", project_id="default",
                 claims={"name": "Acme User", "email": "user@acme.localhost"})
TENANT_ADMIN = Principal(id="u-admin", roles=["user", "tenant-admin"], tenant_id="acme", project_id="default")
PLATFORM_ADMIN = Principal(id="root", roles=["motet-admin"], tenant_id="operator", project_id="default")


class _FakeDirectory(PrincipalDirectory):
    def __init__(self, entries: Iterable[PrincipalEntry] = ()) -> None:
        self.entries = list(entries)
        self.notes: List[tuple] = []
        self.lookups: List[tuple] = []
        self.searches: List[tuple] = []

    def note(self, note: PrincipalNote) -> None:
        self.notes.append(note)

    def lookup(self, tenant_ids: Optional[Sequence[str]], principal_ids: Iterable[str]) -> Dict[str, PrincipalEntry]:
        ids = set(principal_ids)
        self.lookups.append((None if tenant_ids is None else list(tenant_ids), sorted(ids)))
        return {e.principal_id: e for e in self.entries
                if e.principal_id in ids and (tenant_ids is None or e.tenant_id in tenant_ids)}

    def search(self, tenant_ids: Optional[Sequence[str]], query: str, *, limit: int = 20) -> List[PrincipalEntry]:
        self.searches.append((None if tenant_ids is None else list(tenant_ids), query, limit))
        text = query.lower()
        return [e for e in self.entries if (tenant_ids is None or e.tenant_id in tenant_ids)
                and (not text or text in e.display_name.lower() or text in e.email.lower())][:limit]

    def people(self, tenant_id: str, *, limit: int = directory.MAX_PEOPLE) -> List[PrincipalEntry]:
        return [e for e in self.entries if e.tenant_id == tenant_id and e.kind == directory.PERSON][:limit]


ENTRIES = [
    PrincipalEntry("acme", "u-1", "Acme User", "user@acme.localhost", T0),
    PrincipalEntry("acme", "u-admin", "Acme Admin", "admin@acme.localhost", T0),
    PrincipalEntry("globex", "g-1", "Globex User", "user@globex.localhost", T0),
]


@pytest.fixture
def fake_directory(monkeypatch: pytest.MonkeyPatch) -> Iterator[_FakeDirectory]:
    fake = _FakeDirectory(ENTRIES)
    monkeypatch.setenv(directory.CATALOG_DATABASE_URL_ENV, "postgresql://catalog")
    directory.set_principal_directory(fake)
    directory.reset_recent()
    yield fake
    directory.set_principal_directory(None)
    directory.reset_recent()


# --- the directory ---


def test_a_label_comes_from_the_principal_or_its_claims() -> None:
    assert directory.principal_label(USER) == ("Acme User", "user@acme.localhost")
    split = Principal(id="x", tenant_id="acme", claims={"given_name": "Ada", "family_name": "Lovelace"})
    assert directory.principal_label(split) == ("Ada Lovelace", "")
    handle = Principal(id="x", tenant_id="acme", email="h@acme.localhost", claims={"preferred_username": "ada"})
    assert directory.principal_label(handle) == ("ada", "h@acme.localhost")


def test_a_principal_is_written_once_per_interval_and_at_once_when_its_name_changes() -> None:
    directory.reset_recent()
    assert directory.due_note(USER, now=0.0) == PrincipalNote("acme", "u-1", "Acme User", "user@acme.localhost", ("user",), "person")
    assert directory.due_note(USER, now=60.0) is None
    renamed = USER.model_copy(update={"claims": {"name": "Acme Person", "email": "user@acme.localhost"}})
    assert directory.due_note(renamed, now=61.0) is not None
    assert directory.due_note(renamed, now=61.0 + directory.NOTE_INTERVAL_SECONDS) is not None
    assert directory.due_note(Principal(id="no-tenant"), now=0.0) is None
    directory.reset_recent()


def test_a_principal_is_written_at_once_when_its_roles_change_and_says_what_kind_it_is() -> None:
    directory.reset_recent()
    assert directory.due_note(USER, now=0.0) is not None
    promoted = USER.model_copy(update={"roles": ["tenant-admin", "user", "user"]})
    note = directory.due_note(promoted, now=1.0)
    assert note is not None and note.roles == ("tenant-admin", "user")
    account = Principal(id="service-account:ci", tenant_id="acme", claims={"type": "service_account"})
    assert directory.due_note(account, now=2.0).kind == "service_account"


def test_a_person_an_identity_provider_signed_in_is_noted_with_their_provider() -> None:
    directory.reset_recent()
    person = Principal(id="idp:portal:user-17", roles=["limited"], tenant_id="acme", display_name="Ada Lovelace",
                       claims={"provider": "portal", "name": "Ada Lovelace"})
    note = directory.due_note(person, now=0.0)
    assert (note.principal_id, note.display_name, note.roles, note.kind, note.provider) == (
        "idp:portal:user-17", "Ada Lovelace", ("limited",), "person", "portal")
    # Anyone else has none, whatever their id looks like.
    assert directory.due_note(USER, now=0.0).provider == ""
    lookalike = Principal(id="idp:portal:user-99", roles=[], tenant_id="acme")
    assert directory.due_note(lookalike, now=0.0).provider == ""
    directory.reset_recent()


def test_people_lists_one_tenants_people_by_name() -> None:
    pool = _Pool([("acme", "u-1", "Acme User", "", T0, ["tenant-admin"], "person", T0, "")])
    found = directory.PostgresPrincipalDirectory(pool).people("acme", limit=5000)
    statement, params = pool.statements[0]
    # Members only: the people an identity provider signed in are not listed.
    assert "tenant_id = %s AND kind = %s AND provider = ''" in statement
    assert "ORDER BY lower(COALESCE(NULLIF(display_name, '')" in statement
    assert params == ["acme", "person", directory.MAX_PEOPLE]
    assert found[0].roles == ("tenant-admin",) and found[0].first_seen_at == T0


def test_a_failed_write_is_retried_on_the_next_request() -> None:
    directory.reset_recent()

    class _Broken(_FakeDirectory):
        def note(self, *args: Any) -> None:
            raise RuntimeError("catalog down")

    note = directory.due_note(USER, now=0.0)
    assert note is not None and directory.write_note(note, _Broken()) is False
    assert directory.due_note(USER, now=1.0) is not None
    directory.reset_recent()


def test_nothing_is_written_without_the_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeDirectory()
    monkeypatch.delenv(directory.CATALOG_DATABASE_URL_ENV, raising=False)
    directory.set_principal_directory(fake)
    directory.reset_recent()
    try:
        directory.note_seen(USER)
        assert fake.notes == []
        monkeypatch.setenv(directory.CATALOG_DATABASE_URL_ENV, "postgresql://catalog")
        directory.note_seen(USER)  # no running loop: written inline
        assert fake.notes == [PrincipalNote("acme", "u-1", "Acme User", "user@acme.localhost", ("user",), "person")]
    finally:
        directory.set_principal_directory(None)
        directory.reset_recent()


class _Pool:
    def __init__(self, rows: List[tuple]) -> None:
        self.rows = rows
        self.statements: List[tuple] = []

    def run(self, op: str, fn: Any) -> Any:
        pool = self

        class _Cur:
            def execute(self, statement: str, params: Any = None) -> None:
                pool.statements.append((statement, params))

            def fetchall(self) -> List[tuple]:
                return pool.rows

        return fn(_Cur())


def test_lookup_is_scoped_to_the_tenants_read_and_the_latest_entry_wins() -> None:
    later = datetime(2026, 10, 8, 14, 0, tzinfo=timezone.utc)
    pool = _Pool([("acme", "u-1", "Old Name", "", T0, [], "person", T0, ""),
                  ("acme", "u-1", "New Name", "n@acme.localhost", later, [], "person", T0, "")])
    found = directory.PostgresPrincipalDirectory(pool).lookup(["acme"], ["u-1", "", "u-1"])
    statement, params = pool.statements[0]
    assert "tenant_id = ANY(%s)" in statement and params == [["u-1"], ["acme"]]
    assert found["u-1"].display_name == "New Name"
    pool = _Pool([])
    directory.PostgresPrincipalDirectory(pool).lookup(None, ["u-1"])
    assert "tenant_id = ANY" not in pool.statements[0][0] and pool.statements[0][1] == [["u-1"]]
    assert directory.PostgresPrincipalDirectory(_Pool([])).lookup([], ["u-1"]) == {}


def test_search_matches_name_email_or_id_with_wildcards_escaped() -> None:
    pool = _Pool([])
    directory.PostgresPrincipalDirectory(pool).search(["acme"], "50%_off", limit=500)
    statement, params = pool.statements[0]
    assert "lower(display_name) LIKE %s" in statement and "lower(email) LIKE %s" in statement
    assert params == [["acme"], "50%_off", "%50\\%\\_off%", "%50\\%\\_off%", directory.MAX_SEARCH_RESULTS]


def test_an_empty_name_or_email_never_erases_a_known_one() -> None:
    pool = _Pool([])
    directory.PostgresPrincipalDirectory(pool).note(PrincipalNote("acme", "u-1", "", ""))
    statement, params = pool.statements[0]
    assert "WHEN EXCLUDED.display_name <> ''" in statement and "WHEN EXCLUDED.email <> ''" in statement
    assert params == ("acme", "u-1", "", "", [], "person", "")
    assert "roles = EXCLUDED.roles, kind = EXCLUDED.kind, provider = EXCLUDED.provider" in statement


def test_authentication_records_the_principal(fake_directory: _FakeDirectory, memory_records) -> None:
    from motet.interfaces.api.shared import auth

    memory_records["tenant"].seed("acme")
    app = FastAPI()

    @app.get("/whoami")
    async def whoami(principal: Principal = Depends(get_current_principal)) -> Dict[str, str]:
        return {"id": principal.id}

    with patch.object(auth, "extract_principal", return_value=USER):
        assert TestClient(app).get("/whoami").json() == {"id": "u-1"}
    assert fake_directory.notes == [PrincipalNote("acme", "u-1", "Acme User", "user@acme.localhost", ("user",), "person")]


def test_a_tenant_delete_removes_the_directory_rows() -> None:
    from motet.core.tenancy.tenant_purge import CATALOG_TABLES

    assert ("catalog.principals", "tenant_id") in CATALOG_TABLES


# --- audit ---


def _row(command_id: str, principal_id: str, command_type: str, status: str = "completed") -> Dict[str, Any]:
    row = {c: None for c in reader.COLUMNS}
    row.update(created_at=T0, command_id=command_id, command_type=command_type, status=status, tenant_id="acme",
               principal_id=principal_id, recorded_by=["execute"])
    return row


def _audit_client(principal: Principal) -> TestClient:
    import motet.interfaces.api.v1.audit as audit_module

    app = FastAPI()
    app.include_router(audit_module.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def _list_audit(principal: Principal, rows: List[Dict[str, Any]], params: Optional[Dict[str, str]] = None) -> Any:
    with patch("motet.core.audit.reader.list_events", return_value=(rows, None)), \
            patch("motet.core.audit.reader.read_database_url", return_value="postgresql://x"), \
            patch("motet.core.audit.reader.record_admin_read"):
        return _audit_client(principal).get("/api/v1/audit", params=params or {})


def test_audit_rows_name_their_principals_from_the_tenant(fake_directory: _FakeDirectory) -> None:
    rows = [_row("c1", "u-1", "core.model_inference"), _row("c2", "g-1", "core.agent_turn"),
            _row("c3", "unknown", "core.agent_turn")]
    body = _list_audit(TENANT_ADMIN, rows).json()
    assert body["principals"]["u-1"]["display_name"] == "Acme User"
    assert body["principals"]["u-1"]["email"] == "user@acme.localhost"
    assert set(body["principals"]) == {"u-1"}  # globex's directory is not read for acme
    assert fake_directory.lookups == [(["acme"], ["g-1", "u-1", "unknown"])]


def test_an_access_row_names_the_person_whose_data_it_read(fake_directory: _FakeDirectory) -> None:
    view = _row("c1", "u-admin", "api.memory_view")
    view.update({"subject_id": "u-1", "access_basis": "reason", "item_ref": "memory:u-1"})
    other = _row("c2", "u-admin", "core.agent_turn")
    other["task_id"] = "principal:g-1"  # a task id names no one
    body = _list_audit(TENANT_ADMIN, [view, other]).json()
    assert body["principals"]["u-1"]["display_name"] == "Acme User"
    assert body["principals"]["u-admin"]["display_name"] == "Acme Admin"
    assert fake_directory.lookups == [(["acme"], ["u-1", "u-admin"])]


def test_a_platform_admin_reading_every_tenant_resolves_from_every_tenant(fake_directory: _FakeDirectory) -> None:
    body = _list_audit(PLATFORM_ADMIN, [_row("c1", "g-1", "core.agent_turn")]).json()
    assert body["principals"]["g-1"]["display_name"] == "Globex User"
    assert fake_directory.lookups[0][0] is None


def test_an_unreadable_directory_leaves_ids_unresolved_not_the_page_failed(fake_directory: _FakeDirectory) -> None:
    def _down(*args: Any) -> Dict[str, PrincipalEntry]:
        raise RuntimeError("catalog down")

    fake_directory.lookup = _down  # type: ignore[method-assign]
    response = _list_audit(TENANT_ADMIN, [_row("c1", "u-1", "core.agent_turn")])
    assert response.status_code == 200 and response.json()["principals"] == {}


def test_logs_are_offered_only_where_lines_can_exist(fake_directory: _FakeDirectory) -> None:
    rows = [_row("model", "u-1", "core.model_inference"), _row("failed", "u-1", "core.model_inference", "failed"),
            _row("tool", "u-1", "core.tool_execution"), _row("bundle", "u-1", "notes.add"),
            _row("platform", "root", "api.platform_action")]
    body = _list_audit(TENANT_ADMIN, rows).json()
    assert {e["command_id"]: e["may_have_log_lines"] for e in body["events"]} == {
        "model": False, "failed": True, "tool": True, "bundle": True, "platform": False}


def test_command_may_have_lines() -> None:
    from motet.core.observability.seat_logs import command_may_have_lines

    assert command_may_have_lines("expert_panel.convene", "completed") is True
    assert command_may_have_lines("core.prepare_context", "completed") is False
    assert command_may_have_lines("credential_read:openai", "completed") is False
    assert command_may_have_lines(None, "failed") is True
    assert command_may_have_lines(None, "completed") is False


def test_a_tenant_admin_finds_people_in_their_tenant_by_name_or_email(fake_directory: _FakeDirectory) -> None:
    body = _audit_client(TENANT_ADMIN).get("/api/v1/audit/principals", params={"q": "ADMIN@acme"}).json()
    assert [p["principal_id"] for p in body["principals"]] == ["u-admin"] and body["tenant_id"] == "acme"
    body = _audit_client(TENANT_ADMIN).get("/api/v1/audit/principals").json()
    assert {p["principal_id"] for p in body["principals"]} == {"u-1", "u-admin"}
    assert fake_directory.searches[0] == (["acme"], "ADMIN@acme", 20)
    assert _audit_client(TENANT_ADMIN).get("/api/v1/audit/principals", params={"tenant_id": "globex"}).status_code == 403


def test_a_platform_admin_searches_every_tenant(fake_directory: _FakeDirectory) -> None:
    body = _audit_client(PLATFORM_ADMIN).get("/api/v1/audit/principals", params={"q": "globex"}).json()
    assert [p["principal_id"] for p in body["principals"]] == ["g-1"] and fake_directory.searches[0][0] is None


def test_a_user_finds_only_themselves(fake_directory: _FakeDirectory) -> None:
    body = _audit_client(USER).get("/api/v1/audit/principals", params={"q": "acme"}).json()
    assert [(p["principal_id"], p["email"]) for p in body["principals"]] == [("u-1", "user@acme.localhost")]
    assert _audit_client(USER).get("/api/v1/audit/principals", params={"q": "admin"}).json()["count"] == 0
    assert fake_directory.searches == []


# --- cost ---


def test_budget_status_is_the_worse_of_daily_and_monthly() -> None:
    from motet.interfaces.api.v1.cost import budget_status

    assert budget_status({}, 5.0, 50.0) == "no_limit"
    assert budget_status({"daily_limit_usd": None, "monthly_limit_usd": None}, 5.0, 50.0) == "no_limit"
    assert budget_status({"daily_limit_usd": 10.0}, 1.0, 999.0) == "ok"
    assert budget_status({"daily_limit_usd": 10.0, "monthly_limit_usd": 100.0}, 1.0, 96.0) == "critical"
    assert budget_status({"monthly_limit_usd": 100.0, "alert_threshold_pct": 50}, 0.0, 60.0) == "warning"
    assert budget_status({"daily_limit_usd": 10.0, "monthly_limit_usd": 100.0}, 10.0, 1.0) == "exceeded"


class _CostService:
    def get_daily_summary_by_principal(self, tenant_id: str, date_key: Optional[str] = None) -> Dict[str, Any]:
        return {"tenant_id": tenant_id, "date": "2026-10-08", "by_principal": {"u-1": 0.25, "anonymous": 0.01}}

    def get_cost_events(self, tenant_id: str, count: int = 100, before: Optional[datetime] = None) -> List[Dict[str, Any]]:
        return [{"event_id": "1-0", "timestamp": "2026-10-08T01:43:00+00:00", "model": "m", "provider": "p",
                 "principal_id": "u-admin", "key_source": "platform"}]

    def get_usage_summary(self, tenant_id: str, date_key: Optional[str] = None) -> Dict[str, Any]:
        return {"date": "2026-10-08", "daily": {"cost_usd": 0.3}, "monthly": {"cost_usd": 0.5}}


class _Limits:
    def get_limits(self, tenant_id: str) -> Dict[str, Any]:
        return {"daily_limit_usd": None, "monthly_limit_usd": None, "alert_threshold_pct": 80.0}


@contextmanager
def _cost_client(principal: Principal) -> Iterator[TestClient]:
    from motet.interfaces.api.v1.cost import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    with patch("motet.core.cost.get_cost_tracking_service", return_value=_CostService()), \
            patch("motet.core.cost.get_budget_enforcer", return_value=_Limits()):
        yield TestClient(app)


def test_cost_by_principal_and_events_name_their_principals(fake_directory: _FakeDirectory) -> None:
    with _cost_client(TENANT_ADMIN) as client:
        by_principal = client.get("/api/v1/cost/summary/by_principal").json()
        events = client.get("/api/v1/cost/events").json()
        usage = client.get("/api/v1/cost/usage").json()
    assert by_principal["principals"]["u-1"]["display_name"] == "Acme User"
    assert "anonymous" not in by_principal["principals"]
    assert events["principals"]["u-admin"]["email"] == "admin@acme.localhost"
    assert all(tenants == ["acme"] for tenants, _ in fake_directory.lookups)
    assert usage["budget_status"] == "no_limit"
