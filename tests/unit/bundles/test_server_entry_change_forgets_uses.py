"""
Motet - Tests for a server version that changes whose entry it reads: the organization's old answer is forgotten

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    An admin's use record for an MCP server that acts as each caller says
    service principals may use the organization's entry through it. A new
    version of that server that acts as the organization (``auth.from:
    organization``) would read the same record as consent to act as the
    organization for everyone. ``bundle_registry_ops.forget_uses_on_entry_change``
    forgets the organization's records of that server, for the old entry and
    the new, before such a version is installed, and every record of that
    server before a first install of the name (what an uninstall left).

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: the organization's Valkey

Usage:
    pytest tests/unit/bundles/test_server_entry_change_forgets_uses.py -q

Notes:
    - The installed catalog is stubbed (``exec_approval._installed``); no registry is read.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from motet.core.bundles import bundle_registry_ops as ops
from motet.core.security import lockbox_uses as uses
from motet.core.security.lockbox import ORGANIZATION_PRINCIPAL
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _catalog(entry: str, whose: Any) -> Dict[str, Any]:
    return {"server": {"auth": {"type": "api_key", "entry": entry, "from": whose}}}


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    return client


def _held(monkeypatch: pytest.MonkeyPatch, catalog: Optional[Dict[str, Any]]) -> None:
    monkeypatch.setattr("motet.core.bundles.exec_approval._installed",
                        lambda redis_client, tenant, bundle: (object() if catalog else None, catalog))


def _on(project: str = "default", entry: str = "github") -> None:
    uses.set_use("acme", entry, project, ORGANIZATION_PRINCIPAL, uses.mcp_consumer("gh"), on=True, by="u-admin")


def _recorded(entry: str = "github") -> list:
    return [u["project_id"] for u in uses.uses_of("acme", entry, ORGANIZATION_PRINCIPAL)]


def test_a_server_that_starts_acting_as_the_organization_keeps_no_answer_given_for_callers(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _on("default")
    _on("research")
    uses.set_use("acme", "github", "default", "ada", uses.mcp_consumer("gh"), on=True)  # a person's own use stays
    _held(monkeypatch, _catalog("github", "person"))
    assert ops.forget_uses_on_entry_change(None, "acme", "gh", _catalog("github", "organization")) == 2
    assert _recorded() == []
    assert uses.allowed("acme", "github", "default", "ada", uses.mcp_consumer("gh"))


def test_another_entry_forgets_the_answers_for_both(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _on(entry="github")
    _on(entry="github_bot")
    _held(monkeypatch, _catalog("github", "organization"))
    assert ops.forget_uses_on_entry_change(None, "acme", "gh", _catalog("github_bot", "organization")) == 2


def test_the_same_reading_forgets_nothing(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _on()
    _held(monkeypatch, _catalog("github", ["organization", "person"]))
    assert ops.forget_uses_on_entry_change(None, "acme", "gh", _catalog("github", ["person", "organization"])) == 0
    _held(monkeypatch, None)
    assert ops.forget_uses_on_entry_change(None, "platform", "gh", _catalog("x", "organization")) == 0
    assert _recorded() == ["default"]


def test_a_first_install_forgets_what_an_uninstall_left(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _on("default")
    _on("research", entry="github_bot")
    uses.set_use("acme", "github", "default", "ada", uses.mcp_consumer("gh"), on=True)  # a person's own stays
    uses.set_use("acme", "github", "default", ORGANIZATION_PRINCIPAL, uses.mcp_consumer("other"), on=True, by="x")
    _held(monkeypatch, None)
    assert ops.forget_uses_on_entry_change(None, "acme", "gh", _catalog("github", "organization")) == 2
    assert _recorded("github_bot") == []
    assert [u["consumer"] for u in uses.uses_of("acme", "github", ORGANIZATION_PRINCIPAL)] == ["mcp:other"]
    assert uses.allowed("acme", "github", "default", "ada", uses.mcp_consumer("gh"))


def test_a_first_install_that_cannot_forget_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey down")

    _held(monkeypatch, None)
    monkeypatch.setattr(uses, "forget_principal_consumer", down)
    with pytest.raises(ConnectionError):
        ops.forget_uses_on_entry_change(None, "acme", "gh", _catalog("github", "organization"))


def test_an_uninstall_forgets_the_organizations_answers_for_the_server(redis: MemoryRedis) -> None:
    from motet.core.bundles import deploy

    _on("default")
    _on("research", entry="github_bot")
    uses.set_use("acme", "github", "default", "ada", uses.mcp_consumer("gh"), on=True)  # a person's own stays
    uses.set_use("acme", "github", "default", ORGANIZATION_PRINCIPAL, uses.mcp_consumer("other"), on=True, by="x")
    deploy._forget_organization_server_uses("gh", ["acme", "platform"])
    assert _recorded() == ["default"] and _recorded("github_bot") == []
    assert [u["consumer"] for u in uses.uses_of("acme", "github", ORGANIZATION_PRINCIPAL)] == ["mcp:other"]
    assert uses.allowed("acme", "github", "default", "ada", uses.mcp_consumer("gh"))


def test_an_uninstall_that_cannot_forget_names_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy

    def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(uses, "forget_principal_consumer", down)
    assert deploy._forget_organization_server_uses("gh", ["acme", "platform"]) == ["acme"]
