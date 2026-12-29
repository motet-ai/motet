"""
Motet - Bundle Deploy Data Models

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The types the bundle deploy pipeline shares: the size and naming limits,
    ``BundleDeployError``, the ``BundleDeployStatus`` values a deploy reports,
    ``BundleTargeting`` (which workers load a bundle and which tenants and
    projects see it) and the command-data model of every deploy command
    (deploy, hot deploy, upload, validate, publish, undeploy, rollback,
    install, withdraw, propagate).

    The commands themselves live in ``motet.core.bundles.deploy``; the
    helper modules (git fetch, manifest, artifact, registry, catalog,
    convergence) raise ``BundleDeployError`` and read ``BundleTargeting``
    from here, so this module imports nothing else from the pipeline.

Dependencies:
    - pydantic: Field descriptions become the deploy API's OpenAPI schema
    - motet.core.commands.base_command_data: BaseCommandData, the command-data base class
    - motet.core.utils.env: env_int for MOTET_WORKER_HEARTBEAT_STALE_SECS

Usage:
    from motet.core.bundles.deploy_models import (
        BundleDeployError, BundleTargeting, InstallBundleData,
    )

    data = InstallBundleData(bundle_id="sales", bundle_version="3f2a...", tenant_ids=["acme"])
    targeting = BundleTargeting(tenant_ids=["acme"])
    raise BundleDeployError("artifact too large", details={"size": 123})

Notes:
    - ``BundleDeployError.details`` is surfaced into the command's error
      envelope by the command decorator, so callers of ``motet.do()`` see it.
    - ``motet_sdk.bundle_types.manifest_problems`` (reserved names included)
      is checked by manifest validation and by the bundle lint rule.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


from motet.core.commands.base_command_data import BaseCommandData
from motet.core.utils.env import env_int


# ---------------------------------------------------------------------------
# Config constants
# ---------------------------------------------------------------------------

BUNDLE_SIZE_WARN_BYTES: int = 50 * 1024 * 1024   # 50 MB
BUNDLE_SIZE_LIMIT_BYTES: int = 100 * 1024 * 1024  # 100 MB
WORKER_HEARTBEAT_STALE_SECS: int = env_int("MOTET_WORKER_HEARTBEAT_STALE_SECS", 60)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class BundleDeployError(Exception):
    """
    Raised by distributed deploy commands (validate_bundle, publish_bundle, etc.)
    to signal a user-visible failure with optional structured details.

    The decorator's _extract_error_details() method automatically surfaces any
    instance attributes (including `details`) into the ADR-0029 error envelope,
    making them available to callers via motet.do() / _extract_data().

    Args:
        message: Human-readable description of the failure.
        details: Optional dict of structured diagnostic data (e.g. lint_errors).
    """

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.details: Dict[str, Any] = details or {}


# ---------------------------------------------------------------------------
# Enums and data models
# ---------------------------------------------------------------------------


class BundleDeployStatus(str, Enum):
    """Overall deploy status values for a bundle deploy job."""
    PUBLISHING = "publishing"
    PROPAGATING = "propagating"
    COMPLETE = "complete"
    NO_CHANGE = "no_change"
    DEGRADED = "degraded"
    FAILED = "failed"


class BundleTargeting(BaseModel):
    """
    Bundle targeting selector — controls which workers load the bundle
    (worker_ids) and which request contexts can see it (project_ids, tenant_ids).
    """
    worker_ids: List[str] = Field(
        default_factory=list,
        description="Specific worker IDs to target; empty = every worker the tenants allow",
        json_schema_extra={"example": ["agent-worker-1"]},
    )
    project_ids: List[str] = Field(
        default_factory=list,
        description="Bundle artifacts visible only within these project IDs; empty = global",
        json_schema_extra={"example": ["sales", "sales-demo"]},
    )
    tenant_ids: List[str] = Field(
        default_factory=list,
        description="Bundle artifacts visible only for these tenant IDs; empty = all tenants",
        json_schema_extra={"example": []},
    )


class PublisherWorkData(BaseCommandData):
    """Input of a command that works in the registry its ``publisher`` names, so that organization's Valkey wakes for it.

    ``tenant_valkey_sleep.command_tenants`` reads ``works_in_publisher``. A
    command that only takes a version from a publisher (install, rollback)
    or filters by one (undeploy) is not one of these.
    """

    @property
    def works_in_publisher(self) -> bool:
        return True


class DeployBundleData(PublisherWorkData):
    """
    Input data for core.deploy_bundle.

    The bundle_id is NOT supplied by the caller — it is read from the manifest
    'name' field by core.validate_bundle and propagated from there.

    The deployment conversation_id (prefix 'deploy:<uuid>') is passed as the
    command's execution context conversation_id by the API, not as a data field.
    It propagates automatically to all child commands via motet.do() / motet.apply().
    CI/CD callers omit conversation_id (set it to "") — no persona is invoked.
    """

    repo_url: str = Field(..., description="Git repository URL", json_schema_extra={"example": "https://github.com/org/repo"})
    branch: str = Field(
        ...,
        description="Branch, tag, or commit SHA to deploy (prefer tags/SHAs for reproducibility)",
        json_schema_extra={"example": "main"},
    )
    path: str = Field(
        ...,
        description="Path within repo conforming to worker install format",
        json_schema_extra={"example": "extensions/sales"},
    )
    targeting: Optional[BundleTargeting] = Field(
        None,
        description="Worker/project/tenant selector; None = global (all workers, all projects)",
    )
    repo_creds_path: Optional[str] = Field(
        None,
        description="Vault credential key for a private repo (`vault://` prefix optional), read from the caller's own vault: the platform's for a platform admin, the tenant's for its admin or service account (a row the tenant shares, or the asker's own); its `token`, `access_token`, `api_key` or `key` field is the token git sends to an https:// repo_url",
        json_schema_extra={"example": "vault://deploy/github-token"},
    )
    caller_tenant: str = Field(
        default="",
        description="The tenant whose admin or service account asked, set by the deploy API; empty when a platform admin asked. A tenant's repository URL must be a public https address, and its repo credential is read from that tenant's own vault",
        json_schema_extra={"example": "acme"},
    )
    publisher: str = Field(
        default="",
        description="The registry the package is published into: a tenant id, or empty for the platform's",
        json_schema_extra={"example": ""},
    )
    available_to: List[str] = Field(
        default_factory=list,
        description="Tenants that may install the version besides those the targeting names; '*' opens it to every tenant",
        json_schema_extra={"example": ["globex"]},
    )


class HotDeployBundleData(PublisherWorkData):
    """
    Input data for core.hot_deploy_bundle (dev-only local path hot reload).

    This command is intended for local Docker development where workers share a
    mounted bundle source path. It does not publish artifacts or create rollback
    history; the workers copy the tree from the path when they sync.
    """

    bundle_path: str = Field(
        ...,
        description="Shared local filesystem path to bundle root (as seen by workers)",
        json_schema_extra={"example": "/app/motet-sdk/examples/bundles/hello-world"},
    )
    targeting: Optional[BundleTargeting] = Field(
        None,
        description="Worker/project/tenant selector; None = global",
    )
    lint: bool = Field(
        default=False,
        description="Run lint gate before dispatching worker hot reload (default false for speed)",
    )
    publisher: str = Field(
        default="",
        description="The registry the hot install is recorded in: a tenant id, or empty for the platform's",
        json_schema_extra={"example": ""},
    )
    available_to: List[str] = Field(
        default_factory=list,
        description="Tenants that may install the version besides those the targeting names; '*' opens it to every tenant",
        json_schema_extra={"example": []},
    )


class ValidateBundleData(PublisherWorkData):
    """Input data for core.validate_bundle (called by deploy_bundle and validate-only endpoint)."""

    repo_url: str = Field(..., description="Git repository URL")
    branch: str = Field(..., description="Branch, tag, or commit SHA")
    path: str = Field(..., description="Path within repo")
    targeting: Optional[BundleTargeting] = Field(None)
    repo_creds_path: Optional[str] = Field(None, description="Vault credential key for a private repo (`vault://` prefix optional), read from the caller's own vault: the platform's for a platform admin, the tenant's for its admin or service account (a row the tenant shares, or the asker's own); its `token`, `access_token`, `api_key` or `key` field is the token git sends to an https:// repo_url")
    caller_tenant: str = Field(
        default="",
        description="The tenant whose admin or service account asked, set by the deploy API; empty when a platform admin asked. A tenant's repository URL must be a public https address, and its repo credential is read from that tenant's own vault",
        json_schema_extra={"example": "acme"},
    )
    publisher: str = Field(
        default="",
        description="The publisher whose name claim the source is checked against; empty for the platform",
        json_schema_extra={"example": ""},
    )


class McpInstallReview(BaseModel):
    """An organization's review of another publisher's MCP server package, kept on its install."""

    instance: Dict[str, str] = Field(
        default_factory=dict,
        description="Who shares an instance and how long it lives (visibility, lifecycle_duration), never wider "
                    "than the package declares; empty runs it as the package declares",
        json_schema_extra={"example": {"visibility": "user", "lifecycle_duration": "conversation"}})
    tools_off: List[str] = Field(default_factory=list, description="The package's tools the review turned off",
                                 json_schema_extra={"example": ["delete_event"]})


class PublishBundleData(PublisherWorkData):
    """Input data for core.publish_bundle (called internally by deploy_bundle)."""

    bundle_id: str = Field(..., description="Bundle slug (from manifest 'name')")
    bundle_version: str = Field(..., description="Git tree SHA (content fingerprint)")
    bundle_ref: str = Field(..., description="Resolved git commit SHA")
    source_fingerprint: str = Field(..., description="sha256(repo_url + '#' + path)")
    artifact_b64: str = Field(..., description="Base64-encoded tar.gz artifact bytes")
    targeting: Optional[BundleTargeting] = Field(None)
    manifest_version: Optional[str] = Field(None, description="Semver from manifest (display only)")
    catalog: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Bundle content catalog extracted by validate_bundle (commands, tools, workflows, agents, mcp_servers, model_ids)",
    )
    publisher: str = Field(
        default="",
        description="The registry the package version is written into: a tenant id, or empty for the platform's",
        json_schema_extra={"example": ""},
    )
    available_to: List[str] = Field(
        default_factory=list,
        description="Tenants that may install the version besides those the targeting names; '*' opens it to every tenant",
        json_schema_extra={"example": ["globex"]},
    )
    mcp_review: Optional[McpInstallReview] = Field(
        default=None,
        description="An MCP server package's review the named tenants install it with (pinned to this version); "
                    "none keeps what each install had")
    already_published: bool = Field(
        default=False,
        description="The publisher's registry already holds this version and it is only being installed (an install "
                    "or a rollback), so a sleeping publisher is not woken",
        json_schema_extra={"example": False},
    )

    @property
    def works_in_publisher(self) -> bool:
        return not self.already_published


class UndeployBundleData(BaseCommandData):
    """Input data for core.undeploy_bundle."""

    bundle_id: str = Field(..., description="Bundle slug (manifest name)")
    tenant_ids: List[str] = Field(
        default_factory=list,
        description="Uninstall for these tenants only; empty uninstalls for every owner that has the bundle",
        json_schema_extra={"example": ["acme"]},
    )
    publisher: str = Field(
        default="",
        description="Act only on the owners that run this publisher's package under the name; empty acts on every owner",
        json_schema_extra={"example": ""},
    )
    with_dependents: bool = Field(
        default=False,
        description=(
            "Also uninstall, for the same owners, the installed packages that name this one in depends_on, and "
            "those that depend on them; without it such packages refuse the uninstall"
        ),
        json_schema_extra={"example": False},
    )


class RollbackBundleData(BaseCommandData):
    """Input data for core.rollback_bundle."""

    bundle_id: str = Field(..., description="Bundle slug")
    bundle_version: str = Field(..., description="Content version to restore: a stored package version")
    tenant_ids: List[str] = Field(
        default_factory=list,
        description="Roll back for these tenants only; empty rolls back every owner that has the bundle",
        json_schema_extra={"example": ["acme"]},
    )
    publisher: str = Field(
        default="",
        description="The publisher whose package version to restore; empty takes the publisher the owners run",
        json_schema_extra={"example": ""},
    )


class InstallBundleData(BaseCommandData):
    """Input data for core.install_bundle: install a published package version for tenants."""

    bundle_id: str = Field(..., description="Bundle slug")
    bundle_version: str = Field(
        default="",
        description="The content version to install; empty installs the publisher's newest version offered to the tenant",
        json_schema_extra={"example": ""},
    )
    tenant_ids: List[str] = Field(
        ...,
        min_length=1,
        description="The tenants to install it for; each must be one the version is available to",
        json_schema_extra={"example": ["acme"]},
    )
    publisher: str = Field(
        default="",
        description=(
            "The publisher whose package to install; empty takes the one the tenants already run, else the one "
            "publisher that offers the name to them"
        ),
        json_schema_extra={"example": ""},
    )
    mcp_review: Optional[McpInstallReview] = Field(
        default=None,
        description="For an MCP server package: the review it is installed with (pinned to this version); none "
                    "keeps what each install had")
    size_class: Optional[str] = Field(
        default=None,
        description="The size class the package's seats run in: at or above the version's min_size and within the "
                    "plan; none keeps what each install had, empty is the platform's choice",
        json_schema_extra={"example": "large"})
    seat_count: Optional[int] = Field(
        default=None, ge=1,
        description="A tools package's seats: up to its max_seats and the plan's most; none keeps what each install had",
        json_schema_extra={"example": 2})
    with_dependencies: bool = Field(
        default=False,
        description=(
            "Also install, first, the packages its depends_on names that a tenant does not run (and theirs), each "
            "from the same publisher or the one publisher that offers it, at its newest version; without it a "
            "missing dependency refuses the install"
        ),
        json_schema_extra={"example": False})


class BundleSeatsData(BaseCommandData):
    """Input data for core.set_bundle_seats: an organization's size class and seat count for a package it runs."""

    bundle_id: str = Field(..., description="The installed package", json_schema_extra={"example": "acme-crm"})
    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    size_class: str = Field(default="", description="The class its seats run in, at or above the version's "
                            "min_size and within the plan; empty is the platform's choice",
                            json_schema_extra={"example": "large"})
    count: Optional[int] = Field(default=None, ge=1, description="A tools package's seats, up to its max_seats and "
                                 "the plan's most; none is one", json_schema_extra={"example": 2})


class WithdrawBundleData(PublisherWorkData):
    """Input data for core.withdraw_bundle: withdraw a package version from its publisher's registry."""

    bundle_id: str = Field(..., description="Bundle slug")
    bundle_version: str = Field(..., description="The content version to withdraw", json_schema_extra={"example": "a1b2c3"})
    publisher: str = Field(
        default="",
        description="The publisher whose registry holds the version; empty for the platform's",
        json_schema_extra={"example": ""},
    )
    reason: str = Field(
        default="",
        description="Why it is withdrawn (a scanning finding); recorded with the withdrawal and on each running install",
        json_schema_extra={"example": "GHSA-xxxx in a pinned package"},
    )


class PropagateBundleData(BaseCommandData):
    """Input data for core.propagate_bundle (retry failed/skipped workers)."""

    bundle_id: str = Field(..., description="Bundle slug")
    tenant_ids: List[str] = Field(
        default_factory=list,
        description="Reload for these tenants only; empty reloads for every owner that has the bundle",
        json_schema_extra={"example": ["acme"]},
    )


class DeclaredSchedulesData(BaseCommandData):
    """Input data for core.set_declared_schedules: an organization's choices for an app package's declared
    schedules, then its schedules reconciled to them."""

    bundle_id: str = Field(..., description="The installed app package", json_schema_extra={"example": "sales-app"})
    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    project: Optional[str] = Field(default=None, description="The project its declared schedules run in; kept "
                                   "when omitted, default when empty", json_schema_extra={"example": "prod"})
    overrides: Optional[Dict[str, Dict[str, Any]]] = Field(
        default=None,
        description="The organization's changes by schedule name (cron or interval_seconds, timezone, paused), "
                    "replacing the ones it had; kept when omitted",
        json_schema_extra={"example": {"weekly-report": {"cron": "0 8 * * MON", "timezone": "Europe/Paris"}}})


class ImportSkillsData(PublisherWorkData):
    """Input data for core.import_skills_bundle: Agent Skills folders from git or an archive, as a skills bundle."""

    git_url: str = Field(default="", description="The git repository the skills are in (https; or a zip_b64 instead)",
                         json_schema_extra={"example": "https://github.com/anthropics/skills"})
    ref: str = Field(default="", description="The branch or tag to read; the import is pinned to the commit it names",
                     json_schema_extra={"example": "main"})
    path: str = Field(default="", description="A folder in the repository or archive: one skill when it holds a "
                      "SKILL.md, else every skill below it", json_schema_extra={"example": "skills/pdf"})
    repo_creds_path: Optional[str] = Field(default=None, description="Vault credential key for a private repository, "
                                           "read from the caller's own vault", json_schema_extra={"example": "github-token"})
    zip_b64: str = Field(default="", description="Base64-encoded zip archive of skill folders (or a git_url instead)")
    archive_name: str = Field(default="", description="The archive's file name, recorded as its source",
                              json_schema_extra={"example": "skills.zip"})
    name: str = Field(default="", description="The bundle's name; default from the folder, repository or archive",
                      json_schema_extra={"example": "pdf-tools"})
    namespace: str = Field(default="", description="The bundle's namespace; default its name",
                           json_schema_extra={"example": "acme-docs"})
    version: str = Field(default="1.0.0", description="The bundle's version", json_schema_extra={"example": "1.0.0"})
    network: str = Field(default="none", description="What the skills' scripts may reach: none, open, or "
                         "hosts:a.example.com,b.example.com", json_schema_extra={"example": "none"})
    description: str = Field(default="", description="The bundle's description; default names the source")
    preview: bool = Field(default=True, description="Answer what would be published, without publishing")
    source_digest: str = Field(default="", description="To publish: the source_digest the preview answered; a source "
                               "that no longer matches it is refused", json_schema_extra={"example": "4b825dc6..."})
    caller_tenant: str = Field(default="", description="The tenant whose admin or service account asked, set by the "
                               "deploy API; empty when a platform admin asked")
    targeting: Optional[BundleTargeting] = Field(None, description="Worker/project/tenant selector")
    publisher: str = Field(default="", description="The registry the package is published into: a tenant id, or "
                           "empty for the platform's", json_schema_extra={"example": "acme"})
    available_to: List[str] = Field(default_factory=list, description="Tenants that may install the version besides "
                                    "those the targeting names; '*' opens it to every tenant")


class DeployBundleUploadData(PublisherWorkData):
    """Input data for core.deploy_bundle_upload (deploy from uploaded zip)."""

    zip_b64: str = Field(..., description="Base64-encoded zip of the bundle directory (manifest.yaml at root)")
    targeting: Optional[BundleTargeting] = Field(None, description="Worker/project/tenant selector")
    publisher: str = Field(
        default="",
        description="The registry the package is published into: a tenant id, or empty for the platform's",
        json_schema_extra={"example": ""},
    )
    available_to: List[str] = Field(
        default_factory=list,
        description="Tenants that may install the version besides those the targeting names; '*' opens it to every tenant",
        json_schema_extra={"example": []},
    )


class ValidateBundleUploadData(PublisherWorkData):
    """Input data for core.validate_bundle_upload (lint-only for uploaded zip; streams SSE)."""

    zip_b64: str = Field(..., description="Base64-encoded zip of the bundle directory (manifest.yaml at root)")
    publisher: str = Field(
        default="",
        description="The publisher whose name claim the upload is checked against; empty for the platform",
        json_schema_extra={"example": ""},
    )
