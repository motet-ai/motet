"""
Motet - A skills bundle's network policy (config/exec.yaml) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``motet_sdk.exec_config`` reads a skills bundle's ``network`` (none,
    open, or a host list in the device's syntax), gives a bundle that
    declares none ``none`` from another publisher and ``open`` from the
    installing tenant, says when one policy widens another (the admin is
    asked again) and how it reads to a person. The platform's lint refuses
    a value it cannot read, and the catalog records the declared policy.
    Its ``credentials`` (credentialed upstreams) read the same way, must
    name a declared secret and a listed host, and a version that adds or
    changes one asks again. A credential that names a person's Lockbox
    entry is written with six keys, expands from its service's proxy part,
    is recorded expanded, adds its hosts to the skill's policy and asks
    again when it reaches or may do more. Expanding one is a pure function
    of what is written and the part the caller passes: the reader holds
    no table of parts. A bundle secret with ``delivery: env | file`` names
    its variable, needs a declared secret and no host list, is flagged by
    lint and summarized as received by the scripts, and is refused on a
    credential that names a person's entry.

Dependencies:
    - motet_sdk.exec_config: the policy under test
    - motet.core.bundles.bundle_lint: the lint and the catalog's exec block

Usage:
    pytest tests/unit/sdk/test_exec_config.py -q
"""

from __future__ import annotations

import re

import pytest

from motet_sdk.bundle_types import bundle_parts
from motet_sdk.exec_config import NetworkPolicy, declared_network, install_network

DEEPL = NetworkPolicy("hosts", ("api.deepl.com",))


@pytest.mark.parametrize("raw, expected", [
    ({}, None),
    ({"network": None}, None),
    ({"network": "none"}, NetworkPolicy.none()),
    ({"network": "open"}, NetworkPolicy.open()),
    ({"network": {"hosts": ["API.DeepL.com.", "*.deepl.com", "api.deepl.com"]}},
     NetworkPolicy("hosts", ("api.deepl.com", "*.deepl.com"))),
])
def test_a_declared_network_reads_in_the_device_host_syntax(raw, expected) -> None:
    assert declared_network(raw) == expected


@pytest.mark.parametrize("raw, cause", [
    ("hosts", "network must be none, open"),
    (False, "network must be none, open"),
    (["api.deepl.com"], "network must be none, open"),
    ({"hosts": []}, "use network: none"),
    ({"hosts": ["https://api.deepl.com/v2"]}, "is not a host name"),
    ({"hosts": ["api.deepl.com"], "ports": [443]}, "network must be none, open"),
    ({"hosts": [f"h{i}.example.com" for i in range(65)]}, "at most 64"),
])
def test_a_network_it_cannot_read_is_refused_with_the_cause(raw, cause) -> None:
    with pytest.raises(ValueError, match=cause):
        declared_network({"network": raw})


def test_no_network_declared_is_none_from_another_publisher_and_open_from_the_tenant() -> None:
    assert install_network(None, own=False) == NetworkPolicy.none()
    assert install_network(None, own=True) == NetworkPolicy.open()
    assert install_network(DEEPL, own=True) == DEEPL


@pytest.mark.parametrize("after, before, widens", [
    (DEEPL, NetworkPolicy.none(), True),
    (NetworkPolicy.open(), DEEPL, True),
    (NetworkPolicy.none(), DEEPL, False),
    (DEEPL, NetworkPolicy.open(), False),
    (DEEPL, DEEPL, False),
    (NetworkPolicy("hosts", ("api.deepl.com", "example.com")), DEEPL, True),
    (DEEPL, NetworkPolicy("hosts", ("*.deepl.com",)), False),
    (NetworkPolicy("hosts", ("*.api.deepl.com",)), NetworkPolicy("hosts", ("*.deepl.com",)), False),
    (NetworkPolicy("hosts", ("*.deepl.com",)), DEEPL, True),
    (NetworkPolicy("hosts", ("deepl.com",)), NetworkPolicy("hosts", ("*.deepl.com",)), True),
])
def test_a_policy_widens_another_when_it_reaches_a_host_the_other_does_not(after, before, widens) -> None:
    assert after.widens(before) is widens


def test_a_policy_reads_in_words_and_round_trips_through_the_catalog() -> None:
    assert [p.describe() for p in (NetworkPolicy.none(), DEEPL, NetworkPolicy.open())] == [
        "no network", "only api.deepl.com", "the internet"]
    for policy in (NetworkPolicy.none(), DEEPL, NetworkPolicy.open()):
        assert NetworkPolicy.from_dict(policy.as_dict()) == policy
    with pytest.raises(ValueError):
        NetworkPolicy.from_dict({"mode": "none", "hosts": ["api.deepl.com"]})


def test_network_is_declared_by_a_skills_bundle_and_by_a_tools_bundle() -> None:
    from motet_sdk.bundle_types import type_problems

    # A skills bundle declares it for its scripts and a tools bundle for its code: it marks neither type.
    assert bundle_parts({"config/exec.yaml": b"network: none\n"}) == {}
    tools = {"tools/lookup.py": b"x = 1\n", "config/exec.yaml": b"network:\n  hosts: [api.crm.example]\n"}
    assert type_problems({"type": "tools"}, tools) == []
    skills = {"skills/translate/SKILL.md": b"---\n---\n", "config/exec.yaml": b"network: none\n"}
    assert type_problems({"type": "skills"}, skills) == []
    # A key only one type has still marks it.
    assert bundle_parts({"config/exec.yaml": b"x-seat: {size_class: medium}\n"}) == {
        "skills": ["config/exec.yaml (x-seat)"]}


def test_the_platform_lint_refuses_a_network_it_cannot_read_and_the_catalog_records_one_it_can() -> None:
    from motet.core.bundles.bundle_lint import _lint_exec_config_file, _normalize_exec_config_block

    assert _lint_exec_config_file("config/exec.yaml", "network:\n  hosts: [api.deepl.com]\n") == []
    refused = _lint_exec_config_file("config/exec.yaml", "network:\n  hosts: ['https://api.deepl.com']\n")
    assert [(e.severity, e.message.split(":")[0]) for e in refused] == [("error", "config/exec 'https")]
    assert _normalize_exec_config_block({"network": {"hosts": ["api.deepl.com"]}, "base_image_stack": "code"}) == {
        "base_image_stack": "code", "network": {"mode": "hosts", "hosts": ["api.deepl.com"]}}
    assert "network" not in _normalize_exec_config_block({"base_image_stack": "code"})


def test_a_skills_bundle_asks_for_a_workspace_size_class_and_a_larger_one_asks_again() -> None:
    from motet_sdk.exec_config import WORKSPACE_SIZE_CLASSES, declared_size_class, raises_size_class

    assert declared_size_class({}) is None and declared_size_class({"x-seat": {}}) is None
    assert declared_size_class({"x-seat": {"size_class": "medium"}}) == "medium"
    for bad in ({"x-seat": {"size_class": "xlarge"}}, {"x-seat": "medium"}, {"x-seat": {"size_class": "small", "mem": 1}}):
        with pytest.raises(ValueError):
            declared_size_class(bad)
    assert raises_size_class("medium", "small") and raises_size_class("large", "medium")
    assert not raises_size_class("small", "medium") and not raises_size_class("medium", "medium")
    assert bundle_parts({"config/exec.yaml": b"x-seat:\n  size_class: medium\n"}) == {
        "skills": ["config/exec.yaml (x-seat)"]}
    # The platform's table gives every class a skills bundle may ask for its memory and its /scratch.
    from motet.core.distributed.seats.roles import WORKSPACE_VOLUME_BYTES

    assert set(WORKSPACE_SIZE_CLASSES) == set(WORKSPACE_VOLUME_BYTES)


def test_the_platform_lint_refuses_a_size_class_it_cannot_read_and_the_catalog_records_one_it_can() -> None:
    from motet.core.bundles.bundle_lint import _lint_exec_config_file, _normalize_exec_config_block

    assert _lint_exec_config_file("config/exec.yaml", "x-seat:\n  size_class: large\n") == []
    refused = _lint_exec_config_file("config/exec.yaml", "x-seat:\n  size_class: huge\n")
    assert [e.severity for e in refused] == ["error"] and "must be one of small, medium, large" in refused[0].message
    assert _normalize_exec_config_block({"x-seat": {"size_class": "medium"}, "base_image_stack": "code"}) == {
        "base_image_stack": "code", "size_class": "medium"}


DEEPL_KEY = {"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "scheme": "DeepL-Auth-Key"}


def test_credentials_name_a_secret_one_host_and_one_header() -> None:
    from motet_sdk.exec_config import UpstreamCredential, declared_credentials

    (deepl,) = declared_credentials({"credentials": [DEEPL_KEY]})
    assert deepl == UpstreamCredential("deepl", "api.deepl.com", "Authorization", "DeepL-Auth-Key")
    assert deepl.header_value("k") == "DeepL-Auth-Key k"
    assert UpstreamCredential("geo", "api.geo.test", "X-Api-Key").header_value("k") == "k"
    assert deepl.describe() == "api.deepl.com with the secret deepl (in Authorization)"
    assert declared_credentials({}) == ()


@pytest.mark.parametrize("raw, cause", [
    ({"name": "deepl"}, "credentials is a list"),
    ([{**DEEPL_KEY, "value": "k"}], "credentials is a list"),
    ([{**DEEPL_KEY, "host": "*.deepl.com"}], "is not one lowercase host name"),
    ([{**DEEPL_KEY, "header": "Content-Length"}], "the proxy sets Content-Length itself"),
    ([{**DEEPL_KEY, "scheme": "two words"}], "scheme 'two words' is one word"),
    ([DEEPL_KEY, DEEPL_KEY], "credentials names deepl more than once"),
])
def test_credentials_it_cannot_read_are_refused_with_the_cause(raw, cause) -> None:
    from motet_sdk.exec_config import declared_credentials

    with pytest.raises(ValueError, match=cause):
        declared_credentials({"credentials": raw})


def test_credentials_need_a_host_list_naming_their_host_and_a_declared_secret() -> None:
    from motet_sdk.exec_config import credential_problems, declared_credentials

    creds = declared_credentials({"credentials": [DEEPL_KEY]})
    listed = declared_network({"network": {"hosts": ["*.deepl.com"]}})
    assert credential_problems(creds, listed, secret_names=["deepl"]) == []
    assert credential_problems(creds, NetworkPolicy.open(), secret_names=["deepl"])[0].startswith(
        "credentials need network: {hosts: [...]}")
    assert credential_problems(creds, None, secret_names=["deepl"])[0].startswith("credentials need network")
    assert credential_problems(creds, declared_network({"network": {"hosts": ["api.geo.test"]}}),
                               secret_names=[]) == [
        "credential deepl: api.deepl.com is not one of network's hosts",
        "credential deepl: declare it under secrets: in manifest.yaml, so an admin can set its value"]


def test_a_version_that_adds_or_changes_a_credential_asks_again() -> None:
    from motet_sdk.exec_config import UpstreamCredential, adds_credentials

    deepl = UpstreamCredential.from_dict(DEEPL_KEY)
    assert adds_credentials((deepl,), ())
    assert adds_credentials((UpstreamCredential.from_dict({**DEEPL_KEY, "host": "api-free.deepl.com"}),), (deepl,))
    assert not adds_credentials((deepl,), (deepl,)) and not adds_credentials((), (deepl,))


def test_the_platform_lint_checks_credentials_against_the_manifest_and_the_catalog_records_them() -> None:
    from motet.core.bundles.bundle_lint import (
        _lint_exec_config_file, _lint_exec_credentials, _normalize_exec_config_block,
    )

    exec_yaml = ("network:\n  hosts: [api.deepl.com]\ncredentials:\n  - {name: deepl, host: api.deepl.com, "
                 "header: Authorization, scheme: DeepL-Auth-Key}\n")
    assert _lint_exec_config_file("config/exec.yaml", exec_yaml) == []
    refused = _lint_exec_config_file("config/exec.yaml", "credentials: [{name: deepl}]\n")
    assert refused and refused[0].severity == "error" and "host None" in refused[0].message
    files = {"config/exec.yaml": exec_yaml.encode(), "manifest.yaml": b"name: t\nsecrets:\n  - name: deepl\n"}
    assert _lint_exec_credentials(files) == []
    missing = _lint_exec_credentials({**files, "manifest.yaml": b"name: t\n"})
    assert [e.message for e in missing] == [
        "config/exec credential deepl: declare it under secrets: in manifest.yaml, so an admin can set its value"]
    assert _normalize_exec_config_block({"network": {"hosts": ["api.deepl.com"]}, "credentials": [DEEPL_KEY]})[
        "credentials"] == [DEEPL_KEY]


GITHUB = {"name": "github", "entry": "github", "from": "person"}
GITHUB_HOSTS = ["api.github.com", "uploads.github.com", "github.com", "codeload.github.com",
                "objects.githubusercontent.com"]


def _declared(exec_config):
    """``declared_credentials`` as the platform's lint calls it: with the proxy parts it knows."""
    from motet_sdk.exec_config import declared_credentials

    from motet.core.security.lockbox_services import proxy_parts

    return declared_credentials(exec_config, parts=proxy_parts(None))


def test_expanding_an_entry_credential_is_a_pure_function_of_what_is_written_and_the_part_given() -> None:
    from motet_sdk import exec_config
    from motet_sdk.entry_rules import ProxyPart
    from motet_sdk.exec_config import EntryCredential, declared_credentials

    from motet.core.security.lockbox_services import proxy_part

    github_part = proxy_part("github", None)

    # The parser holds no table: it knows only the parts its caller passes.
    assert not hasattr(exec_config, "PROXY_PARTS")
    with pytest.raises(ValueError, match="'github' is not a service a workspace can use a person's entry for$"):
        declared_credentials({"credentials": [GITHUB]})
    with pytest.raises(ValueError, match="for \\(one of: jira\\)"):
        declared_credentials({"credentials": [GITHUB]}, parts={"jira": github_part})
    # A bundle secret's upstream needs none.
    assert [c.name for c in declared_credentials({"credentials": [DEEPL_KEY]})] == ["deepl"]
    # A part the caller made up is what the credential expands to, whatever the SDK ships.
    jira = ProxyPart.from_dict({"entry": "jira", "hosts": ["acme.atlassian.net"], "rules": [
        {"host": "acme.atlassian.net", "header": "Authorization", "format": {"scheme": "Bearer"}}]})
    (named,) = declared_credentials({"credentials": [{"name": "tracker", "entry": "jira", "from": "person"}]},
                                    parts={"jira": jira, "github": github_part})
    assert (named.entry, named.hosts, named.rule_hosts) == ("jira", ("acme.atlassian.net",), ("acme.atlassian.net",))
    assert named.as_dict()["rules"] == [{"host": "acme.atlassian.net", "header": "Authorization",
                                         "format": {"scheme": "Bearer"}, "on": "always"}]
    # One credential and one part in, one credential out; the same two always give the same one.
    raw = {"name": "tracker", "entry": "jira", "from": "person", "access": "read"}
    assert EntryCredential.declared(raw, jira) == EntryCredential.declared(dict(raw), jira)
    assert EntryCredential.declared(raw, jira).part.rules == jira.rules
    # No part, or another entry's part, is refused.
    with pytest.raises(ValueError, match="'jira' is not a service"):
        EntryCredential.declared(raw, None)
    with pytest.raises(ValueError, match="it names the entry jira, and the proxy part given is the entry github's"):
        EntryCredential.declared(raw, github_part)


def test_a_credential_names_a_persons_entry_and_expands_from_its_services_proxy_part() -> None:
    from motet_sdk.exec_config import EntryCredential, UpstreamCredential

    from motet.core.security.lockbox_services import proxy_part

    deepl, github = _declared({"credentials": [DEEPL_KEY, {
        **GITHUB, "access": "read", "scopes_needed": ["repo", "read:org"],
        "description": " Your GitHub account, to read pull requests "}]})
    assert isinstance(deepl, UpstreamCredential) and deepl.intercept is False  # the flat form is unchanged
    assert isinstance(github, EntryCredential) and github.intercept is True and github.source == "person"
    assert (github.name, github.entry, github.access) == ("github", "github", "read")
    assert github.scopes_needed == ("repo", "read:org")
    assert github.description == "Your GitHub account, to read pull requests"
    # Where and how it is sent is the service's: its hosts, rules, placeholders and what read admits.
    part = proxy_part("github", None)
    assert list(github.hosts) == GITHUB_HOSTS
    assert github.rule_hosts == ("api.github.com", "uploads.github.com", "github.com")
    assert (github.part.rules, github.part.env, github.part.read) == (part.rules, part.env, part.read)
    assert github.describe() == ("api.github.com, uploads.github.com and github.com as each person, with their own "
                                 "github entry, to read")
    # A credential that names no level may write, as a bundle secret's upstream may.
    (default,) = _declared({"credentials": [GITHUB]})
    assert default.access == "write" and default.scopes_needed == () and default.description == ""
    assert default.describe().endswith("with their own github entry, to read and change")


@pytest.mark.parametrize("extra, cause", [
    ({"rules": []}, "rules cannot be written on a credential that names an entry"),
    ({"env": {"GH_TOKEN": "x"}}, "env cannot be written"),
    ({"intercept": True}, "intercept cannot be written"),
    ({"levels": {"read": []}}, "levels cannot be written"),
    ({"hosts": ["github.com"]}, "hosts cannot be written"),
    ({"host": "api.github.com", "header": "Authorization", "scheme": "token"}, "host, header, scheme cannot be written"),
    ({"delivery": "env"}, "never delivered inside the sandbox"),
    ({"value": "k"}, "credentials is a list"),
    ({"entry": "deepl"}, "'deepl' is not a service a workspace can use a person's entry for \\(one of: github, google_workspace\\)"),
    ({"entry": ""}, "entry names a Lockbox service by its id"),
    ({"from": "organization"}, "from must be person"),
    ({"from": None}, "from must be person"),
    ({"access": "admin"}, "access must be one of read, write"),
    ({"scopes_needed": "repo"}, "scopes_needed is a list"),
    ({"scopes_needed": ["repo", "repo"]}, "scopes_needed is a list"),
    ({"scopes_needed": ["two words"]}, "'two words' is not a scope"),
    ({"scopes_needed": [7]}, "7 is not a scope"),
    ({"description": "a\nb"}, "description is one line"),
    ({"description": "x" * 201}, "description is one line"),
    ({"name": "GitHub"}, "'GitHub' is not a credential name"),
])
def test_an_entry_credential_an_author_may_not_write_is_refused_with_the_cause(extra, cause) -> None:
    with pytest.raises(ValueError, match=cause):
        _declared({"credentials": [{**GITHUB, **extra}]})


def test_an_entry_is_named_by_one_credential() -> None:
    with pytest.raises(ValueError, match="credentials names the entry github more than once"):
        _declared({"credentials": [GITHUB, {**GITHUB, "name": "gh"}]})
    with pytest.raises(ValueError, match="credentials names github more than once"):
        _declared({"credentials": [GITHUB, {**DEEPL_KEY, "name": "github"}]})
    # A missing from is not person: nothing defaults to a person's entry.
    with pytest.raises(ValueError, match="from must be person"):
        _declared({"credentials": [{"name": "github", "entry": "github"}]})


def test_the_catalog_records_an_entry_credential_expanded_and_reads_it_back() -> None:
    from motet_sdk.entry_rules import ProxyPart
    from motet_sdk.exec_config import EntryCredential, credentials_from_list

    from motet.core.security.lockbox_services import proxy_part

    (github,) = _declared({"credentials": [{**GITHUB, "access": "read", "scopes_needed": ["repo"]}]})
    recorded = github.as_dict()
    assert set(recorded) == {"name", "entry", "from", "access", "scopes_needed", "description", "intercept", "hosts",
                             "rules", "env", "levels"}
    assert recorded["intercept"] is True and recorded["hosts"] == GITHUB_HOSTS and recorded["from"] == "person"
    assert recorded["rules"][2] == {"host": "github.com", "header": "Authorization",
                                    "format": {"basic_user": "x-access-token"}, "on": "always"}
    assert recorded["env"] == {"GH_TOKEN": "motet-placeholder-github"}
    assert recorded["levels"]["read"][1] == {"host": "api.github.com", "methods": ["POST"], "path": "/graphql",
                                             "graphql": "query"}
    assert credentials_from_list([DEEPL_KEY, recorded])[1] == github
    # What a screen and a tool answer show: whose entry, the level and the hosts, never the rules.
    assert github.summary() == {"name": "github", "entry": "github", "from": "person", "access": "read",
                                "scopes_needed": ["repo"], "description": "", "intercept": True, "hosts": GITHUB_HOSTS,
                                "rule_hosts": ["api.github.com", "uploads.github.com", "github.com"]}
    # The hosts it adds to a skill's own list are its service's that the list does not cover.
    assert github.added_hosts(NetworkPolicy("hosts", ())) == tuple(GITHUB_HOSTS)
    assert github.added_hosts(NetworkPolicy("hosts", ("pypi.org", "github.com", "*.github.com"))) == (
        "objects.githubusercontent.com",)
    assert github.added_hosts(NetworkPolicy.open()) == () and github.added_hosts(NetworkPolicy.none()) == ()
    # A recorded version keeps its own part when the service's changes in a later release.
    wider = ProxyPart.from_dict({**proxy_part("github", None).as_dict(), "hosts": [*GITHUB_HOSTS, "lfs.github.com"]})
    assert credentials_from_list([recorded])[0].hosts == tuple(GITHUB_HOSTS) != wider.hosts
    # The expanded form is the catalog's: an author's file with it is refused, and so is a record that is not one.
    with pytest.raises(ValueError, match="cannot be written"):
        _declared({"credentials": [recorded]})
    for broken, cause in (({**recorded, "intercept": False}, "recorded with intercept: true"),
                          ({k: v for k, v in recorded.items() if k != "rules"}, "between 1 and 8 rules"),
                          ({**recorded, "hosts": ["github.com"]}, "which its hosts do not list"),
                          ({**recorded, "env": {"GH_TOKEN": "ghp_real"}}, "not a placeholder"),
                          ({**recorded, "delivery": "env"}, "credentials is a list"),
                          ({**recorded, "from": "organization"}, "from must be person")):
        with pytest.raises(ValueError, match=cause):
            EntryCredential.from_dict(broken)


def test_a_skills_policy_is_its_own_hosts_and_each_entry_credentials() -> None:
    from motet_sdk.exec_config import credential_problems, credentialed_network

    exec_config = {"network": {"hosts": ["pypi.org", "github.com"]}, "credentials": [GITHUB, DEEPL_KEY]}
    creds, own = _declared(exec_config), declared_network(exec_config)
    assert own == NetworkPolicy("hosts", ("pypi.org", "github.com"))
    assert credentialed_network(own, creds).hosts == (
        "pypi.org", "github.com", "api.github.com", "uploads.github.com", "codeload.github.com",
        "objects.githubusercontent.com")
    # A bundle secret's upstream adds no host, and only a host list gains any.
    assert credentialed_network(own, creds[1:]) == own
    assert credentialed_network(NetworkPolicy.none(), creds) == NetworkPolicy.none()
    assert credentialed_network(NetworkPolicy.open(), creds) == NetworkPolicy.open()
    # The host list may be empty beside an entry credential, and only there.
    only_entry = {"network": {"hosts": []}, "credentials": [GITHUB]}
    assert declared_network(only_entry) == NetworkPolicy("hosts", ())
    assert declared_network(only_entry).describe() == "no host of its own"
    assert credential_problems(_declared(only_entry), declared_network(only_entry), secret_names=[]) == []
    with pytest.raises(ValueError, match="use network: none"):
        declared_network({"network": {"hosts": []}, "credentials": [DEEPL_KEY]})
    # An empty list reaches what none reaches, so it widens nothing; the catalog reads it only when asked to.
    assert not NetworkPolicy("hosts", ()).widens(NetworkPolicy.none())
    assert NetworkPolicy("hosts", ("pypi.org",)).widens(NetworkPolicy("hosts", ()))
    assert NetworkPolicy.from_dict({"mode": "hosts", "hosts": []}, allow_empty=True) == NetworkPolicy("hosts", ())
    with pytest.raises(ValueError):
        NetworkPolicy.from_dict({"mode": "hosts", "hosts": []})


def test_an_entry_credential_needs_a_host_list_and_no_declared_secret() -> None:
    from motet_sdk.exec_config import credential_problems

    (github,) = _declared({"credentials": [GITHUB]})
    for network in (None, NetworkPolicy.none(), NetworkPolicy.open()):
        (problem,) = credential_problems((github,), network, secret_names=[])
        assert problem.startswith("credentials need network: {hosts: [...]} (an empty list will do")
    # The value is each person's: no secret in the manifest, and its hosts are its service's, not network's.
    assert credential_problems((github,), NetworkPolicy("hosts", ("pypi.org",)), secret_names=[]) == []
    # The bundle's hosts and the credential's together stay within what a policy lists.
    many = NetworkPolicy("hosts", tuple(f"h{i}.example.com" for i in range(62)))
    assert credential_problems((github,), many, secret_names=[]) == [
        "network's hosts and the credentials' hosts together list 67; at most 64"]


def test_a_version_asks_again_when_an_entry_credential_reaches_or_may_do_more() -> None:
    from dataclasses import replace

    from motet_sdk.entry_rules import EntryRule, LevelMatcher
    from motet_sdk.exec_config import UpstreamCredential, adds_credentials

    def github(**extra):
        return _declared({"credentials": [{**GITHUB, **extra}]})[0]

    read, write = github(access="read"), github()
    assert adds_credentials((read,), ())                       # a new credential
    assert not adds_credentials((read,), (read,)) and not adds_credentials((write,), (write,))
    assert adds_credentials((write,), (read,))                 # read to write
    assert not adds_credentials((read,), (write,))             # write to read asks nobody
    # What it says of itself and the scopes it needs are not where it is sent.
    assert not adds_credentials((github(access="read", description="x", scopes_needed=["repo"]),), (read,))
    part = read.part
    rule = EntryRule(host="objects.githubusercontent.com", header="Authorization", scheme="token")
    matcher = LevelMatcher(host="uploads.github.com", methods=("GET",))
    for wider in (replace(part, hosts=(*part.hosts, "lfs.github.com")),   # a new host
                  replace(part, rules=(*part.rules, rule)),                # a new rule
                  replace(part, read=(*part.read, matcher))):             # read admits more
        assert adds_credentials((replace(read, part=wider),), (read,))
        assert not adds_credentials((read,), (replace(read, part=wider),))   # the other way is a narrowing
    # A rule that writes its header another way is a new rule, whichever version has it.
    changed = replace(read, part=replace(part, rules=(*part.rules[:2], replace(part.rules[2], scheme="token",
                                                                               basic_user=""))))
    assert adds_credentials((changed,), (read,)) and adds_credentials((read,), (changed,))
    assert not adds_credentials((replace(read, part=replace(part, env=(("GITHUB_TOKEN", "motet-placeholder-x"),))),),
                                (read,))                       # a placeholder is not a reach
    # A credential that stops being the bundle's secret, or starts being it, is a new one.
    flat = UpstreamCredential("github", "api.github.com", "Authorization", "token")
    assert adds_credentials((read,), (flat,)) and adds_credentials((flat,), (read,))
    assert adds_credentials((replace(read, name="gh"),), (read,))


def test_the_platform_lint_takes_an_entry_credential_and_the_catalog_records_it_expanded() -> None:
    from motet.core.bundles.bundle_lint import (
        _lint_exec_config_file, _lint_exec_credentials, _normalize_exec_config_block,
    )

    exec_yaml = ("base_image_stack: code\nnetwork:\n  hosts: []\ncredentials:\n  - name: github\n    entry: github\n"
                 "    from: person\n    access: read\n"
                 "    description: Your GitHub account, to read pull requests\n")
    assert _lint_exec_config_file("config/exec.yaml", exec_yaml) == []
    # No secrets: line is needed: the value is each person's.
    assert _lint_exec_credentials({"config/exec.yaml": exec_yaml.encode(), "manifest.yaml": b"name: t\n"}) == []
    for written, cause in (("    hosts: [github.com]\n", "hosts cannot be written"),
                           ("    intercept: true\n", "intercept cannot be written"),
                           ("    delivery: env\n", "never delivered inside the sandbox")):
        refused = _lint_exec_config_file("config/exec.yaml", exec_yaml + written)
        assert [e.severity for e in refused] == ["error"] and cause in refused[0].message
    refused = _lint_exec_config_file("config/exec.yaml", exec_yaml.replace("entry: github", "entry: jira"))
    assert "'jira' is not a service a workspace can use a person's entry for" in refused[0].message
    refused = _lint_exec_config_file("config/exec.yaml", exec_yaml.replace("from: person", "from: organization"))
    assert "from must be person" in refused[0].message
    for network in ("network: open\n", "network: none\n", ""):
        files = {"config/exec.yaml": exec_yaml.replace("network:\n  hosts: []\n", network).encode(),
                 "manifest.yaml": b"name: t\n"}
        assert [e.message.split(" (")[0] for e in _lint_exec_credentials(files)] == [
            "config/exec credentials need network: {hosts: [...]}"]
    import yaml

    recorded = _normalize_exec_config_block(yaml.safe_load(exec_yaml))
    assert recorded["network"] == {"mode": "hosts", "hosts": []}
    (github,) = recorded["credentials"]
    assert (github["entry"], github["from"], github["access"], github["intercept"]) == ("github", "person", "read", True)
    assert github["hosts"] == GITHUB_HOSTS and len(github["rules"]) == 3 and github["levels"]["read"]
    assert github["scopes_needed"] == [] and github["description"] == "Your GitHub account, to read pull requests"


def _scope_lint(entry: str, *scopes: str) -> list:
    from motet.core.bundles.bundle_lint import _lint_exec_credentials

    needed = "".join(f"      - {scope}\n" for scope in scopes)
    exec_yaml = (f"network:\n  hosts: []\ncredentials:\n  - name: account\n    entry: {entry}\n    from: person\n"
                 f"    scopes_needed:\n{needed}")
    return _lint_exec_credentials({"config/exec.yaml": exec_yaml.encode(), "manifest.yaml": b"name: t\n"})


def test_lint_refuses_scopes_on_a_service_whose_token_and_sign_in_have_none() -> None:
    # GitHub takes a token or a GitHub App's sign-in, which asks for no scopes: there is nothing to need.
    [found] = _scope_lint("github", "repo")
    assert found.severity == "error" and found.file == "config/exec.yaml"
    assert found.message == ("config/exec credential account: GitHub has no scopes to need: a token has none, "
                             "and its sign-in asks for none. Remove scopes_needed.")


def test_lint_tells_the_author_when_the_sign_in_does_not_offer_a_scope_and_lets_the_version_publish() -> None:
    drive, chat = "https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/chat.spaces"
    assert _scope_lint("google_workspace", drive) == []
    [found] = _scope_lint("google_workspace", drive, chat)
    assert found.severity == "warning"
    assert f"the Google Workspace sign-in does not offer {chat}." in found.message
    assert drive not in found.message and "each person's card says the sign-in does not offer it" in found.message


def test_the_platform_lint_takes_a_skills_bundle_that_names_a_persons_google_sign_in() -> None:
    import yaml

    from motet.core.bundles.bundle_lint import (
        _lint_exec_config_file, _lint_exec_credentials, _normalize_exec_config_block,
    )
    from motet_sdk.exec_config import NetworkPolicy, credentialed_network, credentials_from_list

    exec_yaml = ("base_image_stack: code\nnetwork:\n  hosts: []\ncredentials:\n  - name: google\n"
                 "    entry: google_workspace\n    from: person\n    access: read\n"
                 "    scopes_needed: ['https://www.googleapis.com/auth/drive']\n")
    assert _lint_exec_config_file("config/exec.yaml", exec_yaml) == []
    assert _lint_exec_credentials({"config/exec.yaml": exec_yaml.encode(), "manifest.yaml": b"name: t\n"}) == []
    refused = _lint_exec_config_file("config/exec.yaml", exec_yaml + "    hosts: ['*.example.com']\n")
    assert "hosts cannot be written" in refused[0].message
    recorded = _normalize_exec_config_block(yaml.safe_load(exec_yaml))
    (google,) = recorded["credentials"]
    assert (google["entry"], google["access"], google["intercept"], google["hosts"]) == (
        "google_workspace", "read", True, ["*.googleapis.com"])
    assert google["rules"][0]["on"] == "placeholder"
    assert google["levels"]["read"][0]["not_headers"] == ["x-http-method-override"]
    # What the catalog recorded reads back whole, and the skill's policy gains the service's hosts.
    (read_back,) = credentials_from_list([google])
    assert read_back.part.read[0].not_headers == ("x-http-method-override",) and read_back.part.rules[0].on == "placeholder"
    assert credentialed_network(NetworkPolicy("hosts", ()), [read_back]).hosts == ("*.googleapis.com",)
    assert read_back.describe() == "*.googleapis.com as each person, with their own google_workspace entry, to read"


PG = {"name": "db_password", "delivery": "env", "env": "PGPASSWORD"}
SA = {"name": "gcp_sa", "delivery": "file", "path_env": "GOOGLE_APPLICATION_CREDENTIALS",
      "description": "The service account the reports read BigQuery as"}


def test_a_bundle_secret_may_be_delivered_in_a_variable_or_a_file() -> None:
    from motet_sdk.exec_config import DeliveredCredential, credentials_from_list, declared_credentials

    pg, sa = declared_credentials({"credentials": [PG, SA]})
    assert pg == DeliveredCredential("db_password", "env", "PGPASSWORD")
    assert (sa.delivery, sa.env, sa.description) == ("file", "GOOGLE_APPLICATION_CREDENTIALS", SA["description"])
    # The catalog records what the author wrote, and reads it back.
    assert pg.as_dict() == {**PG, "description": ""} and sa.as_dict() == SA
    assert credentials_from_list([pg.as_dict(), sa.as_dict()]) == (pg, sa)
    # A screen says the scripts receive it, and how.
    assert sa.summary()["receives_secret"] is True
    assert pg.describe() == "the secret db_password in $PGPASSWORD, for each command"
    assert sa.describe() == ("the secret gcp_sa as a file whose path is in $GOOGLE_APPLICATION_CREDENTIALS, "
                             "for each command")


@pytest.mark.parametrize("row, cause", [
    ({**PG, "delivery": "socket"}, "delivery is env or file"),
    ({"name": "db_password", "delivery": "env"}, "name the variable its scripts read (env: PGPASSWORD)"),
    ({"name": "gcp_sa", "delivery": "file", "env": "X_FILE"}, "takes name, path_env and description; not env"),
    ({**PG, "env": "pgpassword"}, "is not an environment variable name"),
    ({**PG, "env": "HTTPS_PROXY"}, "set by the workspace itself"),
    ({**PG, "env": "SSL_CERT_FILE"}, "set by the workspace itself"),
    ({**PG, "env": "MOTET_UPSTREAM_DB"}, "set by the workspace itself"),
    ({**PG, "env": "LD_PRELOAD"}, "set by the workspace itself"),
    ({**PG, "env": "NODE_OPTIONS"}, "set by the workspace itself"),
    ({**PG, "host": "db.example.com"}, "not host"),
    ({**PG, "description": "two\nlines"}, "description is one line"),
    ({**PG, "from": "person"}, "a person's entry is never delivered inside the sandbox"),
])
def test_a_delivered_secret_an_author_cannot_write_is_refused_with_the_cause(row, cause) -> None:
    from motet_sdk.exec_config import declared_credentials

    with pytest.raises(ValueError, match=re.escape(cause)):
        declared_credentials({"credentials": [row]})


def test_a_persons_entry_is_never_delivered_inside_the_sandbox() -> None:
    from motet_sdk.exec_config import credentials_from_list

    for delivery in ("env", "file"):
        with pytest.raises(ValueError, match="a person's entry is never delivered inside the sandbox"):
            _declared({"network": {"hosts": []}, "credentials": [{**GITHUB, "delivery": delivery, "env": "GH_TOKEN"}]})
        # Nor read back from a record that says so.
        with pytest.raises(ValueError):
            credentials_from_list([{**GITHUB, "delivery": delivery}])


def test_a_delivered_secret_names_a_declared_secret_and_needs_no_host_list() -> None:
    from motet_sdk.exec_config import credential_problems, declared_credentials

    creds = declared_credentials({"credentials": [PG, SA]})
    for network in (None, NetworkPolicy.none(), NetworkPolicy.open(), NetworkPolicy("hosts", ("db.example.com",))):
        assert credential_problems(creds, network, secret_names=["db_password", "gcp_sa"]) == []
    assert credential_problems(creds, None, secret_names=["db_password"]) == [
        "credential gcp_sa: declare it under secrets: in manifest.yaml, so an admin can set its value"]
    # Beside a header credential, the host list is still the header's rule.
    mixed = declared_credentials({"credentials": [PG, DEEPL_KEY]})
    assert "proxy that adds the header" in credential_problems(mixed, None, secret_names=["db_password", "deepl"])[0]
    twice = declared_credentials({"credentials": [PG, {**SA, "path_env": "PGPASSWORD"}]})
    assert credential_problems(twice, None, secret_names=["db_password", "gcp_sa"]) == [
        "credentials deliver more than one secret in PGPASSWORD; one variable each"]


def test_a_version_that_delivers_a_secret_it_sent_as_a_header_asks_again() -> None:
    from motet_sdk.exec_config import adds_credentials, declared_credentials

    (header,) = declared_credentials({"credentials": [{**DEEPL_KEY, "name": "db_password"}]})
    (pg,) = declared_credentials({"credentials": [PG]})
    (sa,) = declared_credentials({"credentials": [{**SA, "name": "db_password"}]})
    assert adds_credentials([pg], []) is True  # a new one
    assert adds_credentials([pg], [header]) is True  # the scripts now receive what only the proxy held
    assert adds_credentials([sa], [pg]) is False  # a file for a variable: they received it already
    (renamed,) = declared_credentials({"credentials": [{**PG, "env": "DB_PASS"}]})
    assert adds_credentials([renamed], [pg]) is False  # another variable: the same secret, received as before


def test_the_platform_lint_flags_a_delivered_secret_and_the_catalog_records_it() -> None:
    import yaml

    from motet.core.bundles.bundle_lint import (
        _lint_exec_config_file, _lint_exec_credentials, _normalize_exec_config_block,
    )

    exec_yaml = ("base_image_stack: code\ncredentials:\n  - name: gcp_sa\n    delivery: file\n"
                 "    path_env: GOOGLE_APPLICATION_CREDENTIALS\n")
    manifest = b"name: t\nsecrets:\n  - name: gcp_sa\n"
    assert _lint_exec_config_file("config/exec.yaml", exec_yaml) == []
    (flag,) = _lint_exec_credentials({"config/exec.yaml": exec_yaml.encode(), "manifest.yaml": manifest})
    assert flag.severity == "warning"  # it publishes, flagged
    assert "gives its scripts the secret gcp_sa (in $GOOGLE_APPLICATION_CREDENTIALS)" in flag.message
    assert "the install screen says they receive it" in flag.message
    undeclared = _lint_exec_credentials({"config/exec.yaml": exec_yaml.encode(), "manifest.yaml": b"name: t\n"})
    assert [e.severity for e in undeclared] == ["error", "warning"] and "declare it under secrets" in undeclared[0].message
    assert _normalize_exec_config_block(yaml.safe_load(exec_yaml))["credentials"] == [
        {"name": "gcp_sa", "delivery": "file", "path_env": "GOOGLE_APPLICATION_CREDENTIALS", "description": ""}]
    # On a credential that names a person's entry it is an error, not a flag.
    refused = _lint_exec_config_file(
        "config/exec.yaml", "base_image_stack: code\nnetwork:\n  hosts: []\ncredentials:\n  - name: github\n"
        "    entry: github\n    from: person\n    delivery: env\n")
    assert [e.severity for e in refused] == ["error"] and "never delivered inside the sandbox" in refused[0].message


def test_a_delivered_secret_is_shown_with_its_text_and_flag_on_the_network_view() -> None:
    from motet.core.bundles.exec_approval import network_view
    from motet_sdk.exec_config import declared_credentials

    view = network_view(NetworkPolicy.none(), declared_credentials({"credentials": [SA]}))
    (row,) = view["credentials"]
    assert row["receives_secret"] is True and row["delivery"] == "file"
    assert row["text"].startswith("the secret gcp_sa as a file")
