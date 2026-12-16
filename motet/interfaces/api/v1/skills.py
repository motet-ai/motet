"""
Motet - Skills API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    REST API for inspecting installed Agent Skills from deployed bundle catalogs.
    Provides a top-level resource shape for the Manage UI and motet instead
    of requiring clients to flatten /api/v1/deploy responses themselves.

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core.bundles.bundle_catalog: bundle catalog Redis helpers
    - interfaces.api.shared.auth: Principal authentication

Usage:
    from motet.interfaces.api.v1.skills import router
    app.include_router(router)

Notes:
    - This endpoint reports installed bundle skills from Redis catalogs. Runtime
      per-turn activation remains model-driven through core.activate_skill.
    - List visibility uses the authenticated principal's tenant/project
      (issue #214). A foreign tenant_id or project_id filter returns 403
      unless the caller has global tenant access.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..shared.auth import get_authenticated_principal, require_tenant_access
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/skills", tags=["skills"])


class SkillInfo(BaseModel):
    """One installed Agent Skill from a bundle catalog."""

    skill_id: str = Field(..., description="Canonical skill id", json_schema_extra={"example": "skills-vendor-demo.pdf"})
    name: str = Field(..., description="Skill name from SKILL.md", json_schema_extra={"example": "pdf"})
    description: str = Field(default="", description="Skill description from SKILL.md")
    source: str = Field(default="bundle_catalog", description="Where this skill listing came from")
    bundle_id: str = Field(..., description="Owning bundle id", json_schema_extra={"example": "skills-vendor-demo"})
    bundle_version: str = Field(default="", description="Owning bundle version or git tree SHA")
    path: str = Field(default="", description="Skill directory path inside the bundle")
    dir: str = Field(default="", description="Skill directory name inside the bundle")
    dir_matches_name: Optional[bool] = Field(default=None, description="Whether directory name matches SKILL.md name")
    base_image_stack: str = Field(default="", description="Bundle base image stack, if declared")
    runtime_capabilities: List[str] = Field(default_factory=list, description="Bundle runtime capabilities, if declared")
    requirements_path: str = Field(default="", description="Bundle Python requirements path, if declared")
    oci_image_ref: str = Field(default="", description="Pinned bundle execution image ref, if declared")
    execution_available: bool = Field(default=True, description="Whether workspace-shell execution is available after activation")
    links: List[str] = Field(default_factory=list, description="Sibling skills of the bundle this skill reads by relative path; its workspace holds them beside it",
                             json_schema_extra={"example": ["gws-shared"]})
    requires_bins: List[str] = Field(default_factory=list, description="Programs the skill says it runs",
                                     json_schema_extra={"example": ["gws"]})
    missing_bins: List[str] = Field(default_factory=list, description="Required programs the bundle's image stack does not carry",
                                    json_schema_extra={"example": []})
    targeting: Dict[str, Any] = Field(default_factory=dict, description="Bundle targeting metadata")


class SkillsListResponse(BaseModel):
    """Response for GET /api/v1/skills."""

    skills: List[SkillInfo] = Field(default_factory=list, description="Installed Agent Skills")
    total: int = Field(default=0, description="Total number of returned skills")


def _targeting_allows_context(
    targeting: Optional[Dict[str, Any]],
    project_id: Optional[str],
    tenant_id: Optional[str],
) -> bool:
    """Whether bundle targeting allows the request's tenant and project (empty targeting is global)."""
    from motet.core.bundles.registry_views import targeting_allows

    return targeting_allows(targeting, tenant_id=tenant_id, project_id=project_id)


def _coerce_string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _coerce_string_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item.strip()]


def _stack_lacks(exec_meta: Dict[str, Any], programs: List[str]) -> List[str]:
    """The programs the stack the bundle's skills run on does not carry; [] when the stack is unknown."""
    if not programs:
        return []
    from motet.core.execution.image_stacks import (
        default_skill_image_stack,
        resolve_image_stack,
        resolve_image_stack_for_capabilities,
    )

    named = _coerce_string(exec_meta.get("base_image_stack")).strip()
    asked = _coerce_string_list(exec_meta.get("runtime_capabilities"))
    if named:
        stack = resolve_image_stack(named)
    elif asked:
        stack = resolve_image_stack_for_capabilities(asked).stack
    else:
        stack = resolve_image_stack(default_skill_image_stack())
    if stack is None:
        return []
    return [p for p in programs if not stack.carries(p) and p not in asked]


def _skill_rows_from_catalogs(
    catalogs: Dict[str, Dict[str, Any]],
    *,
    project_id: Optional[str],
    tenant_id: Optional[str],
    bundle_id_filter: Optional[str],
) -> List[SkillInfo]:
    rows: List[SkillInfo] = []
    for bundle_id, catalog in sorted(catalogs.items()):
        if bundle_id_filter and bundle_id != bundle_id_filter:
            continue
        targeting = catalog.get("targeting") or {}
        if not _targeting_allows_context(targeting, project_id, tenant_id):
            continue
        raw_exec = catalog.get("exec")
        exec_meta: Dict[str, Any] = raw_exec if isinstance(raw_exec, dict) else {}
        for index, skill in enumerate(catalog.get("skills") or []):
            if not isinstance(skill, dict):
                continue
            name = _coerce_string(skill.get("name")) or _coerce_string(skill.get("dir")) or "skill"
            skill_id = _coerce_string(skill.get("id")) or f"{catalog.get('namespace') or bundle_id}.{name}"
            rows.append(
                SkillInfo(
                    skill_id=skill_id,
                    name=name,
                    description=_coerce_string(skill.get("description")),
                    bundle_id=bundle_id,
                    bundle_version=_coerce_string(catalog.get("bundle_version")),
                    path=_coerce_string(skill.get("path")),
                    dir=_coerce_string(skill.get("dir")),
                    dir_matches_name=(
                        bool(skill.get("dir_matches_name"))
                        if skill.get("dir_matches_name") is not None
                        else None
                    ),
                    base_image_stack=_coerce_string(exec_meta.get("base_image_stack")),
                    runtime_capabilities=_coerce_string_list(exec_meta.get("runtime_capabilities")),
                    requirements_path=_coerce_string(exec_meta.get("requirements_path")),
                    oci_image_ref=_coerce_string(exec_meta.get("oci_image_ref")),
                    links=_coerce_string_list(skill.get("links")),
                    requires_bins=_coerce_string_list(skill.get("requires_bins")),
                    missing_bins=_stack_lacks(exec_meta, _coerce_string_list(skill.get("requires_bins"))),
                    targeting=targeting if isinstance(targeting, dict) else {},
                )
            )
    return sorted(rows, key=lambda row: (row.skill_id, row.bundle_id))


@router.get(
    "",
    response_model=SkillsListResponse,
    summary="List installed Agent Skills",
    description="List Agent Skills discovered from deployed bundle catalogs.",
    responses={
        200: {"description": "Installed skills"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant_id or project_id without global scope"},
        500: {"description": "Failed to list skills"},
    },
)
async def list_skills(
    bundle_id: Optional[str] = Query(None, description="Optional bundle_id filter"),
    project_id: Optional[str] = Query(
        None,
        description=(
            "Visibility filter by project_id, inside the tenant. Omitted means "
            "every project."
        ),
    ),
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "Visibility filter by tenant_id. Omitted uses the authenticated "
            "principal's tenant. A different tenant requires global tenant access."
        ),
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> SkillsListResponse:
    """List installed bundle-backed Agent Skills."""
    try:
        from ....core.distributed.redis_manager import get_sync_redis_client
        from motet.core.bundles.bundle_catalog import _list_all_catalogs

        redis_client = get_sync_redis_client()
        authorized_tenant = require_tenant_access(principal, tenant_id)
        catalogs = _list_all_catalogs(redis_client, tenant_id=authorized_tenant)
        authorized_project = (project_id or "").strip() or None
        rows = _skill_rows_from_catalogs(
            catalogs,
            project_id=authorized_project,
            tenant_id=authorized_tenant,
            bundle_id_filter=bundle_id,
        )
        return SkillsListResponse(skills=rows, total=len(rows))
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "list_skills_failed",
            principal_id=getattr(principal, "id", None),
            error=str(exc),
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=f"Failed to list skills: {exc}") from exc


__all__ = ["router"]
