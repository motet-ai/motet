"""
Motet - Stored-data migration 0034 unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    0034 deletes the vault rows vault-init wrote for ``default_tenant``
    that no reader opens: in ``motet``, the provider keys and
    ``system_config`` it owned as ``system_admin``; in ``default_tenant``'s
    home (not a tenant), every seed id. A global platform row (read by the
    runtime), the GitHub token, another tenant's rows and a real
    ``default_tenant`` tenant's rows are kept. The end-to-end test builds
    the rows the earlier vault-init stored and checks the runtime reads
    the same platform key before and after.

Dependencies:
    - motet.core.data_migrations.m0034_vault_init_unread_seeds: the migration
    - tests.fixtures.memory_vault_record: the per-test vault record
    - tests.fixtures.memory_vault: a vault service on an in-memory Valkey

Usage:
    pytest tests/unit/core/data_migrations/test_m0034_vault_init_unread_seeds.py -q

Notes:
    - The unit conftest installs a fresh in-memory vault record per test.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0034_vault_init_unread_seeds as m
from motet.core.data_migrations.base import MigrationContext
from motet.core.security.vault_record import PLATFORM_HOME, VaultRow
from tests.fixtures.memory_vault_record import MemoryVaultRecord

pytestmark = pytest.mark.unit

# What the earlier vault-init stored (its metadata, as the vault service encodes it).
_OLD_PRINCIPAL = {"scope": "principal", "principal_id": "system_admin", "tenant_id": "default_tenant",
                  "project_id": "default", "created_by": "system_admin"}
_OLD_PROJECT = {**_OLD_PRINCIPAL, "scope": "project"}
_OLD_GLOBAL = {**_OLD_PRINCIPAL, "scope": "global"}


def _row(home: str, credential_id: str, metadata: Dict[str, str]) -> VaultRow:
    return VaultRow(home=home, credential_id=credential_id, encrypted_data=f"ct-{credential_id}", metadata=dict(metadata))


def _stack_record() -> MemoryVaultRecord:
    """A record as a dev-ovh-like stack holds it after the earlier vault-init, plus rows that must stay."""
    record = MemoryVaultRecord()
    for row in (
        _row(PLATFORM_HOME, "openai_api_key", _OLD_PRINCIPAL),
        _row(PLATFORM_HOME, "anthropic_api_key", _OLD_PRINCIPAL),
        _row(PLATFORM_HOME, "system_config", _OLD_PROJECT),
        _row(PLATFORM_HOME, "github_personal_token", _OLD_GLOBAL),  # read by the GitHub server: kept
        _row("default_tenant", "google_api_key", _OLD_PRINCIPAL),
        # An operator's global key (scripts/update_openai_key_in_vault.py): read, kept.
        _row(PLATFORM_HOME, "deepseek_api_key", {"scope": "global", "principal_id": "", "tenant_id": "None"}),
        _row("acme", "provider:openai", {"scope": "tenant", "principal_id": "", "tenant_id": "acme"}),
        _row("acme", "openai_api_key", _OLD_PRINCIPAL),  # not vault-init's home layout: left alone
    ):
        record.put(row)
    return record


def _forgotten() -> tuple:
    calls: List[tuple] = []
    return calls, lambda home, credential_id: calls.append((home, credential_id))


def test_a_plan_names_the_unread_rows_and_changes_nothing() -> None:
    record = _stack_record()
    before = dict(record.rows)
    calls, forget = _forgotten()
    reports = m.delete_unread_seed_rows(record, apply=False, seed_tenant_exists=False, forget=forget)
    assert sorted(r["key"] for r in reports) == [
        "default_tenant/google_api_key", "motet/anthropic_api_key", "motet/openai_api_key", "motet/system_config"]
    assert {r["status"] for r in reports} == {"would_delete"}
    assert record.rows == before and calls == []


def test_apply_deletes_them_drops_each_platform_copy_and_a_second_run_finds_nothing() -> None:
    record = _stack_record()
    calls, forget = _forgotten()
    reports = m.delete_unread_seed_rows(record, apply=True, seed_tenant_exists=False, forget=forget)
    assert {r["status"] for r in reports} == {"deleted"}
    assert sorted(record.rows) == [
        ("acme", "openai_api_key"), ("acme", "provider:openai"),
        (PLATFORM_HOME, "deepseek_api_key"), (PLATFORM_HOME, "github_personal_token")]
    # default_tenant has no Valkey: only the platform rows' copies are dropped.
    assert sorted(calls) == [(PLATFORM_HOME, "anthropic_api_key"), (PLATFORM_HOME, "openai_api_key"),
                             (PLATFORM_HOME, "system_config")]
    assert m.delete_unread_seed_rows(record, apply=True, seed_tenant_exists=False, forget=forget) == []


def test_a_real_default_tenant_keeps_its_rows() -> None:
    record = _stack_record()
    _calls, forget = _forgotten()
    m.delete_unread_seed_rows(record, apply=True, seed_tenant_exists=True, forget=forget)
    assert ("default_tenant", "google_api_key") in record.rows


def test_it_is_registered_in_the_expand_phase_on_platform_data_only() -> None:
    assert m.MIGRATION in REGISTRY
    assert m.MIGRATION.id == "0034_vault_init_unread_seeds"
    assert m.MIGRATION.phase == "expand" and m.MIGRATION.reaches_tenant_valkeys is False


def test_the_runtime_reads_the_same_platform_key_before_and_after(monkeypatch: pytest.MonkeyPatch,
                                                                  _memory_vault_record: Any) -> None:
    """The deleted rows were never read: the platform key comes from the configuration either way."""
    from types import SimpleNamespace

    from motet.core.models.provider_keys import platform_key_value
    from motet.core.security.vault_client import VaultClient
    from motet.core.security.vault_service import CredentialScope, CredentialType
    from tests.fixtures.memory_vault import memory_vault

    vault_record = _memory_vault_record
    service, _redis = memory_vault(monkeypatch, record=vault_record)
    for credential_id in ("openai_api_key", "anthropic_api_key"):
        assert service.store_credential(  # as the earlier vault-init stored them
            credential_id=credential_id, credential_data={"api_key": "sk-stale-row"},
            credential_type=CredentialType.API_KEY, scope=CredentialScope.PRINCIPAL,
            principal_id="system_admin",
            tenant_id="default_tenant", project_id="default")
    client = VaultClient(vault_service=service)
    cfg = SimpleNamespace(openai_api_key="sk-from-config", anthropic_api_key="sk-ant-from-config")
    assert platform_key_value("openai", vault_client=client, cfg=cfg) == "sk-from-config"

    ctx = MigrationContext(redis=None, encryption_service=None, vault_record=vault_record, vault_service=service,
                           extra={"catalog_tenants": ["platform", "acme"]})
    reports = m.run(ctx, apply=True)
    assert sorted(r["key"] for r in reports) == ["motet/anthropic_api_key", "motet/openai_api_key"]
    assert vault_record.get(PLATFORM_HOME, "openai_api_key") is None
    assert platform_key_value("openai", vault_client=VaultClient(vault_service=service), cfg=cfg) == "sk-from-config"
