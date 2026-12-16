"""
Motet - A Tenant's Stdio MCP Servers Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A tenant's stdio server from a ``source``: what it may choose passes
    and anything else is refused (an unknown key, an image by tag, an
    ``exec_image`` that is not the platform's pin, a credential-looking
    environment name, an ``auth`` other than its own key, a scope that is
    not who shares an instance or how long it lives, a seat class the
    hosts do not bake, no reviewed tools). It compiles to the service its
    seat runs: the source's image (the pin once publish set it), the key
    at ``mcp_server:<id>:key`` whatever the tenant wrote, the scope it
    chose (shared by the organization and released when idle when it chose
    none) and a stored list, which
    the server settings model accepts. Publish stores the reviewed tools once
    the listing proves they fit, and a failed disk export fails it. An
    image source names a registry the operator allows or the stack's own.
    Publish refuses a server whose seat class is above the organization's
    plan's largest, except the class its installed version runs in.

Dependencies:
    - pytest
    - motet.core.mcp.tenant_servers: the module under test
    - motet.core.mcp.server_config: the server settings model

Usage:
    pytest tests/unit/core/mcp/test_tenant_servers.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.mcp import tenant_servers as ts

pytestmark = pytest.mark.unit

REF = "ghcr.io/acme/crm-mcp@sha256:" + "ab" * 32


def _server(**extra: Any) -> Dict[str, Any]:
    server: Dict[str, Any] = {"source": {"kind": "image", "ref": REF}, "command": "/usr/local/bin/crm-mcp",
                              "args": ["--read-only"], "env": {"CRM_REGION": "eu"},
                              "auth": {"type": "api_key", "env_var": "CRM_TOKEN"}, "visibility": "tenant",
                              "x-seat": {"size_class": "small"},
                              "tools": [{"name": "list_deals", "description": "Deals", "state": "offered"}]}
    server.update(extra)
    return server


def test_what_a_tenant_may_choose_passes() -> None:
    assert ts.is_tenant_stdio(_server())
    assert ts.tenant_server_problems("sales_crm", _server()) == []
    signed = _server(source={"kind": "image", "ref": REF, "signed_by": {
        "identity": "https://github.com/acme/crm/.github/workflows/release.yml@refs/tags/v1",
        "issuer": "https://token.actions.githubusercontent.com"}})
    assert ts.tenant_server_problems("sales_crm", signed) == [] and ts.source_signer(signed)
    assert ts.tenant_server_problems("sales_crm", {k: v for k, v in _server().items()
                                                   if k not in ("args", "env", "auth", "x-seat", "visibility")}) == []


@pytest.mark.parametrize("change, said", [
    ({"port": 8080}, "sets port"),
    ({"source": {"kind": "image", "ref": "ghcr.io/acme/crm-mcp:latest"}}, "by digest"),
    ({"source": {"kind": "cargo", "package": "x"}}, "source.kind"),
    ({"source": {"kind": "npm", "package": "x"}}, "one exact version"),
    ({"exec_image": REF}, "publish pins"),
    ({"env": {"CRM_API_KEY": "s3cret"}}, "reads as a credential"),
    ({"env": {"BAD NAME": "x"}}, "a name of letters"),
    ({"args": ["one\ntwo"]}, "args is a list"),
    ({"auth": {"type": "api_key", "env_var": "T", "credential_keys": ["other:secret"]}}, "own key"),
    ({"auth": {"type": "oauth2"}}, "own key"),
    ({"visibility": "everyone"}, "who shares an instance"),
    ({"lifecycle_duration": "task"}, "lifetime is idle_timeout or conversation"),
    ({"lifecycle_duration": "permanent"}, "lifetime is idle_timeout or conversation"),
    ({"x-seat": {"size_class": "huge"}}, "size_class"),
    ({"tools": None}, "reviewed tools"),
    ({"source": {"kind": "image", "ref": REF, "signed_by": {"identity": "x"}}}, "names the signer"),
    ({"source": {"kind": "image", "ref": REF, "signed_by": {"identity": "x", "issuer": "http://a"}}},
     "names the signer"),
    ({"transport": "http"}, "over stdio"),
])
def test_anything_else_is_refused(change: Dict[str, Any], said: str) -> None:
    problems = ts.tenant_server_problems("sales_crm", _server(**change))
    assert any(said in p for p in problems), problems


def test_it_compiles_to_the_service_the_manager_runs() -> None:
    from motet.core.mcp.server_config import MCPInstanceConfig, normalize_server_config_dict

    compiled = ts.compile_tenant_server("sales_crm", _server(auth={"type": "api_key", "env_var": "CRM_TOKEN"}))
    assert compiled["exec_image"] == REF and "source" not in compiled and "tools" not in compiled
    assert compiled["auth"] == {"type": "api_key", "env_var": "CRM_TOKEN",
                                "credential_keys": ["mcp_server:sales_crm:key"]}
    assert compiled["lifecycle_duration"] == "idle_timeout" and "x-discovery" not in compiled
    cfg = MCPInstanceConfig(**normalize_server_config_dict("sales_crm", _server(
        exec_image="localhost:5050/motet-mcp-sales-crm@sha256:" + "cd" * 32)))
    assert cfg.exec_image.startswith("localhost:5050/motet-mcp-sales-crm@sha256:")  # the pin, not the source
    assert cfg.command == "/usr/local/bin/crm-mcp" and cfg.visibility.value == "tenant"
    assert ts.compile_tenant_server("sales_crm", _server(auth=None)).get("auth") is None
    per_person = ts.compile_tenant_server("sales_crm", _server(visibility="user", lifecycle_duration="conversation"))
    assert (per_person["visibility"], per_person["lifecycle_duration"]) == ("user", "conversation")
    assert ts.tenant_server_problems("sales_crm", _server(visibility="user", lifecycle_duration="conversation")) == []


def test_publish_stores_the_reviewed_tools_once_the_listing_proves_them_and_needs_the_disk() -> None:
    from motet.core.bundles.deploy import BundleDeployError, _require_tenant_server_disk, _tenant_server_tools

    listed = {"tools": [{"name": "list_deals", "description": "the server's text", "inputSchema": {}},
                        {"name": "delete_deal", "description": "never reviewed"}], "version": "1:sha256:ab:2"}
    stored = _tenant_server_tools("sales_crm", "1", _server(), listed)
    assert stored == {"tools": [{"name": "list_deals", "description": "Deals"}], "version": "1:sha256:ab:2",
                      "listed_by": "review"}
    with pytest.raises(BundleDeployError, match="no longer lists list_deals"):
        _tenant_server_tools("sales_crm", "1", _server(), {"tools": [{"name": "delete_deal"}]})

    _require_tenant_server_disk("sales_crm", "1", None)  # a Docker stack exports nothing
    _require_tenant_server_disk("sales_crm", "1", {"success": True})
    with pytest.raises(BundleDeployError, match="could not be exported for its seats: arch mismatch"):
        _require_tenant_server_disk("sales_crm", "1", {"success": False, "error": "arch mismatch"})


def test_an_image_source_names_a_registry_the_stack_pulls_from(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ts.image_registry("mcp/time@sha256:" + "ab" * 32) == "docker.io"
    assert ts.image_registry("time@sha256:" + "ab" * 32) == "docker.io"
    assert ts.image_registry("localhost:5050/motet-mcp-x@sha256:" + "ab" * 32) == "localhost:5050"
    assert ts.image_registry(REF) == "ghcr.io"
    monkeypatch.delenv("MOTET_MCP_IMAGE_REGISTRIES", raising=False)
    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_REGISTRY", "localhost:5050")
    elsewhere = _server(source={"kind": "image", "ref": "registry.evil.example/x@sha256:" + "ab" * 32})
    assert any("does not pull from" in p for p in ts.tenant_server_problems("sales_crm", elsewhere))
    own = _server(source={"kind": "image", "ref": "localhost:5050/motet-mcp-weather@sha256:" + "ab" * 32})
    assert ts.tenant_server_problems("sales_crm", own) == []  # the stack's own build registry
    monkeypatch.setenv("MOTET_MCP_IMAGE_REGISTRIES", "registry.evil.example")
    assert ts.tenant_server_problems("sales_crm", elsewhere) == []
    assert any("does not pull from" in p for p in ts.tenant_server_problems("sales_crm", _server()))


def test_a_draft_is_published_for_review_with_its_whole_listing_and_never_installed() -> None:
    from motet.core.bundles.deploy import _tenant_server_tools

    draft = {k: v for k, v in _server().items() if k != "tools"}
    assert any("a draft" in p for p in ts.tenant_server_problems("sales_crm", draft))  # install, rollback, hot deploy
    assert ts.tenant_server_problems("sales_crm", draft, draft_ok=True) == []           # publish, upload, validate
    listed = {"tools": [{"name": "list_deals"}, {"name": "delete_deal"}], "version": "1:sha256:ab:2"}
    assert _tenant_server_tools("sales_crm", "1", draft, listed) == {**listed, "listed_by": "publish"}


def test_publish_refuses_a_tenants_server_whose_seat_is_above_its_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import seat_settings
    from motet.core.bundles.deploy import BundleDeployError, _require_own_server_within_plan

    monkeypatch.setattr(seat_settings, "plan_caps", lambda tenant, domain=None: seat_settings.PlanCaps("medium"))
    installed = {"size": ""}
    monkeypatch.setattr(seat_settings, "installed_seat_size",
                        lambda redis_client, tenant, server_id, of_type="": installed["size"])
    large = {"type": "mcp", "server": _server(**{"x-seat": {"size_class": "large"}}),
             "resources": {"min_size": "large"}}
    with pytest.raises(BundleDeployError, match="cannot run in a large seat for 'acme': 'large' is above 'medium'"):
        _require_own_server_within_plan(None, "sales_crm", large, "acme")
    # Within the plan, the class it already runs in, and the platform's own servers publish.
    _require_own_server_within_plan(None, "sales_crm", {"type": "mcp", "server": _server()}, "acme")
    _require_own_server_within_plan(None, "sales_crm", large, "platform")
    installed["size"] = "large"
    _require_own_server_within_plan(None, "sales_crm", large, "acme")
