"""
Motet - Agent For Tenant Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Unit tests for ``agent_for_tenant``: how a process that loads no bundles
    (the API) resolves the agent a request names for an organization. The
    process registry answers for the core agents; a bundle's agent, its
    aliases and its config come from the catalogs of the bundles the
    organization has installed, are never added to the process registry,
    and are kept until the generation of a registry the organization sees
    moves. Also the chat route's use of it.

Dependencies:
    - motet.core.agents.discovery: agent_for_tenant, forget_installed_agents, principal_may_access_agent
    - motet.core.agents.registry: AgentConfigRegistry
    - motet.interfaces.api.v1.chat: _chat_agent

Usage:
    pytest tests/unit/core/agents/test_agent_for_tenant.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest

from motet.core.agents import discovery
from motet.core.agents.discovery import agent_for_tenant, forget_installed_agents, principal_may_access_agent
from motet.core.agents.registry import AgentConfig, AgentConfigRegistry
from motet.interfaces.api.v1 import chat as chat_api


def _catalog(namespace: str, agents: List[Dict[str, Any]]) -> Dict[str, Any]:
    """A bundle's catalog as a publish writes it: qualified agent ids and the raw configs."""
    return {
        "bundle_type": "app",
        "namespace": namespace,
        "agents": sorted(f"{namespace}.{a['agent_id']}" for a in agents),
        "agent_configs": agents,
    }


def _support(prompt: str = "Help.") -> Dict[str, Any]:
    return _catalog("support", [
        {"agent_id": "helper", "display_name": "Helper", "system_prompt": prompt, "aliases": ["helper", "helpdesk"],
         "allowed_surface_ids": ["support_portal"]},
        {"agent_id": "staff", "display_name": "Staff", "system_prompt": "Help staff.", "allowed_roles": ["support-staff"]},
    ])


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> AgentConfigRegistry:
    """A process registry that holds the core agents only, as the API's does."""
    held = AgentConfigRegistry()
    held.register_agent(AgentConfig(agent_id="default", system_prompt="You are helpful.", aliases=["agent", "default"]))
    held.register_agent(AgentConfig(agent_id="subagent", system_prompt="You are a subagent."))
    monkeypatch.setattr(discovery, "get_agent_registry", lambda: held)
    return held


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch, registry: AgentConfigRegistry) -> Iterator[SimpleNamespace]:
    """Organizations' installed bundles and registry generations. Counts each read.

    acme and globex each have a support bundle of their own; initech has none.
    """
    state = SimpleNamespace(
        catalogs={"acme": {"support-bundle": _support()}, "globex": {"support-bundle": _support("Help globex.")}},
        generations={"acme": "4", "globex": "2", "initech": "0", "platform": "7"},
        catalog_reads=[], generation_reads=[], fail=None,
    )

    def _catalogs(_client: Any, tenant_id: Any = None) -> Dict[str, Dict[str, Any]]:
        if state.fail is not None:
            raise state.fail
        state.catalog_reads.append(tenant_id)
        return state.catalogs.get(tenant_id, {})

    def _generation(_client: Any, owner: Any) -> str:
        if state.fail is not None:
            raise state.fail
        state.generation_reads.append(owner)
        return state.generations[owner]

    monkeypatch.setattr("motet.core.bundles.bundle_catalog._list_all_catalogs", _catalogs)
    monkeypatch.setattr("motet.core.bundles.bundle_registry.generation", _generation)
    monkeypatch.setattr("motet.core.bundles.registry_views.read_owners", lambda _client, tenant_id=None: [tenant_id, "platform"])
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda _name: object())
    forget_installed_agents()
    yield state
    forget_installed_agents()


# --- what a name resolves to ---


@pytest.mark.parametrize("raw_id", [None, "", "default", "agent", "core.default"])
def test_a_core_agent_comes_from_the_process_registry_without_a_read(stack: SimpleNamespace, raw_id: Any) -> None:
    qualified_id, config = agent_for_tenant(raw_id, "acme")

    assert qualified_id == "core.default" and config is not None and config.agent_id == "default"
    assert stack.catalog_reads == [] and stack.generation_reads == []


def test_an_unknown_core_agent_is_none_without_a_read(stack: SimpleNamespace) -> None:
    assert agent_for_tenant("core.nope", "acme") == ("core.nope", None)
    assert stack.catalog_reads == [] and stack.generation_reads == []


def test_a_bare_core_name_is_the_core_agent(stack: SimpleNamespace) -> None:
    qualified_id, config = agent_for_tenant("subagent", "acme")

    assert qualified_id == "core.subagent" and config is not None
    assert stack.catalog_reads == ["acme"]  # no agent registered here claims the name, so acme's aliases are asked


def test_a_bundle_agent_comes_from_the_organizations_catalog(stack: SimpleNamespace, registry: AgentConfigRegistry) -> None:
    qualified_id, config = agent_for_tenant("support.helper", "acme")

    assert qualified_id == "support.helper"
    assert config is not None and config.agent_id == "helper"
    assert config.bundle_id == "support-bundle" and config.namespace == "support"
    assert config.allowed_surface_ids == ["support_portal"]
    assert registry.get("support.helper") is None  # nothing from a catalog joins the process registry


def test_a_bundle_agents_alias_resolves_to_it(stack: SimpleNamespace) -> None:
    for alias in ("helper", "helpdesk"):
        qualified_id, config = agent_for_tenant(alias, "acme")
        assert qualified_id == "support.helper" and config is not None and config.agent_id == "helper"

    assert agent_for_tenant("helpdesk", "initech") == ("helpdesk", None)  # initech has no such bundle
    assert agent_for_tenant("staff", "acme") == ("staff", None)  # an agent's bare id is not an alias


def test_a_bundle_agent_keeps_its_allowed_roles(stack: SimpleNamespace) -> None:
    config = agent_for_tenant("support.staff", "acme")[1]

    assert config is not None
    assert principal_may_access_agent(config, ["support-staff"], tenant_id="acme") is True
    assert principal_may_access_agent(config, ["member"], tenant_id="acme") is False


def test_an_agent_the_organization_does_not_have_is_none(stack: SimpleNamespace) -> None:
    assert agent_for_tenant("support.helper", "initech") == ("support.helper", None)
    assert agent_for_tenant("support.nope", "acme") == ("support.nope", None)
    assert agent_for_tenant("support.helper", None) == ("support.helper", None)  # no organization, no bundles
    assert None not in stack.catalog_reads


def test_two_organizations_each_get_their_own_agent_of_one_name(stack: SimpleNamespace) -> None:
    acme = agent_for_tenant("support.helper", "acme")[1]
    globex = agent_for_tenant("support.helper", "globex")[1]

    assert acme is not None and globex is not None
    assert acme.system_prompt == "Help." and globex.system_prompt == "Help globex."


# --- what a worker would not register is left out ---


def test_an_agent_whose_config_does_not_validate_is_left_out(stack: SimpleNamespace) -> None:
    stack.catalogs["acme"] = {"support-bundle": _catalog("support", [
        {"agent_id": "broken", "system_prompt": "x", "max_iterations": "many"},
        {"agent_id": "helper", "system_prompt": "Help."},
    ])}

    assert agent_for_tenant("support.broken", "acme") == ("support.broken", None)
    assert agent_for_tenant("support.helper", "acme")[1] is not None


def test_an_agent_whose_alias_is_already_held_is_left_out(stack: SimpleNamespace) -> None:
    stack.catalogs["acme"] = {
        "a-bundle": _catalog("alpha", [{"agent_id": "one", "system_prompt": "x", "aliases": ["shared"]}]),
        "b-bundle": _catalog("beta", [
            {"agent_id": "two", "system_prompt": "x", "aliases": ["shared"]},   # alpha.one holds it
            {"agent_id": "three", "system_prompt": "x", "aliases": ["agent"]},  # core.default holds it
            {"agent_id": "four", "system_prompt": "x", "aliases": ["mine"]},
        ]),
    }

    assert agent_for_tenant("shared", "acme")[0] == "alpha.one"
    assert agent_for_tenant("beta.two", "acme") == ("beta.two", None)
    assert agent_for_tenant("beta.three", "acme") == ("beta.three", None)
    assert agent_for_tenant("agent", "acme")[0] == "core.default"
    assert agent_for_tenant("mine", "acme")[0] == "beta.four"


# --- kept until a registry's generation moves ---


def test_an_organizations_agents_are_read_once_per_generation(stack: SimpleNamespace) -> None:
    for _ in range(3):
        assert agent_for_tenant("support.helper", "acme")[1] is not None
        assert agent_for_tenant("helpdesk", "acme")[0] == "support.helper"

    assert stack.catalog_reads == ["acme"]
    assert stack.generation_reads == ["acme", "platform"] * 6  # each lookup asks only the generations


@pytest.mark.parametrize("moved", ["acme", "platform"])
def test_a_moved_generation_reads_the_agents_again(stack: SimpleNamespace, moved: str) -> None:
    assert agent_for_tenant("support.helper", "acme")[1].system_prompt == "Help."  # type: ignore[union-attr]

    stack.catalogs["acme"] = {"support-bundle": _support("Help, version two.")}
    assert agent_for_tenant("support.helper", "acme")[1].system_prompt == "Help."  # type: ignore[union-attr]

    stack.generations[moved] = "99"
    assert agent_for_tenant("support.helper", "acme")[1].system_prompt == "Help, version two."  # type: ignore[union-attr]
    assert stack.catalog_reads == ["acme", "acme"]


def test_an_uninstalled_bundles_agent_is_gone_at_the_next_generation(stack: SimpleNamespace) -> None:
    assert agent_for_tenant("support.helper", "acme")[1] is not None

    stack.catalogs["acme"] = {}
    stack.generations["acme"] = "5"

    assert agent_for_tenant("support.helper", "acme") == ("support.helper", None)
    assert agent_for_tenant("helpdesk", "acme") == ("helpdesk", None)


def test_only_so_many_organizations_are_kept(stack: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery, "INSTALLED_AGENTS_KEPT", 2)

    for tenant in ("acme", "globex", "acme", "initech"):   # globex was read longest ago when initech arrives
        agent_for_tenant("support.helper", tenant)
    stack.catalog_reads.clear()
    for tenant in ("acme", "initech", "globex"):
        agent_for_tenant("support.helper", tenant)

    assert stack.catalog_reads == ["globex"]


def test_forgetting_reads_again(stack: SimpleNamespace) -> None:
    agent_for_tenant("support.helper", "acme")
    forget_installed_agents()
    agent_for_tenant("support.helper", "acme")

    assert stack.catalog_reads == ["acme", "acme"]


# --- registries that do not answer ---


def test_unreadable_registries_raise_and_nothing_is_kept(stack: SimpleNamespace) -> None:
    stack.fail = ConnectionError("valkey down")
    for raw_id in ("support.helper", "helpdesk"):
        with pytest.raises(ConnectionError):
            agent_for_tenant(raw_id, "acme")
    assert agent_for_tenant("core.default", "acme")[1] is not None  # a core agent needs no read

    stack.fail = None
    assert agent_for_tenant("support.helper", "acme")[1] is not None
    assert stack.catalog_reads == ["acme"]


# --- the chat route ---


def test_chat_resolves_the_agent_through_the_same_lookup(stack: SimpleNamespace) -> None:
    assert chat_api._chat_agent(None, "acme")[::2] == ("core.default", True)
    qualified_id, config, read = chat_api._chat_agent("helpdesk", "acme")
    assert (qualified_id, read) == ("support.helper", True) and config.allowed_surface_ids == ["support_portal"]
    assert chat_api._chat_agent("support.helper", "initech") == ("support.helper", None, True)
    assert chat_api._chat_agent("core.nope", "acme") == ("core.nope", None, True)


def test_chat_lets_the_turn_decide_when_the_registries_do_not_answer(stack: SimpleNamespace) -> None:
    stack.fail = ConnectionError("valkey down")

    assert chat_api._chat_agent("support.helper", "acme") == ("support.helper", None, False)
