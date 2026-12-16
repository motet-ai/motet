"""
Motet - Which bundles are hosted: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    A bundle that ships command or tool modules is hosted whoever publishes
    it; one that declares ``worker_requirements_path`` is too; one with
    neither is not. Catalog extraction records it (``hosted``), with the
    empty file's requirements hash for a hosted bundle that declares none.
    Every publisher publishes every type: publish refuses a ``tools``
    bundle on a stack that does not host bundles, for the platform too; a
    tenant's ``app`` or ``skills`` bundle only where the standard workers
    serve more than one tenant with bundles, never the platform's; a
    tenant's ``mcp`` bundle that is neither remote nor from a ``source``
    (or whose source names a tag, or whose id is reserved or the
    platform's), never the platform's; and a catalog with no type.

Dependencies:
    - motet_sdk.bundle_build: code_files, is_hosted, requirements_of
    - motet.core.bundles.bundle_catalog: _extract_bundle_catalog
    - motet.core.bundles.deploy: _require_publishable

Usage:
    pytest tests/unit/bundles/test_bundle_hosted_rule.py -q
"""

from __future__ import annotations

import hashlib

import pytest

from motet.core.bundles import bundle_image_build as build
from motet.core.bundles.bundle_catalog import _extract_bundle_catalog
from motet.core.bundles.deploy import _require_publishable
from motet.core.bundles.deploy_models import BundleDeployError
from motet.core.bundles.hosting import catalog_is_hosted
from motet_sdk import bundle_build

pytestmark = pytest.mark.unit

MANIFEST = b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '0.1.0'\n"
COMMAND = b"from motet_sdk import motet\n\n@motet.command()\ndef lookup(data, motet):\n    return {}\n"
CODE = {"manifest.yaml": MANIFEST, "commands/lookup.py": COMMAND, "commands/_shared.py": b"X = 1\n"}
DECLARED = {"manifest.yaml": MANIFEST, "config/exec.yaml": b"worker_requirements_path: worker/requirements.txt\n",
            "worker/requirements.txt": b"tabulate==0.9.0\n"}
APP_MANIFEST = b"format_version: '1'\ntype: app\nnamespace: sales\nname: sales\nversion: '0.1.0'\n"
WITHOUT_CODE = {"manifest.yaml": APP_MANIFEST, "workflows/greet.yaml": b"workflow_id: greet\nname: Greet\nsteps: []\n",
                "commands/_helpers.py": b"# a helper module only\n"}


def test_code_makes_a_bundle_hosted_and_a_declared_requirements_file_does_too() -> None:
    assert bundle_build.code_files(CODE) == ["commands/lookup.py"]
    assert bundle_build.is_hosted(CODE) and bundle_build.requirements_of(CODE) == b""
    assert bundle_build.is_hosted(DECLARED) and bundle_build.requirements_of(DECLARED) == b"tabulate==0.9.0\n"
    assert not bundle_build.is_hosted(WITHOUT_CODE)


def test_the_catalog_records_hosted_and_the_requirements_a_hosted_bundle_builds_on() -> None:
    code = _extract_bundle_catalog("sales", CODE)
    assert catalog_is_hosted(code)
    assert code["exec"]["worker_requirements_sha256"] == hashlib.sha256(b"").hexdigest()
    declared = _extract_bundle_catalog("sales", DECLARED)
    assert catalog_is_hosted(declared)
    assert declared["exec"]["worker_requirements_sha256"] == hashlib.sha256(b"tabulate==0.9.0\n").hexdigest()
    without = _extract_bundle_catalog("sales", WITHOUT_CODE)
    assert not catalog_is_hosted(without) and "exec" not in without


def test_a_hosted_bundle_needs_a_stack_that_hosts_bundles_whoever_publishes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = _extract_bundle_catalog("sales", CODE)
    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "false")
    for publisher in ("platform", "acme"):
        with pytest.raises(BundleDeployError, match="it has code, which runs only in a bundle process"):
            _require_publishable("sales", catalog, publisher)
    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "true")
    for publisher in ("platform", "acme"):
        _require_publishable("sales", catalog, publisher)


@pytest.mark.parametrize("hosting_enabled", ["true", "false"])
def test_every_publisher_publishes_an_app_bundle_where_standard_workers_are_not_shared(
        monkeypatch: pytest.MonkeyPatch, hosting_enabled: str) -> None:
    from motet.core.bundles import deploy

    catalog = _extract_bundle_catalog("sales", WITHOUT_CODE)
    assert catalog["type"] == "app" and catalog["namespace"] == "sales"
    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, hosting_enabled)
    monkeypatch.setattr(deploy, "_standard_workers_shared", lambda publisher: False)
    for publisher in ("platform", "acme"):
        _require_publishable("sales", catalog, publisher)


def test_a_tenants_app_or_skills_bundle_is_refused_where_standard_workers_are_shared(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy

    monkeypatch.setattr(deploy, "_standard_workers_shared", lambda publisher: True)
    for kind in ("app", "skills"):
        catalog = {"type": kind}
        _require_publishable("sales", catalog, "platform")
        with pytest.raises(BundleDeployError, match="standard workers serve more than one tenant") as refused:
            _require_publishable("sales", catalog, "acme")
        assert refused.value.details["type"] == kind


def test_a_tenants_server_may_not_take_the_name_of_a_lockbox_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """A service's id is the platform's: a server of that id would sign in to itself under a name whose sign-in,
    token and hosts the Lockbox already defines."""
    from motet.core.bundles.deploy import tenant_server_id_refusal

    # A service with a template and no platform server of that name.
    monkeypatch.setattr("motet.core.security.lockbox_templates.get_template",
                        lambda entry: object() if entry == "figma" else None)
    assert "'figma' is the name of a Lockbox service" in (tenant_server_id_refusal("figma") or "")
    assert tenant_server_id_refusal("linear") is None
    remote = {"transport": "remote", "remote": {"url": "https://mcp.example.com/mcp"}, "tools": []}
    with pytest.raises(BundleDeployError, match="is the name of a Lockbox service"):
        _require_publishable("figma", {"type": "mcp", "server": remote}, "acme")


def test_a_tenant_publishes_remote_and_sourced_mcp_servers_and_untyped_catalogs_are_refused(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import mcp_installs

    monkeypatch.setattr(mcp_installs, "server_definitions", lambda: {"github": {}})
    _require_publishable("weather", {"type": "mcp"}, "platform")
    with pytest.raises(BundleDeployError, match="only the platform names an image directly") as refused:
        _require_publishable("sales_crm", {"type": "mcp", "server": {"exec_image": "x"}}, "acme")
    assert refused.value.details["type"] == "mcp"
    sourced = {"source": {"kind": "image", "ref": "ghcr.io/acme/crm@sha256:" + "ab" * 32}, "command": "crm-mcp",
               "tools": []}
    _require_publishable("sales_crm", {"type": "mcp", "server": sourced}, "acme")
    with pytest.raises(BundleDeployError, match="names an image by digest"):
        _require_publishable("sales_crm", {"type": "mcp", "server": {**sourced, "source": {
            "kind": "image", "ref": "ghcr.io/acme/crm:latest"}}}, "acme")
    with pytest.raises(BundleDeployError, match="'platform' is reserved"):
        _require_publishable("platform", {"type": "mcp", "server": sourced}, "acme")
    remote = {"transport": "remote", "remote": {"url": "https://mcp.example.com/mcp"}, "tools": []}
    _require_publishable("linear", {"type": "mcp", "server": remote}, "acme")
    with pytest.raises(BundleDeployError, match="the platform publishes a server named 'github'"):
        _require_publishable("github", {"type": "mcp", "server": remote}, "acme")
    with pytest.raises(BundleDeployError, match="'platform' is reserved"):
        _require_publishable("platform", {"type": "mcp", "server": remote}, "acme")
    draft = {k: v for k, v in remote.items() if k != "tools"}
    with pytest.raises(BundleDeployError, match="published with its reviewed tools"):
        _require_publishable("linear", {"type": "mcp", "server": draft}, "acme")
    with pytest.raises(BundleDeployError, match="names no bundle type"):
        _require_publishable("sales", {}, "platform")
