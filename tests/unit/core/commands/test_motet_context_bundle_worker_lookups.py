"""
Motet - MotetContext Lookups on a Bundle Worker Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    A hosted bundle's worker holds its own bundle's parts only. Its
    ``agents.get``, ``models.list`` / ``get`` and ``workflows.list`` /
    ``get`` therefore ask a standard worker, which holds every bundle's,
    through the list commands; on a standard worker they read the local
    registries as before. Another bundle's tools and commands get proxies
    on a bundle worker, so its code can call them.

Dependencies:
    - motet.core.commands.context.helpers: the resource helpers
    - motet.core.bundles.hosted_proxies: register_hosted_proxies
    - tests.unit.test_bundle_loading.isolate_registries

Usage:
    pytest tests/unit/core/commands/test_motet_context_bundle_worker_lookups.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

from motet.core.commands.context.core import MotetContext
from tests.unit.test_bundle_loading import isolate_registries  # noqa: F401 - autouse

pytestmark = pytest.mark.unit


def _bundle_worker_context(monkeypatch: pytest.MonkeyPatch, answers: Dict[str, Any]) -> MotetContext:
    monkeypatch.setenv("MOTET_WORKER_BUNDLE_ID", "sales")
    motet = MotetContext(task_id="task-1", tenant_id="acme", worker_context={})
    sent: List[str] = []

    def _do(command: Any, data: Any = None, **_kwargs: Any) -> Any:
        name = command.__command_type__
        sent.append(name)
        return answers[name]

    motet.do = Mock(side_effect=_do)
    motet.sent = sent  # type: ignore[attr-defined]
    return motet


def test_on_a_bundle_worker_the_lookups_ask_a_standard_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    motet = _bundle_worker_context(monkeypatch, {
        "core.agent_list": {"agents": [{"qualified_id": "crm.researcher", "agent_id": "researcher", "bundle_id": "crm"}]},
        "core.workflow_list": {"workflows": [{"workflow_id": "crm.enrich", "name": "enrich", "step_count": 2}]},
        "core.model_list": {"models": [{"provider": "openai", "name": "gpt-5", "capabilities": ["chat"]}]},
    })
    assert motet.agents.get("crm.researcher")["bundle_id"] == "crm"
    assert motet.agents.get("nobody") is None
    assert motet.workflows.list() == ["crm.enrich"]
    assert motet.workflows.get("crm.enrich")["step_count"] == 2 and motet.workflows.get("crm.other") is None
    assert motet.models.list()[0]["name"] == "gpt-5"
    assert motet.models.get("openai", "gpt-5")["capabilities"] == ["chat"] and motet.models.get("openai", "x") is None
    assert set(motet.sent) == {"core.agent_list", "core.workflow_list", "core.model_list"}


def test_on_a_standard_worker_the_lookups_read_the_local_registries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_WORKER_BUNDLE_ID", raising=False)
    motet = MotetContext(task_id="task-1", tenant_id="acme", worker_context={})
    motet.do = Mock(side_effect=AssertionError("a standard worker does not ask"))
    assert motet.workflows.get("crm.enrich") is None
    assert motet.models.get("openai", "no-such-model") is None
    assert motet.agents.get("crm.researcher") is None
    assert not motet.do.called


def test_another_bundles_tools_and_commands_get_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.hosted_proxies import register_hosted_proxies
    from motet.core.tools import registry as tool_registry

    commands, tools = register_hosted_proxies("crm", [
        {"kind": "tool", "name": "crm.lookup", "description": "a tool", "schema": {}},
        {"kind": "tool", "name": "crm.research.run", "description": "not a tool name", "schema": {}},
        {"kind": "command", "name": "crm.enrich", "description": "a command", "schema": {}},
        {"kind": "command", "name": "crm.a.b", "description": "not a command name", "schema": {}},
        {"kind": "workflow", "name": "crm.flow"},
    ])
    assert commands == ["crm.enrich"] and tools == ["crm.lookup"]
    assert tool_registry.get("crm.lookup") is not None and tool_registry.get("crm.research.run") is None
