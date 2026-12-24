"""
Motet - In-memory catalog records for tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    Dict-backed stand-ins for the catalog records, with the Postgres
    records' semantics, so unit tests run without a database:
    ``MemoryServiceAccountRecord`` (``get`` any state, ``revoke`` once,
    ``list_active`` live rows only) and ``MemoryTenantCatalogRecord``
    (tenants, projects that go with their tenant, compute domains, and the
    per-tenant revision every write bumps) and ``MemoryBundleRecord`` (every
    owner's bundle registry; a write runs on a copy that replaces the store
    only when ``fn`` returns, and after-commit callbacks run then) and
    ``MemoryScheduleRecord`` (schedules: fields merged, status moved only
    from the states a write allows), ``MemorySeatHostRecord`` (the seat
    hosts' durable rows; ``puts`` counts the writes) and ``MemoryBudgetRecord`` (budget
    limits; each write bumps the tenant's revision) and
    ``MemorySurfaceCatalogRecord`` (a tenant's surfaces and agent surface
    overrides; each change bumps the tenant's revision) and
    ``MemoryGrantRecord`` (access grants; ``active_for`` returns the
    holder's open grants; an end moves or ends an open grant only) and
    ``MemoryToolRuleRecord`` (an organization's tool rules; each change
    bumps the tenant's revision; one rule per tool, project and agent) and
    ``MemoryApprovalRecord`` (approval requests; a decision moves a pending
    request only) and ``MemoryActionScopeRecord`` (where the action record is
    on; each change bumps the tenant's revision; one scope per project and
    agent) and ``MemoryCheckSettingRecord`` (machine check settings; a put
    replaces the setting for its check and scope and moves the same
    revision) and ``MemoryProviderToolSettingRecord`` (whether agents may use
    the provider's own tools; the same, per scope).

Dependencies:
    - motet.core.security.service_account_record: the record interface
    - motet.core.tenancy.tenant_catalog_record: the record interface
    - motet.core.bundles.bundle_record: the record interface and ``OwnerState``
    - motet.core.orchestration.scheduling.schedule_record: the record interface
    - motet.core.cost.budget_record: the record interface
    - motet.core.privacy.grants: the grant record interface
    - motet.core.oversight.tool_policy: the tool rule record interface
    - motet.core.oversight.approvals: the approval record interface
    - motet.core.oversight.action_record: the action record scope interface
    - motet.core.oversight.checks: the check setting interface
    - motet.core.oversight.provider_tools: the provider tools setting interface

Usage:
    from tests.fixtures.memory_catalog import MemoryServiceAccountRecord
    from motet.core.security.service_account_record import set_service_account_record
    set_service_account_record(MemoryServiceAccountRecord())

Notes:
    - ``calls`` counts operations by name, so a test can tell a Valkey hit
      from a record read.
"""

from __future__ import annotations

import copy
import dataclasses
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from motet.core.cost.budget_record import BudgetRecord
from motet.core.models.provider_policy import PolicyDocument, ProviderPolicyRecord
from motet.core.memory.policy import MemoryPolicyDocument, MemoryPolicyRecord
from motet.core.security.people_invitations import InvitationRecord, InvitedRoles
from motet.core.privacy.grants import Grant, GrantRecord
from motet.core.oversight.approvals import Approval, ApprovalRecord, Metrics, Status
from motet.core.oversight.action_record import ActionScopeRecord, RecordScope, get_action_scope_record
from motet.core.oversight.checks import CheckSetting, CheckSettingRecord
from motet.core.oversight.provider_tools import ProviderToolSetting, ProviderToolSettingRecord
from motet.core.oversight.tool_policy import ToolRule, ToolRuleRecord
from motet.core.surfaces.record import Override, SurfaceCatalogRecord, SurfaceRow, bundle_source
from motet.core.distributed.seats.host_record import SeatHostRecord, SeatHostRow
from motet.core.distributed.seats.snapshot_record import SeatSnapshotRecord, SeatSnapshotRow
from motet.core.bundles.bundle_record import (
    HISTORY_PROJECTED,
    NAME_DECLINED,
    BundleRecord,
    BundleTx,
    OwnerState,
)
from motet.core.orchestration.scheduling.schedule_record import (
    ScheduleQuery,
    ScheduleRecord,
    ScheduleRow,
)
from motet.core.security.service_account_record import ServiceAccountRecord, ServiceAccountRow
from motet.core.tenancy.tenant_catalog_record import Snapshot, TenantCatalogRecord, TenantRow


class MemoryServiceAccountRecord(ServiceAccountRecord):
    def __init__(self) -> None:
        self.rows: Dict[str, ServiceAccountRow] = {}
        self.calls: Counter = Counter()

    def get(self, ref: str) -> Optional[ServiceAccountRow]:
        self.calls["get"] += 1
        return self.rows.get(ref)

    def insert(self, row: ServiceAccountRow) -> None:
        self.calls["insert"] += 1
        if row.ref in self.rows:
            raise ValueError(f"duplicate service account {row.ref}")
        self.rows[row.ref] = row

    def revoke(self, ref: str, at: datetime) -> bool:
        self.calls["revoke"] += 1
        row = self.rows.get(ref)
        if row is None or row.revoked_at is not None:
            return False
        self.rows[ref] = dataclasses.replace(row, revoked_at=at)
        return True

    def list_active(self, tenant_id: Optional[str] = None, project_id: Optional[str] = None) -> List[ServiceAccountRow]:
        self.calls["list"] += 1
        return sorted(
            (row for row in self.rows.values()
             if row.live() and (tenant_id is None or row.tenant_id == tenant_id)
             and (project_id is None or row.project_id == project_id)),
            key=lambda row: row.created_at,
        )


class MemoryTenantCatalogRecord(TenantCatalogRecord):
    def __init__(self) -> None:
        self.tenants: Dict[str, TenantRow] = {}
        self.projects: Dict[Tuple[str, str], TenantRow] = {}
        self.domains: Dict[str, Dict[str, str]] = {}
        self.services: Dict[Tuple[str, str], str] = {}
        self.revs: Dict[str, int] = {}
        self.calls: Counter = Counter()

    def _bump(self, tenant_id: str) -> None:
        self.revs[tenant_id] = self.revs.get(tenant_id, 0) + 1

    def get_tenant(self, tenant_id: str) -> Optional[TenantRow]:
        self.calls["get_tenant"] += 1
        row = self.tenants.get(tenant_id)
        return dict(row) if row else None

    def create_tenant(self, row: TenantRow) -> bool:
        if row["id"] in self.tenants:
            return False
        self.tenants[row["id"]] = dict(row)
        self._bump(row["id"])
        return True

    def update_tenant(self, row: TenantRow) -> None:
        if row["id"] in self.tenants:
            self.tenants[row["id"]].update({k: row[k] for k in ("name", "status", "description", "updated_at", "admin_data_access")})
        self._bump(row["id"])

    def delete_tenant(self, tenant_id: str) -> None:
        self.tenants.pop(tenant_id, None)
        for key in [k for k in self.projects if k[0] == tenant_id]:
            del self.projects[key]
        for key in [k for k in self.services if k[0] == tenant_id]:
            del self.services[key]  # the foreign key's cascade
        self._bump(tenant_id)

    def list_tenants(self) -> List[TenantRow]:
        return [dict(self.tenants[t]) for t in sorted(self.tenants)]

    def get_project(self, tenant_id: str, project_id: str) -> Optional[TenantRow]:
        row = self.projects.get((tenant_id, project_id))
        return dict(row) if row else None

    def create_project(self, row: TenantRow) -> bool:
        key = (row["tenant_id"], row["id"])
        if row["tenant_id"] not in self.tenants:
            raise ValueError(f"no tenant {row['tenant_id']}")  # the foreign key
        if key in self.projects:
            return False
        self.projects[key] = {"file_sharing": "members", "workflow_sharing": "members", "agent_accounts": "off",
                              **dict(row)}
        self._bump(row["tenant_id"])
        return True

    def update_project(self, row: TenantRow) -> None:
        key = (row["tenant_id"], row["id"])
        if key in self.projects:
            self.projects[key].update({k: row[k] for k in ("name", "status", "description", "updated_at")})
            self.projects[key]["file_sharing"] = row.get("file_sharing") or "members"
            self.projects[key]["workflow_sharing"] = row.get("workflow_sharing") or "members"
            self.projects[key]["agent_accounts"] = row.get("agent_accounts") or "off"
        self._bump(row["tenant_id"])

    def delete_project(self, tenant_id: str, project_id: str) -> bool:
        found = self.projects.pop((tenant_id, project_id), None) is not None
        if found:
            self._bump(tenant_id)
        return found

    def list_projects(self, tenant_id: str) -> List[TenantRow]:
        return [dict(self.projects[k]) for k in sorted(self.projects) if k[0] == tenant_id]

    def seed(self, tenant_id: str, *project_ids: str, status: str = "active") -> None:
        """Put ``tenant_id`` in the catalog with ``default`` and ``project_ids``, as provisioning would."""
        now = "2026-01-01T00:00:00+00:00"
        self.tenants.setdefault(tenant_id, {"id": tenant_id, "name": tenant_id, "status": "active",
                                            "description": "", "created_at": now, "updated_at": now})
        for project_id in ("default", *project_ids):
            self.projects[(tenant_id, project_id)] = {
                "tenant_id": tenant_id, "id": project_id, "name": project_id, "description": "",
                "status": status if project_id in project_ids else "active", "created_at": now, "updated_at": now,
                "file_sharing": "members",
            }

    def get_domain(self, tenant_id: str) -> Optional[Dict[str, str]]:
        fields = self.domains.get(tenant_id)
        return dict(fields) if fields is not None else None

    def put_domain(self, tenant_id: str, fields: Dict[str, str]) -> None:
        self.domains[tenant_id] = dict(fields)
        self._bump(tenant_id)

    def update_domain(self, tenant_id: str, changes: Dict[str, str]) -> bool:
        found = tenant_id in self.domains
        if found:
            self.domains[tenant_id].update(changes)
            self._bump(tenant_id)
        return found

    def delete_domain(self, tenant_id: str) -> bool:
        found = self.domains.pop(tenant_id, None) is not None
        if found:
            self._bump(tenant_id)
        return found

    def list_services(self, tenant_id: str) -> Dict[str, str]:
        return {k[1]: record for k, record in sorted(self.services.items()) if k[0] == tenant_id}

    def put_service(self, tenant_id: str, service_id: str, record: str, updated_by: str) -> None:
        if tenant_id not in self.tenants:
            raise ValueError(f"no tenant {tenant_id}")  # the foreign key
        self.services[(tenant_id, service_id)] = record
        self._bump(tenant_id)

    def delete_service(self, tenant_id: str, service_id: str) -> bool:
        found = self.services.pop((tenant_id, service_id), None) is not None
        if found:
            self._bump(tenant_id)
        return found

    def snapshot(self, tenant_id: str) -> Snapshot:
        self.calls["snapshot"] += 1
        if tenant_id not in self.revs:
            return 0, None, None, {}, {}, {}, {}
        tenant = self.tenants.get(tenant_id)
        sharing = {k[1]: row.get("file_sharing") or "members" for k, row in self.projects.items() if k[0] == tenant_id}
        workflows = {k[1]: row.get("workflow_sharing") or "members"
                     for k, row in self.projects.items() if k[0] == tenant_id}
        accounts = {k[1]: row.get("agent_accounts") or "off" for k, row in self.projects.items() if k[0] == tenant_id}
        return (self.revs[tenant_id], self.get_domain(tenant_id),
                (tenant.get("status") or "active") if tenant else None, sharing, workflows, accounts,
                self.list_services(tenant_id))

    def revisions(self) -> List[Tuple[str, int]]:
        self.calls["revisions"] += 1
        return sorted(self.revs.items())

    def indexed_ids(self) -> List[str]:
        return sorted(set(self.tenants) | set(self.domains))


class _BundleStore:
    def __init__(self) -> None:
        self.packages: Dict[Tuple[str, str, str], Tuple[Dict[str, Any], float]] = {}
        self.installs: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.history: List[Tuple[str, str, float, Dict[str, Any]]] = []
        self.withdrawn: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self.images: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.names: Set[Tuple[str, str, str]] = set()
        self.claims: Dict[Tuple[str, str], str] = {}
        self.publishers: Set[str] = set()
        self.revs: Dict[str, int] = {}


class _MemoryBundleTx(BundleTx):
    def __init__(self, store: _BundleStore, owner: str) -> None:
        self.s = store
        self.owner = owner
        self.callbacks: List[Callable[[], None]] = []

    def get_package(self, owner: str, name: str, version: str) -> Optional[Dict[str, Any]]:
        found = self.s.packages.get((owner, name, version))
        return copy.deepcopy(found[0]) if found else None

    def put_package(self, name: str, version: str, record: Dict[str, Any], published_at: float) -> None:
        self.s.packages[(self.owner, name, version)] = (copy.deepcopy(record), float(published_at))

    def delete_package(self, name: str, version: str) -> bool:
        return self.s.packages.pop((self.owner, name, version), None) is not None

    def versions(self, owner: str, name: str) -> List[str]:
        rows = [(at, v) for (o, n, v), (_r, at) in self.s.packages.items() if o == owner and n == name]
        return [v for _at, v in sorted(rows)]

    def get_install(self, owner: str, name: str) -> Optional[Dict[str, Any]]:
        found = self.s.installs.get((owner, name))
        return copy.deepcopy(found) if found else None

    def put_install(self, name: str, record: Dict[str, Any]) -> None:
        self.s.installs[(self.owner, name)] = copy.deepcopy(record)

    def delete_install(self, name: str) -> bool:
        return self.s.installs.pop((self.owner, name), None) is not None

    def add_history(self, name: str, at: float, entry: Dict[str, Any]) -> None:
        self.s.history.append((self.owner, name, float(at), copy.deepcopy(entry)))

    def withdrawn(self, publisher: str, name: str) -> Dict[str, Dict[str, Any]]:
        return {v: copy.deepcopy(e) for (p, n, v), e in self.s.withdrawn.items() if p == publisher and n == name}

    def put_withdrawn(self, name: str, version: str, entry: Dict[str, Any]) -> None:
        self.s.withdrawn[(self.owner, name, version)] = copy.deepcopy(entry)

    def get_image(self, owner: str, content_key: str) -> Optional[Dict[str, Any]]:
        found = self.s.images.get((owner, content_key))
        return copy.deepcopy(found) if found else None

    def put_image(self, content_key: str, entry: Dict[str, Any]) -> None:
        self.s.images[(self.owner, content_key)] = copy.deepcopy(entry)

    def delete_image(self, content_key: str) -> None:
        self.s.images.pop((self.owner, content_key), None)

    def set_name(self, kind: str, name: str, present: bool) -> None:
        (self.s.names.add if present else self.s.names.discard)((self.owner, kind, name))

    def put_claim(self, name: str, source_fingerprint: str) -> None:
        self.s.claims[(self.owner, name)] = source_fingerprint

    def delete_claim(self, name: str) -> str:
        return self.s.claims.pop((self.owner, name), "")

    def add_publisher(self) -> None:
        self.s.publishers.add(self.owner)

    def after_commit(self, fn: Callable[[], None]) -> None:
        self.callbacks.append(fn)

    def state(self) -> OwnerState:
        o = self.owner
        state = OwnerState(owner=o, published=o in self.s.publishers)
        for (owner, name, version), (record, at) in self.s.packages.items():
            if owner == o:
                state.packages[(name, version)] = (copy.deepcopy(record), at)
        state.installs = {n: copy.deepcopy(r) for (owner, n), r in self.s.installs.items() if owner == o}
        for owner, name, at, entry in self.s.history:
            if owner == o:
                state.history.setdefault(name, []).append((at, copy.deepcopy(entry)))
        state.history = {n: entries[-HISTORY_PROJECTED:] for n, entries in state.history.items()}
        for (publisher, name, version), entry in self.s.withdrawn.items():
            if publisher == o:
                state.withdrawn.setdefault(name, {})[version] = copy.deepcopy(entry)
        state.images = {k: copy.deepcopy(e) for (owner, k), e in self.s.images.items() if owner == o}
        for owner, kind, name in self.s.names:
            if owner == o and kind == NAME_DECLINED:
                state.declined.add(name)
        state.claims = {n: fp for (publisher, n), fp in self.s.claims.items() if publisher == o}
        return state


class MemoryBundleRecord(BundleRecord):
    def __init__(self) -> None:
        self.store = _BundleStore()
        self.calls: Counter = Counter()

    def write(self, owner: str, fn: Callable[[BundleTx], Any]) -> Tuple[int, OwnerState, Any]:
        self.calls["write"] += 1
        staged = copy.deepcopy(self.store)
        staged.revs[owner] = staged.revs.get(owner, 0) + 1
        tx = _MemoryBundleTx(staged, owner)
        result = fn(tx)
        state = tx.state()
        self.store = staged
        for callback in tx.callbacks:
            callback()
        return staged.revs[owner], state, result

    def snapshot(self, owner: str) -> Tuple[int, OwnerState]:
        self.calls["snapshot"] += 1
        return self.store.revs.get(owner, 0), _MemoryBundleTx(self.store, owner).state()

    def revisions(self) -> List[Tuple[str, int]]:
        return sorted(self.store.revs.items())


class MemoryScheduleRecord(ScheduleRecord):
    def __init__(self) -> None:
        self.rows: Dict[str, ScheduleRow] = {}
        self.calls: Counter = Counter()

    def insert(self, row: ScheduleRow) -> None:
        if row.schedule_id in self.rows:
            raise ValueError(f"duplicate schedule {row.schedule_id}")
        self.rows[row.schedule_id] = copy.deepcopy(row)

    def get(self, schedule_id: str) -> Optional[ScheduleRow]:
        self.calls["get"] += 1
        row = self.rows.get(schedule_id)
        return copy.deepcopy(row) if row else None

    def list(self, query: ScheduleQuery) -> List[ScheduleRow]:
        self.calls["list"] += 1
        found = [row for row in self.rows.values()
                 if all(getattr(query, name) is None or getattr(row, name) == getattr(query, name)
                        for name in ("tenant_id", "project_id", "created_by", "status"))
                 and (query.schedule_types is None or row.schedule_type in query.schedule_types)]
        found.sort(key=lambda r: r.schedule_id)
        found.sort(key=lambda r: r.created_at, reverse=True)
        page = found[query.offset:] if query.limit is None else found[query.offset:query.offset + query.limit]
        return [copy.deepcopy(row) for row in page]

    def update_fields(self, schedule_id: str, changes: Dict[str, Any], *, status: Optional[str] = None,
                      only_from: Any = ()) -> bool:
        row = self.rows.get(schedule_id)
        if row is None:
            return False
        row.fields.update(copy.deepcopy(changes))
        if status is not None:
            self.set_status(schedule_id, status, only_from=only_from)
        return True

    def update_and_move(self, schedule_id: str, changes: Dict[str, Any], *, status: str,
                        only_from: Any = ()) -> Tuple[bool, bool]:
        row = self.rows.get(schedule_id)
        if row is None:
            return False, False
        row.fields.update(copy.deepcopy(changes))
        return True, self.set_status(schedule_id, status, only_from=only_from)

    def set_status(self, schedule_id: str, status: str, *, only_from: Any = ()) -> bool:
        row = self.rows.get(schedule_id)
        if row is None or (only_from and row.status not in list(only_from)):
            return False
        row.status = status
        return True

    def delete(self, schedule_id: str) -> bool:
        return self.rows.pop(schedule_id, None) is not None

    def count_live(self, tenant_id: str, *, created_by: Optional[str] = None) -> int:
        from motet.core.orchestration.scheduling.schedule_record import LIVE_STATUSES

        return sum(1 for row in self.rows.values()
                   if row.tenant_id == tenant_id and row.status in LIVE_STATUSES
                   and row.fields.get("counted") is not False
                   and (created_by is None or row.created_by == created_by))


class MemoryBudgetRecord(BudgetRecord):
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, str]] = {}
        self.revs: Dict[str, int] = {}

    def get(self, tenant_id: str) -> Optional[Dict[str, str]]:
        row = self.rows.get(tenant_id)
        return dict(row) if row is not None else None

    def put(self, tenant_id: str, fields: Dict[str, str]) -> None:
        self.rows[tenant_id] = dict(fields)
        self.revs[tenant_id] = self.revs.get(tenant_id, 0) + 1

    def snapshot(self, tenant_id: str) -> Tuple[int, Optional[Dict[str, str]]]:
        return self.revs.get(tenant_id, 0), self.get(tenant_id)

    def revisions(self) -> List[Tuple[str, int]]:
        return sorted(self.revs.items())


class MemoryProviderPolicyRecord(ProviderPolicyRecord):
    def __init__(self) -> None:
        self.rows: Dict[str, PolicyDocument] = {}
        self.revs: Dict[str, int] = {}

    def get(self, owner: str) -> Optional[PolicyDocument]:
        doc = self.rows.get(owner)
        return doc.model_copy(deep=True) if doc is not None else None

    def put(self, owner: str, doc: PolicyDocument, *, actor: str) -> None:
        self.rows[owner] = doc.model_copy(deep=True)
        self.revs[owner] = self.revs.get(owner, 0) + 1

    def delete(self, owner: str) -> bool:
        existed = self.rows.pop(owner, None) is not None
        self.revs[owner] = self.revs.get(owner, 0) + 1
        return existed

    def revision(self, owner: str) -> int:
        return self.revs.get(owner, 0)

    def revisions(self) -> List[Tuple[str, int]]:
        return sorted(self.revs.items())


class MemoryMemoryPolicyRecord(MemoryPolicyRecord):
    """``catalog.memory_policies`` in a dict, with a revision per tenant."""

    def __init__(self) -> None:
        self.rows: Dict[str, MemoryPolicyDocument] = {}
        self.revs: Dict[str, int] = {}

    def get(self, tenant_id: str) -> Optional[MemoryPolicyDocument]:
        doc = self.rows.get(tenant_id)
        return doc.model_copy(deep=True) if doc is not None else None

    def put(self, tenant_id: str, doc: MemoryPolicyDocument, *, actor: str) -> None:
        self.rows[tenant_id] = doc.model_copy(deep=True)
        self.revs[tenant_id] = self.revs.get(tenant_id, 0) + 1

    def delete(self, tenant_id: str) -> bool:
        existed = self.rows.pop(tenant_id, None) is not None
        self.revs[tenant_id] = self.revs.get(tenant_id, 0) + 1
        return existed

    def revision(self, tenant_id: str) -> int:
        return self.revs.get(tenant_id, 0)

    def revisions(self) -> List[Tuple[str, int]]:
        return sorted(self.revs.items())


class MemorySurfaceCatalogRecord(SurfaceCatalogRecord):
    """``catalog.surfaces`` and ``catalog.surface_overrides`` in dicts, with a revision per tenant."""

    def __init__(self) -> None:
        self.rows: Dict[Tuple[str, str], SurfaceRow] = {}
        self.override_rows: Dict[Tuple[str, str], Override] = {}
        self.revs: Dict[str, int] = {}

    def _bump(self, tenant_id: str) -> None:
        self.revs[tenant_id] = self.revs.get(tenant_id, 0) + 1

    def surfaces(self, tenant_id: str) -> List[SurfaceRow]:
        return [row for (tenant, _sid), row in sorted(self.rows.items()) if tenant == tenant_id]

    def create_surface(self, row: SurfaceRow, *, actor: str) -> bool:
        key = (row.tenant_id, row.surface_id)
        if key in self.rows:
            return False
        now = datetime.utcnow().isoformat()
        self.rows[key] = dataclasses.replace(row, created_by=actor or "", created_at=now, updated_at=now)
        self._bump(row.tenant_id)
        return True

    def update_surface(self, row: SurfaceRow) -> bool:
        key = (row.tenant_id, row.surface_id)
        held = self.rows.get(key)
        if held is None or held.source != row.source:
            return False
        self.rows[key] = dataclasses.replace(held, display_name=row.display_name, description=row.description,
                                             updated_at=datetime.utcnow().isoformat())
        self._bump(row.tenant_id)
        return True

    def delete_surface(self, tenant_id: str, surface_id: str) -> bool:
        if self.rows.pop((tenant_id, surface_id), None) is None:
            return False
        self._bump(tenant_id)
        return True

    def replace_bundle_surfaces(self, tenant_id: str, bundle_id: str, rows: List[SurfaceRow], *,
                                actor: str) -> Dict[str, int]:
        source = bundle_source(bundle_id)
        held = {sid: row for (tenant, sid), row in self.rows.items() if tenant == tenant_id and row.source == source}
        wanted = {row.surface_id: row for row in rows}
        counts = {"created": 0, "updated": 0, "removed": 0, "unchanged": 0}
        for sid in set(held) - set(wanted):
            del self.rows[(tenant_id, sid)]
            counts["removed"] += 1
        now = datetime.utcnow().isoformat()
        for sid, row in wanted.items():
            if sid not in held:
                self.rows[(tenant_id, sid)] = dataclasses.replace(row, source=source, created_by=actor or "",
                                                                  created_at=now, updated_at=now)
                counts["created"] += 1
            elif (held[sid].display_name, held[sid].description) != (row.display_name, row.description):
                self.rows[(tenant_id, sid)] = dataclasses.replace(held[sid], display_name=row.display_name,
                                                                  description=row.description, updated_at=now)
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1
        if counts["created"] or counts["updated"] or counts["removed"]:
            self._bump(tenant_id)
        return counts

    def overrides(self, tenant_id: str) -> Dict[str, Override]:
        return {agent: (list(ids) if ids is not None else None)
                for (tenant, agent), ids in self.override_rows.items() if tenant == tenant_id}

    def set_override(self, tenant_id: str, agent_id: str, surface_ids: Override, *, actor: str) -> None:
        self.override_rows[(tenant_id, agent_id)] = list(surface_ids) if surface_ids is not None else None
        self._bump(tenant_id)

    def clear_override(self, tenant_id: str, agent_id: str) -> bool:
        if (tenant_id, agent_id) not in self.override_rows:
            return False
        del self.override_rows[(tenant_id, agent_id)]
        self._bump(tenant_id)
        return True

    def revision(self, tenant_id: str) -> int:
        return self.revs.get(tenant_id, 0)

    def revisions(self) -> List[Tuple[str, int]]:
        return sorted(self.revs.items())


class MemorySeatHostRecord(SeatHostRecord):
    def __init__(self) -> None:
        self.rows: Dict[str, SeatHostRow] = {}
        self.puts = 0

    def get(self, host_id: str) -> Optional[SeatHostRow]:
        return self.rows.get(host_id)

    def put(self, row: SeatHostRow) -> None:
        self.rows[row.host_id] = row
        self.puts += 1

    def delete(self, host_id: str) -> None:
        self.rows.pop(host_id, None)

    def list(self) -> List[SeatHostRow]:
        return [self.rows[h] for h in sorted(self.rows)]


class MemorySeatSnapshotRecord(SeatSnapshotRecord):
    """``catalog.seat_snapshots`` in a dict keyed by (snapshot_id, host_id), with the put's merge rules."""

    def __init__(self) -> None:
        self.rows: Dict[Tuple[str, str], SeatSnapshotRow] = {}

    def put(self, row: SeatSnapshotRow) -> None:
        old = self.rows.get((row.snapshot_id, row.host_id))
        if old is not None:
            row = dataclasses.replace(
                row,
                seat_id=row.seat_id or old.seat_id, owner=row.owner or old.owner,
                service_id=row.service_id or old.service_id, instance_key=row.instance_key or old.instance_key,
                fields=row.fields or old.fields, size_class=row.size_class or old.size_class,
                size_bytes=row.size_bytes if row.size_bytes is not None else old.size_bytes,
                pushed_at=old.pushed_at if old.pushed_at is not None else row.pushed_at,
                created_at=old.created_at, alias=old.alias, tenant_id=old.tenant_id, role=old.role,
            )
        self.rows[(row.snapshot_id, row.host_id)] = row

    def list(self, *, host_id: Optional[str] = None, tenant_id: Optional[str] = None, role: Optional[str] = None,
             live: Optional[bool] = True, limit: int = 0) -> List[SeatSnapshotRow]:
        out = [
            r for r in self.rows.values()
            if (host_id is None or r.host_id == host_id) and (tenant_id is None or r.tenant_id == tenant_id)
            and (role is None or r.role == role)
            and (live is None or (r.gone_at is None) == live)
        ]
        out.sort(key=lambda r: (-r.created_at, r.snapshot_id, r.host_id))
        return out[:limit] if limit > 0 else out

    def mark_gone(self, keys: Any, at: float) -> int:
        n = 0
        for key in keys:
            row = self.rows.get(tuple(key))
            if row is not None and row.gone_at is None:
                self.rows[tuple(key)] = dataclasses.replace(row, gone_at=at)
                n += 1
        return n

    def mark_pushed(self, snapshot_ids: Any, at: float) -> int:
        ids = set(snapshot_ids)
        n = 0
        for key, row in list(self.rows.items()):
            if row.snapshot_id in ids and row.pushed_at is None:
                self.rows[key] = dataclasses.replace(row, pushed_at=at)
                n += 1
        return n

    def purge_gone(self, before: float) -> int:
        doomed = [k for k, r in self.rows.items() if r.gone_at is not None and r.gone_at < before]
        for key in doomed:
            del self.rows[key]
        return len(doomed)

    def raise_volume_seal(self, volume_id: str, seal: str) -> int:
        from motet.core.distributed.seats.snapshot_record import VOLUME_SEAL_FIELD, seal_order

        n = 0
        for key, row in list(self.rows.items()):
            if (row.gone_at is None and row.fields.get("volume_id") == volume_id
                    and seal_order(row.fields.get(VOLUME_SEAL_FIELD)) < seal_order(seal)):
                self.rows[key] = dataclasses.replace(row, fields={**row.fields, VOLUME_SEAL_FIELD: seal})
                n += 1
        return n


class MemoryGrantRecord(GrantRecord):
    def __init__(self) -> None:
        self.grants: Dict[str, Grant] = {}

    def active_for(self, tenant_id: str, holder_id: str, *, now: Optional[datetime] = None) -> List[Grant]:
        moment = now or datetime.now(timezone.utc)
        return sorted((g for g in self.grants.values()
                       if g.tenant_id == tenant_id and g.holder_id == holder_id and g.active(moment)),
                      key=lambda g: g.starts_at)

    def create(self, grant: Grant) -> None:
        self.grants[grant.grant_id] = grant

    def get(self, tenant_id: str, grant_id: str) -> Optional[Grant]:
        grant = self.grants.get(grant_id)
        return grant if grant is not None and grant.tenant_id == tenant_id else None

    def list_kind(self, tenant_id: str, kind: Any, *, ended_since: Optional[datetime] = None,
                  limit: int = 200) -> List[Grant]:
        since = ended_since or datetime.now(timezone.utc)
        kept = [g for g in self.grants.values() if g.tenant_id == tenant_id and g.kind == kind
                and (g.ended_at or g.ends_at or datetime.max.replace(tzinfo=timezone.utc)) >= since]
        return sorted(kept, key=lambda g: g.starts_at, reverse=True)[:limit]

    def set_holder(self, tenant_id: str, grant_id: str, holder_id: str) -> bool:
        grant = self._open(tenant_id, grant_id)
        if grant is None or grant.holder_id:
            return False
        self.grants[grant_id] = dataclasses.replace(grant, holder_id=holder_id)
        return True

    def by_case(self, tenant_id: str, case_id: str) -> List[Grant]:
        return sorted((g for g in self.grants.values() if g.tenant_id == tenant_id and g.case_id == case_id),
                      key=lambda g: g.starts_at)

    def _open(self, tenant_id: str, grant_id: str) -> Optional[Grant]:
        grant = self.get(tenant_id, grant_id)
        return grant if grant is not None and grant.active(datetime.now(timezone.utc)) else None

    def set_end(self, tenant_id: str, grant_id: str, ends_at: datetime) -> bool:
        grant = self._open(tenant_id, grant_id)
        if grant is None:
            return False
        self.grants[grant_id] = dataclasses.replace(grant, ends_at=ends_at)
        return True

    def end(self, tenant_id: str, grant_id: str, ended_at: datetime) -> bool:
        grant = self._open(tenant_id, grant_id)
        if grant is None:
            return False
        self.grants[grant_id] = dataclasses.replace(grant, ended_at=ended_at)
        return True


class MemoryToolRuleRecord(ToolRuleRecord):
    """``catalog.tool_rules`` in a dict, with a revision per tenant."""

    def __init__(self) -> None:
        self.rules: Dict[str, ToolRule] = {}
        self.revs: Dict[str, int] = {}

    def list(self, tenant_id: str) -> List[ToolRule]:
        return sorted((r for r in self.rules.values() if r.tenant_id == tenant_id),
                      key=lambda r: (r.tool, r.command, r.project_id, r.agent_id))

    def add(self, rule: ToolRule) -> bool:
        if any(r.tenant_id == rule.tenant_id and (r.tool, r.command, r.project_id, r.agent_id) ==
               (rule.tool, rule.command, rule.project_id, rule.agent_id) for r in self.rules.values()):
            return False
        self.rules[rule.rule_id] = rule
        self.revs[rule.tenant_id] = self.revs.get(rule.tenant_id, 0) + 1
        return True

    def remove(self, tenant_id: str, rule_id: str) -> Optional[ToolRule]:
        rule = self.rules.get(rule_id)
        if rule is None or rule.tenant_id != tenant_id:
            return None
        del self.rules[rule_id]
        self.revs[tenant_id] = self.revs.get(tenant_id, 0) + 1
        return rule

    def revision(self, tenant_id: str) -> int:
        return self.revs.get(tenant_id, 0)

    def revisions(self) -> List[Tuple[str, int]]:
        return sorted(self.revs.items())


class MemoryActionScopeRecord(ActionScopeRecord):
    """``catalog.action_record_scopes`` in a dict, with a revision per tenant."""

    def __init__(self) -> None:
        self.scopes: Dict[str, RecordScope] = {}
        self.revs: Dict[str, int] = {}

    def list(self, tenant_id: str) -> List[RecordScope]:
        return sorted((s for s in self.scopes.values() if s.tenant_id == tenant_id),
                      key=lambda s: (s.project_id, s.agent_id))

    def add(self, scope: RecordScope) -> bool:
        if any(s.tenant_id == scope.tenant_id and (s.project_id, s.agent_id) == (scope.project_id, scope.agent_id)
               for s in self.scopes.values()):
            return False
        self.scopes[scope.scope_id] = scope
        self.touch(scope.tenant_id)
        return True

    def remove(self, tenant_id: str, scope_id: str) -> Optional[RecordScope]:
        scope = self.scopes.get(scope_id)
        if scope is None or scope.tenant_id != tenant_id:
            return None
        del self.scopes[scope_id]
        self.touch(tenant_id)
        return scope

    def touch(self, tenant_id: str) -> int:
        self.revs[tenant_id] = self.revs.get(tenant_id, 0) + 1
        return self.revs[tenant_id]

    def revision(self, tenant_id: str) -> int:
        return self.revs.get(tenant_id, 0)

    def revisions(self) -> List[Tuple[str, int]]:
        return sorted(self.revs.items())


class MemoryCheckSettingRecord(CheckSettingRecord):
    """``catalog.check_settings`` in a dict; a change moves the action record's (shared) revision."""

    def __init__(self) -> None:
        self.settings: Dict[str, CheckSetting] = {}

    def list(self, tenant_id: str) -> List[CheckSetting]:
        return sorted((s for s in self.settings.values() if s.tenant_id == tenant_id),
                      key=lambda s: (s.check.value, s.project_id, s.agent_id))

    def put(self, setting: CheckSetting) -> CheckSetting:
        for key, held in list(self.settings.items()):
            if (held.tenant_id, held.check, held.project_id, held.agent_id) == \
                    (setting.tenant_id, setting.check, setting.project_id, setting.agent_id):
                del self.settings[key]
        self.settings[setting.setting_id] = setting
        get_action_scope_record().touch(setting.tenant_id)
        return setting

    def remove(self, tenant_id: str, setting_id: str) -> Optional[CheckSetting]:
        setting = self.settings.get(setting_id)
        if setting is None or setting.tenant_id != tenant_id:
            return None
        del self.settings[setting_id]
        get_action_scope_record().touch(tenant_id)
        return setting


class MemoryProviderToolSettingRecord(ProviderToolSettingRecord):
    """``catalog.provider_tool_settings`` in a dict; a change moves the action record's (shared) revision."""

    def __init__(self) -> None:
        self.settings: Dict[str, ProviderToolSetting] = {}

    def list(self, tenant_id: str) -> List[ProviderToolSetting]:
        return sorted((s for s in self.settings.values() if s.tenant_id == tenant_id),
                      key=lambda s: (s.project_id, s.agent_id))

    def put(self, setting: ProviderToolSetting) -> ProviderToolSetting:
        for key, held in list(self.settings.items()):
            if (held.tenant_id, held.project_id, held.agent_id) == \
                    (setting.tenant_id, setting.project_id, setting.agent_id):
                del self.settings[key]
        self.settings[setting.setting_id] = setting
        get_action_scope_record().touch(setting.tenant_id)
        return setting

    def remove(self, tenant_id: str, setting_id: str) -> Optional[ProviderToolSetting]:
        setting = self.settings.get(setting_id)
        if setting is None or setting.tenant_id != tenant_id:
            return None
        del self.settings[setting_id]
        get_action_scope_record().touch(tenant_id)
        return setting


class MemoryApprovalRecord(ApprovalRecord):
    """``catalog.approvals`` in a dict."""

    def __init__(self) -> None:
        self.rows: Dict[str, Approval] = {}
        self.seen_at: Dict[str, datetime] = {}
        self.notified_at: Dict[str, datetime] = {}

    def insert(self, approval: Approval) -> bool:
        if approval.approval_id in self.rows:
            return False
        self.rows[approval.approval_id] = approval
        return True

    def get(self, tenant_id: str, approval_id: str) -> Optional[Approval]:
        row = self.rows.get(approval_id)
        return row if row is not None and row.tenant_id == tenant_id else None

    def list(self, tenant_id: str, *, status: Optional[Status] = None, principal_id: Optional[str] = None,
             conversation_id: Optional[str] = None, limit: int = 200) -> List[Approval]:
        rows = [r for r in self.rows.values() if r.tenant_id == tenant_id and (status is None or r.status == status)
                and (principal_id is None or r.principal_id == principal_id)
                and (conversation_id is None or conversation_id in (r.conversation_id, r.root_conversation_id))]
        return sorted(rows, key=lambda r: (not r.pending, -r.created_at.timestamp()))[:limit]

    def decide(self, tenant_id: str, approval_id: str, *, status: Status, decided_by: str, note: str, edited: bool,
               decision_sealed: Optional[Dict[str, Any]]) -> bool:
        row = self.get(tenant_id, approval_id)
        if row is None or not row.pending:
            return False
        self.rows[approval_id] = dataclasses.replace(
            row, status=status, decided_by=decided_by, decided_at=datetime.now(timezone.utc), decision_note=note,
            edited=edited, decision_sealed=decision_sealed)
        return True

    def person_approve(self, tenant_id: str, approval_id: str, *, person: str) -> bool:
        row = self.get(tenant_id, approval_id)
        if row is None or not row.pending or row.person_decided_at is not None:
            return False
        self.rows[approval_id] = dataclasses.replace(row, person_decided_by=person,
                                                     person_decided_at=datetime.now(timezone.utc))
        return True

    def set_resume_task(self, tenant_id: str, approval_id: str, task_id: str) -> None:
        row = self.get(tenant_id, approval_id)
        if row is not None:
            self.rows[approval_id] = dataclasses.replace(row, resume_task_id=task_id)

    def due(self, now: datetime, *, limit: int = 100) -> List[Approval]:
        return sorted((r for r in self.rows.values() if r.pending and r.expires_at <= now),
                      key=lambda r: r.expires_at)[:limit]

    def awaiting_person(self, created_before: datetime, *, limit: int = 100) -> List[Approval]:
        now = datetime.now(timezone.utc)
        return sorted((r for r in self.rows.values() if r.pending and r.awaits_person
                       and r.approval_id not in self.seen_at and r.approval_id not in self.notified_at
                       and r.created_at <= created_before and r.expires_at > now),
                      key=lambda r: r.created_at)[:limit]

    def mark_seen(self, tenant_id: str, approval_ids: Sequence[str]) -> None:
        for approval_id in approval_ids:
            row = self.rows.get(approval_id)
            if row is not None and row.tenant_id == tenant_id:
                self.seen_at.setdefault(approval_id, datetime.now(timezone.utc))

    def mark_notified(self, tenant_id: str, approval_id: str) -> None:
        row = self.rows.get(approval_id)
        if row is not None and row.tenant_id == tenant_id:
            self.notified_at.setdefault(approval_id, datetime.now(timezone.utc))

    def count_pending(self, tenant_id: str) -> int:
        now = datetime.now(timezone.utc)
        return sum(r.tenant_id == tenant_id and r.pending and r.expires_at > now for r in self.rows.values())

    def metrics(self, tenant_id: str, *, since: datetime) -> Metrics:
        rows = [r for r in self.rows.values() if r.tenant_id == tenant_id and r.created_at >= since]
        took = sorted((r.decided_at - r.created_at).total_seconds() for r in rows
                      if r.decided_at and r.status in (Status.APPROVED, Status.REJECTED))
        median = took[len(took) // 2] if took else None
        return Metrics(approved=sum(r.status == Status.APPROVED for r in rows),
                       rejected=sum(r.status == Status.REJECTED for r in rows),
                       expired=sum(r.status == Status.EXPIRED for r in rows),
                       pending=sum(r.status == Status.PENDING for r in rows), median_seconds=median,
                       p90_seconds=took[min(len(took) - 1, int(len(took) * 0.9))] if took else None)


__all__ = ["MemoryActionScopeRecord", "MemoryApprovalRecord", "MemoryCheckSettingRecord", "MemoryProviderToolSettingRecord", "MemoryBudgetRecord", "MemoryGrantRecord", "MemoryToolRuleRecord", "MemorySeatHostRecord", "MemorySeatSnapshotRecord", "MemoryBundleRecord", "MemoryScheduleRecord", "MemoryServiceAccountRecord", "MemoryTenantCatalogRecord"]


class MemoryInvitationRecord(InvitationRecord):
    """``catalog.people_invitations`` in memory: the roles each invited person is to be given."""

    def __init__(self) -> None:
        self.rows: Dict[Tuple[str, str], InvitedRoles] = {}

    def put(self, invited: InvitedRoles) -> None:
        self.rows[(invited.tenant_id, invited.email.lower())] = dataclasses.replace(invited, email=invited.email.lower())

    def get(self, tenant_id: str, email: str) -> Optional[InvitedRoles]:
        return self.rows.get((tenant_id, email.lower()))

    def pending(self, tenant_id: str) -> List[InvitedRoles]:
        return sorted((r for (tid, _), r in self.rows.items() if tid == tenant_id), key=lambda r: r.email)

    def remove(self, tenant_id: str, email: str) -> bool:
        return self.rows.pop((tenant_id, email.lower()), None) is not None
