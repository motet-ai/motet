"""
Motet - Lockbox Seat Route Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    What the vault API does with a person's lockbox token entry
    (``lockbox:entry:…``). ``POST /api/v1/vault/entry-check`` checks an
    entry only for a worker seat of the tenant, for a person, under the
    call's user grant, and answers how the check ended with no token and
    no account name. ``POST /api/v1/vault/resolve`` serves the row only to
    a worker seat, only on the person's behalf, under the same grant check
    as an OAuth token row. ``/store`` and ``/delete`` refuse it to every
    seat, and the JWT routes refuse it to everyone, its owner included.
    The JWT read also refuses a person's sign-in row (``oauth:tokens:…``).
    The seat's check runs with the floor between two checks of one entry.
    ``POST /api/v1/vault/entry-use`` gives a tools bundle's code a
    person's entry: only a bundle seat, as the bundle its lease serves,
    when the installed version may read the entry, under a grant that
    holds in every mode, and only when the lockbox answers connected.
    ``/entry-state`` answers a bundle seat for its own bundle.

Dependencies:
    - fastapi.testclient on a bare app with the vault router
    - motet.interfaces.api.v1.vault: the routes under test
    - motet.core.security.lockbox: the ids and the check's outcomes

Usage:
    pytest tests/unit/interfaces/api/test_lockbox_seat_routes.py -q

Notes:
    - The lockbox and the vault service are stand-ins; the lockbox itself
      is tested in tests/unit/core/security/test_lockbox.py.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.security import lockbox as lb
from motet.core.security.user_grant_token import USER_GRANT_HEADER
from motet.core.types import Principal
from motet.interfaces.api.v1 import vault as vault_api

pytestmark = pytest.mark.unit

TOKEN = "ghp_secretsecretsecret4f2a"
ADA_EVERYWHERE = "lockbox:entry:github:acme:_all:ada"


def _lease(role: str) -> Principal:
    return Principal(id=f"seat-{role}", roles=[], tenant_id="acme",
                     claims={"seat_role": role, "seat_id": f"{role}_1", "lease_hash": "h"})


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def check(header: Optional[str], **kw: Any) -> Optional[str]:
        seen.append({"header": header, **kw})
        return None if header == "grant-for-ada" else "the grant does not name this principal"

    monkeypatch.setattr("motet.core.security.user_grant_check.check_resolve_grant", check)
    return seen


class _Lockbox:
    def __init__(self, result: Any = None, error: Optional[Exception] = None) -> None:
        self.result = result or lb.CheckResult(outcome=lb.CHECK_OK, status=200, account="ada-lovelace",
                                               expires_at="2999-01-01T00:00:00", checked_at="2026-11-12T18:00:00")
        self.error = error
        self.checked: List[Any] = []
        self.floors: List[float] = []

    async def check(self, entry: str, tenant_id: str, project_id: Optional[str], principal_id: str, *,
                    min_interval_seconds: float = 0) -> Any:
        self.checked.append((entry, tenant_id, project_id, principal_id))
        self.floors.append(min_interval_seconds)
        if self.error is not None:
            raise self.error
        return self.result


def _check(principal: Principal, grant: str = "grant-for-ada", **body: Any) -> Any:
    payload = {"entry": "github", "principal_id": "ada", "project_id": "research", **body}
    return _client(principal).post("/api/v1/vault/entry-check", headers={USER_GRANT_HEADER: grant}, json=payload)


def test_only_a_worker_seat_has_an_entry_checked_for_a_person_under_their_grant(
        monkeypatch: pytest.MonkeyPatch, grants: List[Dict[str, Any]]) -> None:
    lockbox = _Lockbox()
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: lockbox)
    for role in ("manager", "bundle", "device_broker"):
        refused = _check(_lease(role))
        assert refused.status_code == 403 and refused.json()["detail"] == "Only a worker seat has a lockbox entry checked"
    assert grants == []  # refused by role before any grant is looked at
    assert _check(_lease("worker"), grant="someone-else").status_code == 403
    assert grants[-1]["credential_key"] == "lockbox:entry:github:acme:research:ada"
    assert (grants[-1]["principal_id"], grants[-1]["tenant_id"], grants[-1]["lease_hash"]) == ("ada", "acme", "h")
    for not_a_person in ("seat:worker_1", "service:acme", "service-account:ci", "system:scheduler"):
        assert _check(_lease("worker"), principal_id=not_a_person).status_code == 403
    assert _check(_lease("worker"), principal_id=" ").status_code == 400
    assert _check(_lease("worker"), project_id="_all").status_code == 400
    assert _check(Principal(id="seat-worker", roles=[], tenant_id="platform",
                            claims={"seat_role": "worker"})).status_code == 403
    assert lockbox.checked == []

    got = _check(_lease("worker"))
    assert got.status_code == 200, got.text
    assert got.json() == {"ok": True, "outcome": "ok", "expires_at": "2999-01-01T00:00:00",
                          "checked_at": "2026-11-12T18:00:00", "error_message": None}
    assert lockbox.checked == [("github", "acme", "research", "ada")]
    assert lockbox.floors == [lb.CHECK_FLOOR_SECONDS] and lb.CHECK_FLOOR_SECONDS >= 60  # a seat cannot hammer a provider
    assert "ada-lovelace" not in got.text  # no account name, and no field that could hold a token
    assert set(got.json()) == {"ok", "outcome", "expires_at", "checked_at", "error_message"}


@pytest.mark.parametrize("result, ok, outcome", [
    (lb.CheckResult(outcome=lb.CHECK_REFUSED, status=401, checked_at="2026-11-12T18:00:00"), False, "refused"),
    (lb.CheckResult(outcome=lb.CHECK_INCONCLUSIVE, status=503, detail="the service answered HTTP 503"), False,
     "inconclusive"),
    (lb.CheckResult(outcome=lb.CHECK_NONE), False, "not_checked"),
])
def test_the_answer_says_how_the_check_ended(monkeypatch: pytest.MonkeyPatch, grants: List[Dict[str, Any]],
                                             result: Any, ok: bool, outcome: str) -> None:
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: _Lockbox(result))
    got = _check(_lease("worker"))
    assert got.status_code == 200 and (got.json()["ok"], got.json()["outcome"]) == (ok, outcome)


def test_a_check_that_fails_answers_inconclusive_without_what_failed(monkeypatch: pytest.MonkeyPatch,
                                                                     grants: List[Dict[str, Any]]) -> None:
    failing = _Lockbox(error=RuntimeError(f"vault write failed for {TOKEN}"))
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: failing)
    got = _check(_lease("worker"))
    assert got.status_code == 200 and got.json()["outcome"] == "inconclusive" and got.json()["ok"] is False
    assert TOKEN not in got.text and "RuntimeError" in got.json()["error_message"]


def _state(principal: Principal, grant: str = "grant-for-ada", **body: Any) -> Any:
    payload = {"entry": "github", "consumer": "mcp:github", "principal_id": "ada", "project_id": "research", **body}
    return _client(principal).post("/api/v1/vault/entry-state", headers={USER_GRANT_HEADER: grant}, json=payload)


def test_a_seat_learns_an_entrys_state_and_nothing_secret(monkeypatch: pytest.MonkeyPatch,
                                                          grants: List[Dict[str, Any]]) -> None:
    asked: List[Any] = []

    class _States:
        async def state(self, entry: str, tenant_id: str, project_id: Optional[str], principal_id: str,
                        consumer: str, **_kw: Any) -> Any:
            asked.append((entry, tenant_id, project_id, principal_id, consumer))
            return lb.EntryState(state=lb.STATE_NEEDS_CONSENT, kind="token", scope="organization", segment="_all",
                                 revision="9f2c41d0a7b34e6c8d15f0a2b6c7e811")

    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: _States())
    assert _state(_lease("worker"), grant="someone-else").status_code == 403
    assert grants[-1]["credential_key"] == "lockbox:entry:github:acme:research:ada" and asked == []
    assert _state(_lease("worker"), principal_id=" ").status_code == 400
    assert _state(_lease("worker"), consumer="").status_code == 400
    assert _state(Principal(id="seat-worker", roles=[], tenant_id="platform",
                            claims={"seat_role": "worker"})).status_code == 403
    for role in ("worker", "bundle"):  # any seat that runs a turn
        got = _state(_lease(role))
        assert got.status_code == 200, got.text
        assert got.json() == {"state": "needs_consent", "kind": "token", "scope": "organization", "segment": "_all",
                              "reason": "", "revision": "9f2c41d0a7b34e6c8d15f0a2b6c7e811", "access": "",
                              "missing_scopes": []}
    assert asked == [("github", "acme", "research", "ada", "mcp:github")] * 2
    # No field could hold a value: the revision is a random id written with the entry, nothing of its secret.
    assert set(got.json()) == {"state", "kind", "scope", "segment", "reason", "revision", "access", "missing_scopes"}


def test_a_seat_learns_which_scopes_a_skills_bundle_lacks(monkeypatch: pytest.MonkeyPatch,
                                                          grants: List[Dict[str, Any]]) -> None:
    class _States:
        async def state(self, *_a: Any, **_kw: Any) -> Any:
            return lb.EntryState(state=lb.STATE_NEEDS_SCOPES, kind="sign_in", reason=lb.REASON_SCOPES_MISSING,
                                 missing_scopes=("https://www.googleapis.com/auth/drive",))

    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: _States())
    got = _state(_lease("worker"))
    assert got.status_code == 200, got.text
    assert (got.json()["state"], got.json()["reason"]) == ("needs_scopes", "scopes_missing")
    assert got.json()["missing_scopes"] == ["https://www.googleapis.com/auth/drive"]


def _use(principal: Principal, grant: Optional[str] = "grant-for-ada", **body: Any) -> Any:
    payload = {"entry": "github", "principal_id": "ada", "project_id": "research", "command_id": "cmd-1",
               "task_id": "task-1", "conversation_id": "conv-1", **body}
    headers = {USER_GRANT_HEADER: grant} if grant is not None else {}
    return _client(principal).post("/api/v1/vault/entry-use", headers=headers, json=payload)


class _Uses:
    """The lockbox, answering ``use`` with one state and recording who asked."""

    def __init__(self, state: str = lb.STATE_CONNECTED, error: Optional[Exception] = None) -> None:
        self.state, self.error = state, error
        self.asked: List[Dict[str, Any]] = []

    async def use(self, entry: str, tenant_id: str, project_id: Optional[str], principal_id: str, consumer: str,
                  **kw: Any) -> Any:
        self.asked.append({"entry": entry, "tenant_id": tenant_id, "project_id": project_id,
                           "principal_id": principal_id, "consumer": consumer, **kw})
        if self.error is not None:
            raise self.error
        if self.state != lb.STATE_CONNECTED:
            return lb.EntryUse(state=self.state, kind="token", reason="")
        return lb.EntryUse(state=lb.STATE_CONNECTED, value=TOKEN, kind="token", scope="organization",
                           account="ada-lovelace", expires_at="2999-01-01T00:00:00")


@pytest.fixture
def bundle_world(monkeypatch: pytest.MonkeyPatch, grants: List[Dict[str, Any]]) -> SimpleNamespace:
    """A bundle seat of acme that serves crm-tools, whose installed version may read github."""
    from motet.core.security.lockbox_bundles import AskingBundle

    world = SimpleNamespace(
        lockbox=_Uses(), grant_outcomes=[], judged=[],
        reading=AskingBundle("crm-tools", version="v7", publisher="acme", hosts=("api.github.com",), kind="tools"))

    def outcome(header: Optional[str], **kw: Any) -> str:
        world.grant_outcomes.append({"header": header, **kw})
        return {"grant-for-ada": "ok", "no-person": "not_expected", None: "missing"}.get(header, "bundle_mismatch")

    def reading(_client: Any, tenant_id: str, bundle_id: str, entry: str) -> Any:
        world.judged.append((tenant_id, bundle_id, entry))
        return world.reading

    monkeypatch.setattr(vault_api, "lease_bundle_id",
                        lambda principal: "crm-tools" if principal.claims.get("seat_role") == "bundle" else None)
    monkeypatch.setattr("motet.core.security.user_grant_check.resolve_grant_outcome", outcome)
    monkeypatch.setattr("motet.core.security.lockbox_bundles.asking_bundle", reading)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: object())
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: world.lockbox)
    monkeypatch.setattr("motet.core.security.lockbox.entry_services",
                        lambda tenant_id: {"github": {"title": "GitHub", "kinds": ["token"]}})
    return world


def test_a_bundle_seat_is_given_a_persons_entry_as_the_bundle_its_lease_serves(bundle_world: SimpleNamespace) -> None:
    # No other seat: a worker reads an entry for an MCP server on another path.
    for role in ("worker", "workspace", "mcp_server"):
        assert _use(_lease(role)).status_code == 403
    assert bundle_world.lockbox.asked == [] and bundle_world.judged == []

    got = _use(_lease("bundle"), consumer="mcp:github", bundle_id="other-tools")  # what the request names is not read
    assert got.status_code == 200, got.text
    assert got.json() == {
        "state": "connected", "value": TOKEN, "kind": "token", "account": "ada-lovelace",
        "expires_at": "2999-01-01T00:00:00", "reason": "", "missing_scopes": [], "title": "GitHub",
        "bundle_id": "crm-tools", "publisher": "acme", "hosts": ["api.github.com"]}
    # The consumer is the lease's bundle, the audit row gets its installed version and the command.
    assert bundle_world.judged == [("acme", "crm-tools", "github")]
    assert bundle_world.lockbox.asked == [{
        "entry": "github", "tenant_id": "acme", "project_id": "research", "principal_id": "ada",
        "consumer": "bundle:crm-tools", "parent_command_id": "cmd-1", "task_id": "task-1",
        "conversation_id": "conv-1", "consumer_version": "v7"}]
    # The grant was judged against the lease and the bundle.
    assert bundle_world.grant_outcomes[-1] == {
        "header": "grant-for-ada", "tenant_id": "acme", "principal_id": "ada", "lease_hash": "h",
        "bundle_id": "crm-tools"}


@pytest.mark.parametrize("state", [lb.STATE_NEEDS_CONSENT, lb.STATE_NEEDS_CONNECTION, lb.STATE_NEEDS_RECONNECT])
def test_a_state_that_is_not_connected_gives_no_value_and_what_a_card_names(bundle_world: SimpleNamespace,
                                                                             state: str) -> None:
    bundle_world.lockbox.state = state
    got = _use(_lease("bundle"))
    assert got.status_code == 200, got.text
    body = got.json()
    assert (body["state"], body["value"]) == (state, None) and TOKEN not in got.text
    assert (body["title"], body["kind"], body["bundle_id"], body["publisher"], body["hosts"]) == (
        "GitHub", "token", "crm-tools", "acme", ["api.github.com"])


def test_a_sign_in_that_lacks_a_scope_the_manifest_names_is_answered_needs_scopes_with_no_value(
        bundle_world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    drive = "https://www.googleapis.com/auth/drive"

    async def _lacking(*_a: Any, **_k: Any) -> Any:
        return lb.EntryUse(state=lb.STATE_NEEDS_SCOPES, kind="sign_in", reason=lb.REASON_SCOPES_MISSING,
                           missing_scopes=(drive,))

    monkeypatch.setattr(bundle_world.lockbox, "use", _lacking)
    got = _use(_lease("bundle"))
    assert got.status_code == 200, got.text
    body = got.json()
    assert (body["state"], body["value"], body["reason"], body["missing_scopes"]) == (
        "needs_scopes", None, "scopes_missing", [drive])
    assert (body["bundle_id"], body["publisher"], body["hosts"]) == ("crm-tools", "acme", ["api.github.com"])


def test_the_grant_must_hold_for_the_person_and_the_bundle_whatever_the_grant_mode(
        bundle_world: SimpleNamespace, grants: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    # The mode-dependent check lets everything through here (a tenant in log mode): this route still refuses.
    monkeypatch.setattr("motet.core.security.user_grant_check.check_resolve_grant", lambda *a, **k: None)
    for grant, why in (("someone-else", "bundle_mismatch"), (None, "missing")):
        refused = _use(_lease("bundle"), grant=grant)
        assert refused.status_code == 403 and f"user grant: {why}" in refused.json()["detail"]
    assert bundle_world.lockbox.asked == [] and bundle_world.judged == []

    # A principal no grant is minted for is no person: answered as such, and nothing is read for it.
    nobody = _use(_lease("bundle"), grant="no-person", principal_id="service:acme")
    assert nobody.status_code == 200
    assert nobody.json()["state"] == "not_a_person" and nobody.json()["value"] is None
    assert bundle_world.lockbox.asked == []

    def broken(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("the key set did not load")

    monkeypatch.setattr("motet.core.security.user_grant_check.resolve_grant_outcome", broken)
    failed = _use(_lease("bundle"))
    assert failed.status_code == 403 and "check_error:RuntimeError" in failed.json()["detail"]
    assert bundle_world.lockbox.asked == []


def test_a_bundle_whose_installed_version_may_not_read_the_entry_is_refused_before_the_lockbox(
        bundle_world: SimpleNamespace) -> None:
    from motet.core.security.lockbox_bundles import AskingBundle

    bundle_world.reading = AskingBundle(
        "crm-tools", version="v6", publisher="acme",
        refusal="the installed version of crm-tools does not name the entry github under permissions.entries "
                "in its manifest")
    refused = _use(_lease("bundle"))
    assert refused.status_code == 403 and "does not name the entry github" in refused.json()["detail"]
    assert bundle_world.lockbox.asked == []


def test_only_a_tools_bundle_is_ever_given_a_value(bundle_world: SimpleNamespace) -> None:
    from motet.core.security.lockbox_bundles import AskingBundle

    # A skills bundle may ask a person for the entry, and its scripts never hold the value: the workspace's proxy
    # adds it. A seat that asks as one is refused before the Lockbox is asked, whatever the person allowed.
    bundle_world.reading = AskingBundle("crm-tools", version="v7", publisher="acme", kind="skills", access="write",
                                         hosts=("api.github.com",))
    assert bundle_world.reading.ok
    refused = _use(_lease("bundle"))
    assert refused.status_code == 403 and "only a tools bundle's code is given an entry's value" in refused.json()["detail"]
    assert TOKEN not in refused.text and bundle_world.lockbox.asked == []
    # So is a judgement that names no kind.
    bundle_world.reading = AskingBundle("crm-tools", version="v7", publisher="acme", hosts=("api.github.com",))
    assert _use(_lease("bundle")).status_code == 403 and bundle_world.lockbox.asked == []


@pytest.mark.parametrize("error", [lb.LockboxError("The use of github could not be recorded, so it was not used"),
                                   vault_api.VaultUnavailable("lockbox:entry:github:acme:_all:ada", "acme", "down")])
def test_a_use_that_cannot_be_read_or_recorded_gives_nothing(bundle_world: SimpleNamespace, error: Exception) -> None:
    bundle_world.lockbox.error = error
    failed = _use(_lease("bundle"))
    assert failed.status_code == 503 and "nothing was given" in failed.json()["detail"]
    assert TOKEN not in failed.text


def test_a_bundle_seat_learns_an_entrys_state_only_as_its_own_bundle(monkeypatch: pytest.MonkeyPatch,
                                                                    grants: List[Dict[str, Any]]) -> None:
    asked: List[str] = []

    class _States:
        async def state(self, entry: str, tenant_id: str, project_id: Optional[str], principal_id: str,
                        consumer: str, **_kw: Any) -> Any:
            asked.append(consumer)
            return lb.EntryState(state=lb.STATE_NEEDS_CONSENT, kind="token")

    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: _States())
    monkeypatch.setattr(vault_api, "lease_bundle_id",
                        lambda principal: "crm-tools" if principal.claims.get("seat_role") == "bundle" else None)
    assert _state(_lease("bundle"), consumer="mcp:github").status_code == 200
    assert _state(_lease("worker"), consumer="mcp:github").status_code == 200
    assert asked == ["bundle:crm-tools", "mcp:github"]


def _about(op: str, principal: Principal, grant: str = "grant-for-ada", **body: Any) -> Any:
    payload = {"entry": "github", "principal_id": "ada", "project_id": "research", **body}
    return _client(principal).post(f"/api/v1/vault/entry-{op}", headers={USER_GRANT_HEADER: grant}, json=payload)


class _Entries:
    """The lockbox behind the two worker-seat routes: what was asked, and one description."""

    def __init__(self, removed: Optional[str] = "organization", error: Optional[Exception] = None) -> None:
        self.asked: List[Any] = []
        self.removed, self.error = removed, error
        self.reached: Any = None

    async def describe(self, entry: str, tenant_id: str, project_id: Optional[str], principal_id: str) -> Any:
        self.asked.append(("describe", entry, tenant_id, project_id, principal_id))
        return lb.EntryDescription(
            entry=entry, title="GitHub", state=lb.STATE_CONNECTED, kind="token", scope="organization",
            account="ada-lovelace", last4="4f2a", checked_at="2026-11-13T17:40:00",
            uses=[{"consumer": "mcp:github", "project_id": "research", "allowed": True, "on": True, "since": 1.0}])

    async def remove_in_use(self, entry: str, tenant_id: str, project_id: Optional[str],
                            principal_id: str) -> Optional[str]:
        self.asked.append(("remove", entry, tenant_id, project_id, principal_id))
        if self.error is not None:
            raise self.error
        return self.removed


    async def reach(self, entry: str, tenant_id: str, project_id: Optional[str], principal_id: str) -> Any:
        self.asked.append(("reach", entry, tenant_id, project_id, principal_id))
        return self.reached


@pytest.mark.parametrize("op", ["describe", "remove", "reach"])
def test_only_a_worker_seat_asks_about_a_persons_entry_under_their_grant(
        monkeypatch: pytest.MonkeyPatch, grants: List[Dict[str, Any]], op: str) -> None:
    entries = _Entries()
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: entries)
    for role in ("manager", "bundle", "device_broker"):  # the agent's tools run on a worker seat only
        refused = _about(op, _lease(role))
        assert refused.status_code == 403 and "Only a worker seat" in refused.json()["detail"]
    assert _about(op, _lease("worker"), grant="someone-else").status_code == 403
    assert grants[-1]["credential_key"] == "lockbox:entry:github:acme:research:ada"
    assert grants[-1]["principal_id"] == "ada" and grants[-1]["lease_hash"] == "h"
    assert _about(op, _lease("worker"), principal_id=" ").status_code == 400
    assert _about(op, _lease("worker"), principal_id="service:nightly").status_code == 403  # not a person
    assert _about(op, Principal(id="seat-worker", roles=[], tenant_id="platform",
                                claims={"seat_role": "worker"})).status_code == 403
    assert entries.asked == []  # nothing was read or removed for any of them


def test_a_worker_seat_gets_what_the_lockbox_view_shows_and_no_value(
        monkeypatch: pytest.MonkeyPatch, grants: List[Dict[str, Any]]) -> None:
    entries = _Entries()
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: entries)
    got = _about("describe", _lease("worker"))
    assert got.status_code == 200, got.text
    assert entries.asked == [("describe", "github", "acme", "research", "ada")]
    answer = got.json()
    assert (answer["state"], answer["kind"], answer["account"], answer["last4"], answer["scope"]) == (
        "connected", "token", "ada-lovelace", "4f2a", "organization")
    assert set(answer) == {"entry", "title", "state", "kind", "scope", "project_id", "account", "last4",
                           "expires_at", "checked_at", "reconnect_reason", "uses"}  # no field could hold a value
    assert set(vault_api.VaultEntryDescribeResponse.model_fields) == set(lb.EntryDescription.__dataclass_fields__)


def test_a_worker_seat_learns_where_an_app_sign_in_reaches(
        monkeypatch: pytest.MonkeyPatch, grants: List[Dict[str, Any]]) -> None:
    entries = _Entries()
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: entries)
    unknown = _about("reach", _lease("worker"))
    assert unknown.status_code == 200 and unknown.json() == {"known": False, "title": "", "installations": [],
                                                              "install_url": ""}
    assert entries.asked == [("reach", "github", "acme", "research", "ada")]
    entries.reached = lb.SignInReach(title="GitHub", installations=(lb.Installation("acme-corp", "selected"),),
                                     install_url="https://github.com/apps/motet-acme/installations/new")
    assert _about("reach", _lease("worker")).json() == {
        "known": True, "title": "GitHub", "installations": [{"account": "acme-corp", "repositories": "selected"}],
        "install_url": "https://github.com/apps/motet-acme/installations/new"}
    entries.reached = lb.SignInReach(title="GitHub")  # installed nowhere is known, and not the same as unknown
    assert _about("reach", _lease("worker")).json()["known"] is True


def test_a_worker_seat_has_the_entry_in_use_removed(monkeypatch: pytest.MonkeyPatch,
                                                   grants: List[Dict[str, Any]]) -> None:
    entries = _Entries()
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: entries)
    got = _about("remove", _lease("worker"))
    assert got.status_code == 200 and got.json() == {"removed": True, "scope": "organization"}
    assert entries.asked == [("remove", "github", "acme", "research", "ada")]

    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: _Entries(removed=None))
    assert _about("remove", _lease("worker")).json() == {"removed": False, "scope": ""}
    refused = _Entries(error=lb.LockboxError("The linear sign-in was not removed: the provider refused"))
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: refused)
    got = _about("remove", _lease("worker"), entry="linear")
    assert got.status_code == 400 and "was not removed" in got.json()["detail"]


class _Service:
    """A vault service holding one row, given only to its owner."""

    def __init__(self) -> None:
        self.asked: List[Any] = []
        self.stored: List[str] = []
        self.deleted: List[str] = []

    def retrieve_credential(self, request: Any) -> Any:
        self.asked.append((request.credential_key, request.principal_id, request.tenant_id))
        owned = request.credential_key == ADA_EVERYWHERE and request.principal_id == "ada"
        return SimpleNamespace(success=owned, credential_data={"value": TOKEN, "account": "ada-lovelace"} if owned else None,
                               error_message=None if owned else "denied", timings_ms={}, row_source="valkey")

    def store_credential(self, **kw: Any) -> bool:
        self.stored.append(kw["credential_id"])
        return True

    def delete_credential(self, **kw: Any) -> bool:
        self.deleted.append(kw["credential_id"])
        return True


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> _Service:
    found = _Service()
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: found)
    return found


def _resolve(principal: Principal, grant: Optional[str] = "grant-for-ada", **body: Any) -> Any:
    headers = {USER_GRANT_HEADER: grant} if grant else {}
    return _client(principal).post("/api/v1/vault/resolve", headers=headers,
                                   json={"credential_key": ADA_EVERYWHERE, **body})


def test_resolve_serves_an_entry_only_to_a_worker_seat_for_its_owner_under_their_grant(
        service: _Service, grants: List[Dict[str, Any]]) -> None:
    for role in ("manager", "bundle", "device_broker"):
        assert _resolve(_lease(role), principal_id="ada").status_code == 403
    assert _resolve(_lease("worker")).status_code == 403  # never as the seat itself
    assert _resolve(_lease("worker"), principal_id="seat-worker").status_code == 403
    assert grants == [] and service.asked == []

    assert _resolve(_lease("worker"), grant="someone-else", principal_id="ada").status_code == 403
    assert _resolve(_lease("worker"), grant=None, principal_id="ada").status_code == 403
    assert grants[-1]["credential_key"] == ADA_EVERYWHERE and service.asked == []

    got = _resolve(_lease("worker"), principal_id="ada")  # an id with no project in it, from any project
    assert got.status_code == 200 and got.json()["found"] is True
    assert got.json()["credential_data"]["value"] == TOKEN
    assert service.asked == [(ADA_EVERYWHERE, "ada", "acme")]

    # The grant check is the one an OAuth token row gets: the same principal, tenant, lease and seat.
    _client(_lease("worker")).post("/api/v1/vault/resolve", headers={USER_GRANT_HEADER: "grant-for-ada"},
                                    json={"credential_key": "oauth:tokens:linear:acme:default:ada",
                                          "principal_id": "ada"})
    entry_check, token_check = grants[-2], grants[-1]
    assert {k: v for k, v in entry_check.items() if k != "credential_key"} == {
        k: v for k, v in token_check.items() if k != "credential_key"}

    # The row is its owner's whatever project the request is in, and no one else's.
    assert _resolve(_lease("worker"), principal_id="ada", project_id="research").json()["found"] is True
    for_bob = _client(_lease("worker")).post(
        "/api/v1/vault/resolve", headers={USER_GRANT_HEADER: "grant-for-ada"},
        json={"credential_key": ADA_EVERYWHERE, "principal_id": "bob"})
    assert for_bob.status_code == 200 and for_bob.json()["found"] is False and TOKEN not in for_bob.text


ADA_SIGN_IN = "oauth:tokens:google_workspace:acme:default:ada"


class _SignIns(_Service):
    """A vault service that holds ada's sign-in and gives it to whoever asks as her."""

    def retrieve_credential(self, request: Any) -> Any:
        self.asked.append((request.credential_key, request.principal_id, request.tenant_id))
        owned = request.credential_key == ADA_SIGN_IN and request.principal_id == "ada"
        return SimpleNamespace(success=owned, error_message=None if owned else "denied", timings_ms={},
                               credential_data={"access_token": "ya29.hers", "refresh_token": "1//hers"} if owned else None,
                               row_source="valkey")


def _sign_in(principal: Principal, grant: Optional[str] = "grant-for-ada") -> Any:
    headers = {USER_GRANT_HEADER: grant} if grant else {}
    return _client(principal).post("/api/v1/vault/resolve", headers=headers,
                                   json={"credential_key": ADA_SIGN_IN, "principal_id": "ada"})


def test_no_bundle_seat_is_served_a_persons_sign_in(monkeypatch: pytest.MonkeyPatch,
                                                    grants: List[Dict[str, Any]]) -> None:
    """A bundle whose manifest named the id (or ``*``), running a command for a person, was handed that person's
    access and refresh tokens: ``/resolve`` refused a bundle seat a lockbox token entry and not a sign-in."""
    from structlog.testing import capture_logs

    held = _SignIns()
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: held)
    with capture_logs() as logs:
        for grant in ("grant-for-ada", "someone-else", None):  # a valid grant, a wrong one, none
            refused = _sign_in(_lease("bundle"), grant=grant)
            assert refused.status_code == 403, grant
            assert refused.json()["detail"] == ("A bundle seat cannot resolve a person's sign-in: "
                                                "call an MCP server's tool to act as the person")
            assert "ya29" not in refused.text
    assert grants == [] and held.asked == []  # refused before the grant is looked at, and nothing was read
    warned = [entry for entry in logs if entry["event"] == "vault_resolve_sign_in_refused"]
    assert len(warned) == 3 and {entry["log_level"] for entry in warned} == {"warning"}
    assert warned[0]["seat_role"] == "bundle" and warned[0]["tenant_id"] == "acme"

    # The seats that run Motet's own code are answered as before: under the person's grant, and only then.
    for role in ("worker", "manager"):
        assert _sign_in(_lease(role), grant="someone-else").status_code == 403
        got = _sign_in(_lease(role))
        assert got.status_code == 200 and got.json()["found"] is True, role
        assert got.json()["credential_data"]["access_token"] == "ya29.hers"
    assert held.asked == [(ADA_SIGN_IN, "ada", "acme")] * 2


def test_no_seat_stores_or_deletes_a_lockbox_entry(service: _Service, grants: List[Dict[str, Any]]) -> None:
    for role in ("worker", "manager", "bundle"):
        client = _client(_lease(role))
        stored = client.post("/api/v1/vault/store", headers={USER_GRANT_HEADER: "grant-for-ada"},
                             json={"credential_key": ADA_EVERYWHERE, "credential_data": {"value": "forged"},
                                   "principal_id": "ada"})
        deleted = client.post("/api/v1/vault/delete", headers={USER_GRANT_HEADER: "grant-for-ada"},
                              json={"credential_key": ADA_EVERYWHERE, "principal_id": "ada"})
        assert (stored.status_code, deleted.status_code) == (403, 403), role
    assert service.stored == [] and service.deleted == []


def test_the_jwt_routes_return_a_lockbox_entry_to_no_one(service: _Service) -> None:
    from motet.interfaces.api.shared.auth import get_current_principal

    app = FastAPI()
    app.include_router(vault_api.router)
    # The organization's admin, who may read and change the tenant's credentials, is still refused an entry.
    app.dependency_overrides[get_current_principal] = lambda: Principal(id="ada", roles=["tenant-admin"],
                                                                        tenant_id="acme")
    client = TestClient(app)
    read = client.post("/api/v1/vault/credentials/retrieve", json={"credential_key": ADA_EVERYWHERE})
    written = client.post("/api/v1/vault/credentials", json={
        "credential_id": ADA_EVERYWHERE, "credential_data": {"value": "forged"}, "credential_type": "custom",
        "scope": "principal"})
    removed = client.request("DELETE", "/api/v1/vault/credentials", json={"credential_id": ADA_EVERYWHERE})
    assert (read.status_code, written.status_code, removed.status_code) == (403, 403, 403)
    assert "never returned" in read.json()["detail"]
    assert service.asked == [] and service.stored == [] and service.deleted == []
    assert vault_api._jwt_listed(ADA_EVERYWHERE, platform_admin=True) is False

    # A sign-in's tokens are not read back either: the lockbox describes it.
    sign_in = client.post("/api/v1/vault/credentials/retrieve",
                          json={"credential_key": "oauth:tokens:linear:acme:default:ada"})
    assert sign_in.status_code == 403 and "/api/v1/lockbox/entries" in sign_in.json()["detail"]
    assert service.asked == []
    client.post("/api/v1/vault/credentials/retrieve", json={"credential_key": "some_api_key"})
    assert [asked[0] for asked in service.asked] == ["some_api_key"]  # any other row is read as before
    assert vault_api._jwt_listed("some_api_key", platform_admin=False) is True
