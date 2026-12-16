"""
Motet - Bundle Git Tenant Rules Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Unit tests for how a git deploy a tenant's admin asks for is held to the
    tenant (``bundle_git.tenant_repo_rules`` and ``_git_env``): the URL rule,
    the pinned addresses, the protocol limit, no redirects and no proxy; the
    ``--`` before the repository URL on every clone; the fetch's size cap,
    its refusal of a path outside the clone and its skipping of symbolic
    links; and the deploy API's 422 for a URL a tenant may not use.

Dependencies:
    - pytest: Test framework
    - motet.core.bundles.bundle_git: the rules, the env and the fetch
    - motet.interfaces.api.v1.deploy: ``_caller_tenant_for_repo``
    - tests.unit.core.orchestration.test_bundle_git_local_repo: the real-git repo fixtures
    - git on PATH for the real-git cases (skipped without it)

Usage:
    pytest tests/unit/core/orchestration/test_bundle_git_tenant_rules.py

Notes:
    - Name resolution is always a stub; no test reaches the network.
    - The real-git cases clone a ``file://`` repo, which a tenant's rules
      refuse at git's own protocol check (``GIT_ALLOW_PROTOCOL``).
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_git
from motet.core.bundles.deploy_models import BundleDeployError
from tests.unit.core.orchestration.test_bundle_git_local_repo import _git, git_env, repo  # noqa: F401 (fixtures)

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _resolves_to(*addresses: str) -> Any:
    def _resolve(host: str, port: int, **_kw: Any) -> List[Any]:
        return [(10 if ":" in a else 2, 1, 6, "", (a, port)) for a in addresses]
    return _resolve


def _config_pairs(env: Dict[str, str]) -> List[tuple]:
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env.get("GIT_CONFIG_COUNT") or 0))]


# --- the URL rule and the pins ---

def test_a_public_https_repository_is_pinned_to_its_checked_addresses() -> None:
    rules = bundle_git.tenant_repo_rules("https://github.com/acme/b.git", "acme", allow_private=False,
                                         resolver=_resolves_to("140.82.112.3", "2606:50c0:8000::153"))
    assert rules.tenant == "acme" and not rules.allow_http
    assert rules.pins == ("github.com:443:140.82.112.3,[2606:50c0:8000::153]",)


def test_a_port_in_the_url_is_the_pinned_port() -> None:
    rules = bundle_git.tenant_repo_rules("https://git.example.com:8443/acme/b.git", "acme", allow_private=False,
                                         resolver=_resolves_to("93.184.215.14"))
    assert rules.pins == ("git.example.com:8443:93.184.215.14",)


@pytest.mark.parametrize("url", [
    "file:///app", "http://github.com/acme/b.git", "ssh://git@github.com/acme/b.git", "git@github.com:acme/b.git",
    "-u https://github.com/acme/b.git", "https://github.com/acme/b.git?token=x", "https:///nohost.git",
])
def test_a_tenant_may_not_use_these_urls(url: str) -> None:
    with pytest.raises(BundleDeployError, match="A tenant's repository URL is refused"):
        bundle_git.tenant_repo_rules(url, "acme", allow_private=False, resolver=_resolves_to("140.82.112.3"))


@pytest.mark.parametrize("address", ["10.1.2.3", "127.0.0.1", "169.254.169.254", "::1", "fd00::1"])
def test_a_host_with_any_non_public_address_is_refused(address: str) -> None:
    with pytest.raises(BundleDeployError, match="non-public"):
        bundle_git.tenant_repo_rules("https://git.example.com/acme/b.git", "acme", allow_private=False,
                                     resolver=_resolves_to("93.184.215.14", address))


def test_a_local_stack_setting_allows_http_and_private_addresses_unpinned() -> None:
    rules = bundle_git.tenant_repo_rules("http://gitea:3000/acme/b.git", "acme", allow_private=True,
                                         resolver=lambda *_a, **_k: pytest.fail("resolved"))
    assert rules.allow_http and rules.pins == ()


def test_the_local_stack_setting_still_refuses_file_urls() -> None:
    with pytest.raises(BundleDeployError, match="refused"):
        bundle_git.tenant_repo_rules("file:///app", "acme", allow_private=True)


def test_the_setting_defaults_to_the_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DEPLOY_GIT_ALLOW_PRIVATE", "true")
    assert bundle_git.tenant_repo_rules("http://localhost:3000/a.git", "acme").allow_http


# --- the git environment ---

def test_a_tenant_fetch_env_limits_protocols_pins_and_drops_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.internal:3128")
    rules = bundle_git.TenantRepoRules(tenant="acme", pins=("github.com:443:140.82.112.3",))
    env = bundle_git._git_env("tok", "https://github.com/acme/b.git", rules)
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    assert "HTTPS_PROXY" not in env and "https_proxy" not in env
    pairs = _config_pairs(env)
    assert ("http.curloptResolve", "github.com:443:140.82.112.3") in pairs
    assert ("http.followRedirects", "false") in pairs
    assert ("http.proxy", "") in pairs
    assert any(k == "http.https://github.com/.extraHeader" for k, _ in pairs)
    assert not any(k == "safe.directory" for k, _ in pairs)


def test_a_platform_fetch_env_is_unchanged() -> None:
    env = bundle_git._git_env(None, "file:///srv/bundles")
    assert "GIT_ALLOW_PROTOCOL" not in env
    assert _config_pairs(env)[-1] == ("safe.directory", "/srv/bundles")


def test_every_clone_ends_options_before_the_url(monkeypatch: pytest.MonkeyPatch) -> None:
    argvs: List[List[str]] = []

    def _run(argv: List[str], **_kw: Any) -> Any:
        argvs.append(argv)
        raise bundle_git.subprocess.CalledProcessError(128, argv, stderr=b"stop")

    monkeypatch.setattr(bundle_git, "worker_run_subprocess", _run)
    url = "--upload-pack=touch /tmp/x"
    assert bundle_git._resolve_ref_and_tree_sha(url, "main", "sales") == ("", "")
    with pytest.raises(RuntimeError):
        bundle_git._fetch_bundle_files(url, "main", "sales")
    for argv in argvs:
        assert argv[argv.index("--") + 1] == url


# --- the fetch, with real git ---

@needs_git
def test_a_tenant_fetch_of_a_file_url_is_refused_by_git(repo: Path, git_env: Dict[str, str]) -> None:  # noqa: F811
    """Even past the URL rule, git itself refuses any protocol but https for a tenant."""
    rules = bundle_git.TenantRepoRules(tenant="acme")
    with pytest.raises(RuntimeError, match="git clone failed"):
        bundle_git._fetch_bundle_files(f"file://{repo}", "main", "sales", rules=rules)


@needs_git
def test_a_symbolic_link_is_left_out_of_the_fetch(repo: Path, git_env: Dict[str, str], tmp_path: Path) -> None:  # noqa: F811
    outside = tmp_path / "deployer-secret"
    outside.write_text("not for the bundle\n")
    (repo / "sales" / "secret").symlink_to(outside)
    (repo / "sales" / "skills").symlink_to(tmp_path)
    _git(repo, git_env, "add", ".")
    _git(repo, git_env, "commit", "-m", "links")
    files = bundle_git._fetch_bundle_files(f"file://{repo}", "main", "sales")
    assert files == {"manifest.yaml": b"name: sales\n"}


@needs_git
def test_a_path_outside_the_clone_is_refused(repo: Path, git_env: Dict[str, str]) -> None:  # noqa: F811
    with pytest.raises(RuntimeError, match="leaves the repository"):
        bundle_git._fetch_bundle_files(f"file://{repo}", "main", "../..")


@needs_git
def test_a_bundle_path_over_the_cap_is_refused(repo: Path, git_env: Dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(bundle_git, "REPO_FETCH_MAX_BYTES", 4)
    with pytest.raises(RuntimeError, match="holds more than"):
        bundle_git._fetch_bundle_files(f"file://{repo}", "main", "sales")


# --- the deploy API ---

def test_the_api_answers_422_for_a_url_a_tenant_may_not_use(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from motet.interfaces.api.v1 import deploy as deploy_api

    monkeypatch.setattr(deploy_api, "_deploy_scope", lambda _p, _t: "acme")
    with pytest.raises(HTTPException) as raised:
        asyncio.run(deploy_api._caller_tenant_for_repo(object(), "file:///app"))
    assert raised.value.status_code == 422 and "https" in str(raised.value.detail)


def test_the_api_names_the_tenant_and_leaves_a_platform_admin_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.v1 import deploy as deploy_api

    monkeypatch.setattr(bundle_git.socket, "getaddrinfo", _resolves_to("140.82.112.3"))
    monkeypatch.setattr(deploy_api, "_deploy_scope", lambda _p, _t: "acme")
    assert asyncio.run(deploy_api._caller_tenant_for_repo(object(), "https://github.com/acme/b.git")) == "acme"
    monkeypatch.setattr(deploy_api, "_deploy_scope", lambda _p, _t: None)
    assert asyncio.run(deploy_api._caller_tenant_for_repo(object(), "file:///app")) == ""
