"""
Motet - CLI Output Contract Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet`` is machine-readable everywhere: every failure exits
    non-zero, and with ``--json`` the command prints one JSON document on
    stdout, its answer or ``{"ok": false, "error": {"kind", "message", ...}}``.
    Covers an unreachable API, an API error, bad input, a usage error, a
    tool or command whose answer reports an error, a lint that fails on the
    platform, an expired login, an exception no command anticipated (a
    failure, with its traceback only under ``MOTET_CLI_TRACEBACK``), and that
    every listing and describe command takes ``--json``.

Dependencies:
    - click.testing: the root group as a user runs it
    - requests: the transport the CLI's API helper wraps

Usage:
    pytest tests/unit/cli/test_cli_output_contract.py -q
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List

import click
import pytest
import requests
from click.testing import CliRunner

from motet_sdk.cli import main_group

pytestmark = pytest.mark.unit

DOWN = "http://127.0.0.1:9"


class _Response:
    def __init__(self, status: int, body: Any, lines: List[str] | None = None) -> None:
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)
        self.headers = {"content-type": "application/json"}
        self._lines = lines or []

    def json(self) -> Any:
        return self._body

    def iter_lines(self, decode_unicode: bool = False) -> Any:
        return iter(self._lines)


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet_sdk.cli._auth as auth

    monkeypatch.setattr(auth, "get_api_headers", lambda *a, **k: {"Authorization": "Bearer t"})
    for module in ("tools", "commands", "auth", "deploy", "service_accounts", "traces", "version"):
        mod = __import__(f"motet_sdk.cli.{module}", fromlist=["x"])
        if hasattr(mod, "get_api_headers"):
            monkeypatch.setattr(mod, "get_api_headers", lambda *a, **k: {"Authorization": "Bearer t"})


def _answer(monkeypatch: pytest.MonkeyPatch, status: int, body: Any, lines: List[str] | None = None) -> List[Dict]:
    seen: List[Dict] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Response:
        seen.append({"method": method, "url": url, **kwargs})
        return _Response(status, body, lines)

    monkeypatch.setattr(requests, "request", fake)
    return seen


def _refuse_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(method: str, url: str, **kwargs: Any) -> Any:
        raise requests.exceptions.ConnectionError(
            f"HTTPConnectionPool(host='127.0.0.1', port=9): Max retries exceeded with url: {url} "
            "(Caused by NewConnectionError('...: [Errno 61] Connection refused'))")

    monkeypatch.setattr(requests, "request", refuse)


def _run(args: List[str]) -> Any:
    return CliRunner().invoke(main_group, args)


@pytest.mark.parametrize("args", [
    ["tools", "list"], ["tools", "describe"], ["tools", "call", "--name", "core.math_eval"],
    ["command", "list"], ["service-account", "list"], ["traces", "list"], ["deploy", "list"],
])
def test_an_unreachable_api_exits_1_with_a_hint(monkeypatch: pytest.MonkeyPatch, args: List[str]) -> None:
    _refuse_connections(monkeypatch)
    text = _run([*args, "--api-url", DOWN])
    assert text.exit_code == 1, text.output
    assert f"Could not connect to the API at {DOWN}: connection refused" in text.output
    as_json = _run([*args, "--json", "--api-url", DOWN])
    assert as_json.exit_code == 1
    document = json.loads(as_json.output)
    assert document["ok"] is False and document["error"]["kind"] == "connection"
    assert "MOTET_API_URL" in document["error"]["hint"]


def test_an_api_error_carries_its_status(monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, 404, {"detail": "Command type 'x.y' not found"})
    result = _run(["command", "info", "x.y", "--json", "--api-url", DOWN])
    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert (error["kind"], error["message"], error["status"]) == (
        "api", "API error 404: Command type 'x.y' not found", 404)
    assert error["details"] == {"detail": "Command type 'x.y' not found"}


@pytest.mark.parametrize("params, message", [
    ("{bad", "invalid JSON for --params"), ("[1, 2]", "--params must be a JSON object, not list"),
])
def test_tools_call_refuses_bad_params_before_any_request(monkeypatch: pytest.MonkeyPatch, params: str,
                                                          message: str) -> None:
    seen = _answer(monkeypatch, 200, {})
    text = _run(["tools", "call", "--name", "core.math_eval", "--params", params, "--api-url", DOWN])
    assert text.exit_code == 1 and message in text.output
    as_json = _run(["tools", "call", "--name", "core.math_eval", "--params", params, "--json", "--api-url", DOWN])
    assert as_json.exit_code == 1 and json.loads(as_json.output)["error"]["kind"] == "input"
    assert seen == []


def test_tools_call_exits_1_when_the_tool_reports_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {"status": "validation_error",
              "error": "tool 'notes.shout' input does not match ShoutParams: text: Field required"}
    _answer(monkeypatch, 200, answer)
    result = _run(["tools", "call", "--name", "notes.shout", "--json", "--api-url", DOWN])
    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert error["kind"] == "tool" and error["details"] == answer
    _answer(monkeypatch, 200, {"status": "success", "result": 4})
    ok = _run(["tools", "call", "--name", "core.math_eval", "--api-url", DOWN])
    assert ok.exit_code == 0 and json.loads(ok.output) == {"status": "success", "result": 4}


def test_tools_list_json_is_the_apis_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, 200, {"core.math_eval": {"description": "Evaluate"}})
    result = _run(["tools", "list", "--json", "--api-url", DOWN])
    assert result.exit_code == 0 and json.loads(result.output) == {"core.math_eval": {"description": "Evaluate"}}


def test_command_run_exits_1_with_the_apis_error_body(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"detail": "ValueError: Note body cannot be empty", "code": "command_failed", "retryable": False,
            "retry_after_seconds": None, "error_type": "ValueError", "command_type": "notes.save", "task_id": "t"}
    _answer(monkeypatch, 422, body)
    result = _run(["command", "run", "notes.save", "--data", "{}", "--json", "--api-url", DOWN])
    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert error["kind"] == "api" and error["status"] == 422
    assert error["message"] == "API error 422: ValueError: Note body cannot be empty"
    assert error["details"]["code"] == "command_failed"
    succeeded = {"command_type": "notes.save", "task_id": "t", "conversation_id": "c",
                 "result": {"status": "success", "data": {"saved": True}}}
    _answer(monkeypatch, 200, succeeded)
    ok = _run(["command", "run", "notes.save", "--data", "{}", "--json", "--api-url", DOWN])
    assert ok.exit_code == 0 and json.loads(ok.output) == succeeded
    text = _run(["command", "run", "notes.save", "--data", "{}", "--api-url", DOWN])
    assert text.exit_code == 0 and '"saved": true' in text.output
    bad = _run(["command", "run", "notes.save", "--data", "{oops", "--json", "--api-url", DOWN])
    assert bad.exit_code == 1 and json.loads(bad.output)["error"]["kind"] == "input"


def test_a_retryable_api_error_says_when_to_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, 503, {"detail": "The tenant is waking", "code": "tenant_waking", "retryable": True,
                               "retry_after_seconds": 5})
    result = _run(["tools", "list", "--json", "--api-url", DOWN])
    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert error["hint"] == "Retry in 5 s." and error["details"]["code"] == "tenant_waking"


def test_a_usage_error_under_json_is_a_json_document_with_exit_2() -> None:
    result = _run(["tools", "nope", "--json"])
    assert result.exit_code == 2
    error = json.loads(result.output)["error"]
    assert error["kind"] == "usage" and "No such command 'nope'" in error["message"]


def test_deploy_validate_exits_1_when_lint_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = ["event: lint_start", "data: {}", "event: lint_error",
             'data: {"file": "tools/a.py", "line": 3, "message": "bad", "severity": "error"}',
             "event: lint_complete", 'data: {"passed": false, "errors": [{"file": "tools/a.py", "message": "bad"}]}']
    _answer(monkeypatch, 200, {}, lines)
    args = ["deploy", "validate", "--repo-url", "r", "--branch", "b", "--path", "p", "--api-url", DOWN]
    text = _run(args)
    assert text.exit_code == 1 and "❌ Lint failed (1 error(s))" in text.output
    as_json = _run([*args, "--json"])
    assert as_json.exit_code == 1 and json.loads(as_json.output)["passed"] is False


def test_auth_status_exits_1_when_not_logged_in(monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, 401, {"detail": "missing bearer token"})
    result = _run(["auth", "status", "--json", "--api-url", DOWN])
    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert error["kind"] == "auth" and error["status"] == 401 and "auth login" in error["hint"]


def test_an_unexpected_exception_is_a_failure_not_a_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("bug")

    monkeypatch.setattr(requests, "request", boom)
    as_json = _run(["version", "--json", "--api-url", DOWN])
    assert as_json.exit_code == 1
    assert json.loads(as_json.output)["error"] == {"kind": "error", "message": "RuntimeError: bug"}
    text = _run(["version", "--api-url", DOWN])
    assert text.exit_code == 1 and "Error: RuntimeError: bug" in text.output
    monkeypatch.setenv("MOTET_CLI_TRACEBACK", "1")
    traced = _run(["version", "--api-url", DOWN])
    assert traced.exit_code == 1 and isinstance(traced.exception, RuntimeError)


def test_a_bad_value_is_an_input_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def bad(*_a: Any, **_k: Any) -> Any:
        raise ValueError("not a number")

    monkeypatch.setattr(requests, "request", bad)
    result = _run(["version", "--json", "--api-url", DOWN])
    assert result.exit_code == 1 and json.loads(result.output)["error"]["kind"] == "input"


# Leaf commands that list or describe something. Each takes --json.
_LISTING = re.compile(r"^(list|ls|get|info|describe|show|status|stats|health|readiness|me|tenant|history|packages|"
                      r"strategies|metadata|indexing-status|indexing-policy|budget|events|usage|summary|"
                      r"summary-by-principal|managers|termination-history|skill-workspaces|command-types|vector-list|"
                      r"inspect|find|retrieve|export|mcp-servers|host-state|hosts|snapshots|validate|plan|"
                      r"trace|command|search|live|seats|models|version)$")
# Local, interactive or file commands outside the listing contract.
_EXEMPT = {"artifacts get", "auth check", "device status", "local status", "events stream", "traces watch"}


def _leaves(group: click.Group, path: List[str]) -> List[tuple]:
    out: List[tuple] = []
    for name, cmd in sorted(group.commands.items()):
        if isinstance(cmd, click.Group):
            out += _leaves(cmd, [*path, name])
        else:
            out.append((" ".join([*path, name]), cmd))
    return out


def test_every_listing_and_describe_command_takes_json() -> None:
    missing = []
    for path, cmd in _leaves(main_group, []):
        if not _LISTING.match(path.split(" ")[-1]) or path in _EXEMPT:
            continue
        if not any("--json" in getattr(p, "opts", []) for p in cmd.params):
            missing.append(path)
    assert missing == []


def test_no_command_uses_json_output() -> None:
    offenders = [path for path, cmd in _leaves(main_group, [])
                 if any("--json-output" in getattr(p, "opts", []) for p in cmd.params)]
    assert offenders == []
