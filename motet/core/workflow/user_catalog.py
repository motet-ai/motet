"""
Motet - User Workflow Catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    The one record of builder/API-authored ``user.*`` workflows (a person's
    saved workflows), and who may see one. Each definition is a serialized
    workflow dict under its tenant's keys. No worker keeps a copy: every
    lookup of a ``user.*`` id reads the caller's tenant catalog, so a seat
    claimed, woken or started after a save sees it at once. Core and bundle
    workflows stay in the process ``WorkflowRegistry``; ``find_visible_workflow``
    is the one lookup that serves both.

    An authored workflow is personal until shared: in its tenant, its author
    lists, finds, runs, exports and deletes it in any project. Shared with
    the project it was registered in (``project_share`` in its metadata), it
    is also listed, found and run by everyone working in that project
    (``user_workflow_visible``). Listing, discovery and invoke check the
    caller (``WorkflowCaller``: tenant, project, principal) and fail closed;
    the discovery scope carries the same grants (``scope_for_user_workflow``).

Dependencies:
    - motet.core.distributed.redis_manager: sync Redis client + structured set/get
    - motet.core.distributed.tenant_keys: tenant_key
    - motet.core.workflow: Workflow.from_dict / to_dict, WorkflowRegistry for core and bundle ids
    - motet.core.registry: RegistryScope / ScopeGrant for discovery visibility
    - motet.core.tools.catalog_publisher: the tenant's discovery source for each saved workflow

Usage:
    from motet.core.workflow.user_catalog import (
        caller_of,
        find_visible_workflow,
        list_visible_workflows,
        assert_user_workflow_invokable,
        persist_user_workflow,
    )

    caller = caller_of(motet)                         # tenant, project, principal
    workflow = find_visible_workflow("user.k3x9q2a1.brief", caller)   # None when not visible
    workflows = list_visible_workflows(caller)
    workflow = assert_user_workflow_invokable("user.k3x9q2a1.brief", caller)
    persist_user_workflow(workflow)

Notes:
    - Keys: ``{tenant_id}:user_wf:{workflow_id}`` (JSON definition),
      ``{tenant_id}:user_wf:index`` (SET of ids),
      ``{tenant_id}:user_wf:rev`` (INCR). Live keys only.
    - A save or delete writes the catalog and the tenant's discovery source
      (``sync_user_workflow_discovery``); nothing is sent to workers.
    - A lookup runs under the caller's tenant, whose Valkey is awake while
      its work runs. A read of a sleeping tenant's Valkey answers ``ASLEEP``
      and the lookup finds nothing (logged at info); it wakes nothing.
    - ``find_user_workflow`` finds a tenant's workflow whoever may see it;
      register, unregister, export and share decide on it themselves
      (``motet.core.workflow.builder``).
    - Search docs: ``workflow:{tenant_id}:{workflow_id}``, scoped to the
      author and, when shared, the project. Callable names stay
      ``workflow_{workflow_id}``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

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
    """Discovery scope: the author in its tenant, and its project once shared."""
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


def _parsed(raw: Optional[Dict[str, Any]], workflow_id: str, tenant_id: str) -> Optional[Any]:
    """A catalog row as a Workflow; None for no row, and for a row that does not parse (logged)."""
    if not raw:
        return None
    from motet.core.workflow import Workflow

    try:
        return Workflow.from_dict(raw)
    except Exception as exc:
        logger.warning(
            "user_workflow_parse_failed",
            workflow_id=workflow_id,
            tenant_id=tenant_id or None,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return None


def list_user_workflows_for_tenant(tenant_id: str) -> List[Any]:
    """Every ``user.*`` Workflow in *tenant_id*'s catalog, whoever may see it (rows that do not parse are
    logged and left out)."""
    tid = normalize_tenant_id(tenant_id)
    if not tid:
        return []
    found = (_parsed(fetch_user_workflow_dict(wid, tenant_id=tid), wid, tid) for wid in list_user_workflow_ids(tid))
    return [workflow for workflow in found if workflow is not None]


def find_visible_workflow(workflow_id: str, caller: Optional[WorkflowCaller] = None) -> Optional[Any]:
    """
    The workflow *caller* (default: the running command's) may run under
    *workflow_id*, or None: the one lookup every reader uses. A ``user.*`` id
    is read from the caller's tenant catalog and returned only when visible
    to the caller; any other id is the core or bundle workflow this worker
    registered.
    """
    from motet.core.workflow import WorkflowRegistry

    wid = (workflow_id or "").strip()
    if not wid:
        return None
    if not is_user_workflow_id(wid):
        return WorkflowRegistry.get(wid)
    who = caller if caller is not None else caller_of()
    tid = normalize_tenant_id(who.tenant_id)
    if not tid:
        return None
    workflow = _parsed(fetch_user_workflow_dict(wid, tenant_id=tid), wid, tid)
    return workflow if workflow is not None and user_workflow_visible(workflow, who) else None


def list_visible_workflows(caller: WorkflowCaller) -> List[Any]:
    """
    Workflows the caller may list, find and run: this worker's core and
    bundle workflows plus the ``user.*`` rows of the caller's tenant catalog
    visible to them (``user_workflow_visible``).
    """
    from motet.core.workflow import WorkflowRegistry

    by_id: Dict[str, Any] = {str(workflow.workflow_id): workflow for workflow in WorkflowRegistry.list_all()}
    tid = normalize_tenant_id(caller.tenant_id)
    if tid:
        for saved in list_user_workflows_for_tenant(tid):
            if user_workflow_visible(saved, caller):
                by_id[str(saved.workflow_id)] = saved
    return list(by_id.values())


def find_user_workflow(workflow_id: str, tenant_id: Optional[str]) -> Optional[Any]:
    """
    The tenant's ``user.*`` workflow *workflow_id*, whoever may see it: what
    register checks a conflict against and what unregister, export and share
    then decide on. None without a tenant.
    """
    wid = (workflow_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if not wid or not tid or not is_user_workflow_id(wid):
        return None
    return _parsed(fetch_user_workflow_dict(wid, tenant_id=tid), wid, tid)


def assert_user_workflow_invokable(workflow_id: str, caller: WorkflowCaller) -> Any:
    """Fail-closed resolve for running a ``user.*`` workflow: the tenant's catalog row, only when visible to
    *caller*."""
    wid = (workflow_id or "").strip()
    if not is_user_workflow_id(wid):
        raise ValueError(f"{wid!r} is not a user workflow id")
    if not normalize_tenant_id(caller.tenant_id):
        raise ValueError("user workflow invoke requires tenant_id")
    resolved = find_visible_workflow(wid, caller)
    if resolved is not None:
        return resolved
    raise ValueError(f"user workflow {wid!r} is not visible to this caller")


__all__ = [
    "USER_WF_FAMILY",
    "USER_WF_INDEX_LOGICAL",
    "USER_WF_REV_LOGICAL",
    "AUTHOR_KEY",
    "PROJECT_KEY",
    "SHARE_KEY",
    "WorkflowCaller",
    "assert_user_workflow_invokable",
    "author_of",
    "caller_of",
    "delete_user_workflow",
    "fetch_user_workflow_dict",
    "is_user_workflow_id",
    "list_user_workflow_ids",
    "list_user_workflows_for_tenant",
    "find_user_workflow",
    "find_visible_workflow",
    "list_visible_workflows",
    "persist_user_workflow",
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
