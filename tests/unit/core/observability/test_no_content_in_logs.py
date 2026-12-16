"""
Motet - No Person's Content in Log Lines Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    A person's content (a command's inputs and results, a search query,
    conversation text, model output) is never written to a log line: the
    operator channel of a seat's logs and every process's log are read by
    platform operators, and content is read only through the access check.
    A log call that names a content field passes ``content_shape(value)``
    (its kind and size) or a length. The test parses every module under
    ``motet/`` and fails on a log call whose content-named keyword passes
    anything else. ``content_shape`` itself is checked for each kind, and
    the developer switch: the value itself only on a developer stack with
    ``MOTET_LOG_CONTENT`` on at DEBUG.

Dependencies:
    - ast / pathlib (stdlib): the scan of the runtime's modules
    - motet.log_safety.content_shape: the helper log lines use

Usage:
    pytest tests/unit/core/observability/test_no_content_in_logs.py -q

Notes:
    - A log call is a call of ``debug``/``info``/``warning``/``error``/
      ``exception``/``critical`` on a name containing ``log``.
    - ``CONTENT_FIELDS`` names the keywords that carried content when the
      rule was written; a new content field belongs there too. ``EXEMPT``
      names a content-named field that carries no person's content, with
      the reason.
"""

import ast
from pathlib import Path

import pytest

from motet.log_safety import content_shape

ROOT = Path(__file__).resolve().parents[4]
LEVELS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}
CONTENT_FIELDS = {
    "parameters", "final_parameters", "arguments", "arguments_json", "arguments_preview", "query", "original_query",
    "enhanced_query", "normalized_query", "query_preview", "content", "prompt", "prompts", "messages",
    "parsed_messages", "command_data", "command_data_preview", "token", "preview", "leftover", "response_data",
    "reasoning_content", "reasoning_content_value", "attachments_preview", "result_preview", "result_str",
}
ALLOWED_WRAPPERS = {"content_shape", "len", "bool", "type"}
# A content-named field that carries no person's content, with the reason.
EXEMPT = {
    ("motet/core/commands/builtin/worker_lifecycle.py", "result_preview"): "a platform lifecycle action's own output",
}


def _is_shape(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant) and value.value is None:
        return True
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in ALLOWED_WRAPPERS:
        return True
    return False


def _offences() -> list:
    found = []
    for path in sorted((ROOT / "motet").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in LEVELS):
                continue
            base = node.func.value
            name = base.id if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else ""
            if "log" not in name.lower():
                continue
            for keyword in node.keywords:
                exempt = (str(path.relative_to(ROOT)), keyword.arg) in EXEMPT
                if keyword.arg in CONTENT_FIELDS and not exempt and not _is_shape(keyword.value):
                    found.append(f"{path.relative_to(ROOT)}:{node.lineno} {keyword.arg}=")
    return found


def test_no_log_line_names_a_persons_content() -> None:
    assert _offences() == []


@pytest.fixture(autouse=True)
def _no_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MOTET_STACK_KIND", "MOTET_LOG_CONTENT", "MOTET_LOG_LEVEL", "MOTET_DEBUG_MODE",
                 "MOTET_MCP_REMOTE_ALLOW_PRIVATE"):
        monkeypatch.delenv(name, raising=False)


def test_content_shape_gives_kind_and_size_never_the_text() -> None:
    assert content_shape("find my tax return") == {"chars": 18}
    assert content_shape(b"abc") == {"chars": 3}
    assert content_shape({"query": "secret", "limit": 5}) == {"keys": ["limit", "query"]}
    assert content_shape(["a", "b"]) == {"items": 2}
    assert content_shape(None) is None
    assert content_shape(3.5) == {"type": "float"}


def test_a_developer_stack_with_the_switch_at_debug_logs_the_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_STACK_KIND", "developer")
    monkeypatch.setenv("MOTET_LOG_CONTENT", "1")
    monkeypatch.setenv("MOTET_LOG_LEVEL", "debug")
    assert content_shape({"query": "find my tax return"}) == {"query": "find my tax return"}


@pytest.mark.parametrize("kind, switch, level", [
    ("production", "1", "DEBUG"),   # a production stack: never
    ("", "1", "DEBUG"),             # unset is production
    ("developer", "", "DEBUG"),     # the switch off
    ("developer", "1", "INFO"),     # not at DEBUG
])
def test_the_value_stays_out_without_all_three(monkeypatch: pytest.MonkeyPatch, kind: str, switch: str,
                                               level: str) -> None:
    monkeypatch.setenv("MOTET_STACK_KIND", kind)
    monkeypatch.setenv("MOTET_LOG_CONTENT", switch)
    monkeypatch.setenv("MOTET_LOG_LEVEL", level)
    assert content_shape("find my tax return") == {"chars": 18}


def test_a_production_process_refuses_to_start_with_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.utils.env import StackPolicyError, enforce_stack_policy

    monkeypatch.setenv("MOTET_LOG_CONTENT", "1")
    with pytest.raises(StackPolicyError, match="MOTET_LOG_CONTENT"):
        enforce_stack_policy("worker")
    monkeypatch.setenv("MOTET_STACK_KIND", "developer")
    enforce_stack_policy("worker")
