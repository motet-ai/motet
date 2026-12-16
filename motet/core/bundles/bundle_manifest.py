"""
Motet - Bundle Manifest and Surfaces

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Reads a bundle's declarations from its file set: the manifest
    (``manifest.yaml``, ``manifest.yml`` or ``bundle.json``) and its ``name``
    slug, the agent configs in ``config/agents.yaml`` and the surfaces in
    ``config/surfaces.yaml``. ``_parse_and_validate_manifest`` is the check
    validate, upload and publish run before lint; in strict mode a malformed
    agents or surfaces file fails the deploy, and the failure is streamed as
    lint events when the caller asked for them.

    A bundle's surfaces are under its namespace: the author writes
    ``cursor_ide``, each installing tenant's catalog holds
    ``cursor.cursor_ide``. ``_register_bundle_surfaces`` sets them in each
    owner's catalog to exactly what the version declares (publish, hot
    deploy and propagate call it; undeploy removes them), and
    ``qualify_agent_surfaces`` qualifies an agent's ``allowed_surface_ids``
    entries that name the bundle's own surfaces.

Dependencies:
    - PyYAML: manifest, agents and surfaces files
    - motet.core.bundles.bundle_lint: the reserved-name rule and the lint
      event stream a validation failure is reported on
    - motet.core.bundles.deploy_models: BundleDeployError
    - motet_sdk.bundle_types: the bundle name, namespace and type rules
    - motet.core.agents / motet.core.surfaces: agent config schema and the
      tenant surface catalogs (imported where used)

Usage:
    from motet.core.bundles.bundle_manifest import (
        _extract_bundle_surfaces, _parse_manifest, _register_bundle_surfaces,
    )

    manifest = _parse_manifest(bundle_files)
    surfaces = _extract_bundle_surfaces(manifest["name"], bundle_files, strict=True)
    counts = _register_bundle_surfaces(manifest["name"], surfaces, ["acme"])  # {"acme": {"created": 1, ...}}

Notes:
    - An ``allowed_surface_ids`` entry that is not one of the bundle's own
      surfaces names a built-in or a tenant surface and is kept as written.
    - ``bundle_lint`` reads the manifest through ``_parse_manifest`` for its
      own manifest rules (reserved name, ``run_as``, ``depends_on``,
      ``permissions``).
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import structlog

from motet.core.bundles.deploy_models import BundleDeployError
from motet_sdk.bundle_types import MANIFEST_NAMES, declared_namespace, manifest_problems
from motet.core.bundles.bundle_lint import _emit_lint_failure_events, _lint_bundle_manifest

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------

def _parse_manifest(bundle_files: Dict[str, bytes]) -> Dict[str, Any]:
    """Parse manifest.yaml or bundle.json from the bundle file set."""
    for name in MANIFEST_NAMES:
        if name in bundle_files:
            content = bundle_files[name].decode("utf-8", errors="replace")
            try:
                if name.endswith(".json"):
                    return json.loads(content)
                import yaml  # type: ignore[import]
                return yaml.safe_load(content) or {}
            except Exception as e:
                raise ValueError(f"Failed to parse {name}: {e}") from e
    raise ValueError("Bundle is missing manifest.yaml (or bundle.json)")


def _raise_manifest_validation_error(
    bundle_files: Dict[str, bytes],
    bundle_id: str,
    error: ValueError,
    *,
    motet: Optional[Any] = None,
) -> None:
    """Normalize manifest validation failures and optionally stream lint events."""
    lint_errors = _lint_bundle_manifest(bundle_files)
    if lint_errors:
        if motet is not None:
            _emit_lint_failure_events(motet, bundle_id, lint_errors)
        raise BundleDeployError(
            "Bundle lint failed",
            details={
                "lint_errors": [err.model_dump() for err in lint_errors],
                "validation_error": str(error),
            },
        ) from error
    raise BundleDeployError(str(error), details={}) from error


def _validate_bundle_rules(manifest: Dict[str, Any], bundle_files: Dict[str, bytes]) -> None:
    """The manifest's name, namespace and type against the files it ships (``motet_sdk.bundle_types``)."""
    problems = manifest_problems(manifest, bundle_files)
    if problems:
        raise ValueError("; ".join(problems))


def _parse_and_validate_manifest(
    bundle_files: Dict[str, bytes],
    *,
    motet: Optional[Any] = None,
) -> Tuple[Dict[str, Any], str]:
    """Parse manifest and validate bundle name + agent/surface config schema."""
    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError as e:
        raise BundleDeployError(str(e), details={}) from e

    bundle_id = str(manifest.get("name", "") or "")
    try:
        _validate_bundle_rules(manifest, bundle_files)
        namespace = declared_namespace(manifest)
        _extract_bundle_agent_ids(namespace, bundle_files, strict=True)
        _extract_bundle_surfaces(namespace, bundle_files, strict=True)
    except ValueError as e:
        _raise_manifest_validation_error(bundle_files, bundle_id, e, motet=motet)

    return manifest, bundle_id


def _extract_bundle_agents_configs(
    namespace: str,
    bundle_files: Dict[str, bytes],
    *,
    strict: bool,
) -> List[Dict[str, Any]]:
    """
    Extract validated agent configs from config/agents.yaml, under ``namespace``.

    Supports either:
    - root mapping with `agents: [...]`
    - top-level list `[...]`

    In strict mode, malformed YAML/schema raises ValueError.
    In non-strict mode, parse errors are logged and an empty list is returned.
    """
    path = None
    for candidate in ("config/agents.yaml", "config/agents.yml", "agents/agents.yaml", "agents/agents.yml"):
        if candidate in bundle_files:
            path = candidate
            break
    if path is None:
        return []

    try:
        import yaml  # type: ignore[import]
        from motet.core.agents import AgentConfig

        own_surfaces = bundle_surface_ids(namespace, bundle_files)
        try:
            bundle_id = str(_parse_manifest(bundle_files).get("name") or "").strip().lower() or None
        except ValueError:
            bundle_id = None
        content = bundle_files[path].decode("utf-8", errors="replace")
        raw = yaml.safe_load(content) or {}
        entries = raw.get("agents") if isinstance(raw, dict) else raw
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise ValueError(f"{path} must define a list of agents")

        configs: List[Dict[str, Any]] = []
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ValueError(f"{path} entry #{i} must be an object")
            candidate_cfg = qualify_agent_surfaces(namespace, dict(entry), own_surfaces)
            candidate_cfg["bundle_id"] = bundle_id
            candidate_cfg["namespace"] = namespace
            cfg = AgentConfig(**candidate_cfg)
            configs.append(cfg.model_dump())
        return sorted(configs, key=lambda c: str(c.get("agent_id", "")))
    except Exception as e:
        if strict:
            raise ValueError(f"Invalid bundle agent config in {path}: {e}") from e
        logger.warning("bundle_agent_catalog_extract_failed", namespace=namespace, path=path, error=str(e))
        return []


def _extract_bundle_agent_ids(
    namespace: str,
    bundle_files: Dict[str, bytes],
    *,
    strict: bool,
) -> List[str]:
    """Extract fully-qualified agent IDs (under ``namespace``) from validated bundle agent configs."""
    return [
        f"{namespace}.{str(cfg.get('agent_id', '')).strip()}"
        for cfg in _extract_bundle_agents_configs(namespace, bundle_files, strict=strict)
        if str(cfg.get("agent_id", "")).strip()
    ]


SURFACE_FILES: Tuple[str, ...] = (
    "config/surfaces.yaml",
    "config/surfaces.yml",
    "surfaces/surfaces.yaml",
    "surfaces/surfaces.yml",
)


def _extract_bundle_surfaces(
    namespace: str,
    bundle_files: Dict[str, bytes],
    *,
    strict: bool,
) -> List[Dict[str, Any]]:
    """
    Extract surface catalog entries from config/surfaces.yaml.

    Supports either:
    - root mapping with ``surfaces: [...]``
    - top-level list ``[...]``

    Each entry requires ``id`` (a bare surface slug, no dot). Optional
    ``display_name`` and ``description``. A tenant that installs the bundle
    holds each as ``<namespace>.<id>``.
    """
    path = None
    for candidate in SURFACE_FILES:
        if candidate in bundle_files:
            path = candidate
            break
    if path is None:
        return []

    try:
        import yaml  # type: ignore[import]
        from motet.core.surfaces.registry import validate_bare_surface_id

        content = bundle_files[path].decode("utf-8", errors="replace")
        raw = yaml.safe_load(content) or {}
        entries = raw.get("surfaces") if isinstance(raw, dict) else raw
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise ValueError(f"{path} must define a list of surfaces")

        surfaces: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ValueError(f"{path} entry #{i} must be an object")
            raw_id = entry.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError(f"{path} entry #{i} requires id")
            sid = validate_bare_surface_id(raw_id)
            if sid in seen:
                raise ValueError(f"{path} duplicate surface id: {sid}")
            seen.add(sid)
            display_name = entry.get("display_name") or sid
            description = entry.get("description")
            surfaces.append(
                {
                    "id": sid,
                    "display_name": str(display_name).strip() or sid,
                    "description": (
                        str(description).strip()
                        if isinstance(description, str) and description.strip()
                        else None
                    ),
                    "namespace": namespace,
                }
            )
        return sorted(surfaces, key=lambda s: str(s.get("id", "")))
    except Exception as e:
        if strict:
            raise ValueError(f"Invalid bundle surface config in {path}: {e}") from e
        logger.warning(
            "bundle_surface_catalog_extract_failed",
            namespace=namespace,
            path=path,
            error=str(e),
        )
        return []


def bundle_surface_ids(namespace: str, bundle_files: Dict[str, bytes]) -> Set[str]:
    """The bare ids of the surfaces the bundle declares (none when its surfaces file is malformed)."""
    return {str(s["id"]) for s in _extract_bundle_surfaces(namespace, bundle_files, strict=False)}


def qualify_agent_surfaces(namespace: str, payload: Dict[str, Any], own_surface_ids: Iterable[str]) -> Dict[str, Any]:
    """``payload`` with each ``allowed_surface_ids`` entry naming one of the bundle's own surfaces as ``<namespace>.<id>``."""
    own = set(own_surface_ids)
    ids = payload.get("allowed_surface_ids")
    if isinstance(ids, list) and own:
        payload["allowed_surface_ids"] = [
            f"{namespace}.{str(sid).strip().lower()}" if isinstance(sid, str) and sid.strip().lower() in own else sid
            for sid in ids
        ]
    return payload


def _register_bundle_surfaces(
    bundle_id: str,
    surfaces: List[Dict[str, Any]],
    owners: Iterable[str],
) -> Dict[str, Dict[str, int]]:
    """
    Set bundle ``bundle_id``'s surfaces in each owner's catalog to ``surfaces``.

    Each owner's catalog then holds exactly the version's surfaces, as
    ``<namespace>.<id>``: new ones are added, changed ones updated, dropped
    ones removed. An empty list removes them all (an uninstall). Returns
    each owner's counts. Raises on the first owner that cannot be written.
    """
    from motet.core.surfaces import set_bundle_surfaces

    out: Dict[str, Dict[str, int]] = {}
    for owner in dict.fromkeys(o for o in owners if o):
        out[owner] = set_bundle_surfaces(owner, bundle_id, surfaces, actor=f"bundle:{bundle_id}")
    return out
