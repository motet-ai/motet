"""
Motet - vault-init Platform Credential Seeding Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-13

Description:
    ``docker/vault/vault_init.py`` seeds only credentials something reads,
    where their readers look: the platform OAuth clients. It writes
    nothing for the provider keys, a ``system_config`` row or a GitHub
    token (the GitHub server acts as each person with their own lockbox
    entry) and names no tenant but the platform. These tests pin that no
    GitHub token is stored whatever the environment holds, that a rerun
    with the same values writes nothing (``deploy-app`` runs vault-init
    every deploy), that a row that cannot be read fails the run without
    being written over, and that verification reads each seed back.

Dependencies:
    - docker/vault/vault_init.py: VaultInitializer, loaded by path
    - tests.fixtures.memory_vault: a vault service on an in-memory Valkey

Usage:
    pytest tests/unit/core/security/test_vault_init_seeds.py -q

Notes:
    - The OAuth client's own tests are test_vault_init_oauth_client.py.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, List

import pytest

from motet.core.security.vault_record import PLATFORM_HOME

REPO_ROOT = Path(__file__).resolve().parents[4]
TOKEN = "ghp_test_platform_token_value"
SEED_ENV = ("MOTET_OPENAI_API_KEY", "MOTET_ANTHROPIC_API_KEY", "MOTET_GEMINI_API_KEY", "GITHUB_PERSONAL_ACCESS_TOKEN",
            "GITHUB_TOKEN", "GITHUB_PERSONAL_TOKEN", "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET")


def _load_vault_init() -> ModuleType:
    path = REPO_ROOT / "docker" / "vault" / "vault_init.py"
    spec = importlib.util.spec_from_file_location("motet_vault_init_seeds_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


vault_init = _load_vault_init()


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in SEED_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def service(clean_env: pytest.MonkeyPatch, _memory_vault_record: Any) -> Any:
    from tests.fixtures.memory_vault import memory_vault

    vault, _redis = memory_vault(clean_env, record=_memory_vault_record)
    return vault


def _writes(record: Any) -> int:
    return record.calls["put"]


def test_provider_keys_are_not_seeded_and_no_tenant_but_the_platform_is_named(
        clean_env: pytest.MonkeyPatch, service: Any, _memory_vault_record: Any) -> None:
    for name in ("MOTET_OPENAI_API_KEY", "MOTET_ANTHROPIC_API_KEY", "MOTET_GEMINI_API_KEY"):
        clean_env.setenv(name, "sk-test-provider")
    initializer = vault_init.VaultInitializer(vault=service)
    assert initializer.initialize_vault() is True
    assert _memory_vault_record.list_ids() == []  # nothing configured that something reads
    source = (REPO_ROOT / "docker" / "vault" / "vault_init.py").read_text()
    assert "default_tenant" not in source and "system_admin" not in source and "system_config" not in source


CLIENT_KEY = "oauth:client_credentials:google_workspace"


def _google(env: pytest.MonkeyPatch, secret: str = "GOCSPX-test") -> None:
    env.setenv("GOOGLE_OAUTH_CLIENT_ID", "1234-test.apps.googleusercontent.com")
    env.setenv("GOOGLE_OAUTH_CLIENT_SECRET", secret)


@pytest.mark.parametrize("variable", ["GITHUB_PERSONAL_ACCESS_TOKEN", "GITHUB_TOKEN", "GITHUB_PERSONAL_TOKEN"])
def test_no_github_token_is_seeded_whatever_the_environment_holds(
        clean_env: pytest.MonkeyPatch, service: Any, _memory_vault_record: Any, variable: str) -> None:
    clean_env.setenv(variable, TOKEN)
    initializer = vault_init.VaultInitializer(vault=service)
    assert initializer.initialize_vault() is True and initializer.verify_initialization() is True
    # The GitHub server acts as each person with their own lockbox entry: nothing shared is stored for it.
    assert _memory_vault_record.list_ids() == []
    assert _memory_vault_record.get(PLATFORM_HOME, "github_personal_token") is None
    source = (REPO_ROOT / "docker" / "vault" / "vault_init.py").read_text()
    assert "github_personal_token" not in source and "GITHUB_PERSONAL_ACCESS_TOKEN" not in source


def test_a_rerun_with_the_same_values_writes_nothing(clean_env: pytest.MonkeyPatch, service: Any,
                                                     _memory_vault_record: Any) -> None:
    _google(clean_env)
    assert vault_init.VaultInitializer(vault=service).initialize_vault() is True
    writes = _writes(_memory_vault_record)
    assert writes == 1

    rerun = vault_init.VaultInitializer(vault=service)
    assert rerun.initialize_vault() is True
    assert _writes(_memory_vault_record) == writes and rerun.initialized_credentials == []
    assert rerun.verify_initialization() is True

    _google(clean_env, secret="GOCSPX-rotated")
    assert vault_init.VaultInitializer(vault=service).initialize_vault() is True
    assert _writes(_memory_vault_record) == writes + 1
    assert rerun.verify_initialization() is True  # the environment's value now


class _UnreadableVault:
    """A vault whose platform row does not open; records any store."""

    def __init__(self) -> None:
        self.stores: List[dict] = []

    def read_platform_row(self, credential_id: str) -> Any:
        raise RuntimeError("record unreadable")

    def store_credential(self, **kwargs: Any) -> bool:
        self.stores.append(kwargs)
        return True


def test_a_row_that_cannot_be_read_fails_the_run_and_is_never_written_over(
        clean_env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _google(clean_env)
    vault = _UnreadableVault()
    initializer = vault_init.VaultInitializer(vault=vault)
    initializer._check_vault_connectivity = lambda: None  # type: ignore[method-assign]
    assert initializer.initialize_vault() is False  # exit 1: the deploy stops before the recreate
    assert vault.stores == []
    out = capsys.readouterr().out
    assert CLIENT_KEY in out and "GOCSPX-test" not in out


def test_verification_fails_when_a_seed_is_not_stored(clean_env: pytest.MonkeyPatch, service: Any) -> None:
    _google(clean_env)
    assert vault_init.VaultInitializer(vault=service).verify_initialization() is False
    assert vault_init.VaultInitializer(vault=service).initialize_vault() is True
    assert vault_init.VaultInitializer(vault=service).verify_initialization() is True
