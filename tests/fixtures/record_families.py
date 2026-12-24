"""
Motet - The record families tests replace with in-memory records

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    One table of the platform's record families: the module whose
    ``record_slot`` holds the process's record, and the in-memory record a
    test installs there. ``memory_records`` installs a fresh one of each and
    puts back what each slot held when it exits; the unit tests' autouse
    fixture and the session fixture (no Postgres) both use it, so a new
    family is one row here.

Dependencies:
    - tests.fixtures.memory_vault_record, tests.fixtures.memory_catalog: the in-memory records
    - each family's module (``record_slot``)

Usage:
    from tests.fixtures.record_families import memory_records
    with memory_records() as records:
        records["schedule"].rows  # the MemoryScheduleRecord in use

Notes:
    - Modules are imported when the context is entered, not at import time.
"""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Tuple

# family: (module with ``record_slot``, in-memory record "module:Class")
RECORD_FAMILIES: Dict[str, Tuple[str, str]] = {
    "vault": ("motet.core.security.vault_record", "tests.fixtures.memory_vault_record:MemoryVaultRecord"),
    "service_account": ("motet.core.security.service_account_record",
                        "tests.fixtures.memory_catalog:MemoryServiceAccountRecord"),
    "tenant": ("motet.core.tenancy.tenant_catalog_record", "tests.fixtures.memory_catalog:MemoryTenantCatalogRecord"),
    "bundle": ("motet.core.bundles.bundle_record", "tests.fixtures.memory_catalog:MemoryBundleRecord"),
    "schedule": ("motet.core.orchestration.scheduling.schedule_record",
                 "tests.fixtures.memory_catalog:MemoryScheduleRecord"),
    "budget": ("motet.core.cost.budget_record", "tests.fixtures.memory_catalog:MemoryBudgetRecord"),
    "provider_policy": ("motet.core.models.provider_policy",
                        "tests.fixtures.memory_catalog:MemoryProviderPolicyRecord"),
    "memory_policy": ("motet.core.memory.policy", "tests.fixtures.memory_catalog:MemoryMemoryPolicyRecord"),
    "surfaces": ("motet.core.surfaces.record", "tests.fixtures.memory_catalog:MemorySurfaceCatalogRecord"),
    "seat_hosts": ("motet.core.distributed.seats.host_record", "tests.fixtures.memory_catalog:MemorySeatHostRecord"),
    "seat_snapshots": ("motet.core.distributed.seats.snapshot_record", "tests.fixtures.memory_catalog:MemorySeatSnapshotRecord"),
    "access_grants": ("motet.core.privacy.grants", "tests.fixtures.memory_catalog:MemoryGrantRecord"),
    "people_invitations": ("motet.core.security.people_invitations",
                           "tests.fixtures.memory_catalog:MemoryInvitationRecord"),
    "tool_rules": ("motet.core.oversight.tool_policy", "tests.fixtures.memory_catalog:MemoryToolRuleRecord"),
    "approvals": ("motet.core.oversight.approvals", "tests.fixtures.memory_catalog:MemoryApprovalRecord"),
    "action_record_scopes": ("motet.core.oversight.action_record",
                             "tests.fixtures.memory_catalog:MemoryActionScopeRecord"),
    "check_settings": ("motet.core.oversight.checks", "tests.fixtures.memory_catalog:MemoryCheckSettingRecord"),
    "provider_tool_settings": ("motet.core.oversight.provider_tools",
                               "tests.fixtures.memory_catalog:MemoryProviderToolSettingRecord"),
    "identity_providers": ("motet.core.security.identity_providers",
                           "tests.fixtures.identity_providers:MemoryProviderRecord"),
    "principal_cutoffs": ("motet.core.security.principal_cutoffs",
                          "tests.fixtures.identity_providers:MemoryCutoffRecord"),
}


def _memory_class(spec: str) -> Any:
    module, _, name = spec.partition(":")
    return getattr(importlib.import_module(module), name)


@contextmanager
def memory_records() -> Iterator[Dict[str, Any]]:
    """A fresh in-memory record in every family's slot; each slot's previous record is put back on exit."""
    installed: Dict[str, Any] = {}
    previous: Dict[str, Any] = {}
    for family, (module, spec) in RECORD_FAMILIES.items():
        slot = importlib.import_module(module).record_slot
        previous[family] = slot.peek()
        installed[family] = _memory_class(spec)()
        slot.set(installed[family])
    try:
        yield installed
    finally:
        for family, (module, _spec) in RECORD_FAMILIES.items():
            importlib.import_module(module).record_slot.set(previous[family])


__all__ = ["RECORD_FAMILIES", "memory_records"]
