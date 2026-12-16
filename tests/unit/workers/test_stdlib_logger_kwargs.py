"""
Motet - Stdlib Logger Kwargs Guard Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-23

Description:
    Stdlib loggers must not be called structlog-style.
    ``logging.Logger.info("event", worker_id=...)`` raises TypeError, but
    only when the level is enabled, so the bug hides wherever stdlib
    logging is unconfigured (WARNING) and takes a process down where it is
    configured, such as a Firecracker worker seat that enables INFO on
    wake. This test scans the runtime source for the pattern.

Dependencies:
    - ast and pathlib: every motet/**/*.py is parsed; names bound by
      ``logging.getLogger(...)`` are collected and level calls on them are
      checked for keywords outside exc_info / extra / stack_info /
      stacklevel

Usage:
    pytest tests/unit/workers/test_stdlib_logger_kwargs.py -q

Notes:
    - Static: the scanned modules are never imported.
    - Files that do not parse are skipped; logger names are matched as a
      bare name or an attribute (self.logger).
    - The failure message lists file:line and the offending keywords.
"""

from __future__ import annotations

import ast
import pathlib

ALLOWED = {"exc_info", "extra", "stack_info", "stacklevel"}
LEVELS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
ROOT = pathlib.Path(__file__).resolve().parents[3] / "motet"


def _stdlib_logger_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            func = node.value.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "getLogger"
                and isinstance(func.value, ast.Name)
                and func.value.id == "logging"
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
                    elif isinstance(target, ast.Attribute):
                        names.add(target.attr)
    return names


def test_no_stdlib_logger_is_called_with_event_kwargs() -> None:
    offenders: list[str] = []
    for path in ROOT.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
        names = _stdlib_logger_names(tree)
        if not names:
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in LEVELS:
                continue
            base = node.func.value
            name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", None)
            if name not in names:
                continue
            bad = [k.arg for k in node.keywords if k.arg and k.arg not in ALLOWED]
            if bad:
                offenders.append(f"{path.relative_to(ROOT.parent)}:{node.lineno} {bad}")
    assert not offenders, "stdlib logger called with structlog kwargs:\n" + "\n".join(offenders)
