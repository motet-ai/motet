"""
Motet - User Workflow Catalog (Redis durability)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-12

Description:
    Durable store for builder/API-authored ``user.*`` workflow definitions,
    and who may see one. The store complements the in-process
    ``WorkflowRegistry`` so registrations survive worker restarts and can be
    hydrated on every worker; it holds the full serialized workflow dict
    under tenant-prefixed keys, and is the source of truth.

    An authored workflow is personal until shared: in its tenant, its author
    lists, finds, runs, exports and deletes it in any project. Shared with
    the project it was registered in (``project_share`` in its metadata), it
    is also listed, found and run by everyone working in that project
    (``user_workflow_visible``). Listing, discovery and invoke check the
    caller (``WorkflowCaller``: tenant, project, principal) and fail closed;
    the registry and discovery scope carry the same grants
    (``scope_for_user_workflow``). A fleet process (the platform worker, the
    API) may hydrate every tenant into one process registry.

Dependencies:
    - motet.core.distributed.redis_manager: sync Redis client + structured set/get
    - motet.core.distributed.tenant_keys: tenant_key
    - motet.core.workflow: Workflow.from_dict / to_dict
    - motet.core.registry: RegistryScope / ScopeGrant for discovery visibility

Usage:
    from motet.core.workflow.user_catalog import (
        caller_of,
        list_visible_workflows,
        assert_user_workflow_invokable,
        persist_user_workflow,
    )

    caller = caller_of(motet)                         # tenant, project, principal
    workflows = list_visible_workflows(caller)
    workflow = assert_user_workflow_invokable("user.k3x9q2a1.brief", caller)
    persist_user_workflow(workflow)

Notes:
    - Keys: ``{tenant_id}:user_wf:{workflow_id}`` (JSON definition),
      ``{tenant_id}:user_wf:index`` (SET of ids),
      ``{tenant_id}:user_wf:rev`` (INCR). Live keys only.
    - Fan-out to live workers is handled by ``core.sync_user_workflow``,
      under the owning tenant and never to another tenant's workers. Outside
      a command every worker is asked at once (``fan_out_user_workflow_sync``),
      and the caller runs it off any event loop: a worker answering may need
      the API (its vault resolve) first.
    - Startup hydrate leaves out a tenant whose Valkey sleeps (``ASLEEP``)
      and loads the rest. Its workflows stay reachable: invoke, list and
      describe read the tenant's catalog under its own work, which wakes it;
      a save or delete after it wakes fans out to live workers.
    - ``find_user_workflow`` finds a tenant's workflow whoever may see it;
      register, unregister, export and share decide on it themselves
      (``motet.core.workflow.builder``).
    - Search docs: ``workflow:{tenant_id}:{workflow_id}``, scoped to the
      author and, when shared, the project. Callable names stay
      ``workflow_{workflow_id}``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, tenant_key, normalize_tenant_id

logger = structlog.get_logger(__name__)

USER_WF_FAMILY = "user_wf:"
USER_WF_INDEX_LOGICAL = "user_wf:index"
USER_WF_REV_LOGICAL = "user_wf:rev"
CATALOG_SERVICE = "user_workflow_catalog"
_UNSCOPED = "__unscoped__"
#: Metadata a register stamps: the author, and the project a share shares it with.
AUTHOR_KEY = "authored_by_principal_id"
PROJECT_KEY = "project_id"
#: The share record a share writes and an unshare removes (``{"by", "at", "name"?}``).
SHARE_KEY = "project_share"


def user_workflow_definition_key(tenant_id: str, workflow_id: str) -> str:
    """Return ``{tenant_id}:user_wf:{workflow_id}``."""
    return tenant_key(tenant_id, f"{USER_WF_FAMILY}{workflow_id}")


def user_workflow_ids_key(tenant_id: str) -> str:
    """Return ``{tenant_id}:user_wf:index``."""
    return tenant_key(tenant_id, USER_WF_INDEX_LOGICAL)


def user_workflow_rev_key(tenant_id: str) -> str:
    """Return ``{tenant_id}:user_wf:rev``."""
    return tenant_key(tenant_id, USER_WF_REV_LOGICAL)


def _readable(key: str, tenant_id: str) -> str:
    """The key to read: a tenant seat reads its own copy of the platform's workflows, never the platform's keys."""
    if tenant_id != PLATFORM_TENANT_ID:
        return key
    from motet.core.tenancy.platform_copies import read_key

    return read_key(key)


def _copy_platform_catalog(tenant_id: str, *keys: str) -> None:
    """After a write to the platform's workflows, every tenant's copy follows."""
    if tenant_id == PLATFORM_TENANT_ID:
        from motet.core.tenancy.platform_copies import copy_platform_keys

        copy_platform_keys(keys)


def user_workflow_discovery_doc_id(tenant_id: str, workflow_id: str) -> str:
    """Return the tenant-qualified function-discovery id for a ``user.*`` workflow."""
    tid = normalize_tenant_id(tenant_id)
    wid = (workflow_id or "").strip()
    if not tid or not wid:
        raise ValueError("tenant_id and workflow_id are required for user workflow discovery")
    return f"workflow:{tid}:{wid}"


def iter_catalog_user_workflows(
    client: Any = None,
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """``(tenant_id, workflow_id, payload)`` for every catalog row of every tenant this process reads.

    A tenant whose Valkey sleeps answers ``ASLEEP``: its rows are left out
    (logged at info) and the rest are read; nothing here wakes it. Any
    other failed read raises: a partial list would publish a partial catalog.
    """
    from motet.core.distributed.tenant_valkey_sleep import skipped_asleep

    rows: List[Tuple[str, str, Dict[str, Any]]] = []
    for tenant_id in _known_catalog_tenant_ids(client):
        try:
            workflow_ids = list_user_workflow_ids(tenant_id)
        except Exception as exc:
            if skipped_asleep(exc, what="user_workflow_catalog", tenant_id=tenant_id):
                continue
            raise
        for workflow_id in workflow_ids:
            raw = fetch_user_workflow_dict(workflow_id, tenant_id=tenant_id)
            if isinstance(raw, dict):
                rows.append((tenant_id, workflow_id, raw))
    return rows


def sync_user_workflow_discovery(op: str, workflow_id: str, tenant_id: str) -> None:
    """Persist and publish a user-workflow source intent for the owning tenant."""
    tid = normalize_tenant_id(tenant_id)
    wid = (workflow_id or "").strip()
    if not tid or not wid:
        return
    try:
        from motet.core.tools.catalog_publisher import persist_and_publish_source

        op_norm = (op or "").strip().lower()
        tombstone = op_norm == "unregister"
        descriptors: List[Dict[str, Any]] = []
        if not tombstone:
            payload = fetch_user_workflow_dict(wid, tenant_id=tid) or {}
            descriptors.append(
                {
                    "kind": "workflow",
                    "name": wid,
                    "title": payload.get("name") or wid,
                    "description": payload.get("description") or "",
                    "keywords": list(payload.get("keywords") or []),
                    "use_for": payload.get("use_for") or "tool",
                    "metadata": {"tenant_id": tid, **dict(payload.get("metadata") or {})},
                    "tenant_id": tid,
                    "scope_keys": scope_for_user_workflow(payload).scope_keys(),
                }
            )
        persist_and_publish_source(
            tenant_id=tid,
            source_id=f"user_workflow:{wid}",
            descriptors=descriptors,
            tombstone=tombstone,
        )
    except Exception as exc:
        logger.warning(
            "user_workflow_discovery_sync_failed",
            op=op,
            workflow_id=wid,
            tenant_id=tid,
            error=str(exc),
            error_type=type(exc).__name__,
        )


def _metadata(workflow: Any) -> Dict[str, Any]:
    meta = workflow.get("metadata") if isinstance(workflow, dict) else getattr(workflow, "metadata", None)
    return meta if isinstance(meta, dict) else {}


def _workflow_tenant(workflow: Any) -> str:
    return normalize_tenant_id(_metadata(workflow).get("tenant_id"))


def _workflow_id(workflow: Any) -> str:
    raw = workflow.get("workflow_id") if isinstance(workflow, dict) else getattr(workflow, "workflow_id", "")
    return str(raw or "")


def is_user_workflow_id(workflow_id: str) -> bool:
    """True for builder/API ``user.*`` catalog ids."""
    return str(workflow_id or "").startswith("user.")


@dataclass(frozen=True)
class WorkflowCaller:
    """Who asks for an authored workflow: what its visibility is read for. Empty fields see no ``user.*``."""

    tenant_id: str = ""
    project_id: str = ""
    principal_id: str = ""


def caller_of(motet: Any = None) -> WorkflowCaller:
    """The caller from *motet*, else the running command's MotetContext; empty outside a command."""
    if motet is None:
        from motet.core.commands.context import get_motet_context_optional

        motet = get_motet_context_optional()
    if motet is None:
        return WorkflowCaller()
    return WorkflowCaller(
        tenant_id=normalize_tenant_id(getattr(motet, "tenant_id", "") or ""),
        project_id=str(getattr(motet, "project_id", "") or ""),
        principal_id=str(getattr(motet, "principal_id", "") or ""),
    )


def author_of(workflow: Any) -> str:
    """The principal who registered the workflow (stamped at register), or ""."""
    return str(_metadata(workflow).get(AUTHOR_KEY) or "").strip()


def project_of(workflow: Any) -> str:
    """The project the workflow was registered in: the one a share shares it with."""
    return str(_metadata(workflow).get(PROJECT_KEY) or "").strip()


def share_of(workflow: Any) -> Optional[Dict[str, Any]]:
    """The workflow's share record (``{"by", "at"}``, and ``name`` when the sharer's name was known), or None
    when it is personal."""
    raw = _metadata(workflow).get(SHARE_KEY)
    return raw if isinstance(raw, dict) and raw.get("by") else None


def user_workflow_visible(workflow: Any, caller: WorkflowCaller) -> bool:
    """
    Core and bundle workflows are visible to everyone. A ``user.*`` workflow
    is visible in its tenant to its author, in any project, and, once shared,
    to everyone working in its project. Anything missing is fail-closed.
    """
    if not is_user_workflow_id(_workflow_id(workflow)):
        return True
    tenant = _workflow_tenant(workflow)
    if not tenant or tenant != normalize_tenant_id(caller.tenant_id):
        return False
    author = author_of(workflow)
    if author and author == caller.principal_id:
        return True
    project = project_of(workflow)
    return share_of(workflow) is not None and bool(project) and project == caller.project_id


def shared_by_note(workflow: Any, caller: WorkflowCaller) -> str:
    """" Shared by <name>." for a shared workflow someone else wrote, else ""."""
    share = share_of(workflow)
    if share is None or author_of(workflow) == caller.principal_id:
        return ""
    return f" Shared by {share.get('name') or 'a member of this project'}."


def scope_for_user_workflow(workflow: Any) -> Any:
    """Registry and discovery scope: the author in its tenant, and its project once shared."""
    from motet.core.registry import RegistryScope, ScopeGrant

    tid = _workflow_tenant(workflow) or _UNSCOPED
    grants = [ScopeGrant(tenant_id=tid, principal_id=author_of(workflow) or _UNSCOPED)]
    project = project_of(workflow)
    if share_of(workflow) is not None and project:
        grants.append(ScopeGrant(tenant_id=tid, project_id=project))
    return RegistryScope(namespace="user", grants=grants)


def persist_user_workflow(workflow: Any, *, tenant_id: Optional[str] = None) -> str:
    """Write a workflow definition to the tenant catalog and add it to the id set."""
    from motet.core.distributed.redis_manager import (
        get_sync_redis_client,
        store_structured_data_sync,
    )

    workflow_id = str(workflow.workflow_id)
    tid = normalize_tenant_id(tenant_id or _workflow_tenant(workflow))
    if not tid:
        raise ValueError("tenant_id is required to persist a user workflow")
    payload = workflow.to_dict() if hasattr(workflow, "to_dict") else dict(workflow)
    meta = dict(payload.get("metadata") or {})
    if not normalize_tenant_id(meta.get("tenant_id")):
        meta["tenant_id"] = tid
        payload["metadata"] = meta
    key = user_workflow_definition_key(tid, workflow_id)
    store_structured_data_sync(
        CATALOG_SERVICE,
        key,
        payload,
        format_type="json_string",
    )
    client = get_sync_redis_client(CATALOG_SERVICE)
    client.sadd(user_workflow_ids_key(tid), workflow_id)
    client.incr(user_workflow_rev_key(tid))
    _copy_platform_catalog(tid, key, user_workflow_ids_key(tid), user_workflow_rev_key(tid))
    logger.info(
        "user_workflow_persisted",
        workflow_id=workflow_id,
        tenant_id=tid,
        key=key,
    )
    sync_user_workflow_discovery("register", workflow_id, tid)
    return key


def delete_user_workflow(workflow_id: str, *, tenant_id: Optional[str] = None) -> bool:
    """Remove a workflow definition from the tenant catalog."""
    from motet.core.distributed.redis_manager import get_sync_redis_client

    wid = (workflow_id or "").strip()
    if not wid:
        return False
    client = get_sync_redis_client(CATALOG_SERVICE)
    tid = normalize_tenant_id(tenant_id)
    deleted = False
    if not tid:
        logger.info("user_workflow_deleted", workflow_id=wid, deleted=False)
        return False
    deleted = bool(client.delete(user_workflow_definition_key(tid, wid)))
    client.srem(user_workflow_ids_key(tid), wid)
    client.incr(user_workflow_rev_key(tid))
    _copy_platform_catalog(tid, user_workflow_definition_key(tid, wid), user_workflow_ids_key(tid),
                           user_workflow_rev_key(tid))
    logger.info(
        "user_workflow_deleted",
        workflow_id=wid,
        tenant_id=tid or None,
        deleted=deleted,
    )
    if deleted:
        sync_user_workflow_discovery("unregister", wid, tid)
    return deleted


def fetch_user_workflow_dict(
    workflow_id: str,
    *,
    tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Load one workflow definition dict from Redis, or None.

    *tenant_id* is required. Missing tenant returns None (fail-closed).
    """
    from motet.core.distributed.redis_manager import retrieve_structured_data_sync

    wid = (workflow_id or "").strip()
    if not wid:
        return None
    tid = normalize_tenant_id(tenant_id)
    if not tid:
        return None
    key = _readable(user_workflow_definition_key(tid, wid), tid)
    try:
        data = retrieve_structured_data_sync(
            CATALOG_SERVICE,
            key,
            format_type="json_string",
        )
    except Exception as exc:
        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

        if is_asleep_error(exc):  # the tenant's Valkey sleeps; reading it wakes nothing
            logger.info("user_workflow_fetch_asleep", workflow_id=wid, tenant_id=tid)
            return None
        logger.warning(
            "user_workflow_fetch_failed",
            workflow_id=wid,
            key=key,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return None
    return data if isinstance(data, dict) else None


def list_user_workflow_ids(tenant_id: Optional[str] = None) -> List[str]:
    """Return durable user workflow ids for one tenant.

    *tenant_id* is required. Missing tenant returns an empty list.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import smembers_ids

    client = get_sync_redis_client(CATALOG_SERVICE)
    tid = normalize_tenant_id(tenant_id)
    if not tid:
        return []
    return sorted(smembers_ids(client, _readable(user_workflow_ids_key(tid), tid)))


def list_user_workflows_for_tenant(tenant_id: str) -> List[Any]:
    """Load ``user.*`` Workflow objects for *tenant_id* from Redis."""
    from motet.core.workflow import Workflow

    tid = normalize_tenant_id(tenant_id)
    if not tid:
        return []
    loaded: List[Any] = []
    for workflow_id in list_user_workflow_ids(tid):
        raw = fetch_user_workflow_dict(workflow_id, tenant_id=tid)
        if not raw:
            continue
        try:
            loaded.append(Workflow.from_dict(raw))
        except Exception as exc:
            logger.warning(
                "user_workflow_tenant_list_failed",
                workflow_id=workflow_id,
                tenant_id=tid,
                error=str(exc),
                error_type=type(exc).__name__,
            )
    return loaded


def resolve_user_workflow_for_tenant(workflow_id: str, tenant_id: str) -> Optional[Any]:
    """Return the catalog definition for *tenant_id*, or None."""
    raw = fetch_user_workflow_dict(workflow_id, tenant_id=tenant_id)
    if not raw:
        return None
    from motet.core.workflow import Workflow

    return Workflow.from_dict(raw)


def list_visible_workflows(caller: WorkflowCaller) -> List[Any]:
    """
    Workflows the caller may list, find and run: in-process core and bundle
    workflows plus the ``user.*`` rows of the caller's tenant visible to them
    (``user_workflow_visible``). The catalog wins when an id is in both.
    """
    from motet.core.workflow import WorkflowRegistry

    by_id: Dict[str, Any] = {}
    for workflow in WorkflowRegistry.list_all():
        if user_workflow_visible(workflow, caller):
            by_id[str(workflow.workflow_id)] = workflow
    tid = normalize_tenant_id(caller.tenant_id)
    if tid:
        for extra in list_user_workflows_for_tenant(tid):
            if user_workflow_visible(extra, caller):
                by_id[str(extra.workflow_id)] = extra
    return list(by_id.values())


def find_user_workflow(
    workflow_id: str,
    tenant_id: Optional[str],
    *,
    allow_catalog: bool = True,
) -> Optional[Any]:
    """
    The tenant's ``user.*`` workflow *workflow_id*, whoever may see it: what
    register checks a conflict against and what unregister, export and share
    then decide on. The in-process slot is used when it is the tenant's (with
    no tenant, as a ``persist=False`` register left it on this worker); then,
    if *allow_catalog*, the tenant's catalog row.
    """
    from motet.core.workflow import Workflow, WorkflowRegistry

    wid = (workflow_id or "").strip()
    if not wid:
        return None
    tid = normalize_tenant_id(tenant_id)
    existing = WorkflowRegistry.get(wid)
    if existing is not None and is_user_workflow_id(wid) and tid and _workflow_tenant(existing) != tid:
        existing = None
    if existing is not None:
        return existing
    if not allow_catalog:
        return None
    raw = fetch_user_workflow_dict(wid, tenant_id=tid or None)
    if not raw:
        return None
    try:
        return Workflow.from_dict(raw)
    except Exception as exc:
        logger.warning(
            "user_workflow_resolve_parse_failed",
            workflow_id=wid,
            tenant_id=tid or None,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return None


def assert_user_workflow_invokable(workflow_id: str, caller: WorkflowCaller) -> Any:
    """
    Fail-closed resolve for running a ``user.*`` workflow: the tenant's catalog
    row, else the in-process slot (a ``persist=False`` register on this
    worker), and only when it is visible to *caller*.
    """
    wid = (workflow_id or "").strip()
    if not is_user_workflow_id(wid):
        raise ValueError(f"{wid!r} is not a user workflow id")
    tid = normalize_tenant_id(caller.tenant_id)
    if not tid:
        raise ValueError("user workflow invoke requires tenant_id")
    resolved = resolve_user_workflow_for_tenant(wid, tid)
    if resolved is None:
        from motet.core.workflow import WorkflowRegistry

        resolved = WorkflowRegistry.get(wid)
    if resolved is not None and user_workflow_visible(resolved, caller):
        return resolved
    raise ValueError(f"user workflow {wid!r} is not visible to this caller")


def _known_catalog_tenant_ids(client: Any = None) -> List[str]:
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.tenancy.tenant_registry import catalog_tenant_ids
    from motet.core.workers.worker_assignment import assigned_product_tenant_id, serves_whole_fleet

    if not serves_whole_fleet():
        # A tenant worker (a seat) loads its own tenant's workflows and the
        # platform's (its copy of them), never every tenant's.
        own = assigned_product_tenant_id()
        return sorted({t for t in (own, PLATFORM_TENANT_ID) if t})

    from motet.core.tenancy.tenant_projection import for_each_tenant

    redis = client or get_sync_redis_client(CATALOG_SERVICE)
    # The catalog's tenants and every tenant in the index, the platform's included: each read under its own keys.
    return sorted(set(catalog_tenant_ids(redis)) | set(for_each_tenant(redis, platform=True)))


def _register_hydrated(workflow: Any) -> None:
    from motet.core.workflow import WorkflowRegistry

    WorkflowRegistry.register(workflow, scope=scope_for_user_workflow(workflow))


def load_user_workflows_into_registry() -> int:
    """
    Hydrate ``WorkflowRegistry`` from Redis on worker startup.

    A fleet process loads every tenant; a tenant worker loads its own tenant
    and the platform's. A tenant whose Valkey sleeps is left out and the
    rest load. Visibility is enforced at list / discovery / invoke.
    Returns the number of workflows registered locally.
    """
    from motet.core.workflow import Workflow

    loaded = 0
    for tenant_id, workflow_id, raw in iter_catalog_user_workflows():
        try:
            workflow = Workflow.from_dict(raw)
            _register_hydrated(workflow)
            loaded += 1
        except Exception as exc:
            logger.warning(
                "user_workflow_hydrate_failed",
                workflow_id=workflow_id,
                tenant_id=tenant_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )
    logger.info("user_workflows_hydrated", count=loaded)
    return loaded


def apply_user_workflow_sync(
    op: str,
    workflow_id: str,
    *,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Apply a register/unregister sync on this worker from Redis.

    Used by ``core.sync_user_workflow`` fan-out.
    """
    from motet.core.workflow import Workflow, WorkflowRegistry

    op_norm = (op or "").strip().lower()
    wid = (workflow_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if op_norm == "unregister":
        removed = WorkflowRegistry.unregister(wid)
        if tid:
            sync_user_workflow_discovery("unregister", wid, tid)
        return {"op": "unregister", "workflow_id": wid, "removed": bool(removed)}
    if op_norm != "register":
        raise ValueError(f"unsupported sync op: {op!r}")
    raw = fetch_user_workflow_dict(wid, tenant_id=tenant_id)
    if not raw:
        raise ValueError(f"user workflow {wid!r} not found in Redis catalog")
    if WorkflowRegistry.get(wid) is not None:
        WorkflowRegistry.unregister(wid)
    workflow = Workflow.from_dict(raw)
    _register_hydrated(workflow)
    resolved_tid = _workflow_tenant(workflow) or tid
    if resolved_tid:
        sync_user_workflow_discovery("register", wid, resolved_tid)
    return {
        "op": "register",
        "workflow_id": wid,
        "step_count": len(workflow.steps or {}),
        "tenant_id": resolved_tid,
    }


# Workers asked at once by one fan-out outside a command (a tenant runs a few core seats).
_FANOUT_CONCURRENCY = 16


def fan_out_user_workflow_sync(
    *,
    op: str,
    workflow_id: str,
    exclude_worker_id: Optional[str] = None,
    motet: Any = None,
    tenant_id: str = "",
    principal_id: str = "",
) -> Dict[str, Any]:
    """
    Best-effort fan-out of sync_user_workflow to live AI workers.

    Prefer ``motet.apply`` when a MotetContext is available; otherwise ask
    every worker at once via ``global_invoker``, so the call takes as long as
    the slowest worker, not their sum. Redis remains the source of truth for
    workers that miss the fan-out (they hydrate on next startup).
    """
    import uuid

    try:
        from motet.core.bundles.bundle_converge import _resolve_live_targeted_workers
        from motet.core.distributed.redis_manager import get_sync_redis_client
        from motet.core.commands.builtin.sync_user_workflow import (
            sync_user_workflow,
            SyncUserWorkflowData,
        )
    except Exception as exc:
        logger.warning(
            "user_workflow_fanout_import_failed",
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return {"acked": [], "failed": [], "skipped": True, "error": str(exc)}

    try:
        redis_client = get_sync_redis_client(CATALOG_SERVICE)
        workers = _resolve_live_targeted_workers(redis_client, targeting=None)
    except Exception as exc:
        logger.warning("user_workflow_fanout_list_workers_failed", error=str(exc))
        return {"acked": [], "failed": [], "error": str(exc)}

    if exclude_worker_id:
        workers = [w for w in workers if w != exclude_worker_id]
    own = normalize_tenant_id(tenant_id)
    if own and workers:
        # Another tenant's seat can neither read this tenant's workflows nor decrypt the command.
        from motet.core.distributed.worker_tenancy import product_tenants

        served = product_tenants(workers)
        workers = [w for w in workers if served.get(w) in (None, own)]
    if not workers:
        return {"acked": [], "failed": [], "note": "no live workers"}

    if motet is not None and hasattr(motet, "apply"):
        inputs = [
            {
                "op": op,
                "workflow_id": workflow_id,
                "target_worker_id": worker_id,
                "tenant_id": tenant_id,
            }
            for worker_id in workers
        ]
        try:
            results = motet.apply(sync_user_workflow, inputs=inputs)
            acked: List[str] = []
            failed: List[str] = []
            for i, result in enumerate(results or []):
                worker_id = workers[i] if i < len(workers) else f"worker-{i}"
                if isinstance(result, dict) and result.get("_error"):
                    failed.append(worker_id)
                else:
                    acked.append(worker_id)
            return {"acked": acked, "failed": failed}
        except Exception as exc:
            logger.warning(
                "user_workflow_fanout_apply_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )

    from motet.core.workers import global_invoker
    from motet.core.workers.concurrency_primitives import WorkerExecutor

    def _sync_one(worker_id: str) -> bool:
        """Ask one live worker to load or drop the workflow; True when it answered that it did."""
        try:
            cmd = sync_user_workflow(
                task_id=str(uuid.uuid4()),
                conversation_id="",
                tenant_id=tenant_id or "",
                principal_id=principal_id or "",
                data=SyncUserWorkflowData(
                    op=op,
                    workflow_id=workflow_id,
                    target_worker_id=worker_id,
                    tenant_id=tenant_id,
                ),
            )
            ctx = getattr(cmd, "distributed_context", None)
            if ctx is not None:
                ctx.target_worker_id = worker_id
            result = global_invoker.execute_command(cmd)
            status = result.get("status") if isinstance(result, dict) else None
            return status in (None, "completed", "success", "ok")
        except Exception as exc:
            logger.warning(
                "user_workflow_fanout_worker_error",
                worker_id=worker_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            return False

    # Every worker is asked at once: a slow or unreachable one costs the caller its own timeout, not one per worker.
    with WorkerExecutor(max_workers=min(len(workers), _FANOUT_CONCURRENCY)) as pool:
        futures = [(worker_id, pool.submit(_sync_one, worker_id)) for worker_id in workers]
        outcomes = [(worker_id, future.result()) for worker_id, future in futures]
    acked = [worker_id for worker_id, ok in outcomes if ok]
    failed = [worker_id for worker_id, ok in outcomes if not ok]

    logger.info(
        "user_workflow_fanout_complete",
        op=op,
        workflow_id=workflow_id,
        acked=len(acked),
        failed=len(failed),
    )
    return {"acked": acked, "failed": failed}


__all__ = [
    "USER_WF_FAMILY",
    "USER_WF_INDEX_LOGICAL",
    "USER_WF_REV_LOGICAL",
    "apply_user_workflow_sync",
    "AUTHOR_KEY",
    "PROJECT_KEY",
    "SHARE_KEY",
    "WorkflowCaller",
    "assert_user_workflow_invokable",
    "author_of",
    "caller_of",
    "delete_user_workflow",
    "fan_out_user_workflow_sync",
    "fetch_user_workflow_dict",
    "is_user_workflow_id",
    "iter_catalog_user_workflows",
    "list_user_workflow_ids",
    "list_user_workflows_for_tenant",
    "find_user_workflow",
    "list_visible_workflows",
    "load_user_workflows_into_registry",
    "persist_user_workflow",
    "resolve_user_workflow_for_tenant",
    "project_of",
    "scope_for_user_workflow",
    "share_of",
    "shared_by_note",
    "user_workflow_definition_key",
    "user_workflow_discovery_doc_id",
    "user_workflow_ids_key",
    "user_workflow_rev_key",
    "user_workflow_visible",
]
