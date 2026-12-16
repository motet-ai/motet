"""
Motet - Validate Bundle Repo Credentials Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
Unit tests for how core.validate_bundle reads private repo credentials:
for a platform admin's deploy, the credential named by repo_creds_path is
read from the vault as the platform caller and passed to the git ref
resolve, and a token is refused for a repo URL that is not https before
git runs. For a tenant admin's deploy (``caller_tenant``), the credential
comes from that tenant's own vault row only, a row of another person in the
tenant is refused, the platform's vault is never read, and a repository URL
a tenant may not use is refused before git runs.

Dependencies:
- pytest: Test framework
- motet.core.bundles.deploy: validate_bundle command
- motet.core.bundles.deploy_models: ValidateBundleData, BundleDeployError
- motet.core.bundles.bundle_git: the git subprocess call the ssh-URL refusal never reaches
- motet.core.commands.context.helpers: MotetVaultHelper (the real motet.vault surface)

Usage:
pytest tests/unit/core/orchestration/test_validate_bundle_repo_creds.py

Notes:
- The vault helper is the runtime class over a recording fake client, so a call to a
  method the helper does not have fails here as it does in a worker.
- Git is never run: the ref resolve is stubbed and ends the command.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.bundles import bundle_git
from motet.core.bundles import deploy as deploy_mod
from motet.core.bundles import deploy_models
from motet.core.commands.context.helpers import MotetVaultHelper
from tests.fixtures.memory_redis import MemoryRedis


class _RecordingVaultClient:
    """Vault client that serves fixed credentials and records which tenant asked for which key."""

    def __init__(self, credentials: Dict[str, Dict[str, Any]]) -> None:
        self._credentials = credentials
        self.reads: List[Tuple[str, str]] = []

    def get_credential(self, credential_key: str, context: Any, **_kwargs: Any) -> Optional[Dict[str, Any]]:
        self.reads.append((credential_key, context.tenant_id))
        return self._credentials.get(credential_key)


class _FakeMotet:
    """The platform caller's context: redis, a real vault helper, and a stream sink."""

    def __init__(self, vault_client: _RecordingVaultClient) -> None:
        self.redis = MemoryRedis()
        self.command_id = "cmd-validate-1"
        self.task_id = "task-validate-1"
        self.conversation_id = "conv-validate-1"
        self.tenant_id = "platform"
        self.principal_id = "operator"
        self.project_id = "prod"
        self.bundle_id = None
        self.vault = MotetVaultHelper(self, vault_client)

    def stream_event(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _StopAfterResolve(Exception):
    """Ends the command once the resolve has seen its credentials."""


_PLATFORM = SimpleNamespace(tenant_id="platform")


def _data(
    repo_creds_path: Optional[str],
    repo_url: str = "https://github.com/acme/private-bundles.git",
) -> deploy_models.ValidateBundleData:
    return deploy_models.ValidateBundleData(
        repo_url=repo_url,
        branch="main",
        path="sales",
        repo_creds_path=repo_creds_path,
        publisher="acme",
    )


def _run(monkeypatch: pytest.MonkeyPatch, client: _RecordingVaultClient, data: deploy_models.ValidateBundleData) -> List[Optional[str]]:
    """Run validate_bundle as the platform; return the credentials the ref resolve received."""
    seen: List[Optional[str]] = []

    def _resolve(_url: str, _ref: str, _path: str, credentials: Optional[str] = None, **_kw: Any) -> Tuple[str, str]:
        seen.append(credentials)
        raise _StopAfterResolve()

    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: _FakeMotet(client))
    monkeypatch.setattr(deploy_mod, "_resolve_ref_and_tree_sha", _resolve)
    with pytest.raises(_StopAfterResolve):
        deploy_mod.validate_bundle.__wrapped__(data, _PLATFORM)
    return seen


def _refused(monkeypatch: pytest.MonkeyPatch, client: _RecordingVaultClient, data: deploy_models.ValidateBundleData, match: str) -> None:
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: _FakeMotet(client))
    monkeypatch.setattr(deploy_mod, "_resolve_ref_and_tree_sha", lambda *_a, **_k: pytest.fail("resolved without credentials"))
    with pytest.raises(deploy_models.BundleDeployError, match=match):
        deploy_mod.validate_bundle.__wrapped__(data, _PLATFORM)


def test_validate_bundle_passes_the_stored_repo_credential_to_the_ref_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _RecordingVaultClient({"deploy/github-token": {"token": "ghp_test_value"}})

    assert _run(monkeypatch, client, _data("vault://deploy/github-token")) == ["ghp_test_value"]
    # Read as the platform caller, not as the publisher tenant the data names.
    assert client.reads == [("deploy/github-token", "platform")]


def test_validate_bundle_accepts_a_bare_credential_key(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _RecordingVaultClient({"deploy/github-token": {"access_token": "ghp_other"}})

    assert _run(monkeypatch, client, _data("deploy/github-token")) == ["ghp_other"]


def test_validate_bundle_without_repo_creds_reads_no_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _RecordingVaultClient({})

    assert _run(monkeypatch, client, _data(None)) == [None]
    assert client.reads == []


def test_validate_bundle_refuses_a_repo_creds_path_with_no_stored_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    """A named credential that is absent fails the validate; it does not fall through to an anonymous fetch."""
    _refused(monkeypatch, _RecordingVaultClient({}), _data("vault://deploy/github-token"), "deploy/github-token")


def test_validate_bundle_refuses_a_stored_credential_with_no_token_field(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _RecordingVaultClient({"deploy/github-token": {"username": "bot"}})

    _refused(monkeypatch, client, _data("vault://deploy/github-token"), "no token")


def test_validate_bundle_refuses_a_repo_token_for_an_ssh_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real ref resolve runs and refuses before git: a token is sent only over https."""
    client = _RecordingVaultClient({"deploy/github-token": {"token": "ghp_test_value"}})
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: _FakeMotet(client))
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", lambda *_a, **_k: pytest.fail("git ran"))

    data = _data("vault://deploy/github-token", repo_url="git@github.com:acme/private-bundles.git")
    with pytest.raises(deploy_models.BundleDeployError, match="https"):
        deploy_mod.validate_bundle.__wrapped__(data, _PLATFORM)



# --- a tenant admin's deploy (caller_tenant) ---

class _TenantRows:
    """``DistributedVaultService`` stand-in: each tenant's own rows, recording each read."""

    rows: Dict[Tuple[str, str], Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    reads: List[Tuple[str, str]] = []

    def read_tenant_row(self, tenant_id: str, credential_id: str) -> Optional[tuple]:
        _TenantRows.reads.append((tenant_id, credential_id))
        return _TenantRows.rows.get((tenant_id, credential_id))


def _public(host: str, port: int, **_kw: Any) -> List[Any]:
    return [(2, 1, 6, "", ("140.82.112.3", port))]


def _tenant_run(
    monkeypatch: pytest.MonkeyPatch,
    rows: Dict[Tuple[str, str], Tuple[Dict[str, Any], Dict[str, Any]]],
    repo_creds_path: Optional[str],
    *,
    principal: str = "alice",
) -> Tuple[List[Optional[str]], List[Any]]:
    """Run validate_bundle for tenant ``acme``'s admin; return the credentials and rules the resolve received."""
    from motet.core.security import vault_service

    _TenantRows.rows, _TenantRows.reads = rows, []
    platform_vault = _RecordingVaultClient({"deploy/github-token": {"token": "PLATFORM-TOKEN"}})
    fake = _FakeMotet(platform_vault)
    fake.principal_id = principal
    seen: List[Optional[str]] = []
    rules_seen: List[Any] = []

    def _resolve(_url: str, _ref: str, _path: str, credentials: Optional[str] = None, *, rules: Any = None) -> Tuple[str, str]:
        seen.append(credentials)
        rules_seen.append(rules)
        raise _StopAfterResolve()

    monkeypatch.setattr(vault_service, "DistributedVaultService", _TenantRows)
    monkeypatch.setattr(bundle_git.socket, "getaddrinfo", _public)
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: fake)
    monkeypatch.setattr(deploy_mod, "_resolve_ref_and_tree_sha", _resolve)
    data = _data(repo_creds_path).model_copy(update={"caller_tenant": "acme"})
    with pytest.raises(_StopAfterResolve):
        deploy_mod.validate_bundle.__wrapped__(data, _PLATFORM)
    assert platform_vault.reads == [], "a tenant's deploy never reads the platform's vault"
    return seen, rules_seen


def test_a_tenant_deploy_reads_the_tenants_own_shared_row(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = {("acme", "deploy/github-token"): ({"scope": "tenant", "principal_id": "bob"}, {"token": "ACME-TOKEN"})}
    seen, rules = _tenant_run(monkeypatch, rows, "vault://deploy/github-token")
    assert seen == ["ACME-TOKEN"]
    assert _TenantRows.reads == [("acme", "deploy/github-token")]
    assert rules[0].tenant == "acme" and rules[0].pins == ("github.com:443:140.82.112.3",)


def test_a_tenant_deploy_uses_the_askers_own_principal_row(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = {("acme", "me/gh"): ({"scope": "principal", "principal_id": "alice"}, {"access_token": "ALICE"})}
    seen, _rules = _tenant_run(monkeypatch, rows, "me/gh", principal="alice")
    assert seen == ["ALICE"]


def test_a_tenant_deploy_refuses_another_persons_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tenant admin cannot send a colleague's personal token to a host the admin chose."""
    rows = {("acme", "bob/gh"): ({"scope": "principal", "principal_id": "bob"}, {"token": "BOB"})}
    with pytest.raises(deploy_models.BundleDeployError, match="another person"):
        _tenant_run(monkeypatch, rows, "bob/gh", principal="alice")


def test_a_tenant_deploy_refuses_a_credential_only_the_platform_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform's row of the same name is not the tenant's: the read is refused, not redirected."""
    with pytest.raises(deploy_models.BundleDeployError, match="not in 'acme'"):
        _tenant_run(monkeypatch, {}, "vault://deploy/github-token")


@pytest.mark.parametrize("repo_url, reason", [
    ("file:///app", "https"),
    ("http://github.com/acme/b.git", "https"),
    ("git@github.com:acme/b.git", "https"),
    ("--upload-pack=touch /tmp/pwned", "https"),
    ("https://user:pw@github.com/acme/b.git", "credentials"),
])
def test_a_tenant_deploy_refuses_a_repository_url_before_git(monkeypatch: pytest.MonkeyPatch, repo_url: str, reason: str) -> None:
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: _FakeMotet(_RecordingVaultClient({})))
    monkeypatch.setattr(deploy_mod, "_resolve_ref_and_tree_sha", lambda *_a, **_k: pytest.fail("resolved"))
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", lambda *_a, **_k: pytest.fail("git ran"))
    data = _data(None, repo_url=repo_url).model_copy(update={"caller_tenant": "acme"})
    with pytest.raises(deploy_models.BundleDeployError, match=reason):
        deploy_mod.validate_bundle.__wrapped__(data, _PLATFORM)


def test_a_tenant_deploy_refuses_a_host_that_resolves_to_a_private_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: _FakeMotet(_RecordingVaultClient({})))
    monkeypatch.setattr(bundle_git.socket, "getaddrinfo", lambda h, p, **_k: [(2, 1, 6, "", ("10.0.0.7", p))])
    monkeypatch.setattr(deploy_mod, "_resolve_ref_and_tree_sha", lambda *_a, **_k: pytest.fail("resolved"))
    data = _data(None, repo_url="https://git.internal.example/acme/b.git").model_copy(update={"caller_tenant": "acme"})
    with pytest.raises(deploy_models.BundleDeployError, match="non-public"):
        deploy_mod.validate_bundle.__wrapped__(data, _PLATFORM)


def test_deploy_bundle_passes_the_caller_tenant_to_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Any] = []

    class _Motet:
        def do(self, command: Any, data: Any) -> Dict[str, Any]:
            calls.append(data)
            return {"deploy_status": deploy_models.BundleDeployStatus.NO_CHANGE.value}

    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: _Motet())
    data = deploy_models.DeployBundleData(repo_url="https://github.com/acme/b.git", branch="main", path="sales",
                                          publisher="acme", caller_tenant="acme")
    deploy_mod.deploy_bundle.__wrapped__(data, _PLATFORM)
    assert calls[0].caller_tenant == "acme"
