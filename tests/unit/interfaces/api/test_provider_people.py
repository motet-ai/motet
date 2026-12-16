"""
Motet - Provider people rule tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    What the API holds a person an identity provider signed in to,
    inside the routes their role opens: the provider's project, one of
    its surfaces, no turn overrides, accounts that serve their own
    project only, and the agents of its surfaces. Also the CORS answers
    a provider's origin gets, next to the stack's own.

Dependencies:
    - motet.interfaces.api.shared.provider_people / provider_origins / projects: the code under test
    - tests.fixtures.identity_providers: a provider and the in-memory record

Usage:
    pytest tests/unit/interfaces/api/test_provider_people.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from motet.core.commands.public_errors import PublicErrorException
from motet.core.security.identity_providers import forget_providers
from motet.core.types import Principal
from motet.interfaces.api.shared.provider_origins import ProviderOriginCors
from motet.interfaces.api.shared.provider_people import (
    agents_on_surfaces, entry_every_project, picker_fields, pinned_project, provider_of, provider_surface, refuse_turn_overrides,
)
from tests.fixtures.identity_providers import ORIGIN, a_provider, install

PERSON = Principal(id="idp:portal:user-17", roles=["limited"], tenant_id="acme", project_id="support",
                   claims={"provider": "portal"})
MEMBER = Principal(id="ada", roles=[], tenant_id="acme", project_id="default")


def _refusal(call: Any) -> Any:
    with pytest.raises(PublicErrorException) as caught:
        call()
    return caught.value.error


@pytest.fixture
def provider(memory_records: Dict[str, Any]) -> Any:
    memory_records["tenant"].seed("acme", "support", "research")
    install(a_provider(surfaces=["partner_portal", "help_widget"]))
    return memory_records["identity_providers"]


def test_a_turn_runs_on_one_of_the_providers_surfaces(provider: Any) -> None:
    assert provider_surface(PERSON, None) == "partner_portal"  # none named: the provider's first
    assert provider_surface(PERSON, "Help_Widget") == "help_widget"
    refused = _refusal(lambda: provider_surface(PERSON, "demo_chat"))
    assert (refused.http_status, refused.code) == (403, "access_denied")
    # Anyone else names whatever surface the route then checks.
    assert provider_surface(MEMBER, "demo_chat") == "demo_chat" and provider_surface(MEMBER, None) is None


def test_a_person_whose_provider_is_gone_or_disabled_is_refused(provider: Any) -> None:
    assert provider_of(PERSON).provider_id == "portal" and provider_of(MEMBER) is None
    provider.set_disabled("acme", "portal", True)
    forget_providers("acme")
    assert _refusal(lambda: provider_of(PERSON)).http_status == 403
    provider.delete("acme", "portal")
    forget_providers("acme")
    assert _refusal(lambda: provider_surface(PERSON, None)).http_status == 403
    provider.fail = RuntimeError("catalog down")
    forget_providers("acme")
    assert _refusal(lambda: provider_of(PERSON)).http_status == 503


def test_a_providers_person_sends_no_overrides_and_keeps_accounts_in_their_project() -> None:
    assert _refusal(lambda: refuse_turn_overrides(PERSON, {"model": "big"})).http_status == 400
    refuse_turn_overrides(PERSON, None)
    refuse_turn_overrides(MEMBER, {"model": "big"})
    assert _refusal(lambda: entry_every_project(PERSON, True)).http_status == 400
    assert entry_every_project(PERSON, None) is False and entry_every_project(PERSON, False) is False
    assert entry_every_project(MEMBER, None) is None and entry_every_project(MEMBER, True) is True
    assert pinned_project(PERSON) == "support" and pinned_project(MEMBER) is None


def test_the_agent_list_is_the_agents_of_the_providers_surfaces() -> None:
    agents = [SimpleNamespace(agent_id="everywhere", allowed_surface_ids=None),
              SimpleNamespace(agent_id="portal", allowed_surface_ids=["partner_portal", "demo_chat"]),
              SimpleNamespace(agent_id="internal", allowed_surface_ids=["demo_chat"]),
              SimpleNamespace(agent_id="nowhere", allowed_surface_ids=[])]
    assert [a.agent_id for a in agents_on_surfaces(agents, ["partner_portal"])] == ["everywhere", "portal"]


def test_an_agent_is_listed_by_what_a_picker_shows_and_whether_it_offers_it() -> None:
    from motet.interfaces.api.v1.agents import AgentListItem

    agent = AgentListItem(qualified_id="core.subagent", agent_id="subagent", display_name="Subagent", description="Runs a brief",
                          selectable=False, system_prompt="secret", allowed_roles=["member"], allowed_surface_ids=["demo_chat"])
    shown = AgentListItem(**picker_fields(agent))
    assert shown.selectable is False
    assert shown.model_dump(exclude_defaults=True) == {
        "qualified_id": "core.subagent", "agent_id": "subagent", "display_name": "Subagent", "description": "Runs a brief",
        "selectable": False,
    }


def test_a_providers_person_works_only_in_the_providers_project(provider: Any) -> None:
    from motet.interfaces.api.shared.projects import with_request_project

    assert with_request_project(PERSON, None).project_id == "support"
    assert with_request_project(PERSON, "Support").project_id == "support"
    from motet.interfaces.api.shared.errors import PublicHTTPException

    with pytest.raises(PublicHTTPException) as refused:
        with_request_project(PERSON, "research")
    assert refused.value.status_code == 403 and "'support'" in str(refused.value.detail)
    assert with_request_project(MEMBER, "research").project_id == "research"


STACK_ORIGIN = "https://manage.motet.test"
HEADERS = ["Authorization", "Content-Type", "X-Motet-Organization"]


@pytest.fixture
def site(provider: Any) -> TestClient:
    """An app behind the stack's own CORS (one origin, with credentials) and the providers' CORS around it."""
    app = FastAPI()

    @app.get("/api/v1/thing")
    async def thing() -> Dict[str, Any]:
        return {"ok": True}

    app.add_middleware(CORSMiddleware, allow_origins=[STACK_ORIGIN], allow_credentials=True,
                       allow_methods=["GET", "POST"], allow_headers=HEADERS)
    app.add_middleware(ProviderOriginCors, static_origins=[STACK_ORIGIN], allow_methods=["GET", "POST"],
                       allow_headers=HEADERS)
    return TestClient(app)


def _preflight(site: TestClient, origin: str, headers: str = "authorization,x-motet-organization") -> Any:
    return site.options("/api/v1/thing", headers={"Origin": origin, "Access-Control-Request-Method": "GET",
                                                  "Access-Control-Request-Headers": headers})


def test_a_providers_origin_is_answered_without_credentials(site: TestClient) -> None:
    preflight = _preflight(site, ORIGIN, "authorization,x-motet-organization,last-event-id")
    assert preflight.status_code == 200 and preflight.headers["access-control-allow-origin"] == ORIGIN
    assert "access-control-allow-credentials" not in preflight.headers  # a bearer token, never the stack's cookie
    answer = site.get("/api/v1/thing", headers={"Origin": ORIGIN})
    assert answer.json() == {"ok": True} and answer.headers["access-control-allow-origin"] == ORIGIN
    assert "access-control-allow-credentials" not in answer.headers
    assert "Retry-After" in answer.headers["access-control-expose-headers"]
    assert _preflight(site, ORIGIN, "x-principal-id").status_code == 400  # not a header the stack lists


def test_the_stacks_own_origin_and_strangers_are_answered_as_before(site: TestClient, provider: Any) -> None:
    own = _preflight(site, STACK_ORIGIN)
    assert own.headers["access-control-allow-origin"] == STACK_ORIGIN
    assert own.headers["access-control-allow-credentials"] == "true"
    stranger = _preflight(site, "https://evil.example")
    assert stranger.status_code == 400 and "access-control-allow-origin" not in stranger.headers
    assert "access-control-allow-origin" not in site.get(
        "/api/v1/thing", headers={"Origin": "https://evil.example"}).headers
    # A disabled provider's origin is a stranger once the cached read is dropped.
    provider.set_disabled("acme", "portal", True)
    forget_providers()
    assert "access-control-allow-origin" not in _preflight(site, ORIGIN).headers


def test_origins_that_cannot_be_read_allow_nothing_new(site: TestClient, provider: Any) -> None:
    provider.fail = RuntimeError("catalog down")
    forget_providers()
    assert "access-control-allow-origin" not in _preflight(site, ORIGIN).headers
    assert site.get("/api/v1/thing", headers={"Origin": ORIGIN}).status_code == 200  # the request itself still runs
