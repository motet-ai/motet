"""
Motet - A Bundle Version's Discovery Descriptors from Its Catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    What a bundle version puts in the function-discovery catalog, built at
    publish from the version's catalog and files, with no worker involved:

    - its commands and tools: the descriptors ``describe`` produced inside
      the bundle's image (the catalog's ``hosted_descriptors``);
    - its workflows: each ``workflows/*.yaml`` parsed as a standard worker
      parses it (``Workflow.from_dict``), namespaced ``<bundle>.<id>``;
    - its skills: one descriptor of kind ``skill`` per ``SKILL.md`` the
      catalog lists, named by the skill id ``<bundle>.<name>``, titled by
      the frontmatter ``name`` and described (and embedded) by the
      frontmatter ``description``.

    ``version_descriptors`` refuses a version that has command or tool
    code but no describe output in its catalog: its code is never
    imported, so nothing else could describe it.

Dependencies:
    - motet.core.bundles.hosting: HOSTED_DESCRIPTORS_KEY, catalog_is_hosted
    - motet.core.workflow: Workflow (the YAML parse a worker uses)
    - yaml: workflow files

Usage:
    from motet.core.bundles.catalog_descriptors import version_descriptors

    descriptors = version_descriptors("deep-research", catalog, bundle_files)
    # [{"kind": "command", ...}, {"kind": "tool", ...}, {"kind": "workflow", ...}, {"kind": "skill", ...}]

Notes:
    - A workflow file that does not parse is logged and left out, as a
      worker leaves it out of its registry.
"""

from __future__ import annotations

from typing import Any, Dict, List

import structlog
from motet_sdk.bundle_types import declared_namespace

logger = structlog.get_logger(__name__)

SCOPE_ALL = ["*:*:*:*"]


def workflow_descriptors(bundle_id: str, bundle_files: Dict[str, bytes], namespace: str) -> List[Dict[str, Any]]:
    """Each ``workflows/*.yaml`` (not named ``_*``) as the discovery descriptor of ``<namespace>.<id>``."""
    import yaml

    from motet.core.workflow import Workflow

    out: List[Dict[str, Any]] = []
    for path in sorted(bundle_files):
        name = path.rsplit("/", 1)[-1]
        if not (path.startswith("workflows/") and path.count("/") == 1 and name.endswith(".yaml")) or name.startswith("_"):
            continue
        try:
            raw = yaml.safe_load(bundle_files[path].decode("utf-8")) or {}
            raw["workflow_id"] = f"{namespace}.{raw.get('workflow_id') or name[:-len('.yaml')]}"
            workflow = Workflow.from_dict(raw)
        except Exception as exc:
            logger.warning("catalog_workflow_descriptor_failed", bundle_id=bundle_id, file=path, error=str(exc))
            continue
        out.append({
            "kind": "workflow",
            "name": workflow.workflow_id,
            "title": workflow.name or workflow.workflow_id,
            "description": workflow.description or "",
            "keywords": list(workflow.keywords or []),
            "use_for": workflow.use_for or "tool",
            "metadata": dict(workflow.metadata or {}),
            "scope_keys": list(SCOPE_ALL),
        })
    return out


def skill_descriptors(catalog: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Each skill the catalog lists (``skills/<dir>/SKILL.md``) as the discovery descriptor of its skill id."""
    out: List[Dict[str, Any]] = []
    for skill in catalog.get("skills") or []:
        if not isinstance(skill, dict) or not skill.get("id") or not skill.get("name"):
            continue
        out.append({
            "kind": "skill",
            "name": str(skill["id"]),
            "title": str(skill["name"]),
            "description": str(skill.get("description") or ""),
            "scope_keys": list(SCOPE_ALL),
        })
    return out


def version_descriptors(bundle_id: str, catalog: Dict[str, Any], bundle_files: Dict[str, bytes]) -> List[Dict[str, Any]]:
    """The version's discovery descriptors: its describe output, workflows and skills.

    Raises ``ValueError`` for a version with code whose catalog holds no
    describe output (``hosted_descriptors``).
    """
    from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY, catalog_is_hosted

    described = catalog.get(HOSTED_DESCRIPTORS_KEY)
    if described is None and catalog_is_hosted(catalog):
        raise ValueError(f"bundle '{bundle_id}' has command or tool code but its catalog holds no describe output; "
                         "publish it again")
    code = [dict(d) for d in described or [] if isinstance(d, dict)]
    return (code + workflow_descriptors(bundle_id, bundle_files, declared_namespace(catalog))
            + skill_descriptors(catalog) + mcp_server_descriptors(bundle_id, catalog))


def mcp_server_descriptors(bundle_id: str, catalog: Dict[str, Any]) -> List[Dict[str, Any]]:
    """An mcp bundle version's tools (``mcp.<server>.<tool>``) from the list its publish stored; [] for any other."""
    from motet.core.tools.catalog_publisher import mcp_descriptors_from_listed_tools

    found = catalog.get("server_tools")
    listed: Dict[str, Any] = found if isinstance(found, dict) else {}
    tools = [t for t in listed.get("tools") or [] if isinstance(t, dict)]
    if not tools:
        return []
    presentation = (catalog.get("server") or {}).get("presentation")
    return mcp_descriptors_from_listed_tools(bundle_id, tools,
                                             presentation_config=presentation if isinstance(presentation, dict) else None)


__all__ = ["mcp_server_descriptors", "skill_descriptors", "version_descriptors", "workflow_descriptors"]
