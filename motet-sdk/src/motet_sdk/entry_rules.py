"""
Motet SDK - Where a Lockbox entry may be used from a workspace, and what each access level admits

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    Code that runs in a workspace (the agent's own, a skill's scripts)
    never holds a person's credential. The workspace's egress proxy adds
    it: for the hosts a service's **proxy part** names, the proxy ends the
    TLS itself, sets the service's header on each request and sends it on.
    This module is the form of that proxy part, and the one check of an
    access level. It holds no service's part: a part is the platform's
    data, sent with each request to the proxy that applies it.

    A proxy part (``ProxyPart``) belongs to one Lockbox entry id
    (``github``) and says:

    - ``hosts``: every host the service needs, the ones that carry the
      credential and the ones it redirects to with none;
    - ``rules``: for each credentialed host, the header and its format
      (``scheme``: ``token <value>``; ``basic_user``: ``Basic
      base64(user:<value>)``; neither: the value as it is), and whether
      the header is set on every request (``always``) or only on one that
      carried the placeholder (``placeholder``);
    - ``env``: placeholder values a CLI has to see before it sends
      anything (``GH_TOKEN=motet-placeholder-github``). A placeholder is
      not a secret;
    - ``levels``: what the ``read`` access level admits, as matchers. A
      use has one of two levels, ``read`` and ``write``; ``write`` admits
      everything a rule's host takes.

    ``level_refusal`` judges one request against a level. A matcher looks
    at the host, the method, the path, the query and the names of the
    request's headers: ``not_headers`` lists headers that change what a
    request does, so a request that sends one is not admitted. A matcher with
    ``graphql: query`` also needs the body: reads and writes to a GraphQL
    endpoint share one method and one path, so ``classify_graphql`` reads
    the request's JSON body and admits it only when the one operation the
    server will run is a query. That check is strict: a batch, a repeated
    key, a document it cannot lex, several operations with no
    ``operationName`` and a body over 1 MiB are all refused.

Dependencies:
    - json, base64, fnmatch, urllib.parse, dataclasses: the standard library only, since a
      Docker workspace's gate runs it from files copied flat, with no package installed

Usage:
    from motet_sdk.entry_rules import ACCESS_READ, ProxyPart, classify_graphql, level_refusal

    github = ProxyPart.from_dict(part)   # a part as a request carries it (``as_dict``)
    github.rule_for("api.github.com").header_value("ghp_...")       # "token ghp_..."
    github.needs_body("api.github.com", "POST", "/graphql", "")     # True: the level is in the body
    level_refusal(github, ACCESS_READ, "github.com", "POST", "/acme/site/git-receive-pack", "", None)
    # "POST /acme/site/git-receive-pack is not a read"
    classify_graphql(b'{"query": "query { viewer { login } }"}').allowed   # True

Notes:
    - A host pattern is a name or ``*.`` and a name with at least two
      labels. The star stands for exactly one label, as it does in a
      certificate: ``*.googleapis.com`` matches ``gmail.googleapis.com``
      and neither ``googleapis.com`` nor ``a.b.googleapis.com``. A path
      pattern matches segment by segment and ``*`` never spans a slash.
    - A matcher with ``not_headers`` admits nothing when it is not told
      the request's header names.
    - ``ProxyPart.as_dict`` and ``from_dict`` are the form a part is sent
      in with a request, from the worker to the workspace's proxy.
    - Nothing here holds, logs or formats a value except
      ``EntryRule.header_value``, which the proxy calls as it writes the
      header.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

ACCESS_READ = "read"
ACCESS_WRITE = "write"
#: The access levels of a use, narrowest first. A use that names none is ``read``.
ACCESS_LEVELS: Tuple[str, ...] = (ACCESS_READ, ACCESS_WRITE)

#: Every placeholder handed to a client starts with this, so one in a log line is recognizably not a secret.
PLACEHOLDER_PREFIX = "motet-placeholder-"

ON_ALWAYS = "always"
ON_PLACEHOLDER = "placeholder"
#: When a rule sets its header: on every request to its host, or only on one that carried the placeholder.
RULE_ON: Tuple[str, ...] = (ON_ALWAYS, ON_PLACEHOLDER)

#: The largest body a level check holds whole (a GraphQL request).
MAX_GRAPHQL_BYTES = 1024 * 1024
MAX_RULES = 8
_OPERATION_KEYWORDS = ("query", "mutation", "subscription")
_IGNORED = " \t\r\n,﻿"
_NAME_START = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_"
_NAME_REST = _NAME_START + "0123456789"


def host_matches(pattern: str, host: str) -> bool:
    """Whether ``host`` is ``pattern``, or one label under it for a ``*.`` pattern."""
    host = (host or "").lower().rstrip(".")
    pattern = (pattern or "").lower()
    if pattern.startswith("*."):
        label, _dot, rest = host.partition(".")
        return bool(label) and rest == pattern[2:]
    return bool(pattern) and host == pattern


def _host_pattern(raw: Any, what: str) -> str:
    """``raw`` as a host pattern: a name, or ``*.`` and a name with at least two labels; ``ValueError`` otherwise."""
    host = str(raw or "").strip().lower()
    bare = host[2:] if host.startswith("*.") else host
    if not bare or "*" in bare or (bare != host and "." not in bare):
        raise ValueError(f"{what} names {host!r}, which is not a host or *. and a name with at least two labels")
    return host


def path_matches(pattern: str, path: str) -> bool:
    """Whether ``path`` matches ``pattern`` segment by segment; ``*`` never spans a slash."""
    want, got = pattern.split("/"), path.split("/")
    return len(want) == len(got) and all(fnmatch.fnmatchcase(g, w) for w, g in zip(want, got))


@dataclass(frozen=True)
class EntryRule:
    """One host a credential is sent to, and how its header is written."""

    host: str
    header: str
    #: ``token`` writes ``token <value>``; empty with no ``basic_user`` writes the value as it is.
    scheme: str = ""
    #: Writes ``Basic base64(<basic_user>:<value>)``, as git's smart HTTP wants a token.
    basic_user: str = ""
    on: str = ON_ALWAYS

    def header_value(self, value: str) -> str:
        """The header's value for a credential's ``value``. The only place a value is formatted."""
        if self.basic_user:
            pair = f"{self.basic_user}:{value}".encode("utf-8")
            return "Basic " + base64.b64encode(pair).decode("ascii")
        return f"{self.scheme} {value}" if self.scheme else value

    def as_dict(self) -> Dict[str, Any]:
        shape: Any = {"basic_user": self.basic_user} if self.basic_user else (
            {"scheme": self.scheme} if self.scheme else "raw")
        return {"host": self.host, "header": self.header, "format": shape, "on": self.on}

    @classmethod
    def from_dict(cls, raw: Any) -> "EntryRule":
        if not isinstance(raw, Mapping):
            raise ValueError("a credential rule is a mapping of host, header and format")
        if not raw.get("host") or not str(raw.get("header") or "").strip():
            raise ValueError("a credential rule names a host and a header")
        host, header = _host_pattern(raw.get("host"), "a credential rule"), str(raw.get("header")).strip()
        shape = raw.get("format", "raw")
        scheme = basic_user = ""
        if isinstance(shape, Mapping) and set(shape) == {"scheme"}:
            scheme = str(shape["scheme"]).strip()
        elif isinstance(shape, Mapping) and set(shape) == {"basic_user"}:
            basic_user = str(shape["basic_user"]).strip()
        elif shape != "raw":
            raise ValueError(f"the rule for {host} has a format that is not {{scheme}}, {{basic_user}} or raw")
        on = str(raw.get("on") or ON_ALWAYS)
        if on not in RULE_ON:
            raise ValueError(f"the rule for {host} sets its header on {on!r}; use one of {', '.join(RULE_ON)}")
        return cls(host=host, header=header, scheme=scheme, basic_user=basic_user, on=on)


@dataclass(frozen=True)
class LevelMatcher:
    """One kind of request a level admits: a host, methods, and optionally a path, a query, headers it may not
    send and a GraphQL operation."""

    host: str
    methods: Tuple[str, ...]
    path: str = ""
    not_path: str = ""
    query: Tuple[Tuple[str, str], ...] = ()
    #: ``query``: the request's GraphQL body must run a query (``classify_graphql``).
    graphql: str = ""
    #: Header names, in lower case, that a request this matcher admits does not send.
    not_headers: Tuple[str, ...] = ()

    def admits_head(self, host: str, method: str, path: str, query: str,
                    headers: Optional[Iterable[str]] = None) -> bool:
        """Whether this matcher admits the request, looking at everything but the body.

        ``headers`` are the names of the request's headers; a matcher with
        ``not_headers`` admits nothing without them.
        """
        if not host_matches(self.host, host) or method.upper() not in self.methods:
            return False
        if self.path and not path_matches(self.path, path):
            return False
        if self.not_path and path_matches(self.not_path, path):
            return False
        if self.query:
            got = urllib.parse.parse_qs(query, keep_blank_values=True)
            if any(got.get(key) != [value] for key, value in self.query):
                return False
        if self.not_headers:
            if headers is None or {str(name).strip().lower() for name in headers} & set(self.not_headers):
                return False
        return True

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"host": self.host, "methods": list(self.methods)}
        if self.path:
            out["path"] = self.path
        if self.not_path:
            out["not_path"] = self.not_path
        if self.query:
            out["query"] = dict(self.query)
        if self.graphql:
            out["graphql"] = self.graphql
        if self.not_headers:
            out["not_headers"] = list(self.not_headers)
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> "LevelMatcher":
        if not isinstance(raw, Mapping):
            raise ValueError("a level matcher is a mapping")
        methods = raw.get("methods")
        if not raw.get("host") or not isinstance(methods, (list, tuple)) or not methods:
            raise ValueError("a level matcher names a host and its methods")
        host = _host_pattern(raw.get("host"), "a level matcher")
        query = raw.get("query") or {}
        if not isinstance(query, Mapping):
            raise ValueError(f"the level matcher for {host} has a query that is not a mapping")
        graphql = str(raw.get("graphql") or "")
        if graphql not in ("", "query"):
            raise ValueError(f"the level matcher for {host} names graphql {graphql!r}; only query is a read")
        not_headers = raw.get("not_headers") or ()
        if not isinstance(not_headers, (list, tuple)) or any(not str(name).strip() for name in not_headers):
            raise ValueError(f"the level matcher for {host} has not_headers that is not a list of header names")
        return cls(host=host, methods=tuple(str(m).upper() for m in methods), path=str(raw.get("path") or ""),
                   not_path=str(raw.get("not_path") or ""),
                   query=tuple(sorted((str(k), str(v)) for k, v in query.items())), graphql=graphql,
                   not_headers=tuple(sorted({str(name).strip().lower() for name in not_headers})))


@dataclass(frozen=True)
class ProxyPart:
    """Where one Lockbox entry may be used from a workspace: its hosts, header rules, placeholders and levels."""

    entry: str
    hosts: Tuple[str, ...]
    rules: Tuple[EntryRule, ...]
    env: Tuple[Tuple[str, str], ...] = ()
    #: What ``read`` admits. ``write`` admits everything a rule's host takes and has no matchers.
    read: Tuple[LevelMatcher, ...] = ()
    #: What the screens and the shell tool's line say the entry reaches: "`gh` and `git` to github.com".
    reaches: str = ""

    def rule_for(self, host: str) -> Optional[EntryRule]:
        """The rule that sets a header on requests to ``host``; None for a host that carries no credential."""
        return next((rule for rule in self.rules if host_matches(rule.host, host)), None)

    def needs_body(self, host: str, method: str, path: str, query: str) -> bool:
        """Whether ``read`` decides this request by its GraphQL body, so the proxy must hold the body whole."""
        return any(m.graphql and m.admits_head(host, method, path, query) for m in self.read)

    def as_dict(self) -> Dict[str, Any]:
        return {"entry": self.entry, "hosts": list(self.hosts), "rules": [rule.as_dict() for rule in self.rules],
                "env": dict(self.env), "levels": {ACCESS_READ: [m.as_dict() for m in self.read]},
                "reaches": self.reaches}

    @classmethod
    def from_dict(cls, raw: Any) -> "ProxyPart":
        """A part as ``as_dict`` wrote it; ``ValueError`` with the cause for anything else."""
        if not isinstance(raw, Mapping):
            raise ValueError("a proxy part is a mapping")
        entry = str(raw.get("entry") or "").strip()
        if not entry:
            raise ValueError("a proxy part names its entry")
        rules = tuple(EntryRule.from_dict(rule) for rule in raw.get("rules") or ())
        if not rules or len(rules) > MAX_RULES:
            raise ValueError(f"the proxy part of {entry} has between 1 and {MAX_RULES} rules")
        hosts = tuple(_host_pattern(h, f"the proxy part of {entry}") for h in raw.get("hosts") or () if str(h).strip())
        for rule in rules:
            if not any(host_matches(listed, rule.host.lstrip("*.")) or listed == rule.host for listed in hosts):
                raise ValueError(f"the proxy part of {entry} has a rule for {rule.host}, which its hosts do not list")
        env = raw.get("env") or {}
        if not isinstance(env, Mapping):
            raise ValueError(f"the proxy part of {entry} has an env that is not a mapping")
        for name, value in env.items():
            if not str(value).startswith(PLACEHOLDER_PREFIX):
                raise ValueError(f"the proxy part of {entry} sets {name} to something that is not a placeholder")
        levels = raw.get("levels") or {}
        if not isinstance(levels, Mapping) or set(levels) - {ACCESS_READ}:
            raise ValueError(f"the proxy part of {entry} defines a level other than {ACCESS_READ}")
        return cls(entry=entry, hosts=hosts, rules=rules,
                   env=tuple(sorted((str(k), str(v)) for k, v in env.items())),
                   read=tuple(LevelMatcher.from_dict(m) for m in levels.get(ACCESS_READ) or ()),
                   reaches=str(raw.get("reaches") or ""))


@dataclass(frozen=True)
class GraphQLVerdict:
    """What the GraphQL check decided for one request body."""

    allowed: bool
    operation: Optional[str]
    reason: str


class _Refuse(Exception):
    """The document or body is one the check will not vouch for."""


def _refuse_repeated_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    """A JSON object, refused when a key repeats: two parsers may not pick the same one."""
    seen: Dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise _Refuse(f"the JSON repeats the key {key!r}")
        seen[key] = value
    return seen


def _skip_ignored(doc: str, i: int) -> int:
    """The index of the next token at or after ``i``: past whitespace, commas, a BOM and comments."""
    n = len(doc)
    while i < n:
        ch = doc[i]
        if ch in _IGNORED:
            i += 1
        elif ch == "#":
            while i < n and doc[i] not in "\r\n":
                i += 1
        else:
            break
    return i


def _skip_string(doc: str, i: int) -> int:
    """The index after the string that starts at ``i`` (a quote), block strings included."""
    n = len(doc)
    if doc.startswith('"""', i):
        i += 3
        while i < n:
            if doc.startswith('\\"""', i):
                i += 4
            elif doc.startswith('"""', i):
                return i + 3
            else:
                i += 1
        raise _Refuse("a block string never ends")
    i += 1
    while i < n:
        ch = doc[i]
        if ch == "\\":
            i += 2
        elif ch == '"':
            return i + 1
        elif ch in "\r\n":
            raise _Refuse("a string runs past its line")
        else:
            i += 1
    raise _Refuse("a string never ends")


def _read_name(doc: str, i: int) -> Tuple[Optional[str], int]:
    """The name at ``i`` and the index after it, or ``(None, i)`` when there is none."""
    if i >= len(doc) or doc[i] not in _NAME_START:
        return None, i
    j = i + 1
    while j < len(doc) and doc[j] in _NAME_REST:
        j += 1
    return doc[i:j], j


def _skip_to_selection_end(doc: str, i: int) -> int:
    """From after a definition's keyword and name, the index after its closing brace.

    Parentheses hold variable definitions and directive arguments, which may
    contain braces of their own (an input object default), so the selection
    set is the first brace met outside any parenthesis.
    """
    n = len(doc)
    parens = 0
    while True:
        i = _skip_ignored(doc, i)
        if i >= n:
            raise _Refuse("a definition has no selection set")
        ch = doc[i]
        if ch == '"':
            i = _skip_string(doc, i)
        elif ch == "(":
            parens += 1
            i += 1
        elif ch == ")":
            parens -= 1
            if parens < 0:
                raise _Refuse("an unmatched parenthesis")
            i += 1
        elif ch == "{" and parens == 0:
            break
        elif ch == "}" and parens == 0:
            raise _Refuse("an unmatched brace")
        else:
            i += 1
    depth = 0
    while i < n:
        i = _skip_ignored(doc, i)
        if i >= n:
            break
        ch = doc[i]
        if ch == '"':
            i = _skip_string(doc, i)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise _Refuse("a selection set never closes")


def graphql_operations(doc: str) -> List[Tuple[str, Optional[str]]]:
    """Every operation in a GraphQL document as ``(kind, name)``; ``ValueError`` for anything it cannot lex."""
    found: List[Tuple[str, Optional[str]]] = []
    i = 0
    try:
        while True:
            i = _skip_ignored(doc, i)
            if i >= len(doc):
                return found
            if doc[i] == "{":
                found.append(("query", None))
                i = _skip_to_selection_end(doc, i)
                continue
            keyword, after = _read_name(doc, i)
            if keyword in _OPERATION_KEYWORDS:
                name, after_name = _read_name(doc, _skip_ignored(doc, after))
                found.append((str(keyword), name))
                i = _skip_to_selection_end(doc, after_name)
            elif keyword == "fragment":
                i = _skip_to_selection_end(doc, after)
            else:
                raise _Refuse(f"the document has something that is not an operation or a fragment at {i}")
    except _Refuse as refusal:
        raise ValueError(str(refusal)) from None


def classify_graphql(body: bytes) -> GraphQLVerdict:
    """Whether the GraphQL request in ``body`` runs a query, and why not when it does not.

    It answers ``allowed`` only when it can name the one operation the
    server will run and that operation is a query. Everything it is unsure
    of is refused.
    """
    if len(body) > MAX_GRAPHQL_BYTES:
        return GraphQLVerdict(False, None, f"the body is over {MAX_GRAPHQL_BYTES} bytes")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return GraphQLVerdict(False, None, "the body is not UTF-8")
    try:
        payload = json.loads(text, object_pairs_hook=_refuse_repeated_keys)
    except _Refuse as refusal:
        return GraphQLVerdict(False, None, str(refusal))
    except (ValueError, RecursionError):
        return GraphQLVerdict(False, None, "the body is not JSON")
    if not isinstance(payload, dict):
        return GraphQLVerdict(False, None, "the body is not one JSON object (a batch is refused)")
    doc = payload.get("query")
    if not isinstance(doc, str) or not doc.strip():
        return GraphQLVerdict(False, None, "the body has no query text")
    wanted = payload.get("operationName")
    if wanted is not None and not isinstance(wanted, str):
        return GraphQLVerdict(False, None, "operationName is not text")
    try:
        found = graphql_operations(doc)
    except ValueError as refusal:
        return GraphQLVerdict(False, None, str(refusal))
    if not found:
        return GraphQLVerdict(False, None, "the document has no operation")
    names = [name for _, name in found if name is not None]
    if len(names) != len(set(names)):
        return GraphQLVerdict(False, None, "two operations share a name")
    if wanted:
        chosen = [kind for kind, name in found if name == wanted]
        if len(chosen) != 1:
            return GraphQLVerdict(False, None, f"operationName {wanted!r} names no operation")
        kind = chosen[0]
    elif len(found) == 1:
        kind = found[0][0]
    else:
        return GraphQLVerdict(False, None, "several operations and no operationName")
    if kind != "query":
        return GraphQLVerdict(False, kind, f"the operation is a {kind}")
    return GraphQLVerdict(True, "query", "a query")


def level_refusal(part: ProxyPart, level: str, host: str, method: str, path: str, query: str,
                  verdict: Optional[GraphQLVerdict], headers: Optional[Iterable[str]] = None) -> Optional[str]:
    """Why ``level`` does not admit this request to one of ``part``'s rule hosts, or None when it does.

    ``write`` admits everything. ``read`` admits what a matcher admits; a
    matcher that names ``graphql`` also needs ``verdict``, the check of the
    body (None while the body has not been read, which admits nothing).
    ``headers`` are the names of the request's headers, for a matcher that
    names ``not_headers``. A level this module does not know admits nothing.
    """
    if level == ACCESS_WRITE:
        return None
    if level != ACCESS_READ:
        return f"{level!r} is not an access level"
    why = f"{method} {path} is not a read"
    for matcher in part.read:
        if not matcher.admits_head(host, method, path, query, headers):
            continue
        if not matcher.graphql:
            return None
        if verdict is not None and verdict.allowed:
            return None
        why = verdict.reason if verdict is not None else "the GraphQL body was not read"
    return why


__all__ = [
    "ACCESS_LEVELS", "ACCESS_READ", "ACCESS_WRITE", "EntryRule", "GraphQLVerdict", "LevelMatcher", "MAX_GRAPHQL_BYTES",
    "ON_ALWAYS", "ON_PLACEHOLDER", "PLACEHOLDER_PREFIX", "ProxyPart", "RULE_ON", "classify_graphql",
    "graphql_operations", "host_matches", "level_refusal", "path_matches",
]
