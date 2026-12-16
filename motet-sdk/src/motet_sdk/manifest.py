"""
Motet SDK - Bundle manifest schema and validation.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A bundle's ``manifest.yaml`` sits in its root. This module provides the
    schema and validation helpers: the bundle's ``type`` (``tools``,
    ``skills``, ``mcp`` or ``app``), the ``namespace`` its names live
    under, its ``name`` and ``version``, what its code may reach, its
    secrets and the ``resources`` it needs to run (``min_size``,
    ``max_seats``; ``motet_sdk.seat_resources``). ``motet_sdk.bundle_types`` holds the rules for the type and
    namespace that need the bundle's files.

Dependencies:
    - pydantic: the manifest schema
    - yaml: reading manifest.yaml, imported where it is read

Usage:
    from motet_sdk.manifest import load_manifest, validate_manifest

    manifest = load_manifest(Path("bundles/my-bundle"))

Notes:
    - ``yaml`` is imported inside ``load_manifest`` so ``import motet_sdk``
      needs no YAML parser: runtime images that install the SDK without its
      dependencies (the scheduler) import ``motet_sdk.vault_ids`` through
      ``motet.core.distributed.tenant_keys``.
    - ``BundlePermissions`` accepts every shape ``motet_sdk.permissions``
      parses (the ``events`` area as a level or a mapping, with declared
      events); that parser is the full check, which lint and the runtime run.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Literal, Optional, Union

from pydantic import BaseModel, Field


class BundleDeclaredEvent(BaseModel):
    """An event the bundle declares it publishes, so other bundles can subscribe to it."""

    kind: str = Field(..., description="The kind, bare (order_placed) or under the bundle's name (orders.order_placed)")
    schema_path: str = Field(default="", alias="schema", description="A JSON Schema file in the bundle for the event's data")

    model_config = {"extra": "forbid", "populate_by_name": True}


class BundleEventPermissions(BaseModel):
    """The ``events`` area as a mapping: publishing, the kinds observed and in which scope, the declared events."""

    publish: bool = Field(default=False, description="Whether the code may publish events in the bundle's namespace")
    observe: Union[bool, List[str]] = Field(
        default_factory=list,
        description="Kind globs the bundle observes and its handlers subscribe to, e.g. ['core.tool_execution_*']; true is every kind",
    )
    observe_scope: Literal["own", "tenant"] = Field(
        default="own", description="own: the bundle's own events and its commands' lifecycle; tenant: every platform event in the tenant"
    )
    publishes: List[BundleDeclaredEvent] = Field(default_factory=list, description="The events the bundle declares")

    model_config = {"extra": "forbid"}


class BundlePermissions(BaseModel):
    """What the bundle's code may reach through ``MotetContext``; what it does not name it does not get.

    Its own commands, tools, agents and workflows, its ``state``, and the
    ``list`` / ``get`` / ``describe`` surfaces need no entry. Other bundles'
    commands and tools come from ``depends_on``. Names take ``fnmatch``
    globs (``mcp.github.*``); ``*`` names everything, and the install says so.
    """

    tools: List[str] = Field(default_factory=list, description="Tools the code may execute, e.g. ['core.web_search', 'mcp.github.*']")
    commands: List[str] = Field(default_factory=list, description="Core commands the code may run, e.g. ['core.create_artifact']")
    agents: List[str] = Field(default_factory=list, description="Agents the code may turn, e.g. ['core.default', 'sales.*']")
    workflows: List[str] = Field(default_factory=list, description="Workflows the code may run")
    credentials: List[str] = Field(default_factory=list, description="Shared tenant credentials the code may read (read-only), e.g. ['github']")
    memory: Literal["none", "read", "read_write"] = Field(default="none", description="The tenant's memory")
    artifacts: Literal["none", "own", "read", "read_write"] = Field(default="none", description="Artifacts; 'own' is what the bundle stored")
    conversations: Literal["none", "own", "read", "read_write"] = Field(default="none", description="Conversations; 'own' is the one the command runs in")
    models: Literal["none", "infer"] = Field(default="none", description="Model inference and streaming")
    events: Union[Literal["none", "publish", "observe", "publish_observe"], BundleEventPermissions, bool] = Field(
        default="none",
        description="Publishing and observing on the tenant's event bus: a level, or a mapping of publish, observe, observe_scope and publishes",
    )
    schedules: Literal["none", "manage"] = Field(default="none", description="Creating schedules (run_as says as whom)")


class BundleSecret(BaseModel):
    """A value an admin sets on the bundle, stored in the bundle's credential space.

    The bundle's code reads it with ``motet.vault.get_credential(name)``
    (``{"value": "..."}``). A required secret that is not set marks the
    bundle "needs setup" and the read raises ``BundleSecretMissing``.
    """

    name: str = Field(..., description="Short name (letters, digits, '_', '.', '-'; no ':'), e.g. 'public_key'")
    description: str = Field(default="", description="What the admin is asked for, e.g. 'Langfuse public key'")
    required: bool = Field(default=False, description="Whether the bundle needs it before its commands can use it")

    model_config = {"extra": "forbid"}


class BundleResources(BaseModel):
    """What a bundle needs to run at all (``motet_sdk.seat_resources`` holds the rules)."""

    min_size: Optional[str] = Field(
        default=None,
        description=(
            "The smallest size class the bundle works in: small, medium, large or xlarge (a tools bundle "
            "medium and up; an mcp or skills bundle up to large). An organization installs it at this class or larger"
        ),
    )
    max_seats: Optional[int] = Field(
        default=None,
        description=(
            "Tools bundles only: how many seats may run the bundle's code at once (default 1, so it never runs "
            "twice). Set it above 1 only when the code keeps no state outside motet.state"
        ),
    )

    model_config = {"extra": "allow"}


class BundleManifest(BaseModel):
    """Schema for a bundle's manifest.yaml (format_version 1)."""

    format_version: str = Field(..., description="Manifest format version, e.g. '1'")
    type: Literal["tools", "skills", "mcp", "app"] = Field(
        ...,
        description=(
            "The bundle's type: tools (commands, tools, event handlers), skills (a set of skills), "
            "mcp (one MCP server) or app (agents, workflows, surfaces, model profiles)"
        ),
    )
    namespace: str = Field(
        ...,
        description=(
            "The namespace every name in the bundle is under (sales.lookup), shared by one publisher's "
            "bundles; the first publish claims it"
        ),
    )
    name: str = Field(..., description="The bundle's name (slug), unique within its publisher")
    version: str = Field(..., description="Semantic version, e.g. '0.1.0'")
    description: str = Field(default="", description="Short description of the bundle")
    run_as: List[str] = Field(
        default_factory=list,
        description=(
            "Service principals the bundle's code may act as: the bundle's name or names under "
            "'<name>/' ('*' matches within a name), e.g. ['app-builder', 'app-builder/*']"
        ),
    )
    depends_on: List[str] = Field(
        default_factory=list,
        description=(
            "Bundles whose commands, tools, agents and workflows this bundle reaches, e.g. ['sales-tools']. "
            "A user's grant travels from this bundle's seat only to a tools bundle named here, and the "
            "runtime lets the code reach another bundle's parts only when it is named here"
        ),
    )
    permissions: Optional[BundlePermissions] = Field(
        default=None,
        description="What the code may reach through MotetContext; absent, it reaches nothing beyond its own parts",
    )
    resources: Optional[BundleResources] = Field(
        default=None,
        description="What the bundle needs to run: its smallest size class and, for a tools bundle, its most seats",
    )
    secrets: List[BundleSecret] = Field(
        default_factory=list,
        description=(
            "Values an admin sets on the bundle (Manage, the install form, the bundle secrets API or "
            "motet bundle secrets), stored in the bundle's credential space"
        ),
    )

    model_config = {"extra": "allow"}


def load_manifest(path: Path) -> BundleManifest:
    """Load and parse manifest.yaml from a bundle directory."""
    import yaml

    manifest_path = path / "manifest.yaml"
    if not manifest_path.exists():
        raise FileNotFoundError(f"manifest.yaml not found in {path}")
    raw = yaml.safe_load(manifest_path.read_text())
    if not raw:
        raise ValueError("manifest.yaml is empty")
    return BundleManifest.model_validate(raw)


def validate_manifest(path: Path) -> Optional[str]:
    """
    Validate manifest at path. Returns None if valid, else an error message
    naming each field (``name: Field required; version: Field required``).
    """
    from pydantic import ValidationError

    try:
        load_manifest(path)
        return None
    except ValidationError as e:
        return "; ".join(
            f"{'.'.join(str(p) for p in err.get('loc') or ()) or '(manifest)'}: {err.get('msg')}" for err in e.errors()
        )
    except Exception as e:
        return str(e)
