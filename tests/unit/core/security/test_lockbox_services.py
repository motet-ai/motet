"""
Motet - Lockbox services tests: one reader of a service's definition, its id space, and an organization's narrowing

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    ``lockbox_services.service_definition`` answers a platform template
    first and the organization's own definition (an ``org_`` id, read from
    the tenant's projection) after it; the template loader refuses a
    platform id in the organization's space; ``Narrowing`` reads only the
    four switches and refuses exactly the uses it names; and no module but
    the reader (and the platform's MCP catalog check) reads templates
    directly.

Dependencies:
    - motet.core.security.lockbox_services / lockbox_templates: the code under test
    - tests.fixtures.memory_redis: the projection's store

Usage:
    pytest tests/unit/core/security/test_lockbox_services.py -q

Notes:
    - The Lockbox's own judging of a narrowed use is in ``test_lockbox.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict

import pytest

from motet.core.security import lockbox_services as reader
from motet.core.security import lockbox_templates as templates
from motet.core.security.lockbox_services import Narrowing, OrganizationRecord, services_key
from tests.fixtures.memory_redis import MemoryRedis

REPO = Path(__file__).resolve().parents[4]


@pytest.fixture
def redis() -> MemoryRedis:
    return MemoryRedis()


def _defined(redis: MemoryRedis, service_id: str, definition: Dict[str, Any], revision: int = 3) -> None:
    redis.hset(services_key("acme"), service_id,
               OrganizationRecord(service_id=service_id, definition=definition, revision=revision).to_json())


LINEAR = reader.TokenService(title="Linear", hosts=("api.linear.app",), description="Issues",
                             help="Make a key in Settings").definition()


def test_a_platform_service_is_its_template_with_no_valkey_read(redis: MemoryRedis) -> None:
    class _NoReads:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"a platform id read Valkey ({name})")

    found = reader.service_definition("github", "acme", redis=_NoReads())
    assert found is not None and (found.source, found.revision, found.title) == ("platform", 0, "GitHub")
    assert found.kinds == ("token", "sign_in") and found.template is templates.get_template("github")
    assert reader.service_definition("linear", "acme", redis=_NoReads()) is None  # not an organization id
    assert reader.service_definition("google_workspace", None).sign_in.provider


def test_an_organizations_own_service_is_read_from_its_record_after_the_platforms(redis: MemoryRedis) -> None:
    assert reader.service_definition("org_linear", "acme", redis=redis) is None
    _defined(redis, "org_linear", LINEAR)
    found = reader.service_definition("org_linear", "acme", redis=redis)
    assert found is not None and (found.source, found.revision, found.title) == ("organization", 3, "Linear")
    assert found.proxy is not None and found.proxy.entry == "org_linear" and found.proxy.hosts == ("api.linear.app",)
    assert set(reader.service_definitions("acme", redis=redis)) == {"github", "google_workspace", "org_linear"}
    # Another organization, and the platform's own questions, never see it.
    assert reader.service_definition("org_linear", "globex", redis=redis) is None
    assert reader.service_definition("org_linear", None, redis=redis) is None


def test_a_wrong_or_misplaced_definition_is_never_half_used(redis: MemoryRedis) -> None:
    _defined(redis, "linear", LINEAR)                                     # not in the organization's id space
    _defined(redis, "org_bad", {**LINEAR, "kinds": ["telepathy"]})        # does not validate
    _defined(redis, "org_http", {**LINEAR, "check": {"url": "http://api.linear.app/me"}})   # not https
    assert set(reader.service_definitions("acme", redis=redis)) == {"github", "google_workspace"}
    assert reader.service_definition("org_bad", "acme", redis=redis) is None


def test_definitions_that_cannot_be_read_answer_only_the_platforms(redis: MemoryRedis) -> None:
    class _Down:
        def hgetall(self, _key: str) -> Any:
            raise ConnectionError("valkey down")

        def hget(self, _key: str, _field: str) -> Any:
            raise ConnectionError("valkey down")

    assert set(reader.service_definitions("acme", redis=_Down())) == {"github", "google_workspace"}
    assert reader.service_definition("org_linear", "acme", redis=_Down()) is None


def test_the_template_loader_refuses_a_platform_id_in_the_organizations_space(tmp_path: Path) -> None:
    assert templates.ORGANIZATION_PREFIX == reader.ORGANIZATION_PREFIX == "org_"
    assert not any(t.startswith("org_") for t in templates.all_templates())
    path = tmp_path / "templates.yaml"
    path.write_text("templates:\n  org_figma:\n    title: Figma\n    kinds: [token]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="org_"):
        templates.load_templates(path)


def test_the_readers_helpers_answer_from_the_definition(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reader, "_redis", lambda: redis)
    _defined(redis, "org_linear", LINEAR)
    assert "org_linear" in reader.proxy_parts("acme") and "org_linear" not in reader.proxy_parts(None)
    assert reader.proxy_part("org_linear", "acme").hosts == ("api.linear.app",)
    offered, absent = reader.scopes_on_offer("google_workspace", ["https://www.googleapis.com/auth/drive", "x"], None)
    assert absent == ("x",) and offered == ("https://www.googleapis.com/auth/drive",)
    assert reader.scopes_on_offer("org_linear", ["x"], "acme") == ((), ("x",))  # a token offers no scope
    github = reader.service_definition("github", "acme")
    assert github.source == "platform" and github.sign_in is not None
    assert reader.service_definition("org_linear", "acme").sign_in is None  # a token service has no sign-in
    assert reader.service_definition("supabase", "acme") is None  # a server's own id is no service
    assert reader.own_server("github", "acme") == "github" and reader.own_server("org_linear", "acme") == "org_linear"
    assert reader.own_server("nope", "acme") == ""


SUPABASE_RECORD = {"resource": "https://mcp.supabase.com/mcp", "issuer": "https://api.supabase.com",
                   "authorization_endpoint": "https://api.supabase.com/v1/oauth/authorize",
                   "token_endpoint": "https://api.supabase.com/v1/oauth/token",
                   "revocation_endpoint": "https://api.supabase.com/v1/oauth/revoke",
                   "scopes": ["projects:read"], "client": {"client_id": "dyn-1", "client_secret": "s3cret"}}


def test_a_remote_servers_sign_in_is_the_organizations_definition_naming_its_server(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reader, "_redis", lambda: redis)
    entry = reader.remote_entry_id("supabase")
    assert entry == "org_supabase"
    with pytest.raises(ValueError):
        reader.remote_entry_id(" ")
    definition = reader.remote_definition("supabase", SUPABASE_RECORD)
    # The template's shape: a sign-in and nothing else, no proxy part, and none of the record's client.
    assert definition == {"title": "Supabase", "description": "https://mcp.supabase.com/mcp", "kinds": ["sign_in"],
                          "sign_in": {"provider": "Supabase",
                                      "auth_url": "https://api.supabase.com/v1/oauth/authorize",
                                      "token_url": "https://api.supabase.com/v1/oauth/token",
                                      "revoke_url": "https://api.supabase.com/v1/oauth/revoke",
                                      "scopes": ["projects:read"]}}
    assert "dyn-1" not in str(definition) and "s3cret" not in str(definition)
    redis.hset(services_key("acme"), entry, OrganizationRecord(
        service_id=entry, definition=definition, revision=1, mcp_server="supabase").to_json())
    found = reader.service_definition(entry, "acme")
    assert (found.source, found.mcp_server, found.revision, found.kinds) == ("organization", "supabase", 1,
                                                                             ("sign_in",))
    assert found.proxy is None and found.sign_in.scopes == ["projects:read"]
    assert found.sign_in is not None and reader.own_server(entry, "acme") == "supabase"
    assert entry not in reader.proxy_parts("acme")
    assert reader.service_definition(entry, "globex") is None and reader.service_definition(entry, None) is None
    # The record keeps the server it was made with.
    assert OrganizationRecord.from_json(entry, redis.hget(services_key("acme"), entry)).mcp_server == "supabase"


def test_a_remote_servers_definition_takes_only_a_sign_in_and_no_proxy_part() -> None:
    definition = reader.remote_definition("supabase", SUPABASE_RECORD)
    assert reader.definition_template("org_supabase", definition, mcp_server="supabase").id == "org_supabase"
    with pytest.raises(ValueError, match="no proxy part"):
        reader.definition_template("org_supabase", {**definition, "proxy": {"hosts": ["api.supabase.com"]}},
                                   mcp_server="supabase")
    with pytest.raises(ValueError, match="nothing else"):
        reader.definition_template("org_supabase", {**definition, "kinds": ["sign_in", "token"]},
                                   mcp_server="supabase")


def test_a_remote_servers_sign_in_addresses_are_held_to_the_endpoint_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """A template's sign-in is https only; a remote server's goes where the endpoint rule lets its sign-in go, which
    takes http only on a stack that allows private addresses (local)."""
    loopback = {**SUPABASE_RECORD, "authorization_endpoint": "http://127.0.0.1:9100/auth/authorize",
                "token_endpoint": "http://127.0.0.1:9100/auth/token", "revocation_endpoint": ""}
    definition = reader.remote_definition("local", loopback)
    monkeypatch.delenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", raising=False)
    with pytest.raises(ValueError, match="refused"):
        reader.definition_template("org_local", definition, mcp_server="local")
    with pytest.raises(ValueError, match="sign-in within its limits"):
        reader.definition_template("org_local", definition)  # not a remote server's: the admin's sign-in's rule
    monkeypatch.setenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", "true")
    assert reader.definition_template("org_local", definition, mcp_server="local").sign_in.token_url.startswith(
        "http://")
    with pytest.raises(ValueError, match="sign-in within its limits"):
        reader.definition_template("org_local", definition)
    credentialed = {**definition, "sign_in": {**definition["sign_in"], "token_url": "https://u:p@id.example/token"}}
    with pytest.raises(ValueError, match="credentials"):
        reader.definition_template("org_local", credentialed, mcp_server="local")


def test_a_definitions_revision_is_raised_when_where_a_credential_goes_changes() -> None:
    first = reader.remote_definition("supabase", SUPABASE_RECORD)
    assert reader.next_revision(None, first) == 1
    narrowed_only = OrganizationRecord(service_id="org_supabase", narrowing=Narrowing(read_only=True))
    assert reader.next_revision(narrowed_only, first) == 1
    stored = OrganizationRecord(service_id="org_supabase", definition=first, revision=4, mcp_server="supabase")
    # The same sign-in again, or one that only reads differently, keeps the revision.
    assert reader.next_revision(stored, first) == 4
    assert reader.next_revision(stored, {**first, "title": "Supabase (prod)", "description": "x", "help": "y"}) == 4
    reordered = {**first, "sign_in": {**first["sign_in"], "provider": "Other",
                                      "scopes": list(reversed(first["sign_in"]["scopes"]))}}
    assert reader.next_revision(stored, reordered) == 4
    # New addresses or scopes ask each person again.
    for changed in (
            {"auth_url": "https://login.supabase.com/authorize"},
            {"token_url": "https://login.supabase.com/token"},
            {"revoke_url": ""},
            {"scopes": ["projects:read", "projects:write"]}):
        moved = {**first, "sign_in": {**first["sign_in"], **changed}}
        assert reader.next_revision(stored, moved) == 5, changed
    # For a token service: its proxy part and its check's address.
    proxy = {"hosts": ["api.linear.app"], "rules": [{"host": "api.linear.app", "header": "Authorization"}]}
    token = {"title": "Linear", "kinds": ["token"], "proxy": proxy,
             "check": {"url": "https://api.linear.app/me"}}
    held = OrganizationRecord(service_id="org_linear", definition=token, revision=2)
    assert reader.next_revision(held, {**token, "proxy": {**proxy, "hosts": ["api2.linear.app"]}}) == 3
    assert reader.next_revision(held, {**token, "check": {"url": "https://api.linear.app/whoami"}}) == 3
    assert reader.next_revision(held, {**token, "help": "Make a key"}) == 2


def test_a_narrowing_holds_only_its_four_switches() -> None:
    assert Narrowing.from_dict(None) == Narrowing() and not Narrowing().narrowed
    assert Narrowing.from_dict({"read_only": True}).to_dict() == {
        "not_offered": False, "read_only": True, "not_for_agent_code": False, "not_for_skills_bundles": False}
    with pytest.raises(ValueError, match="no switch"):
        Narrowing.from_dict({"allow_write": True})
    with pytest.raises(ValueError, match="true or false"):
        Narrowing.from_dict({"read_only": "yes"})
    assert Narrowing(read_only=True).level_cap == "read" and Narrowing().level_cap == ""


@pytest.mark.parametrize("consumer,skills,switches,reason", [
    ("conversation:c1", False, {"not_for_agent_code": True}, "organization_not_for_code"),
    ("workspace:w1", False, {"not_for_agent_code": True}, "organization_not_for_code"),
    ("conversations", False, {"not_for_agent_code": True}, "organization_not_for_code"),
    ("schedule:s1", False, {"not_for_agent_code": True}, "organization_not_for_code"),
    ("conversation:c1", False, {"not_for_skills_bundles": True}, ""),
    ("bundle:gh-skills", True, {"not_for_skills_bundles": True}, "organization_not_for_skills"),
    ("bundle:gh-skills", True, {"not_for_agent_code": True}, ""),
    ("bundle:gh-skills", True, {"not_offered": True}, "organization_not_offered"),
    ("conversation:c1", False, {"not_offered": True}, "organization_not_offered"),
    ("bundle:crm-tools", False, {"not_offered": True, "not_for_skills_bundles": True}, ""),
    ("mcp:github", False, {"not_offered": True, "not_for_agent_code": True}, ""),
    ("conversation:c1", False, {"read_only": True}, ""),
])
def test_a_narrowing_refuses_exactly_the_uses_it_names(consumer: str, skills: bool, switches: Dict[str, bool],
                                                       reason: str) -> None:
    assert Narrowing(**switches).refusal(consumer, skills=skills) == reason


def test_a_record_round_trips_and_a_bad_one_is_not_read_as_none(redis: MemoryRedis) -> None:
    record = OrganizationRecord(service_id="github", narrowing=Narrowing(read_only=True), updated_by="ada",
                                updated_at="2026-11-20T12:00:00")
    assert OrganizationRecord.from_json("github", record.to_json()) == record
    redis.set("acme:tenant:catalog_rev", "4")  # acme's catalog is projected
    redis.hset(services_key("acme"), "github", record.to_json())
    assert reader.narrowing_of("acme", "github", redis=redis).read_only
    assert reader.narrowing_of("acme", "google_workspace", redis=redis) == Narrowing()
    assert reader.narrowing_of("platform", "github", redis=redis) == Narrowing()  # the platform narrows nothing
    redis.hset(services_key("acme"), "github", '{"narrowing": {"read_only": "maybe"}}')
    with pytest.raises(ValueError):
        reader.narrowing_of("acme", "github", redis=redis)


def test_a_service_with_no_record_is_unknown_until_the_catalog_is_projected(redis: MemoryRedis) -> None:
    """No record means "not narrowed" only once the projection's revision marker is there; before it, the
    narrowing is not known and nothing assumes the switches are off."""
    from structlog.testing import capture_logs

    with capture_logs() as logs, pytest.raises(reader.NarrowingUnknown):
        reader.narrowing_of("acme", "github", redis=redis)
    assert [(e["event"], e["log_level"]) for e in logs] == [("lockbox_services_not_projected", "warning")]
    redis.set("acme:tenant:catalog_rev", "1")
    assert reader.narrowing_of("acme", "github", redis=redis) == Narrowing()
    # A record that is there is read whatever the marker says, and the platform narrows nothing.
    redis.delete("acme:tenant:catalog_rev")
    redis.hset(services_key("acme"), "github", OrganizationRecord(
        service_id="github", narrowing=Narrowing(read_only=True)).to_json())
    assert reader.narrowing_of("acme", "github", redis=redis).read_only
    assert reader.narrowing_of("platform", "github", redis=redis) == Narrowing()


def test_the_narrowing_words_name_the_service() -> None:
    assert reader.narrowing_words("organization_not_for_code", "GitHub") == (
        "Your organization doesn't let the agent's own code use GitHub")
    assert reader.narrowing_words("project_setting_off", "GitHub") == ""
    assert reader.narrowing_words("organization_services_unknown", "GitHub") == (
        "Your organization's settings for GitHub can't be read just now. Try again in a minute")


# The one module that may read the platform's templates directly: the reader itself. Everything else, the
# platform's own MCP catalog check included, asks ``lockbox_services``.
_TEMPLATE_READERS = {"motet/core/security/lockbox_services.py"}
_READS = {"get_template", "all_templates", "load_templates", "reload_templates"}


def test_every_question_about_a_service_goes_through_the_reader() -> None:
    offenders = []
    for path in sorted((REPO / "motet").rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        if rel in _TEMPLATE_READERS or rel == "motet/core/security/lockbox_templates.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("lockbox_templates"):
                named = {alias.name for alias in node.names} & _READS
                if named:
                    offenders.append(f"{rel}: {sorted(named)}")
    assert offenders == []
