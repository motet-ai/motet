"""
Motet - Function Discovery Vector Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Vector store for discovering functions for native LLM function calling.
    Provides hybrid search (Valkey vector + app-layer keyword fusion) across tools, workflows,
    distributed commands and agent skills. All discoverable items (built-in tools, MCP tools,
    workflows, command types, and the skills bundles publish) are indexed in a unified
    collection for efficient hybrid search. A search names the kinds it wants
    (``search_types``); both halves rank every kind, so their ranks stay
    comparable in the fusion, and the fused list drops the other kinds before
    it is cut. A kind's document outside both halves' pools (the vector KNN's
    ``_MIN_FUSION_POOL`` and up, the keyword ranking's limit) is not found.

    Uses Valkey Search vector retrieval plus application-layer keyword ranking (RRF fusion)
    to preserve hybrid behavior. A tenant store's index holds only the tenant's own tools;
    the platform catalog is the tenant's copy of the platform blob (``catalog_blob``),
    loaded once per version and searched in memory (exact cosine). The two vector halves
    merge by distance, and the keyword half ranks both sets of entries, before the fusion.

    Side pool: a search can carry entries the catalog does not hold (``side_pool``: the tools one
    person's own MCP server adds, ``motet.core.mcp.person_tool_search``). They join both halves
    before the fusion: the vector half merges their cosine distances to the question with the
    catalog's, and the keyword half scores them with the catalog's IDF table and length norm. A
    side entry is the caller's own, so no scope check applies to it, and one whose tool name the
    catalog holds is ignored.

    Custom tokenization: Tool names are pre-processed (underscores replaced with spaces)
    during indexing to improve keyword matching (e.g., "list_docs_in_folder" → "list docs in folder").

    Keyword half: BM25-style scoring (IDF + document-length normalization) over the
    persisted entry manifest, which carries each item's name, description, and keywords.
    Workflow entries carry the same description/keywords fields as tools (schema v4);
    keywords come from ``workflow_discovery_keywords`` (author tags plus step tool
    tokens). Entry shape is versioned (`_ENTRY_SCHEMA_VERSION`) because entry
    changes do not alter document content hashes, so a stale manifest must be
    rejected rather than incrementally reconciled.

    Command entry descriptions come from ``CommandRegistration.description`` (set at
    register time, tool-parity; #194). Full reindex and incremental command indexing
    share `_build_command_item`.

    Cross-worker coordination (#156): workers adopt a published catalog and never
    rebuild it from their own registry. The manifest lives in Redis next to the
    index it describes (the copy under persist_dir is a per-container cache;
    workers share no filesystem), and source publishes merge rather than replace.

    Synonym clusters (browse↔browser, read↔get/fetch, …) are owned here and
    widen the keyword half's match.

    Conversation context enhancement: When conversation_history is provided, the search query
    is enhanced with context extracted from recent messages, including:
    - Tool names from recent tool calls (e.g., "gmail" from "mcp.google_workspace.get_gmail")
    - Domain/service keywords (e.g., "gmail", "slack", "google" from message content)
    - This improves tool selection accuracy by incorporating conversation context into semantic search.

    User workflows (``user.*``) are indexed as ``workflow:{tenant_id}:{id}``
    from the Redis catalog so two tenants may share the same callable name.
    Core/bundle workflows stay ``workflow:{id}``.

    Terminology: "Functions" refers to the LLM's perspective - tools and workflows
    are both exposed as callable functions via native function calling.

Dependencies:
    - Valkey/Redis Search: Shared vector retrieval backend
    - motet.core.tools.fd_vector_retriever: _ValkeyVectorRetriever, the vector half
    - motet.core.tools.fd_keyword_index: _KeywordIndex, the keyword half's IDF table
    - motet.core.tools.fd_lexical: FunctionDiscoveryLexicalMixin, tokenizing and keyword ranking
    - motet.core.tools.fd_manifest: FunctionDiscoveryManifestMixin, shared manifest publish and adoption
    - motet.core.tools.fd_indexing: FunctionDiscoveryIndexingMixin, documents and the full, incremental and source indexers
    - MemoryItem: Type for vector store items
    - ToolRegistry: For accessing tool definitions
    - WorkflowRegistry: For accessing workflow definitions
    - structlog: Structured logging

Usage:
    from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
    from motet.core.tools.registry import ToolRegistry
    from motet.core.workflow import WorkflowRegistry
    
    # Open a tenant's store and adopt its catalog
    store = FunctionDiscoveryVectorStore(persist_dir="/shared/volumes/function_discovery", tenant_id="acme")
    store.ensure_tenant_index(ToolRegistry(), WorkflowRegistry, lock_factory=acquire_writer_lock)
    
    # Search for functions (all types: tools, workflows, commands)
    results = store.search_functions("get weather data", top_k=10)
    for result in results:
        print(f"{result['type']}: {result['name']}")
    
    # Search with conversation context (enhances query with recent tool calls and domain keywords)
    from motet.core.types import Message
    history = [Message(role="user", content="I need to check my Gmail")]
    results = store.search_functions("get recent messages", top_k=10, conversation_history=history)
    
    # Search only tools and workflows (exclude commands) - useful for tool discovery
    results = store.search_functions("get gmail messages", top_k=10, search_types=["tool", "workflow"])
    
    # Search only commands - useful for command discovery
    results = store.search_functions("reset memory", top_k=10, search_types=["command"])

Notes:
    - The store is the core class (construction, ownership, scope checks and
      ``search_functions``, which fuses the two halves) plus three mixins:
      ``fd_manifest``, ``fd_indexing`` and ``fd_lexical``
    - Uses Valkey Search for shared vector retrieval. The store and its
      retriever keep no Valkey client: ``_valkey()`` resolves one through the
      Redis manager on each use, so a seat woken with a new lease reaches
      Valkey with that lease
    - Indexes both tools and workflows in unified collection
    - Pre-processes tool names (underscores → spaces) for better keyword matching
    - Includes MCP tools automatically (registered in same ToolRegistry)
    - Handles lazy initialization and re-indexing on updates
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
from typing import Any, Dict, List, Optional, Set, Tuple
import os
import time
from pathlib import Path
import structlog

from motet.core.embedding.backends import DEFAULT_EMBEDDING_MODEL

#: The keyword half's share of the hybrid score in ``search_functions`` (the rest is the vector half). Set by the
#: tool search evaluation (``tests/evaluation/tools_search/``, 2026-10-21, EmbeddingGemma 2 with its query
#: prompt): 0.3 gives recall@5 0.98 and MRR 0.86; 0.5, the share tuned to the earlier model, 0.94 and 0.77.
DEFAULT_BM25_RATIO = 0.3

from ..registry import ScopeGrant
from ..types import Message
from ..constants import DEFAULT_FUNCTION_DISCOVERY_INDEX, DEFAULT_FUNCTION_DISCOVERY_PERSIST_DIR
from .fd_vector_retriever import VALKEY_CLIENT_ID, _ValkeyVectorRetriever
from .fd_keyword_index import _KeywordIndex
from .fd_manifest import FunctionDiscoveryManifestMixin
from .fd_indexing import FunctionDiscoveryIndexingMixin
from .fd_lexical import FunctionDiscoveryLexicalMixin
from motet.log_safety import content_shape

logger = structlog.get_logger(__name__)


class FunctionDiscoveryVectorStore(
    FunctionDiscoveryManifestMixin,
    FunctionDiscoveryIndexingMixin,
    FunctionDiscoveryLexicalMixin,
):
    """
    Vector store for discovering functions for native LLM function calling (ADR-0051).
    
    Provides semantic search across tools and workflows that will be exposed as
    callable functions to the LLM. All discoverable items (built-in tools, MCP tools,
    and workflows) are indexed in a unified collection for efficient semantic search.
    
    Terminology: "Functions" refers to the LLM's perspective - tools and workflows
    are both exposed as callable functions via native function calling (ADR-0045).
    """
    # Tenant compute domain scope (ADR-0151). None = platform/global store.
    # Class-level default so partially constructed stores behave as platform.
    tenant_id: Optional[str] = None
    # A tenant store's copy of the platform catalog (catalog_blob), its version,
    # and when its version was last looked at; class-level like tenant_id.
    _catalog_blob: Optional[Any] = None
    _catalog_blob_version: str = ""
    _blob_checked_at: float = 0.0
    # The blob version whose embedding mismatch was last logged (once per version).
    _blob_mismatch_logged: str = ""
    # The merged search entries and the state they were merged at (``_search_entries``).
    _search_entries_cache: Optional[Tuple[Any, Dict[str, Dict[str, Any]]]] = None

    # Minimum candidate pool handed to reciprocal-rank fusion, independent of
    # top_k. Fusion quality depends on both halves proposing real candidates.
    _MIN_FUSION_POOL = 60

    # How often a tenant store looks for a newer copy of the platform blob.
    _BLOB_RECHECK_SECONDS = 30.0

    # RRF smoothing constant. The customary 60 is tuned for web-scale result
    # lists; on a few-hundred-document function index it flattens rank
    # differences so much that appearing mid-pack in both halves beats ranking
    # first in one. A smaller k restores discrimination at this corpus size.
    _RRF_K = 12.0

    def __init__(
        self,
        persist_dir: Optional[str] = None,
        embedding_model: str = DEFAULT_EMBEDDING_MODEL,
        *,
        embedding_fn: Optional[Any] = None,
        query_embedding_fn: Optional[Any] = None,
        embedding_dim: Optional[int] = None,
        enable_embedding_cache: bool = True,
        enable_result_cache: bool = True,
        tenant_id: Optional[str] = None,
    ):
        """
        Initialize function discovery vector store.
        
        Args:
            persist_dir: Directory for manifest persistence (shared across workers)
            embedding_model: Embedding model for semantic search (default: the stack's model, EmbeddingGemma 2)
            embedding_fn: Optional embedding function for catalog entries, usually `EmbeddingService.embed`.
            query_embedding_fn: Embedding function for questions (`EmbeddingService.embed_query`: the model's
                query prompt); a store without one cannot search.
            embedding_dim: Dimension of the vectors `embedding_fn` returns; the stack model's when not given.
            enable_embedding_cache: Cache embeddings for performance
            enable_result_cache: Cache search results for common queries
            tenant_id: When set, the store operates on that tenant's compute
                domain catalog: keys ``{tenant}:fd:``, FT index
                ``{base}_{tenant}``, manifest
                ``{tenant}:function_discovery:manifest``, and the per-tenant
                writer lock. Tenant-scoped stores own only ``origin=tenant``
                docs; the platform catalog is the tenant's copy of the
                platform blob (``catalog_blob``), searched in memory.
        
        Note:
            Changing the embedding model requires the catalogs to be rebuilt from their sources.
        """
        from ..distributed.tenant_keys import is_usable_tenant_id, product_key

        self.backend = "valkey"
        tid = normalize_tenant_id(tenant_id)
        self.tenant_id: Optional[str] = tid if is_usable_tenant_id(tid) else None
        base_index_name = os.getenv("MOTET_FUNCTION_DISCOVERY_VALKEY_INDEX", DEFAULT_FUNCTION_DISCOVERY_INDEX)
        if self.tenant_id:
            self._valkey_index_name = f"{base_index_name}_{self.tenant_id}"
            self._valkey_key_prefix = f"{self.tenant_id}:fd:"
        else:
            self._valkey_index_name = base_index_name
            self._valkey_key_prefix = os.getenv("MOTET_FUNCTION_DISCOVERY_VALKEY_PREFIX", "motet:fd:")

        if not persist_dir:
            persist_dir = os.getenv("MOTET_FUNCTION_DISCOVERY_PERSIST_DIR", DEFAULT_FUNCTION_DISCOVERY_PERSIST_DIR)
            logger.warning(
                "function_discovery_persist_dir_defaulted",
                persist_dir=persist_dir,
                note="persist_dir was None; defaulting to shared local path",
            )

        # Ensure directory exists (best-effort)
        try:
            Path(persist_dir).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(
                "function_discovery_persist_dir_create_failed",
                persist_dir=persist_dir,
                error=str(e),
                error_type=type(e).__name__,
                note="Continuing; manifest persistence may fail if directory is unusable",
                exc_info=True,
            )

        self.persist_dir = persist_dir
        self.embedding_model = embedding_model
        self._embedding_fn = embedding_fn
        self._query_embedding_fn = query_embedding_fn
        if embedding_dim is None:
            from motet.core.tenancy.search_indexes import model_dimension

            embedding_dim = model_dimension()
        self._embedding_dim = int(embedding_dim)
        self._initialized = False
        self._index_version: Optional[int] = None
        self._keyword_index_cache: Optional["_KeywordIndex"] = None
        # SHA-256 of the encoded shared-manifest blob this store last adopted.
        # Lets adopt_published_catalog no-op when the published catalog has
        # not changed since the last load (one Redis GET instead of a full
        # decode + retriever re-init).
        self._adopted_manifest_digest: Optional[str] = None

        manifest_file = os.getenv("MOTET_FUNCTION_DISCOVERY_MANIFEST_FILE", "function_discovery_manifest.json")
        if self.tenant_id:
            manifest_file = f"{self.tenant_id}_{manifest_file}"
        self._manifest_path = os.path.join(self.persist_dir, manifest_file)
        # Authoritative manifest location (physical Redis key). Workers do not
        # share persist_dir — it is a per-container /tmp path — so the file
        # above is only a local cache (#156). Tenant-scoped stores read the
        # tenant manifest (the tenant's own tools) the platform writes at provision.
        if self.tenant_id:
            self._shared_manifest_key = f"{self.tenant_id}:function_discovery:manifest"
        else:
            self._shared_manifest_key = product_key(
                os.getenv(
                    "MOTET_FUNCTION_DISCOVERY_MANIFEST_REDIS_KEY",
                    "motet:function_discovery:manifest",
                )
            )

        # In-memory mapping from stored doc_id -> tool/workflow entry.
        self._id_to_entry: Dict[str, Dict[str, Any]] = {}
        # Doc ids this worker removed since its last publish, so a merge does not
        # resurrect them from the shared copy.
        self._removed_doc_ids: Set[str] = set()

        # A caller's own client (tests). None, the default, resolves the
        # client through the Redis manager on each use (``_valkey``).
        self._redis_client: Optional[Any] = None

        # Initialize hybrid retriever lazily during indexing
        self._hybrid_retriever: Optional[_ValkeyVectorRetriever] = None
        
        logger.info(
            "function_discovery_vector_store_initialized",
            persist_dir=persist_dir,
            embedding_model=embedding_model,
            embedding_dim=self._embedding_dim,
            backend=self.backend,
        )

    def _valkey(self) -> Any:
        """This store's Valkey client for one use.

        Resolved through the Redis manager each time rather than kept: a
        seat's Valkey login is its lease, a snapshot drops the manager, and
        each wake brings a new lease. A client kept from an earlier wake
        reconnects with the old lease and the gateway refuses it.
        """
        if self._redis_client is not None:
            return self._redis_client
        from ..distributed.redis_manager import get_sync_redis_client

        return get_sync_redis_client(VALKEY_CLIENT_ID)

    def question_embedder(self) -> Optional[Any]:
        """The call that embeds a question for this store (it keeps the last question's vector), or None.

        A caller that searches something else with the same question (the
        documentation) passes it on and makes no second embedding call.
        """
        retriever = self._hybrid_retriever
        if retriever is None or self._query_embedding_fn is None:
            return None
        return retriever.embed_query

    def _initialize_hybrid_retriever(self) -> None:
        """Initialize Valkey Search retriever."""
        self._hybrid_retriever = _ValkeyVectorRetriever(
            redis_client=self._redis_client,
            index_name=self._valkey_index_name,
            key_prefix=self._valkey_key_prefix,
            embedding_fn=self._embedding_fn,
            query_embedding_fn=self._query_embedding_fn,
            dim=self._embedding_dim,
        )

    @property
    def writer_lock_key(self) -> str:
        """
        Distributed writer lock key for this store's index.

        Per-tenant for tenant-scoped stores so tenants stop contending with
        each other on the single global lock; the platform store keeps the
        shared control-plane lock.
        """
        from motet.core.distributed.tenant_keys import scoped_lock_key

        return scoped_lock_key(self.tenant_id or None, "function_discovery:index_writer")

    def refresh_catalog_blob(self, *, force: bool = False) -> str:
        """Load the tenant's copy of the platform blob when its version changed; returns the version held.

        A tenant store looks at most every ``_BLOB_RECHECK_SECONDS`` unless
        ``force``; the platform store has no blob (it searches its own index).
        A failed read keeps the copy already held and is logged.
        """
        if not self.tenant_id:
            return ""
        now = time.monotonic()
        if not force and now - self._blob_checked_at < self._BLOB_RECHECK_SECONDS:
            return self._catalog_blob_version
        from .catalog_blob import load_tenant_blob

        try:
            version, blob = load_tenant_blob(self.tenant_id, known_version=self._catalog_blob_version)
        except Exception as e:
            logger.warning("function_discovery_blob_load_failed", tenant_id=self.tenant_id,
                           held_version=self._catalog_blob_version, error=str(e), error_type=type(e).__name__)
            return self._catalog_blob_version
        self._blob_checked_at = now
        if blob is not None:
            self._catalog_blob, self._catalog_blob_version = blob, version
        # No copy in the tenant's Valkey (a loss, a copy not yet repaired): the held one still serves.
        return self._catalog_blob_version

    def _blob_matches_query_embedding(self, blob: Any) -> bool:
        """Whether ``blob``'s vectors were made by this store's query model; a mismatch is logged once per version."""
        model_ok = not blob.embedding_model or blob.embedding_model == self.embedding_model
        if model_ok and blob.dim == self._embedding_dim:
            return True
        if self._blob_mismatch_logged != blob.version:
            self._blob_mismatch_logged = blob.version
            logger.warning("function_discovery_blob_embedding_mismatch", tenant_id=self.tenant_id,
                           blob_version=blob.version, blob_model=blob.embedding_model, blob_dim=blob.dim,
                           query_model=self.embedding_model, query_dim=self._embedding_dim)
        return False

    def _search_entries(self) -> Dict[str, Dict[str, Any]]:
        """Every entry a search ranks: the platform blob's (a tenant store) and this store's own."""
        blob = self._catalog_blob
        own = self._id_to_entry
        if blob is None:
            return own
        # Merged once per (blob version, own catalog state), not on every search.
        key = (self._catalog_blob_version, self._index_version, len(own), id(own))
        cached = self._search_entries_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        merged = {**blob.entries, **own}
        self._search_entries_cache = (key, merged)
        return merged

    def _owned_origin(self) -> str:
        """Ownership tag written on entries this store creates."""
        return "tenant" if self.tenant_id else "platform"

    def _may_write_doc(self, doc_id: str) -> bool:
        """
        Whether this store may write/remove one indexed doc.

        Tenant-scoped stores own only ``origin=tenant`` docs; the platform
        publisher owns ``origin=platform`` docs (the platform blob).
        A tenant store's manifest holds only tenant docs; this guard keeps a
        platform doc out of its writes should one reach it. Source-scoped
        publishers further restrict removals to ``source_id``.
        """
        if not self.tenant_id:
            return True
        entry = self._id_to_entry.get(doc_id)
        if not entry:
            return True  # New doc → tenant extra.
        return str(entry.get("origin") or "tenant") != "platform"

    def _extract_context_from_history(
        self,
        conversation_history: Optional[List[Message]],
        max_recent_messages: int = 5
    ) -> str:
        """
        Extract relevant context from conversation history to enhance search queries.
        
        Extracts:
        - Tool names from recent tool calls
        - Keywords from recent user messages
        - Domain/service names (e.g., "gmail", "slack", "google")
        
        Args:
            conversation_history: List of conversation messages
            max_recent_messages: Maximum number of recent messages to analyze
        
        Returns:
            Context string to append to search query
        """
        if not conversation_history:
            return ""
        
        context_parts = []
        
        # Analyze recent messages (most recent first)
        recent_messages = conversation_history[-max_recent_messages:] if len(conversation_history) > max_recent_messages else conversation_history
        
        # Extract tool names from tool calls
        tool_names = set()
        for msg in recent_messages:
            from motet.core.models.adapters.tool_call_codec import tool_calls_from_message

            for tc in tool_calls_from_message(msg):
                tool_name = tc.tool_name
                if not tool_name:
                    continue
                parts = tool_name.split(".")
                if len(parts) > 1:
                    tool_names.add(parts[1].replace("_", " "))  # Service name
                    tool_names.add(parts[-1].replace("_", " "))  # Tool name
                else:
                    tool_names.add(tool_name.replace("_", " "))
        
        # Extract domain/service keywords from messages
        domain_keywords = set()
        common_services = {
            "gmail", "email", "mail", "google", "workspace", "drive", "calendar",
            "slack", "zoom", "github", "jira", "confluence", "notion",
            "aws", "azure", "gcp", "cloud", "s3", "lambda"
        }
        
        for msg in recent_messages:
            content = getattr(msg, "content", "") or str(msg)
            content_lower = content.lower()
            for service in common_services:
                if service in content_lower:
                    domain_keywords.add(service)
        
        # Combine context parts
        if tool_names:
            context_parts.extend(list(tool_names))
        if domain_keywords:
            context_parts.extend(list(domain_keywords))
        
        return " ".join(context_parts) if context_parts else ""

    def _entry_visible_to_scope(
        self,
        entry: Dict[str, Any],
        *,
        tenant_id: Optional[str],
        project_id: Optional[str],
        role: Optional[str],
        principal_id: Optional[str],
    ) -> bool:
        """Return True when an entry's scope keys allow the request context."""
        scope_keys = entry.get("scope_keys")
        if not scope_keys:
            return True

        req_tenant = tenant_id or "*"
        req_project = project_id or "*"
        req_role = role or "*"
        req_principal = principal_id or "*"

        for key in scope_keys:
            try:
                grant = ScopeGrant.from_scope_key(str(key))
                if grant.matches(req_tenant, req_project, req_role, req_principal):
                    return True
            except Exception:
                continue
        return False
    
    def search_functions(
        self,
        query: str,
        top_k: int = 20,
        *,
        bm25_ratio: float = DEFAULT_BM25_RATIO,
        conversation_history: Optional[List[Message]] = None,
        search_types: Optional[List[str]] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        role: Optional[str] = None,
        principal_id: Optional[str] = None,
        side_pool: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """
        Unified hybrid search (Valkey vector + app-layer keyword fusion) across tools and workflows.
        
        Args:
            query: Search query text
            top_k: Maximum number of results to return
            bm25_ratio: Balance between keyword and vector signals (0.0 = vector only, 1.0 = keyword only)
            conversation_history: Optional conversation history to enhance search query with context
            search_types: Optional list of types to include in results. Valid values: "tool", "workflow",
                         "command", "skill". If None (default), includes all types. Useful for filtering
                         (e.g., ["tool", "workflow"] for tool discovery, or ["command"] for command discovery).
            side_pool: Optional entries outside the catalog, ranked with it: ``entries`` (``{doc_id: entry}``,
                      catalog-shaped) and ``distances(query_vector)`` (``{doc_id: cosine distance}``).
        
        Returns:
            List of dicts with:
            - type: "tool", "workflow", "command" or "skill" (filtered by search_types if provided)
            - name: tool_name, workflow_function_name, command_type, or skill_id
            - metadata: full metadata
            - similarity_score: hybrid similarity score (combined keyword + vector)
        """
        if not self._initialized:
            raise RuntimeError("FunctionDiscoveryVectorStore is not indexed; hybrid search is required.")
        
        # Start timing
        t0_search = time.perf_counter()
        
        # Enhance query with conversation context
        enhanced_query = query
        context_extraction_ms = 0.0
        if conversation_history:
            t0_context = time.perf_counter()
            context = self._extract_context_from_history(conversation_history)
            context_extraction_ms = (time.perf_counter() - t0_context) * 1000
            if context:
                enhanced_query = f"{query} {context}".strip()
                logger.debug(
                    "enhanced_search_query_with_context",
                    original_query=content_shape(query),
                    context=content_shape(context),
                    enhanced_query=content_shape(enhanced_query)
                )
        
        # Normalize query for keyword matching (same as indexing: replace underscores with spaces)
        normalized_query = enhanced_query.replace("_", " ")

        # The keyword half matches the query's meaningful tokens, synonym-widened.
        expanded_query_tokens = self._expand_with_synonyms(self._tokenize_meaningful(normalized_query))

        items: List[Dict[str, Any]] = []

        if self._hybrid_retriever is None:
            raise RuntimeError("Hybrid search is required but HybridRetriever is not initialized.")

        # Hybrid path: trust returned IDs as doc_ids.
        # If filtering by type, request more results to compensate for filtering
        # Normalize search_types to set for efficient lookup
        allowed_types = set(search_types) if search_types else None
        self.refresh_catalog_blob()
        entries = self._search_entries()
        side_entries = self._side_entries(side_pool, entries)
        # Fusion pool, not the answer size. RRF can only rank what it is given, so
        # a pool of top_k * 2 meant the vector half contributed ~10 of a few
        # hundred documents and any tool it ranked poorly was unrecoverable.
        n_results = max(top_k * (3 if allowed_types else 2), self._MIN_FUSION_POOL)
        t0_hybrid = time.perf_counter()
        hybrid_results = self._hybrid_retriever.query(
            query_texts=[normalized_query],
            n_results=n_results,
            bm25_ratio=bm25_ratio,
        )
        hybrid_query_ms = (time.perf_counter() - t0_hybrid) * 1000
        if not isinstance(hybrid_results, dict):
            raise RuntimeError(
                f"Expected dict from hybrid_retriever.query(), got {type(hybrid_results).__name__}: {hybrid_results}"
            )

        # The vector half's order; the fused score replaces its distances.
        vector_ids = self._vector_half(hybrid_results, normalized_query, n_results,
                                       side_distances=self._side_distances(side_pool, side_entries, normalized_query))
        vector_rank: Dict[str, int] = {doc_id: idx + 1 for idx, doc_id in enumerate(vector_ids)}
        keyword_rank: Dict[str, int] = {
            doc_id: idx
            for idx, (doc_id, _score) in enumerate(
                self._rank_by_keywords(
                    expanded_query_tokens, limit=max(n_results, top_k * 3), extra_entries=side_entries or None,
                ),
                start=1,
            )
        }

        k = self._RRF_K
        rrf_scores: List[Tuple[str, float]] = []
        all_ids = set(vector_rank.keys()) | set(keyword_rank.keys())
        vector_weight = 1.0 - min(max(float(bm25_ratio), 0.0), 1.0)
        keyword_weight = 1.0 - vector_weight
        for doc_id in all_ids:
            if allowed_types and (entries.get(doc_id) or side_entries.get(doc_id) or {}).get("type") not in allowed_types:
                continue
            score = 0.0
            v_rank = vector_rank.get(doc_id)
            k_rank = keyword_rank.get(doc_id)
            if v_rank:
                score += vector_weight / (k + float(v_rank))
            if k_rank:
                score += keyword_weight / (k + float(k_rank))
            rrf_scores.append((doc_id, score))
        rrf_scores.sort(key=lambda x: x[1], reverse=True)
        rrf_scores = rrf_scores[: max(top_k * 3, top_k)]
        result_ids = [doc_id for doc_id, _ in rrf_scores]
        fused_distances = [max((1.0 / max(score, 1e-9)) - 1.0, 0.0) for _doc_id, score in rrf_scores]

        filtered_count = 0
        for idx, doc_id in enumerate(result_ids or []):
            entry = entries.get(doc_id) or side_entries.get(doc_id)
            if not entry:
                logger.debug(
                    "function_discovery_hybrid_id_not_in_index",
                    query=content_shape(query),
                    doc_id=doc_id,
                    note="Skipping id not present in current tool/workflow index",
                )
                continue

            # A side entry is the caller's own: no scope check applies to it.
            if doc_id not in side_entries and not self._entry_visible_to_scope(
                entry,
                tenant_id=tenant_id,
                project_id=project_id,
                role=role,
                principal_id=principal_id,
            ):
                filtered_count += 1
                continue

            distance = fused_distances[idx] if idx < len(fused_distances) else 1.0
            similarity_score = 1.0 / (1.0 + distance) if distance > 0 else 1.0

            if entry["type"] == "tool":
                items.append(
                    {
                        "type": "tool",
                        "name": entry["tool_name"],
                        "metadata": dict(entry),
                        "similarity_score": similarity_score,
                    }
                )
            elif entry["type"] == "workflow":
                items.append(
                    {
                        "type": "workflow",
                        "name": entry["workflow_function_name"],
                        "workflow_id": entry["workflow_id"],
                        "metadata": dict(entry),
                        "similarity_score": similarity_score,
                    }
                )
            elif entry["type"] == "command":
                items.append(
                    {
                        "type": "command",
                        "name": entry["command_type"],
                        "command_type": entry["command_type"],
                        "description": entry.get("description", ""),
                        "metadata": dict(entry),
                        "similarity_score": similarity_score,
                    }
                )
            elif entry["type"] == "skill":
                items.append(
                    {
                        "type": "skill",
                        "name": entry["skill_id"],
                        "skill_id": entry["skill_id"],
                        "description": entry.get("description", ""),
                        "metadata": dict(entry),
                        "similarity_score": similarity_score,
                    }
                )
        
        # Best fused score first.
        items.sort(key=lambda x: x.get("similarity_score", 0.0), reverse=True)
        
        # Calculate total search time
        total_search_ms = (time.perf_counter() - t0_search) * 1000
        
        # Log timing information
        logger.info(
            "semantic_search_timing",
            query=content_shape(query),
            top_k=top_k,
            results_count=len(items[:top_k]),
            total_ms=round(total_search_ms, 2),
            hybrid_query_ms=round(hybrid_query_ms, 2),
            context_extraction_ms=round(context_extraction_ms, 2),
            has_context=bool(conversation_history),
            search_types=search_types,
            filtered_count=filtered_count
        )
        
        # Return top_k results
        items = items[:top_k]
        
        logger.debug(
            "function_discovery_search_completed",
            query=content_shape(query),
            normalized_query=content_shape(normalized_query),
            top_k=top_k,
            results_count=len(items),
            tool_count=sum(1 for item in items if item["type"] == "tool"),
            workflow_count=sum(1 for item in items if item["type"] == "workflow"),
            command_count=sum(1 for item in items if item["type"] == "command"),
            skill_count=sum(1 for item in items if item["type"] == "skill"),
            hybrid_search_used=self._hybrid_retriever is not None,
        )
        
        return items
    
    @staticmethod
    def _side_entries(side_pool: Optional[Any], entries: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """A side pool's entries a search ranks: not one whose document id or tool name the catalog holds."""
        if side_pool is None:
            return {}
        found = dict(getattr(side_pool, "entries", None) or {})
        if not found:
            return {}
        held = {entry.get("tool_name") for entry in entries.values() if entry.get("type") == "tool"}
        return {doc_id: entry for doc_id, entry in found.items()
                if doc_id not in entries and entry.get("tool_name") not in held}

    def _side_distances(self, side_pool: Optional[Any], side_entries: Dict[str, Dict[str, Any]],
                        query_text: str) -> Dict[str, float]:
        """The side entries' cosine distances to the question ({} without a pool, or when they cannot be had)."""
        if side_pool is None or not side_entries or self._hybrid_retriever is None:
            return {}
        try:
            found = side_pool.distances(self._hybrid_retriever.embed_query(query_text))
        except Exception as e:
            logger.warning("function_discovery_side_pool_distances_failed", tenant_id=self.tenant_id,
                           entries=len(side_entries), error=str(e), error_type=type(e).__name__, exc_info=True,
                           note="the side pool is ranked by the keyword half only")
            return {}
        return {doc_id: float(distance) for doc_id, distance in (found or {}).items() if doc_id in side_entries}

    def _vector_half(self, index_results: Dict[str, Any], query_text: str, n_results: int, *,
                     side_distances: Optional[Dict[str, float]] = None) -> List[str]:
        """Doc ids nearest first: the index's KNN, merged by distance with the platform blob's (a tenant store)
        and a search's side pool.

        A doc both hold (a tenant index not yet rid of a platform copy) counts once, at its nearer distance.
        """
        def _first(values: Any) -> List[Any]:
            return list(values[0]) if isinstance(values, list) and values and isinstance(values[0], list) else list(values or [])

        ids = [str(x) for x in _first(index_results.get("ids"))]
        blob = self._catalog_blob
        retriever = self._hybrid_retriever
        with_blob = blob is not None and retriever is not None and self._blob_matches_query_embedding(blob)
        if not with_blob and not side_distances:
            return ids
        distances = [float(d) for d in _first(index_results.get("distances"))]
        nearest: Dict[str, float] = {}
        for doc_id, distance in zip(ids, distances + [1.0] * (len(ids) - len(distances))):
            nearest[doc_id] = min(distance, nearest.get(doc_id, distance))
        if blob is not None and retriever is not None and with_blob:
            for doc_id, distance in blob.search(retriever.embed_query(query_text), n_results):
                nearest[doc_id] = min(distance, nearest.get(doc_id, distance))
        for doc_id, distance in (side_distances or {}).items():
            nearest[doc_id] = min(distance, nearest.get(doc_id, distance))
        return [doc_id for doc_id, _ in sorted(nearest.items(), key=lambda kv: kv[1])[:n_results]]

    def is_initialized(self) -> bool:
        """Check if the vector store has been indexed."""
        return self._initialized


__all__ = ["FunctionDiscoveryVectorStore"]

