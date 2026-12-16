"""
Motet - A bundle's service-principal work is marked in its grant, and its server's consent is the admin's

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The grant's ``runas`` claim marks a bundle's service-principal work:
    minted for an event handler and for a schedule the bundle's code made to
    run in its namespace, kept through every re-mint, and read by the vault
    only from a grant that verifies (``verified_run_as``). The organization's
    own read needs a grant that verifies for the tenant (``check_tenant_grant``).
    A follow-latest upgrade whose MCP server reads another entry, or another's
    (``auth.from``), waits for the admin (``entry_from_changed``). An install
    by a person of the organization writes the server's use record in their
    name and project; any other installer writes none.

Dependencies:
    - motet.core.security.user_grants / user_grant_check / user_grant_dispatch
    - motet.core.workers.schedule_tasks; motet.core.bundles.exec_approval / deploy

Usage:
    pytest tests/unit/core/security/test_service_principal_marking.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.security.user_grants import GrantKeyRing, mint_user_grant, verify_user_grant

pytestmark = pytest.mark.unit


@pytest.fixture
def ring(monkeypatch: pytest.MonkeyPatch) -> GrantKeyRing:
    found = GrantKeyRing.generate()
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_key_ring", lambda **_k: found)
    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", lambda: found.jwks())
    monkeypatch.setattr("motet.core.security.user_grant_revocations.refusal_for", lambda claims: "")
    return found


def test_the_mark_is_signed_into_the_grant_and_read_back_only_when_it_verifies(ring: GrantKeyRing) -> None:
    from motet.core.security.user_grant_check import verified_run_as

    grant = mint_user_grant(ring, tenant_id="acme", principal_id="triage/bot", root="c1", run_as="triage")
    assert verify_user_grant(grant, ring.jwks()).run_as == "triage"
    plain = mint_user_grant(ring, tenant_id="acme", principal_id="u-ada", root="c2")
    assert verify_user_grant(plain, ring.jwks()).run_as is None
    raw = grant.reveal()
    assert verified_run_as(raw, tenant_id="acme", principal_id="triage/bot", lease_hash=None) == "triage"
    # Another principal, another tenant or a forged token reads no mark.
    assert verified_run_as(raw, tenant_id="acme", principal_id="u-ada", lease_hash=None) == ""
    assert verified_run_as(raw, tenant_id="globex", principal_id="triage/bot", lease_hash=None) == ""
    assert verified_run_as(raw[:-4] + "AAAA", tenant_id="acme", principal_id="triage/bot", lease_hash=None) == ""
    assert verified_run_as(None, tenant_id="acme", principal_id="triage/bot", lease_hash=None) == ""


def test_the_organizations_read_needs_a_grant_for_the_tenant(ring: GrantKeyRing,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import user_grant_check as check

    monkeypatch.setattr("motet.core.security.user_grant_dispatch.user_grant_mode", lambda tenant=None: "enforce")
    grant = mint_user_grant(ring, tenant_id="acme", principal_id="u-ada", root="c1").reveal()
    args = {"lease_hash": None, "credential_key": "lockbox:org:github:acme:_all", "seat_id": "w1"}
    assert check.check_tenant_grant(grant, tenant_id="acme", **args) is None
    assert check.check_tenant_grant(grant, tenant_id="globex", **args)
    assert check.check_tenant_grant(None, tenant_id="acme", **args)
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.user_grant_mode", lambda tenant=None: "off")
    assert check.check_tenant_grant(None, tenant_id="acme", **args) is None


def test_a_handler_and_a_bundles_namespace_schedule_are_marked_and_the_mark_survives_a_re_mint(
        ring: GrantKeyRing, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import user_grant_dispatch as dispatch

    monkeypatch.setattr(dispatch, "_mints_here", lambda: True)
    monkeypatch.setattr(dispatch, "user_grant_mode", lambda tenant=None: "enforce")
    monkeypatch.setattr(dispatch, "grant_expected", lambda tenant, principal: True)
    monkeypatch.setattr("motet.core.security.user_grant_revocations.principal_refusal", lambda *a: "")
    command = SimpleNamespace(command_id="c1", distributed_context=SimpleNamespace(
        tenant_id="acme", principal_id="triage/bot", user_grant=None, metadata={}))
    assert dispatch.mint_for(command, run_as_bundle="triage")
    claims = verify_user_grant(command.distributed_context.user_grant, ring.jwks())
    assert claims.run_as == "triage"
    # The exchange that binds a grant to a target seat keeps the mark.
    from motet.interfaces.api.v1 import grants as grants_api

    assert "run_as=claims.run_as" in open(grants_api.__file__).read()

    from motet.core.workers import schedule_tasks
    from motet.core.bundles.run_as import DeclaredRunAs

    monkeypatch.setattr("motet.core.bundles.run_as.installed_run_as",
                        lambda tenant: {"triage": DeclaredRunAs(namespace="triage", entries=("triage/bot",))})
    made_by = {"metadata": {"distributed_context": {"metadata": {"created_by_bundle": "triage"}}}}
    schedule = SimpleNamespace(tenant_id="acme", schedule_id="s1", **made_by)
    assert schedule_tasks._run_as_bundle(schedule, "triage/bot") == "triage"
    assert schedule_tasks._run_as_bundle(schedule, "u-ada") == ""          # its code made it, as the caller
    person_made = SimpleNamespace(tenant_id="acme", schedule_id="s2", metadata={})
    assert schedule_tasks._run_as_bundle(person_made, "triage/bot") == ""  # no bundle made it
    other = SimpleNamespace(tenant_id="acme", schedule_id="s3",
                            metadata={"distributed_context": {"metadata": {"created_by_bundle": "crm"}}})
    assert schedule_tasks._run_as_bundle(other, "triage/bot") == ""        # not installed, or not its namespace


def test_a_follow_latest_upgrade_that_changes_whose_entry_its_server_reads_waits(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import exec_approval

    held = {"server": {"auth": {"type": "api_key", "entry": "github", "from": "person"}}}
    monkeypatch.setattr(exec_approval, "_installed", lambda redis, tenant, bundle: (object(), held))
    flipped = {"server": {"auth": {"type": "api_key", "entry": "github", "from": "organization"}}}
    assert exec_approval.held_back_by(None, "acme", "gh", flipped, publisher="pub") == \
        exec_approval.ENTRY_FROM_CHANGED
    other_entry = {"server": {"auth": {"type": "api_key", "entry": "deepl", "from": "person"}}}
    assert exec_approval.held_back_by(None, "acme", "gh", other_entry, publisher="pub") == \
        exec_approval.ENTRY_FROM_CHANGED
    monkeypatch.setattr(exec_approval, "version_own_network", lambda *a, **k: None)
    assert exec_approval.held_back_by(None, "acme", "gh", held, publisher="pub") is None
    assert exec_approval.ENTRY_FROM_CHANGED in exec_approval.HOLDS


@pytest.mark.parametrize("installer,tenant,expected", [
    ("u-admin", "acme", "recorded"),
    ("service-account:ci", "acme", "not_recorded: service_principal"),
    ("u-admin", "globex", "not_recorded: another organization's"),
])
def test_an_install_records_the_organizations_use_in_a_persons_name_only(
        monkeypatch: pytest.MonkeyPatch, installer: str, tenant: str, expected: str) -> None:
    from motet.core.bundles import deploy

    config = {"visibility": "project", "auth": {"type": "api_key", "entry": "deepl", "from": "organization"}}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_package",
                        lambda redis, owner, server: ({"config": config}, {}))
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.security.lockbox_uses.set_use",
                        lambda *a, **k: written.append({"args": a, **k}) or {})
    motet = SimpleNamespace(principal_id=installer, tenant_id="acme", project_id="research")
    assert deploy._organization_entry_uses(motet, None, "deepl", [tenant]) == {tenant: expected}
    if expected == "recorded":
        [record] = written
        assert record["args"][:5] == ("acme", "deepl", "research", "_org", "mcp:deepl")
        assert record["by"] == "u-admin" and record["on"] is True
    else:
        assert written == []
    # A server that acts as each person, or one shared across projects, gets no organization record.
    config["auth"]["from"] = "person"
    assert deploy._organization_entry_uses(motet, None, "deepl", ["acme"]) == {}
