"""
Motet - Memory policy: what an organization lets memory keep, per project and agent

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    One policy document per tenant (``catalog.memory_policies``) says
    what memory does in the organization:

    - **Organization switches.** ``memory`` (recall and agent writes) and
      ``extraction`` (background fact extraction after each turn). Either
      set to false at the organization turns it off everywhere in the
      tenant; nothing below turns it back on.
    - **Per project and per agent.** ``projects[project_id]``,
      ``agents[agent_id]`` and ``projects[project_id].agents[agent_id]``
      each may set ``memory``, ``extraction``, ``kinds`` (the fact kinds
      kept), ``retention_days`` and ``search_retention_days`` (days a
      transcript record is kept for conversation search; the platform
      default ``MOTET_MEMORY_SEARCH_RETENTION_DAYS``, 365, when unset; 0
      keeps them). The most specific value wins: a project's agent, then
      the organization's agent entry, then the project, then the
      organization.
    - **The extraction default.** With no policy saying otherwise,
      extraction is on for chat agents (an agent's ``memory_extraction``,
      or a ``selectable`` agent when that is unset) and off for others.
    - **The extraction model** (``extraction_model``: provider, model,
      reasoning effort), called through ``core.model_inference`` with the
      tenant's own provider key when it has one. Default: Claude Haiku 5.5
      at low effort.
    - **The extraction budget** (``extraction_budget_usd_month``): spend on
      extraction and summaries per calendar month (UTC). Unset is no
      separate limit (the tenant's budget still applies); 0 stops it.
    - **Sensitive categories** (``store_sensitive``): the categories the
      organization lets memory keep; by default none, so health,
      financial account, government id and credential values are refused.
      A safety-critical fact (an allergy or intolerance, or a dietary
      restriction kept for a health or religious reason) is never health
      (``SAFETY_EXEMPT_SENSITIVE``): it is kept whatever the policy says
      about health. Diagnoses, conditions and medication stay health.
    - **Summaries** (``summaries``, ``summary_quiet_minutes``): a short
      summary of a conversation after it has been quiet that long
      (default on, 30 minutes).
    - **History size** (``history_tokens``, ``history_tokens_max``) at the
      organization, a project, an agent and a project's agent, the most
      specific set value winning: the default an agent's turn uses when the
      agent sets no ``history_tokens`` of its own, and the ceiling no turn's
      history goes above. Both are in tokens; the model's context window,
      price step and the turn's rails still apply below them. They hold
      whatever the memory switches say: history is the conversation's
      working context, not memory.
    - **Bundle project facts** (``bundle_project_facts``: off, review,
      direct) at the organization, under ``projects[project_id]``,
      ``bundles[bundle]`` and ``projects[project_id].bundles[bundle]``:
      how a bundle with ``memory: project_write`` writes project facts.
      ``review`` (the default) holds each for an admin's approval. The
      organization's ``off`` is final.

    The record is the system of record; a write moves the
    ``memory_policy`` revision and projects the document to
    ``{tenant}:policy:memory`` (read-only for seats), which turns read.
    ``reconcile_memory_policy_projection`` (``imf.catalog.project``)
    rebuilds what Valkey lost.

Dependencies:
    - pydantic: the policy document
    - motet.core.records: the catalog pool, revisions, ``project``, ``reconcile_projection``
    - motet.core.distributed.redis_manager: the portal-aware Valkey client
    - motet.core.types: FactKind, SensitiveCategory, ReasoningEffort

Usage:
    from motet.core.memory.policy import resolve_memory_policy, MemoryPolicyDocument, write_memory_policy

    policy = resolve_memory_policy("acme", project_id="default", agent_id="core.default")
    if policy.extraction:
        ...  # dispatch core.memory_extract

    write_memory_policy("acme", MemoryPolicyDocument(extraction=False), actor="admin@acme")

Notes:
    - A process reads the projection; when it is missing (Valkey lost
      it), a process holding the catalog login reads the record, any other
      the shipping default. A policy that cannot be read is the default.
    - ``retention_days`` is applied when facts are read (the turn's block
      and extraction leave out facts older than it); deleting them is the
      scheduled maintenance's.
    - Extraction spend counters ``{tenant}:budget:memory:{YYYY-MM}`` are
      added to after each extraction or summary call.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple

import structlog
from pydantic import BaseModel, ConfigDict, Field

from motet.core.distributed.tenant_keys import product_key, tenant_key, normalize_tenant_id
from motet.core.records.slot import RecordSlot
from motet.core.types import FactKind, ReasoningEffort, SensitiveCategory

logger = structlog.get_logger(__name__)

FAMILY = "memory_policy"
SENTINEL_KEY = product_key("catalog:projected:memory_policy")
DEFAULT_EXTRACTION_PROVIDER = "anthropic"
DEFAULT_EXTRACTION_MODEL = "claude-haiku-5-5"
DEFAULT_EXTRACTION_EFFORT: ReasoningEffort = "low"
DEFAULT_SUMMARY_QUIET_MINUTES = 30
DEFAULT_SEARCH_RETENTION_DAYS = 365
# The organization's history size settings, in tokens: no smaller than the history budget's floor.
HISTORY_TOKENS_MIN = 2_000
HISTORY_TOKENS_MAX = 2_000_000
# Sensitive categories a safety-critical fact (an allergy, or a dietary restriction kept for a health or
# religious reason) never counts as: the agent must see it, whatever the policy keeps.
SAFETY_EXEMPT_SENSITIVE = frozenset({SensitiveCategory.HEALTH})
SPEND_TTL_SECONDS = 86400 * 70

#: How a bundle's project facts are taken: refused, held for an admin's review, or current at once.
BundleProjectFacts = Literal["off", "review", "direct"]
BUNDLE_FACTS_OFF = "off"
BUNDLE_FACTS_REVIEW = "review"
BUNDLE_FACTS_DIRECT = "direct"
DEFAULT_BUNDLE_PROJECT_FACTS: BundleProjectFacts = BUNDLE_FACTS_REVIEW
_BUNDLE_FACTS_DESCRIPTION = (
    "A bundle's project facts (manifest memory: project_write): off refuses them, review (the default) holds each "
    "for an admin's approval, direct makes them current at once"
)


class MemoryScopePolicy(BaseModel):
    """What memory does in one scope (the organization, a project, an agent). Unset inherits."""

    model_config = ConfigDict(extra="forbid")

    memory: Optional[bool] = Field(
        default=None, description="Recall facts into turns and let agents write them; false turns memory off here",
        json_schema_extra={"example": True},
    )
    extraction: Optional[bool] = Field(
        default=None, description="Extract facts from each turn in the background",
        json_schema_extra={"example": True},
    )
    kinds: Optional[List[FactKind]] = Field(
        default=None, description="Fact kinds agents and extraction keep; unset keeps every kind",
        json_schema_extra={"example": ["preference", "profile", "instruction"]},
    )
    retention_days: Optional[int] = Field(
        default=None, ge=1, le=36500,
        description="Facts older than this many days are no longer used; unset keeps them until forgotten",
        json_schema_extra={"example": 365},
    )
    search_retention_days: Optional[int] = Field(
        default=None, ge=0, le=36500,
        description="Transcript records (conversation search) older than this many days are deleted; "
                    "0 keeps them for the life of the conversation; unset uses the platform default",
        json_schema_extra={"example": 365},
    )
    history_tokens: Optional[int] = Field(
        default=None, ge=HISTORY_TOKENS_MIN, le=HISTORY_TOKENS_MAX,
        description="How much of a conversation's history an agent's model is sent, in tokens, when the agent "
                    "sets none; unset uses the platform default (100,000). The model's own limits still apply",
        json_schema_extra={"example": 60000},
    )
    history_tokens_max: Optional[int] = Field(
        default=None, ge=HISTORY_TOKENS_MIN, le=HISTORY_TOKENS_MAX,
        description="The most history any agent's model is sent, in tokens, whatever the agent or the default "
                    "says; unset is no ceiling beyond the model's limits",
        json_schema_extra={"example": 100000},
    )

    def is_empty(self) -> bool:
        return all(getattr(self, name) is None for name in MemoryScopePolicy.model_fields)


class BundleMemoryPolicy(BaseModel):
    """What one bundle may do with the project's memory. Unset inherits."""

    model_config = ConfigDict(extra="forbid")

    bundle_project_facts: Optional[BundleProjectFacts] = Field(
        default=None, description=_BUNDLE_FACTS_DESCRIPTION, json_schema_extra={"example": "direct"},
    )

    def is_empty(self) -> bool:
        return self.bundle_project_facts is None


class ProjectMemoryPolicy(MemoryScopePolicy):
    """A project's memory policy, with per-agent and per-bundle entries for that project."""

    agents: Dict[str, MemoryScopePolicy] = Field(
        default_factory=dict, description="Per agent (qualified id, e.g. core.default) in this project",
    )
    bundle_project_facts: Optional[BundleProjectFacts] = Field(
        default=None, description=_BUNDLE_FACTS_DESCRIPTION, json_schema_extra={"example": "review"},
    )
    bundles: Dict[str, BundleMemoryPolicy] = Field(
        default_factory=dict, description="Per bundle (its manifest name) in this project",
    )


class ExtractionModel(BaseModel):
    """The model that extracts facts and writes summaries."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(..., description="Model provider", json_schema_extra={"example": "anthropic"})
    model_name: str = Field(..., description="Model id in the registry", json_schema_extra={"example": "claude-haiku-5-5"})
    reasoning_effort: Optional[ReasoningEffort] = Field(
        default=DEFAULT_EXTRACTION_EFFORT, description="Reasoning effort for the call",
        json_schema_extra={"example": "low"},
    )


class MemoryPolicyDocument(MemoryScopePolicy):
    """An organization's memory policy: its own switches, the extraction settings, and overrides."""

    extraction_model: Optional[ExtractionModel] = Field(
        default=None, description="The memory extraction model; unset is Claude Haiku 5.5 at low effort",
    )
    extraction_budget_usd_month: Optional[float] = Field(
        default=None, ge=0,
        description="Spend on extraction and summaries per calendar month (UTC); unset is no separate limit, 0 stops it",
        json_schema_extra={"example": 20.0},
    )
    store_sensitive: Optional[List[SensitiveCategory]] = Field(
        default=None,
        description="Sensitive categories memory may keep; unset keeps none (health, financial account, "
                    "government id and credential values are refused). An allergy or a dietary restriction kept "
                    "for a health or religious reason is a safety fact, never health, and is always kept",
        json_schema_extra={"example": []},
    )
    summaries: Optional[bool] = Field(
        default=None, description="Summarize a conversation after it goes quiet (default on)",
        json_schema_extra={"example": True},
    )
    summary_quiet_minutes: Optional[int] = Field(
        default=None, ge=5, le=1440,
        description="Minutes without a turn before a conversation is summarized (default 30)",
        json_schema_extra={"example": 30},
    )
    bundle_project_facts: Optional[BundleProjectFacts] = Field(
        default=None, description=_BUNDLE_FACTS_DESCRIPTION + "; off here is final for every project and bundle",
        json_schema_extra={"example": "review"},
    )
    projects: Dict[str, ProjectMemoryPolicy] = Field(default_factory=dict, description="Per project id")
    agents: Dict[str, MemoryScopePolicy] = Field(
        default_factory=dict, description="Per agent (qualified id) in every project",
    )
    bundles: Dict[str, BundleMemoryPolicy] = Field(
        default_factory=dict, description="Per bundle (its manifest name) in every project",
    )

    def is_empty(self) -> bool:
        return (super().is_empty() and self.extraction_model is None and self.extraction_budget_usd_month is None
                and self.store_sensitive is None and self.summaries is None and self.summary_quiet_minutes is None
                and self.bundle_project_facts is None and not self.projects and not self.agents
                and not self.bundles)


class ResolvedMemoryPolicy(BaseModel):
    """What memory does for one project and agent, after every layer and default."""

    memory: bool = Field(..., description="Recall and agent writes are on")
    extraction: bool = Field(..., description="Background extraction runs after each turn")
    extraction_reason: str = Field("", description="Why extraction is off, when it is",
                                   json_schema_extra={"example": "organization"})
    kinds: Optional[List[FactKind]] = Field(None, description="Fact kinds kept; none means every kind")
    retention_days: Optional[int] = Field(None, description="Facts older than this are not used")
    search_retention_days: Optional[int] = Field(
        None, description="Transcript records older than this are deleted; None keeps them for the life of the conversation")
    extraction_model: ExtractionModel = Field(..., description="The model extraction and summaries call")
    extraction_budget_usd_month: Optional[float] = Field(None, description="Monthly extraction spend limit")
    store_sensitive: List[SensitiveCategory] = Field(default_factory=list,
                                                    description="Sensitive categories memory may keep")
    summaries: bool = Field(True, description="Quiet conversations are summarized")
    summary_quiet_minutes: int = Field(DEFAULT_SUMMARY_QUIET_MINUTES, description="Quiet minutes before a summary")
    bundle_project_facts: BundleProjectFacts = Field(
        DEFAULT_BUNDLE_PROJECT_FACTS,
        description="How a bundle's project facts are taken here (off, review, direct); off when memory is off",
        json_schema_extra={"example": "review"},
    )
    history_tokens: Optional[int] = Field(
        None, description="History an agent's model is sent, in tokens, when the agent sets none; None is the "
                          "platform default", json_schema_extra={"example": 60000})
    history_tokens_max: Optional[int] = Field(
        None, description="The most history any agent's model is sent here, in tokens; None is no ceiling",
        json_schema_extra={"example": 100000})

    def keeps_sensitive(self, category: SensitiveCategory, *, safety_critical: bool = False) -> bool:
        """True when a fact in ``category`` is kept here; a safety-critical fact is never health."""
        if safety_critical and category in SAFETY_EXEMPT_SENSITIVE:
            return True
        return category in self.store_sensitive

    def keeps_kind(self, kind: Any) -> bool:
        """True when facts of ``kind`` are kept here."""
        if not self.kinds:
            return True
        value = getattr(kind, "value", kind)
        return any(k.value == value for k in self.kinds)


def default_extraction_model() -> ExtractionModel:
    return ExtractionModel(provider=DEFAULT_EXTRACTION_PROVIDER, model_name=DEFAULT_EXTRACTION_MODEL,
                           reasoning_effort=DEFAULT_EXTRACTION_EFFORT)


def resolve_bundle_project_facts(doc: Optional[MemoryPolicyDocument], *, project_id: Optional[str],
                                 bundle_id: Optional[str]) -> BundleProjectFacts:
    """How ``bundle_id``'s project facts are taken in ``project_id``: off, review or direct.

    The organization's ``off`` is final. Otherwise the most specific value
    set: the project's entry for the bundle, the organization's entry for
    it, the project, the organization; ``review`` when nothing is set.
    """
    doc = doc or MemoryPolicyDocument()
    if doc.bundle_project_facts == BUNDLE_FACTS_OFF:
        return BUNDLE_FACTS_OFF
    project = doc.projects.get(str(project_id or "")) if project_id else None
    bundle = str(bundle_id or "")
    layers: List[Optional[str]] = [doc.bundle_project_facts]
    if project is not None:
        layers.append(project.bundle_project_facts)
    if bundle and bundle in doc.bundles:
        layers.append(doc.bundles[bundle].bundle_project_facts)
    if project is not None and bundle and bundle in project.bundles:
        layers.append(project.bundles[bundle].bundle_project_facts)
    for value in reversed(layers):
        if value is not None:
            return value  # type: ignore[return-value]
    return DEFAULT_BUNDLE_PROJECT_FACTS


def resolve(doc: Optional[MemoryPolicyDocument], *, project_id: Optional[str], agent_id: Optional[str],
            agent_extraction_default: bool, bundle_id: Optional[str] = None) -> ResolvedMemoryPolicy:
    """The policy for ``project_id`` and ``agent_id`` from the organization's document (None: the default).

    The organization's ``memory`` or ``extraction`` set to false is
    final. Otherwise each field takes the most specific value set: the
    project's agent entry, the organization's agent entry, the project,
    the organization; extraction with nothing set is
    ``agent_extraction_default`` (on for chat agents).
    ``bundle_project_facts`` is resolved for ``bundle_id`` (the project's
    value without one; ``resolve_bundle_project_facts``) and is ``off``
    where memory is off.
    """
    doc = doc or MemoryPolicyDocument()
    project = doc.projects.get(str(project_id or "")) if project_id else None
    agent = str(agent_id or "")
    layers: List[MemoryScopePolicy] = [doc]
    if project is not None:
        layers.append(project)
    if agent and agent in doc.agents:
        layers.append(doc.agents[agent])
    if project is not None and agent and agent in project.agents:
        layers.append(project.agents[agent])

    def pick(field: str) -> Any:
        for layer in reversed(layers):
            value = getattr(layer, field)
            if value is not None:
                return value
        return None

    memory = False if doc.memory is False else pick("memory") is not False
    extraction_set = pick("extraction")
    if not memory:
        extraction, reason = False, "memory_off"
    elif doc.extraction is False:
        extraction, reason = False, "organization"
    elif extraction_set is None:
        extraction, reason = bool(agent_extraction_default), "" if agent_extraction_default else "agent_default"
    else:
        extraction, reason = bool(extraction_set), "" if extraction_set else "policy"
    if extraction and doc.extraction_budget_usd_month == 0:
        extraction, reason = False, "budget"
    return ResolvedMemoryPolicy(
        memory=memory,
        extraction=extraction,
        extraction_reason=reason,
        kinds=pick("kinds"),
        retention_days=pick("retention_days"),
        search_retention_days=_search_retention(pick("search_retention_days")),
        extraction_model=doc.extraction_model or default_extraction_model(),
        extraction_budget_usd_month=doc.extraction_budget_usd_month,
        store_sensitive=list(doc.store_sensitive or []),
        summaries=memory and doc.summaries is not False,
        summary_quiet_minutes=doc.summary_quiet_minutes or DEFAULT_SUMMARY_QUIET_MINUTES,
        bundle_project_facts=(resolve_bundle_project_facts(doc, project_id=project_id, bundle_id=bundle_id)
                              if memory else BUNDLE_FACTS_OFF),
        history_tokens=pick("history_tokens"),
        history_tokens_max=pick("history_tokens_max"),
    )


def default_search_retention_days() -> int:
    """The platform's transcript record retention (``MOTET_MEMORY_SEARCH_RETENTION_DAYS``, 365; 0 keeps them)."""
    from motet.core.utils.env import env_int

    return max(0, env_int("MOTET_MEMORY_SEARCH_RETENTION_DAYS", DEFAULT_SEARCH_RETENTION_DAYS))


def _search_retention(configured: Optional[int]) -> Optional[int]:
    """Days a transcript record is kept: the policy's value, else the platform default; None when kept for good."""
    days = default_search_retention_days() if configured is None else int(configured)
    return days or None


def agent_extraction_default(agent_config: Any) -> bool:
    """Extraction's default for an agent: its ``memory_extraction``, else on for a chat (``selectable``) agent."""
    if agent_config is None:
        return False
    explicit = getattr(agent_config, "memory_extraction", None)
    if explicit is not None:
        return bool(explicit)
    return bool(getattr(agent_config, "selectable", False))


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


class MemoryPolicyRecord:
    """What the memory policy API and the projection need from the record."""

    def get(self, tenant_id: str) -> Optional[MemoryPolicyDocument]: raise NotImplementedError
    def put(self, tenant_id: str, doc: MemoryPolicyDocument, *, actor: str) -> None: raise NotImplementedError
    def delete(self, tenant_id: str) -> bool: raise NotImplementedError
    def revision(self, tenant_id: str) -> int: raise NotImplementedError
    def revisions(self) -> List[Tuple[str, int]]: raise NotImplementedError


class PostgresMemoryPolicyRecord(MemoryPolicyRecord):
    """``catalog.memory_policies`` through the catalog login."""

    def __init__(self, pool: Any = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> Any:
        from motet.core.records.catalog import catalog_pool

        return self._pool or catalog_pool()

    def get(self, tenant_id: str) -> Optional[MemoryPolicyDocument]:
        def _fn(cur: Any) -> Optional[MemoryPolicyDocument]:
            cur.execute("SELECT policy FROM catalog.memory_policies WHERE tenant_id = %s", (tenant_id,))
            found = cur.fetchone()
            if not found:
                return None
            raw = found[0] if isinstance(found[0], dict) else json.loads(found[0])
            return MemoryPolicyDocument.model_validate(raw)

        return self.pool.run("memory_policy_get", _fn)

    def put(self, tenant_id: str, doc: MemoryPolicyDocument, *, actor: str) -> None:
        from motet.core.records.catalog import bump_revision
        from motet.core.records.postgres import jsonb

        def _fn(cur: Any) -> None:
            with cur.connection.transaction():
                cur.execute(
                    "INSERT INTO catalog.memory_policies (tenant_id, policy, updated_by) VALUES (%s, %s, %s) "
                    "ON CONFLICT (tenant_id) DO UPDATE SET policy = EXCLUDED.policy, "
                    "updated_by = EXCLUDED.updated_by, updated_at = now()",
                    (tenant_id, jsonb(doc.model_dump(mode="json", exclude_none=True)), actor or ""))
                bump_revision(cur, FAMILY, tenant_id)

        self.pool.run("memory_policy_put", _fn)

    def delete(self, tenant_id: str) -> bool:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute("DELETE FROM catalog.memory_policies WHERE tenant_id = %s", (tenant_id,))
                deleted = cur.rowcount > 0
                bump_revision(cur, FAMILY, tenant_id)
                return deleted

        return bool(self.pool.run("memory_policy_delete", _fn))

    def revision(self, tenant_id: str) -> int:
        def _fn(cur: Any) -> int:
            cur.execute("SELECT rev FROM catalog.revisions WHERE family = %s AND owner = %s", (FAMILY, tenant_id))
            found = cur.fetchone()
            return int(found[0]) if found else 0

        return self.pool.run("memory_policy_revision", _fn)

    def revisions(self) -> List[Tuple[str, int]]:
        from motet.core.records.catalog import family_revisions

        return family_revisions(self.pool, FAMILY)


record_slot: RecordSlot[MemoryPolicyRecord] = RecordSlot(PostgresMemoryPolicyRecord)
get_memory_policy_record = record_slot.get


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def policy_key(tenant_id: str) -> str:
    """``{tenant}:policy:memory``: read-only for seats."""
    return tenant_key(tenant_id, "policy:memory")


def revision_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, "policy:memory:rev")


def project_memory_policy(redis: Any, record: MemoryPolicyRecord, tenant_id: str) -> bool:
    """Project a tenant's document at its revision; True when Valkey took it. Never raises."""
    from motet.core.records.cache import ProjectionOp, project

    try:
        revision = record.revision(tenant_id)
        if revision <= 0:
            return False
        doc = record.get(tenant_id) or MemoryPolicyDocument()
        return project(redis, revision_key(tenant_id), revision,
                       [ProjectionOp.hash(policy_key(tenant_id),
                                          {"policy": doc.model_dump_json(exclude_none=True)})])
    except Exception as exc:
        logger.error("memory_policy_projection_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def reconcile_memory_policy_projection(redis: Any, record: MemoryPolicyRecord, *, force: bool = False) -> Dict[str, Any]:
    """Project every tenant's document that Valkey lost or holds behind the record."""
    from motet.core.records.cache import reconcile_projection

    return reconcile_projection(
        redis, label=FAMILY, sentinel_key=SENTINEL_KEY, revisions=record.revisions, revision_key=revision_key,
        rebuild=lambda tenant_id: project_memory_policy(redis, record, tenant_id), force=force,
    )


# ---------------------------------------------------------------------------
# Writes and reads
# ---------------------------------------------------------------------------

AUDIT_POLICY_SET = "api.memory_policy_set"


def _audit(tenant_id: str, actor: str) -> None:
    """One Audit row for a policy change: who, when, whose (the record holds the policy)."""
    import uuid

    from motet.core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": AUDIT_POLICY_SET, "task_id": f"memory_policy:{tenant_id}",
        "tenant_id": tenant_id, "principal_id": actor,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }, strict=True)


def write_memory_policy(tenant_id: str, doc: MemoryPolicyDocument, *, actor: str, redis: Any = None,
                        record: Optional[MemoryPolicyRecord] = None) -> MemoryPolicyDocument:
    """Store ``tenant_id``'s document (an empty one deletes it), audit it and project it; the stored document.

    The Audit row is written first; when it cannot be, nothing is stored (raises).
    """
    rec = record or get_memory_policy_record()
    _audit(tenant_id, actor)
    if doc.is_empty():
        rec.delete(tenant_id)
    else:
        rec.put(tenant_id, doc, actor=actor)
    logger.info("memory_policy_written", tenant_id=tenant_id, actor=actor)
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        target = redis or get_sync_redis_client("memory_policy")
        if not project_memory_policy(target, rec, tenant_id):
            target.delete(policy_key(tenant_id))
    except Exception as exc:
        # The platform's reconcile projects it within its pass.
        logger.error("memory_policy_project_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
    return rec.get(tenant_id) or MemoryPolicyDocument()


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

    return get_portal_redis_client("memory_policy", sync_client=get_sync_redis_client("memory_policy"))


def memory_policy_document(tenant_id: Optional[str]) -> Optional[MemoryPolicyDocument]:
    """The tenant's document: the projection, else the record; None when neither holds one.

    A process without the catalog login (a seat, a Compose worker) reads
    the projection only, so a tenant with no projection has the shipping
    default there. A failed read raises: an outage is never read as "no
    policy", which would turn an organization's memory switch back on.
    """
    from motet.core.records.catalog import CatalogUnavailable
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        return None
    raw = _redis().hget(policy_key(tenant), "policy")
    if raw is not None:
        return MemoryPolicyDocument.model_validate_json(redis_text(raw))
    try:
        return get_memory_policy_record().get(tenant)
    except CatalogUnavailable:
        return None


def agent_policy_key(agent_id: Optional[str]) -> Tuple[Optional[str], Any]:
    """The agent's key in the policy's ``agents`` (its registry id) and its config (None when not loaded here)."""
    if not agent_id:
        return None, None
    from motet.core.agents.registry import get_agent_registry

    registry = get_agent_registry()
    key = registry.resolve_id(agent_id)
    return key, registry.get(key)


def resolve_for_agent(doc: Optional[MemoryPolicyDocument], *, project_id: Optional[str], agent_id: Optional[str],
                      unknown_agent_extracts: bool = False,
                      bundle_id: Optional[str] = None) -> Tuple[Optional[str], ResolvedMemoryPolicy]:
    """``agent_id``'s policy key and what ``doc`` resolves to for it in ``project_id``.

    Extraction's default is the agent's (``agent_extraction_default``);
    for an agent this process does not load it is ``unknown_agent_extracts``.
    ``bundle_id`` resolves ``bundle_project_facts`` for that bundle.
    """
    key, config = agent_policy_key(agent_id)
    default = agent_extraction_default(config) if config is not None else unknown_agent_extracts
    return key, resolve(doc, project_id=project_id, agent_id=key, agent_extraction_default=default,
                        bundle_id=bundle_id)


def resolve_memory_policy(tenant_id: Optional[str], *, project_id: Optional[str],
                          agent_id: Optional[str], bundle_id: Optional[str] = None) -> ResolvedMemoryPolicy:
    """The policy a turn of ``agent_id`` in ``project_id`` runs under. Raises when the policy cannot be read.

    ``bundle_id`` resolves ``bundle_project_facts`` for that bundle.
    """
    return resolve_for_agent(memory_policy_document(tenant_id), project_id=project_id, agent_id=agent_id,
                             bundle_id=bundle_id)[1]


# ---------------------------------------------------------------------------
# Extraction spend
# ---------------------------------------------------------------------------


def spend_key(tenant_id: str, now: Optional[datetime] = None) -> str:
    """``{tenant}:budget:memory:{YYYY-MM}``: extraction and summary spend this month (UTC)."""
    month = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
    return tenant_key(tenant_id, f"budget:memory:{month}")


def extraction_spend(tenant_id: str, *, redis: Any = None) -> float:
    """This month's extraction and summary spend, in USD."""
    from motet.core.utils.redis_decode import redis_text

    raw = (redis or _redis()).get(spend_key(tenant_id))
    try:
        return float(redis_text(raw)) if raw is not None else 0.0
    except ValueError:
        return 0.0


def budget_left(tenant_id: str, policy: ResolvedMemoryPolicy, *, redis: Any = None) -> bool:
    """True while the month's extraction spend is under the policy's limit (always, with no limit)."""
    limit = policy.extraction_budget_usd_month
    if limit is None:
        return True
    return extraction_spend(tenant_id, redis=redis) < float(limit)


def add_extraction_spend(tenant_id: str, cost_usd: float, *, redis: Any = None) -> None:
    """Add one call's cost to the month's extraction spend."""
    if not cost_usd or cost_usd <= 0:
        return
    client = redis or _redis()
    key = spend_key(tenant_id)
    pipe = client.pipeline()
    pipe.incrbyfloat(key, float(cost_usd))
    pipe.expire(key, SPEND_TTL_SECONDS)
    pipe.execute()


__all__ = [
    "BUNDLE_FACTS_DIRECT", "BUNDLE_FACTS_OFF", "BUNDLE_FACTS_REVIEW", "BundleMemoryPolicy", "BundleProjectFacts",
    "DEFAULT_BUNDLE_PROJECT_FACTS", "resolve_bundle_project_facts", "SAFETY_EXEMPT_SENSITIVE",
    "DEFAULT_EXTRACTION_MODEL", "DEFAULT_EXTRACTION_PROVIDER", "DEFAULT_SUMMARY_QUIET_MINUTES", "ExtractionModel",
    "MemoryPolicyDocument", "MemoryPolicyRecord", "MemoryScopePolicy", "PostgresMemoryPolicyRecord",
    "ProjectMemoryPolicy", "ResolvedMemoryPolicy", "add_extraction_spend", "agent_extraction_default",
    "agent_policy_key", "budget_left", "default_extraction_model", "extraction_spend", "get_memory_policy_record",
    "memory_policy_document", "policy_key", "project_memory_policy", "resolve_for_agent",
    "reconcile_memory_policy_projection", "record_slot", "resolve", "resolve_memory_policy", "revision_key",
    "spend_key", "write_memory_policy",
]
