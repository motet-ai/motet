"""
Motet - A tenant's surfaces: catalog, bundle surfaces, overrides and the projection

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Each tenant's catalog is the built-ins plus its own surfaces and its
    installed bundles' (``<bundle>.<id>``); another tenant sees none of
    them. Built-in and bundle surfaces are read-only to the tenant's admin.
    A bundle's surfaces in a tenant are set to exactly what its version
    declares. An agent's override applies in its tenant only. A process
    without the catalog login (a seat) reads the tenant's projection, and
    the platform's reconcile rebuilds a lost one. Every admin change writes
    its Audit row first.

Dependencies:
    - motet.core.surfaces: SurfaceRegistry, set_bundle_surfaces, resolve_effective_allowlist
    - motet.core.surfaces.record: the projection
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.memory_catalog.MemorySurfaceCatalogRecord

Usage:
    pytest tests/unit/core/surfaces/test_tenant_surfaces.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.surfaces import (
    SurfaceConflictError,
    SurfaceNotFoundError,
    SurfaceReadOnlyError,
    SurfaceRegistry,
    SurfaceValidationError,
    agent_may_use_surface,
    resolve_effective_allowlist,
    set_bundle_surfaces,
)
from motet.core.surfaces import record as surface_record
from motet.core.surfaces import registry as sr
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _under(namespace, entries):
    """Surface entries as a bundle's catalog carries them: each with its namespace."""
    return [{**entry, "namespace": namespace} for entry in entries]

CURSOR = [{"id": "cursor_ide", "display_name": "Cursor IDE", "description": "IDE traffic"}]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    fake = MemoryRedis()
    monkeypatch.setattr(sr, "_redis", lambda: fake)
    return fake


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda row, strict=False: rows.append(row))
    return rows


@pytest.fixture
def record(memory_records: Dict[str, Any]) -> Any:
    return memory_records["surfaces"]


def _ids(tenant: str) -> List[str]:
    return [s.id for s in SurfaceRegistry(tenant).list_surfaces()]


def test_a_tenants_surfaces_are_its_own(redis: MemoryRedis, audits: List[Dict[str, Any]], record: Any) -> None:
    SurfaceRegistry("acme").create(surface_id="partner_portal", display_name="Partner Portal", created_by="a@acme")
    set_bundle_surfaces("acme", "cursor", _under("cursor", CURSOR), actor="bundle:cursor")

    assert _ids("acme") == ["cli", "cursor.cursor_ide", "demo_chat", "openai_compat", "ops_dashboard",
                            "partner_portal"]
    assert _ids("globex") == ["cli", "demo_chat", "openai_compat", "ops_dashboard"]
    assert not SurfaceRegistry("globex").exists("partner_portal")
    bundle = SurfaceRegistry("acme").get("cursor.cursor_ide")
    assert (bundle.bundle_id, bundle.source, bundle.display_name) == ("cursor", "bundle:cursor", "Cursor IDE")
    assert [(a["command_type"], a["tenant_id"], a["principal_id"]) for a in audits] == [
        ("api.surface_create", "acme", "a@acme")]


def test_a_tenant_surface_takes_no_built_in_or_dotted_id(redis: MemoryRedis, audits: List[Dict[str, Any]],
                                                        record: Any) -> None:
    reg = SurfaceRegistry("acme")
    with pytest.raises(SurfaceConflictError):
        reg.create(surface_id="demo_chat")
    with pytest.raises(SurfaceValidationError):
        reg.create(surface_id="cursor.cursor_ide")
    reg.create(surface_id="memo-intake")
    with pytest.raises(SurfaceConflictError):
        reg.create(surface_id="memo-intake")


def test_built_in_and_bundle_surfaces_are_read_only(redis: MemoryRedis, audits: List[Dict[str, Any]],
                                                    record: Any) -> None:
    set_bundle_surfaces("acme", "cursor", _under("cursor", CURSOR), actor="bundle:cursor")
    reg = SurfaceRegistry("acme")
    for sid in ("demo_chat", "cursor.cursor_ide"):
        with pytest.raises(SurfaceReadOnlyError):
            reg.update(sid, display_name="Mine", actor="a@acme")
        with pytest.raises(SurfaceReadOnlyError):
            reg.delete(sid, actor="a@acme")
    with pytest.raises(SurfaceNotFoundError):
        reg.delete("nope", actor="a@acme")
    assert audits == []  # nothing was written


def test_the_tenants_admin_edits_and_deletes_its_own(redis: MemoryRedis, audits: List[Dict[str, Any]],
                                                     record: Any) -> None:
    reg = SurfaceRegistry("acme")
    reg.create(surface_id="partner_portal", created_by="a@acme")
    assert reg.update("partner_portal", display_name="Partners", actor="a@acme").display_name == "Partners"
    assert SurfaceRegistry("acme").get("partner_portal").display_name == "Partners"
    reg.delete("partner_portal", actor="a@acme")
    assert "partner_portal" not in _ids("acme")
    assert [a["command_type"] for a in audits] == ["api.surface_create", "api.surface_update", "api.surface_delete"]


def test_nothing_is_stored_when_the_audit_row_cannot_be_written(redis: MemoryRedis, record: Any,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    def _refused(_row: Any, strict: bool = False) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _refused)
    with pytest.raises(RuntimeError, match="audit store down"):
        SurfaceRegistry("acme").create(surface_id="partner_portal")
    assert record.surfaces("acme") == []


def test_a_bundles_surfaces_follow_its_version(redis: MemoryRedis, record: Any) -> None:
    first = set_bundle_surfaces("acme", "cursor", _under("cursor", CURSOR + [{"id": "cursor_cli"}]), actor="bundle:cursor")
    assert first == {"created": 2, "updated": 0, "removed": 0, "unchanged": 0}
    revision = record.revision("acme")

    same = set_bundle_surfaces("acme", "cursor", _under("cursor", CURSOR + [{"id": "cursor_cli"}]), actor="bundle:cursor")
    assert same["unchanged"] == 2 and record.revision("acme") == revision  # no change, no new revision

    renamed = [{"id": "cursor_ide", "display_name": "Cursor"}]
    assert set_bundle_surfaces("acme", "cursor", _under("cursor", renamed), actor="bundle:cursor") == {
        "created": 0, "updated": 1, "removed": 1, "unchanged": 0}
    assert [s.id for s in SurfaceRegistry("acme").list_surfaces() if s.bundle_id] == ["cursor.cursor_ide"]

    set_bundle_surfaces("acme", "cursor", _under("cursor", []), actor="bundle:cursor")  # an uninstall
    assert [s for s in SurfaceRegistry("acme").list_surfaces() if s.bundle_id] == []


def test_two_bundles_may_declare_the_same_id(redis: MemoryRedis, record: Any) -> None:
    set_bundle_surfaces("acme", "cursor", _under("cursor", [{"id": "ide"}]), actor="bundle:cursor")
    set_bundle_surfaces("acme", "zed", _under("zed", [{"id": "ide"}]), actor="bundle:zed")
    assert {s.id for s in SurfaceRegistry("acme").list_surfaces() if s.bundle_id} == {"cursor.ide", "zed.ide"}


def test_an_override_applies_in_its_tenant_only(redis: MemoryRedis, audits: List[Dict[str, Any]],
                                                record: Any) -> None:
    configured = ["demo_chat", "openai_compat"]
    SurfaceRegistry("acme").set_agent_allowlist("core.default", ["cli"], actor="a@acme")

    assert resolve_effective_allowlist(qualified_agent_id="core.default", config_allowed_surface_ids=configured,
                                       tenant_id="acme") == ["cli"]
    assert resolve_effective_allowlist(qualified_agent_id="core.default", config_allowed_surface_ids=configured,
                                       tenant_id="globex") == configured
    assert not agent_may_use_surface(qualified_agent_id="core.default", surface_id="demo_chat", tenant_id="acme")
    assert agent_may_use_surface(qualified_agent_id="core.default", surface_id="demo_chat", tenant_id="globex")

    SurfaceRegistry("acme").set_agent_allowlist("core.default", [], actor="a@acme")  # every surface
    assert resolve_effective_allowlist(qualified_agent_id="core.default", config_allowed_surface_ids=configured,
                                       tenant_id="acme") is None
    SurfaceRegistry("acme").clear_agent_allowlist("core.default", actor="a@acme")
    assert resolve_effective_allowlist(qualified_agent_id="core.default", config_allowed_surface_ids=configured,
                                       tenant_id="acme") == configured
    assert [a["command_type"] for a in audits] == ["api.surface_override_set", "api.surface_override_set",
                                                   "api.surface_override_clear"]


def test_an_override_names_surfaces_in_the_tenants_catalog(redis: MemoryRedis, audits: List[Dict[str, Any]],
                                                           record: Any) -> None:
    SurfaceRegistry("globex").create(surface_id="partner_portal")
    with pytest.raises(SurfaceValidationError, match="partner_portal"):
        SurfaceRegistry("acme").set_agent_allowlist("core.default", ["partner_portal"], actor="a@acme")


class _NoCatalog:
    """What a seat holds: no catalog login."""

    def __getattr__(self, name: str) -> Any:
        from motet.core.records.catalog import CatalogUnavailable

        def _refused(*_a: Any, **_k: Any) -> Any:
            raise CatalogUnavailable("no catalog database here")

        return _refused


def test_a_seat_reads_the_projection(redis: MemoryRedis, audits: List[Dict[str, Any]], record: Any) -> None:
    SurfaceRegistry("acme").create(surface_id="partner_portal")
    set_bundle_surfaces("acme", "cursor", _under("cursor", CURSOR), actor="bundle:cursor")
    SurfaceRegistry("acme").set_agent_allowlist("cursor.backend", ["cursor.cursor_ide"], actor="a@acme")

    seat = SurfaceRegistry("acme", record=_NoCatalog(), redis=redis)  # type: ignore[arg-type]
    assert {"partner_portal", "cursor.cursor_ide"} <= {s.id for s in seat.list_surfaces()}
    assert seat.get_agent_allowlist_overlay("cursor.backend") == (True, ["cursor.cursor_ide"])

    # A tenant with no projection: the seat has the built-ins and no overrides.
    other = SurfaceRegistry("globex", record=_NoCatalog(), redis=redis)  # type: ignore[arg-type]
    assert [s.id for s in other.list_surfaces()] == ["cli", "demo_chat", "openai_compat", "ops_dashboard"]
    assert other.get_agent_allowlist_overlay("cursor.backend") == (False, None)


def test_the_reconcile_rebuilds_a_lost_projection(redis: MemoryRedis, audits: List[Dict[str, Any]],
                                                  record: Any) -> None:
    SurfaceRegistry("acme").create(surface_id="partner_portal")
    for key in (surface_record.catalog_key("acme"), surface_record.allow_key("acme"),
                surface_record.revision_key("acme"), surface_record.SENTINEL_KEY):
        redis.delete(key)

    surface_record.reconcile_surfaces_projection(redis, record)

    seat = SurfaceRegistry("acme", record=_NoCatalog(), redis=redis)  # type: ignore[arg-type]
    assert seat.exists("partner_portal")
