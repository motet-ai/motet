"""
Motet - CLI coverage of the API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Holds ``motet`` to the API's route table. Every ``@router.<verb>``
    under ``motet/interfaces/api/v1`` is matched, by method and path, against
    the request sites in ``motet_sdk/cli`` (``api_request(...)`` and
    ``requests.<verb>(...)``), with each site's URL resolved from its
    f-string, the module's ``_url`` / ``_base`` helpers, the variables
    assigned on the way (both branches of an ``if``), and a helper that
    requests on the command's behalf, walked with the command's arguments. A route with no caller
    must be in ``NOT_FOR_A_TERMINAL`` (with the reason) or ``KNOWN_GAPS``
    (with the command that would close it); a listed route that gains a
    caller, or stops existing, fails the test so the lists stay true.

    A second test holds the onboarding CLI reference's "All groups" table to
    the groups ``main_group`` registers.

Dependencies:
    - ast: the request sites and route decorators are read from source, so
      nothing here imports the runtime or needs Redis
    - motet_sdk.cli.main: the registered groups

Usage:
    pytest tests/unit/cli/test_api_coverage.py -q

Notes:
    - Path parameters compare by position: ``{bundle_id}`` and ``{}`` are the
      same segment.
    - A request site whose URL or method cannot be resolved fails the test
      and names its file and line; give the site a literal method and build
      its URL from a literal, an f-string, or a module helper.
"""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path
from typing import Dict, List, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parents[3]
API_DIR = REPO_ROOT / "motet" / "interfaces" / "api" / "v1"
CLI_DIR = REPO_ROOT / "motet-sdk" / "src" / "motet_sdk" / "cli"
REFERENCE_DOC = REPO_ROOT / "docs" / "developer_onboarding" / "motet-cli-reference.md"

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
PLACEHOLDER = "{}"
_PARAM = re.compile(r"\{[^}]*\}")

Route = Tuple[str, str]
Strs = Set[str]

_QUEUED = "a person changes a message they queued behind a running turn, in the chat that shows the queue"

# Routes a person at a terminal never calls: the reason is the entry.
NOT_FOR_A_TERMINAL: Dict[Route, str] = {
    ("POST", "/api/v1/mcp/asks/{}"): "a person answers an MCP server's question on the running call, in the chat "
                                     "that shows it",
    ("PUT", "/api/v1/conversations/{}/queue/{}"): _QUEUED,
    ("DELETE", "/api/v1/conversations/{}/queue/{}"): _QUEUED,
    ("POST", "/api/v1/conversations/{}/queue/{}/send"): _QUEUED,
    ("POST", "/api/v1/conversations/{}/start"): "a person clicks the card an agent offered, in the chat that shows "
                                                "it",
    ("POST", "/api/v1/vault/resolve"): "a seat reads the vault with its lease",
    ("POST", "/api/v1/services/{}/preview"): "Manage's Change dialog asks it as the admin types; `motet services "
                                             "change` says the revision the save gives",
    ("POST", "/api/v1/services/{}/sign-in/preview"): "Manage's Change dialog asks it as the admin types; `motet "
                                                     "services change-sign-in` says the revision the save gives",
    ("DELETE", "/api/v1/lockbox/entries/{}/uses/{}"): "the Lockbox view's Forget tidies away the uses of a server or "
                                                     "a bundle no longer installed; `motet lockbox allow --off` "
                                                     "switches a use off",
    ("POST", "/api/v1/vault/store"): "a seat writes its own vault space with its lease",
    ("POST", "/api/v1/vault/oauth-refresh"): "a worker seat has a user's OAuth token refreshed with its lease",
    ("POST", "/api/v1/vault/entry-check"): "a worker seat has a person's lockbox entry checked with its lease",
    ("POST", "/api/v1/vault/entry-state"): "a seat asks whether a tool could use a person's lockbox entry",
    ("POST", "/api/v1/vault/entry-describe"): "a worker seat asks what a person's Lockbox view shows for an entry",
    ("POST", "/api/v1/vault/entry-reach"): "a worker seat asks where a person's app sign-in reaches",
    ("POST", "/api/v1/vault/entry-remove"): "a worker seat has the entry a person's project uses removed",
    ("POST", "/api/v1/vault/entry-use"): "a bundle seat is given a person's lockbox entry for its bundle's code, "
                                         "with its lease and that person's grant",
    ("POST", "/api/v1/vault/delete"): "a seat deletes from its own vault space with its lease",
    ("POST", "/api/v1/artifacts/seat-credentials"): "a seat gets tenant-scoped store credentials with its lease",
    ("POST", "/api/v1/grants/exchange"): "a seat refreshes a user grant it holds",
    ("GET", "/api/v1/deploy/{bundle_id}/package"): "a seat fetches its tenant's package with its lease",
    ("POST", "/api/v1/deploy/skills-import/preview"): "Manage's Add skills; in a terminal, bundle init --type skills "
                                                     "--from imports on the author's machine and deploy dir-deploy publishes",
    ("POST", "/api/v1/deploy/skills-import"): "Manage's Add skills; in a terminal, bundle init --type skills --from "
                                             "imports on the author's machine and deploy dir-deploy publishes",
    ("POST", "/api/v1/vault/record"): "the vault record for processes holding the master key, on the internal app only",
    ("GET", "/api/v1/auth/callback"): "the identity provider sends the browser here",
    ("GET", "/api/v1/previews"): "a preview opens in the person's browser; Chat Explorer lists them",
    ("POST", "/api/v1/previews/{}/close"): "a preview opens in the person's browser; Chat Explorer closes them",
    ("POST", "/api/v1/previews/{}/open"): "the one-time link opens the preview in the person's browser",
    ("POST", "/api/v1/previews/{}/wake"): "the preview's asleep page wakes it through Chat Explorer",
    ("POST", "/api/v1/oauth/{provider}/popup-ticket"): "the chat UI mints it for its own OAuth popup",
    ("POST", "/api/v1/oauth/{provider}/popup-start"): "the popup's own page starts the sign-in with its ticket",
    ("GET", "/api/v1/auth/identity-provider-logout"): "the browser's sign-out at the identity provider",
    ("GET", "/api/v1/auth/debug/claims"): "a browser debugging aid for the signed-in token",
    ("GET", "/api/v1/oauth/{provider}/callback"): "the provider sends the browser here",
    ("GET", "/api/v1/oauth/callback"): "a remote MCP server's authorization server sends the browser here",
    ("GET", "/api/v1/oauth/organizations/{tenant}/{provider}/callback"): "an organization's own sign-in's provider "
                                                                         "sends the browser here",
    ("POST", "/api/v1/oauth/confirm"): "the callback page confirms a sign-in started in another browser",
    ("GET", "/api/v1/oauth/client-metadata.json"): "authorization servers fetch the stack's client metadata",
    (
        "GET",
        "/api/v1/oauth/{provider}/initiate",
    ): "the chat UI popup, authenticated by query string; the CLI uses the POST form",
    ("GET", "/api/v1/artifacts/{artifact_id}/stream"): "media playback in the browser",
    ("GET", "/api/v1/artifacts/{artifact_id}/preview"): "media playback in the browser",
    ("POST", "/api/v1/artifacts/{artifact_id}/playback-token"): "media playback in the browser",
    ("GET", "/api/v1/developer-docs/images/{}"): "the screenshots Manage's Documentation page draws in its pages; "
                                                 "`motet docs` prints a page's text",
}

# Routes a person could call that the CLI does not reach yet: the command that would close each.
KNOWN_GAPS: Dict[Route, str] = {
}


def _norm(path: str) -> str:
    """Collapse parameter names and a trailing slash so {id} and {schedule_id} compare equal."""
    return _PARAM.sub(PLACEHOLDER, path).rstrip("/")


@functools.lru_cache(maxsize=1)
def _declared_routes() -> Set[Route]:
    """Every (method, path) an @router.<verb> decorator declares under interfaces/api/v1."""
    routes: Set[Route] = set()
    for path in sorted(API_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        prefix = ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "APIRouter":
                for kw in node.keywords:
                    if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                        prefix = str(kw.value.value)
        for node in ast.walk(tree):
            for dec in getattr(node, "decorator_list", []):
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                method = dec.func.attr.upper()
                if method in METHODS and dec.args and isinstance(dec.args[0], ast.Constant):
                    routes.add((method, _norm(prefix + str(dec.args[0].value))))
    return routes


class _Module:
    """One CLI module: its source tree and its top-level functions (the URL helpers)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.tree = ast.parse(path.read_text(encoding="utf-8"))
        self.funcs = {n.name: n for n in self.tree.body if isinstance(n, ast.FunctionDef)}


def _join(left: Strs, right: Strs) -> Strs:
    return {a + b for a in left for b in right}


def _resolve(expr: ast.AST, env: Dict[str, Strs], mod: _Module, depth: int = 0) -> Strs:
    """The strings an expression can take, with a placeholder for anything that is not a literal."""
    if depth > 8:
        return {PLACEHOLDER}
    if isinstance(expr, ast.Constant):
        return {expr.value} if isinstance(expr.value, str) else set()
    if isinstance(expr, ast.JoinedStr):
        out: Strs = {""}
        for part in expr.values:
            if isinstance(part, ast.Constant):
                piece = {str(part.value)}
            else:
                piece = _resolve(part.value, env, mod, depth + 1) or {PLACEHOLDER}
            out = _join(out, piece)
        return out
    if isinstance(expr, ast.Name):
        return set(env.get(expr.id) or {PLACEHOLDER})
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _join(
            _resolve(expr.left, env, mod, depth + 1) or {PLACEHOLDER},
            _resolve(expr.right, env, mod, depth + 1) or {PLACEHOLDER},
        )
    if isinstance(expr, ast.IfExp):
        return _resolve(expr.body, env, mod, depth + 1) | _resolve(expr.orelse, env, mod, depth + 1)
    if isinstance(expr, ast.Tuple):
        out = set()
        for elt in expr.elts:
            out |= _resolve(elt, env, mod, depth + 1)
        return out
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in mod.funcs:
        fn = mod.funcs[expr.func.id]
        _, returns = _run(fn.body, _bind(fn, expr, env, mod, depth), mod, depth + 1, None)
        return returns
    return {PLACEHOLDER}


def _request(node: ast.AST) -> Tuple[ast.AST, ast.AST] | None:
    """(method expression, url expression) when ``node`` is an api_request(...) or requests.<verb>(...) call."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Name) and func.id == "api_request" and len(node.args) >= 2:
        return node.args[0], node.args[1]
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "requests"
        and func.attr.upper() in METHODS
        and node.args
    ):
        return ast.Constant(func.attr.upper()), node.args[0]
    return None


Site = Tuple[int, Strs, Strs]  # line, methods, urls


def _run(
    stmts: List[ast.stmt], env: Dict[str, Strs], mod: _Module, depth: int, sites: List[Site] | None
) -> Tuple[Dict[str, Strs], Strs]:
    """Walk a block in order: track string assignments (both branches of an if), collect returns and request sites."""
    returns: Strs = set()
    for st in stmts:
        if isinstance(st, ast.Return):
            if st.value is not None:
                returns |= _resolve(st.value, env, mod, depth)
        elif isinstance(st, ast.Assign):
            values = _resolve(st.value, env, mod, depth)
            for target in st.targets:
                names = [target] if isinstance(target, ast.Name) else list(getattr(target, "elts", []))
                for name in names:
                    if isinstance(name, ast.Name):
                        env[name.id] = values
        elif isinstance(st, ast.AugAssign) and isinstance(st.target, ast.Name) and isinstance(st.op, ast.Add):
            env[st.target.id] = _join(env.get(st.target.id) or {PLACEHOLDER}, _resolve(st.value, env, mod, depth))
        elif isinstance(st, ast.If):
            then_env, else_env = dict(env), dict(env)
            _, then_returns = _run(st.body, then_env, mod, depth, sites)
            _, else_returns = _run(st.orelse, else_env, mod, depth, sites)
            for key in set(then_env) | set(else_env):
                env[key] = then_env.get(key, set()) | else_env.get(key, set())
            returns |= then_returns | else_returns
            continue
        elif isinstance(st, (ast.For, ast.While, ast.With, ast.Try)):
            blocks = [st.body, getattr(st, "orelse", [])]
            if isinstance(st, ast.Try):
                blocks += [h.body for h in st.handlers] + [st.finalbody]
            for block in blocks:
                _, block_returns = _run(block, env, mod, depth, sites)
                returns |= block_returns
            continue
        elif isinstance(st, ast.FunctionDef):
            _run(st.body, dict(env), mod, depth, sites)
            continue
        if sites is None:
            continue
        for node in ast.walk(st):
            found = _request(node)
            if found is not None:
                method_expr, url_expr = found
                sites.append((node.lineno, _resolve(method_expr, env, mod, depth), _resolve(url_expr, env, mod, depth)))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in mod.funcs:
                # A helper that requests on the caller's behalf: walk it with the caller's arguments bound,
                # so a site like api_request("POST", _url(api_url, f"/{service_id}/{op}")) resolves per call.
                if depth < 8:
                    _run(
                        mod.funcs[node.func.id].body,
                        _bind(mod.funcs[node.func.id], node, env, mod, depth),
                        mod,
                        depth + 1,
                        sites,
                    )
    return env, returns


def _bind(fn: ast.FunctionDef, call: ast.Call, env: Dict[str, Strs], mod: _Module, depth: int) -> Dict[str, Strs]:
    """The helper's parameters bound to what the call passes (defaults for the rest)."""
    params = [a.arg for a in fn.args.args]
    local: Dict[str, Strs] = {}
    for name, arg in zip(params, call.args):
        local[name] = _resolve(arg, env, mod, depth + 1) or {PLACEHOLDER}
    for kw in call.keywords:
        if kw.arg:
            local[kw.arg] = _resolve(kw.value, env, mod, depth + 1) or {PLACEHOLDER}
    defaults = fn.args.defaults
    for name, default in zip(params[len(params) - len(defaults) :], defaults):
        local.setdefault(name, _resolve(default, env, mod, depth + 1) or {PLACEHOLDER})
    return local


def _as_route(url: str) -> str | None:
    index = url.find("/api/v1")
    if index < 0:
        return None
    return _norm(url[index:].split("?", 1)[0])


@functools.lru_cache(maxsize=1)
def _cli_request_sites() -> Tuple[Set[Route], List[str]]:
    """Every (method, path) the CLI requests, and the sites that could not be resolved."""
    covered: Set[Route] = set()
    unresolved: List[str] = []
    for path in sorted(CLI_DIR.glob("*.py")):
        mod = _Module(path)
        sites: List[Site] = []
        for node in mod.tree.body:
            functions = [node] if isinstance(node, ast.FunctionDef) else []
            if isinstance(node, ast.ClassDef):
                functions = [n for n in node.body if isinstance(n, ast.FunctionDef)]
            for fn in functions:
                _run(fn.body, {}, mod, 0, sites)
        for line, methods, urls in sites:
            routes = {_as_route(url) for url in urls} - {None}
            if not routes:
                continue  # not an /api/v1 URL (the health probe, the manage page)
            if PLACEHOLDER in methods or not methods <= METHODS:
                unresolved.append(f"{path.name}:{line}: the method is not a literal")
                continue
            for method in methods:
                for route in routes:
                    covered.add((method, route))
    return covered, unresolved


def _lines(routes: Set[Route]) -> str:
    return "\n".join(f"  {method:<7}{path}" for method, path in sorted(routes))


def test_every_api_route_has_a_cli_caller_or_a_reason() -> None:
    """A route with no CLI caller is in NOT_FOR_A_TERMINAL or KNOWN_GAPS; a listed route that gained one is removed."""
    routes = _declared_routes()
    covered, unresolved = _cli_request_sites()
    assert not unresolved, "Request sites this test cannot resolve:\n  " + "\n  ".join(unresolved)
    assert len(covered & routes) > 150, "the CLI request sites did not resolve; the resolver is broken"

    excluded = {(m, _norm(p)): why for (m, p), why in {**NOT_FOR_A_TERMINAL, **KNOWN_GAPS}.items()}
    missing = routes - covered
    unexpected = missing - set(excluded)
    assert not unexpected, (
        "API routes with no CLI caller. Add a command under motet_sdk/cli, or list the route in "
        "NOT_FOR_A_TERMINAL (with the reason) or KNOWN_GAPS (with the command that would close it):\n"
        + _lines(unexpected)
    )
    stale = {r for r in excluded if r in covered}
    assert not stale, "Listed routes the CLI now calls; remove them from the list:\n" + _lines(stale)
    gone = {r for r in excluded if r not in routes}
    assert not gone, "Listed routes the API no longer declares; remove them from the list:\n" + _lines(gone)


def test_reference_doc_lists_every_registered_group() -> None:
    """The onboarding CLI reference's "All groups" table names each group main_group registers, and no other."""
    from motet_sdk.cli.main import main_group

    registered = set(main_group.commands)
    text = REFERENCE_DOC.read_text(encoding="utf-8")
    table = text.split("## All groups", 1)[1].split("\n## ", 1)[0]
    documented = set(re.findall(r"^\| \*\*([a-z-]+)\*\* \|", table, re.MULTILINE))
    assert (
        registered - documented == set()
    ), f"groups missing from the reference table: {sorted(registered - documented)}"
    assert (
        documented - registered == set()
    ), f"groups in the reference table that are not registered: {sorted(documented - registered)}"
