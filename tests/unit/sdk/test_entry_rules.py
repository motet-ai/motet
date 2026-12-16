"""
Motet - Entry Rule Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Where a Lockbox entry may be used from a workspace, and what each
    access level admits. The ``github`` proxy part names its hosts, its
    header rules and its placeholder; ``read`` admits a REST read, a
    GraphQL query, a clone and a fetch, and refuses a push, a REST write,
    a mutation and a GraphQL document on a GET; ``write`` admits all. The
    GraphQL check answers ``query`` only for the one operation the server
    will run, and refuses everything it is unsure of. A part survives the
    form a catalog records, and one that is malformed is refused with the
    cause.

Dependencies:
    - motet_sdk.entry_rules

Usage:
    pytest tests/unit/sdk/test_entry_rules.py -q
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet_sdk import entry_rules
from motet_sdk.entry_rules import (
    ACCESS_LEVELS, ACCESS_READ, ACCESS_WRITE, MAX_GRAPHQL_BYTES, PLACEHOLDER_PREFIX, EntryRule,
    LevelMatcher, ProxyPart, classify_graphql, host_matches, level_refusal, path_matches,
)

from motet.core.security.lockbox_services import proxy_part, proxy_parts

pytestmark = pytest.mark.unit

GITHUB = proxy_part("github", None)
assert GITHUB is not None


def _body(query: str, **more: object) -> bytes:
    return json.dumps({"query": query, **more}).encode("utf-8")


QUERY = classify_graphql(_body("query { viewer { login } }"))
MUTATION = classify_graphql(_body("mutation { addStar(input: {starrableId: 1}) { clientMutationId } }"))


def test_the_github_part_names_its_hosts_rules_and_placeholder() -> None:
    # The part is the platform's data, read from its Lockbox templates: the SDK holds the form and no service.
    assert not hasattr(entry_rules, "PROXY_PARTS") and not hasattr(entry_rules, "proxy_part")
    assert set(proxy_parts(None)) == {"github", "google_workspace"} and proxy_part("linear", None) is None and proxy_part("", None) is None
    assert GITHUB.hosts == ("api.github.com", "uploads.github.com", "github.com", "codeload.github.com",
                            "objects.githubusercontent.com")
    assert [rule.host for rule in GITHUB.rules] == ["api.github.com", "uploads.github.com", "github.com"]
    assert dict(GITHUB.env) == {"GH_TOKEN": "motet-placeholder-github"}
    assert GITHUB.reaches == "`gh` and `git` to github.com"
    # The REST and GraphQL API takes the token as it is; git's smart HTTP takes it as a Basic password.
    assert GITHUB.rule_for("api.github.com").header_value("T0KEN") == "token T0KEN"
    basic = GITHUB.rule_for("github.com").header_value("T0KEN")
    assert basic == "Basic " + base64.b64encode(b"x-access-token:T0KEN").decode()
    # A signed download host carries no credential: it is a host the policy admits, never a rule.
    assert GITHUB.rule_for("codeload.github.com") is None
    assert GITHUB.rule_for("objects.githubusercontent.com") is None
    assert GITHUB.rule_for("gist.github.com") is None and GITHUB.rule_for("evilgithub.com") is None
    assert ACCESS_LEVELS == (ACCESS_READ, ACCESS_WRITE)


def _read(host: str, method: str, path: str, query: str = "", verdict: Any = None) -> Optional[str]:
    return level_refusal(GITHUB, ACCESS_READ, host, method, path, query, verdict)


READS: List[Tuple[str, Tuple[Any, ...]]] = [
    ("a REST read", ("api.github.com", "GET", "/user")),
    ("a REST read with a query string", ("api.github.com", "GET", "/repos/acme/site/pulls", "state=open")),
    ("a HEAD", ("api.github.com", "HEAD", "/repos/acme/site")),
    ("a GraphQL query", ("api.github.com", "POST", "/graphql", "", QUERY)),
    ("a clone's ref advertisement", ("github.com", "GET", "/acme/site.git/info/refs", "service=git-upload-pack")),
    ("a clone's pack", ("github.com", "POST", "/acme/site.git/git-upload-pack")),
]
WRITES: List[Tuple[str, Tuple[Any, ...], str]] = [
    ("a REST write", ("api.github.com", "DELETE", "/repos/acme/site"), "DELETE /repos/acme/site is not a read"),
    ("a REST post", ("api.github.com", "POST", "/repos/acme/site/issues"), "is not a read"),
    ("a mutation", ("api.github.com", "POST", "/graphql", "", MUTATION), "the operation is a mutation"),
    ("a GraphQL body that was not read", ("api.github.com", "POST", "/graphql"), "the GraphQL body was not read"),
    # A document can ride a GET's query string, where no body check sees it.
    ("a GraphQL document on a GET", ("api.github.com", "GET", "/graphql", "query=mutation%7Bx%7D"), "is not a read"),
    ("a push's ref advertisement", ("github.com", "GET", "/acme/site.git/info/refs", "service=git-receive-pack"),
     "is not a read"),
    ("a ref advertisement that names two services",
     ("github.com", "GET", "/acme/site.git/info/refs", "service=git-upload-pack&service=git-receive-pack"), "is not a read"),
    ("a push's pack", ("github.com", "POST", "/acme/site.git/git-receive-pack"), "is not a read"),
    ("an upload", ("uploads.github.com", "POST", "/repos/acme/site/releases/1/assets"), "is not a read"),
    ("a path one segment deeper", ("github.com", "POST", "/acme/site.git/x/git-upload-pack"), "is not a read"),
]


@pytest.mark.parametrize("name, request_", READS, ids=[name for name, _ in READS])
def test_read_admits_a_read(name: str, request_: Tuple[Any, ...]) -> None:
    assert _read(*request_) is None, name


@pytest.mark.parametrize("name, request_, why", WRITES, ids=[name for name, _, _ in WRITES])
def test_read_refuses_a_write_and_write_admits_it(name: str, request_: Tuple[Any, ...], why: str) -> None:
    refusal = _read(*request_)
    assert refusal is not None and why in refusal, name
    host, method, path = request_[:3]
    query = request_[3] if len(request_) > 3 else ""
    assert level_refusal(GITHUB, ACCESS_WRITE, host, method, path, query, None) is None


def test_a_level_the_part_does_not_know_admits_nothing() -> None:
    assert level_refusal(GITHUB, "admin", "api.github.com", "GET", "/user", "", None) == "'admin' is not an access level"
    assert level_refusal(GITHUB, "", "api.github.com", "GET", "/user", "", None) is not None


def test_only_a_request_decided_by_its_graphql_body_is_held_whole() -> None:
    assert GITHUB.needs_body("api.github.com", "POST", "/graphql", "")
    assert not GITHUB.needs_body("api.github.com", "GET", "/graphql", "")
    assert not GITHUB.needs_body("github.com", "POST", "/acme/site.git/git-upload-pack", "")
    assert not GITHUB.needs_body("api.github.com", "POST", "/repos/acme/site/issues", "")


ALLOWED: List[Tuple[str, bytes]] = [
    ("shorthand query", _body("{ viewer { login } }")),
    ("anonymous query keyword", _body("query { viewer { login } }")),
    ("named query with variables", _body(
        "query PullRequestList($owner: String!, $repo: String!, $limit: Int = 30) {"
        " repository(owner: $owner, name: $repo) { pullRequests(first: $limit) { nodes { number title } } } }",
        variables={"owner": "acme", "repo": "private"})),
    ("query with a fragment before it", _body(
        "fragment pr on PullRequest { number title } query Q { viewer { pullRequests(first: 1) { nodes { ...pr } } } }")),
    ("query with an input-object default", _body(
        'query Q($f: IssueFilters = {states: [OPEN], labels: ["a}b"]}) { viewer { issues(filterBy: $f) { totalCount } } }')),
    ("query with comments and a BOM", _body(
        "﻿# mutation { deleteRepo }\nquery Q { viewer { login } } # mutation")),
    ("query whose string mentions mutation", _body(
        'query Q { search(query: "mutation { x }", type: ISSUE, first: 1) { issueCount } }')),
    ("query with a block string", _body(
        'query Q { search(query: """mutation { "x" }""", type: ISSUE, first: 1) { issueCount } }')),
    ("query with a directive", _body(
        "query Q($full: Boolean!) { viewer { login email @include(if: $full) } }", variables={"full": True})),
    ("two queries, one chosen by name", _body(
        "query A { viewer { login } } query B { viewer { id } }", operationName="B")),
    ("a query chosen beside a mutation", _body(
        "query A { viewer { login } } mutation M { addStar(input: {starrableId: 1}) { clientMutationId } }",
        operationName="A")),
]
REFUSED: List[Tuple[str, bytes]] = [
    ("mutation", _body("mutation { addStar(input: {starrableId: \"x\"}) { clientMutationId } }")),
    ("named mutation with variables", _body(
        "mutation PullRequestCreate($input: CreatePullRequestInput!) { createPullRequest(input: $input)"
        " { pullRequest { url } } }", variables={"input": {}})),
    ("subscription", _body("subscription { x }")),
    ("a mutation chosen beside a query", _body(
        "query A { viewer { login } } mutation M { addStar(input: {starrableId: 1}) { clientMutationId } }",
        operationName="M")),
    ("query and mutation, no operationName", _body(
        "query A { viewer { login } } mutation M { addStar(input: {starrableId: 1}) { clientMutationId } }")),
    ("operationName that names nothing", _body("query A { viewer { login } }", operationName="Z")),
    ("two operations sharing a name", _body(
        "query A { viewer { login } } mutation A { addStar(input: {starrableId: 1}) { clientMutationId } }",
        operationName="A")),
    ("a batch", json.dumps([{"query": "{ viewer { login } }"}, {"query": "mutation { x }"}]).encode()),
    ("a repeated query key", b'{"query": "{ viewer { login } }", "query": "mutation { x }"}'),
    ("a repeated key by escape", b'{"query": "{ viewer { login } }", "\\u0071uery": "mutation { x }"}'),
    ("a repeated operationName", b'{"query": "query A { a } mutation B { b }", "operationName": "A", "operationName": "B"}'),
    ("operationName not text", _body("query A { viewer { login } }", operationName=["A"])),
    ("no query", json.dumps({"variables": {}}).encode()),
    ("query not text", json.dumps({"query": {"a": 1}}).encode()),
    ("empty query", _body("   ")),
    ("only a fragment", _body("fragment f on User { login }")),
    ("a schema definition", _body("type Query { a: Int }")),
    ("unbalanced braces", _body("query { viewer { login }")),
    ("an unclosed string", _body('query { search(query: "abc) { issueCount } }')),
    ("mutation hidden after a comment trick", _body("query Q { viewer { login } }\n#\rmutation M { x }")),
    ("mutation behind a keyword in other case", _body("MUTATION { x }")),
    ("not JSON", b"query { viewer { login } }"),
    ("not UTF-8", b'{"query": "\xff"}'),
    ("over the size cap", _body("{ viewer { login } } #" + "x" * MAX_GRAPHQL_BYTES)),
]


@pytest.mark.parametrize("name, body", ALLOWED, ids=[name for name, _ in ALLOWED])
def test_a_graphql_query_is_admitted(name: str, body: bytes) -> None:
    verdict = classify_graphql(body)
    assert verdict.allowed and verdict.operation == "query", f"{name}: refused ({verdict.reason})"


@pytest.mark.parametrize("name, body", REFUSED, ids=[name for name, _ in REFUSED])
def test_everything_the_graphql_check_is_unsure_of_is_refused(name: str, body: bytes) -> None:
    verdict = classify_graphql(body)
    assert not verdict.allowed and verdict.reason, f"{name}: allowed as a {verdict.operation}"


def test_a_part_survives_the_form_a_catalog_records() -> None:
    recorded = GITHUB.as_dict()
    assert ProxyPart.from_dict(json.loads(json.dumps(recorded))) == GITHUB
    assert recorded["rules"][2] == {"host": "github.com", "header": "Authorization",
                                    "format": {"basic_user": "x-access-token"}, "on": "always"}
    assert recorded["levels"]["read"][2] == {"host": "github.com", "methods": ["GET"], "path": "/*/*/info/refs",
                                             "query": {"service": "git-upload-pack"}}


def _part(**changes: Any) -> Dict[str, Any]:
    return {**GITHUB.as_dict(), **changes}


@pytest.mark.parametrize("raw, why", [
    ("github", "a proxy part is a mapping"),
    (_part(entry=""), "names its entry"),
    (_part(rules=[]), "between 1 and 8 rules"),
    (_part(rules=[{"host": "api.github.com", "header": "Authorization", "format": {"scheme": "token"}}] * 9),
     "between 1 and 8 rules"),
    (_part(rules=[{"host": "api.example.com", "header": "Authorization", "format": "raw"}]),
     "a rule for api.example.com, which its hosts do not list"),
    (_part(rules=[{"host": "api.github.com", "header": "Authorization", "format": {"bearer": True}}]),
     "a format that is not"),
    (_part(rules=[{"host": "api.github.com", "header": "Authorization", "format": "raw", "on": "sometimes"}]),
     "sets its header on 'sometimes'"),
    (_part(rules=[{"host": "api.github.com"}]), "names a host and a header"),
    (_part(env={"GH_TOKEN": "ghp_realtokenrealtokenrealtoken"}), "something that is not a placeholder"),
    (_part(levels={"read": [], "admin": []}), "a level other than read"),
    (_part(levels={"read": [{"host": "api.github.com", "methods": []}]}), "names a host and its methods"),
    (_part(levels={"read": [{"host": "api.github.com", "methods": ["POST"], "graphql": "mutation"}]}),
     "only query is a read"),
])
def test_a_malformed_part_is_refused_with_the_cause(raw: Any, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        ProxyPart.from_dict(raw)


def test_host_and_path_patterns() -> None:
    assert host_matches("api.github.com", "API.GitHub.com.") and not host_matches("api.github.com", "xapi.github.com")
    assert host_matches("*.googleapis.com", "sheets.googleapis.com")
    assert not host_matches("*.googleapis.com", "googleapis.com") and not host_matches("", "")
    # The star is one label, as it is in the certificate the proxy presents for the pattern.
    assert not host_matches("*.googleapis.com", "bucket.storage.googleapis.com")
    assert not host_matches("*.googleapis.com", "evilgoogleapis.com")
    assert path_matches("/*/*/info/refs", "/acme/site.git/info/refs")
    assert not path_matches("/*/*/info/refs", "/acme/info/refs") and not path_matches("/*/*/info/refs", "/a/b/c/info/refs")
    rule = EntryRule.from_dict({"host": "API.Example.com", "header": "X-Key", "format": "raw", "on": "placeholder"})
    assert (rule.host, rule.header_value("v"), rule.on) == ("api.example.com", "v", "placeholder")
    matcher = LevelMatcher.from_dict({"host": "api.example.com", "methods": ["get"]})
    assert matcher.admits_head("api.example.com", "GET", "/anything", "") and not matcher.admits_head(
        "api.example.com", "POST", "/anything", "")
    assert PLACEHOLDER_PREFIX == "motet-placeholder-"


@pytest.mark.parametrize("host", ["*.com", "*", "*.", "a.*.example.com", "*.*.example.com", "api*.example.com"])
def test_a_host_pattern_is_a_name_or_one_star_over_at_least_two_labels(host: str) -> None:
    with pytest.raises(ValueError, match="not a host"):
        EntryRule.from_dict({"host": host, "header": "Authorization"})
    with pytest.raises(ValueError, match="not a host"):
        LevelMatcher.from_dict({"host": host, "methods": ["GET"]})
    with pytest.raises(ValueError, match="not a host"):
        ProxyPart.from_dict({"entry": "x", "hosts": [host], "rules": [{"host": "api.example.com", "header": "A"}]})


def test_a_matcher_refuses_a_request_that_sends_a_header_it_names() -> None:
    raw = {"host": "*.example.com", "methods": ["GET"], "not_headers": ["X-HTTP-Method-Override"]}
    matcher = LevelMatcher.from_dict(raw)
    assert matcher.not_headers == ("x-http-method-override",)
    assert LevelMatcher.from_dict(matcher.as_dict()) == matcher
    assert matcher.admits_head("a.example.com", "GET", "/x", "", ["Accept", "Authorization"])
    assert not matcher.admits_head("a.example.com", "GET", "/x", "", ["x-http-METHOD-override"])
    # A check that was not told the headers cannot say the request sends none of them.
    assert not matcher.admits_head("a.example.com", "GET", "/x", "")
    part = ProxyPart.from_dict({"entry": "x", "hosts": ["*.example.com"], "levels": {"read": [raw]},
                                "rules": [{"host": "*.example.com", "header": "Authorization"}]})
    assert level_refusal(part, "read", "a.example.com", "GET", "/x", "", None, ["Accept"]) is None
    assert level_refusal(part, "read", "a.example.com", "GET", "/x", "", None, ["X-HTTP-Method-Override"])
    assert level_refusal(part, "read", "a.example.com", "GET", "/x", "", None)
    assert level_refusal(part, "write", "a.example.com", "GET", "/x", "", None, ["X-HTTP-Method-Override"]) is None
    with pytest.raises(ValueError, match="not_headers"):
        LevelMatcher.from_dict({**raw, "not_headers": "X-HTTP-Method-Override"})


def test_a_matcher_with_no_not_headers_is_written_as_it_always_was() -> None:
    assert LevelMatcher.from_dict({"host": "api.example.com", "methods": ["GET"]}).as_dict() == {
        "host": "api.example.com", "methods": ["GET"]}
