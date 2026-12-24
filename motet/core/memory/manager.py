"""
Motet - Memory Manager

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Memory manager for the Motet distributed framework: one store (sealed KV
    rows, mirrored to Postgres) and the tenant's vector index, scoped by
    tenant, project and principal from the verified context. Three layers:
    episodes (a conversation's transcript, tool records and the agent's
    replies), summaries (one per quiet conversation) and facts (long-term
    memory).

    A principal- or global-scope row is a fact: it carries a fact record
    (``MemoryItem.fact``: source, kind, subject, evidence, validity), no
    conversation tag or id (the conversation it came from is its evidence
    and ``metadata["source_conversation_id"]``), and is recalled in any of
    the principal's conversations; a global-scope fact (a project fact) in
    every principal's. A new fact with the same subject supersedes the
    current one (``valid_to``, ``superseded_by``); nothing is deleted.
    Episodes belong to their conversation: they are never indexed into the
    vector store and never returned by long-term recall. Conversation- and
    working-scope rows get a ``conversation:{id}`` tag; ``store_memory``
    files a row under ``metadata["conversation_id"]`` when set (falling
    back to the caller's context id), so a command can write rows onto
    another conversation (e.g. spawn_agents persisting a child's first turn).
    ``conversation_turns_between`` reads a range of a conversation's turns
    by sequence (its turns index), ``conversation_turns_page`` a page of
    them below a sequence; ``earlier_turns_summary`` and
    ``store_earlier_turns_summary`` read and write the one row that
    summarizes the turns its history leaves out
    (``motet.core.conversations.earlier_summary``).

Dependencies:
    - structlog: structured logs for every failure and recall's stats
    - motet.core.types: MemoryItem, MemoryScopeType
    - motet.core.memory.constants: episode types, fact scopes, recall thresholds, turn budget
    - motet.core.memory.facts: fact defaults, labels, the second-person rewrite, the turn's block
    - motet.core.memory.scoping: scope strategies (scope type and scope id)
    - The stack's KV store (RedisStore / InMemoryStore) and vector store

Usage:
    from motet.core.memory.manager import MemoryManager

    manager = MemoryManager(stack)

    # A fact the person stated; a newer one about the same subject supersedes it
    manager.store_memory(content="The user lives in Lisbon", type="fact", long_term=True,
                         scope=MemoryScopeType.PRINCIPAL, source="user_stated", kind="profile",
                         subject="home city", motet_context=motet)   # stored as "You live in Lisbon"

    # Long-term recall across the principal's conversations (current facts);
    # an empty query lists the newest facts
    items = manager.hybrid_retrieve("what do I eat?", limit=5, motet_context=motet)
    newest = manager.hybrid_retrieve("", limit=10, motet_context=motet)

    # The turn's facts: recalled and pinned, under the budget, as one block
    turn = manager.recall_for_turn("where do I live?", motet_context=motet)
    messages = manager.inject_fact_block(messages, turn["block"])

    # Forget the caller's facts
    manager.forget(memory_ids=["mem_123"], motet_context=motet)
    manager.forget(description="my favourite fruit is the persimmon",
                   motet_context=motet)
    manager.forget(description="where I live", subject="home city", motet_context=motet)

    # Admin forget (tenant-admin memories routes only): any principal's facts
    manager.operator_forget(memory_ids=["mem_123", "mem_456"], motet_context=admin)

    # A bundle's project fact (the runtime names the running bundle), and its review
    written = manager.store_bundle_project_fact(content="Our fiscal year starts in April", bundle_id="acme-crm",
                                                kind="knowledge", subject="fiscal year start", motet_context=motet)
    manager.approve_project_fact(written["id"], motet_context=admin)   # or reject_project_fact

Notes:
    - ``store_memory`` builds a fact's record and compares it with the
      owner's current facts (``FACT_SCAN_LIMIT``): the same text is a
      duplicate (nothing new; a trusted source confirms an untrusted one),
      the same subject (unless ``supersede_by_subject`` is False, as
      background extraction passes) or an id in ``supersedes`` is
      superseded after the new row is written, and each superseded row's
      vector fields are refreshed (``refresh_fact_fields``).
      ``conflicts_with`` stores a fact held for the person's review
      (never recalled); ``update_fact(confirm=True)`` makes it current and
      supersedes what it conflicted with
    - ``store_bundle_project_fact`` writes a bundle's project fact (source
      ``bundle``, the bundle on the record): never an instruction or a
      preference, by the organization's ``bundle_project_facts`` policy
      (held for review by default), within the caps per bundle and project, an Audit row
      first. It supersedes only the bundle's own fact on its subject; one
      an admin or another bundle wrote holds the write as a conflict.
      ``forget_bundle_project_facts`` reaches only the bundle's own;
      ``approve_project_fact``, ``reject_project_fact`` and
      ``forget_project_facts_of_bundle`` serve Manage
    - A principal-scope fact is written to the person: ``store_memory``
      turns third- and first-person text around (``as_person_reads``) whoever calls it
      (the agent's tool, extraction, a bundle, the memories API)
    - Tags are the store's own: the tier (``stm``, ``wm``), the writing
      agent (``agent:<id>``) and ``conversation:<id>`` on conversation and
      working rows. Callers pass none; tags stay sealed in the KV row and
      the vector index holds none
    - Vector memory off (no vector store, no ``vector_error`` on the stack)
      stores long-term rows in KV only; vector memory on but broken
      (``vector_error``) raises ``VectorMemoryBroken`` on a long-term write
      (before anything is written), a vector recall, a vector refresh and a
      forget
    - ``recall_for_turn`` applies the organization's memory policy
      (``memory_policy``, ``motet.core.memory.policy``): memory off injects
      nothing; facts of kinds it does not keep, or older than its
      retention, are left out
    - The forget cascade removes the summary sentences that state a
      forgotten fact (``motet.core.memory.summaries``) and deletes a
      summary left empty
    - ``recall_for_turn`` reads the principal's and the project's newest
      facts once, their current trusted pinned facts from the pinned
      indexes (however old; safety-critical first, then explicit pins,
      then automatic ones, newest first within each) and their standing
      instructions from the instruction indexes (first in the block, in
      their own budget), recalls with
      ``hybrid_retrieve`` (the weak-match floor) and selects under ``FACTS_PER_TURN`` /
      ``FACT_TOKENS_PER_TURN`` plus the pinned budget; ``inject_fact_block``
      places the block before the last user message (``cache_volatile``)
    - ``forget`` and ``operator_forget`` cascade to the facts a forgotten
      fact superseded, transitively (``cascaded``); the evidence
      conversation stays
    - ``list_facts``, ``list_project_facts``, ``get_fact``, ``update_fact``
      and ``facts_summary`` serve the memories API (a person's panel,
      Manage's counts without text)
    - ``hybrid_retrieve`` is long-term recall and is never filtered by
      conversation. It reads the principal's own facts and the project's
      (keyword coverage >= ``min_relevance``) and vector hits for the
      principal or the project's facts in the project (cosine similarity
      >= ``min_similarity``), rehydrates every vector hit from KV, drops a
      hit whose row is gone with ``memory_vector_hit_without_row``, and
      returns facts only: never episodes, working rows or other long-term
      rows; superseded facts only with ``current_only=False``. An empty
      query returns the newest facts (no vector search)
    - ``store_memory`` raises when the KV write fails, when a long-term row
      cannot be queued for ``core.memory_vector_index``, and when an episode
      is asked for long-term memory. The command is queued through the
      caller's ``dispatch`` when its identity carries one (the memories
      API, the retention pass), else through the live command context
    - ``clear_conversation_memory`` deletes every row filed under a
      conversation and its vectors.
    - Keyword relevance uses query coverage (head-biased), so long texts
      remain findable and buried single-word hits do not pass
    - ``forget`` deletes vectors before KV rows (targets resolve from KV, so
      a failed vector delete leaves them findable for a retry) and raises on
      any failure
    - ``forget(description=...)`` resolves targets with ``hybrid_retrieve``
      (so it can delete exactly what recall would inject), keeps only the
      caller's own rows, and deletes those within the text model's ``forget_match_margin`` of
      the best match above the forget floors; the result lists them under
      ``forgotten`` with their text
    - ``forget(subject=...)`` decrypts the caller's newest facts' subjects
      and deletes the current facts whose subject ``subjects_match`` names
      (exact first; word containment only when it names one subject); with
      a description that names another value of that subject, only the
      text matches go. Nothing matched: ``candidates`` lists the caller's
      closest current facts (``FORGET_CANDIDATES``) with ids
    - ``recall_for_turn`` on a question about the past (``asks_about_past``)
      also recalls superseded facts and adds the facts the injected ones
      replaced as "previously" lines (``HISTORY_*`` budget); other turns
      get current facts only
    - ``forget`` targets only the caller's rows: an id naming another
      principal's row in the project skips it. An id with no KV row still
      reaches the vector delete, which filters by the caller's principal
    - ``operator_forget`` deletes any principal's rows by id and their
      vectors (vector delete filtered by tenant and project only); the
      tenant-admin memories routes (a person's facts, project facts) are
      its callers
    - ``hybrid_retrieve`` raises when the vector half fails (missing tenant
      index, gateway refusal, dead connection): a failed vector search never
      reads as "no memories"
    - The facts block raises on a fact without content
      (``motet.core.memory.facts.fact_line``)
    - A stored row that does not decrypt raises ``RecordUnreadable`` out of
      every read (``recall_conversation``, ``hybrid_retrieve``, the fact
      reads); it never reads as an empty result. A vector hit whose row is
      absent is still skipped with ``memory_vector_hit_without_row``.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from types import SimpleNamespace

import structlog

from ..security.record_errors import RecordUnreadable
from ..types import (
    FactEvidence,
    FactKind,
    FactRecord,
    FactSensitivity,
    FactSource,
    MemoryItem,
    MemoryScopeType,
    SensitiveCategory,
    serialize_memory_items,
)

logger = structlog.get_logger(__name__)
from .floors import floors
from .constants import (
    FACT_TERM_CANDIDATES,
    BUNDLE_PROJECT_FACT_WRITES_PER_DAY,
    BUNDLE_PROJECT_FACTS_MAX,
    CONVERSATION_SCOPE_TAG_PREFIX,
    EPISODE_MEMORY_TYPES,
    FACT_SCAN_LIMIT,
    FACT_SCOPE_TYPES,
    FACTS_PER_TURN,
    FORGET_CANDIDATES,
    FORGET_MAX_MATCHES,
    FORGET_MIN_KEYWORD_COVERAGE,
    INSTRUCTIONS_READ,
    PINNED_FACTS_READ,
    RECALL_MIN_KEYWORD_RELEVANCE,
    WEAK_MATCH_FACTS_PER_TURN,
)
from motet.core.retrieval.term_index import SURFACE_FACT

from .facts import (
    BUNDLE_PROJECT_FACT_KINDS,
    FACT_ROW_STATES,
    FACT_STATE_CURRENT,
    INSTRUCTION_INDEX,
    PINNED_INDEX,
    InstructionState,
    OwnerIndex,
    as_person_reads,
    asks_about_past,
    pin_order,
    coerce_kind,
    coerce_source,
    fact_state,
    is_fact,
    kind_for_type,
    new_fact_record,
    normalize_entities,
    normalize_subject,
    normalize_text,
    render_fact_block,
    require_fact,
    within_retention,
    select_history,
    select_instructions,
    select_turn_facts,
    subjects_match,
)
from .fusion import QuerySignals, Signals, admit, fused
from .scoping import MemoryScopingStrategy, get_strategy_for_scope
from motet.log_safety import content_shape


def _aware(moment: datetime) -> datetime:
    """``moment`` with UTC when it carries no zone, so stored rows of either kind compare."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _admitted_at_usual_floor(item: MemoryItem) -> bool:
    """Whether recall at the text model's recall floor admits a fact a lower-floor recall returned (its ``recall_signals``)."""
    signals = (item.metadata or {}).get("recall_signals") or {}
    return admit(similarity=signals.get("similarity"),
                 signals=Signals(keyword=float(signals.get("keyword") or 0.0),
                                 entity=float(signals.get("entity") or 0.0)))


# Keyword relevance: query coverage over whole-word tokens, biased toward the
# document head (and metadata.topic) so a word buried in a long text cannot
# pass typical min_relevance floors by itself.
_KEYWORD_WORD_RE = re.compile(r"[a-z0-9']+")
_KEYWORD_STOPWORDS = frozenset(
    {"the", "and", "for", "with", "from", "that", "this", "into", "about", "a", "an", "of", "to", "in", "on", "or"}
)
_KEYWORD_HEAD_CHARS = 400
# Words that never name a fact's value (forget by subject asks whether a
# description names one value of the subject, e.g. "persimmon").
_VALUE_FUNCTION_WORDS = frozenset(
    {"i", "me", "my", "we", "us", "our", "you", "your", "user", "user's", "users", "is", "was", "were", "are",
     "be", "been", "am", "now", "used", "use", "still", "old", "new", "previous", "previously", "before",
     "current", "currently", "where", "what", "which", "who", "when", "how", "as", "at", "by", "it", "its",
     "do", "did", "does", "have", "has", "had", "not", "no", "any", "anymore", "more", "forget", "please",
     "remember", "last", "month", "year", "week", "ago",
     # Verbs that say how a fact holds, not what it holds ("where I live" names
     # the subject of "You live in Boston", not a value of it).
     "live", "lives", "lived", "living", "work", "works", "worked", "working", "like", "likes", "liked",
     "love", "loves", "loved", "prefer", "prefers", "preferred", "move", "moves", "moving", "moved", "go", "goes",
     "going", "went", "drink", "drinks", "drank", "eat", "eats", "ate", "call", "called", "name", "named",
     "stay", "stays", "stayed", "own", "owns", "owned", "drive", "drives", "drove", "study", "studies", "studied"}
)


class VectorMemoryBroken(RuntimeError):
    """Vector memory is on but its store failed to start (``MotetStack.vector_error``).

    Distinct from vector memory turned off, where long-term rows are stored
    in KV only: a broken store would leave every new fact out of semantic
    recall, so long-term writes and recall raise instead.
    """


def is_long_term_row(item: MemoryItem) -> bool:
    """True for a row long-term recall and memory search may return: not a conversation episode."""
    return item.type not in EPISODE_MEMORY_TYPES


class MemoryManager:
    def __init__(self, stack) -> None:
        self._stack = stack

    def _vector_store(self, operation: str) -> Optional[Any]:
        """The stack's vector store; None when vector memory is off.

        Raises ``VectorMemoryBroken`` when vector memory is on but its store
        failed to start (the stack's ``vector_error``).
        """
        vec = getattr(self._stack, "vector", None)
        if vec is not None:
            return vec
        error = getattr(self._stack, "vector_error", None)
        if error:
            logger.error("memory_vector_store_broken", operation=operation, error=error)
            raise VectorMemoryBroken(f"Vector memory is on but its store failed to start: {error}")
        return None

    def _get_motet_context_best_effort(self) -> Optional[Any]:
        """
        Best-effort lookup of the current MotetContext.

        This lets MemoryManager scope Redis-backed memory operations by the live
        tenant/project context during distributed execution (ADR-0027 / ADR-0056).
        """
        try:
            from motet.core.commands.decorator import get_motet_context

            return get_motet_context()
        except Exception:
            return None

    def _resolve_identity_context(
        self,
        *,
        motet_context: Optional[Any],
        operation: str,
    ) -> Any:
        """
        Resolve and validate identity context for memory operations.

        Memory operations must run with explicit identity context to prevent
        implicit fallback to shared stack defaults.
        """
        context = motet_context or self._get_motet_context_best_effort()
        if context is None:
            raise ValueError(
                f"{operation} requires MotetContext with tenant_id, project_id, and principal_id"
            )

        project_id = str(getattr(context, "project_id", "") or "").strip()
        tenant_id = normalize_tenant_id(getattr(context, "tenant_id", ""))
        principal_id = str(getattr(context, "principal_id", "") or "").strip()
        conversation_id = getattr(context, "conversation_id", None)
        agent_id = self._extract_agent_id(context)

        if not project_id or not tenant_id or not principal_id:
            raise ValueError(
                f"{operation} requires non-empty tenant_id, project_id, and principal_id"
            )

        resolved = SimpleNamespace(
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
        )
        # A caller outside a command (the memories API, the retention pass) brings its own dispatcher.
        dispatch = getattr(context, "dispatch", None)
        if callable(dispatch):
            resolved.dispatch = dispatch
        return resolved

    def _scoped_kv_store(self, motet_context: Optional[Any]) -> Any:
        """
        Return a memory KV store scoped to the current project/tenant.

        MotetStack initializes `stack.memory` once at process start (often with config
        defaults). In distributed multi-tenant runs, the live request tenant/project
        can differ. For RedisStore, we create a lightweight scoped view sharing the
        same Redis client + encryption service but using the correct key prefix.
        """
        mem = getattr(self._stack, "memory", None)
        if mem is None or motet_context is None:
            return mem

        # Avoid hard import cycles at module load time.
        try:
            from .redis_store import RedisStore
        except Exception:
            return mem

        # Align with DistributedCommandContext defaults (distributed.py) so worker store/recall
        # use the same namespace when envelope omits tenant_id/project_id.
        project_id = getattr(motet_context, "project_id", None) or "default"
        tenant_id = getattr(motet_context, "tenant_id", None)
        if not tenant_id:
            raise ValueError("tenant_id is required for memory store scope")

        if isinstance(mem, RedisStore):
            # Reuse the already-initialized redis client + encryption service.
            return RedisStore(
                redis_client=getattr(mem, "_r", None),
                project_id=str(project_id),
                tenant_id=str(tenant_id),
                encryption_service=getattr(mem, "_encryption_service", None),
            )

        rebuilt = self._redis_store_for_identity(
            project_id=str(project_id),
            tenant_id=str(tenant_id),
        )
        return rebuilt if rebuilt is not None else mem

    def _redis_store_for_identity(
        self,
        *,
        project_id: str,
        tenant_id: str,
    ) -> Any:
        """Build a RedisStore from process Redis when the stack store is not Redis.

        Workers often have no process tenant on Config, so MotetStack used to
        keep an InMemoryStore. Chat Explorer reload then called
        ``by_conversation`` on that store and returned empty history.
        """
        try:
            from motet.core.config import get_config
            from motet.core.distributed.redis_manager import get_redis_manager
            from .redis_store import RedisStore
        except Exception:
            return None

        cfg = getattr(self._stack, "config", None) or get_config()
        backend = (getattr(cfg, "memory_backend", "inmemory") or "inmemory").strip().lower()
        redis_url = getattr(cfg, "redis_url", None)
        if backend != "redis" or not redis_url:
            return None

        try:
            client = get_redis_manager().get_sync_binary_client("memory_store")
            return RedisStore(
                redis_client=client,
                project_id=project_id,
                tenant_id=tenant_id,
            )
        except Exception as exc:
            logger.warning(
                "memory_scoped_redis_rebuild_failed",
                operation="scoped_kv_store",
                error=str(exc),
                error_type=type(exc).__name__,
            )
            return None

    @staticmethod
    def _memory_agent_scope_mode(cfg: Any) -> str:
        """Return memory agent scope mode: disabled|prefer|strict."""
        mode = str(getattr(cfg, "memory_agent_scope_mode", "prefer") or "prefer").strip().lower()
        if mode not in {"disabled", "prefer", "strict"}:
            return "prefer"
        return mode

    def _resolve_memory_agent_scope_mode(
        self,
        cfg: Any,
        motet_context: Optional[Any] = None,
    ) -> str:
        """
        Resolve agent-scope mode, preferring per-turn metadata over stack config.

        Chat stamps ``memory_agent_scope_mode`` from the API Config into turn
        context/metadata so distributed workers honor the caller's policy even
        when worker boot env differs (integration tests, mixed deployments).
        """
        context = motet_context or self._get_motet_context_best_effort()
        if context is not None:
            for raw in (
                getattr(context, "memory_agent_scope_mode", None),
                (getattr(context, "metadata", None) or {}).get("memory_agent_scope_mode")
                if isinstance(getattr(context, "metadata", None), dict)
                else None,
            ):
                if raw is None:
                    continue
                mode = str(raw).strip().lower()
                if mode in {"disabled", "prefer", "strict"}:
                    return mode
        return self._memory_agent_scope_mode(cfg)

    @staticmethod
    def _memory_agent_tag_prefix(cfg: Any) -> str:
        """Return configured tag prefix used for agent facet tagging."""
        return str(getattr(cfg, "memory_agent_tag_prefix", "agent:") or "agent:").strip() or "agent:"

    @staticmethod
    def _extract_agent_id(context: Any) -> Optional[str]:
        """Best-effort resolve of active agent id from MotetContext-like objects."""
        if context is None:
            return None
        for attr in ("agent_id", "configured_agent_id"):
            raw = getattr(context, attr, None)
            if raw:
                value = str(raw).strip()
                if value:
                    return value
        metadata = getattr(context, "metadata", None)
        if isinstance(metadata, dict):
            for key in ("agent_id", "configured_agent_id", "configured_agent_qualified_id"):
                raw = metadata.get(key)
                if raw:
                    value = str(raw).strip()
                    if value:
                        return value
        return None

    def _apply_agent_scope(
        self,
        *,
        items: List[MemoryItem],
        identity_context: Any,
        cfg: Any,
    ) -> List[MemoryItem]:
        """
        Apply agent-aware retrieval segmentation.

        - disabled: do nothing
        - strict: return only same-agent items
        - prefer: prefer same-agent items, fallback to original list when none match

        Project facts (global-scope facts) are kept in every mode.
        """
        mode = self._resolve_memory_agent_scope_mode(cfg)
        agent_id = str(getattr(identity_context, "agent_id", "") or "").strip()
        if mode == "disabled" or not agent_id:
            return items

        # A project fact belongs to no agent: every agent in the project gets it.
        project_facts = {item.id for item in items if item.scope_type == "global" and is_fact(item)}
        agent_tag = f"{self._memory_agent_tag_prefix(cfg)}{agent_id}"
        same_agent: List[MemoryItem] = []
        for item in items:
            if item.id in project_facts:
                same_agent.append(item)
                continue
            raw_meta = getattr(item, "metadata", None)
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            item_agent = str(meta.get("agent_id", "") or "").strip()
            raw_tags = getattr(item, "tags", None)
            item_tags = set(raw_tags) if isinstance(raw_tags, (list, tuple, set)) else set()
            if (item_agent and item_agent == agent_id) or (agent_tag in item_tags):
                same_agent.append(item)

        if mode == "strict":
            return same_agent
        # prefer: the same agent's rows (with project facts) when it has any
        return same_agent if len(same_agent) > len(project_facts) else items

    def _dispatch_vector_index(self, memory_id: str, motet_context: Optional[Any] = None) -> None:
        """Queue ``core.memory_vector_index`` for a stored row; raise when it cannot be queued.

        A row meant for long-term memory that is never indexed is invisible to
        semantic recall, so a missing command context or a failed dispatch is
        an error, not a skipped step. A ``motet_context`` with its own
        ``dispatch`` (the memories API's) is used before the live command
        context.
        """
        motet = motet_context if hasattr(motet_context, "dispatch") else None
        if motet is None:
            motet = self._get_motet_context_best_effort()
        if motet is None or not hasattr(motet, "dispatch"):
            raise RuntimeError(
                f"Memory {memory_id} needs long-term indexing, but there is no command "
                "context to dispatch core.memory_vector_index"
            )
        from motet.core.commands.builtin.memory import memory_vector_index
        from motet.core.commands.command_data_classes import MemoryVectorIndexData

        try:
            motet.dispatch([(memory_vector_index, MemoryVectorIndexData(memory_id=memory_id))])
        except Exception as e:
            logger.error(
                "memory_vector_index_dispatch_failed",
                memory_id=memory_id,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            raise

    def store_memory(
        self,
        *,
        content: str,
        type: str,
        metadata: Optional[Dict[str, Any]] = None,
        item_id: Optional[str] = None,
        long_term: Optional[bool] = None,
        motet_context: Optional[Any] = None,  # MotetContext - using Any to avoid circular import
        scope: Optional[Union[MemoryScopingStrategy, MemoryScopeType]] = None,
        source: Optional[Union[str, FactSource]] = None,
        kind: Optional[Union[str, FactKind]] = None,
        subject: Optional[str] = None,
        entities: Optional[List[str]] = None,
        confidence: Optional[float] = None,
        pinned: Optional[bool] = None,
        safety_critical: Optional[bool] = None,
        created_by: Optional[str] = None,
        evidence_span: Optional[str] = None,
        valid_from: Optional[datetime] = None,
        supersedes: Optional[List[str]] = None,
        supersede_by_subject: bool = True,
        conflicts_with: Optional[List[str]] = None,
        sensitive_category: Optional[Union[str, SensitiveCategory]] = None,
        bundle_id: Optional[str] = None,
        pending_review: bool = False,
    ) -> Dict[str, Any]:
        """Store one row; a principal- or global-scope row is a fact.

        A fact gets a ``FactRecord``: ``source`` (default ``inferred``),
        ``kind`` (default from ``type``, else knowledge), normalized
        ``subject`` and ``entities``, evidence (the conversation and turn of
        the context, ``evidence_span``), ``confidence``, ``pinned``,
        ``safety_critical`` and ``created_by``. ``pinned=True`` is an
        explicit pin (``pinned_explicitly``); with ``pinned`` unset a
        safety-critical fact (an allergy, or a dietary restriction kept for
        a health or religious reason) is pinned, and so is a profile fact
        from a stated, confirmed or admin source (an automatic pin). Before
        it is written, the owner's current facts in the project are
        compared with it:

        - a current fact with the same text is a duplicate: nothing new is
          written, the result names it (``duplicate_of``), and a trusted
          source upgrades an untrusted one in place;
        - current facts with the same ``subject`` (unless
          ``supersede_by_subject`` is False: background extraction names
          what it replaces), and the ids in ``supersedes``, are superseded
          by the new fact (``valid_to``, ``superseded_by``; the new fact
          lists them in ``supersedes``). Nothing is deleted.
        - ``conflicts_with`` stores the fact held for review: it
          supersedes nothing and is not recalled until the person confirms
          it (``update_fact(confirm=True)``) or forgets it.

        ``sensitive_category`` marks a fact in a sensitive category the
        organization lets memory keep (``sensitivity`` sensitive).
        ``bundle_id`` and ``pending_review`` are a bundle's project fact's
        (``store_bundle_project_fact`` sets them; source ``bundle``). Fact
        fields are ignored for other scopes. A principal-scope fact is
        written to the person: third- and first-person text is turned around
        (``as_person_reads``) whoever writes it (the agent's tool,
        extraction, a bundle, the memories API). Tags are the store's own:
        the tier (``stm``, ``wm``), the writing agent (``agent:<id>``) and,
        for conversation and working rows, ``conversation:<id>``. Returns
        ``id``, ``stored_in`` and, for a fact, ``superseded`` (id and text of
        each), ``duplicate_of`` and ``status`` (``current``, or ``held`` for
        a fact stored with ``conflicts_with``; a duplicate's own status).
        Raises on any write failure, and ``VectorMemoryBroken`` for a
        long-term row while vector memory is on but its store failed to
        start.
        """
        cfg = getattr(self._stack, "config", None)
        stm_tag = getattr(cfg, "memory_short_term_tag", "stm") if cfg else "stm"

        base_tags: List[str] = []

        # Episodes (the agent's replies, transcript rows, tool invocations, raw
        # user messages) belong to their conversation and are never facts.
        if type in EPISODE_MEMORY_TYPES and long_term:
            raise ValueError(
                f"'{type}' rows are conversation episodes; they are never indexed into long-term memory"
            )
        dest_long = bool(long_term)
        if type == "summary":
            dest_long = True if long_term is None else bool(long_term)

        # Build MemoryItem once; tags adjusted per destination
        from uuid import uuid4
        mid = item_id or str(uuid4())

        # Multi-motet/multi-tenant isolation (ADR-0027 / ADR-0090):
        # require explicit identity context, never implicit stack-config fallback.
        identity_context = self._resolve_identity_context(
            motet_context=motet_context,
            operation="store_memory",
        )
        project_id = identity_context.project_id
        tenant_id = identity_context.tenant_id
        principal_id = identity_context.principal_id
        conversation_id = identity_context.conversation_id

        # Explicit metadata conversation_id wins over the caller's context so a
        # command can write rows onto another conversation (e.g. spawn_agents
        # persisting a child's turn from the parent's tool context). The item
        # is indexed and tagged under this id — using the context id here
        # would file the row on the wrong conversation.
        meta = dict(metadata or {})
        if getattr(identity_context, "agent_id", None):
            meta.setdefault("agent_id", identity_context.agent_id)
        meta_conversation_id = str(meta.get("conversation_id") or "").strip()
        if meta_conversation_id:
            conversation_id = meta_conversation_id

        if getattr(identity_context, "agent_id", None):
            agent_tag = f"{self._memory_agent_tag_prefix(cfg)}{identity_context.agent_id}"
            if agent_tag not in base_tags:
                base_tags.append(agent_tag)

        # Scope (ADR-0027 Phase 2): without a strategy a row is conversation scope.
        scope_type_str = "conversation"
        scope_id = conversation_id
        if scope:
            strategy = get_strategy_for_scope(scope) if isinstance(scope, MemoryScopeType) else scope
            scope_type_str = strategy.determine_scope(identity_context, content, meta).value
            scope_id = strategy.generate_scope_id(identity_context)

        if scope_type_str in FACT_SCOPE_TYPES:
            # A fact about the person or the project outlives the conversation
            # it was learned in: no conversation tag or id (so recall and
            # conversation deletes never scope it to one), only provenance.
            meta.pop("conversation_id", None)
            if conversation_id:
                meta.setdefault("source_conversation_id", conversation_id)
            conversation_id = None
            base_tags = [t for t in base_tags if not t.startswith(CONVERSATION_SCOPE_TAG_PREFIX)]
        elif conversation_id:
            # recall / forget / retag find conversation rows by this tag.
            conv_tag = f"{CONVERSATION_SCOPE_TAG_PREFIX}{conversation_id}"
            if conv_tag not in base_tags:
                base_tags.append(conv_tag)

        fact_record: Optional[FactRecord] = None
        if scope_type_str in FACT_SCOPE_TYPES and type not in EPISODE_MEMORY_TYPES:
            if scope_type_str == MemoryScopeType.PRINCIPAL.value:
                # The person reads their facts in their memory panel: "You live in Lisbon".
                content = as_person_reads(content)
            fact_record = new_fact_record(
                source=coerce_source(source, default=FactSource.INFERRED),
                kind=kind if kind else kind_for_type(type),
                subject=subject,
                entities=entities,
                evidence=FactEvidence(
                    conversation_id=meta.get("source_conversation_id") or None,
                    turn_id=str(getattr(motet_context or self._get_motet_context_best_effort(), "task_id", "") or "")
                    or None,
                    span=(str(evidence_span).strip()[:500] or None) if evidence_span else None,
                ),
                confidence=confidence,
                created_by=created_by or "motet.memory",
                pinned=pinned,
                valid_from=valid_from,
                safety_critical=bool(safety_critical),
            )
            if conflicts_with:
                fact_record.conflicts_with = [str(i) for i in conflicts_with if i]
                fact_record.pinned = False
            if bundle_id:
                fact_record.bundle_id = str(bundle_id)
            if pending_review:
                fact_record.pending_review = True
                fact_record.pinned = False
            if sensitive_category:
                fact_record.sensitive_category = SensitiveCategory(getattr(sensitive_category, "value",
                                                                           sensitive_category))
                fact_record.sensitivity = FactSensitivity.SENSITIVE

        item = MemoryItem(
            id=mid,
            type=type,
            content=content,
            tags=list(base_tags),
            metadata=meta,
            # Multi-motet/multi-tenant isolation (ADR-0027)
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            conversation_id=conversation_id,
            scope_type=scope_type_str,
            scope_id=scope_id,
            fact=fact_record,
        )

        kv_store = self._scoped_kv_store(identity_context)
        if kv_store is None:
            raise RuntimeError("Memory store not available")
        # Before any write: a broken vector store refuses a long-term row
        # rather than leaving a fact in KV that semantic recall never finds.
        vector_store = self._vector_store("store_memory") if dest_long else None
        if stm_tag not in item.tags:
            item.tags.append(stm_tag)

        to_supersede: List[MemoryItem] = []
        if fact_record is not None:
            owned = self._owner_facts(kv_store, item)
            duplicate = next(
                (f for f in owned if f.id != item.id and f.fact is not None and f.fact.current
                 and normalize_text(f.content) == normalize_text(content)),
                None,
            )
            if duplicate is not None:
                kept = self._keep_duplicate(kv_store, duplicate, fact_record, identity_context)
                named = [f for f in owned if f.id in set(supersedes or []) and f.id != duplicate.id
                         and f.fact is not None and f.fact.current]
                if named:
                    self._mark_superseded(kv_store, named, by=duplicate, identity_context=identity_context)
                    kept["superseded"] = [{"id": f.id, "content": f.content} for f in named]
                return kept
            wanted = set(supersedes or [])
            by_subject = supersede_by_subject and not fact_record.conflicts_with
            for old in owned:
                if old.id == item.id or old.fact is None or not (old.fact.current or old.fact.held):
                    continue
                if old.id in wanted or (by_subject and old.fact.current and fact_record.subject
                                        and old.fact.subject == fact_record.subject):
                    to_supersede.append(old)
            fact_record.supersedes = [old.id for old in to_supersede]
        try:
            kv_store.upsert(item)
        except Exception as e:
            logger.error(
                "memory_kv_store_write_failed",
                operation="store_memory",
                memory_id=item.id,
                memory_type=type,
                tenant_id=tenant_id,
                error=str(e),
                error_type=e.__class__.__name__,
                exc_info=True,
            )
            raise
        stored_in: List[str] = ["memory"]

        # Long-term: vector indexing is async via memory_vector_index (ADR-0092)
        if dest_long:
            if vector_store is None:
                # Vector memory is off in this deployment: the row is a KV row
                # only, and the result says so (no "vector_pending").
                logger.warning(
                    "memory_long_term_without_vector_store",
                    memory_id=item.id,
                    tenant_id=tenant_id,
                )
            else:
                self._dispatch_vector_index(item.id, motet_context)
                stored_in.append("vector_pending")

        result: Dict[str, Any] = {"id": item.id, "stored_in": stored_in}
        if fact_record is not None:
            if to_supersede:
                self._mark_superseded(kv_store, to_supersede, by=item, identity_context=identity_context)
            result["superseded"] = [{"id": old.id, "content": old.content} for old in to_supersede]
            result["duplicate_of"] = None
            result["status"] = fact_state(fact_record)
        return result

    def _owner_facts(self, mem: Any, item: MemoryItem) -> List[MemoryItem]:
        """The facts ``item`` is compared with: the principal's (principal scope) or the project's (global)."""
        if item.scope_type == "global":
            rows = mem.project_facts(limit=FACT_SCAN_LIMIT)
        else:
            rows = [r for r in mem.principal_facts(item.principal_id, limit=FACT_SCAN_LIMIT)
                    if r.scope_type == item.scope_type]
        return [r for r in rows if r.fact is not None]

    def _keep_duplicate(
        self, mem: Any, existing: MemoryItem, incoming: FactRecord, identity_context: Any
    ) -> Dict[str, Any]:
        """A write of a fact that is already current: keep the existing row, upgrading an untrusted source.

        A write that pins it explicitly or marks it safety-critical pins the
        existing row too; a duplicate never unpins, and its automatic pin
        never overrides an unpin.
        """
        record = existing.fact
        changed = False
        if record is not None and incoming.trusted and not record.trusted:
            record.source = incoming.source
            record.confidence = max(record.confidence, incoming.confidence)
            changed = True
        if record is not None and incoming.safety_critical and not record.safety_critical:
            record.safety_critical = True
            changed = True
        if record is not None and (incoming.pinned_explicitly or incoming.safety_critical) and not record.pinned:
            record.pinned = True
            changed = True
        if record is not None and incoming.pinned_explicitly and not record.pinned_explicitly:
            record.pinned_explicitly = True
            changed = True
        if changed:
            record.updated_at = datetime.now(timezone.utc)
            mem.upsert(existing)
            self._refresh_vectors([existing], identity_context)
        logger.info("memory_fact_duplicate", memory_id=existing.id, tenant_id=identity_context.tenant_id,
                    project_id=identity_context.project_id)
        return {"id": existing.id, "stored_in": ["memory"], "superseded": [], "duplicate_of": existing.id,
                "status": fact_state(existing.fact)}

    def _mark_superseded(
        self, mem: Any, olds: List[MemoryItem], *, by: MemoryItem, identity_context: Any
    ) -> None:
        """End each fact in ``olds`` (``valid_to``, ``superseded_by``) and refresh its vector row; raise on failure."""
        now = datetime.now(timezone.utc)
        for old in olds:
            if old.fact is None:
                continue
            old.fact.valid_to = now
            old.fact.superseded_by = by.id
            old.fact.updated_at = now
            try:
                mem.upsert(old)
            except Exception as e:
                logger.error("memory_fact_supersede_failed", memory_id=old.id, superseded_by=by.id,
                             tenant_id=identity_context.tenant_id, error=str(e),
                             error_type=type(e).__name__, exc_info=True)
                raise
        logger.info("memory_fact_superseded", superseded=[o.id for o in olds], superseded_by=by.id,
                    tenant_id=identity_context.tenant_id, project_id=identity_context.project_id)
        self._refresh_vectors(olds, identity_context)

    def _refresh_vectors(self, items: List[MemoryItem], identity_context: Any) -> int:
        """Rewrite the fact fields of ``items``' vector rows; raise when the vector store fails."""
        vec = self._vector_store("refresh_fact_fields")
        if vec is None or not items:
            return 0
        try:
            return int(vec.refresh_fact_fields(items, tenant_id=identity_context.tenant_id,
                                               project_id=identity_context.project_id) or 0)
        except Exception as e:
            logger.error("memory_fact_vector_refresh_failed", tenant_id=identity_context.tenant_id,
                         count=len(items), error=str(e), error_type=type(e).__name__, exc_info=True)
            raise

    def recall_conversation(
        self,
        *,
        conversation_id: str,
        limit: int = 10,
        types: Optional[List[str]] = None,
        motet_context: Optional[Any] = None,  # Optional override, auto-retrieved if not provided
    ) -> List[MemoryItem]:
        """
        Recall memories scoped to a specific conversation (ADR-0027 Phase 2).
        
        Uses indexed O(k) retrieval via RedisStore.by_conversation() where k is the
        number of items in the conversation, instead of O(n) scan of all memories.
        
        Args:
            conversation_id: Conversation ID to filter by
            limit: Maximum number of memories to return
            types: Optional list of memory types to filter
            motet_context: Optional MotetContext override (auto-retrieved if not provided)
            
        Returns:
            List of MemoryItem scoped to the conversation
        """
        identity_context = self._resolve_identity_context(
            motet_context=motet_context,
            operation="recall_conversation",
        )
        mem = self._scoped_kv_store(identity_context)
        if not mem:
            return []
        
        items: List[MemoryItem] = []
        try:
            # Efficient indexed retrieval - O(k) where k = items in conversation
            items = mem.by_conversation(
                conversation_id=conversation_id,
                limit=limit,
                types=types
            )
            # Filter by scope_type (the index doesn't filter by scope_type)
            items = [
                m for m in items 
                if getattr(m, "scope_type", None) == MemoryScopeType.CONVERSATION.value
            ]
        except RecordUnreadable:
            raise
        except Exception as e:
            logger.warning(
                "memory_recall_conversation_indexed_failed",
                operation="recall_conversation",
                conversation_id=conversation_id,
                error=str(e),
            )
        
        # Sort by creation time (most recent first)
        # Note: by_conversation already returns sorted by timestamp, but we ensure consistency
        try:
            items.sort(key=lambda m: getattr(m, "created_at", None) or 0, reverse=True)
        except Exception as e:
            logger.warning(
                "memory_recall_sort_failed",
                operation="recall_conversation",
                error=str(e),
            )
        
        return items[:limit]

    def conversation_turns_between(self, *, conversation_id: str, first: int, last: int,
                                   motet_context: Optional[Any] = None) -> List[MemoryItem]:
        """The conversation's transcript rows with sequence ``first`` to ``last``, oldest first. One range read."""
        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="conversation_turns_between")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available for the conversation's turns")
        return [m for m in mem.turns_between(conversation_id, first, last)
                if getattr(m, "scope_type", None) == MemoryScopeType.CONVERSATION.value]

    def conversation_turns_page(self, *, conversation_id: str, before: Optional[int], count: int,
                                motet_context: Optional[Any] = None) -> Tuple[List[MemoryItem], bool]:
        """The newest ``count`` transcript rows below sequence ``before`` (all when None), oldest first, and whether
        older rows remain. One range read of the turns index."""
        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="conversation_turns_page")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available for the conversation's turns")
        rows, more = mem.turns_page(conversation_id, before, count)
        return [m for m in rows if getattr(m, "scope_type", None) == MemoryScopeType.CONVERSATION.value], more

    def earlier_turns_summary(self, conversation_id: str, *,
                              motet_context: Optional[Any] = None) -> Optional[Any]:
        """The stored summary of the conversation's turns left out of its history (``EarlierSummary``), or None."""
        from motet.core.conversations.earlier_summary import read_earlier_summary

        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="earlier_turns_summary")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available for the earlier turns' summary")
        return read_earlier_summary(mem, conversation_id)

    def store_earlier_turns_summary(self, conversation_id: str, summary: Any, *,
                                    motet_context: Optional[Any] = None) -> None:
        """Write the summary of the conversation's turns left out of its history (replaces the stored one)."""
        from motet.core.conversations.earlier_summary import earlier_summary_row

        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="store_earlier_turns_summary")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available for the earlier turns' summary")
        mem.upsert(earlier_summary_row(identity_context, conversation_id, summary))

    @staticmethod
    def _own_or_absent_ids(mem: Any, memory_ids: List[str], *, principal_id: str) -> List[str]:
        """``memory_ids`` without the rows of other principals.

        An id with no row stays: ``forget`` still removes its vector, and the
        vector store filters that delete by principal itself. A row that does
        not decrypt raises ``RecordUnreadable`` (its owner cannot be read).
        """
        kept: List[str] = []
        for mid in dict.fromkeys(memory_ids):
            item = mem.get(mid)
            if item is None or item.principal_id == principal_id:
                kept.append(mid)
        return kept

    def _match_facts_to_forget(
        self,
        description: Optional[str],
        *,
        subject: Optional[str] = None,
        identity_context: Any,
        motet_context: Optional[Any],
    ) -> tuple[List[MemoryItem], List[MemoryItem]]:
        """The caller's facts that ``description`` and ``subject`` name, and the closest others.

        Returns ``(matched, candidates)``. ``matched`` is what to delete,
        best first:

        - by text: candidates are ``hybrid_retrieve(description)`` (the
          principal's own facts in this tenant and project, superseded
          ones included, never filtered by conversation), narrowed to rows
          the principal owns. A candidate's score is its cosine similarity
          when vector search found it, else its keyword coverage. It is
          kept when the score clears its floor (the text model's ``forget_min_similarity`` /
          ``FORGET_MIN_KEYWORD_COVERAGE``) and is within
          the text model's ``forget_match_margin`` of the best score, so a sibling fact ("my
          favourite fruit is mango" next to "... is the persimmon") stays.
          Kept rows carry ``metadata["forget_score"]``.
        - by subject: the caller's current facts whose subject
          ``subjects_match`` ``subject``, decrypted from KV (subjects are
          never indexed). An exact subject wins over word containment;
          containment that names more than one stored subject is ambiguous
          and matches nothing. When a text match has a matched subject (or
          replaced a fact that does), the description names one value of
          that subject, and the subject's other current facts stay.
          Rows carry ``metadata["forget_match"] = "subject"``.

        ``candidates`` is empty unless nothing matched: then it is the
        caller's closest current facts (at most ``FORGET_CANDIDATES``, by
        score; subject-ambiguous facts first) so the caller can pick one by
        id.
        """
        query = description or subject or ""
        retrieved = self.hybrid_retrieve(
            query,
            limit=FORGET_MAX_MATCHES,
            min_similarity=0.0,
            motet_context=motet_context or identity_context,
            current_only=False,
            with_project_facts=False,
        )
        own = [item for item in retrieved
               if item.principal_id == identity_context.principal_id and item.scope_type == "principal"]
        scored: List[tuple[MemoryItem, float]] = []
        ranked: List[tuple[MemoryItem, float]] = []
        for item in own:
            meta = item.metadata or {}
            if meta.get("search_score") is not None:
                score = float(meta["search_score"])
                floor = floors().forget_min_similarity
            else:
                score = self._calculate_keyword_relevance(query, item.content or "", metadata=meta)
                floor = FORGET_MIN_KEYWORD_COVERAGE
            ranked.append((item, score))
            if description and score >= floor:
                scored.append((item, score))
        matched: List[MemoryItem] = []
        if scored:
            best = max(score for _, score in scored)
            for item, score in sorted(scored, key=lambda pair: pair[1], reverse=True):
                if score >= best - floors().forget_match_margin:
                    item.metadata = dict(item.metadata or {})
                    item.metadata["forget_score"] = score
                    item.metadata["forget_match"] = "text"
                    matched.append(item)

        ambiguous: List[MemoryItem] = []
        if subject:
            by_subject, ambiguous = self._facts_by_subject(subject, identity_context=identity_context)
            if by_subject:
                pinpointed = bool(description) and self._names_another_value(description, matched, by_subject)
                matched_ids = {m.id for m in matched}
                for item in by_subject:
                    if item.id in matched_ids or pinpointed:
                        continue
                    item.metadata = dict(item.metadata or {})
                    item.metadata["forget_match"] = "subject"
                    matched.append(item)
        if matched:
            return matched, []

        candidates: List[MemoryItem] = []
        seen: Set[str] = set()
        current = [(item, score) for item, score in ranked if item.fact is not None and item.fact.current]
        for item, score in [*((a, None) for a in ambiguous),
                            *sorted(current, key=lambda pair: pair[1], reverse=True)]:
            if item.id in seen or len(candidates) >= FORGET_CANDIDATES:
                continue
            seen.add(item.id)
            item.metadata = dict(item.metadata or {})
            if score is not None:
                item.metadata["forget_score"] = score
            candidates.append(item)
        return [], candidates

    def _names_another_value(
        self, description: str, matched: List[MemoryItem], by_subject: List[MemoryItem]
    ) -> bool:
        """True when ``description`` names a value of the subject other than its current one.

        A text match with the subject names a value when the description
        shares a content word with it that neither the subject nor its
        current facts contain ("persimmon" in "my favourite fruit was the
        persimmon" when mango is current). "where I live" shares only a
        verb with "You live in Boston" (verbs like live, work and prefer are
        not values), so it names the subject, not a value.
        """
        named = {f.fact.subject for f in by_subject if f.fact is not None}
        known = set().union(*(self._tokenize_relevance_words(f.content or "") for f in by_subject))
        for subject in named:
            known |= self._tokenize_relevance_words(subject or "")
        wanted = self._tokenize_relevance_words(description) - _VALUE_FUNCTION_WORDS - known
        return any(
            m.fact is not None and m.fact.subject in named
            and wanted & self._tokenize_relevance_words(m.content or "")
            for m in matched
        )

    def _facts_by_subject(
        self, subject: str, *, identity_context: Any
    ) -> tuple[List[MemoryItem], List[MemoryItem]]:
        """The caller's current facts ``subject`` names, and those it names ambiguously.

        Reads the principal's newest facts (``FACT_SCAN_LIMIT``) and decrypts
        their subjects. Facts whose subject equals ``subject`` (normalized)
        match. Otherwise facts whose subject's words contain ``subject``'s,
        or the reverse, match when they share one subject; several subjects
        are returned as ambiguous instead.
        """
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available for forget")
        wanted = normalize_subject(subject)
        rows = [r for r in mem.principal_facts(identity_context.principal_id, limit=FACT_SCAN_LIMIT)
                if r.scope_type == "principal" and r.principal_id == identity_context.principal_id
                and r.fact is not None and r.fact.current and r.fact.subject]
        exact = [r for r in rows if r.fact.subject == wanted]  # type: ignore[union-attr]
        if exact:
            return exact, []
        near = [r for r in rows if subjects_match(wanted, r.fact.subject)]  # type: ignore[union-attr]
        if len({r.fact.subject for r in near}) == 1:  # type: ignore[union-attr]
            return near, []
        return [], near

    def forget(
        self,
        *,
        memory_ids: Optional[List[str]] = None,
        description: Optional[str] = None,
        subject: Optional[str] = None,
        motet_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Delete the caller's targeted memories from the vector index, then from KV.

        Selectors: ``memory_ids``; or ``description`` and/or ``subject``,
        which delete the caller's own long-term facts that match the
        description by meaning or the subject by name (see
        ``_match_facts_to_forget``). The rows a selector deleted are under
        ``forgotten`` (id, content, subject, and ``match`` for a description
        or subject), the older facts they superseded under ``cascaded`` (id,
        content). When a description or subject matches nothing,
        ``candidates`` holds the caller's closest current facts as whole
        serialized rows (``metadata.forget_score``), best first. Empty
        selectors are a no-op.

        Only the caller's own rows are targets: an id that names another
        principal's row in the project skips it. Deleting other principals'
        rows is ``operator_forget``.

        Targets resolve from KV, so vectors go first: a vector failure raises
        with every KV row still present and a retry finds the same targets.
        A KV delete failure raises after the vectors are gone; a retry counts
        those vectors as already deleted and removes the remaining rows.

        Raises ``ValueError`` when ``description`` or ``subject`` is blank
        or combined with another selector.
        """
        for name, value in (("description", description), ("subject", subject)):
            if value is not None and not value.strip():
                raise ValueError(f"{name} must not be empty")
        description = description.strip() if description is not None else None
        subject = subject.strip() if subject is not None else None
        by_fact = bool(description or subject)
        if by_fact and memory_ids:
            raise ValueError("description and subject cannot be combined with memory_ids")
        identity_context = self._resolve_identity_context(
            motet_context=motet_context,
            operation="forget",
        )
        mem = self._scoped_kv_store(identity_context)
        if not mem:
            return {"deleted": 0, "ids": [], "vector_deleted": 0}

        matched: List[MemoryItem] = []
        candidates: List[MemoryItem] = []
        if by_fact:
            matched, candidates = self._match_facts_to_forget(
                description,
                subject=subject,
                identity_context=identity_context,
                motet_context=motet_context,
            )
            target_ids = [item.id for item in matched]
        else:
            target_ids = self._own_or_absent_ids(mem, list(memory_ids or []),
                                                 principal_id=identity_context.principal_id)
            skipped = len(set(memory_ids or [])) - len(target_ids)
            if skipped:
                logger.info("memory_targets_of_other_principals_skipped", operation="forget",
                            principal_id=identity_context.principal_id, skipped=skipped)
            matched = [row for row in mem.get_many(target_ids) if row is not None] if target_ids else []
        cascaded = self._cascade_superseded(mem, target_ids, principal_id=identity_context.principal_id)
        result = self._delete_targets(
            mem,
            identity_context,
            target_ids + [row.id for row in cascaded],
            vector_principal_id=identity_context.principal_id,
            operation="forget",
        )
        # Every matched row was read just now and a failed delete raises, so each one is gone
        # (``ids`` is capped at 50 for the API and cannot be the test).
        result["forgotten"] = [
            {
                "id": item.id,
                "content": item.content,
                "subject": item.fact.subject if item.fact else None,
                **({"match": item.metadata.get("forget_match", "text")} if by_fact else {}),
            }
            for item in matched
        ]
        result["cascaded"] = [{"id": row.id, "content": row.content} for row in cascaded]
        if by_fact:
            # Whole rows (with ``metadata.forget_score``): the caller shows them as facts it can forget by id.
            result["candidates"] = serialize_memory_items(candidates)
            logger.info(
                "memory_forget_by_description",
                operation="forget",
                tenant_id=identity_context.tenant_id,
                project_id=identity_context.project_id,
                principal_id=identity_context.principal_id,
                description_len=len(description or ""),
                by_subject=bool(subject),
                matched=len(matched),
                matched_by_subject=sum(1 for m in matched if m.metadata.get("forget_match") == "subject"),
                candidates=len(candidates),
                deleted=int(result.get("deleted") or 0),
                vector_deleted=int(result.get("vector_deleted") or 0),
            )
        return result

    # --- Facts for the memories API (Chat Explorer's panel, Manage's governance view) ---

    def list_facts(
        self,
        *,
        motet_context: Optional[Any] = None,
        include_superseded: bool = True,
        principal_id: Optional[str] = None,
        limit: int = FACT_SCAN_LIMIT,
    ) -> List[MemoryItem]:
        """A principal's facts in the project, newest first (the caller's unless ``principal_id``).

        ``principal_id`` other than the caller's is for the memories API's
        admin routes, which authorize it; agents and bundles never pass it.
        """
        identity_context = self._resolve_identity_context(motet_context=motet_context, operation="list_facts")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        owner = principal_id or identity_context.principal_id
        rows = [r for r in mem.principal_facts(owner, limit=limit) if r.scope_type == "principal" and is_fact(r)]
        if not include_superseded:
            rows = [r for r in rows if r.fact.current]  # type: ignore[union-attr]
        return rows

    def list_project_facts(self, *, motet_context: Optional[Any] = None, include_superseded: bool = True,
                           limit: int = FACT_SCAN_LIMIT) -> List[MemoryItem]:
        """The project's facts (global scope, written by admins), newest first."""
        identity_context = self._resolve_identity_context(motet_context=motet_context, operation="list_project_facts")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        rows = [r for r in mem.project_facts(limit=limit) if is_fact(r)]
        if not include_superseded:
            rows = [r for r in rows if r.fact.current]  # type: ignore[union-attr]
        return rows

    def get_fact(self, fact_id: str, *, motet_context: Optional[Any] = None,
                 principal_id: Optional[str] = None) -> Optional[MemoryItem]:
        """One fact of the caller (or of ``principal_id``, for the admin routes); None when absent or not theirs."""
        identity_context = self._resolve_identity_context(motet_context=motet_context, operation="get_fact")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        row = mem.get(fact_id)
        owner = principal_id or identity_context.principal_id
        if row is None or not is_fact(row) or row.scope_type != "principal" or row.principal_id != owner:
            return None
        return row

    def update_fact(
        self,
        fact_id: str,
        *,
        motet_context: Optional[Any] = None,
        text: Optional[str] = None,
        kind: Optional[Union[str, FactKind]] = None,
        subject: Optional[str] = None,
        entities: Optional[List[str]] = None,
        pinned: Optional[bool] = None,
        confirm: bool = False,
        safety_critical: Optional[bool] = None,
        created_by: str = "api.memories",
    ) -> Dict[str, Any]:
        """Change one of the caller's current or held facts.

        New ``text`` is a new fact the person stated (``user_stated``) that
        supersedes this one (and, for a held fact, the facts it conflicts
        with); the result's ``id`` is the new fact's. Other fields change
        the fact in place: ``kind``, ``subject``, ``entities``, ``pinned``,
        ``safety_critical`` (marking a fact safety-critical pins it unless
        ``pinned`` says otherwise), and ``confirm`` (an unconfirmed fact becomes ``user_confirmed``; a
        held fact becomes current and supersedes the facts it conflicts
        with). Raises ``KeyError`` when the fact is not the caller's or
        absent and ``ValueError`` when it is superseded.
        """
        identity_context = self._resolve_identity_context(motet_context=motet_context, operation="update_fact")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        row = self.get_fact(fact_id, motet_context=identity_context)
        if row is None:
            raise KeyError(fact_id)
        record = row.fact
        assert record is not None
        held = record.held
        if not record.current and not held:
            raise ValueError(f"Fact {fact_id} is superseded; change the fact that replaced it")
        new_text = (text or "").strip()
        if new_text and normalize_text(new_text) != normalize_text(row.content):
            replaces = [row.id, *(record.conflicts_with if held else [])]
            stored = self.store_memory(
                content=new_text, type=row.type, long_term=True, scope=MemoryScopeType.PRINCIPAL, motet_context=motet_context or identity_context,
                source=FactSource.USER_STATED, kind=kind or record.kind,
                subject=record.subject if subject is None else subject,
                entities=record.entities if entities is None else entities,
                # An explicit pin carries; an unpin of a trusted fact carries; an automatic pin is re-derived.
                pinned=(pinned if pinned is not None else True if record.pinned_explicitly
                        else False if record.trusted and not record.pinned else None),
                safety_critical=record.safety_critical if safety_critical is None else safety_critical,
                created_by=created_by, supersedes=replaces, supersede_by_subject=not held,
            )
            return {"id": stored["id"], "superseded": stored.get("superseded") or [], "changed": "text"}
        if held and confirm:
            return self._confirm_held(mem, row, identity_context, kind=kind, subject=subject, entities=entities,
                                      pinned=pinned)
        if kind is not None:
            record.kind = coerce_kind(kind)
        if subject is not None:
            record.subject = normalize_subject(subject)
        if entities is not None:
            record.entities = normalize_entities(entities)
        if safety_critical is not None:
            record.safety_critical = bool(safety_critical)
            if safety_critical and pinned is None:
                record.pinned = True
        if pinned is not None:
            record.pinned = bool(pinned)
            record.pinned_explicitly = bool(pinned)
        if confirm and not record.trusted:
            record.source = FactSource.USER_CONFIRMED
            record.confidence = 1.0
        record.updated_at = datetime.now(timezone.utc)
        mem.upsert(row)
        self._refresh_vectors([row], identity_context)
        return {"id": row.id, "superseded": [], "changed": "fields"}

    def _confirm_held(self, mem: Any, row: MemoryItem, identity_context: Any, *, kind: Any, subject: Any,
                      entities: Any, pinned: Any) -> Dict[str, Any]:
        """The person confirms a held fact: it becomes current and supersedes the facts it conflicted with."""
        record = row.fact
        assert record is not None
        targets = [t for t in mem.get_many(list(record.conflicts_with))
                   if t is not None and t.fact is not None and t.fact.current
                   and t.principal_id == row.principal_id and t.scope_type == row.scope_type]
        record.conflicts_with = []
        record.source = FactSource.USER_CONFIRMED
        record.confidence = 1.0
        record.supersedes = list(dict.fromkeys([*record.supersedes, *(t.id for t in targets)]))
        if kind is not None:
            record.kind = coerce_kind(kind)
        if subject is not None:
            record.subject = normalize_subject(subject)
        if entities is not None:
            record.entities = normalize_entities(entities)
        if pinned is not None:
            record.pinned = bool(pinned)
            record.pinned_explicitly = bool(pinned)
        record.updated_at = datetime.now(timezone.utc)
        mem.upsert(row)
        self._refresh_vectors([row], identity_context)
        if targets:
            self._mark_superseded(mem, targets, by=row, identity_context=identity_context)
        logger.info("memory_fact_conflict_confirmed", memory_id=row.id, superseded=[t.id for t in targets],
                    tenant_id=identity_context.tenant_id, project_id=identity_context.project_id)
        return {"id": row.id, "superseded": [{"id": t.id, "content": t.content} for t in targets],
                "changed": "confirmed"}

    def facts_summary(self, *, motet_context: Optional[Any] = None, limit: int = 5000) -> Dict[str, Any]:
        """Counts of the project's facts per person and for the project, without any fact's text.

        Each group has ``total``, ``current``, ``superseded``, ``kinds``,
        ``sources``, ``first_at`` and ``last_at``. ``truncated`` is True when
        the project holds more than ``limit`` facts (the newest are counted).
        """
        identity_context = self._resolve_identity_context(motet_context=motet_context, operation="facts_summary")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        ids = mem.fact_ids()
        rows = mem.get_many(ids[:limit])

        def _group() -> Dict[str, Any]:
            return {"total": 0, "current": 0, "held": 0, "superseded": 0, "kinds": {}, "sources": {},
                    "first_at": None, "last_at": None}

        people: Dict[str, Dict[str, Any]] = {}
        project = _group()
        for row in rows:
            record = row.fact
            if record is None:
                continue
            group = project if row.scope_type == "global" else people.setdefault(str(row.principal_id or ""), _group())
            group["total"] += 1
            group["current" if record.current else ("held" if record.held else "superseded")] += 1
            group["kinds"][record.kind.value] = group["kinds"].get(record.kind.value, 0) + 1
            group["sources"][record.source.value] = group["sources"].get(record.source.value, 0) + 1
            created = row.created_at.isoformat()
            group["first_at"] = min(filter(None, [group["first_at"], created]))
            group["last_at"] = max(filter(None, [group["last_at"], created]))
        return {"people": people, "project": project, "truncated": len(ids) > limit, "counted": len(rows)}

    def operator_forget(
        self,
        *,
        memory_ids: List[str],
        motet_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Delete rows by id for every principal in the project, with their vectors.

        The operator clear (``POST /api/v1/memories/clear``, tenant admins
        only) calls this; agents, commands and bundles use ``forget``. The
        vector delete is filtered by tenant and project, not principal, so
        no deleted row leaves a vector behind. Same order and failure
        behaviour as ``forget``.
        """
        identity_context = self._resolve_identity_context(
            motet_context=motet_context,
            operation="operator_forget",
        )
        mem = self._scoped_kv_store(identity_context)
        if not mem:
            return {"deleted": 0, "ids": [], "vector_deleted": 0}
        target_ids = list(dict.fromkeys(memory_ids or []))
        cascaded = self._cascade_superseded(mem, target_ids, principal_id=None)
        result = self._delete_targets(
            mem,
            identity_context,
            target_ids + [row.id for row in cascaded],
            vector_principal_id=None,
            operation="operator_forget",
        )
        result["cascaded"] = [{"id": row.id, "content": row.content} for row in cascaded]
        return result

    # --- A bundle's project facts ---

    @staticmethod
    def _project_fact_rows(mem: Any) -> List[MemoryItem]:
        """The project's facts (global scope), newest first, up to ``FACT_SCAN_LIMIT``."""
        return [r for r in mem.project_facts(limit=FACT_SCAN_LIMIT) if r.fact is not None and r.scope_type == "global"]

    @staticmethod
    def _held_project_fact(row: MemoryItem) -> bool:
        """True for a project fact held for an admin: recall never returns it, whatever ``current_only`` says."""
        return row.scope_type == "global" and row.fact is not None and row.fact.held

    @staticmethod
    def _of_bundle(row: MemoryItem, bundle_id: str) -> bool:
        record = row.fact
        return record is not None and record.source == FactSource.BUNDLE and record.bundle_id == bundle_id

    def store_bundle_project_fact(
        self,
        *,
        content: str,
        bundle_id: str,
        kind: Optional[Union[str, FactKind]] = None,
        subject: Optional[str] = None,
        entities: Optional[List[str]] = None,
        confidence: Optional[float] = None,
        evidence_span: Optional[str] = None,
        motet_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Write a project fact for ``bundle_id`` (the running bundle, which the runtime names, never the caller).

        The fact has source ``bundle`` and the bundle's name, and reaches
        every member's turn labelled "from <bundle>, project". Refused
        (``ValueError``, or ``PermissionError`` for the policy) and logged
        (``memory_bundle_project_fact_refused``, never the text) when:
        its kind is ``instruction`` or ``preference``; memory is off for the project; the
        organization's ``bundle_project_facts`` is ``off`` for this project
        and bundle; the policy does not keep its kind; the bundle already
        has ``BUNDLE_PROJECT_FACTS_MAX`` current or held project facts here;
        or it wrote ``BUNDLE_PROJECT_FACT_WRITES_PER_DAY`` in the last 24
        hours. The same text as a current project fact, or as one of the
        bundle's own held facts, is a duplicate: nothing is written.

        Under ``review`` the fact is stored held (``pending_review``) and
        supersedes nothing until an admin approves it. Under ``direct`` it
        is current and supersedes the bundle's own current fact with the
        same subject. A current fact with that subject written by an admin
        or another bundle is never replaced: the write is held as a
        conflict (``conflicts_with``), for an admin to approve or reject.

        An Audit row (``memory.project_fact_written``: the bundle, the
        fact's id, kind, subject and state, never its text) is written
        before the fact; when it cannot be, nothing is stored. Returns
        ``id``, ``status`` (``current`` or ``held``), ``review``,
        ``conflicts_with``, ``superseded`` and ``duplicate_of``.
        """
        from ..audit.events import MEMORY_PROJECT_FACT_WRITTEN, record_project_fact_action
        from .policy import BUNDLE_FACTS_OFF, BUNDLE_FACTS_REVIEW

        bundle = str(bundle_id or "").strip()
        if not bundle:
            raise ValueError("A project fact from code is written by a bundle; no bundle is running here")
        text = " ".join(str(content or "").split())
        if not text:
            raise ValueError("A project fact needs text")
        knd = coerce_kind(kind)
        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="store_bundle_project_fact")

        def refuse(reason: str, message: str, error: type = ValueError) -> None:
            logger.warning("memory_bundle_project_fact_refused", bundle_id=bundle, reason=reason, kind=knd.value,
                           tenant_id=identity_context.tenant_id, project_id=identity_context.project_id,
                           principal_id=identity_context.principal_id)
            raise error(message)

        if knd not in BUNDLE_PROJECT_FACT_KINDS:
            refuse(knd.value, f"A bundle cannot write a project fact of kind '{knd.value}': instructions and "
                              "preferences to every member's agent (\"always reply in French\", \"we prefer formal "
                              "replies\") are written by an admin in Manage; a bundle writes knowledge, event, plan "
                              "and profile facts")
        policy = self.memory_policy(identity_context, bundle_id=bundle)
        if not policy.memory:
            refuse("memory_off", "Memory is turned off for this project; nothing was stored", PermissionError)
        if policy.bundle_project_facts == BUNDLE_FACTS_OFF:
            refuse("policy_off", f"This organization does not take project facts from bundle '{bundle}' here; "
                                 "nothing was stored", PermissionError)
        if not policy.keeps_kind(knd):
            refuse("kind_not_kept", f"This organization does not keep {knd.value} facts; nothing was stored")

        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        rows = self._project_fact_rows(mem)
        own = [r for r in rows if self._of_bundle(r, bundle)]
        own_ids = {r.id for r in own}
        wanted_text = normalize_text(text)
        duplicate = next((r for r in rows if normalize_text(r.content) == wanted_text and r.fact is not None
                          and (r.fact.current or (r.id in own_ids and r.fact.held))), None)
        if duplicate is not None:
            logger.info("memory_fact_duplicate", memory_id=duplicate.id, bundle_id=bundle,
                        tenant_id=identity_context.tenant_id, project_id=identity_context.project_id)
            return {"id": duplicate.id, "status": fact_state(duplicate.fact), "review": False, "conflicts_with": [],
                    "superseded": [], "duplicate_of": duplicate.id}
        live = [r for r in own if r.fact is not None and (r.fact.current or r.fact.held)]
        if len(live) >= BUNDLE_PROJECT_FACTS_MAX:
            refuse("cap_facts", f"Bundle '{bundle}' already has {BUNDLE_PROJECT_FACTS_MAX} project facts in this "
                                "project; forget some before writing more")
        since = datetime.now(timezone.utc) - timedelta(days=1)
        if sum(1 for r in own if r.created_at >= since) >= BUNDLE_PROJECT_FACT_WRITES_PER_DAY:
            refuse("cap_daily", f"Bundle '{bundle}' wrote {BUNDLE_PROJECT_FACT_WRITES_PER_DAY} project facts in this "
                                "project in the last 24 hours; try again later")

        wanted_subject = normalize_subject(subject)
        same_subject = [r for r in rows if wanted_subject and r.fact is not None and r.fact.current
                        and r.fact.subject == wanted_subject]
        replaces = [r.id for r in same_subject if r.id in own_ids]
        conflicts = [r.id for r in same_subject if r.id not in own_ids]
        review = policy.bundle_project_facts == BUNDLE_FACTS_REVIEW
        held = review or bool(conflicts)
        from uuid import uuid4

        fact_id = str(uuid4())
        state = "held" if held else FACT_STATE_CURRENT
        record_project_fact_action(
            MEMORY_PROJECT_FACT_WRITTEN, tenant_id=identity_context.tenant_id,
            project_id=identity_context.project_id, actor_id=identity_context.principal_id, bundle_id=bundle,
            fact_id=fact_id, kind=knd.value, subject=wanted_subject or "",
            state="review" if review else ("conflict" if conflicts else state), side=f"bundle:{bundle}",
            parent_command_id=str(getattr(motet_context, "command_id", "") or ""),
        )
        result = self.store_memory(
            content=text, type="fact", item_id=fact_id, long_term=True, scope=MemoryScopeType.GLOBAL,
            motet_context=motet_context or identity_context, source=FactSource.BUNDLE, kind=knd, subject=subject,
            entities=entities, confidence=confidence, pinned=False, created_by=f"bundle:{bundle}",
            evidence_span=evidence_span, supersedes=[] if held else replaces, supersede_by_subject=False,
            conflicts_with=conflicts or None, bundle_id=bundle, pending_review=review,
        )
        logger.info("memory_bundle_project_fact_written", bundle_id=bundle, memory_id=fact_id, kind=knd.value,
                    state=state, review=review, conflicts=len(conflicts),
                    superseded=len(result.get("superseded") or []), tenant_id=identity_context.tenant_id,
                    project_id=identity_context.project_id)
        return {"id": result["id"], "status": state, "review": review, "conflicts_with": conflicts,
                "superseded": list(result.get("superseded") or []), "duplicate_of": result.get("duplicate_of")}

    def forget_bundle_project_facts(
        self,
        *,
        bundle_id: str,
        memory_ids: Optional[List[str]] = None,
        subject: Optional[str] = None,
        motet_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Forget ``bundle_id``'s own project facts by id or by subject, with the own facts they superseded.

        An id that names another writer's project fact (an admin's,
        another bundle's) or a person's fact is skipped. ``subject`` takes
        the bundle's current and held facts stored under that subject
        (normalized). Exactly one of ``memory_ids`` and ``subject``;
        ``ValueError`` otherwise. The result lists the deleted facts under
        ``forgotten`` and the own facts they superseded under ``cascaded``.
        """
        bundle = str(bundle_id or "").strip()
        if not bundle:
            raise ValueError("A project fact from code is forgotten by a bundle; no bundle is running here")
        if bool(memory_ids) == bool(subject and subject.strip()):
            raise ValueError("A bundle forgets its project facts by memory_ids or by subject (one of them)")
        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="forget_bundle_project_facts")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available for forget")
        own = [r for r in self._project_fact_rows(mem) if self._of_bundle(r, bundle)]
        if memory_ids:
            wanted = set(memory_ids)
            targets = [r for r in own if r.id in wanted]
            skipped = len(wanted) - len(targets)
            if skipped:
                logger.info("memory_targets_of_other_writers_skipped", operation="forget_bundle_project_facts",
                            bundle_id=bundle, skipped=skipped, tenant_id=identity_context.tenant_id)
        else:
            name = normalize_subject(subject)
            targets = [r for r in own if r.fact is not None and (r.fact.current or r.fact.held)
                       and r.fact.subject == name]
        target_ids = [r.id for r in targets]
        own_ids = {r.id for r in own}
        cascaded = [r for r in self._cascade_superseded(mem, target_ids, principal_id=None) if r.id in own_ids]
        result = self._delete_targets(mem, identity_context, target_ids + [r.id for r in cascaded],
                                      vector_principal_id=None, operation="forget_bundle_project_facts")
        result["forgotten"] = [{"id": r.id, "content": r.content, "subject": r.fact.subject if r.fact else None}
                               for r in targets]
        result["cascaded"] = [{"id": r.id, "content": r.content} for r in cascaded]
        logger.info("memory_bundle_project_facts_forgotten", bundle_id=bundle, deleted=int(result.get("deleted") or 0),
                    by_subject=not memory_ids, tenant_id=identity_context.tenant_id,
                    project_id=identity_context.project_id)
        return result

    def held_bundle_project_fact(self, fact_id: str, *, motet_context: Optional[Any] = None) -> Optional[MemoryItem]:
        """The bundle project fact ``fact_id`` when it is held for review in the project; None otherwise."""
        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="held_bundle_project_fact")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        row = mem.get(fact_id)
        if (row is None or row.scope_type != "global" or row.fact is None
                or row.fact.source != FactSource.BUNDLE or not row.fact.held):
            return None
        return row

    def approve_project_fact(self, fact_id: str, *, motet_context: Optional[Any] = None) -> Dict[str, Any]:
        """An admin approves a held bundle project fact: it becomes current.

        It then supersedes the current facts it conflicted with and the
        bundle's own current fact with the same subject. ``LookupError``
        when ``fact_id`` is not a held bundle project fact in the project.
        The caller (the memories API) writes the Audit row first.
        """
        identity_context = self._resolve_identity_context(motet_context=motet_context, operation="approve_project_fact")
        mem = self._scoped_kv_store(identity_context)
        row = self.held_bundle_project_fact(fact_id, motet_context=identity_context)
        if row is None or mem is None:
            raise LookupError(f"No project fact {fact_id} waiting for review in this project")
        record = row.fact
        assert record is not None
        bundle = str(record.bundle_id or "")
        named = set(record.conflicts_with)
        targets = [r for r in self._project_fact_rows(mem) if r.id != row.id and r.fact is not None and r.fact.current
                   and (r.id in named or (record.subject and self._of_bundle(r, bundle)
                                          and r.fact.subject == record.subject))]
        record.pending_review = False
        record.conflicts_with = []
        record.supersedes = list(dict.fromkeys([*record.supersedes, *(t.id for t in targets)]))
        record.updated_at = datetime.now(timezone.utc)
        mem.upsert(row)
        self._refresh_vectors([row], identity_context)
        if targets:
            self._mark_superseded(mem, targets, by=row, identity_context=identity_context)
        logger.info("memory_bundle_project_fact_approved", memory_id=row.id, bundle_id=bundle,
                    superseded=[t.id for t in targets], tenant_id=identity_context.tenant_id,
                    project_id=identity_context.project_id)
        return {"id": row.id, "superseded": [{"id": t.id} for t in targets]}

    def reject_project_fact(self, fact_id: str, *, motet_context: Optional[Any] = None) -> Dict[str, Any]:
        """An admin rejects a held bundle project fact: it is deleted, with its vector.

        ``LookupError`` when ``fact_id`` is not a held bundle project fact
        in the project. The caller (the memories API) writes the Audit row
        first.
        """
        if self.held_bundle_project_fact(fact_id, motet_context=motet_context) is None:
            raise LookupError(f"No project fact {fact_id} waiting for review in this project")
        result = self.operator_forget(memory_ids=[fact_id], motet_context=motet_context)
        logger.info("memory_bundle_project_fact_rejected", memory_id=fact_id, deleted=int(result.get("deleted") or 0))
        return result

    def forget_project_facts_of_bundle(self, bundle_id: str, *, motet_context: Optional[Any] = None) -> Dict[str, Any]:
        """An admin forgets every project fact ``bundle_id`` wrote in the project (current, held and superseded)."""
        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="forget_project_facts_of_bundle")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        ids = [r.id for r in self._project_fact_rows(mem) if self._of_bundle(r, str(bundle_id or ""))]
        if not ids:
            return {"deleted": 0, "ids": [], "vector_deleted": 0, "cascaded": []}
        return self.operator_forget(memory_ids=ids, motet_context=identity_context)

    @staticmethod
    def _cascade_superseded(mem: Any, target_ids: List[str], *, principal_id: Optional[str]) -> List[MemoryItem]:
        """The facts ``target_ids`` superseded, transitively, not already targets.

        A forget takes the facts a forgotten fact replaced with it (Lisbon
        takes Boston). ``principal_id`` keeps only that principal's rows
        (the caller's forget); None reaches every principal's (the operator
        clear). A row that does not decrypt raises ``RecordUnreadable``.
        """
        seen = set(target_ids)
        queue = list(target_ids)
        cascaded: List[MemoryItem] = []
        while queue:
            row = mem.get(queue.pop(0))
            if row is None or row.fact is None:
                continue
            for old_id in row.fact.supersedes:
                if old_id in seen:
                    continue
                seen.add(old_id)
                old = mem.get(old_id)
                if old is None or (principal_id is not None and old.principal_id != principal_id):
                    continue
                cascaded.append(old)
                queue.append(old_id)
        return cascaded

    def _forget_fact_summaries(self, mem: Any, forgotten: List[MemoryItem], identity_context: Any) -> int:
        """Remove the summary sentences that state a forgotten fact; the number removed. Raises on failure.

        The forget cascade calls this with every fact row it deleted: the
        summaries of the conversations they were learned in lose each
        sentence that names or states one (``summaries.forget_fact_summaries``).
        """
        from .summaries import forget_fact_summaries

        facts = [row for row in forgotten if row is not None and row.fact is not None]
        if not facts:
            return 0
        try:
            return forget_fact_summaries(self, mem, identity_context, facts)
        except Exception as e:
            logger.error("memory_forget_summary_cleanup_failed", tenant_id=identity_context.tenant_id,
                         facts=len(facts), error=str(e), error_type=type(e).__name__, exc_info=True)
            raise

    def _delete_targets(
        self,
        mem: Any,
        identity_context: Any,
        target_ids: List[str],
        *,
        vector_principal_id: Optional[str],
        operation: str,
    ) -> Dict[str, Any]:
        """Delete ``target_ids`` from the vector index, then from KV; raise on any failure.

        The fact rows among them are read first, so the summaries that state
        them can be cleaned once they are gone.
        """
        # Both callers read every target before (ownership, the supersede cascade), so a row
        # that does not open has already raised.
        doomed = [row for row in mem.get_many(list(target_ids)) if row is not None and row.fact is not None]
        vector_deleted = 0
        vec = self._vector_store(operation)
        if vec is not None and target_ids:
            try:
                vector_deleted = int(
                    vec.delete_ids(
                        target_ids,
                        tenant_id=identity_context.tenant_id,
                        principal_id=vector_principal_id,
                        project_id=identity_context.project_id,
                    )
                    or 0
                )
            except Exception as e:
                logger.error(
                    "memory_vector_forget_failed",
                    operation=operation,
                    tenant_id=identity_context.tenant_id,
                    target_count=len(target_ids),
                    error=str(e),
                    error_type=type(e).__name__,
                    exc_info=True,
                )
                raise

        deleted_ids: List[str] = []
        for mid in target_ids:
            try:
                if mem.delete(mid):
                    deleted_ids.append(mid)
            except Exception as e:
                logger.error(
                    "memory_forget_delete_failed",
                    operation=operation,
                    tenant_id=identity_context.tenant_id,
                    memory_id=mid,
                    deleted_before_failure=len(deleted_ids),
                    error=str(e),
                    error_type=type(e).__name__,
                    exc_info=True,
                )
                raise
        result: Dict[str, Any] = {
            "deleted": len(deleted_ids),
            "ids": deleted_ids[:50],
            "vector_deleted": vector_deleted,
        }
        if deleted_ids:
            gone = set(deleted_ids)
            result["summary_sentences_removed"] = self._forget_fact_summaries(
                mem, [row for row in doomed if row.id in gone], identity_context)
        return result

    def hybrid_retrieve(
        self,
        query: str,
        *,
        limit: int = 10,
        min_relevance: float = RECALL_MIN_KEYWORD_RELEVANCE,
        min_similarity: Optional[float] = None,
        include_recent: bool = True,
        include_vector: bool = True,
        motet_context: Optional[Any] = None,  # Optional override, auto-retrieved if not provided
        current_only: bool = True,
        with_project_facts: bool = True,
        recent_rows: Optional[List[MemoryItem]] = None,
    ) -> List[MemoryItem]:
        """
        Long-term recall of facts: the principal's, and the project's, in this tenant and project.

        Two candidate branches, never filtered by conversation, then fusion:

        1. Recent facts: the principal's own principal-scope facts
           (``principal_facts``) and, with ``with_project_facts``, the
           project's facts (``project_facts``). ``recent_rows`` replaces
           the read (the turn reads them once for pinned facts too).
        2. Vector similarity over the tenant index, filtered to this
           principal (or the project's facts) and project: hits at cosine
           similarity of at least ``min_similarity``. Every hit is
           rehydrated from KV by id; a hit whose row is gone is logged and
           dropped.
        3. Fusion over the decrypted candidates (``motet.core.memory.fusion``):
           keyword coverage over the fact's text, subject and entities (the
           larger of that and the head-biased relevance) and entity overlap
           with the question's names and numbers. A candidate is kept at
           cosine >= ``min_similarity``, keyword coverage >=
           ``min_relevance``, or with an entity of the question; kept facts
           are ranked by the fused score (recency breaks ties) and carry
           ``metadata["recall_signals"]`` (keyword, entity, and the cosine
           similarity, None for a fact the KNN did not return).

        Only facts are returned (rows with a fact record): never episodes,
        working rows or other long-term rows. ``current_only`` (the
        default, what a turn injects) leaves out superseded facts;
        ``core.memory_recall`` passes False for questions about the past.
        A held project fact (a bundle's waiting for an admin, or one held
        as a conflict) is never returned: it is not the project's yet.

        An empty ``query`` lists the newest facts of the recent branch
        (no vector search, no relevance floor), newest first: what
        ``core.memory_recall`` and ``motet.memory.recall`` return without a
        query.

        Args:
            query: Search query text
            limit: Maximum number of results
            min_relevance: Minimum keyword coverage for the recent-facts branch
            min_similarity: Minimum cosine similarity for a vector hit
            include_recent: Include the principal's recent facts
            include_vector: Include vector similarity results
            motet_context: Optional MotetContext override (auto-retrieved if not provided)

        Returns:
            List of MemoryItem with ``metadata["hybrid_score"]``, best first
        """
        if min_similarity is None:
            # A question about the past read with its replaced facts ("where did I live before?") sits lower
            # against the fact it needs than a question about the present does, so it reads at the floor the
            # turn's history does; every other recall reads at the usual floor.
            floor = floors()
            min_similarity = (floor.weak_match_min_similarity if not current_only and asks_about_past(query)
                              else floor.recall_min_similarity)
        cfg = getattr(self._stack, "config", None)
        results: Dict[str, MemoryItem] = {}
        scores: Dict[str, float] = {}
        candidates: Dict[str, MemoryItem] = {}
        sims: Dict[str, float] = {}
        browse = not (query or "").strip()
        recent_limit = min(max(limit * 10, 50), 200)
        debug_stats: Dict[str, Any] = {
            "recent_limit": recent_limit,
            "recent_items_scanned": 0,
            "vector_items_scanned": 0,
            "filtered_relevance": 0,
            "filtered_similarity": 0,
            "admitted_by_entity": 0,
            "filtered_not_fact": 0,
            "filtered_superseded": 0,
            "vector_rows_missing": 0,
            "added_from_recent": 0,
            "added_from_vector": 0,
            "added_from_terms": 0,
            "combined_from_both": 0,
        }

        identity_context = self._resolve_identity_context(
            motet_context=motet_context,
            operation="hybrid_retrieve",
        )
        vector = self._vector_store("hybrid_retrieve") if include_vector and not browse else None
        include_recent = include_recent or browse
        mem = self._scoped_kv_store(identity_context)
        if mem is None and (include_recent or vector is not None):
            raise RuntimeError("Memory store not available for long-term recall")

        # 1. Recent facts (keyword coverage + recency).
        if include_recent:
            try:
                recent_items = (
                    list(recent_rows) if recent_rows is not None
                    else self._recent_fact_rows(mem, identity_context, limit=recent_limit,
                                                with_project_facts=with_project_facts)
                )
            except Exception as e:
                logger.error(
                    "memory_hybrid_retrieve_recent_failed",
                    operation="hybrid_retrieve",
                    tenant_id=identity_context.tenant_id,
                    error=str(e),
                    error_type=type(e).__name__,
                    exc_info=True,
                )
                raise
            debug_stats["recent_items_scanned"] = len(recent_items)
            for item in recent_items:
                if not is_long_term_row(item) or not is_fact(item):
                    debug_stats["filtered_not_fact"] += 1
                    continue
                if (current_only and not item.fact.current) or self._held_project_fact(item):  # type: ignore[union-attr]
                    debug_stats["filtered_superseded"] += 1
                    continue
                if browse:
                    results[item.id] = item
                    scores[item.id] = self._calculate_temporal_relevance(item)
                    debug_stats["added_from_recent"] += 1
                    continue
                candidates[item.id] = item
                debug_stats["added_from_recent"] += 1

        def _reject(row: MemoryItem) -> Optional[str]:
            """Why a row another index named is not a candidate: the debug counter to bump, or None."""
            if not is_long_term_row(row) or not is_fact(row):
                return "filtered_not_fact"
            if (current_only and not row.fact.current) or self._held_project_fact(row):  # type: ignore[union-attr]
                return "filtered_superseded"
            if row.scope_type != "principal" and not (with_project_facts and row.scope_type == "global"):
                return "filtered_not_fact"
            if row.scope_type == "principal" and row.principal_id != identity_context.principal_id:
                return "filtered_not_fact"
            return None

        # 2. Vector similarity (cosine), rehydrated from KV.
        if vector is not None:
            try:
                mode = self._resolve_memory_agent_scope_mode(cfg) if cfg else "prefer"
                agent_id = getattr(identity_context, "agent_id", None)
                vec_filters: Dict[str, Optional[str]] = {
                    "tenant_id": identity_context.tenant_id,
                    "principal_id": identity_context.principal_id,
                    "project_id": identity_context.project_id,
                }
                use_agent = bool(agent_id) and mode in {"strict", "prefer"}
                if use_agent:
                    vec_filters["agent_id"] = agent_id
                top_k = min(max(limit * 3, 10), 50)
                fact_filters: Dict[str, Any] = {
                    # Fact rows only: summaries and exchange rows share the index and never take a slot.
                    "fact_state": FACT_STATE_CURRENT if current_only else FACT_ROW_STATES,
                    "with_project_facts": with_project_facts,
                }
                vector_results = vector.query(query, top_k=top_k, **vec_filters, **fact_filters)
                # Prefer mode: if the same-agent query found none of the principal's
                # rows (project facts aside), retry without agent (cross-agent fallback)
                if mode == "prefer" and use_agent and not any(
                        hit.scope_type != "global" for hit in vector_results or []):
                    vec_filters.pop("agent_id", None)
                    vector_results = vector.query(query, top_k=top_k, **vec_filters, **fact_filters)
            except Exception as e:
                logger.error(
                    "memory_hybrid_retrieve_vector_failed",
                    operation="hybrid_retrieve",
                    tenant_id=identity_context.tenant_id,
                    error=str(e),
                    error_type=type(e).__name__,
                    exc_info=True,
                )
                raise
            debug_stats["vector_items_scanned"] = len(vector_results or [])

            hits: List[tuple[MemoryItem, float]] = []
            for hit in vector_results or []:
                similarity = float((hit.metadata or {}).get("search_score", -1.0))
                if similarity < min_similarity:
                    debug_stats["filtered_similarity"] += 1
                    continue
                hits.append((hit, similarity))

            rows = {row.id: row for row in mem.get_many([hit.id for hit, _ in hits])} if hits else {}
            for hit, similarity in hits:
                row = rows.get(hit.id)
                if row is None:
                    debug_stats["vector_rows_missing"] += 1
                    logger.warning(
                        "memory_vector_hit_without_row",
                        memory_id=hit.id,
                        tenant_id=identity_context.tenant_id,
                        project_id=identity_context.project_id,
                    )
                    continue
                rejected = _reject(row)
                if rejected:
                    debug_stats[rejected] += 1
                    continue
                if row.id in candidates:
                    row = candidates[row.id]
                    debug_stats["combined_from_both"] += 1
                else:
                    candidates[row.id] = row
                    debug_stats["added_from_vector"] += 1
                row.metadata = dict(row.metadata or {})
                row.metadata["search_score"] = similarity
                row.metadata["vector_distance"] = (hit.metadata or {}).get("vector_distance")
                sims[row.id] = similarity

        # 2b. The sealed term index: the facts that share an informative term with the question (a name or an
        # identifier said once), wherever the embedding put them and however old they are. Their stored vectors
        # give them a cosine, so they rank beside the KNN's hits; the postings of rows that are gone are pruned.
        if mem is not None and not browse:
            named = [rid for rid, _bm25 in mem.term_candidates(query, surface=SURFACE_FACT,
                                                                limit=FACT_TERM_CANDIDATES)]
            new_ids = [rid for rid in named if rid not in candidates]
            term_rows = {row.id: row for row in mem.get_many(new_ids)} if new_ids else {}
            stale = [rid for rid in new_ids if rid not in term_rows]
            if stale:
                mem.prune_term_postings(stale, surface=SURFACE_FACT)
            kept: List[str] = []
            for rid in new_ids:
                row = term_rows.get(rid)
                if row is None:
                    continue
                rejected = _reject(row)
                if rejected:
                    debug_stats[rejected] += 1
                    continue
                candidates[rid] = row
                kept.append(rid)
                debug_stats["added_from_terms"] += 1
            if kept and vector is not None:
                for rid, similarity in vector.similarities(query, kept, tenant_id=identity_context.tenant_id,
                                                          project_id=identity_context.project_id).items():
                    row = candidates[rid]
                    row.metadata = dict(row.metadata or {})
                    row.metadata["search_score"] = similarity
                    sims[rid] = similarity

        # 3. Fuse: similarity, keyword coverage and entities over the decrypted candidates.
        if candidates:
            asked = QuerySignals.of(query)
            for item_id, item in candidates.items():
                record = item.fact
                signals = asked.against(text=item.content or "", subject=record.subject if record else None,
                                        entities=record.entities if record else ())
                head = self._calculate_keyword_relevance(query, item.content or "", metadata=item.metadata)
                signals = Signals(keyword=max(head, signals.keyword), entity=signals.entity)
                similarity = sims.get(item_id)
                if not admit(similarity=similarity, signals=signals, min_similarity=min_similarity,
                             min_keyword=min_relevance):
                    debug_stats["filtered_relevance" if similarity is None else "filtered_similarity"] += 1
                    continue
                if (similarity or -1.0) < min_similarity and signals.keyword < min_relevance:
                    debug_stats["admitted_by_entity"] += 1
                item.metadata = dict(item.metadata or {})
                item.metadata["recall_signals"] = {"keyword": round(signals.keyword, 3),
                                                   "entity": round(signals.entity, 3), "similarity": similarity}
                results[item_id] = item
                # Recency breaks ties between equally scored facts.
                scores[item_id] = fused(similarity=similarity, signals=signals) \
                    + 0.02 * self._calculate_temporal_relevance(item)

        # 4. Rank and return results
        ranked_items = []
        for item_id, item in results.items():
            item.metadata = item.metadata or {}
            item.metadata["hybrid_score"] = scores[item_id]
            ranked_items.append(item)
        if browse:
            # Newest first: the recency score floors at 0.1 after about two days and cannot order older facts.
            ranked_items.sort(key=lambda x: _aware(x.created_at), reverse=True)
        else:
            ranked_items.sort(key=lambda x: x.metadata.get("hybrid_score", 0), reverse=True)

        ranked_items = self._apply_agent_scope(items=ranked_items, identity_context=identity_context, cfg=cfg)
        returned = ranked_items[:limit]
        logger.info(
            "memory_hybrid_retrieve_stats",
            operation="hybrid_retrieve",
            tenant_id=identity_context.tenant_id,
            project_id=identity_context.project_id,
            principal_id=identity_context.principal_id,
            query=content_shape(query),
            query_len=len(query or ""),
            limit=limit,
            min_relevance=min_relevance,
            min_similarity=min_similarity,
            include_recent=include_recent,
            include_vector=include_vector,
            browse=browse,
            **debug_stats,
            returned_count=len(returned),
        )
        return returned

    @staticmethod
    def _recent_fact_rows(
        mem: Any, identity_context: Any, *, limit: int, with_project_facts: bool
    ) -> List[MemoryItem]:
        """The principal's principal-scope facts, then (optionally) the project's facts, newest first each."""
        rows = [r for r in mem.principal_facts(identity_context.principal_id, limit=limit)
                if r.scope_type == "principal"]
        if with_project_facts:
            rows.extend(mem.project_facts(limit=limit))
        return rows

    def recall_for_turn(
        self,
        query: str,
        *,
        motet_context: Optional[Any] = None,
        limit: int = FACTS_PER_TURN,
    ) -> Dict[str, Any]:
        """The facts a turn injects for ``query``, under the turn's budget, and their block.

        Reads the principal's and the project's newest facts once for
        ``hybrid_retrieve``'s recent branch, and their current trusted
        pinned facts from the pinned indexes (``pinned_facts``), however
        old: safety-critical ones first, then explicit pins, then automatic
        ones, newest first within each (``pin_order``).
        Recall runs once at the text model's ``weak_match_min_similarity``. A weak
        match (some current fact clears the usual floor,
        the recall floor, and the best fused score among them is
        under the model's ``weak_match_below``: broad, combined and indirect questions)
        keeps the lower floor, at most ``max(limit,
        WEAK_MATCH_FACTS_PER_TURN)``; any other question keeps only what the
        usual floor admits, at most ``limit``. The recalled facts (best
        first, within ``FACT_TOKENS_PER_TURN``) and the pinned facts not
        recalled (within the pinned budget) are rendered as one block.

        When ``query`` asks about the past (``asks_about_past``), recall also
        reads superseded facts, and the block adds, within
        ``HISTORY_FACTS_PER_TURN`` / ``HISTORY_TOKENS_PER_TURN``, the facts
        each injected fact replaced (transitively, newest first) under it,
        then superseded facts recalled for the query whose successor is not
        in the block. Other turns get current facts only.

        The owners' standing instructions (``instruction_facts``: current
        instructions from a trusted source, however old) come first in the
        block, the project's then the person's, newest first, within
        ``INSTRUCTIONS_PER_TURN`` / ``INSTRUCTION_TOKENS_PER_TURN``; one that
        does not fit is skipped (``memory_instructions_over_budget``, counts
        only), and one shown there is not recalled or pinned again.

        Returns ``instructions``, ``recalled``, ``pinned``, ``history``
        (MemoryItem lists, in block order), ``block`` (the text, "" when
        nothing qualifies), ``tokens`` and ``weak_match``.
        """
        from .facts import estimate_tokens

        identity_context = self._resolve_identity_context(motet_context=motet_context, operation="recall_for_turn")
        policy = self.memory_policy(identity_context)
        if not policy.memory:
            return {"instructions": [], "recalled": [], "pinned": [], "history": [], "block": "", "tokens": 0,
                    "memory_off": True}
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available for long-term recall")
        rows = self._recent_fact_rows(mem, identity_context, limit=min(max(limit * 10, 50), 200),
                                      with_project_facts=True)
        rows = [r for r in rows if self._policy_keeps(r, policy)]
        # Pinned facts and standing instructions from their own indexes: one written long ago
        # comes however many newer facts there are.
        pinned = self._standing_rows(mem.pinned_facts(identity_context.principal_id, limit=PINNED_FACTS_READ),
                                     PINNED_INDEX, policy, identity_context)
        rules, instructions = self._turn_instructions(mem, identity_context, policy)
        if len(instructions) < len(rules):
            logger.info("memory_instructions_over_budget", tenant_id=identity_context.tenant_id,
                        project_id=identity_context.project_id, instructions=len(rules),
                        injected=len(instructions))
        # Safety-critical pins first, then explicit pins, then automatic ones; newest first within each.
        pinned.sort(key=pin_order)
        past = asks_about_past(query)
        # One recall at the weak-match floor; a question that matches well keeps only what the usual floor admits.
        wide = max(limit, WEAK_MATCH_FACTS_PER_TURN)
        scored = self.hybrid_retrieve(query, limit=wide * 2 if past else wide,
                                      motet_context=motet_context or identity_context,
                                      recent_rows=rows, current_only=not past,
                                      min_similarity=floors().weak_match_min_similarity)
        scored = [item for item in scored if self._policy_keeps(item, policy)]
        strong = [item for item in scored if _admitted_at_usual_floor(item)]
        best = max((float(item.metadata.get("hybrid_score") or 0.0) for item in strong
                    if require_fact(item).current), default=None)
        # Nothing clears the usual floor: an unrelated question, which stays unrelaxed.
        weak = best is not None and best < floors().weak_match_below
        if not weak:
            scored = strong
        cap = wide if weak else limit
        current = [item for item in scored if require_fact(item).current][:cap]
        recalled, pinned_chosen = select_turn_facts(current, pinned, limit=cap,
                                                    exclude={item.id for item in instructions})
        history = []
        if past:
            replaced = [item for item in scored if item.fact is not None and not item.fact.current]
            history = select_history(self._history_candidates(mem, [*recalled, *pinned_chosen], replaced, rows))
        block = render_fact_block(recalled, pinned_chosen, history, instructions=instructions)
        return {"instructions": instructions, "recalled": recalled, "pinned": pinned_chosen,
                "history": [item for item, _ in history],
                "block": block, "tokens": estimate_tokens(block), "weak_match": weak}

    def instruction_states(self, rows: List[MemoryItem], *,
                           motet_context: Optional[Any] = None) -> Dict[str, InstructionState]:
        """Whether every turn of the caller applies each current instruction in ``rows``: ``{id: state}``.

        ``applied``: one of the standing instructions every turn gets
        (``_turn_instructions``, the selection ``recall_for_turn``
        injects); ``over_limit``: a standing
        instruction the turn's budget leaves out; ``unconfirmed``: inferred
        or from a tool result; ``off``: the memory policy keeps no
        instruction here. An agent's memory scope can narrow the set for
        that agent's turns. Rows that are not current instructions are
        left out.
        """
        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="instruction_states")
        policy = self.memory_policy(identity_context)
        applied: Set[str] = set()
        if policy.memory:
            mem = self._scoped_kv_store(identity_context)
            if mem is None:
                raise RuntimeError("Memory store not available for instruction states")
            _rules, chosen = self._turn_instructions(mem, identity_context, policy)
            applied = {item.id for item in chosen}
        states: Dict[str, InstructionState] = {}
        for row in rows:
            record = row.fact
            if record is None or record.kind != FactKind.INSTRUCTION or not record.current:
                continue
            if row.id in applied:
                states[row.id] = InstructionState.APPLIED
            elif not record.trusted:
                states[row.id] = InstructionState.UNCONFIRMED
            elif not policy.memory or not self._policy_keeps(row, policy):
                states[row.id] = InstructionState.OFF
            else:
                states[row.id] = InstructionState.OVER_LIMIT
        return states

    def _turn_instructions(self, mem: Any, identity_context: Any,
                           policy: Any) -> Tuple[List[MemoryItem], List[MemoryItem]]:
        """The caller's standing instructions and the ones a turn injects (``select_instructions``).

        The one selection both ``recall_for_turn`` and ``instruction_states``
        use, so the Memory panel marks what a turn gets.
        """
        rules = self._standing_rows(mem.instruction_facts(identity_context.principal_id, limit=INSTRUCTIONS_READ),
                                    INSTRUCTION_INDEX, policy, identity_context)
        return rules, select_instructions(rules)

    def _standing_rows(self, owned: List[MemoryItem], owner: OwnerIndex, policy: Any,
                       identity_context: Any) -> List[MemoryItem]:
        """The rows of an owner index that still belong in it, the memory policy keeps and the agent's scope admits."""
        kept = [r for r in owned if owner.belongs(require_fact(r)) and self._policy_keeps(r, policy)]
        return self._apply_agent_scope(items=kept, identity_context=identity_context,
                                       cfg=getattr(self._stack, "config", None))

    #: Resolves the memory policy for an identity; tests replace it.
    policy_resolver: Optional[Any] = None

    def memory_policy(self, identity_context: Any, *, bundle_id: Optional[str] = None) -> Any:
        """The organization's memory policy for the identity's project and agent. Raises when it cannot be read.

        ``bundle_id`` resolves ``bundle_project_facts`` for that bundle.
        """
        from .policy import resolve_memory_policy

        if self.policy_resolver is not None:
            if bundle_id:
                return self.policy_resolver(identity_context, bundle_id=bundle_id)
            return self.policy_resolver(identity_context)
        return resolve_memory_policy(getattr(identity_context, "tenant_id", None),
                                     project_id=getattr(identity_context, "project_id", None),
                                     agent_id=self._extract_agent_id(identity_context), bundle_id=bundle_id)

    @staticmethod
    def _policy_keeps(item: MemoryItem, policy: Any) -> bool:
        """False for a fact of a kind the policy does not keep, or older than its retention."""
        record = require_fact(item)
        return policy.keeps_kind(record.kind) and within_retention(item, policy.retention_days)

    @staticmethod
    def _history_candidates(
        mem: Any, shown: List[MemoryItem], replaced: List[MemoryItem], rows: List[MemoryItem]
    ) -> List[tuple[MemoryItem, Optional[str]]]:
        """Replaced facts for a question about the past: ``(fact, id of the injected fact it goes under)``.

        First the facts each injected fact superseded, transitively and
        newest first, from ``rows`` or KV; then ``replaced`` (superseded
        facts recalled for the query) not already listed, each under the
        injected fact that replaced it, if any. Only the same owner's facts:
        a principal's own, or the project's for a project fact.
        """
        known = {row.id: row for row in rows}
        shown_ids = {item.id for item in shown}

        def owner(item: MemoryItem) -> tuple:
            return (item.scope_type, item.principal_id if item.scope_type == "principal" else None)

        out: List[tuple[MemoryItem, Optional[str]]] = []
        listed: Set[str] = set(shown_ids)
        for item in shown:
            queue = list(require_fact(item).supersedes)
            chain: List[MemoryItem] = []
            while queue:
                missing = [i for i in queue if i not in known]
                if missing:
                    known.update({row.id: row for row in mem.get_many(missing)})
                level = [known[i] for i in queue if i in known]
                queue = []
                for old in level:
                    if old.id in listed or old.fact is None or owner(old) != owner(item):
                        continue
                    listed.add(old.id)
                    chain.append(old)
                    queue.extend(old.fact.supersedes)
            chain.sort(key=lambda old: old.fact.valid_to.timestamp() if old.fact.valid_to else 0.0,  # type: ignore[union-attr]
                       reverse=True)
            out.extend((old, item.id) for old in chain)
        for old in replaced:
            if old.id in listed:
                continue
            listed.add(old.id)
            out.append((old, old.fact.superseded_by if old.fact and old.fact.superseded_by in shown_ids else None))
        return out

    @staticmethod
    def _tokenize_relevance_words(text: str) -> Set[str]:
        """Whole-word tokens for keyword relevance (drops stopwords / 1-char noise)."""
        return {
            w
            for w in _KEYWORD_WORD_RE.findall((text or "").lower())
            if len(w) > 1 and w not in _KEYWORD_STOPWORDS
        }

    def _calculate_keyword_relevance(
        self,
        query: str,
        content: str,
        *,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> float:
        """
        Query-coverage relevance, biased toward where a document names its subject.

        Returns ``|Q ∩ D| / |Q|`` over whole-word tokens (length-independent),
        combining a head/topic haystack (weight 0.75) with the full body
        (weight 0.25). Buried single-word hits therefore cannot clear typical
        ``min_relevance`` floors (0.4–0.5) on their own, while a report whose
        opening or ``metadata.topic`` names the query still scores near 1.0
        regardless of body length.
        """
        query_words = self._tokenize_relevance_words(query)
        if not query_words:
            return 0.0

        meta = metadata if isinstance(metadata, dict) else {}
        head_haystack = " ".join(
            [
                (content or "")[:_KEYWORD_HEAD_CHARS],
                str(meta.get("topic") or ""),
            ]
        )
        head_words = self._tokenize_relevance_words(head_haystack)
        body_words = self._tokenize_relevance_words(content or "")

        head_coverage = sum(1 for w in query_words if w in head_words) / len(query_words)
        body_coverage = sum(1 for w in query_words if w in body_words) / len(query_words)
        score = (0.75 * head_coverage) + (0.25 * body_coverage)

        phrase = (query or "").strip().lower()
        if phrase and phrase in (content or "").lower():
            score = min(score + 0.15, 1.0)

        return score
    
    def _calculate_temporal_relevance(self, item: MemoryItem) -> float:
        """Calculate temporal relevance score based on recency."""
        if not hasattr(item, 'created_at') or not item.created_at:
            return 0.5  # Default score for items without timestamps
            
        from datetime import datetime, timezone
        
        now = datetime.now(timezone.utc)
        created_at = item.created_at
        if getattr(created_at, "tzinfo", None) is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        age = now - created_at
        
        # Exponential decay: more recent = higher score
        # Items from last hour get score ~0.9
        # Items from last day get score ~0.7  
        # Items from last week get score ~0.3
        hours_old = age.total_seconds() / 3600
        temporal_score = max(0.1, 0.9 * (0.95 ** hours_old))
        
        return min(temporal_score, 1.0)
    
    @staticmethod
    def inject_fact_block(messages: List[Any], block: str) -> List[Any]:
        """Insert the turn's facts block as one system message before the last user message.

        Marked ``cache_volatile`` so provider adapters keep it out of the
        cached system prefix. Returns ``messages`` unchanged when ``block``
        is empty.
        """
        if not block:
            return messages
        from ..types import Message

        context_message = Message(
            role="system",
            content=block,
            # cache_volatile: recall results change per turn — provider adapters
            # keep this out of the cached stable system prefix (ADR-0124).
            metadata={"source": "memory_recall", "cache_volatile": True},
        )
        enhanced_messages = list(messages)
        if enhanced_messages and enhanced_messages[-1].role == "user":
            enhanced_messages.insert(-1, context_message)
        else:
            enhanced_messages.append(context_message)
        return enhanced_messages

    def search_conversations(
        self,
        query: str,
        *,
        limit: int = 5,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        exclude_conversation: Optional[str] = None,
        motet_context: Optional[Any] = None,
        include_older: bool = False,
        conversation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Passages from the caller's own conversations in this project (``conversation_search``); with
        ``include_older`` the detailed search over shelved conversations runs too. With ``conversation_id``,
        only that conversation is searched and its best exchanges come back in full."""
        from .conversation_search import search_conversations, search_one_conversation

        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="search_conversations")
        if conversation_id:
            return search_one_conversation(self, identity_context, query, conversation_id, limit=limit,
                                           since=since, until=until)
        return search_conversations(self, identity_context, query, limit=limit, since=since, until=until,
                                    exclude_conversation=exclude_conversation, include_older=include_older)

    def conversation_summary(
        self,
        conversation_id: str,
        *,
        motet_context: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """The caller's summary of one of their conversations (``summaries.read_summary``), or None. One row read."""
        from .summaries import read_summary

        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="conversation_summary")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        return read_summary(mem, identity_context.principal_id, conversation_id)

    def clear_conversation_search_rows(
        self,
        *,
        conversation_id: str,
        motet_context: Optional[Any] = None,
    ) -> int:
        """Delete one of the caller's conversations' exchange rows and summary, with their vectors ("don't remember this chat").

        Raises on any failure. Returns the number of rows deleted.
        """
        from .conversation_search import EXCHANGE_TYPE
        from .summaries import SUMMARY_TYPE

        identity_context = self._resolve_identity_context(motet_context=motet_context,
                                                          operation="clear_conversation_search_rows")
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        ids = [row.id for row in mem.by_conversation(conversation_id, limit=100_000,
                                                     types=[EXCHANGE_TYPE, SUMMARY_TYPE])
               if row.principal_id == identity_context.principal_id]
        if not ids:
            return 0
        result = self._delete_targets(mem, identity_context, ids, vector_principal_id=identity_context.principal_id,
                                      operation="clear_conversation_search_rows")
        logger.info("memory_conversation_search_rows_cleared", conversation_id=conversation_id,
                    tenant_id=identity_context.tenant_id, deleted=int(result.get("deleted") or 0))
        return int(result.get("deleted") or 0)

    def clear_conversation_memory(
        self,
        *,
        conversation_id: str,
        motet_context: Optional[Any] = None,
    ) -> int:
        """Delete every row filed under one conversation (transcript included) and its vectors.

        Vectors go first (same order as ``forget``). Raises on any failure.
        Returns the number of KV rows deleted.
        """
        identity_context = self._resolve_identity_context(
            motet_context=motet_context,
            operation="clear_conversation_memory",
        )
        mem = self._scoped_kv_store(identity_context)
        if mem is None:
            raise RuntimeError("Memory store not available")
        vector = self._vector_store("clear_conversation_memory")
        if vector is not None:
            vector.clear_all(
                tenant_id=identity_context.tenant_id,
                project_id=identity_context.project_id,
                conversation_id=conversation_id,
            )
        return int(mem.clear_conversation(conversation_id))


__all__ = ["MemoryManager", "VectorMemoryBroken", "is_long_term_row"]


