"""
Motet - Tests for removing an organization's service: one order, everything it kept

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``lockbox.remove_service`` is the one removal path for a service an
    organization defined (its own token service or sign-in, and a remote
    MCP server's sign-in). These tests hold its order (the definition, then
    people's entries, then the organization's own entries, then the shares
    and use records left) and that the organization's own entries go with
    a token service, which the token service's removal once left behind.

Dependencies:
    - pytest: async tests with in-memory stand-ins for the vault and both lockboxes

Usage:
    pytest tests/unit/core/security/test_lockbox_service_removal.py -q

Notes:
    - No Valkey or vault: the lockboxes, the share store and the use store are recorded in memory.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.security import lockbox, lockbox_shares, lockbox_uses
from motet.core.security.lockbox_templates import KIND_SIGN_IN, KIND_TOKEN

TENANT = "acme"
ENTRY = "org_acme_crm"


class _Vault:
    """The vault's row ids: a person's token entries for the service."""

    def __init__(self, ids: List[str]) -> None:
        self.ids = list(ids)

    def tenant_credential_ids(self, tenant_id: str, prefix: str = "") -> List[str]:
        return sorted(i for i in self.ids if i.startswith(prefix))


class _People:
    def __init__(self, vault: _Vault, order: List[str]) -> None:
        self.vault, self.order, self._redis = vault, order, None
        self.oauth = self

    def read_tokens(self, entry: str, principal: str, tenant: str, segment: str) -> Dict[str, Any]:
        return {"access_token": "at", "who": principal}

    async def remove(self, entry: str, tenant_id: str, principal: str, *, project: Optional[str] = None,
                     kinds: Any = None) -> bool:
        self.order.append(f"person:{principal}:{project}")
        wanted = lockbox.entry_vault_id(entry, tenant_id, principal, project)
        if wanted in self.vault.ids:
            self.vault.ids.remove(wanted)
            return True
        return False


class _Organization:
    def __init__(self, order: List[str], held: List[Optional[str]]) -> None:
        self.order, self.held = order, list(held)

    def places(self, tenant_id: str, entry: Optional[str] = None) -> List[Tuple[str, Optional[str]]]:
        return [(ENTRY, project) for project in self.held]

    async def remove(self, entry: str, tenant_id: str, *, project: Optional[str] = None) -> bool:
        self.order.append(f"organization:{project}")
        self.held.remove(project)
        return True


@pytest.fixture
def order(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    found: List[str] = []
    monkeypatch.setattr(lockbox_shares, "forget", lambda tenant, entry, **_k: found.append("shares") or 0)
    monkeypatch.setattr(lockbox_uses, "forget_entry", lambda tenant, entry, **_k: found.append("uses") or 0)
    return found


async def test_a_token_service_goes_in_one_order_with_the_organizations_own_entries(order: List[str]) -> None:
    vault = _Vault([lockbox.entry_vault_id(ENTRY, TENANT, "ada", None),
                    lockbox.entry_vault_id(ENTRY, TENANT, "bob", "research")])
    organization = _Organization(order, [None, "research"])
    removed = await lockbox.remove_service(
        TENANT, ENTRY, remove_definition=lambda: order.append("definition"), vault_service=vault,
        kinds=(KIND_TOKEN,), lockbox=_People(vault, order), organization=organization)
    assert order == ["definition", "person:ada:None", "person:bob:research", "organization:None",
                     "organization:research", "shares", "uses"]
    assert removed == {"people": 2, "entries": 2, "late_entries": 0, "revoked": 0, "organization_entries": 2}
    assert vault.ids == [] and organization.held == []


async def test_an_entry_saved_after_the_count_goes_too_and_is_named_late(order: List[str]) -> None:
    ada, bob = (lockbox.entry_vault_id(ENTRY, TENANT, who, None) for who in ("ada", "bob"))
    vault = _Vault([ada])

    def remove_definition() -> None:
        order.append("definition")
        vault.ids.append(bob)  # saved between the count and the definition's removal

    removed = await lockbox.remove_service(
        TENANT, ENTRY, remove_definition=remove_definition, vault_service=vault, kinds=(KIND_TOKEN,),
        places=[("ada", None)], lockbox=_People(vault, order), organization=_Organization(order, []))
    assert (removed["people"], removed["entries"], removed["late_entries"]) == (1, 1, 1)
    assert vault.ids == []


async def test_a_sign_in_is_revoked_before_its_row_and_has_no_organization_entries(order: List[str]) -> None:
    vault = _Vault([f"oauth:tokens:{ENTRY}:{TENANT}:default:ada"])

    async def revoke(tokens: Dict[str, Any]) -> bool:
        order.append(f"revoke:{tokens['who']}")
        return True

    removed = await lockbox.remove_service(
        TENANT, ENTRY, remove_definition=lambda: order.append("definition"), vault_service=vault,
        kinds=(KIND_SIGN_IN,), revoke=revoke, lockbox=_People(vault, order), organization=_Organization(order, []))
    assert order == ["definition", "revoke:ada", "person:ada:default", "shares", "uses"]
    assert removed["revoked"] == 1


async def test_a_revocation_that_fails_still_removes_the_row(order: List[str]) -> None:
    vault = _Vault([f"oauth:tokens:{ENTRY}:{TENANT}:default:ada"])

    async def revoke(tokens: Dict[str, Any]) -> bool:
        raise RuntimeError("provider down")

    removed = await lockbox.remove_service(
        TENANT, ENTRY, remove_definition=lambda: None, vault_service=vault, kinds=(KIND_SIGN_IN,), revoke=revoke,
        lockbox=_People(vault, order), organization=_Organization(order, []))
    assert removed["revoked"] == 0 and "person:ada:default" in order


async def test_a_step_that_fails_leaves_nothing_else_behind_and_is_named(order: List[str]) -> None:
    """One person's entry that cannot be deleted: the organization's entries, shares and uses still go, so a service
    made again under the id inherits nothing; the failure is raised after every step ran."""
    vault = _Vault([lockbox.entry_vault_id(ENTRY, TENANT, who, None) for who in ("ada", "bob")])
    people = _People(vault, order)
    real = people.remove

    async def remove(entry: str, tenant_id: str, principal: str, **kw: Any) -> bool:
        if principal == "ada":
            raise lockbox.LockboxError("The vault did not delete the org_acme_crm entry")
        return await real(entry, tenant_id, principal, **kw)

    people.remove = remove  # type: ignore[method-assign]
    organization = _Organization(order, [None])
    with pytest.raises(lockbox.LockboxError, match="not all it kept: ada's entry"):
        await lockbox.remove_service(
            TENANT, ENTRY, remove_definition=lambda: order.append("definition"), vault_service=vault,
            kinds=(KIND_TOKEN,), lockbox=people, organization=organization)
    assert order == ["definition", "person:bob:None", "organization:None", "shares", "uses"]
    assert organization.held == []
