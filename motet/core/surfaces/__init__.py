"""
Motet - Surfaces Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A tenant's catalog of conversation surfaces and its agents' surface
    allow-list overrides: the built-ins, the tenant's own surfaces, and
    those its installed bundles declare (``<bundle>.<id>``). The record is
    Postgres (``record.py``); seats read the tenant's projection.

Dependencies:
    - motet.core.surfaces.registry: the tenant's catalog, overrides and checks
    - motet.core.surfaces.record: the Postgres record and its projection

Usage:
    from motet.core.surfaces import SurfaceRegistry, resolve_effective_allowlist

    registry = SurfaceRegistry("acme")
    registry.create(surface_id="partner_portal", display_name="Partner Portal", created_by="admin@acme")
    allowed = resolve_effective_allowlist(qualified_agent_id="core.default", tenant_id="acme")

Notes:
    - Surfaces are created explicitly; a chat request does not add one
    - A bundle's ``config/surfaces.yaml`` entries are set for each tenant
      that installs it, by the platform (``set_bundle_surfaces``)
"""

from .registry import (
    BUILTIN_SURFACES,
    SurfaceConflictError,
    AgentNotOnSurfaceError,
    SurfaceNotFoundError,
    SurfaceReadOnlyError,
    SurfaceRecord,
    SurfaceRegistry,
    SurfaceRegistryError,
    SurfaceValidationError,
    agent_may_use_surface,
    agent_surface,
    normalize_allowlist,
    qualify_bundle_surface_id,
    require_existing_surface,
    resolve_effective_allowlist,
    set_bundle_surfaces,
    validate_surface_id,
)

__all__ = [
    "AgentNotOnSurfaceError",
    "BUILTIN_SURFACES",
    "SurfaceConflictError",
    "SurfaceNotFoundError",
    "SurfaceReadOnlyError",
    "SurfaceRecord",
    "SurfaceRegistry",
    "SurfaceRegistryError",
    "SurfaceValidationError",
    "agent_may_use_surface",
    "agent_surface",
    "normalize_allowlist",
    "qualify_bundle_surface_id",
    "require_existing_surface",
    "resolve_effective_allowlist",
    "set_bundle_surfaces",
    "validate_surface_id",
]
