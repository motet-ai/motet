"""
Motet - Spawn Agents Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    Sub-agents as an ordinary tool: one, or several in parallel.

    The calling loop names concrete work items; each becomes one sub-agent
    running on its own Taskiq worker via the ``agent_loop`` command. Children write
    tokens and thinking to the parent task stream with ``{parent}.spawn-N``
    as ``agent_id``. Each child is claimed and registered at mint, and the
    spawn instruction is persisted as that conversation's first user
    message so Explorer can open the running child. The child is listed under
    the parent chat agent and follows up as ``core.subagent``. Results come back as a
    single observation, so the parent loop synthesizes them the way it
    handles any other tool result — holding the full turn context, and free
    to fan out again or act on what came back.

Dependencies:
    - agent_loop / AgentData: the sub-agent entry point; one worker task per task item
      so workers actually overlap
    - MotetContext.join: parallel dispatch and fan-in
    - motet.core.conversations.children: the child-conversation lifecycle
      (mint isolated id, claim + register, brief before the run, reply row and
      card pointer after) — this tool only brackets its agent_loop calls with it
    - tool_filter_metadata (delegated on the turn's metadata): the parent's
      ToolFilter snapshot, which sub-agents inherit so they cannot reach past
      what the parent agent was granted

Usage:
    Called by the model, not by Motet code:

        spawn_agents(tasks=[
            {"instruction": "Find current pricing for the Acme enterprise tier",
             "tools": ["core.http_get_browser"]},
            {"instruction": "Summarize published Acme outage postmortems from 2026",
             "tools": ["core.web_search"]},
        ])

    Returns one result block per task, in the order the tasks were given.

Notes:
    - A ``SpawnTask`` validator runs task tool names through
      ``normalize_tool_name``, so the wire form the parent model sees in its
      tool list (``core__web_search``) names the same tool as the canonical
      form.
    - **Each task declares the tools its sub-agent needs.** Inheriting only the
      parent's filter left every child in discovery mode, starting blind and
      spending its whole budget on ``core.tools_search`` / ``core.tool_call``
      before reaching any real work — observed live, with all three children of
      a fan-out returning nothing after 3m52s while the parent then redid the
      work itself. Declared names become the child's ``required_tools``, which
      discovery force-includes, so the child holds real schemas immediately.

    Copying the parent's *resolved* tools is not available as an alternative:
    under progressive disclosure nobody holds a resolved list. The
    conversation shortlist is deliberately a small frozen bag of meta tools, so the parent reaches ``core.http_get_browser``
    through ``core.tool_call`` as well. Only the calling model knows what a
    given slice of work needs, so it is asked.
    - **Declaring is the child's catalog, bounded by the parent's grant.**
      Resolved schemas are passed as ``AgentData.tools``, so the loop skips
      discovery and does not admit ``core.tools_search`` / ``core.tool_call``.
      Names the parent could not use (and the always-sticky meta tools) are
      dropped rather than honored. An undeclared task still runs discovery.
      ``discover=True`` on a task is the opt-in that keeps discovery even
      when tools were declared: the names stay a ``required_tools`` pin,
      ``tools_search`` / ``tool_call`` stay available, and the child gets
      the discovery worker brief. Default remains the cage.
    - **Recursion is blocked by tool subtraction, not a depth counter.**
      Sub-agents inherit the parent's filter with ``core.spawn_agents`` added to
      ``exclude_tools``, so a child cannot fan out again. Depth 3 at width 10
      would be 1000 agents.
    - **Discovery-mode agents only.** Fan-out rests on progressive disclosure: children inherit a filter and reach the catalog through
      ``core.tools_search``. A parent whose ToolFilter is prefix/explicit/category
      has no delegable filter snapshot, and inventing one would either widen the
      child's reach past the parent's grant or silently narrow it, so the call is
      refused instead.
    - Handback tools are never inherited: they suspend the *turn*, and
      a sub-agent has nowhere to hand back to. Enforcement is structural rather
      than a name filter — they arrive as caller-supplied schemas rather than
      registry entries, so a child that is passed no handback fields cannot
      surface them through discovery.
    - **Children get a static worker system prompt, not the Motet assistant
      fallback.** Children receive a static worker system prompt, not
      ``_build_agentic_system_prompt``. The worker string comes from
      ``core.subagent`` (rails included) and is identical for every child so
      sibling first-call prefixes stay cacheable; declared tool
      names stay on ``required_tools``, not interpolated into the prompt. The
      loop's trailing wrap-up (remaining rounds) is shared with parent turns.
    - **The live observation is the children's write-ups.** Each entry
      keeps ``task`` / ``status`` / ``response`` / ``tools_used`` /
      ``stop_reason`` with the full ``final_response``. A ``text`` field
      on the envelope is that same content as prose so the parent loop
      does not have to ``artifact_read`` to see what it already paid
      for. A copy is still stored as a tool artifact so the 8k
      observation clip has somewhere to point. Children write tokens and
      thinking to the parent task stream with their own ``agent_id``
      (``{parent}.spawn-N``) so the chat UI can attribute each slice.
      Child snapshot-tool
      *keys* (``http_get`` / ``http_get_browser`` / ``web_search``) are
      returned in ``meta`` so the parent can refuse the same call this
      turn. The parent does not receive the child's page body; an
      inherited hit points at this observation, not a missing local
      fetch.       Successful write-ups are stored as the first turn of an isolated
      child conversation (opaque ``iso-…`` id with parent/root pointers), registered so they
      appear in the conversation list. The parent turn keeps a slim
      card pointer (``meta.spawn_children`` on the tool envelope) rather
      than nested assistant rows. The parent loop copies those pointers
      onto the turn result so finalize can persist them on the parent
      transcript. Provider thinking, tool summaries, and cost on the child
      turn are for conversation reload and are not replayed as
      assistant content on the parent.
    - A child's kept workspaces (its code workspace and each skill's) are
      the parent conversation's (``workspace_exec.resolve_workspace``), so
      children read the files the parent made and the parent sees theirs.
    - **The person can write to a running child** in its conversation: the
      child holds it (``AgentData.holds_conversation``), reads the message at
      its next step, and stores its own reply. Its row carries
      ``person_messages``, and the observation shows them above the
      write-up, so the parent knows the child was redirected.
    - Width is capped by ``MAX_FANOUT_WIDTH``. Over the cap the call is rejected
      with the limit stated, rather than silently truncating declared work.
    - **Partial failure is recovered, not propagated.** ``join`` raises when any
      child fails even with ``fail_fast=False`` — that flag stops sibling
      cancellation, not the raise — and the branches that did succeed are on
      ``GatherExecutionError.partial_results`` in the same unwrapped shape as a
      successful join. If *every* branch fails the tool call itself errors, so
      the model does not read failure text as findings.
"""

from __future__ import annotations

from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator

from motet.core.agents.registry import (
    CORE_SUBAGENT_ID,
    AgentConfig,
    builtin_subagent_config,
    get_agent_registry,
)
from motet.core.types import AUTHORED_PROMPT_KEY, Message

from ..name_hints import model_tool_name
from ..presentation import normalize_tool_name
from ..protocol import err, ok
from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional

logger = structlog.get_logger(__name__)

TOOL_NAME = "core.spawn_agents"
#: Tools a sub-agent never has: it starts no sub-agents, so it has none to write to.
NOT_FOR_SUBAGENTS = (TOOL_NAME, "core.ask_agent", "core.message_agent", "core.start_conversation")

# A shell handed to a sub-agent brings its process tool, as the shell does in the parent's own turn: a command too
# long for the shell needs it, and other agents' commands wait for a shell command and not for a process.
SHELL_BRINGS = {"core.code_shell": "core.code_process", "core.skill_shell": "core.skill_process"}

# Width rail. Each task is a worker slot held for the duration of the fan-out,
# so an unbounded list starves the pool until gather timeout (ADR-0023 Risk 5).
MAX_FANOUT_WIDTH = 8

# Stop reasons that mean the child ran out of road rather than answering —
# unless the loop finalized a tools-off write-up (``finalized=True``), in
# which case final_response is findings, not scaffolding.
INCOMPLETE_STOP_REASONS = frozenset(
    {
        "max_iterations",
        "max_model_calls",
        "max_cost",
        "max_prompt_tokens",
        "max_tool_time",
        "stalled",
        "error",
    }
)


def spawn_child_id(parent_agent_id: str, index: int) -> str:
    """Qualified id for a spawn_agents child: ``{parent}.spawn-N`` (0-based index)."""
    return f"{parent_agent_id}.spawn-{index + 1}"


def _persist_spawn_children(
    motet: Any,
    parent_agent_id: str,
    tasks: Sequence[Any],
    entries: List[Dict[str, Any]],
    child_cids: Sequence[str],
    child_ids: Sequence[str],
    brief_written: Optional[Set[str]] = None,
    replies_stored: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Persist each successful child reply the child did not store itself, and return parent pointers."""
    if not getattr(motet, "memory", None):
        return []
    from motet.core.conversations.children import (
        complete_child_conversation,
        parent_registry_scope,
    )

    registry_agent, surface_id = parent_registry_scope(motet, parent_agent_id)
    written = brief_written or set()
    pointers: List[Dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if entry.get("status") != "success":
            continue
        text = str(entry.get("response") or "").strip()
        if not text:
            continue
        if index >= len(child_cids):
            continue
        child_cid = child_cids[index]
        if not child_cid:
            continue
        instruction = ""
        if index < len(tasks):
            instruction = str(getattr(tasks[index], "instruction", "") or "").strip()
        if not instruction:
            instruction = str(entry.get("task") or "").strip()
        pointer = complete_child_conversation(
            motet,
            child_cid=child_cid,
            reply_text=text,
            instruction=instruction,
            title=getattr(tasks[index], "title", "") if index < len(tasks) else "",
            registry_agent_id=registry_agent,
            pointer_agent_id=child_ids[index],
            surface_id=surface_id,
            brief_written=child_cid in written,
            thinking_text=str(entry.get("thinking_text") or "") or None,
            thinking_ms=entry.get("thinking_ms"),
            model_calls=entry.get("model_calls"),
            tool_summaries=entry.get("tool_summaries") or None,
            cost_usd=entry.get("cost_usd"),
            reply_stored=child_cid in (replies_stored or set()),
        )
        if pointer:
            pointers.append(pointer)
    return pointers


#: A sub-agent chat's given title, at most.
MAX_TITLE_CHARS = 60


class SpawnTask(BaseModel):
    """One unit of fan-out work: what to do, and what to do it with."""

    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(
        ...,
        description=(
            "Self-contained instruction for one sub-agent. The sub-agent sees "
            "only this text, not the conversation, so name any context it needs."
        ),
    )
    title: str = Field(
        default="",
        description=(
            "A few words that name this sub-agent's chat in the user's list, telling it apart from the others, "
            "such as 'Acme pricing'. Without one the chat is named after the instruction's first words."
        ),
    )
    tools: List[str] = Field(
        default_factory=list,
        description=(
            "Exact tool names this sub-agent may use, as your tool list shows "
            "them (core.web_search) or as core.tools_search returned them. "
            "Naming them is the child's catalog — it cannot search for more "
            "unless discover is true. Leave empty only if the work needs no "
            "tools: a sub-agent that has to go find its own tools usually "
            "spends its whole budget doing so and returns nothing. Names you "
            "cannot use yourself are ignored. core.code_shell brings "
            "core.code_process with it, for a command too long for the shell."
        ),
    )
    discover: bool = Field(
        default=False,
        description=(
            "Opt in to catalog search for this task. Default is false: named "
            "tools are the child's only catalog. Set true only when the slice "
            "may need tools you cannot name in advance; the child can then "
            "spend its budget searching. Declared names are still pinned so "
            "they show up immediately."
        ),
    )

    @field_validator("title")
    @classmethod
    def _short_title(cls, value: str) -> str:
        """One line, cut to what the chat list shows rather than refused."""
        return " ".join(value.split())[:MAX_TITLE_CHARS]

    @property
    def chat_title(self) -> str:
        return self.title or self.instruction

    @field_validator("tools")
    @classmethod
    def _canonical_tool_names(cls, value: List[str]) -> List[str]:
        """The model copies names from its tool list, in wire form; filters hold canonical names."""
        return [normalize_tool_name(name) for name in value]


class SpawnAgentsParams(BaseModel):
    """Parameters for the parallel sub-agent fan-out tool.

    This declares the schema the model sees, and — because ``tool_execution``
    validates parameters against it before entering the tool — it is also the
    effective gate on shape and count. Advertising ``minItems`` / ``maxItems``
    is what keeps violations rare in the first place; ``run_spawn_agents``
    re-checks only for callers that bypass this layer.
    """

    model_config = ConfigDict(extra="forbid")

    tasks: List[SpawnTask] = Field(
        ...,
        description=(
            "Work items, one sub-agent each. Several run in parallel, so they "
            "must not depend on each other's results."
        ),
        min_length=1,
        max_length=MAX_FANOUT_WIDTH,
    )
    wait: bool = Field(
        default=True,
        description=(
            "True returns every result together once all sub-agents have finished. "
            "False returns their conversation ids at once and lets you go on "
            "working: each result comes to you by itself when that sub-agent is "
            "done, and core.message_agent can tell a running one something. Use "
            "false when there is something useful to do meanwhile, or when one "
            "result may change what the others should do."
        ),
    )

    @field_validator("tasks", mode="before")
    @classmethod
    def _accept_bare_instructions(cls, value: Any) -> Any:
        """Tolerate ``tasks: ["do a", "do b"]`` from models that skip the object form.

        The advertised schema is objects, because that is what prompts the model
        to declare tools at all. Coercing the string form keeps a reasonable call
        from failing validation over shape.
        """
        if isinstance(value, list):
            return [{"instruction": v} if isinstance(v, str) else v for v in value]
        return value


def _subagent_config() -> AgentConfig:
    """Live ``core.subagent`` config, or the shipped builtin if unregistered."""
    try:
        cfg = get_agent_registry().get(CORE_SUBAGENT_ID)
        if cfg is not None:
            return cfg
    except Exception as exc:
        logger.warning("spawn_agents_subagent_config_unread", error=str(exc), error_type=type(exc).__name__)
    return builtin_subagent_config()


def _child_conversation_history(*, discover: bool = False) -> List[Message]:
    """Worker brief from ``core.subagent`` so first turn and follow-up match.

    Two static strings, one per grant, so siblings that share a mode keep a
    cacheable prefix. The child's static rails are in the string; live
    remaining counts arrive as the loop's trailing wrap-up. Declared tool
    names are not interpolated — they land on ``required_tools`` and, when
    caged, on ``AgentData.tools``.
    """
    cfg = _subagent_config()
    prompt = str(cfg.system_prompt or "")
    if discover:
        meta = cfg.metadata if isinstance(cfg.metadata, dict) else {}
        stored = meta.get("discovery_system_prompt")
        if stored:
            prompt = str(stored)
    return [Message(role="system", content=prompt, metadata={AUTHORED_PROMPT_KEY: True})]


def _subagent_loop_rails() -> Dict[str, Any]:
    """First-turn loop rails from the registered ``core.subagent``."""
    cfg = _subagent_config()
    meta = cfg.metadata if isinstance(cfg.metadata, dict) else {}
    raw_tool_time = meta.get("max_tool_time_ms")
    try:
        max_tool_time_ms = int(raw_tool_time) if raw_tool_time is not None else None
    except (TypeError, ValueError):
        max_tool_time_ms = None
    return {
        "max_iterations": int(cfg.max_iterations),
        "max_tools": int(cfg.max_tools),
        "max_cost_usd": cfg.max_cost_usd,
        "max_prompt_tokens": cfg.max_prompt_tokens,
        "max_tool_time_ms": max_tool_time_ms,
    }


def _always_sticky_tool_names() -> frozenset:
    """Deferred: importing tool_shortlist at module load reorders the registry."""
    from ...reasoning.react.tool_shortlist import ALWAYS_STICKY_TOOL_NAMES

    return frozenset(ALWAYS_STICKY_TOOL_NAMES)


def _allowed_declared_tools(
    parent_filter_metadata: Dict[str, Any],
    declared_tools: Sequence[str],
) -> List[str]:
    """Declared names the parent could itself call, minus discovery meta tools."""
    excluded = {
        *(parent_filter_metadata.get("exclude_tools") or []),
        *NOT_FOR_SUBAGENTS,
        *_always_sticky_tool_names(),
    }
    return list(dict.fromkeys(name for name in declared_tools if name and name not in excluded))


def resolve_child_tool_schemas(motet: Any, names: Sequence[str]) -> Optional[List[Any]]:
    """Export canonical schemas for *names*. ``None`` means do not cage.

    An empty export must not become ``tools=[]``: that is an explicit no-tools
    turn, not discovery. Falling back to ``None`` keeps the required_tools pin
    and lets the child search — worse than a cage, better than a mute worker.

    Also used by ``agent_turn`` to rebuild the spawn tool cage from the
    child's stored spawn contract on follow-up turns.
    """
    if not names:
        return None
    registry = getattr(motet, "tools", None)
    if registry is None:
        return None
    from motet.core.tools.schema_exporter import ToolSchemaExporter

    exporter = ToolSchemaExporter(
        registry=registry,
        function_discovery_store=getattr(motet, "function_discovery_store", None),
    )
    schemas = exporter.export_canonical(
        preselected_tools=list(names),
        max_tools=len(names),
    )
    return schemas or None


def _child_filter_metadata(
    parent_filter_metadata: Dict[str, Any],
    declared_tools: Sequence[str] = (),
    *,
    caged: bool = False,
) -> Dict[str, Any]:
    """
    Parent's ToolFilter snapshot with ``core.spawn_agents`` subtracted.

    When *caged*, declared names are the child's catalog: they become
    ``required_tools`` and the always-sticky discovery tools are excluded so
    ``core.tool_call`` cannot reopen the parent's grant. When not caged
    (undeclared, or schemas failed to resolve), declared names stay a
    ``required_tools`` pin and discovery remains.

    ADR-0138 decision 6: recursion is bounded here rather than by a depth
    counter. The same subtraction is why a task cannot declare
    ``core.spawn_agents`` back into existence.

    Handback tools need no entry in this list. They are caller-supplied schemas
    injected from ``AgenticLoopData.handback_tools``, not registry entries, so a
    child that is never handed them cannot discover them — the AgentData built
    below passes no handback fields.
    """
    sticky = _always_sticky_tool_names()
    child = dict(parent_filter_metadata)
    excluded = {*(child.get("exclude_tools") or []), *NOT_FOR_SUBAGENTS}
    if caged:
        excluded.update(sticky)
    child["exclude_tools"] = sorted(excluded)

    if caged:
        child["required_tools"] = _allowed_declared_tools(
            parent_filter_metadata, declared_tools
        )
        return child

    pinned = [
        name
        for name in (*(child.get("required_tools") or []), *declared_tools)
        if name and name not in excluded and name not in sticky
    ]
    child["required_tools"] = list(dict.fromkeys(pinned))
    return child


def _normalize_tasks(raw_tasks: Any) -> List[SpawnTask]:
    """Coerce the ``tasks`` payload into SpawnTask objects, dropping blanks.

    Accepts the object form, the bare-string form, and already-constructed
    SpawnTask instances, because this function is reached both through
    ``tool_execution`` (validated) and by direct calls (not).
    """
    if not isinstance(raw_tasks, list):
        return []

    tasks: List[SpawnTask] = []
    for item in raw_tasks:
        if isinstance(item, SpawnTask):
            candidate = item
        elif isinstance(item, str):
            candidate = SpawnTask(instruction=item)
        elif isinstance(item, dict):
            instruction = item.get("instruction")
            if not isinstance(instruction, str):
                continue
            declared = item.get("tools")
            candidate = SpawnTask(
                instruction=instruction,
                title=str(item.get("title") or ""),
                tools=[str(t) for t in declared if str(t or "").strip()]
                if isinstance(declared, list)
                else [],
                discover=bool(item.get("discover")),
            )
        else:
            continue

        instruction = candidate.instruction.strip()
        if instruction:
            tasks.append(
                SpawnTask(
                    instruction=instruction,
                    title=candidate.title,
                    tools=list(candidate.tools),
                    discover=candidate.discover,
                )
            )
    return tasks


def _summarize(result: Any) -> str:
    """Pull the answer text out of an agent result."""
    if isinstance(result, dict):
        for key in ("final_response", "content", "response"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


def _thinking_text(result: Any) -> str:
    """Display-only reasoning from a child loop result."""
    from motet.core.orchestration.turn.complete import extract_thinking_text

    return extract_thinking_text(result) or ""


def _thinking_ms(result: Any) -> Optional[int]:
    """How long a child loop thought, in milliseconds, or None."""
    from motet.core.orchestration.turn.complete import extract_thinking_ms

    return extract_thinking_ms(result)


def _model_calls(result: Any) -> List[Dict[str, Any]]:
    """A child loop's model calls as their activity rows read."""
    from motet.core.orchestration.turn.complete import extract_model_calls

    return extract_model_calls(result) or []


def _tool_summaries(result: Any) -> List[Dict[str, Any]]:
    """Display-only tool name/status/preview rows from a child loop result."""
    from motet.core.orchestration.turn.complete import extract_tool_summaries
    from motet.core.reasoning.react.loop_results import summarize_tool_results

    stored = extract_tool_summaries(result)
    if stored:
        return stored
    if not isinstance(result, dict):
        return []
    candidates: List[Any] = [result]
    for key in ("data", "result"):
        nested = result.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
    for candidate in candidates:
        rows = summarize_tool_results(candidate.get("tool_results") or [])
        if rows:
            return rows
    return []


def _cost_usd(result: Any) -> Optional[float]:
    """Priced loop cost from a child result, or None when unpriced."""
    from motet.core.orchestration.turn.complete import extract_turn_cost

    return extract_turn_cost(result)


def _stop_reason(result: Any) -> str:
    """How the sub-agent's loop ended, per the loop's terminal contract."""
    if isinstance(result, dict):
        value = result.get("stop_reason")
        if isinstance(value, str):
            return value
    return ""


def _tools_used(result: Any) -> List[str]:
    """Tool names a sub-agent actually ran, for the observation's provenance.

    Rail stops leave ``tool_results`` empty. ``executed_signatures`` still
    names every Motet-tool call as ``tool_name:hash``.
    """
    if not isinstance(result, dict):
        return []
    names = [
        str(name)
        for entry in (result.get("tool_results") or [])
        if isinstance(entry, dict) and entry.get("status") == "success"
        for name in [entry.get("tool_name")]
        if name
    ]
    if not names:
        for signature in result.get("executed_signatures") or []:
            if not isinstance(signature, str) or ":" not in signature:
                continue
            names.append(signature.split(":", 1)[0])
    return list(dict.fromkeys(names))


def child_answer(raw: Any) -> Dict[str, Any]:
    """What a sub-agent's loop answered, as its row holds it; empty when it stopped without an answer."""
    writeup = _summarize(raw)
    finalized = isinstance(raw, dict) and bool(raw.get("finalized")) and bool(writeup)
    if _stop_reason(raw) in INCOMPLETE_STOP_REASONS and not finalized:
        # Scaffolding text ("Maximum iterations reached…"), not an answer.
        # A successful tools-off finalize is findings and is counted as one.
        return {}
    return {
        "response": writeup,
        "tools_used": _tools_used(raw),
        "stop_reason": _stop_reason(raw),
        "thinking_text": _thinking_text(raw),
        "thinking_ms": _thinking_ms(raw),
        "model_calls": _model_calls(raw),
        "tool_summaries": _tool_summaries(raw),
        "cost_usd": _cost_usd(raw),
    }


def collect_snapshot_state(results: Sequence[Any]) -> tuple[Dict[str, Any], List[str]]:
    """Merge snapshot-tool cache entries from every child loop result."""
    from ..cache_control import inherit_snapshot_cache

    merged_cache: Dict[str, Any] = {}
    merged_signatures: List[str] = []
    for raw in results:
        if not isinstance(raw, dict) or raw.get("_error"):
            continue
        inherit_snapshot_cache(
            merged_cache,
            merged_signatures,
            raw.get("observation_cache"),
            raw.get("executed_signatures"),
        )
    return merged_cache, merged_signatures


def store_full_fan_in(motet: Any, full_entries: List[Dict[str, Any]]) -> Optional[str]:
    """Persist uncapped results so the parent can artifact_read the rest."""
    store = getattr(motet, "artifact_store", None)
    if store is None or not hasattr(store, "put"):
        return None
    try:
        from motet.core.artifacts import ArtifactKind

        metadata = {
            "source": TOOL_NAME,
            "task_id": getattr(motet, "task_id", None),
            "conversation_id": getattr(motet, "conversation_id", None),
        }
        artifact_id: Optional[str] = store.put(
            payload={"results": full_entries},
            content_type="application/json",
            metadata={k: v for k, v in metadata.items() if v is not None},
            kind=ArtifactKind.TOOL_ARTIFACT,
        )
        return artifact_id
    except Exception as exc:
        logger.warning(
            "spawn_agents_artifact_store_failed",
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return None


def _format_observation(res: Dict[str, Any]) -> str:
    """Parent-visible prose: every child's write-up, in task order."""
    if res.get("status") != "success":
        return f"spawn_agents(error={res.get('error')})"
    inner = res.get("result")
    if not isinstance(inner, dict):
        return "spawn_agents(ok)"
    started = inner.get("started")
    if isinstance(started, list):
        rows = [f"{index}. {row.get('conversation_id')}: {row.get('title')}" for index, row in enumerate(started, start=1)]
        return "\n".join([str(inner.get("note") or ""), *rows])
    return format_observation(inner.get("results") or [])


def format_observation(rows: Sequence[Any]) -> str:
    """The write-ups of some sub-agents as prose, in order."""
    lines: List[str] = []
    for index, entry in enumerate(rows, start=1):
        if not isinstance(entry, dict):
            continue
        status = entry.get("status") or "unknown"
        reason = entry.get("stop_reason") or ""
        header = f"{index}. [{status}] {entry.get('task') or ''}"
        if reason:
            header += f" ({reason})"
        lines.append(header.strip())
        if entry.get("child_conversation_id"):
            lines.append(f"conversation_id: {entry['child_conversation_id']}")
        told = entry.get("person_messages") or []
        if told:
            lines.append("The person wrote to this sub-agent while it worked, and its result follows that:")
            lines.extend(f"- {text}" for text in told)
        response = str(entry.get("response") or "").strip()
        if response:
            lines.append(response)
        elif entry.get("error"):
            lines.append(str(entry.get("error")))
        lines.append("")
    return "\n".join(lines).strip()


def run_spawn_agents(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Run each task as a parallel sub-agent and return their results together.

    Args:
        params: ``{"tasks": [{"instruction": ..., "tools": [...]}, ...]}``
            validated against SpawnAgentsParams. Bare instruction strings are
            accepted and coerced.

    Returns:
        Tool protocol envelope. On success, ``result.results`` holds one
        row per task in submission order: ``task``, full ``response``,
        ``tools_used``, ``stop_reason``, and a ``status`` of ``success``,
        ``incomplete`` (budget/stall without a finalized write-up), or
        ``error``. Only ``success`` rows carry response text. Envelope
        ``text`` is the same write-ups as prose for the parent
        observation. A copy is stored on ``result.artifact_id`` when the
        store is available so an 8k clip still has a pointer. Child
        snapshot-tool cache entries and parent card pointers
        (``meta.spawn_children``) are in ``meta`` for the parent loop
        to inherit. The call errors when no child answered, so an
        all-empty fan-out cannot read as findings.
    """
    # In the normal path these checks do not fire: tool_execution validates
    # parameters against the registered SpawnAgentsParams schema first, so a
    # bad shape or count is already rejected with Pydantic's wording. They stay
    # for the two cases that reach here anyway — direct `run_spawn_agents`
    # calls, which skip that layer, and whitespace-only instructions, which
    # satisfy `minItems: 1` and so are invisible to the schema.
    if not isinstance(params.get("tasks"), list):
        return err("spawn_agents requires a 'tasks' list of work items.")

    tasks = _normalize_tasks(params.get("tasks"))
    in_background = params.get("wait") is False
    if not tasks:
        return err("spawn_agents needs at least 1 non-empty task.")
    if len(tasks) > MAX_FANOUT_WIDTH:
        # Reject rather than truncate: silently dropping declared work would let
        # the model believe it ran. The schema's maxItems is what the model
        # actually sees, and normally rejects this before the tool is entered.
        return err(
            f"spawn_agents accepts at most {MAX_FANOUT_WIDTH} tasks, got {len(tasks)}. "
            "Group related items, or run the fan-out in more than one call."
        )

    motet = get_motet_context_optional()
    if motet is None:
        return err(
            "spawn_agents requires a distributed command context and cannot run "
            "in-process."
        )

    metadata = dict(getattr(motet, "metadata", {}) or {})
    parent_filter_metadata = metadata.get("tool_filter_metadata")
    if not isinstance(parent_filter_metadata, dict):
        # See module docstring: no delegable filter means no faithful inheritance.
        return err(
            "spawn_agents is only available to discovery-mode agents, because "
            "sub-agents inherit the parent's tool filter. Run the work directly, "
            "or use a workflow for declared parallel steps."
        )

    from motet.core.orchestration.turn.background_subagents import MAX_AT_ONCE, TOO_MANY, started_so_far
    from motet.core.orchestration.turn.background_work import LOOP_METADATA_KEY, needs_a_loop, running_loop

    loop = running_loop(motet) if in_background else None
    if in_background and loop is None:
        return err(needs_a_loop("Sub-agents can work"))
    # A loop may start more while the first are at work: each has an id, and a stream, of its own.
    before, at_work = started_so_far(loop) if loop is not None else (0, 0)
    if at_work + len(tasks) > MAX_AT_ONCE and loop is not None:
        return err(TOO_MANY)

    from motet.core.reasoning.reasoning_events import emit_reasoning_event

    catalogs = [child_catalog(motet, parent_filter_metadata, task.tools, discover=task.discover) for task in tasks]
    allowed_by_task = [catalog.allowed for catalog in catalogs]
    wants_discovery = [catalog.discover for catalog in catalogs]
    schemas_by_task = [catalog.schemas for catalog in catalogs]
    child_filters = [catalog.filter_metadata for catalog in catalogs]

    parent_agent_id = metadata.get("agent_id") or "agent"
    stream_key = getattr(motet, "stream_key", None)
    parent_metadata = {key: value for key, value in metadata.items() if key != LOOP_METADATA_KEY}
    parent_cid = str(getattr(motet, "conversation_id", None) or "").strip()
    children_by_index: List[Any] = []
    if parent_cid:
        from motet.core.conversations.children import (
            create_child_conversation,
            parent_registry_scope,
        )
        from motet.core.conversations.lineage import SPAWN_CHILD_KIND

        registry_agent, surface_id = parent_registry_scope(motet, parent_agent_id)
        command_id = str(getattr(motet, "command_id", None) or "").strip()
        for index, task in enumerate(tasks):
            children_by_index.append(
                create_child_conversation(
                    motet,
                    instruction=task.instruction,
                    title=task.title,
                    registry_agent_id=registry_agent,
                    pointer_agent_id=spawn_child_id(parent_agent_id, before + index),
                    surface_id=surface_id,
                    kind=SPAWN_CHILD_KIND,
                    turn_agent_id=CORE_SUBAGENT_ID,
                    spawn_contract={
                        "agent_id": spawn_child_id(parent_agent_id, before + index),
                        "discover": wants_discovery[index],
                        "tools": list(allowed_by_task[index]),
                        "tool_filter_metadata": child_filters[index],
                    },
                    # Replay-stable mint: the same tool_execution command_id
                    # plus task index is reused on every journal re-entry.
                    once_id=f"{command_id}:{index}" if command_id else None,
                )
            )
    else:
        children_by_index = [None] * len(tasks)

    child_cids: List[str] = [
        child.conversation_id if child is not None else "" for child in children_by_index
    ]
    early_pointers: List[Dict[str, Any]] = [
        child.pointer for child in children_by_index if child is not None
    ]
    brief_written: Set[str] = {
        child.conversation_id
        for child in children_by_index
        if child is not None and child.brief_written
    }

    emit_reasoning_event(
        motet,
        strategy="agentic_loop",
        step=1,
        thought=f"Running {len(tasks)} tasks in parallel" if len(tasks) > 1 else "Running one sub-agent",
        action="spawn_agents",
        observation="; ".join(t.chat_title[:80] for t in tasks),
        stream_key=stream_key,
        spawn_children=early_pointers or None,
    )

    undeclared = sum(1 for names in allowed_by_task if not names)
    logger.info(
        "spawn_agents_started",
        task_count=len(tasks),
        parent_agent_id=parent_agent_id,
        # Children with no declared tools must go find their own, which is what
        # exhausted every child of the fan-out that motivated this field.
        undeclared_tool_tasks=undeclared,
        discover_tasks=sum(1 for flag in wants_discovery if flag),
        task_id=getattr(motet, "task_id", None),
    )

    child_ids = [spawn_child_id(parent_agent_id, before + index) for index in range(len(tasks))]
    # Others work beside a sub-agent when it has siblings or its parent goes on working. The same on every re-entry.
    with_company = len(tasks) > 1 or in_background
    calls = []
    for index, task in enumerate(tasks):
        child = children_by_index[index]
        note = company_note(allowed_by_task[index]) if with_company else ""
        calls.append(child_call(
            motet,
            metadata=parent_metadata,
            parent_agent_id=parent_agent_id,
            child_id=child_ids[index],
            child_cid=child_cids[index],
            lineage=(child.parent_conversation_id, child.root_conversation_id) if child is not None else None,
            instruction=f"{task.instruction}\n\n{note}" if note else task.instruction,
            discover=wants_discovery[index],
            tool_filter_metadata=child_filters[index],
            tool_schemas=schemas_by_task[index],
            # The child's own conversation, with its brief stored: the person can write to it there.
            # One that works in the background always holds it: that is where its messages and its result go through.
            holds_conversation=loop is not None or child_cids[index] in brief_written,
            loop=loop,
        ))
    return run_children(
        motet, loop=loop, tasks=tasks, calls=calls, child_cids=child_cids, child_ids=child_ids,
        brief_written=brief_written, pointers=early_pointers, parent_agent_id=str(parent_agent_id),
        undeclared=undeclared,
    )


class ChildCatalog(NamedTuple):
    """The tools a sub-agent may use, as the calling turn may hand them on."""

    allowed: List[str]
    discover: bool
    schemas: Optional[List[Any]]
    filter_metadata: Dict[str, Any]


def with_process_tools(declared: Sequence[str]) -> List[str]:
    """The declared names, each shell followed by its process tool (``SHELL_BRINGS``)."""
    names: List[str] = []
    for name in declared:
        names.append(name)
        if name in SHELL_BRINGS:
            names.append(SHELL_BRINGS[name])
    return list(dict.fromkeys(names))


def company_note(allowed: Sequence[str]) -> str:
    """What a sub-agent given the shell and its process tool is told when other agents work in its workspace
    while it does.

    Added to its task, not to its system prompt, which is one string for
    every sub-agent. A sub-agent its parent waits for alone is told nothing:
    its commands hold nobody up, so they belong in the shell.
    """
    if "core.code_shell" not in allowed or "core.code_process" not in allowed:
        return ""
    from motet.core.tools.name_hints import model_tool_name

    shell, process = model_tool_name("core.code_shell"), model_tool_name("core.code_process")
    return (f"Other agents are working in this workspace while you do. Start any command that may take over 30 "
            f"seconds with {process}, not {shell}: the shell runs one command at a time for all of you, so a long "
            "one there makes the others wait, and a process does not. The one exception is a timing run, which "
            f"stays in {shell}: beside other commands its numbers are off.")


def child_catalog(
    motet: Any, parent_filter_metadata: Dict[str, Any], declared: Sequence[str], *, discover: bool,
) -> ChildCatalog:
    """One sub-agent's catalog. Declared names that resolve become ``AgentData.tools`` (the cage).

    ``discover``, or no name the parent may hand on, keeps the required_tools pin and stays on
    the discovery path.
    """
    declared = with_process_tools(declared)
    allowed = _allowed_declared_tools(parent_filter_metadata, declared)
    discover = bool(discover) or not allowed
    schemas = None if discover else resolve_child_tool_schemas(motet, allowed)
    return ChildCatalog(allowed, discover, schemas, _child_filter_metadata(
        parent_filter_metadata, declared, caged=schemas is not None))


def child_call(
    motet: Any,
    *,
    metadata: Dict[str, Any],
    parent_agent_id: str,
    child_id: str,
    child_cid: str,
    lineage: Optional[Tuple[Optional[str], Optional[str]]],
    instruction: str,
    discover: bool,
    tool_filter_metadata: Dict[str, Any],
    tool_schemas: Optional[List[Any]],
    holds_conversation: bool,
    loop: Any,
    asked: bool = False,
) -> Any:
    """One sub-agent's loop command: a new one's, or a finished one's that is asked again (``asked``).

    ``metadata`` is the calling turn's without its loop, ``lineage`` the child's parent and root
    conversation, and ``loop`` the calling loop when the child works in the background.
    """
    from motet.core.orchestration.turn.background_subagents import reports_to
    from motet.core.reasoning.react import AgentData, agent_loop
    from motet.core.reasoning.react.agent_data import DEFAULT_MODEL_NAME, DEFAULT_MODEL_PROVIDER

    rails = _subagent_loop_rails()
    parent, root = lineage or (None, None)
    child_data = AgentData(
        agent_id=child_id,
        parent_agent_id=parent_agent_id,
        use_task_stream=True,
        base_stream_key=getattr(motet, "stream_key", None),
        metadata={
            **{key: value for key, value in metadata.items() if key != "mentions"},  # the person named it to the parent
            "agent_id": child_id,
            "parent_agent_id": parent_agent_id,
            **({"parent_conversation_id": parent, "root_conversation_id": root} if lineage is not None else {}),
        },
        input=instruction,
        holds_conversation=holds_conversation,
        asked=asked,
        reports_to=reports_to(loop, child_id) if loop is not None else None,
        # Worker brief only. The parent transcript would make a child
        # re-answer the user's original question; an empty history would
        # let the loop inject the Motet assistant fallback (MUST fetch
        # via http_get_browser). Same string on every sibling so the
        # system prefix stays cacheable; declared tools are already on
        # required_tools.
        conversation_history=_child_conversation_history(discover=discover),
        tool_filter_metadata=tool_filter_metadata,
        # None keeps discovery. A list (even of one schema) is the cage:
        # the loop will not rebuild a shortlist or persist it onto the
        # parent conversation.
        tools=tool_schemas,
        max_iterations=rails["max_iterations"],
        max_tools=rails["max_tools"],
        max_cost_usd=rails["max_cost_usd"],
        max_prompt_tokens=rails["max_prompt_tokens"],
        max_tool_time_ms=rails["max_tool_time_ms"],
        model_provider=metadata.get("model_provider") or DEFAULT_MODEL_PROVIDER,
        model_name=metadata.get("model_name") or DEFAULT_MODEL_NAME,
        model_profile_name=metadata.get("model_profile_name"),
        enable_thinking=bool(metadata.get("enable_thinking", False)),
        reasoning_effort=metadata.get("reasoning_effort") or "medium",
    )
    if child_cid:
        return agent_loop(data=child_data, conversation_id=child_cid)
    return (agent_loop, child_data)


def run_children(
    motet: Any,
    *,
    loop: Any,
    tasks: Sequence[SpawnTask],
    calls: List[Any],
    child_cids: Sequence[str],
    child_ids: Sequence[str],
    brief_written: Set[str],
    pointers: List[Dict[str, Any]],
    parent_agent_id: str,
    undeclared: int,
) -> Dict[str, Any]:
    """Start the sub-agents' commands and return the tool's envelope.

    With ``loop`` they work in the background. Without, the call waits for them: a sub-agent that
    waits for an approval makes the parent turn wait, and the rest fan in.
    """
    if loop is not None:
        from motet.core.orchestration.turn.background_subagents import start_in_background

        refusal = start_in_background(motet, loop, dict(zip(child_cids, calls)))
        if refusal:
            return err(refusal)
        envelope = ok({
            "started": [{"conversation_id": cid, "title": task.chat_title[:80]} for cid, task in zip(child_cids, tasks)],
            "note": (f"{len(tasks)} sub-agent{'s are' if len(tasks) > 1 else ' is'} working. Each result comes to you by "
                     "itself when it is ready: do not wait, poll or start the same work again. Go on with something "
                     "else, or, if there is nothing to do, say so in a sentence and end your turn: you continue when a "
                     f"result arrives. To tell a running one something, call {model_tool_name('core.tool_call')} with "
                     "tool_name \"core.message_agent\" and its conversation_id and your message."),
        }, meta={"task_count": len(tasks), "spawn_children": pointers})
        envelope["text"] = _format_observation(envelope)
        return envelope

    from motet.core.commands.response_models import GatherExecutionError

    try:
        from motet.core.commands.suspend_policy import suspend_turn_waits

        # When the hosting tool_execution is resumable and the flag is on,
        # release this slot for the child agent_loop barrier (no gather slice).
        results = motet.join(
            calls, fail_fast=False, suspend=suspend_turn_waits(motet)
        )
    except GatherExecutionError as exc:
        # fail_fast=False stops gather from *cancelling* the siblings, but join
        # still raises when any child fails. The successful branches are on
        # partial_results, already unwrapped to the same shape as a successful
        # join. Recovering them here is the difference between one slow
        # sub-agent costing its own answer and costing all of them.
        logger.warning(
            "spawn_agents_partial_failure",
            task_count=len(tasks),
            recovered=len(exc.partial_results),
            error=exc.message,
        )
        results = list(exc.partial_results)
    except Exception as exc:
        logger.error(
            "spawn_agents_failed",
            task_count=len(tasks),
            error=str(exc),
            exc_info=True,
        )
        return err(f"Parallel sub-agents failed: {exc}")

    from motet.core.orchestration.turn.subagent_wait import waiting_child

    waiting = {
        index: approval
        for index, approval in ((i, waiting_child(raw)) for i, raw in enumerate(results))
        if approval is not None and index < len(child_cids) and child_cids[index]
    }
    if waiting:
        return _wait_for_approvals(
            motet, tasks=tasks, results=list(results), child_cids=child_cids, child_ids=child_ids,
            brief_written=brief_written, parent_agent_id=parent_agent_id, undeclared=undeclared, waiting=waiting,
        )
    return finish_fan_in(
        motet, tasks=tasks, results=list(results), child_cids=child_cids, child_ids=child_ids,
        brief_written=brief_written, parent_agent_id=parent_agent_id, undeclared=undeclared,
        stream_key=getattr(motet, "stream_key", None),
    )


def _wait_for_approvals(
    motet: Any,
    *,
    tasks: Sequence[SpawnTask],
    results: List[Any],
    child_cids: Sequence[str],
    child_ids: Sequence[str],
    brief_written: Set[str],
    parent_agent_id: str,
    undeclared: int,
    waiting: Dict[int, Dict[str, Any]],
) -> Dict[str, Any]:
    """Some sub-agents wait for approval: seal what the fan-in has and tell the parent loop to wait for them."""
    from motet.core.orchestration.turn.subagent_wait import store_wait

    rows: List[Dict[str, Any]] = [
        {"index": index, "child_conversation_id": child_cids[index],
         "approval_id": str(approval.get("approval_id") or ""), "tool_names": list(approval.get("tool_names") or []),
         "you_decide": bool(approval.get("you_decide"))}
        for index, approval in sorted(waiting.items())
    ]
    wait_id = store_wait(motet, state={
        "tasks": [task.model_dump(mode="json") for task in tasks],
        "results": results,
        "child_cids": list(child_cids),
        "child_ids": list(child_ids),
        "brief_written": sorted(brief_written),
        "parent_agent_id": parent_agent_id,
        "undeclared": undeclared,
        "waiting": rows,
    })
    tools = sorted({name for row in rows for name in row["tool_names"]})
    logger.info("spawn_agents_waiting_for_approval", waiting=len(rows), tools=tools, wait_id=wait_id)
    envelope = ok({"spawn_waiting": {"wait_id": wait_id, "waiting": rows}})
    needed = ", ".join(tools) or "a tool"
    envelope["text"] = (f"The sub-agent is waiting for approval to use {needed}." if len(tasks) == 1 else
                        f"{len(rows)} of {len(tasks)} sub-agents are waiting for approval to use {needed}; "
                        "the others finished.")
    return envelope


def fan_in_row(instruction: str, raw: Any, child_cid: str, *, had_tools: bool = True) -> Dict[str, Any]:
    """One sub-agent's result as its row: ``success``, ``incomplete`` (it stopped without an answer) or ``error``."""
    if isinstance(raw, dict) and raw.get("_error"):
        return {"task": instruction, "status": "error", "response": "",
                "error": raw.get("message") or "sub-agent failed", "stop_reason": "", "tools_used": []}
    # What the person told the sub-agent, which its answer may be about instead of the task.
    told = {"person_messages": raw["person_messages"]} if isinstance(raw, dict) and raw.get("person_messages") else {}
    answer = child_answer(raw)
    if not answer:
        stop_reason = _stop_reason(raw)
        reason = f"sub-agent stopped early ({stop_reason}) without an answer"
        if not had_tools:
            reason += "; it was given no tools and had to search for its own"
        row: Dict[str, Any] = {"task": instruction, "status": "incomplete", "response": "", "error": reason,
                               "stop_reason": stop_reason, "tools_used": _tools_used(raw), "cost_usd": _cost_usd(raw),
                               **told}
    else:
        row = {"task": instruction, "status": "success", **answer, **told}
    if child_cid:
        row["child_conversation_id"] = child_cid
    return row


def finish_fan_in(
    motet: Any,
    *,
    tasks: Sequence[SpawnTask],
    results: List[Any],
    child_cids: Sequence[str],
    child_ids: Sequence[str],
    brief_written: Set[str],
    parent_agent_id: str,
    undeclared: int,
    stream_key: Optional[str],
) -> Dict[str, Any]:
    """Every sub-agent's result into the tool's envelope: rows, child replies and cards, the parent observation.

    Called by the fan-in, and by a parent turn resuming after its sub-agents' approvals
    (``motet.core.orchestration.turn.subagent_wait``) with the results it waited for.
    """
    from motet.core.orchestration.turn.subagent_turn import free_lost_subagent
    from motet.core.reasoning.reasoning_events import emit_reasoning_event

    parent_cid = str(getattr(motet, "conversation_id", None) or "").strip()
    replies_stored: Set[str] = set()
    entries: List[Dict[str, Any]] = []
    succeeded = 0
    incomplete = 0
    for index, task in enumerate(tasks):
        raw = results[index] if index < len(results) else None
        child_cid = child_cids[index] if index < len(child_cids) else ""
        entry = fan_in_row(task.instruction, raw, child_cid, had_tools=bool(task.tools))
        entries.append(entry)
        if entry["status"] == "error":
            free_lost_subagent(motet, child_cid)
        elif entry["status"] == "incomplete":
            incomplete += 1
        else:
            succeeded += 1
            if child_cid and isinstance(raw, dict) and raw.get("reply_stored"):
                replies_stored.add(child_cid)

    pointers: List[Dict[str, Any]] = []
    if parent_cid:
        persisted_by_cid: Dict[str, Dict[str, Any]] = {
            str(pointer.get("child_conversation_id") or "").strip(): pointer
            for pointer in _persist_spawn_children(
                motet,
                str(parent_agent_id),
                tasks,
                entries,
                child_cids,
                child_ids,
                brief_written=brief_written,
                replies_stored=replies_stored,
            )
        }
        from motet.core.conversations.children import child_pointer

        for index, entry in enumerate(entries):
            if entry.get("status") != "success":
                continue
            child_cid = str(entry.get("child_conversation_id") or "").strip()
            if not child_cid:
                continue
            persisted = persisted_by_cid.get(child_cid)
            if persisted:
                pointers.append(persisted)
                continue
            # Persist failed for this child (fail-soft). Synthesize the card
            # anyway so the parent turn matches the registered sidebar row.
            instruction = ""
            if index < len(tasks):
                instruction = str(getattr(tasks[index], "instruction", "") or "").strip()
            pointers.append(
                child_pointer(
                    child_cid=child_cid,
                    agent_id=child_ids[index],
                    title=(getattr(tasks[index], "title", "") if index < len(tasks) else "")
                    or instruction or str(entry.get("task") or ""),
                    preview=str(entry.get("response") or ""),
                    cost_usd=entry.get("cost_usd"),
                    thinking_text=str(entry.get("thinking_text") or "") or None,
                    thinking_ms=entry.get("thinking_ms"),
                    model_calls=entry.get("model_calls"),
                    tool_summaries=entry.get("tool_summaries") or None,
                )
            )

    emit_reasoning_event(
        motet,
        strategy="agentic_loop",
        step=2,
        thought="Parallel sub-agents complete",
        action="spawn_agents_complete",
        observation=(
            f"{succeeded}/{len(tasks)} answered"
            + (f", {incomplete} out of budget" if incomplete else "")
        ),
        stream_key=stream_key,
    )

    if succeeded == 0:
        # No branch produced an answer. Reporting that as a successful tool call
        # with an all-empty payload invites the model to summarize the failures
        # as findings, or to silently redo the whole fan-out itself.
        logger.error(
            "spawn_agents_all_failed",
            task_count=len(tasks),
            incomplete=incomplete,
            task_id=getattr(motet, "task_id", None),
        )
        who = "The sub-agent" if len(tasks) == 1 else f"All {len(tasks)} parallel sub-agents"
        if incomplete == len(tasks):
            # Budget, not breakage. Say so, or the model retries the same shape
            # and buys the same nothing.
            hint = (
                "Name the tools each task needs so the sub-agents do not spend "
                "their budget searching for them"
                if undeclared
                else "Narrow each task so it needs fewer steps"
            )
            return err(
                f"{who} ran out of budget before answering. {hint}, or do the work "
                "directly in this turn instead."
            )
        first_error = next(
            (e["error"] for e in entries if e.get("error")), "sub-agents failed"
        )
        return err(f"{who} failed. First error: {first_error}")

    logger.info(
        "spawn_agents_complete",
        task_count=len(tasks),
        succeeded=succeeded,
        incomplete=incomplete,
        task_id=getattr(motet, "task_id", None),
    )

    artifact_id = store_full_fan_in(motet, entries)
    snapshot_cache, snapshot_signatures = collect_snapshot_state(results)
    payload: Dict[str, Any] = {"results": entries}
    if artifact_id:
        payload["artifact_id"] = artifact_id

    envelope_meta: Dict[str, Any] = {
        "task_count": len(tasks),
        "succeeded": succeeded,
        "incomplete": incomplete,
        "snapshot_cache": snapshot_cache,
        "snapshot_signatures": snapshot_signatures,
    }
    if pointers:
        envelope_meta["spawn_children"] = pointers
    envelope = ok(
        payload,
        meta=envelope_meta,
    )
    # Loop extract reads ``text``; without it the parent sees a JSON dump
    # of the rows and treats a long fan-in as something it must re-fetch.
    envelope["text"] = _format_observation(envelope)
    return envelope


def register(registry: ToolRegistry) -> None:
    """Register the parallel sub-agent fan-out tool."""
    registry.register(
        name=TOOL_NAME,
        func=run_spawn_agents,
        description=(
            "Use this instead of running the same kind of work several times "
            "in a row. Run independent pieces of work at the same time, one "
            "sub-agent each, and get all their results back together, or each "
            "one as it finishes with wait false. Use when "
            "a request splits into parts that do not depend on each other. "
            "One task is fine too: when the person asks for a sub-agent, or to "
            "keep a long self-contained piece of work out of this conversation; "
            "for a single quick step, call its tool yourself. "
            "Each task needs a self-contained instruction plus the names of "
            "the tools it requires; sub-agents cannot see the conversation or "
            "each other, and one left to find its own tools will usually run "
            "out of budget first. Sub-agents work in your workspaces: name the "
            "paths of files you made with core.code_shell or a skill's tools "
            "in the instruction and they can read them, and you see the files "
            "they write; give each sub-agent its own output file or folder. "
            "Set discover=true on a task only when that "
            "slice may need tools you cannot name. Do not use for steps that "
            "must happen in order. To give a finished sub-agent more work, use core.ask_agent."
        ),
        category="orchestration",
        priority=5,
        data_types=["parallel", "research", "comparison"],
        keywords=[
            "parallel",
            "in parallel",
            "simultaneously",
            "at the same time",
            "at once",
            "all at once",
            "fan out",
            "compare",
            "alternatives",
            "options",
            "research",
            "investigate",
        ],
        tool_schema=SpawnAgentsParams,
        observation_formatter=_format_observation,
        presentation={"activity": "Running sub-agents"},
    )


__all__ = [
    "INCOMPLETE_STOP_REASONS",
    "MAX_FANOUT_WIDTH",
    "SpawnAgentsParams",
    "SpawnTask",
    "collect_snapshot_state",
    "fan_in_row",
    "format_observation",
    "register",
    "resolve_child_tool_schemas",
    "store_full_fan_in",
    "run_spawn_agents",
    "finish_fan_in",
    "spawn_child_id",
]
