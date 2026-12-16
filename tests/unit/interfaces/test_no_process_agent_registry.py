"""
Motet - The interfaces ask for an organization's agent, never the process registry (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    The API process loads no bundles, so its agent registry holds the core
    agents only. Code under ``motet/interfaces/`` that asks that registry
    about an agent gets nothing for a bundle's agent, and each caller then
    reads the miss its own way: unknown agent, allowed on every surface, no
    alias. ``agent_for_tenant`` (``motet.core.agents.discovery``) is the one
    lookup: the agent a request names, for the caller's organization, from
    the bundles it has installed.

    This scan fails when a module under ``motet/interfaces/`` names
    ``get_agent_registry`` or ``resolve_agent_id``.

Dependencies:
    - ast / pathlib: the scan of ``motet/interfaces/``

Usage:
    pytest tests/unit/interfaces/test_no_process_agent_registry.py -q
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import List

INTERFACES = Path(__file__).resolve().parents[3] / "motet" / "interfaces"
PROCESS_REGISTRY_NAMES = {"get_agent_registry", "resolve_agent_id"}


def _uses(tree: ast.AST) -> List[int]:
    """Lines where the module imports, reads or calls one of the process registry's names."""
    lines: List[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name in PROCESS_REGISTRY_NAMES for alias in node.names):
            lines.append(node.lineno)
        elif isinstance(node, ast.Name) and node.id in PROCESS_REGISTRY_NAMES:
            lines.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr in PROCESS_REGISTRY_NAMES:
            lines.append(node.lineno)
    return sorted(set(lines))


def test_the_scan_sees_an_import_a_call_and_an_attribute() -> None:
    source = (
        "from motet.core.agents import get_agent_registry\n"
        "import motet.core.agents as agents\n"
        "def f(raw):\n"
        "    return get_agent_registry().get(agents.resolve_agent_id(raw))\n"
        "def _resolve_agent_id(req):\n"
        "    return req.motet_agent_id\n"
    )

    assert _uses(ast.parse(source)) == [1, 4]


def test_no_interface_module_asks_the_process_agent_registry() -> None:
    found = {
        str(path.relative_to(INTERFACES.parent.parent)): lines
        for path in sorted(INTERFACES.rglob("*.py"))
        if "frontend" not in path.relative_to(INTERFACES).parts  # the web apps: no runtime Python, and node_modules
        and (lines := _uses(ast.parse(path.read_text(encoding="utf-8"))))
    }

    assert found == {}, (
        "These modules ask the process's agent registry, which holds no bundle agents in the API. "
        f"Use motet.core.agents.agent_for_tenant(raw_id, tenant_id): {found}"
    )
