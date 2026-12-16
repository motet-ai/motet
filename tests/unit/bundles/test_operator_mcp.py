"""
Motet - The Operator's MCP Servers as mcp Bundles Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Each catalog file entry becomes one mcp bundle named and namespaced by
    its server id, its server.yaml the entry without service_id and
    x-build, which passes the platform's lint. The test servers are
    published only on a stack that names test tenants, for those (the
    one that changes its own tools is shared and takes no credential); every
    other server (playwright and google_workspace among them) is offered
    to every tenant and installed for the operator tenant only. The
    deployer pulls the catalog's images onto the app host and passes the
    test tenants: the env's, else acme on a dev stack, else none. The
    operator's Playwright browser, one per conversation, takes the
    per-conversation idle default (10 minutes), not a longer override. The
    ``github`` server offers its ``context`` toolset, whose ``get_me`` says
    whose account the caller's token is.

Dependencies:
    - motet.core.bundles.operator_mcp: the plan and the bundle files
    - motet.core.bundles.bundle_lint: the platform's lint gate
    - hosting.deployer.finish_deploy: the deploy's step

Usage:
    pytest tests/unit/bundles/test_operator_mcp.py -q
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from motet.core.bundles import operator_mcp

pytestmark = pytest.mark.unit

CATALOG = yaml.safe_load((Path(__file__).resolve().parents[3] / "config" / "operator_mcp_servers.yaml").read_text())


def _plan(monkeypatch: pytest.MonkeyPatch, tenants: str) -> dict:
    monkeypatch.setenv(operator_mcp.ENV_TEST_TENANTS, tenants)
    return {sid: (tenant_ids, available_to) for sid, _files, tenant_ids, available_to in operator_mcp.operator_bundles(CATALOG)}


def test_every_catalog_server_is_published_with_its_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan(monkeypatch, "acme")
    assert plan["playwright"] == (["operator"], ["*"]) and plan["google_workspace"] == (["operator"], ["*"])
    assert plan["weather"] == (["acme"], ["acme"]) and plan["everything_http_test"] == (["acme"], ["acme"])
    assert plan["github"] == (["operator"], ["*"])
    # A stack that names no test tenants publishes no test servers.
    assert plan["changing_tools_test"] == (["acme"], ["acme"])
    without = _plan(monkeypatch, "")
    assert not set(operator_mcp.TEST_SERVERS) & set(without)
    assert set(operator_mcp.TEST_SERVERS) == {"weather", "everything_http_test", "changing_tools_test"}


def test_the_changing_tools_test_server_is_shared_and_needs_no_credential() -> None:
    """One instance for the project, so a change one caller makes is the organization's; nothing to sign in to."""
    from motet.core.mcp.protocol import Visibility
    from motet.core.mcp.server_config import MCPInstanceConfig

    entry = next(e for e in CATALOG["services"] if e["service_id"] == "changing_tools_test")
    config = MCPInstanceConfig(**{k: v for k, v in entry.items() if k != "x-build"})
    assert config.visibility == Visibility.PROJECT and "auth" not in entry and not entry.get("env")
    assert entry["transport"] == "stdio" and entry["command"] == "changing-tools-test-mcp"
    dockerfile = (Path(__file__).resolve().parents[3] / entry["x-build"]["dockerfile"]).read_text()
    assert f"/usr/local/bin/{entry['command']}" in dockerfile and "npm install" not in dockerfile


def test_the_github_server_can_say_whose_account_the_callers_token_is() -> None:
    """Local stack 2026-11-13: "can you list my repos" made the agent ask the person for their GitHub
    username, because no offered tool said who the token belongs to. ``get_me`` is in the ``context``
    toolset (github-mcp-server v1.0.0: ``get_me``, ``get_teams``, ``get_team_members``, all read-only)."""
    entry = next(e for e in CATALOG["services"] if e["service_id"] == "github")
    assert entry["env"]["GITHUB_TOOLSETS"].split(",") == ["issues", "pull_requests", "repos", "context"]
    # It still acts as each person and names no shared token.
    assert (entry["auth"]["entry"], entry["auth"]["from"]) == ("github", "person")
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" not in entry["env"]


def test_the_operators_browser_gives_its_seat_back_after_ten_idle_minutes() -> None:
    from motet.core.mcp.server_config import CONVERSATION_INSTANCE_TIMEOUT, MCPInstanceConfig

    entry = next(e for e in CATALOG["services"] if e["service_id"] == "playwright")
    assert "instance_timeout" not in entry
    config = MCPInstanceConfig(**{k: v for k, v in entry.items() if k != "x-build"})
    assert config.idle_timeout_seconds() == CONVERSATION_INSTANCE_TIMEOUT == 600


@pytest.mark.parametrize("entry", [e for e in CATALOG["services"]], ids=lambda e: e["service_id"])
def test_each_operator_bundle_passes_the_platforms_lint(entry: dict) -> None:
    from motet.core.bundles.bundle_lint import _lint_bundle

    files = operator_mcp.bundle_files(entry)
    manifest = yaml.safe_load(files["manifest.yaml"])
    server = yaml.safe_load(files["server.yaml"])
    assert manifest["type"] == "mcp" and manifest["name"] == manifest["namespace"] == entry["service_id"]
    assert "service_id" not in server and "x-build" not in server and server["command"] == entry["command"]
    passed, problems = _lint_bundle(files)
    assert passed, [p.message for p in problems if p.severity == "error"]


def test_the_deploy_pulls_the_catalogs_images_and_names_the_test_tenants(monkeypatch: pytest.MonkeyPatch) -> None:
    from hosting.deployer import finish_deploy

    script = finish_deploy.pull_operator_mcp_images_script("us-east-1", "1234.dkr.ecr.us-east-1.amazonaws.com")
    assert "docker login --username AWS" in script and "docker pull -q \"$image\"" in script
    assert "/opt/imf/operator_mcp_servers.yaml" in script
    monkeypatch.delenv(finish_deploy.TEST_TENANTS_ENV, raising=False)
    assert finish_deploy.operator_test_tenants(SimpleNamespace(app_prefix="dev-ovh")) == "acme"
    assert finish_deploy.operator_test_tenants(SimpleNamespace(app_prefix="prod")) == ""
    monkeypatch.setenv(finish_deploy.TEST_TENANTS_ENV, "acme,globex")
    assert finish_deploy.operator_test_tenants(SimpleNamespace(app_prefix="prod")) == "acme,globex"
