"""
Motet - Project delete: removing a disabled project and everything it holds

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    ``delete_project`` runs on the platform worker (``core.delete_project``)
    and deletes a disabled project's data, then its catalog row. Each step
    is idempotent and reports its own failure; the catalog row goes only
    when every step succeeded, so a delete that stopped part way leaves the
    project (disabled) in the catalog and is finished by running it again.

    1. Refuses the ``default`` project, a project that does not exist, and
       one that is not disabled.
    2. Wakes the tenant's Valkey if it sleeps, and drains its streams into
       the record (``ingest_once``) so nothing written before the delete
       arrives after it.
    3. The catalog rows that act in the project, in one transaction: its
       service accounts and schedules (with their platform keys), tool
       rules, approvals, action record scopes, check and provider-tool
       settings, access grants, and its entry in the memory policy; the
       tool-policy, oversight and memory-policy revisions move, so the
       projections drop them.
    4. Its conversations: marked deleted (so no workspace is made for them
       again), their workspaces and MCP server seats discarded, their
       registry, ownership, lineage, transcript and conversation-scoped
       bundle state keys deleted; the use records naming them go. Its
       people's own workspaces in the project are deleted; the idle pass
       discards their seats.
    5. Its memory vectors (by the index's project tag, each with its
       change-log tombstone) and its entries in the summary due set. Its
       memory rows (facts, transcript records, summaries) and term index go
       with its keys in step 7, never opened, so a row that does not decrypt
       cannot stop the delete.
    6. Its files: every artifact the project's listings name, with its S3
       object, sidecar, metadata, listings and chunks; then the project's
       listing keys.
    7. Its keys: memory rows and indexes (``mem:{P}:``), term index
       (``tidx:{P}:``), checkpoints (turn and workflow), project and person
       bundle state, file listings; event-handler queues and per-person MCP
       tool views.
    8. Its vault rows: MCP sign-in tokens and Lockbox entries kept for the
       project, with every process's copy; its Lockbox use and share
       records.
    9. Its activity record entries and machine check outcomes, and its
       change-log rows (``records.kv``) by key, after a second drain.
    10. The catalog row (``TenantRegistry.delete_project``).

    The audit record and spend history keep the project's rows until their
    retention drops them.

Dependencies:
    - motet.core.records.catalog: the catalog pool and ``bump_revision``
    - motet.core.memory: the project's ``RedisStore`` and the vector store
    - motet.core.artifacts: the artifact store
    - motet.core.security.vault_record: the vault rows
    - motet.core.tenancy.tenant_purge: the platform keys of service accounts and schedules, vault caches

Usage:
    from motet.core.tenancy.project_purge import delete_project
    report = delete_project("acme", "research")

Notes:
    - Every Valkey key is found by a SCAN of the tenant's keyspace and then
      matched exactly (``_ProjectKeys``), so a project id that is also a
      key word (``owner``) never reaches another project's keys.
    - Project ids are catalog slugs; they hold no glob or regex character.
    - The conversations and owners a run finds are kept in the platform
      Valkey (``deleting_key``) until the delete succeeds, so a run after
      the registry went still deletes their keys and change-log rows.
    - The caller gives the vector store. The platform worker, which has no
      embedding service, gives ``valkey_vector_store.delete_only_store()``.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id, product_key, tenant_key
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

DEFAULT_PROJECT_ID = "default"

#: Catalog tables whose rows act in one project: (table, project column).
PROJECT_TABLES: Tuple[Tuple[str, str], ...] = (
    ("catalog.tool_rules", "project_id"),
    ("catalog.approvals", "project_id"),
    ("catalog.action_record_scopes", "project_id"),
    ("catalog.check_settings", "project_id"),
    ("catalog.provider_tool_settings", "project_id"),
    ("catalog.access_grants", "project_id"),
    ("catalog.service_accounts", "project_id"),
    ("catalog.schedules", "project_id"),
)


class ProjectDeleteRefused(Exception):
    """The project cannot be deleted as it stands."""


# --- which keys are the project's ---------------------------------------------


class _ProjectKeys:
    """Logical key shapes (without the tenant prefix) holding one project's data, as exact patterns."""

    def __init__(self, tenant_id: str, project_id: str) -> None:
        t, p = re.escape(tenant_id), re.escape(project_id)
        self.project = re.compile(
            rf"^(mem:{p}:|tidx:{p}:"
            rf"|turn_checkpoint:{t}:{p}:|turn_checkpoint:index:{t}:{p}:|turn_checkpoint:by_conversation:{t}:{p}:"
            rf"|workflow_checkpoint:{t}:{p}:|workflow_checkpoint:index:{t}:{p}:|workflow_control:{t}:{p}:"
            rf"|workflow_checkpoint:paused:{p}$"
            rf"|bundle_state:[^:]+:[pu]:{p}:"
            rf"|idx:art:tenant:{t}:project:{p}:)"
        )

    def of_project(self, logical: str) -> bool:
        return bool(self.project.match(logical))

    @staticmethod
    def of_conversations(conversation_ids: Iterable[str]) -> Callable[[str], bool]:
        ids = sorted({re.escape(c) for c in conversation_ids if c})
        if not ids:
            return lambda _logical: False
        alt = "|".join(ids)
        shape = re.compile(rf"^(conversation:(?:{alt}):|conv:children:(?:{alt})$|conv:parentage:(?:{alt})$"
                           rf"|bundle_state:[^:]+:c:(?:{alt}):)")
        return lambda logical: bool(shape.match(logical))


# Where each shape's keys start, for the SCAN's MATCH (the regex decides).
_PROJECT_SCANS = ("mem:{P}:*", "tidx:{P}:*", "turn_checkpoint:*", "workflow_checkpoint:*", "workflow_control:*",
                  "bundle_state:*", "idx:art:tenant:{T}:project:{P}:*")
_CONVERSATION_SCANS = ("conversation:*", "conv:children:*", "conv:parentage:*", "bundle_state:*")


def _scan_logical(redis: Any, tenant_id: str, patterns: Iterable[str], project_id: str = "") -> List[str]:
    """Every logical key of the tenant matching one of ``patterns`` (``{T}``/``{P}`` filled in), once."""
    prefix = f"{tenant_id}:"
    found: Dict[str, None] = {}
    for pattern in patterns:
        match = tenant_key(tenant_id, pattern.replace("{T}", tenant_id).replace("{P}", project_id))
        for key in redis.scan_iter(match=match, count=1000):
            name = redis_text(key)
            if name.startswith(prefix):
                found[name[len(prefix):]] = None
    return list(found)


def _delete_logical(redis: Any, tenant_id: str, logical_keys: Sequence[str], *, batch: int = 500) -> int:
    """Delete the tenant's keys; their change-log rows are purged by key afterwards (``_purge_change_log``)."""
    deleted = 0
    keys = [tenant_key(tenant_id, k) for k in logical_keys]
    for start in range(0, len(keys), batch):
        deleted += int(redis.delete(*keys[start:start + batch]) or 0)
    return deleted


# --- the steps -----------------------------------------------------------------


def _catalog(tenant_id: str, project_id: str, pool: Any = None) -> Dict[str, Any]:
    """Delete the project's catalog rows in one transaction and move the projections' revisions."""
    from motet.core.memory.policy import FAMILY as MEMORY_FAMILY
    from motet.core.oversight.action_record import FAMILY as OVERSIGHT_FAMILY
    from motet.core.oversight.tool_policy import FAMILY as TOOL_FAMILY
    from motet.core.records.catalog import bump_revision, catalog_pool

    def _fn(cur: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {"rows": {}}
        with cur.connection.transaction():
            cur.execute("SELECT ref FROM catalog.service_accounts WHERE tenant_id = %s AND project_id = %s",
                        (tenant_id, project_id))
            out["service_account_refs"] = [str(r) for (r,) in cur.fetchall()]
            cur.execute("SELECT schedule_id FROM catalog.schedules WHERE tenant_id = %s AND project_id = %s",
                        (tenant_id, project_id))
            out["schedule_ids"] = [str(s) for (s,) in cur.fetchall()]
            for table, column in PROJECT_TABLES:
                cur.execute(f"DELETE FROM {table} WHERE tenant_id = %s AND {column} = %s", (tenant_id, project_id))
                out["rows"][table] = max(cur.rowcount, 0)
            cur.execute("UPDATE catalog.memory_policies SET policy = policy #- %s "
                        "WHERE tenant_id = %s AND policy -> 'projects' ? %s",
                        (["projects", project_id], tenant_id, project_id))
            out["rows"]["catalog.memory_policies"] = max(cur.rowcount, 0)
            for family in (TOOL_FAMILY, OVERSIGHT_FAMILY, MEMORY_FAMILY):
                bump_revision(cur, family, tenant_id)
        return out

    return (pool or catalog_pool()).run("project_purge", _fn)


def deleting_key(tenant_id: str, project_id: str) -> str:
    """``motet:project:deleting:{T}:{P}``: the conversations and owners a delete in progress found, kept until it
    succeeds, so a run after the registry went still finds their keys and change-log rows."""
    return product_key(f"project:deleting:{tenant_id}:{project_id}")


def _conversations(redis: Any, tenant_id: str, project_id: str) -> Dict[str, Any]:
    """The project's conversations: tombstones, workspaces, registry, ownership, their own keys and use records."""
    from motet.core.conversations.registry import list_project_conversations_sync
    from motet.core.distributed.seats.tenant import discard_conversation_workspaces
    from motet.core.distributed.seats.workspace_tombstones import mark_conversations_deleted
    from motet.core.security.lockbox_uses import forget_consumers

    rows, _more = list_project_conversations_sync(project_id, tenant_id, limit=None)
    marker = deleting_key(tenant_id, project_id)
    earlier = json.loads(redis_text(redis.get(marker) or "{}") or "{}")
    ids = sorted({str(r["id"]) for r in rows if r.get("id")} | set(earlier.get("conversation_ids") or []))
    owners = sorted({str(r["owner_id"]) for r in rows if r.get("owner_id")} | set(earlier.get("owners") or []))
    redis.set(marker, json.dumps({"conversation_ids": ids, "owners": owners}))
    report: Dict[str, Any] = {"conversations": len(ids), "errors": []}
    if ids:
        mark_conversations_deleted(tenant_id, ids)
        answer = discard_conversation_workspaces(tenant_id=tenant_id, conversation_ids=ids)
        report["workspaces"] = len(answer.get("discarded") or [])
        report["errors"].extend(f"workspaces: {e}" for e in (answer.get("errors") or []))
        forget_consumers(tenant_id, [f"conversation:{c}" for c in ids], redis=redis)
    own = [f"conv:{project_id}:{o}" for o in owners] + [f"conv:owner:{project_id}:{c}" for c in ids]
    mine = _ProjectKeys.of_conversations(ids)
    own += [k for k in _scan_logical(redis, tenant_id, _CONVERSATION_SCANS) if mine(k)]
    report["keys"] = _delete_logical(redis, tenant_id, own)
    report["conversation_ids"], report["owners"] = ids, owners
    return report


def _own_workspaces(tenant_id: str, project_id: str) -> Dict[str, Any]:
    """Delete the people's own workspace records in the project; the idle pass discards their seats."""
    from motet.core.distributed.seats import own_workspaces

    doomed = [ws.id for ws in own_workspaces.all_workspaces(tenant_id).values() if ws.project_id == project_id]
    for workspace_id in doomed:
        own_workspaces.delete(tenant_id, workspace_id)
    return {"own_workspaces": len(doomed)}


def _memory(redis: Any, tenant_id: str, project_id: str, vector_store: Optional[Any]) -> Dict[str, Any]:
    """The project's memory vectors and its summary due entries; its rows and term index go with its keys
    (``_state``), never opened, so a row that does not decrypt cannot stop the delete."""
    from motet.core.memory.summaries import DueSummary, due_key

    if vector_store is None:
        raise RuntimeError("no vector store on this worker: the project's memory vectors cannot be deleted")
    report: Dict[str, Any] = {"vectors": int(vector_store.clear_all(tenant_id=tenant_id, project_id=project_id) or 0)}
    due = due_key(tenant_id)
    stale = [m for m, _score in (redis.zrange(due, 0, -1, withscores=True) or [])
             if (row := DueSummary.from_member(m)) is not None and row.project_id == project_id]
    if stale:
        redis.zrem(due, *stale)
    report["summaries_due"] = len(stale)
    return report


def _artifacts(redis: Any, tenant_id: str, project_id: str, store: Any) -> Dict[str, Any]:
    """Every artifact the project's listings name (each with its object, sidecar, listings and chunks)."""
    ids: Dict[str, None] = {}
    for logical in _scan_logical(redis, tenant_id, (f"idx:art:tenant:{tenant_id}:project:{project_id}:*",)):
        full = tenant_key(tenant_id, logical)
        kind = redis_text(redis.type(full))
        members = redis.zrange(full, 0, -1) if kind == "zset" else redis.smembers(full) if kind == "set" else []
        for member in members or []:
            ids[redis_text(member)] = None
    deleted = failed = 0
    for artifact_id in ids:
        if store.delete(artifact_id=artifact_id, tenant_id=tenant_id, project_id=project_id):
            deleted += 1
        elif store.get_metadata(artifact_id, tenant_id, None, project_id) is not None:
            failed += 1  # still there: the next run tries it again
    return {"artifacts": deleted, "failed": failed}


def _state(redis: Any, tenant_id: str, project_id: str) -> Dict[str, Any]:
    """Checkpoints, project and person bundle state, listings and term index; handler queues; MCP person views."""
    keys = _ProjectKeys(tenant_id, project_id)
    doomed = [k for k in _scan_logical(redis, tenant_id, _PROJECT_SCANS, project_id) if keys.of_project(k)]
    report: Dict[str, Any] = {"keys": _delete_logical(redis, tenant_id, doomed)}
    handlers = 0
    for logical in _scan_logical(redis, tenant_id, ("handlers:projects:*",)):
        full = tenant_key(tenant_id, logical)
        if redis.sismember(full, project_id):
            handler_id = logical[len("handlers:projects:"):]
            redis.delete(tenant_key(tenant_id, f"handlers:queue:{handler_id}:{project_id}"))
            redis.srem(full, project_id)
            handlers += 1
    report["handler_queues"] = handlers
    views = 0
    for logical in _scan_logical(redis, tenant_id, ("mcp:tools_person:*",)):
        full = tenant_key(tenant_id, logical)
        fields = [f for f in (redis.hkeys(full) or []) if redis_text(f).startswith(f"{project_id}|")]
        if fields:
            views += int(redis.hdel(full, *fields) or 0)
    report["mcp_person_views"] = views
    return report


def project_credential_ids(credential_ids: Iterable[str], tenant_id: str, project_id: str) -> List[str]:
    """The ids of credentials kept for this project: MCP sign-in tokens and Lockbox entries (``…:{T}:{P}[:…]``)."""
    shape = re.compile(rf"^(oauth:tokens|lockbox:entry|lockbox:org):[^:]+:{re.escape(tenant_id)}:"
                       rf"{re.escape(project_id)}(:|$)")
    return [c for c in credential_ids if shape.match(c)]


def _vault(redis: Any, tenant_id: str, project_id: str) -> Dict[str, Any]:
    """The project's vault rows with every process's copy; its Lockbox use and share records."""
    from motet.core.security import lockbox_shares, lockbox_uses
    from motet.core.security.vault_record import get_vault_record
    from motet.core.tenancy.tenant_purge import forget_vault_copies

    record = get_vault_record()
    ids = project_credential_ids((cid for _home, cid in record.list_ids([tenant_id])), tenant_id, project_id)
    deleted = sum(1 for cid in ids if record.delete(tenant_id, cid))
    report: Dict[str, Any] = {"vault_rows": deleted, "errors": []}
    if ids and forget_vault_copies(tenant_id, ids):
        report["errors"].append("vault: some Valkey copies of its rows could not be dropped")
    records = 0
    for logical in (lockbox_uses.LOGICAL_KEY, lockbox_shares.LOGICAL_KEY):
        key = tenant_key(tenant_id, logical)
        fields = [f for f in (redis.hkeys(key) or [])
                  if _field_project(redis_text(f), lockbox_uses.FIELD_SEP) == project_id]
        if fields:
            records += int(redis.hdel(key, *fields) or 0)
    report["lockbox_records"] = records
    return report


def _field_project(field: str, sep: str) -> str:
    """The project of a Lockbox use or share record's field (``entry␟project␟…``)."""
    parts = field.split(sep)
    return parts[1] if len(parts) > 1 else ""


def project_change_log_keys(keys: Iterable[str], tenant_id: str, project_id: str,
                            conversation_ids: Sequence[str], owners: Sequence[str]) -> List[str]:
    """The change-log keys among ``keys`` that are the project's or its conversations' (registry rows by owner)."""
    shapes = _ProjectKeys(tenant_id, project_id)
    mine = _ProjectKeys.of_conversations(conversation_ids)
    exact = {f"conv:{project_id}:{o}" for o in owners} | {f"conv:owner:{project_id}:{c}" for c in conversation_ids}
    return [k for k in keys if k in exact or shapes.of_project(k) or mine(k)]


def _records(tenant_id: str, project_id: str, conversation_ids: Sequence[str],
             owners: Sequence[str]) -> Dict[str, int]:
    """Its activity entries and check outcomes, and its change-log rows by key (after a final drain)."""
    import psycopg

    from motet.core.audit.ingest import audit_database_url

    url = audit_database_url()
    if not url:
        raise RuntimeError("no audit database URL on this process: the project's records cannot be purged")
    out = {"activity": 0, "check_outcomes": 0, "change_log": 0}
    with psycopg.connect(url, autocommit=True) as conn:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("DELETE FROM audit.activity_entries WHERE tenant_id = %s AND project_id = %s",
                        (tenant_id, project_id))
            out["activity"] = max(cur.rowcount or 0, 0)
            cur.execute("DELETE FROM audit.check_outcomes WHERE tenant_id = %s AND project_id = %s",
                        (tenant_id, project_id))
            out["check_outcomes"] = max(cur.rowcount or 0, 0)
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT key FROM records.kv WHERE tenant_id = %s", (tenant_id,))
            doomed = project_change_log_keys((str(k) for (k,) in cur.fetchall()), tenant_id, project_id,
                                             conversation_ids, owners)
        for start in range(0, len(doomed), 500):
            with conn.transaction(), conn.cursor() as cur:
                cur.execute("DELETE FROM records.kv WHERE tenant_id = %s AND key = ANY(%s)",
                            (tenant_id, doomed[start:start + 500]))
                out["change_log"] += max(cur.rowcount or 0, 0)
    return out


# --- the delete ------------------------------------------------------------------


def _step(report: Dict[str, Any], name: str, run: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """Run one step; its result goes in the report and its failure in ``errors`` (logged), never raised."""
    try:
        result = run()
    except Exception as exc:
        logger.error("project_purge_step_failed", step=name, tenant_id=report["tenant_id"],
                     project_id=report["project_id"], error=str(exc), error_type=type(exc).__name__, exc_info=True)
        report["errors"].append(f"{name}: {exc}")
        return {}
    report["errors"].extend(f"{name}: {e}" for e in result.pop("errors", []))
    report[name] = result
    return result


def delete_project(tenant_id: str, project_id: str, *, redis: Any = None, artifact_store: Any = None,
                   vector_store: Any = None, requested_by: str = "") -> Dict[str, Any]:
    """Delete a disabled project's data, then its catalog row (see the module docstring); a report of what went.

    ``deleted`` is true only when every step succeeded and the row is gone;
    otherwise ``errors`` names the steps to finish, and running it again
    finishes them.
    """
    from motet.core.tenancy.tenant_purge import _final_ingest, forget_platform_keys_of
    from motet.core.tenancy.tenant_registry import ProjectNotFoundError, TenantRegistry

    tid = normalize_tenant_id(tenant_id)
    pid = (project_id or "").strip()
    if not tid or not pid:
        raise ProjectDeleteRefused("a project delete names its organization and project")
    if pid == DEFAULT_PROJECT_ID:
        raise ProjectDeleteRefused("the default project cannot be deleted")
    registry = TenantRegistry()
    try:
        project = registry.get_project(tid, pid)
    except ProjectNotFoundError as exc:
        raise ProjectDeleteRefused(f"project {tid}/{pid} does not exist") from exc
    if (project.status or "active") != "disabled":
        raise ProjectDeleteRefused(f"project {tid}/{pid} is {project.status or 'active'}; disable it first")
    if redis is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis = get_sync_redis_client("project_purge")
    if artifact_store is None:
        from motet.core.artifacts import get_artifact_store

        artifact_store = get_artifact_store()
    from motet.core.distributed.tenant_valkey_sleep import wake_cause, wake_if_asleep

    report: Dict[str, Any] = {"tenant_id": tid, "project_id": pid, "deleted": False, "errors": [],
                              "requested_by": requested_by}
    logger.warning("project_delete_started", tenant_id=tid, project_id=pid, requested_by=requested_by)
    with wake_cause("project_purge"):
        wake_if_asleep(tid)
    _step(report, "ingest", lambda: _final_ingest(tid))
    catalog = _step(report, "catalog", lambda: _catalog(tid, pid))
    if catalog:
        _step(report, "platform_keys", lambda: forget_platform_keys_of(
            redis, service_account_refs=catalog["service_account_refs"], schedule_ids=catalog["schedule_ids"]))
    conversations = _step(report, "conversations", lambda: _conversations(redis, tid, pid))
    _step(report, "own_workspaces", lambda: _own_workspaces(tid, pid))
    _step(report, "memory", lambda: _memory(redis, tid, pid, vector_store))
    _step(report, "files", lambda: _artifacts(redis, tid, pid, artifact_store))
    if report.get("files", {}).get("failed"):
        report["errors"].append(f"files: {report['files']['failed']} could not be deleted")
    _step(report, "state", lambda: _state(redis, tid, pid))
    _step(report, "vault", lambda: _vault(redis, tid, pid))
    _step(report, "ingest_after", lambda: _final_ingest(tid))
    _step(report, "records", lambda: _records(tid, pid, conversations.get("conversation_ids") or [],
                                              conversations.get("owners") or []))
    for name in ("conversation_ids", "owners"):
        report.get("conversations", {}).pop(name, None)
    if report["errors"]:
        logger.error("project_delete_incomplete", tenant_id=tid, project_id=pid, errors=report["errors"])
        return report
    registry.delete_project(tid, pid)
    redis.delete(deleting_key(tid, pid))
    report["deleted"] = True
    logger.warning("project_deleted", tenant_id=tid, project_id=pid, requested_by=requested_by)
    return report


__all__ = ["DEFAULT_PROJECT_ID", "deleting_key", "PROJECT_TABLES", "ProjectDeleteRefused", "delete_project", "project_change_log_keys",
           "project_credential_ids"]
