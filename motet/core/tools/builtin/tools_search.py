"""
Motet - Tools Search Builtin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Tools search builtin for the Motet distributed framework.
    Primary path: embedding / hybrid ranking via FunctionDiscoveryVectorStore
    (on-demand search for meta-tool progressive disclosure). Lexical
    substring/regex scan of registry.describe() (+ workflow schemas) is the
    fallback when the store is unavailable, when the caller requests regex
    search, or when mode=lexical.

    Search observations include full JSON schemas by default so the model can
    invoke matches via ``core.tool_call`` without admitting those schemas into
    the tools prefix.
    Results cover registry tools, ``workflow_*`` entries and agent skills.
    Workflows are left out when the agent's ToolFilter sets no_workflows /
    exclude_workflows. The ``include_workflows`` constructor flag is hidden
    from the LLM schema (``x-imf-hide-from-llm``) so the model cannot opt out
    of the workflow slice; tests and internal callers may still pass it.
    Skills come only from the turn's skill list (``turn_skills_for``), the
    same list the prompt catalog and ``core.activate_skill`` read, so the
    search never shows a skill activation would refuse; the hidden
    ``include_skills`` flag leaves them out (``catalog_matches_for_name``
    does, since ``core.tool_call`` cannot take a skill). A skill result has
    type ``skill``, its ``skill_id`` and a note to load it with
    ``core.activate_skill``, and no schema: a skill is not callable.
    Ranking is split by type: top ``limit`` tools plus up to 3 workflows and
    up to 3 skills (a group is cut to the matches scoring at least half the
    best tool's score). The assembled list puts the first tool, then
    workflows, then skills, then the remaining tools, so a run of close tool
    matches (a Playwright sibling wall) cannot hide a workflow or a skill.
    Tools and workflows are filtered by ToolFilter metadata when present.
    A caller's own MCP server can list tools its service's registered list
    lacks (``motet.core.mcp.person_tool_search``). Those rank with the
    catalog's tools as the search's side pool, match the lexical scan and
    the exact-name lookup, and answer with the description and parameters
    the caller's server listed; no other caller's search returns them.
    A query that is exactly a tool or workflow name, in canonical or wire
    form (``core__web_search``), puts that entry first.
    ``catalog_matches_for_name`` runs the same search for a name
    ``core.tool_call`` or ``core.tool_describe`` did not know and returns
    the matches with their schemas for the not-found error.

Dependencies:
    - re: Regular expression matching and pattern search
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - Tool registry and protocol system
    - WorkflowRegistry: canonical workflow tool schemas
    - motet.core.skills.turn_skills: the turn's skill list (skill visibility)
    - FunctionDiscoveryVectorStore: hybrid semantic ranking
    - motet.core.tools.meta_tool_policy: ToolFilter disclosure filter
    - motet.core.mcp.person_tool_search: the caller's added MCP tools (side pool)

Usage:
    from motet.core.tools.builtin.tools_search import run

    # Semantic search when the discovery store is live (schemas included)
    result = run(registry, {"query": "multi-step web research", "limit": 10})
    # A skill in the result: {"name": "pdf", "type": "skill", "skill_id": "acme.pdf",
    #                         "description": ..., "note": "... core.activate_skill ..."}

    # Force lexical substring scan
    result = run(registry, {"query": "http_get", "mode": "lexical"})

Notes:
    - Ranked results include ``similarity_score`` when the semantic path runs
    - Workflow hits use name ``workflow_<id>`` and category ``workflow``
    - Skill hits use the skill's ``name``; the semantic path ranks the
      skills bundles publish into the discovery catalog, the lexical path
      matches the turn's list (filesystem skills included)
    - Defaults ``include_schema=True`` for progressive disclosure
    - Omits tools/workflows excluded by the agent's ToolFilter
    - A device tool the person has no connected device for is not returned;
      the first one a search would have found stays as its name,
      ``unavailable`` and a note that says how the person connects a device
      (``motet.core.devices.presence.note_unoffered``)
    - The description says to search first for any tool not in the tool
      list, including one the user names, because catalog names are
      namespaced; without that, small models pass the user's short name
      ("the echo tool") straight to ``core.tool_call``
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import structlog
from pydantic import BaseModel, Field

from motet.core.mcp.user_tool_views import drop_tools_not_offered_to_user
from motet.core.oversight.tool_policy import mark_blocked
from motet.core.skills.registry import RegisteredSkill
from motet.core.skills.turn_skills import ACTIVATE_SKILL_TOOL, TurnSkills, turn_skills_for
from ..meta_tool_policy import (
    filter_described_tools,
    tool_filter_metadata_from_context,
)
from ..presentation import normalize_tool_name, workflow_id_from_tool_name
from ..protocol import ok, err
from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional
from motet.log_safety import content_shape

logger = structlog.get_logger(__name__)

# Observation quota: tools take ``limit``; workflows and skills are smaller
# reserved slices so an MCP family cannot hide a composed workflow or a skill.
_WORKFLOW_RESULT_CAP = 3
_SKILL_RESULT_CAP = 3
DEFAULT_LIMIT = 10
# How many skills the store is asked for: the group's cap, over-fetched for the turn-list filter.
SKILL_SEARCH_POOL = max(_SKILL_RESULT_CAP * 3, 10)
# A workflow or skill is kept when it scores at least this share of the best tool. For skills the tool
# search evaluation swept it (0.5 to 1.0): every higher floor cost both models accuracy and prevented no
# false activation, for 35 to 110 prompt tokens per search.
GROUP_SCORE_FLOOR_RATIO = 0.5
SKILL_TYPE = "skill"


class ToolsSearchParams(BaseModel):
    query: str = Field(
        description=(
            "Short phrase for what you are trying to do, e.g. 'navigate to a "
            "website and take a screenshot', not a keyword list like 'browse "
            "website fetch URL read web page'. An exact tool name (either "
            "form) returns that tool first. A substring or regex when "
            "mode='lexical' or regex=true."
        ),
    )
    fields: List[str] = Field(
        default_factory=lambda: ["name", "description", "category"],
        description=(
            "Fields for lexical search only: name, description, category, triggers. "
            "Ignored on the semantic path."
        ),
    )
    regex: bool = Field(
        default=False,
        description=(
            "Interpret query as regex if true (forces lexical path). "
            "Else intent phrase / substring."
        ),
    )
    mode: str = Field(
        default="auto",
        description=(
            "auto: semantic ranking when FunctionDiscoveryVectorStore is available, "
            "else lexical. semantic: require the store (error if unavailable). "
            "lexical: substring/regex registry scan only."
        ),
    )
    include_workflows: bool = Field(
        default=True,
        description=(
            "Internal only: include the separately ranked workflow_* slice. "
            "Hidden from the LLM schema. Agent policy uses ToolFilter."
        ),
        json_schema_extra={"x-imf-hide-from-llm": True},
    )
    include_skills: bool = Field(
        default=True,
        description=(
            "Internal only: include the turn's skills as their own group. "
            "Hidden from the LLM schema."
        ),
        json_schema_extra={"x-imf-hide-from-llm": True},
    )
    include_schema: bool = Field(
        default=True,
        description=(
            "Include each match's JSON schema in the observation (default True). "
            "Schemas in the observation let core.tool_call invoke the tool "
            "or workflow without adding it to this turn's tools array."
        ),
    )
    include_x_imf: bool = Field(
        default=False,
        description="Include each match's x-imf extensions (presentation, planner hints, resilience)",
    )
    limit: Optional[int] = Field(
        default=DEFAULT_LIMIT,
        description="Maximum matches to return (default 10).",
    )


def _matches(item: Dict[str, Any], params: ToolsSearchParams) -> bool:
    q = params.query
    if not q:
        return False
    vals: List[str] = []
    for f in params.fields:
        if f == "triggers":
            vs = item.get("triggers") or []
            vals.extend([str(v) for v in vs])
        else:
            vals.append(str(item.get(f, "")))
    text = "\n".join(vals)
    if params.regex:
        try:
            return re.search(q, text, re.IGNORECASE) is not None
        except Exception:
            return False
    return q.lower() in text.lower()


def _strip_optional_fields(
    item: Dict[str, Any], *, include_schema: bool, include_x_imf: bool
) -> Dict[str, Any]:
    if include_schema and include_x_imf:
        return item
    out = dict(item)
    if not include_schema:
        out.pop("schema", None)
    if not include_x_imf:
        out.pop("x-imf", None)
    return out


def _described_by_name(registry: ToolRegistry) -> Dict[str, Dict[str, Any]]:
    try:
        items = registry.describe()
    except Exception:
        return {}
    by_name: Dict[str, Dict[str, Any]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        name = it.get("name")
        if isinstance(name, str) and name:
            by_name[name] = it
    return by_name


def _result_limit(params: ToolsSearchParams) -> int:
    if params.limit is None:
        return DEFAULT_LIMIT
    return max(0, params.limit)


def tool_search_pool(limit: int) -> int:
    """How many tools the store is asked for: over-fetched so ToolFilter drops and missing describe entries do
    not starve ``limit``."""
    return max(limit * 3, 20)


def workflow_entries_by_name() -> Dict[str, Dict[str, Any]]:
    """Agent-callable workflows as describe-shaped entries, keyed by ``workflow_<id>``.

    The workflows the running command's caller may run (``list_visible_workflows``:
    core and bundle ones, and their saved ones read from the tenant's catalog),
    shared by search, ``core.tool_describe`` and ``core.tool_call``'s parameter
    check.
    """
    try:
        from ...workflow import WorkflowRegistry
        from ...workflow.user_catalog import caller_of, list_visible_workflows
    except Exception:
        return {}

    try:
        visible = {str(workflow.workflow_id): workflow for workflow in list_visible_workflows(caller_of())}
        schemas = WorkflowRegistry.export_canonical_schemas(workflows=list(visible.values())) or []
    except Exception as exc:
        logger.warning(
            "tools_search_workflow_export_failed",
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return {}

    by_name: Dict[str, Dict[str, Any]] = {}
    for schema in schemas:
        try:
            name = getattr(schema, "name", None)
            if not isinstance(name, str) or not name:
                continue
            workflow_id = workflow_id_from_tool_name(name)
            json_schema = getattr(schema, "json_schema", None) or {}
            if hasattr(json_schema, "model_dump"):
                json_schema = json_schema.model_dump()
            live = visible.get(workflow_id)
            keywords = live.discovery_keywords() if live is not None else []
            by_name[name] = {
                "name": name,
                "description": getattr(schema, "description", "") or "",
                "category": "workflow",
                "triggers": [],
                "priority": 0,
                "schema": dict(json_schema) if isinstance(json_schema, dict) else {},
                "data_types": [],
                "keywords": keywords,
                "expose_to_agents": True,
                "type": "workflow",
                "workflow_id": workflow_id,
            }
        except Exception as exc:
            logger.debug(
                "tools_search_workflow_describe_skip",
                error=str(exc),
                error_type=type(exc).__name__,
            )
    return by_name


def _observation_items(
    assembled: List[Dict[str, Any]], params: ToolsSearchParams
) -> List[Dict[str, Any]]:
    return [
        _strip_optional_fields(
            it,
            include_schema=params.include_schema,
            include_x_imf=params.include_x_imf,
        )
        for it in assembled
    ]


def _discovery_store(motet: Any) -> Any:
    if motet is None:
        return None
    store = getattr(motet, "function_discovery_store", None)
    if store is None:
        return None
    try:
        if hasattr(store, "is_initialized") and not store.is_initialized():
            return None
    except Exception:
        return None
    return store


def _attach_score(item: Dict[str, Any], score: Any) -> Dict[str, Any]:
    out = dict(item)
    if score is not None:
        try:
            out["similarity_score"] = float(score)
        except (TypeError, ValueError):
            pass
    return out


def _is_workflow_item(item: Dict[str, Any]) -> bool:
    if str(item.get("type") or "") == "workflow":
        return True
    return str(item.get("name") or "").startswith("workflow_")


def _item_score(item: Dict[str, Any]) -> Optional[float]:
    raw = item.get("similarity_score")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _above_floor(group: List[Dict[str, Any]], best_tool: Optional[float], ratio: float) -> List[Dict[str, Any]]:
    """``group`` without the scored matches below ``ratio`` of the best tool's score (unscored ones stay)."""
    if best_tool is None or best_tool <= 0:
        return group
    floor = best_tool * ratio
    return [it for it in group if (score := _item_score(it)) is None or score >= floor]


def assemble_typed_results(
    tools: List[Dict[str, Any]],
    workflows: List[Dict[str, Any]],
    skills: Optional[List[Dict[str, Any]]] = None,
    *,
    limit: int,
    workflow_cap: int = _WORKFLOW_RESULT_CAP,
    skill_cap: int = _SKILL_RESULT_CAP,
    score_floor_ratio: float = GROUP_SCORE_FLOOR_RATIO,
) -> List[Dict[str, Any]]:
    """
    Build the tools_search observation from separately ranked type lists.

    Returns top ``limit`` tools plus up to ``workflow_cap`` workflows and
    ``skill_cap`` skills. A workflow or skill scoring below
    ``score_floor_ratio`` of the best tool score is dropped (no-score lexical
    hits are kept). Layout is first tool, then workflows, then skills, then
    the remaining tools.
    """
    if limit <= 0:
        return []
    tools_out = [it for it in tools if not _is_workflow_item(it)][:limit]
    tool_scores = [s for s in (_item_score(t) for t in tools_out) if s is not None]
    best_tool = max(tool_scores) if tool_scores else None
    groups: List[Dict[str, Any]] = []
    for group, cap in (([it for it in workflows if _is_workflow_item(it)], workflow_cap), (list(skills or []), skill_cap)):
        groups.extend(_above_floor(group, best_tool, score_floor_ratio)[: max(0, min(cap, limit))])
    return tools_out[:1] + groups + tools_out[1:]


def _enrich_hits(
    hits: List[Any],
    *,
    tool_by_name: Dict[str, Dict[str, Any]],
    workflow_by_name: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for hit in hits or []:
        if not isinstance(hit, dict):
            continue
        hit_type = hit.get("type") or "tool"
        name = hit.get("name")
        if not isinstance(name, str) or not name or name in seen:
            continue
        if hit_type == "tool":
            described = tool_by_name.get(name)
        elif hit_type == "workflow":
            described = workflow_by_name.get(name)
            if described is None and isinstance(hit.get("workflow_id"), str):
                described = workflow_by_name.get(f"workflow_{hit['workflow_id']}")
                if described is not None:
                    name = described["name"]
        else:
            continue
        if described is None:
            continue
        seen.add(name)
        item = _attach_score(described, hit.get("similarity_score"))
        if "type" not in item:
            item["type"] = hit_type
        out.append(item)
    return out


def _turn_skills(motet: Any, params: ToolsSearchParams) -> TurnSkills:
    """The turn's skill list (empty without a context, or when the caller left skills out)."""
    if motet is None or not params.include_skills:
        return TurnSkills()
    return turn_skills_for(motet)


def skill_result(rec: RegisteredSkill, score: Any = None) -> Dict[str, Any]:
    """A skill as a search result: no schema, and how to load it."""
    return _attach_score({
        "name": rec.name,
        "type": SKILL_TYPE,
        "skill_id": rec.skill_id,
        "description": rec.description,
        "note": f"A skill, not a tool: load its instructions with {ACTIVATE_SKILL_TOOL} (name '{rec.name}').",
    }, score)


def _person_pool(motet: Any) -> Any:
    """The caller's added MCP tools as a side pool for the search (``mcp.person_tool_search``); None when none."""
    if motet is None:
        return None
    from motet.core.mcp.person_tool_search import person_tool_pool

    return person_tool_pool(motet, getattr(motet, "function_discovery_store", None))


def _search_kind(store: Any, kind: str, top_k: int, search_kwargs: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One kind's hits from the store; a failed search is logged and gives none (the other kinds still answer)."""
    try:
        return list(store.search_functions(top_k=top_k, search_types=[kind], **search_kwargs) or [])
    except Exception as exc:
        logger.warning("tools_search_kind_semantic_failed", kind=kind, error=str(exc), error_type=type(exc).__name__,
                       query_len=len(str(search_kwargs.get("query") or "")), exc_info=True)
        return []


def _added_tools(registry: ToolRegistry, pool: Any) -> Dict[str, Dict[str, Any]]:
    """The caller's added MCP tools as search answers, by name, without any name the registry holds."""
    if pool is None:
        return {}
    return {name: item for name, item in pool.described(registry).items() if registry.get(name) is None}


def added_tools_for_caller(registry: ToolRegistry) -> Dict[str, Dict[str, Any]]:
    """The tools only the calling person's own MCP servers list, in describe shape, by name ({} without a person).

    What ``core.tool_describe`` and ``core.tools_list`` show beside the registry's tools, for that person only.
    """
    return _added_tools(registry, _person_pool(get_motet_context_optional()))


def _semantic_search(
    registry: ToolRegistry,
    params: ToolsSearchParams,
    *,
    motet: Any,
    filter_meta: Optional[Dict[str, Any]],
    turn: TurnSkills,
    pool: Any = None,
    added: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """
    Rank tools/workflows/skills via FunctionDiscoveryVectorStore; enrich with schemas.

    Returns None when the store cannot serve this query (caller should fall back).
    """
    store = _discovery_store(motet)
    if store is None:
        return None

    limit = _result_limit(params)
    if limit == 0:
        return []

    search_kwargs = {
        "query": params.query,
        "tenant_id": getattr(motet, "tenant_id", None),
        "project_id": getattr(motet, "project_id", None),
        "principal_id": getattr(motet, "principal_id", None),
    }
    workflow_top_k = max(min(_WORKFLOW_RESULT_CAP, limit) * 3, 10)

    try:
        tool_hits = store.search_functions(
            top_k=tool_search_pool(limit),
            search_types=["tool"],
            # The caller's own added MCP tools rank with the catalog's tools (never with workflows or skills).
            **({"side_pool": pool} if pool is not None else {}),
            **search_kwargs,
        )
    except Exception as exc:
        logger.warning(
            "tools_search_semantic_failed",
            error=str(exc),
            error_type=type(exc).__name__,
            query_len=len(params.query or ""),
            exc_info=True,
        )
        return None

    workflow_hits = _search_kind(store, "workflow", workflow_top_k, search_kwargs) if params.include_workflows else []
    listed = {rec.skill_id: rec for rec in turn.skills}
    skill_hits = _search_kind(store, SKILL_TYPE, SKILL_SEARCH_POOL, search_kwargs) if listed else []

    tool_by_name = {**(added or {}), **_described_by_name(registry)}
    workflow_by_name = (
        workflow_entries_by_name() if params.include_workflows else {}
    )
    tool_items = drop_tools_not_offered_to_user(
        filter_described_tools(
            _enrich_hits(tool_hits or [], tool_by_name=tool_by_name, workflow_by_name={}),
            filter_meta,
        ),
        motet,
        note_device=True,
    )
    workflow_items = filter_described_tools(
        _enrich_hits(
            workflow_hits,
            tool_by_name={},
            workflow_by_name=workflow_by_name,
        ),
        filter_meta,
    )
    skill_items = [skill_result(listed[hit["skill_id"]], hit.get("similarity_score"))
                   for hit in skill_hits if hit.get("skill_id") in listed]
    assembled = assemble_typed_results(tool_items, workflow_items, skill_items, limit=limit)
    return _observation_items(assembled, params)


def _lexical_search(
    registry: ToolRegistry,
    params: ToolsSearchParams,
    *,
    filter_meta: Optional[Dict[str, Any]],
    motet: Any = None,
    turn: TurnSkills = TurnSkills(),
    added: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    try:
        items = list(registry.describe())
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    items.extend((added or {}).values())

    if params.include_workflows:
        items.extend(workflow_entries_by_name().values())

    items = drop_tools_not_offered_to_user(filter_described_tools(items, filter_meta), motet, note_device=True)
    tools: List[Dict[str, Any]] = []
    workflows: List[Dict[str, Any]] = []
    for it in items:
        if not _matches(it, params):
            continue
        enriched = dict(it)
        if _is_workflow_item(enriched):
            enriched.setdefault("type", "workflow")
            workflows.append(enriched)
        else:
            enriched.setdefault("type", "tool")
            tools.append(enriched)
    skills = [
        skill_result(rec) for rec in turn.skills
        if _matches({"name": rec.name, "description": rec.description, "category": SKILL_TYPE}, params)
    ]
    assembled = assemble_typed_results(tools, workflows, skills, limit=_result_limit(params))
    return _observation_items(assembled, params)


def _with_exact_name_first(
    registry: ToolRegistry,
    params: ToolsSearchParams,
    items: List[Dict[str, Any]],
    *,
    filter_meta: Optional[Dict[str, Any]],
    motet: Any,
    added: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Put the entry whose name the query is (canonical or wire form) first."""
    query = (params.query or "").strip()
    if params.regex or not query or any(ch.isspace() for ch in query):
        return items
    name = normalize_tool_name(query)
    if any(it.get("name") == name for it in items[:1]):
        return items
    exact = _described_by_name(registry).get(name) or (added or {}).get(name)
    if exact is None and params.include_workflows and name.startswith("workflow_"):
        exact = workflow_entries_by_name().get(name)
    if exact is None:
        return items
    allowed = drop_tools_not_offered_to_user(filter_described_tools([exact], filter_meta), motet)
    if not allowed:
        return items
    first = _observation_items([dict(allowed[0])], params)[0]
    rest = [it for it in items if it.get("name") != name or it.get("type") == SKILL_TYPE]
    return ([first] + rest)[: max(_result_limit(params), 1)]


def run(registry: ToolRegistry, params: Dict[str, Any]) -> Dict[str, Any]:
    """Search tools, workflows and the turn's skills by query (semantic when available; lexical fallback).

    A tool the organization's tool policy denies is listed as blocked (``mark_blocked``), never as missing.
    """
    try:
        p = ToolsSearchParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")

    mode = (p.mode or "auto").strip().lower()
    if mode not in {"auto", "semantic", "lexical"}:
        return err("mode must be one of: auto, semantic, lexical")

    motet = get_motet_context_optional()
    filter_meta = tool_filter_metadata_from_context(motet)
    turn = _turn_skills(motet, p)
    # The caller's own MCP tools their service's registered list lacks (None for a context with no person).
    pool = _person_pool(motet)
    added = _added_tools(registry, pool)

    # Regex / explicit lexical always use the registry (+ workflow) scan.
    force_lexical = p.regex or mode == "lexical"
    if not force_lexical and mode in {"auto", "semantic"}:
        ranked = _semantic_search(registry, p, motet=motet, filter_meta=filter_meta, turn=turn, pool=pool,
                                  added=added)
        if ranked is not None:
            return ok(mark_blocked(_with_exact_name_first(
                registry, p, ranked, filter_meta=filter_meta, motet=motet, added=added
            ), motet))
        if mode == "semantic":
            return err(
                "semantic search unavailable: FunctionDiscoveryVectorStore "
                "is not initialized in this worker context"
            )

    try:
        found = _lexical_search(registry, p, filter_meta=filter_meta, motet=motet, turn=turn, added=added)
        return ok(mark_blocked(_with_exact_name_first(
            registry, p, found, filter_meta=filter_meta, motet=motet, added=added
        ), motet))
    except RuntimeError as exc:
        return err(str(exc))


_NAME_MATCH_LIMIT = 3


def catalog_matches_for_name(
    registry: ToolRegistry, name: str, limit: int = _NAME_MATCH_LIMIT
) -> List[Dict[str, Any]]:
    """What a search for an unknown tool name finds: name, description and schema of each match.

    ``core.tool_call`` and ``core.tool_describe`` put these in their not-found
    error, so a model that guessed a short name ("echo" for
    ``mcp.everything_http_test.echo``) can retry with the exact name and
    parameters at once instead of searching first. The search is this
    module's ``run`` (same ranking, ToolFilter and per-user MCP views); the
    query is the part of the name after its namespace.
    """
    query = (name or "").rsplit(".", 1)[-1].strip()
    if not query:
        return []
    try:
        found = run(registry, {"query": query, "limit": limit, "include_skills": False})
    except Exception as exc:
        # The caller still returns its not-found error, with close names only.
        logger.warning(
            "tool_name_catalog_match_failed",
            tool_name=name,
            query=content_shape(query),
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return []
    if found.get("status") != "success":
        logger.warning(
            "tool_name_catalog_match_failed",
            tool_name=name,
            query=content_shape(query),
            error=found.get("error"),
        )
        return []
    return [
        {key: item[key] for key in ("name", "description", "schema", "blocked", "note") if key in item}
        for item in (found.get("result") or [])[:limit]
        if isinstance(item, dict) and item.get("name")
    ]


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.tools_search",
        description=(
            "Search Motet's live catalog of tools, workflows and agent skills and "
            "return each match's exact name and JSON schema. Use it before core.tool_call "
            "for any tool or workflow that is not in your tool list, including "
            "one the user names ('the calendar tool'): catalog names are namespaced "
            "(mcp.<server>.<tool>), so a short or guessed name cannot be "
            "called. Use it too before a task an agent skill may cover. Query "
            "with what you are trying to do (e.g. 'navigate to a website and "
            "take a screenshot'), not a keyword list ('browse website fetch URL "
            "read web page'). Returns the top matching tools plus up to 3 workflows "
            "(named workflow_<id>) and up to 3 skills, each with a similarity_score "
            "when ranked. Tools and workflows carry their full JSON schema; a "
            "skill (type skill) has none: load it with core.activate_skill, never "
            "core.tool_call. With no discovery "
            "store it falls back to a name/description substring match. Then "
            "call core.tool_call with a returned name and parameters matching "
            "its schema. Do not search for a tool already in your tool list; "
            "call it directly. For 'how do I ...' questions about Motet "
            "itself, or to find a command to schedule, use core.help instead."
        ),
        func=lambda p, _r=registry: run(_r, p),
        tool_schema=ToolsSearchParams,
        triggers=["tools_search:", "tool_search:", "search_tools:"],
        category="system",
        # Ranked best first, so the default head clip keeps the best matches;
        # a page of the registry is not an artifact.
        presentation={"activity": "Searching for tools", "offload_result": False},
        default_timeout_seconds=5.0,
        suggested_max_calls=2,
        cost_class="low",
        keywords=["search", "discover", "find", "tools", "capabilities", "mcp", "workflow", "skill"],
    )
