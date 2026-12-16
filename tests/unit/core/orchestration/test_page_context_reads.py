"""
Motet - Manage page context reads tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``core.page_context`` and ``MANAGE_PAGE_READS``: a Manage route with a
    read calls that ``motet_admin.*`` tool and returns its result as the
    page's context; a route with none sends the raw page state; a failed
    read says so. Every mapped route is a route Manage's navigation has,
    and every read is a registered admin tool.

Dependencies:
    - motet.core.orchestration.turn.phases; motet.core.tools.builtin.admin_tools

Usage:
    pytest tests/unit/core/orchestration/test_page_context_reads.py -q
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

from motet.core.commands.command_data_classes import PageContextData
from motet.core.orchestration.turn.phases import MANAGE_PAGE_READS, page_context
from motet.core.tools.builtin.admin_tools import ADMIN_TOOLS

NAV_MODEL = (Path(__file__).resolve().parents[4]
             / "motet/interfaces/frontend/apps/ops-dashboard/src/layout/navModel.ts")


def _run(page: str, result: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    calls: List[str] = []

    def _execute(name: str, params: Dict[str, Any], **_kw: Any) -> Dict[str, Any]:
        calls.append(name)
        return result

    fake = SimpleNamespace(tools=SimpleNamespace(execute=_execute), role="motet-admin")
    data = PageContextData(context={"page_context": {"current_page": page, "page_state": {"entry": "x"}}})
    with patch("motet.core.orchestration.turn.phases.get_motet_context", return_value=fake):
        return page_context.__wrapped__(data), calls


def test_a_mapped_route_reads_its_tool() -> None:
    out, calls = _run("infrastructure/seats", {"status": "success", "result": {"workers": 3}})
    assert calls == ["motet_admin.get_worker_summary"]
    assert out["context_patch"] == {"page_context_source": "motet_admin.get_worker_summary"}
    assert '"workers": 3' in out["system_messages"][0]


def test_an_unmapped_route_sends_the_raw_page_state() -> None:
    out, calls = _run("home", {"status": "success", "result": {}})
    assert calls == []
    assert out["context_patch"] == {"page_context_source": "raw"}
    assert '"current_page": "home"' in out["system_messages"][0]


def test_a_failed_read_is_named() -> None:
    out, _calls = _run("tools/mcp-servers", {"status": "error", "error": "manager down"})
    assert out["context_patch"]["page_context_error"] == "manager down"
    assert "unavailable (manager down)" in out["system_messages"][0]


def test_every_read_is_an_admin_tool() -> None:
    names = {tool.name for tool in ADMIN_TOOLS}
    assert set(MANAGE_PAGE_READS.values()) <= names


def test_every_mapped_route_is_in_the_navigation() -> None:
    text = NAV_MODEL.read_text()
    paths = set(re.findall(r'path: "/([a-z/-]+)"', text))
    detail_routes = set(re.findall(r'^  "/([a-z-]+)": "/[a-z/-]+",$', text[text.index("DETAIL_ROUTES"):text.index("MOVED_ROUTES")], re.M))
    assert paths, "navModel.ts lists no paths"
    assert set(MANAGE_PAGE_READS) <= paths | detail_routes
