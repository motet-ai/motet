"""
Motet - Lockbox Bundle Consumer Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Which installed bundle may ask a person for a lockbox entry. The
    organization's installed version has to be a tools bundle whose
    manifest names the entry and whose ``config/exec.yaml`` declares the
    hosts its code reaches; ``open``, or no declaration, reads nothing.
    The answer comes from the installed version's catalog, with the
    version and publisher an audit row and a card name. A person's use of
    a bundle is stored as ``bundle:{bundle}``, publishes no MCP event, and
    the audit row of a read names the bundle's version. No bundle may use
    a remote MCP server's sign-in (``org_{server}``): the token is that
    server's alone.

Dependencies:
    - motet.core.security.lockbox_bundles: asking_bundle, bundles_asking
    - motet.core.security.lockbox / lockbox_uses: the consumer and its use record
    - motet.core.audit.events: record_entry_use

Usage:
    pytest tests/unit/core/security/test_lockbox_bundles.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.security import lockbox_bundles as bundles
from motet.core.security import lockbox_uses as uses

pytestmark = pytest.mark.unit

HOSTS = {"mode": "hosts", "hosts": ["api.github.com", "*.githubusercontent.com"]}


def _catalog(*, kind: str = "tools", entries: Optional[List[str]] = None, network: Any = HOSTS) -> Dict[str, Any]:
    exec_meta = {"runtime": "python3.14", **({"network": network} if network is not None else {})}
    return {"type": kind, "namespace": "crm", "exec": exec_meta,
            "permissions": {"entries": list(entries if entries is not None else ["github"]), "credentials": ["*"]}}


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Tuple[Any, Any]]:
    """acme's installs: bundle id -> (install, the catalog of the version it runs)."""
    held: Dict[str, Tuple[Any, Any]] = {}

    def _installed(_client: Any, tenant_id: str, bundle_id: str, **_kw: Any) -> Tuple[Any, Any]:
        return held.get(bundle_id, (None, None)) if tenant_id == "acme" else (None, None)

    monkeypatch.setattr("motet.core.bundles.seat_settings.installed_catalog", _installed)
    monkeypatch.setattr("motet.core.bundles.bundle_registry.list_installs",
                        lambda _client, tenant_id: [i for i, _c in held.values()] if tenant_id == "acme" else [])
    return held


def _install(name: str, version: str = "v7", publisher: str = "acme") -> Any:
    return SimpleNamespace(name=name, bundle_version=version, publisher=publisher)


def test_an_installed_tools_bundle_that_names_the_entry_and_its_hosts_may_ask(installed: Dict[str, Any]) -> None:
    installed["crm-tools"] = (_install("crm-tools"), _catalog())
    found = bundles.asking_bundle(object(), "acme", " CRM-Tools ", "github")
    assert found.ok and found == bundles.AskingBundle(
        "crm-tools", version="v7", publisher="acme", hosts=("api.github.com", "*.githubusercontent.com"), kind="tools")
    assert found.holds_value and not found.skills and found.access == ""   # its code receives the value
    # ``none`` is a declaration too: code that reaches nothing can send the value nowhere.
    installed["offline-tools"] = (_install("offline-tools"), _catalog(network={"mode": "none", "hosts": []}))
    assert bundles.asking_bundle(object(), "acme", "offline-tools", "github").hosts == ()


@pytest.mark.parametrize("held, why", [
    (None, "is not installed in this organization"),
    ((_install("crm-tools"), None), "has no catalog to read its manifest from"),
    ((_install("crm-tools"), _catalog(kind="app")), "is not a tools bundle"),
    ((_install("crm-tools"), _catalog(entries=["jira"])), "does not name the entry github"),
    ((_install("crm-tools"), _catalog(entries=[])), "does not name the entry github"),
    ((_install("crm-tools"), _catalog(network=None)), "does not declare the hosts its code reaches"),
    ((_install("crm-tools"), _catalog(network={"mode": "open", "hosts": []})), "does not declare the hosts its code reaches"),
])
def test_any_other_bundle_reads_no_entry(installed: Dict[str, Any], held: Any, why: str) -> None:
    if held is not None:
        installed["crm-tools"] = held
    found = bundles.asking_bundle(object(), "acme", "crm-tools", "github")
    assert not found.ok and why in found.refusal and found.hosts == ()
    # A version published before the bundle named the entry carries no entries in its catalog.
    assert bundles.asking_bundle(object(), "acme", "", "github").refusal == "no bundle was named"
    # Another organization's install says nothing here.
    assert not bundles.asking_bundle(object(), "globex", "crm-tools", "github").ok


def test_the_lockbox_lists_only_the_bundles_that_may_ask_for_each_entry(installed: Dict[str, Any]) -> None:
    installed["crm-tools"] = (_install("crm-tools"), _catalog(entries=["github", "jira"]))
    installed["alpha-tools"] = (_install("alpha-tools", "v2", "vendor"), _catalog())
    installed["open-tools"] = (_install("open-tools"), _catalog(network=None))  # names it, may not read it
    installed["sales"] = (_install("sales"), {"type": "app", "namespace": "sales"})
    asking = bundles.bundles_asking(object(), "acme")
    assert {entry: [(b.bundle_id, b.publisher) for b in found] for entry, found in asking.items()} == {
        "github": [("alpha-tools", "vendor"), ("crm-tools", "acme")], "jira": [("crm-tools", "acme")]}
    assert bundles.bundles_asking(object(), "globex") == {}


@pytest.fixture
def org_services(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """acme's own services: ``org_supabase`` is the remote MCP server supabase's sign-in, ``org_crm`` a token
    service its admin added."""
    from motet.core.security import lockbox_services

    held = {"org_supabase": SimpleNamespace(id="org_supabase", mcp_server="supabase"),
            "org_crm": SimpleNamespace(id="org_crm", mcp_server="")}
    real = lockbox_services.service_definition

    def _definition(entry: str, tenant_id: Any, **kw: Any) -> Any:
        if entry in held:
            return held[entry] if tenant_id == "acme" else None
        return real(entry, tenant_id, **kw)

    monkeypatch.setattr(lockbox_services, "service_definition", _definition)
    return held


def test_no_bundle_uses_a_remote_mcp_servers_sign_in(installed: Dict[str, Any], org_services: Dict[str, Any]) -> None:
    installed["crm-tools"] = (_install("crm-tools"), _catalog(entries=["org_supabase", "org_crm"]))
    refused = bundles.asking_bundle(object(), "acme", "crm-tools", "org_supabase")
    assert not refused.ok and not refused.holds_value and refused.hosts == ()
    assert refused.refusal == ("org_supabase is the sign-in of the MCP server supabase and is used by that server "
                               "only; crm-tools needs a service of its own")
    # The organization's own token service is the bundle's to ask for, as before.
    assert bundles.asking_bundle(object(), "acme", "crm-tools", "org_crm").ok
    # The person's Lockbox lists the bundle for the service it may use and not for the server's sign-in.
    assert {entry: [b.bundle_id for b in found] for entry, found in bundles.bundles_asking(object(), "acme").items()} \
        == {"org_crm": ["crm-tools"]}


def test_a_skills_bundle_is_refused_a_remote_mcp_servers_sign_in_too(
        installed: Dict[str, Any], org_services: Dict[str, Any]) -> None:
    installed["gh-skills"] = (_install("gh-skills"), {"type": "skills", "exec": {"credentials": []}})
    found = bundles.asking_bundle(object(), "acme", "gh-skills", "org_supabase")
    assert not found.ok and "the sign-in of the MCP server supabase" in found.refusal


def _skills_catalog(*, access: str = "write", entry: bool = True, flat: bool = False) -> Dict[str, Any]:
    """A skills bundle's catalog as publish records it: a credential that names github, and/or a bundle secret's."""
    from motet.core.security.lockbox_services import proxy_parts
    from motet_sdk.exec_config import declared_credentials

    credentials: List[Dict[str, Any]] = []
    if flat:
        credentials.append({"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "scheme": "Bearer"})
    if entry:
        (named,) = declared_credentials({"credentials": [
            {"name": "github", "entry": "github", "from": "person", "access": access}]}, parts=proxy_parts(None))
        credentials.append(named.as_dict())
    return {"type": "skills", "namespace": "gh", "skills": [{"id": "gh.review"}],
            "exec": {"network": {"mode": "hosts", "hosts": ["api.deepl.com"] if flat else []},
                     "credentials": credentials}}


@pytest.mark.parametrize("access", ["read", "write"])
def test_an_installed_skills_bundle_whose_credential_names_the_entry_may_ask(installed: Dict[str, Any],
                                                                             access: str) -> None:
    installed["gh-skills"] = (_install("gh-skills", "v3", "vendor"), _skills_catalog(access=access, flat=True))
    found = bundles.asking_bundle(object(), "acme", "GH-Skills", "github")
    assert found.ok and (found.bundle_id, found.version, found.publisher) == ("gh-skills", "v3", "vendor")
    # Its scripts never hold the value: the hosts are the ones the entry is sent to for it, at the declared level.
    assert found.skills and not found.holds_value
    assert found.hosts == ("api.github.com", "uploads.github.com", "github.com") and found.access == access


def test_a_skills_bundle_says_which_scopes_its_installed_version_needs(installed: Dict[str, Any]) -> None:
    catalog = _skills_catalog()
    catalog["exec"]["credentials"][0]["scopes_needed"] = ["repo", "read:org"]
    installed["gh-skills"] = (_install("gh-skills"), catalog)
    assert bundles.asking_bundle(object(), "acme", "gh-skills", "github").scopes_needed == ("repo", "read:org")
    installed["gh-skills"] = (_install("gh-skills"), _skills_catalog())
    assert bundles.asking_bundle(object(), "acme", "gh-skills", "github").scopes_needed == ()


def test_a_tools_bundle_says_which_scopes_its_manifest_names_for_the_entry(installed: Dict[str, Any]) -> None:
    catalog = _catalog(entries=["github", "google_workspace"])
    catalog["permissions"]["entry_scopes"] = {"google_workspace": ["gmail.send", "drive.file"]}
    installed["mail-tools"] = (_install("mail-tools"), catalog)
    found = bundles.asking_bundle(object(), "acme", "mail-tools", "google_workspace")
    assert found.ok and found.holds_value and found.scopes_needed == ("gmail.send", "drive.file")
    # An entry named by its id alone needs none, and a catalog published before scopes could be named carries none.
    assert bundles.asking_bundle(object(), "acme", "mail-tools", "github").scopes_needed == ()
    del catalog["permissions"]["entry_scopes"]
    assert bundles.asking_bundle(object(), "acme", "mail-tools", "google_workspace").scopes_needed == ()


def test_a_skills_bundle_that_names_no_credential_for_the_entry_asks_for_nothing(installed: Dict[str, Any]) -> None:
    # Only a bundle secret's upstream; no credentials at all; a credential for another entry's name.
    for catalog in (_skills_catalog(entry=False, flat=True), _skills_catalog(entry=False),
                    {"type": "skills", "namespace": "gh"}):
        installed["gh-skills"] = (_install("gh-skills"), catalog)
        found = bundles.asking_bundle(object(), "acme", "gh-skills", "github")
        assert not found.ok and found.skills and "names no credential for the entry github" in found.refusal
        assert found.hosts == () and found.access == ""
    installed["gh-skills"] = (_install("gh-skills"), _skills_catalog())
    assert "names no credential for the entry jira" in bundles.asking_bundle(
        object(), "acme", "gh-skills", "jira").refusal
    # A skills bundle's manifest gives it nothing: permissions.entries is a tools bundle's.
    installed["gh-skills"] = (_install("gh-skills"), {**_skills_catalog(entry=False),
                                                       "permissions": {"entries": ["github"]}})
    assert not bundles.asking_bundle(object(), "acme", "gh-skills", "github").ok
    # A catalog whose credentials this release cannot read gives the bundle nothing.
    broken = _skills_catalog()
    broken["exec"]["credentials"][0]["intercept"] = False
    installed["gh-skills"] = (_install("gh-skills"), broken)
    assert "names no credential for the entry github" in bundles.asking_bundle(
        object(), "acme", "gh-skills", "github").refusal
    assert bundles.bundles_asking(object(), "acme") == {}


def test_the_lockbox_lists_skills_bundles_beside_tools_bundles_for_each_entry(installed: Dict[str, Any]) -> None:
    installed["crm-tools"] = (_install("crm-tools"), _catalog())
    installed["gh-skills"] = (_install("gh-skills", "v3", "vendor"), _skills_catalog(access="read"))
    installed["deepl-skills"] = (_install("deepl-skills"), _skills_catalog(entry=False, flat=True))
    asking = bundles.bundles_asking(object(), "acme")
    assert {entry: [(b.bundle_id, b.kind, b.access) for b in found] for entry, found in asking.items()} == {
        "github": [("crm-tools", "tools", ""), ("gh-skills", "skills", "read")]}


def test_a_bundles_consumer_id_names_the_bundle() -> None:
    assert uses.bundle_consumer(" CRM-Tools ") == "bundle:crm-tools"
    assert uses.consumer_bundle("bundle:crm-tools") == "crm-tools"
    assert uses.consumer_bundle("mcp:github") == "" and uses.consumer_bundle("") == ""


def test_a_persons_use_of_a_bundle_is_stored_and_publishes_no_mcp_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import lockbox as lb

    stored: List[Tuple[Any, ...]] = []
    published: List[Tuple[Any, ...]] = []
    monkeypatch.setattr(lb.uses, "set_use", lambda tenant, entry, project, principal, consumer, *, on, access=None, redis=None, answer=False:
                        stored.append((tenant, entry, project, principal, consumer, on)) or {"allowed": True, "on": on,
                                                                                            "since": 1.0})
    monkeypatch.setattr(lb, "_publish", lambda *a, **k: published.append((a, k)))
    box = lb.Lockbox(vault=object(), oauth=object(), redis=object())
    box.set_use("github", "acme", "research", "ada", "bundle:crm-tools")
    box.set_use("github", "acme", "research", "ada", "bundle:crm-tools", on=False)
    assert stored == [("acme", "github", "research", "ada", "bundle:crm-tools", True),
                      ("acme", "github", "research", "ada", "bundle:crm-tools", False)]
    assert published == []  # nothing holds a value for the bundle: its next read asks again
    box.set_use("github", "acme", "research", "ada", "conversation:conv_1")
    box.set_use("github", "acme", "research", "ada", "conversations", on=False)
    assert published == []  # nor for the agent's own code
    with pytest.raises(lb.LockboxError):
        box.set_use("github", "acme", "research", "ada", "bundle:crm-tools", access="write")  # a level is a workspace's
    box.set_use("github", "acme", "research", "ada", "mcp:github")
    assert len(published) == 1 and published[0][1]["consumer"] == "mcp:github"


def test_the_audit_row_of_a_bundles_read_names_its_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.audit import events

    rows: List[Dict[str, str]] = []
    monkeypatch.setattr(events, "audit_enabled", lambda: True)
    monkeypatch.setattr(events, "_emit_sync", lambda fields, strict=False: rows.append(dict(fields)))
    events.record_entry_use(tenant_id="acme", principal_id="ada", project_id="research", entry="github", kind="token",
                            consumer="bundle:crm-tools", scope="organization", parent_command_id="cmd-1",
                            consumer_version="v7")
    events.record_entry_use(tenant_id="acme", principal_id="ada", project_id="research", entry="github", kind="token",
                            consumer="mcp:github", scope="organization")
    assert rows[0]["command_type"] == "credential_read:lockbox:github" and rows[0]["side"] == "bundle:crm-tools"
    assert rows[0]["detail"] == "entry=github kind=token consumer=bundle:crm-tools scope=organization version=v7"
    assert (rows[0]["principal_id"], rows[0]["parent_command_id"]) == ("ada", "cmd-1")
    assert rows[1]["detail"] == "entry=github kind=token consumer=mcp:github scope=organization"
