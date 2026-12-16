"""
Motet - Example Bundles Call the Helpers with Their Named Options

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    Every ``MotetContext`` helper names its options, and a bundle process
    raises ``TypeError`` for a keyword a helper does not name. This test
    reads every example bundle (``motet-sdk/examples/bundles``), every test
    bundle (``tests/bundles``) and every Python sample in the onboarding
    docs without running them, finds each call of ``models.infer`` /
    ``stream``, ``agents.turn``, ``workflows.run`` / ``start``,
    ``schedules.create``, ``commands.run``, the ``vault`` reads and writes
    and ``do`` / ``join`` / ``apply`` / ``maybe`` / ``dispatch``, and holds
    its keywords and positional count to the signature of the SDK's
    ``RemoteMotetContext``, the context a hosted bundle's code receives.

Dependencies:
    - ast: the calls, read from the files
    - motet_sdk.process.remote_context: the signatures

Usage:
    pytest tests/unit/sdk/test_example_bundle_helper_options.py -q

Notes:
    - A call that spreads a dict (``create(**kwargs)``) cannot be read
      statically; it is counted, not checked. A doc sample that does not
      parse on its own is skipped, as is the lint fixture ``bad-lint``.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from motet_sdk.process import remote_context as remote

ROOT = Path(__file__).resolve().parents[3]
BUNDLE_ROOTS = (ROOT / "motet-sdk" / "examples" / "bundles", ROOT / "tests" / "bundles")
DOCS = ROOT / "docs" / "developer_onboarding"

HELPERS: Dict[str, Dict[str, Any]] = {
    "agents": {"turn": remote.RemoteAgentsHelper.turn},
    "models": {"infer": remote.RemoteModelsHelper.infer, "stream": remote.RemoteModelsHelper.stream},
    "workflows": {"run": remote.RemoteWorkflowsHelper.run, "start": remote.RemoteWorkflowsHelper.start},
    "schedules": {"create": remote.RemoteSchedulesHelper.create},
    "commands": {"run": remote.RemoteCommandsHelper.run},
    "vault": {name: getattr(remote.RemoteVaultHelper, name) for name in (
        "get_credential", "store_credential", "delete_credential", "get_shared_credential", "get_api_key",
        "get_bearer_token")},
    "lockbox": {"use": remote.RemoteLockboxHelper.use},
}
COMPOSE = {name: getattr(remote.RemoteMotetContext, name) for name in ("do", "join", "apply", "maybe", "dispatch")}
CONTEXT_NAMES = {"motet", "ctx", "context", "mc", "m"}


def _receiver(node: ast.AST) -> Optional[str]:
    """The helper a call is made on: ``motet.models`` -> ``models``; a bare ``vault`` name counts too."""
    if isinstance(node, ast.Attribute) and node.attr in HELPERS:
        return node.attr
    if isinstance(node, ast.Name) and node.id in HELPERS:
        return node.id
    return None


def _calls(tree: ast.AST) -> Iterator[Tuple[str, Any, ast.Call]]:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        method = node.func.attr
        helper = _receiver(node.func.value)
        if helper and method in HELPERS[helper]:
            yield f"{helper}.{method}", HELPERS[helper][method], node
        elif method in COMPOSE and isinstance(node.func.value, ast.Name) and node.func.value.id in CONTEXT_NAMES:
            yield method, COMPOSE[method], node


def _sources() -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    for root in BUNDLE_ROOTS:
        for path in sorted(root.rglob("*.py")):
            found.append((str(path.relative_to(ROOT)), path.read_text(encoding="utf-8")))
    for path in sorted(DOCS.glob("*.md")):
        for index, sample in enumerate(re.findall(r"```python\n(.*?)```", path.read_text(encoding="utf-8"), re.S)):
            found.append((f"{path.relative_to(ROOT)}#{index}", sample))
    return found


def _problems(where: str, name: str, fn: Any, call: ast.Call) -> List[str]:
    signature = inspect.signature(fn)
    params = [p for p in signature.parameters.values() if p.name != "self"]
    positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    keywords = {p.name for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}
    out: List[str] = []
    if len(call.args) > len(positional) and not any(isinstance(a, ast.Starred) for a in call.args):
        out.append(f"{where}:{call.lineno}: {name} takes {len(positional)} positional arguments, {len(call.args)} given")
    for keyword in call.keywords:
        if keyword.arg is not None and keyword.arg not in keywords:
            out.append(f"{where}:{call.lineno}: {name} has no option {keyword.arg!r} (it takes {sorted(keywords)})")
    return out


def test_examples_test_bundles_and_doc_samples_call_the_helpers_with_named_options() -> None:
    problems: List[str] = []
    checked = spread = 0
    for where, source in _sources():
        try:
            tree = ast.parse(source)
        except SyntaxError:
            if where.endswith(".py") and "/bad-lint/" not in where:
                raise
            continue  # the lint fixture's broken file, or a doc fragment that is not a whole module
        for name, fn, call in _calls(tree):
            checked += 1
            if any(k.arg is None for k in call.keywords):
                spread += 1
                continue
            problems.extend(_problems(where, name, fn, call))
    assert checked >= 40, checked  # the examples, the test bundles and the docs call the helpers a lot
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize("helper,method", [(h, m) for h, methods in HELPERS.items() for m in methods])
def test_no_helper_takes_free_keywords(helper: str, method: str) -> None:
    fn = HELPERS[helper][method]
    assert not any(p.kind == p.VAR_KEYWORD for p in inspect.signature(fn).parameters.values()), f"{helper}.{method}"
