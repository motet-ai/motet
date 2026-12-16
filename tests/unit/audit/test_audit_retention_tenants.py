"""
Motet - Audit Retention Tenant Settings Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    The audit retention pass reads every tenant's setting from its stored
    domain record, a tenant whose Valkey sleeps included, and reads no
    tenant Valkey. A tenant whose record cannot be read is reported as
    unknown and none of its rows are deleted that pass.

Dependencies:
    - motet.core.audit.retention: tenant_retention_days, run_retention

Usage:
    pytest tests/unit/audit/test_audit_retention_tenants.py -q

Notes:
    - The registry is a stand-in with ``record.indexed_ids`` and
      ``stored_domains``; ``list_domains`` (the projection listing that
      leaves out sleeping tenants) raises if it is called.
    - The database is a recorder: each DELETE names the tenant it runs for.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.audit import retention


def _registry(stored: Dict[str, Any], *, broken: frozenset = frozenset()) -> SimpleNamespace:
    def _stored_domains(ids: List[str]) -> Dict[str, Any]:
        out = {}
        for tid in ids:
            if tid in broken:
                raise RuntimeError("record unreadable")
            if tid in stored:
                out[tid] = stored[tid]
        return out

    def _no_listing() -> None:
        raise AssertionError("the projection listing reads tenant Valkeys and leaves out sleeping tenants")

    return SimpleNamespace(record=SimpleNamespace(indexed_ids=lambda: ["acme", "globex", "initech", "nodomain"]),
                           stored_domains=_stored_domains, list_domains=_no_listing)


def test_every_tenants_setting_comes_from_its_stored_record_asleep_or_not(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_AUDIT_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("MOTET_AUDIT_RETENTION_MAX_DAYS", raising=False)
    registry = _registry({
        "acme": SimpleNamespace(tenant_id="acme", audit_retention_days=90),
        # globex's Valkey sleeps: its setting is still its own, not the 365-day default.
        "globex": SimpleNamespace(tenant_id="globex", audit_retention_days=60),
        "initech": SimpleNamespace(tenant_id="initech", audit_retention_days=0),
    })
    days, unknown = retention.tenant_retention_days(registry)
    assert days == {"platform": 365, "acme": 90, "globex": 60, "initech": 365}
    assert unknown == []  # nodomain has no domain: not named, nothing deleted by tenant


class _Cursor:
    def __init__(self, log: List[Any]) -> None:
        self.log = log
        self.rowcount = 0

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.log.append((sql, params))
        self.rowcount = 1 if "DELETE FROM" in sql and isinstance(params, dict) else 0

    def fetchone(self) -> Any:
        return ["x"]


class _Conn:
    def __init__(self) -> None:
        self.log: List[Any] = []

    def __enter__(self) -> "_Conn":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def cursor(self) -> _Cursor:
        return _Cursor(self.log)

    def transaction(self) -> "_Conn":
        return self


def test_a_tenant_whose_record_cannot_be_read_has_nothing_deleted_and_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_AUDIT_RETENTION_DAYS", raising=False)
    registry = _registry({"acme": SimpleNamespace(tenant_id="acme", audit_retention_days=90)}, broken=frozenset({"globex"}))
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry", lambda *a, **k: registry)
    for name in ("motet.core.cost.seat_usage_record.delete_before",
                 "motet.core.cost.workspace_storage_record.delete_before",
                 "motet.core.activity.store.delete_expired",
                 "motet.core.oversight.checks.delete_expired_outcomes"):
        monkeypatch.setattr(name, lambda *a, **k: 0)
    conn = _Conn()
    report = retention.run_retention(connect=lambda *a, **k: conn, url="postgresql://retainer",
                                     now=datetime(2026, 11, 24, tzinfo=timezone.utc))
    deleted_for = sorted(p["tenant_id"] for sql, p in conn.log if isinstance(p, dict) and "tenant_id" in p)
    assert deleted_for == ["acme", "platform"]  # globex is not touched
    assert report["unknown"] == ["globex"]
