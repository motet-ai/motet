"""
Motet - Function Discovery Indexing

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    How documents get into a ``FunctionDiscoveryVectorStore``, as a mixin of
    the store. Each tool, workflow, command and skill becomes one document
    (its embedded text and an entry with name, description, keywords, scope
    keys, content hash, origin and source): ``_build_tool_item``,
    ``_build_workflow_item``, ``_build_command_item`` and
    ``_build_skill_item`` build them (command descriptions from
    ``CommandRegistration.description``; user workflows from the Redis
    catalog as ``workflow:{tenant_id}:{id}``; a skill's embedded text is its
    ``SKILL.md`` description, as ``skill:{skill_id}``). A tool's embedded
    text is ``tool_embedded_text``, which a person's own MCP tools are
    embedded with too (``motet.core.mcp.person_tool_vectors``).

    ``publish_source_snapshot`` replaces one source's documents (an MCP
    server, a bundle, a tenant's user workflows, the platform's built-ins)
    from an authoritative snapshot, rejecting stale revisions and updating
    the manifest without re-embedding when only descriptors changed. A
    worker adopts the published catalog; it never indexes from its own
    registries.

Dependencies:
    - motet.core.types: MemoryItem, the document a retriever writes
    - motet_sdk.bundle_types / motet.core.bundles.bundle_names: a doc id's namespace and the bundle that serves it
    - motet.core.commands.command_type_registry / motet.core.workflow:
      command and workflow metadata (imported where used)

Usage:
    class FunctionDiscoveryVectorStore(..., FunctionDiscoveryIndexingMixin, ...):
        ...

    store.publish_source_snapshot(...)  # one source's authoritative documents

Notes:
    - A tenant-scoped store writes and removes only ``origin=tenant``
      documents (``_may_write_doc``); the platform's arrive by Redis ``COPY``.
    - Entry descriptions are clipped to ``_ENTRY_DESCRIPTION_MAX_CHARS``: the
      manifest is loaded by every worker, and BM25 penalises long documents
      anyway.
    - An item with no registry scope is indexed ``*:*:*:*``. An item whose
      scope lookup fails is not indexed at all (warning
      ``function_discovery_scope_unresolved``): a failed lookup is never read
      as "visible to every tenant".
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Set, Tuple, cast
import hashlib
import json

import structlog
from motet_sdk.bundle_types import RESERVED_NAMESPACES, namespace_of
from motet.core.distributed.tenant_keys import normalize_tenant_id

from ..types import MemoryItem

logger = structlog.get_logger(__name__)


def tool_embedded_text(name: str, *, description: str, keywords: Optional[Iterable[str]], tool_schema: Any) -> str:
    """The text embedded for one tool: its name, description, keywords, parameter names and each parameter's
    ``name: description``.

    The name's underscores and dots become spaces, so the keyword half
    tokenizes ``core.memory_store`` as ``core``, ``memory``, ``store``.
    Parameters go in name order, so the same tool gives the same text (and
    the same ``embedding_input_hash``) in every process. A schema whose
    parameters cannot be read contributes none.
    """
    normalized_name = name.replace("_", " ").replace(".", " ")

    param_names: List[str] = []
    param_descriptions: List[str] = []
    if tool_schema:
        try:
            from types import SimpleNamespace

            from .schema_normalizer import ToolSchemaNormalizer

            tool = SimpleNamespace(name=name, tool_schema=tool_schema)
            param_names = sorted(ToolSchemaNormalizer.get_parameter_names(tool))
            properties = ToolSchemaNormalizer.get_full_schema(tool).get("properties", {})
            for pname in param_names:
                pdesc = properties.get(pname, {}).get("description")
                param_descriptions.append(f"{pname}: {pdesc}" if pdesc else pname)
        except Exception:
            pass  # param metadata extraction best-effort; continue with basic info

    searchable_parts = [normalized_name, description]
    if keywords:
        searchable_parts.extend(keywords)
    searchable_parts.extend(param_names)
    if param_descriptions:
        searchable_parts.extend(param_descriptions)
    return " ".join(searchable_parts)


class FunctionDiscoveryIndexingMixin:
    """Document building and full, incremental and source indexing for FunctionDiscoveryVectorStore."""

    # Cap on description text copied into an entry for keyword matching. Some MCP
    # servers ship multi-KB descriptions; the manifest is loaded by every worker
    # at startup, and BM25 length normalization penalizes long docs anyway.
    _ENTRY_DESCRIPTION_MAX_CHARS = 1000

    if TYPE_CHECKING:
        # The host store's state and methods (FunctionDiscoveryVectorStore and its other mixins).
        tenant_id: Optional[str]
        persist_dir: Any
        _initialized: bool
        _index_version: Optional[int]
        _id_to_entry: Dict[str, Dict[str, Any]]
        _removed_doc_ids: Set[str]
        _hybrid_retriever: Any
        _valkey_index_name: str
        _valkey_key_prefix: str

        def _may_write_doc(self, doc_id: str) -> bool: ...

        def _owned_origin(self) -> str: ...

        def _save_manifest(self, *, authoritative: bool = False) -> None: ...

        def _load_existing_index(self, shared_payload: Any = ..., shared_digest: Optional[str] = None) -> bool: ...

        def _initialize_hybrid_retriever(self) -> None: ...

    @staticmethod
    def inferred_source_id(doc_id: str, entry: Optional[Dict[str, Any]] = None, *, tenant_id: Optional[str]) -> Optional[str]:
        """A doc's source: its ``source_id`` tag, else derived from the doc id (full rebuilds do not tag).

        A bundle's doc is the source of the bundle that serves its name in ``tenant_id``'s catalog.
        """
        tagged = str((entry or {}).get("source_id") or "").strip()
        if tagged:
            return tagged
        raw = str(doc_id or "")
        if raw.startswith("tool:mcp."):
            # An MCP server's tools are its mcp bundle's (the bundle's name is the server id).
            rest = raw[len("tool:mcp.") :]
            service = rest.split(".", 1)[0]
            return f"bundle:{service}" if service else None
        if raw.startswith("workflow:") and raw.count(":") >= 2:
            # workflow:{tenant}:{user.*}
            parts = raw.split(":", 2)
            if len(parts) == 3 and parts[2].startswith("user."):
                return f"user_workflow:{parts[2]}"
        kind, sep, name = raw.partition(":")
        if not sep or kind not in ("tool", "workflow", "command", "skill"):
            return None
        if namespace_of(name):
            from motet.core.bundles.bundle_names import serving_bundle

            bundle = serving_bundle(name, tenant_id=tenant_id)
            return f"bundle:{bundle}" if bundle else None
        head, dot, _ = name.partition(".")
        if kind == "workflow" or (dot and head in RESERVED_NAMESPACES):
            return "platform"
        return None

    def publish_source_snapshot(
        self,
        *,
        source_id: str,
        revision: int,
        items: Dict[str, MemoryItem],
        entries: Dict[str, Dict[str, Any]],
    ) -> Dict[str, int]:
        """
        Replace one source's catalog membership from an authoritative snapshot.

        Writes / overwrites first, then deletes IDs owned by this source that
        are absent from the snapshot. Descriptor-only changes update the
        manifest without re-embedding. Stale revisions are rejected.
        """
        if not self._initialized or self._hybrid_retriever is None:
            raise RuntimeError(
                "function_discovery_source_publish_unavailable: store not initialized"
            )
        sid = str(source_id or "").strip()
        rev = int(revision)
        if not sid:
            raise ValueError("source_id is required")

        owned_ids = [
            doc_id
            for doc_id, entry in self._id_to_entry.items()
            if self.inferred_source_id(doc_id, entry, tenant_id=self.tenant_id) == sid and self._may_write_doc(doc_id)
        ]
        for doc_id in owned_ids:
            prev = int((self._id_to_entry.get(doc_id) or {}).get("source_revision") or 0)
            if prev > rev:
                logger.info(
                    "function_discovery_source_publish_stale",
                    source_id=sid,
                    revision=rev,
                    existing_revision=prev,
                    doc_id=doc_id,
                )
                return {
                    "added": 0,
                    "updated": 0,
                    "removed": 0,
                    "unchanged": 0,
                    "rejected": 1,
                }

        desired_ids = set(items.keys())
        to_write: List[str] = []
        descriptor_only = 0
        unchanged = 0
        for doc_id, item in items.items():
            if not self._may_write_doc(doc_id):
                continue
            new_entry = dict(entries.get(doc_id) or {})
            existing_entry = dict(self._id_to_entry.get(doc_id) or {})
            same_embed = bool(existing_entry) and existing_entry.get("embedding_hash") == new_entry.get(
                "embedding_hash"
            )
            same_desc = bool(existing_entry) and existing_entry.get("descriptor_hash") == new_entry.get(
                "descriptor_hash"
            )
            if same_embed and same_desc:
                existing_entry.update(
                    {
                        "source_id": sid,
                        "source_revision": rev,
                        "descriptor_hash": new_entry.get("descriptor_hash"),
                        "embedding_hash": new_entry.get("embedding_hash"),
                    }
                )
                self._id_to_entry[doc_id] = existing_entry
                unchanged += 1
                continue
            if same_embed:
                new_entry["source_id"] = sid
                new_entry["source_revision"] = rev
                self._id_to_entry[doc_id] = new_entry
                descriptor_only += 1
                continue
            to_write.append(doc_id)

        added = 0
        updated = 0
        if to_write:
            write_items = [items[doc_id] for doc_id in to_write]
            self._hybrid_retriever.add_documents_batch(
                [item.content for item in write_items],
                doc_ids=to_write,
                mode="unified",
            )
            for doc_id in to_write:
                entry = dict(entries[doc_id])
                entry["source_id"] = sid
                entry["source_revision"] = rev
                if doc_id in self._id_to_entry:
                    updated += 1
                else:
                    added += 1
                self._id_to_entry[doc_id] = entry

        to_remove = [doc_id for doc_id in owned_ids if doc_id not in desired_ids]
        removed = 0
        if to_remove:
            removed = self._remove_doc_ids(to_remove)

        self._index_version = len(self._id_to_entry)
        self._save_manifest()
        stats = {
            "added": added,
            "updated": updated + descriptor_only,
            "removed": removed,
            "unchanged": unchanged,
            "rejected": 0,
        }
        logger.info(
            "function_discovery_source_published",
            source_id=sid,
            revision=rev,
            tenant_id=self.tenant_id,
            **stats,
        )
        return stats

    # ------------------------------------------------------------------
    # Incremental indexing for event-driven MCP tool registration (ADR-0069)
    # ------------------------------------------------------------------

    def _compute_item_hash(self, item: "MemoryItem") -> str:
        """Compute a stable content hash for one indexed document."""
        payload = {
            "id": item.id,
            "content": item.content,
            "tags": sorted(item.tags or []),
            "metadata": item.metadata or {},
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _build_tool_item(
        self,
        name: str,
        tool: Any,
        *,
        record_entry: bool = True,
        scope_keys: Optional[List[str]] = None,
    ) -> Optional["MemoryItem"]:
        """
        Build a MemoryItem + _id_to_entry for a single tool.

        Returns None when the tool cannot be indexed (e.g. missing schema).
        Side-effect: updates ``self._id_to_entry``.
        """
        searchable_text = tool_embedded_text(
            name, description=tool.description, keywords=tool.keywords, tool_schema=tool.tool_schema,
        )

        is_mcp = name.startswith("mcp.")
        metadata: Dict[str, Any] = {
            "type": "tool",
            "tool_name": name,
            "category": tool.category or "general",
            "is_mcp": is_mcp,
            "scope_keys": list(scope_keys or ["*:*:*:*"]),
            # Carried so `_tool_entry_from_item` can build the searchable entry.
            # The keyword half of hybrid search reads these; without them it can
            # only match tokenized names.
            "description": self._clip_entry_description(tool.description),
            "keywords": list(tool.keywords or []),
        }

        if is_mcp:
            # Canonical MCP format: mcp.server_id.tool_name (dots)
            parts = name.split(".", 2)
            if len(parts) >= 2:
                metadata["mcp_service_id"] = parts[1]
                metadata["mcp_tool_name"] = parts[2] if len(parts) > 2 else name

        doc_id = f"tool:{name}"
        item = MemoryItem(
            id=doc_id,
            type="function_discovery",
            content=searchable_text,
            tags=[f"tool:{name}", f"category:{tool.category or 'general'}"],
            metadata=metadata,
        )
        if record_entry:
            self._id_to_entry[doc_id] = self._tool_entry_from_item(item)
        return item

    @classmethod
    def _clip_entry_description(cls, description: Optional[str]) -> str:
        """Bound description text stored per entry (see _ENTRY_DESCRIPTION_MAX_CHARS)."""
        text = str(description or "").strip()
        if len(text) <= cls._ENTRY_DESCRIPTION_MAX_CHARS:
            return text
        return text[: cls._ENTRY_DESCRIPTION_MAX_CHARS]

    def _tool_entry_from_item(self, item: "MemoryItem") -> Dict[str, Any]:
        """
        Build the persisted `_id_to_entry` record for a tool from its MemoryItem.

        Single source of truth for tool entry shape. Full reindex, incremental MCP
        sync, and bundle sync all route through here — they previously duplicated
        this dict, which is how `description` came to be missing on some paths.
        """
        meta = item.metadata or {}
        return {
            "type": "tool",
            "tool_name": meta.get("tool_name", ""),
            "category": meta.get("category", "general"),
            "is_mcp": bool(meta.get("is_mcp", False)),
            "mcp_service_id": meta.get("mcp_service_id"),
            "mcp_tool_name": meta.get("mcp_tool_name"),
            "scope_keys": list(meta.get("scope_keys") or ["*:*:*:*"]),
            "description": self._clip_entry_description(meta.get("description")),
            "keywords": list(meta.get("keywords") or []),
            "content_hash": self._compute_item_hash(item),
            # Ownership (ADR-0151): the platform's docs reach a tenant as its blob
            # copy; a tenant store writes origin=tenant on its own entries.
            "origin": self._owned_origin(),
        }

    @staticmethod
    def _scope_keys_or_unresolved(kind: str, name: str, get_scope: Any) -> Optional[List[str]]:
        """Scope keys for one item: ``["*:*:*:*"]`` when it has no scope, None when the lookup failed.

        A failed lookup is never read as "no scope": the caller skips the
        item, so a scoped tool is not indexed as visible to every tenant.
        """
        try:
            scope = get_scope(name) if callable(get_scope) else None
            sk = getattr(scope, "scope_keys", None) if scope is not None else None
            keys = list(cast(Iterable[str], sk())) if callable(sk) else []
        except Exception as e:
            logger.warning(
                "function_discovery_scope_unresolved",
                kind=kind,
                name=name,
                error=str(e),
                error_type=type(e).__name__,
                note="item not indexed (a failed scope lookup is not read as unscoped)",
                exc_info=True,
            )
            return None
        return keys or ["*:*:*:*"]

    def _resolve_tool_scope_keys(self, tool_registry: Any, name: str) -> Optional[List[str]]:
        """Scope keys for a tool from registry metadata; None when the lookup failed (skip the tool)."""
        return self._scope_keys_or_unresolved("tool", name, getattr(tool_registry, "get_scope", None))

    def _resolve_workflow_scope_keys(self, workflow_registry: Any, workflow_id: str) -> Optional[List[str]]:
        """Scope keys for a workflow from registry metadata; None when the lookup failed (skip it)."""
        return self._scope_keys_or_unresolved("workflow", workflow_id, getattr(workflow_registry, "get_scope", None))

    def _resolve_command_scope_keys(self, command_type: str) -> Optional[List[str]]:
        """Scope keys for a command type from the command registry; None when the lookup failed (skip it)."""
        from motet.core.commands.command_type_registry import command_type_registry

        return self._scope_keys_or_unresolved("command", command_type, command_type_registry.get_scope)

    def _remove_doc_ids(self, doc_ids: List[str]) -> int:
        """Remove a list of doc IDs from retriever + in-memory entry map."""
        if not doc_ids:
            return 0
        hybrid_rm = self._hybrid_retriever
        if hybrid_rm is None:
            return 0
        unique_doc_ids = sorted(set(doc_ids))
        hybrid_rm.remove_documents_batch(unique_doc_ids)
        for doc_id in unique_doc_ids:
            self._id_to_entry.pop(doc_id, None)
            self._removed_doc_ids.add(doc_id)
        self._index_version = (self._index_version or 0) - len(unique_doc_ids)
        self._save_manifest()
        return len(unique_doc_ids)

    def _build_workflow_item(
        self,
        workflow: Any,
        *,
        scope_keys: Optional[List[str]] = None,
        tenant_id: Optional[str] = None,
    ) -> Tuple[str, "MemoryItem", Dict[str, Any]]:
        """Build a MemoryItem + entry metadata for a single workflow."""
        from motet.core.workflow.user_catalog import (
            is_user_workflow_id,
            user_workflow_discovery_doc_id,
        )

        from motet.core.workflow import workflow_discovery_keywords

        workflow_id = str(getattr(workflow, "workflow_id", "") or "")
        workflow_function_name = f"workflow_{workflow_id}"
        normalized_function_name = workflow_function_name.replace("_", " ")
        description = self._clip_entry_description(getattr(workflow, "description", "") or "")
        keywords = workflow_discovery_keywords(workflow)
        searchable_parts = [
            getattr(workflow, "name", "") or "",
            description,
            normalized_function_name,
            *keywords,
        ]
        searchable_text = " ".join(part for part in searchable_parts if part)
        tid = normalize_tenant_id(tenant_id)
        if is_user_workflow_id(workflow_id):
            if not tid:
                meta = getattr(workflow, "metadata", None)
                if isinstance(meta, dict):
                    tid = normalize_tenant_id(meta.get("tenant_id"))
            if not tid:
                raise ValueError(
                    f"user workflow {workflow_id!r} requires tenant_id for discovery index"
                )
            doc_id = user_workflow_discovery_doc_id(tid, workflow_id)
        else:
            doc_id = f"workflow:{workflow_id}"
        item = MemoryItem(
            id=doc_id,
            type="function_discovery",
            content=searchable_text,
            tags=[f"workflow:{workflow_id}", f"function:{workflow_function_name}"],
            metadata={
                "type": "workflow",
                "workflow_id": workflow_id,
                "workflow_function_name": workflow_function_name,
                "name": workflow.name,
                "description": description,
                "keywords": list(keywords),
                "tenant_id": tid or None,
                "scope_keys": list(scope_keys or ["*:*:*:*"]),
            },
        )
        entry = {
            "type": "workflow",
            "workflow_id": workflow_id,
            "workflow_function_name": workflow_function_name,
            "name": workflow.name,
            "description": description,
            "keywords": list(keywords),
            "tenant_id": tid or None,
            "scope_keys": list(scope_keys or ["*:*:*:*"]),
            "content_hash": self._compute_item_hash(item),
            "origin": self._owned_origin(),
        }
        return doc_id, item, entry

    def _build_skill_item(
        self,
        skill_id: str,
        *,
        skill_name: str,
        description: str,
        scope_keys: List[str],
    ) -> Tuple[str, "MemoryItem", Dict[str, Any]]:
        """A skill's document: its description embedded, ``skill:{skill_id}``, from a bundle's publish.

        A skill is not callable, so it has no schema; ``core.tools_search``
        returns it in its own group, held to the turn's skill list.
        """
        doc_id = f"skill:{skill_id}"
        clipped = self._clip_entry_description(description)
        keys = list(scope_keys)
        item = MemoryItem(
            id=doc_id,
            type="function_discovery",
            content=clipped or skill_name,
            tags=[f"skill:{skill_id}"],
            metadata={"type": "skill", "skill_id": skill_id, "skill_name": skill_name, "scope_keys": keys},
        )
        entry = {
            "type": "skill",
            "skill_id": skill_id,
            "skill_name": skill_name,
            "description": clipped,
            "keywords": [],
            "scope_keys": keys,
            "content_hash": self._compute_item_hash(item),
            "origin": self._owned_origin(),
        }
        return doc_id, item, entry

    def _build_command_item(
        self,
        command_type: str,
        *,
        scope_keys: Optional[List[str]] = None,
        description: Optional[str] = None,
        schema: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, Optional["MemoryItem"], Optional[Dict[str, Any]]]:
        """Build a MemoryItem + entry metadata for a single distributed command type.

        Local rebuilds use the command registry. Source publishers (LCM) pass
        ``description`` / ``schema`` from worker descriptors so bundle commands
        index without being registered on the publisher process.
        """
        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.commands.command_data_registry import command_data_registry

        registration = command_type_registry.get(command_type)
        supplied_desc = self._clip_entry_description(description)
        supplied_schema = schema if isinstance(schema, dict) else None
        if registration is None and not supplied_desc and not supplied_schema:
            return f"command:{command_type}", None, None

        normalized_ct = command_type.replace("_", " ")
        data_class = None
        if registration is not None:
            data_class = getattr(registration, "data_class", None) or command_data_registry.get(
                command_type
            )
        # Tool-parity: discovery prose lives on the registration (#194).
        desc = self._clip_entry_description(
            getattr(registration, "description", None) if registration is not None else None
        )
        if not desc and registration is not None:
            # Soft fallback for hand-built registrations that omitted description.
            from motet.core.commands.command_type_registry import derive_command_description

            desc = self._clip_entry_description(
                derive_command_description(registration.implementation, data_class)
            )
        if not desc:
            desc = supplied_desc
        field_descriptions: List[str] = []
        field_names: List[str] = []

        if data_class:
            try:
                if hasattr(data_class, "model_fields"):
                    fields = data_class.model_fields
                elif hasattr(data_class, "__fields__"):
                    fields = data_class.__fields__
                else:
                    fields = {}

                for field_name, field_info in fields.items():
                    field_names.append(field_name)
                    field_desc = None
                    if hasattr(field_info, "description"):
                        field_desc = field_info.description
                    else:
                        nested_fi = getattr(field_info, "field_info", None)
                        if nested_fi is not None:
                            field_desc = getattr(nested_fi, "description", None)

                    if not field_desc:
                        try:
                            if hasattr(data_class, "model_json_schema"):
                                schema = data_class.model_json_schema()
                                properties = schema.get("properties", {})
                                if field_name in properties:
                                    field_desc = properties[field_name].get("description")
                        except Exception:
                            pass  # schema extraction best-effort; field may lack JSON schema

                    if field_desc:
                        field_descriptions.append(f"{field_name}: {field_desc}")
                    else:
                        field_descriptions.append(field_name)
            except Exception as e:
                logger.debug(
                    "function_discovery_field_extraction_failed",
                    command_type=command_type,
                    error=str(e),
                )
        elif supplied_schema:
            properties = supplied_schema.get("properties") or {}
            if isinstance(properties, dict):
                for field_name, field_info in properties.items():
                    field_names.append(str(field_name))
                    field_desc = None
                    if isinstance(field_info, dict):
                        field_desc = field_info.get("description")
                    if field_desc:
                        field_descriptions.append(f"{field_name}: {field_desc}")
                    else:
                        field_descriptions.append(str(field_name))

        searchable_parts = [normalized_ct]
        if desc:
            searchable_parts.append(desc)
        if field_names:
            searchable_parts.extend(field_names)
        if field_descriptions:
            searchable_parts.extend(field_descriptions)
        searchable_text = " ".join(searchable_parts)

        doc_id = f"command:{command_type}"
        item = MemoryItem(
            id=doc_id,
            type="function_discovery",
            content=searchable_text,
            tags=[f"command:{command_type}"],
            metadata={
                "type": "command",
                "command_type": command_type,
                "description": desc,
                "scope_keys": list(scope_keys or ["*:*:*:*"]),
            },
        )
        entry = {
            "type": "command",
            "command_type": command_type,
            "description": desc,
            "scope_keys": list(scope_keys or ["*:*:*:*"]),
            "content_hash": self._compute_item_hash(item),
            "origin": self._owned_origin(),
        }
        return doc_id, item, entry

