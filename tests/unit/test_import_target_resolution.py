"""
Motet - Import Target Resolution Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Verifies that every `from motet... import` in the tree names a module
    that exists on disk — including the ones nested inside functions.

    A module-level import that names nothing fails loudly: the module will
    not import and the suite goes red. A *function-local* import does not.
    It sits there resolving to nothing until someone calls that function,
    and then it raises ModuleNotFoundError in front of whoever called it.

    This is not hypothetical. Moving motet.core.tools.mcp_motet to
    motet.core.mcp (2026-09-19) left eight such imports behind — five in
    the OAuth tool paths, three in the v1 MCP API — because they spell the
    package relatively (`from ...tools.mcp_motet.proxy...`,
    `from ....core.tools.mcp_motet.manager...`) and a rewrite of the
    absolute path never saw them. The whole unit suite passed; every one
    of them would have raised the first time an OAuth flow ran.

    The companion guard in test_patch_target_resolution.py does the same
    job for mock.patch strings. Between them, a package move has to be
    wrong in a way neither AST can see before it reaches anyone.

Dependencies:
    - ast: finds imports without executing them

Usage:
    pytest tests/unit/test_import_target_resolution.py

Notes:
    - Resolution is by FILE, not by importlib. find_spec() executes parent
      package __init__ modules, which here means real vault and registry
      setup — a test that needs a master key to tell you about a typo is
      not a test you can run.
    - Only targets under `motet.` are checked; third-party and optional
      dependencies are somebody else's problem.
    - There is no quarantine list: a dangling import is fixed or deleted at
      the call site.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterator, List, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SEARCH_ROOTS = ("motet", "tests", "scripts")


def _module_exists(dotted: str) -> bool:
    """Is there a file (or package) on disk for this dotted path?"""
    base = REPO_ROOT.joinpath(*dotted.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _import_targets(path: Path) -> Iterator[Tuple[str, int]]:
    """Yield (dotted_target, lineno) for each `from motet... import` in a file.

    ast.walk reaches imports at any depth, which is the point: the ones
    inside function bodies are exactly the ones nothing else checks.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return
    parts = list(path.relative_to(REPO_ROOT).with_suffix("").parts)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            # `from ..foo import x` in a/b/c.py means a.foo
            base = parts[: -node.level]
            target = ".".join(base + ([node.module] if node.module else []))
        else:
            target = node.module or ""
        if target.startswith("motet."):
            yield target, node.lineno


def _all_imports() -> List[Tuple[str, int, str]]:
    found: List[Tuple[str, int, str]] = []
    for root in SEARCH_ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*.py")):
            rel = str(path.relative_to(REPO_ROOT))
            for target, lineno in _import_targets(path):
                found.append((rel, lineno, target))
    return found


IMPORTS = _all_imports()


def test_the_scan_finds_imports_at_all() -> None:
    """A resolver that silently matches nothing would pass forever."""
    assert len(IMPORTS) > 500, f"only {len(IMPORTS)} motet imports found; scan is broken"


@pytest.mark.parametrize(
    ("source", "lineno", "target"),
    [pytest.param(*i, id=f"{Path(i[0]).name}:{i[1]}") for i in IMPORTS],
)
def test_import_target_exists(source: str, lineno: int, target: str) -> None:
    assert _module_exists(target), (
        f"{source}:{lineno} imports '{target}', which is not on disk. "
        "If a package moved, this import was missed — check for a relative "
        "spelling the path rewrite did not match."
    )
