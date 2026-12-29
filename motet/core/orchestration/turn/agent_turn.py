"""
Motet - Agent Turn Command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    The `agent_turn` command: one complete turn of agent execution.

    `agent_turn` is the root owner of turn hooks and turn lifecycle events. It
    resolves AgentConfig + ToolFilter, runs the configured hooks via
    ``turn/hooks.py`` (conversation_analysis, context injection, skill catalog,
    prepare_context / finalize_turn, after_finalize), delegates
    the reasoning itself to Turn Runtime ``start`` / ``continue_after_budget``
    (in-process;). After ``resolve_turn_mode``, a ``no_tools`` turn streams
    one reply and everything else calls ``run_agent`` on the same worker —
    no command hop and no second entry point. Emits the standard turn
    stream events the UI expects. Implements unified task-level streaming.

    the turn gates finalize and lifecycle on ``TurnResult.kind``. A
    `suspended` result — an externally-owned tool handed back to the caller —
    skips finalize_turn and emits a suspended-terminal stream event instead of
    `end`. `resume_agent_turn` (turn/resume_agent_turn.py) continues it later.

    A turn the person stopped keeps its exchange: ``agent_turn`` runs the
    body with a ``StopSave`` (``turn/stopped_turn.py``) that the body arms
    once the conversation's history and transcript sequence are known, and
    any exception while the turn's task is cancelled stores the person's
    message and the reply as far as it had streamed, marked stopped,
    inline (every command the turn sends after a stop is refused,
    ``core.finalize_turn`` among them). The turn checks for a stop before
    it finalizes, so a model call cut short never reaches finalize.

    Issue #188: ``continue_after_budget`` rehydrates the latest
    ``checkpoint_kind=budget_continue`` snapshot via LoopStateSnapshot with a
    **fresh** budget policy (new turn; prior turn already finalized). Missing
    snapshot falls back to transcript + steering, still as a new turn.

Dependencies:
    - motet.core.commands: @motet.command, MotetContext, payload models
    - motet.core.agents: agent registry and prompt policy
    - motet.core.reasoning.react.agent: ``run_agent`` in-process
    - turn.no_tools: greeting / forced no-tools reply
    - motet.core.tools.schema_exporter: tool schema for the model call
    - turn.prepare / turn.complete / turn.hooks: input-shaping, hooks, completion

Usage:
    from motet.core.orchestration.turn import agent_turn
    from motet.core.commands.command_data_classes import AgentTurnData

    result = motet.do(
        agent_turn,
        data=AgentTurnData(agent_id="cursor.backend", messages=[...], context={...}),
    )

Notes:
    - Neighbours in this package, since the names are easy to confuse:
      `phases.py` holds the surrounding *commands* (prepare_context,
      finalize_turn,...), while `prepare.py`, `hooks.py`, and
      `complete.py` hold plain *helpers* this module calls around reasoning.
      `outcome.py` classifies the result; `resume_agent_turn.py` restarts a
      suspended turn.
    - Hooks extracted to turn/hooks.py (issue #147 Priority 1 complete).
    - The phase commands and `get_motet_context` are lazy-imported at call time.
      `phases.py` owns the single context binding, so a test that patches
      `turn.phases.get_motet_context` also redirects this module.
    - Prompt policy (client_system_primary): inbound client system messages stay
      primary; the agent's system_prompt is an appendix (cursor OpenAI-compat).
    - The turn's model is chosen before the prompt is built, and ``{{model}}``
      in an agent's system prompt reads as that model, ``provider/model``
      (``with_model_name``).
    - The agent's system prompt gets the memory section for the organization's
      memory policy (`motet.core.memory.prompt`): memory is automatic with
      extraction on, by tool with it off, and earlier conversations are
      searched through core.conversation_search.
    - Context: ``turn_context`` builds the turn's working context from the
      caller's options in ``data.context`` and Motet's stamps on the
      command's metadata (``turn/turn_context.py``). The turn checks the
      surface itself (``_check_surface``): one the tenant's catalog does not
      hold, or its agent may not use, fails the turn, and a handoff target
      that may not be used on the turn's surface is not offered. The turn
      sets its own tool filter on the command's metadata, never one it
      inherited.
    - Limits: the agent's ``max_cost_usd``, ``max_prompt_tokens`` and
      ``max_model_calls`` (else the stack defaults); a value in the turn's
      context is taken only when it is positive and lower (``_lowered_limit``).
    - Handoffs: the agent's declared ``handoffs``, at the depth and path
      ``core.handoff`` gave this turn, go on the turn's command metadata where
      ``core.handoff`` reads its grant (``_turn_handoffs``).
    - Caller: a nested turn (started by a tool's ``motet.agents.turn``, a
      handoff or a workflow's agent step) puts the agent whose command
      started it on its metadata as ``calling_agent_id``; its stream frames
      name that agent as ``parent_agent_id``. The turn writes its own agent
      as the metadata's ``oversight_agent_id``
      (``motet.core.oversight.oversight_agent``), which the tool policy, the
      content checks, the provider-tool setting and the action record read:
      a called agent keeps its own rules, and everything a turn starts
      (tool calls, sub-agents, a workflow and its loop steps) is held to
      the turn's agent.
    - History sent: the turn's ``history_sent`` record (``history_sent_record``:
      history tokens, history size and the limit that set it, turns sent and
      left out, prompt and cached tokens) goes on the ``end`` frame and the
      stored transcript row.
    - History size: the agent's ``history_tokens``, else the organization's
      default in its memory policy, else ``MOTET_HISTORY_TOKENS``, under the
      organization's ceiling, then the model's limits
      (``resolve_history_tokens``). The memory policy is read once a turn,
      for this and the prompt's memory section. ``history_tokens_for_run``
      sizes the history of a sub-agent that is asked again the same way, with
      its caller's organization settings and its own model and spend rails.
    - Token calibration: the previous root turn's record
      (``token_calibration`` on its assistant message) is used only when it
      ran the same model; it goes on ``motet.metadata`` for
      ``core.prepare_context`` (the ratio), the history size (a window a
      provider's refusal named) and the loop, which updates it.
"""


from motet.core.constants import AGENT_MAX_ITERATIONS
from typing import Any, Callable, Dict, List, Optional, Tuple
import structlog

from motet import motet
from motet.core.commands.command_data_classes import AgentTurnData
from motet.core.commands.open_to import OpenTo
from motet.core.oversight.oversight_agent import OVERSIGHT_AGENT_KEY
from motet.core.orchestration.turn.complete import (
    complete_agent_turn,
    extract_response_text,
    extract_thinking_text,
    extract_thinking_ms,
    extract_model_calls,
    extract_tool_summaries,
    extract_generated_media,
    extract_spawn_children,
    extract_turn_cost,
    extract_turn_usage,
    resolve_turn_model,
)
from motet.core.conversations.history_sent import history_sent_record
from motet.core.conversations.trivial_message import last_user_message
from motet.core.conversations.started import with_started_from_section
from motet.core.conversations.transcript_replay import stamp_text_before_tools
from motet.core.orchestration.turn.gate import resolve_turn_mode
from motet.core.orchestration.turn.hooks import (
    persist_history_only,
    run_after_finalize_hooks,
    run_finalize_hook,
    run_pre_reasoning_hooks,
)
from motet.core.orchestration.turn.prepare import (
    ensure_required_tool,
    ensure_tool_schema,
    extract_turn_input_text,
    resolve_turn_model_policy,
    to_turn_messages,
)
from motet.core.agents.prompt_policy import (
    assemble_turn_history,
    extract_protected_prefix,
    prompt_policy_from_agent,
)
from motet.core.skills.turn_skills import ACTIVATE_SKILL_TOOL, SKILL_WORKSPACE_TOOLS
from motet.core.reasoning.react.agent_data import (
    DEFAULT_MODEL_NAME,
    DEFAULT_MODEL_PROVIDER,
)
from motet.core.config import get_config
from motet.core.types import Message

logger = structlog.get_logger(__name__)


def _turn_memory_policy(motet: Any, agent_id: str) -> Any:
    """The organization's memory policy for this turn's project and agent; None when it cannot be read.

    The turn's recall reads the same policy and reports a failure itself.
    """
    from motet.core.memory.policy import resolve_memory_policy

    try:
        return resolve_memory_policy(getattr(motet, "tenant_id", None),
                                     project_id=getattr(motet, "project_id", None), agent_id=agent_id)
    except Exception as e:
        logger.warning("agent_turn_memory_prompt_policy_unreadable", agent_id=agent_id,
                       tenant_id=getattr(motet, "tenant_id", None), error=str(e), error_type=type(e).__name__)
        return None


#: Written in an agent's system_prompt, it reads as the model the turn runs on.
MODEL_PLACEHOLDER = "{{model}}"


def with_model_name(system_prompt: str, provider: Optional[str], model_name: Optional[str]) -> str:
    """The prompt with ``{{model}}`` replaced by the turn's ``provider/model``.

    A model cannot tell which model it is; an agent that should say (the
    OpenAI-compatible endpoint's agent answers as the model the client chose)
    names the placeholder in its prompt.
    """
    if MODEL_PLACEHOLDER not in system_prompt:
        return system_prompt
    provider = provider or DEFAULT_MODEL_PROVIDER
    model = model_name or DEFAULT_MODEL_NAME
    return system_prompt.replace(MODEL_PLACEHOLDER, f"{provider}/{model}")


def _with_memory_section(system_prompt: str, policy: Any) -> str:
    """The agent's prompt plus how memory works under the policy; unchanged when the policy could not be read."""
    from motet.core.memory.prompt import with_memory_section

    return with_memory_section(system_prompt, policy) if policy is not None else system_prompt


def get_motet_context() -> Any:
    """Resolve the Motet context through ``turn.phases``.

    Deliberately indirect. ``phases`` owns the single ``get_motet_context``
    binding for the turn package, so resolving through it means one patch —
    ``monkeypatch.setattr(phases, 'get_motet_context', ...)`` — redirects the
    phase commands and the turn itself together. Importing the symbol straight
    from the decorator here would bind it at import time and silently escape
    that patch.
    """
    from motet.core.orchestration.turn import phases

    return phases.get_motet_context()


def _build_child_metadata(
    parent_metadata: Dict[str, Any],
    effective_context: Dict[str, Any],
    keys: tuple[str, ...],
    *,
    qualified_id: str,
    is_root_turn: bool,
) -> Dict[str, Any]:
    """Build metadata dict that child commands will inherit.

    Preserves non-overlay keys from the parent (internal routing fields) and
    overlays the resolved effective_context values for ``keys`` (typically
    ``DELEGATED_CONTEXT_KEYS``: schedule/identity + artifact RAG auth).
    Always stamps ``agent_id`` with the canonical qualified id and, for
    root turns, sets ``conversation_primary_agent_id`` for transcript replay
    ordering. The turn's agent is also the oversight agent
    (``OVERSIGHT_AGENT_KEY``) of the turn and of everything it starts,
    whatever a caller's turn carried: a called agent works under its own
    oversight settings.
    """
    child_meta = {
        **parent_metadata,
        **{k: effective_context[k] for k in keys
           if k in effective_context and effective_context[k] is not None},
        "agent_id": qualified_id,
        OVERSIGHT_AGENT_KEY: qualified_id,
    }
    if is_root_turn:
        child_meta["conversation_primary_agent_id"] = qualified_id
    else:
        caller = _calling_agent_id(parent_metadata, qualified_id)
        if caller:
            child_meta[CALLING_AGENT_KEY] = caller
    return child_meta


# The agent whose command started a nested turn (a tool's ``motet.agents.turn``,
# a handoff, a workflow's agent step). Stream frames name it as the turn's
# ``parent_agent_id``; no oversight setting is read by it (the started agent
# keeps its own rules: ``OVERSIGHT_AGENT_KEY``).
CALLING_AGENT_KEY = "calling_agent_id"


def _calling_agent_id(parent_metadata: Dict[str, Any], qualified_id: str) -> Optional[str]:
    """The agent that started this nested turn, or the one a resumed slice already names."""
    from motet.core.agents import resolve_agent_id

    raw = str(parent_metadata.get("agent_id") or "").strip()
    if not raw:
        return None
    try:
        caller = resolve_agent_id(raw)
    except Exception as exc:  # an id the registry no longer knows is still the caller's name
        logger.warning("agent_turn_caller_unresolved", agent_id=raw, error=str(exc))
        caller = raw
    if caller != qualified_id:
        return caller
    kept = str(parent_metadata.get(CALLING_AGENT_KEY) or "").strip()
    return kept or None


def _check_surface(context: Dict[str, Any], agent_config: Any, qualified_id: str, tenant_id: str) -> None:
    """Refuse the turn when its surface is not in the tenant's catalog or its agent may not use it there.

    Raises the catalog's own refusal (``SurfaceRegistryError``), which fails
    the turn. A turn with no surface is not checked.
    """
    surface = context.get("surface_id")
    if not surface:
        return
    from motet.core.surfaces import SurfaceRegistryError, agent_surface

    try:
        context["surface_id"] = agent_surface(str(surface), qualified_agent_id=qualified_id,
                                              agent_config=agent_config, tenant_id=tenant_id)
    except SurfaceRegistryError as exc:
        logger.warning("agent_turn_surface_refused", agent_id=qualified_id, surface_id=surface, reason=str(exc))
        raise


def _on_surface(names: List[str], surface: Any, tenant_id: str, qualified_id: str) -> List[str]:
    """The agents of ``names`` that may be used on the turn's surface (all of them when it has none).

    A handoff target runs on its caller's surface, where its own turn would
    be refused; the caller is not offered it.
    """
    if not surface or not names:
        return names
    from motet.core.agents import get_agent_registry
    from motet.core.surfaces import SurfaceRegistry, agent_may_use_surface

    catalog = SurfaceRegistry(tenant_id)
    agents = get_agent_registry()
    kept: List[str] = []
    for name in names:
        raw = getattr(agents.get(name), "allowed_surface_ids", None)
        if agent_may_use_surface(qualified_agent_id=name, surface_id=str(surface), registry=catalog,
                                 config_allowed_surface_ids=list(raw) if isinstance(raw, list) else None):
            kept.append(name)
        else:
            logger.info("agent_turn_handoff_not_on_surface", agent_id=qualified_id, handoff=name, surface_id=surface)
    return kept


def _turn_handoffs(
    agent_config: Any, qualified_id: str, effective_context: Dict[str, Any], tenant_id: str = "",
) -> List[str]:
    """The handoffs this turn offers, stamped on ``effective_context`` with its depth and path.

    The grant is the agent's declared ``handoffs`` only. Depth and path come
    from the context ``core.handoff`` gives the turn it starts (0 and empty
    for any other turn); an agent already on the path, this agent, or an
    agent that may not be used on the turn's surface is not offered, and
    nothing is offered at ``MAX_HANDOFF_DEPTH``.
    """
    from motet.core.tools.builtin.handoff import MAX_HANDOFF_DEPTH

    try:
        depth = max(0, int(effective_context.get("handoff_depth") or 0))
    except (TypeError, ValueError):
        depth = 0
    raw_path = effective_context.get("handoff_path") or []
    path = [str(item).strip() for item in (raw_path if isinstance(raw_path, list) else []) if str(item).strip()]
    offered: List[str] = []
    if depth < MAX_HANDOFF_DEPTH:
        for item in getattr(agent_config, "handoffs", None) or []:
            name = str(item).strip()
            if name and name not in path and name != qualified_id and name not in offered:
                offered.append(name)
        offered = _on_surface(offered, effective_context.get("surface_id"), tenant_id, qualified_id)
    effective_context["handoff_depth"] = depth
    effective_context["handoff_path"] = path
    if offered:
        effective_context["handoffs"] = offered
    else:
        effective_context.pop("handoffs", None)
    return offered


def _resolve_transcript_primary(
    metadata: Dict[str, Any],
    qualified_id: str,
    parent_command_id: Optional[str],
    resolve_agent_id_fn: Any,
) -> tuple[str, bool]:
    """Determine the conversation-primary agent and whether this turn belongs to it.

    In a multi-agent conversation the *primary* is the top-level agent the user
    is chatting with.  Sub-agents (workflow delegates, panel members, etc.) still
    finalize transcripts, but their ``root_turn`` flag is ``False`` so transcript
    replay can distinguish main responses from supporting ones.

    Returns ``(root_agent_id, is_root_turn)`` for ``FinalizeTurnData``.
    """
    raw_primary = metadata.get("conversation_primary_agent_id")
    if isinstance(raw_primary, str) and raw_primary.strip():
        primary = resolve_agent_id_fn(raw_primary.strip())
        return primary, qualified_id == primary

    if not parent_command_id:
        return qualified_id, True

    return qualified_id, False


def _lowered_limit(agent_value: Any, requested: Any, *, default: Any, cast: Callable[[Any], Any]) -> Any:
    """The agent's limit, or the request's when it is positive and under it.

    A request can only lower a turn limit, never raise it or turn it off. The
    agent's value ``None`` means the default (passed through as ``None``, which
    the loop resolves), and ``0`` means the agent runs with that rail off, so
    any positive request lowers it.
    """
    try:
        wanted = cast(requested) if requested is not None else None
    except (TypeError, ValueError):
        wanted = None
    if wanted is None or wanted <= 0:
        return agent_value
    current = default if agent_value is None else cast(agent_value)
    if current and current <= wanted:
        return agent_value
    return wanted


def _turn_spend_rails(agent_config: Any, ctx: Dict[str, Any]) -> Tuple[Optional[float], Optional[int]]:
    """The turn's dollar and prompt-token rails as ``AgentData`` takes them (``None``: the stack's default)."""
    cfg = get_config()
    max_cost_usd = _lowered_limit(
        getattr(agent_config, "max_cost_usd", None), ctx.get("max_cost_usd"),
        default=float(cfg.agent_max_cost_usd), cast=float,
    )
    max_prompt_tokens = _lowered_limit(
        getattr(agent_config, "max_prompt_tokens", None), ctx.get("max_prompt_tokens"),
        default=int(cfg.agent_max_prompt_tokens), cast=int,
    )
    return max_cost_usd, max_prompt_tokens


def _history_setting(agent_config: Any, policy: Any) -> Tuple[int, str]:
    """The history size the turn is set to, before the model's limits, and its name for ``limited_by``.

    The agent's ``history_tokens``, else the organization's default for this
    project and agent (the memory policy's ``history_tokens``), else
    ``MOTET_HISTORY_TOKENS``; then no more than the organization's ceiling
    (``history_tokens_max``), which is named ``ceiling`` when it is lower.
    """
    setting = (getattr(agent_config, "history_tokens", None) or getattr(policy, "history_tokens", None)
               or int(get_config().history_tokens))
    ceiling = getattr(policy, "history_tokens_max", None)
    if ceiling and int(ceiling) < int(setting):
        return int(ceiling), "ceiling"
    return int(setting), "setting"


def _sized_history(agent_config: Any, policy: Any, rails: Tuple[Optional[float], Optional[int]], *,
                   provider: Optional[str], model: Optional[str],
                   learned_window: Optional[int] = None) -> Tuple[int, str]:
    """The history size its settings and the model allow, and which limit set it.

    ``rails`` are the run's dollar and prompt-token limits; ``None`` is the stack's default.
    """
    from motet.core.orchestration.context.token_budget import resolve_history_tokens

    cfg = get_config()
    max_cost_usd, max_prompt_tokens = rails
    setting, setting_label = _history_setting(agent_config, policy)
    return resolve_history_tokens(
        setting, provider=provider, model=model, setting_label=setting_label, learned_window=learned_window,
        max_prompt_tokens=int(cfg.agent_max_prompt_tokens if max_prompt_tokens is None else max_prompt_tokens),
        max_cost_usd=float(cfg.agent_max_cost_usd if max_cost_usd is None else max_cost_usd),
    )


def _turn_history_tokens(agent_config: Any, ctx: Dict[str, Any], provider: Optional[str],
                         model_name: Optional[str], *, policy: Any = None,
                         learned_window: Optional[int] = None) -> Tuple[int, str]:
    """How much history the turn's model sees, in tokens, and which limit set it (``resolve_history_tokens``)."""
    return _sized_history(agent_config, policy, _turn_spend_rails(agent_config, ctx),
                          provider=provider or DEFAULT_MODEL_PROVIDER, model=model_name or DEFAULT_MODEL_NAME,
                          learned_window=learned_window)


def history_tokens_for_run(motet: Any, data: Any) -> int:
    """How much history a run that is not a turn of its own sees, in tokens: a sub-agent asked again.

    The calling agent's organization settings and the run's own model and spend rails.
    """
    policy = _turn_memory_policy(motet, str(data.parent_agent_id or data.agent_id))
    tokens, _ = _sized_history(None, policy, (data.max_cost_usd, data.max_prompt_tokens),
                               provider=data.model_provider, model=data.model_name)
    return tokens


def _agent_data_for_turn(
    *,
    query: str,
    history: List[Any],
    qualified_id: str,
    agent_config: Any,
    provider: str,
    model_name: str,
    model_profile_name: Optional[str],
    enable_thinking: bool,
    reasoning_effort: Any,
    resolved_tools: Any,
    metadata: Dict[str, Any],
    effective_context: Dict[str, Any],
) -> Any:
    """Build ``AgentData`` for this turn's ``run_agent`` call."""
    from motet.core.reasoning.react.agent_data import AgentData

    ctx = effective_context
    meta = dict(metadata or {})

    raw_max_tools = getattr(agent_config, "max_tools", None)
    if raw_max_tools is None:
        raw_max_tools = meta.get("max_tools", ctx.get("max_tools", 20))
    try:
        max_tools = max(1, min(int(raw_max_tools), 100))
    except (TypeError, ValueError):
        max_tools = 20

    max_iterations = int(getattr(agent_config, "max_iterations", AGENT_MAX_ITERATIONS) or AGENT_MAX_ITERATIONS)
    max_model_calls = _lowered_limit(
        getattr(agent_config, "max_model_calls", None), ctx.get("max_model_calls"),
        default=max(max_iterations * 3, 30), cast=int,
    )
    max_cost_usd, max_prompt_tokens = _turn_spend_rails(agent_config, ctx)

    try:
        temperature = float(ctx.get("temperature", getattr(agent_config, "temperature", 0.2)))
    except (TypeError, ValueError):
        temperature = 0.2

    return AgentData(
        agent_id=qualified_id,
        use_task_stream=True,
        input=query,
        conversation_history=list(history),
        max_iterations=max_iterations,
        max_model_calls=max_model_calls,
        max_cost_usd=max_cost_usd,
        max_prompt_tokens=max_prompt_tokens,
        max_tools=max_tools,
        model_provider=provider or DEFAULT_MODEL_PROVIDER,
        model_name=model_name or DEFAULT_MODEL_NAME,
        model_profile_name=model_profile_name,
        temperature=temperature,
        tools=resolved_tools,
        enable_thinking=bool(enable_thinking),
        reasoning_effort=reasoning_effort or "medium",
        metadata=meta,
        tool_filter_metadata=meta.get("tool_filter_metadata"),
        skill_refs=meta.get("skill_refs"),
        prefilled_tool_calls=ctx.get("prefilled_tool_calls"),
        handback_tool_names=ctx.get("handback_tool_names"),
        handback_tools=ctx.get("handback_tools"),
    )


def _suspended_turn_response(
    motet: Any,
    payload: Any,
    qualified_id: str,
    parent_command_id: Optional[str],
    analysis_metadata: Dict[str, Any],
    prepared_context_info: Dict[str, Any],
    persist_history: Optional[Callable[[str], None]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Gate suspended (and other non-finalize) loop outcomes (ADR-0127, issue #147).

    Classifies ``payload`` with ``classify_loop_outcome`` and, when the outcome
    must not finalize, returns the response ``apply_turn_outcome_gate`` builds.
    Returns None for finalize-eligible outcomes.
    """
    from motet.core.orchestration.turn.outcome import apply_turn_outcome_gate, classify_loop_outcome

    outcome = classify_loop_outcome(payload)
    if outcome.should_finalize:
        return None
    return apply_turn_outcome_gate(
        motet,
        outcome,
        payload,
        qualified_id,
        parent_command_id,
        analysis_metadata,
        prepared_context_info,
        persist_history,
    )


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Execute a full agent turn with orchestration-owned lifecycle: prepare context, run the agent loop, finalize conversation and memory.",
    timeout_seconds=600,
    streaming_enabled=True,
    # Journaled re-entry is always armed for turns; MOTET_TURN_SUSPEND_WAITS
    # flips the loop's model/tool waits from parked to suspended (ADR-0150).
    resumable=True,
)
def agent_turn(data: AgentTurnData) -> Dict[str, Any]:
    """
    Execute an agent-configured turn with explicit lifecycle ownership.

    This command is the root owner for turn hooks and turn lifecycle events.
    It resolves AgentConfig + ToolFilter, runs configured hooks, delegates the
    loop to Turn Runtime ``start`` / ``continue_after_budget`` (in-process;
    ADR-0134), and emits standard turn events for UI compatibility. The
    turn's reads of its conversation share one read of its newest entries
    (``conversation_reads_once``).
    """
    from motet.core.memory.redis_store import conversation_reads_once
    from motet.core.orchestration.turn import asks
    from motet.core.orchestration.turn.stopped_turn import StopSave, end_stopped_stream
    from motet.core.orchestration.turn.turn_inbox import turn_inbox

    stop = StopSave()
    with conversation_reads_once():
        asks.as_own_turn(get_motet_context())
        try:
            result = _agent_turn(data, stop)
        except Exception:
            # A stopped turn's commands are refused from the stop on: store its exchange here, then end as cancelled.
            motet = get_motet_context()
            stored = stop.save_if_stopped(motet)
            next_task_id = turn_inbox(motet).abandon(stored=stored)
            end_stopped_stream(motet, next_task_id=next_task_id)
            asks.settle(motet, {"_error": True, "message": "The turn there did not finish."})
            raise
        asks.settle(get_motet_context(), result)
        return result


def _agent_turn(data: AgentTurnData, stop: Optional[Any] = None) -> Dict[str, Any]:
    """The turn's body; ``agent_turn`` runs it with the conversation's reads shared and arms ``stop``."""
    # Lazy so a test patching `turn.phases` is picked up here: binding these at
    # module level would capture the originals before the patch is applied.
    from motet.core.orchestration.turn.phases import (
        _extract_analysis_metadata,
        finalize_turn,
        prepare_context,
    )

    motet = get_motet_context()
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    if is_platform_tenant_id(getattr(motet, "tenant_id", None)):
        # ``platform`` holds the platform's own state and no people; staff chat in ``operator``.
        raise RuntimeError("An agent turn runs in an organization; tenant 'platform' runs none")
    motet_cmd = getattr(motet, "_command", None)
    parent_command_id = getattr(getattr(motet, "distributed_context", None), "parent_command_id", None)
    from motet.core.orchestration.turn.turn_context import turn_context

    # The caller's options from the payload; Motet's stamps and the schedule's settings from the metadata.
    effective_context: Dict[str, Any] = turn_context(
        data.context,
        data.overrides,
        (motet_cmd.distributed_context.metadata or {}) if motet_cmd is not None else {},
        has_parent=bool(parent_command_id),
    )

    from motet.core.commands.command_data_classes import (
        DELEGATED_CONTEXT_KEYS,
        RegisterConversationData,
    )

    from motet.core.agents import (
        ensure_conversation_id_prefix,
        get_agent_registry,
        get_discovery_filter_metadata,
        principal_may_access_agent,
        resolve_agent_id,
        resolve_tools,
    )
    from motet.core.reasoning.react import run_agent
    from motet.core.orchestration.turn.runtime import continue_after_budget
    from motet.core.orchestration.turn.no_tools import answer_messages_without_tools, with_first_reply
    from motet.core.tools.schema_exporter import ToolSchemaExporter
    from motet.core.commands.builtin.conversation import conversation_register
    from motet.core.commands.builtin.conversation_analysis import conversation_analysis, ConversationAnalysisData

    # Resolve agent config first (single source of truth for all agent-specific behavior).
    # AgentTurnData.agent_id wins; otherwise the agent a schedule names on the
    # command's metadata (``turn_context`` read it).
    qualified_id = resolve_agent_id(
        data.agent_id or effective_context.get("agent_id")
    )
    effective_context["agent_id"] = qualified_id
    registry = get_agent_registry()
    agent_config = registry.get(qualified_id)
    if not agent_config:
        raise RuntimeError(f"Unknown agent: {qualified_id}")

    # Enforce role-based visibility in the root command (single source of truth).
    principal_roles = list(effective_context.get("principal_roles", []) or [])
    if not principal_roles:
        role_hint = effective_context.get("role")
        if isinstance(role_hint, str) and role_hint:
            principal_roles = [role_hint]
    if not principal_may_access_agent(
        agent_config, principal_roles, tenant_id=str(getattr(motet, "tenant_id", None) or "")
    ):
        raise RuntimeError(f"Role not authorized for agent '{qualified_id}'")
    _check_surface(effective_context, agent_config, qualified_id, str(getattr(motet, "tenant_id", None) or ""))

    spawn_contract = None
    spawn_row = None
    try:
        from motet.core.conversations.children import spawn_contract_for_followup
        from motet.core.conversations.registry import get_conversation_sync

        spawn_row = get_conversation_sync(
            str(getattr(motet, "project_id", None) or ""),
            str(getattr(motet, "tenant_id", None) or ""),
            str(getattr(motet, "principal_id", None) or ""),
            str(getattr(motet, "conversation_id", None) or ""),
        )
        spawn_contract = spawn_contract_for_followup(spawn_row, qualified_id)
    except Exception as exc:
        logger.warning(
            "spawn_followup_contract_lookup_failed",
            conversation_id=getattr(motet, "conversation_id", None),
            error=str(exc),
            error_type=type(exc).__name__,
        )
        spawn_contract = None

    # Apply conversation prefix in the root command and propagate to child commands.
    prefixed_conversation_id = ensure_conversation_id_prefix(
        motet.conversation_id,
        getattr(agent_config, "conversation_id_prefix", None),
    )
    if prefixed_conversation_id and prefixed_conversation_id != motet.conversation_id:
        try:
            if motet_cmd is not None:
                motet_cmd.distributed_context.conversation_id = prefixed_conversation_id  # type: ignore[attr-defined]
            effective_context["conversation_id"] = prefixed_conversation_id
            if getattr(motet, "stack", None) is not None:
                setattr(motet.stack, "_current_conversation_id", prefixed_conversation_id)
        except Exception as conv_err:
            logger.warning(
                "agent_turn_conversation_prefix_apply_failed",
                requested=motet.conversation_id,
                prefixed=prefixed_conversation_id,
                error=str(conv_err),
            )

    # A shelved conversation (no turn for the shelving period) is put back before anything reads it; the turn
    # marks it in use in the same transaction, so the platform's shelving pass never takes it from under the turn.
    if motet.conversation_id:
        from motet.core.conversations.shelf import open_for_turn

        if open_for_turn(str(getattr(motet, "tenant_id", None) or ""), str(getattr(motet, "project_id", None) or "")
                         or "default", getattr(motet, "principal_id", None), str(motet.conversation_id)):
            logger.info("agent_turn_conversation_unshelved", conversation_id=motet.conversation_id)

    # Issue #139: bind/authorize conversation ownership before registry touch or memory.
    # Same-principal multi-agent / child turns continue; cross-principal access is rejected.
    from motet.core.conversations.ownership import authorize_motet_conversation_access

    authorize_motet_conversation_access(motet, bind_if_unclaimed=True)

    # One turn runs in a conversation at a time: this one holds it from here (waiting for another to end first)
    # until its row is stored, and reads the messages people send meanwhile.
    from motet.core.orchestration.turn.turn_inbox import enter_conversation, hold_reason

    inbox = enter_conversation(motet, agent_id=qualified_id, surface_id=str(effective_context.get("surface_id") or ""))

    # The agent's declared handoffs, at this turn's depth and path, ride the
    # command metadata to core.handoff (the tool reads its grant there).
    offered_handoffs = _turn_handoffs(agent_config, qualified_id, effective_context,
                                      str(getattr(motet, "tenant_id", None) or ""))
    if motet_cmd is not None:
        child_metadata = _build_child_metadata(
            motet_cmd.distributed_context.metadata or {},
            effective_context,
            DELEGATED_CONTEXT_KEYS,
            qualified_id=qualified_id,
            is_root_turn=not parent_command_id,
        )
        if not offered_handoffs:
            child_metadata.pop("handoffs", None)
        # The turn sets its own tool filter below; one a caller or a parent wrote never carries over.
        child_metadata.pop("tool_filter_metadata", None)
        motet_cmd.distributed_context.metadata = child_metadata

    # Register/touch conversation in the registry so it appears in conversation lists (ADR-0083: scope on create).
    if motet.conversation_id:
        try:
            surface_id = effective_context.get("surface_id") if isinstance(effective_context.get("surface_id"), str) else None
            motet.dispatch(
                [
                    (
                        conversation_register,
                        RegisterConversationData(
                            conversation_id=motet.conversation_id,
                            title=None,
                            agent_id=qualified_id,
                            surface_id=surface_id,
                        ),
                    )
                ]
            )
        except Exception as reg_err:  # the turn goes on; the conversation list misses its title or agent
            logger.warning("agent_turn_conversation_registry_touch_failed", conversation_id=motet.conversation_id,
                           error_type=type(reg_err).__name__, error=str(reg_err))

    # Build model policy from request context over config defaults over stack defaults.
    stack_cfg = getattr(getattr(motet, "stack", None), "config", None)
    model_policy = resolve_turn_model_policy(effective_context, agent_config, stack_cfg)
    provider = model_policy.provider
    model_name = model_policy.model_name
    model_profile_name = model_policy.model_profile_name
    enable_thinking = model_policy.enable_thinking
    reasoning_effort = model_policy.reasoning_effort

    # Normalize request messages and prepend configured system prompt.
    system_prompt = getattr(agent_config, "system_prompt", "") or ""
    if spawn_contract and spawn_contract.get("discover"):
        agent_meta = getattr(agent_config, "metadata", None) or {}
        discovery_prompt = (
            agent_meta.get("discovery_system_prompt")
            if isinstance(agent_meta, dict)
            else None
        )
        if discovery_prompt:
            system_prompt = str(discovery_prompt)
    system_prompt = with_model_name(system_prompt, provider, model_name)
    memory_policy = _turn_memory_policy(motet, qualified_id)
    system_prompt = _with_memory_section(system_prompt, memory_policy)
    system_prompt = with_started_from_section(system_prompt, spawn_row)
    prompt_policy = prompt_policy_from_agent(agent_config)
    history: List[Message] = assemble_turn_history(
        to_turn_messages(data.messages),
        system_prompt,
        prompt_policy,
    )
    protected_system_prefix = extract_protected_prefix(history)
    if prompt_policy != "motet_system_primary":
        logger.info(
            "agent_turn_prompt_policy",
            prompt_policy=prompt_policy,
            protected_system_count=len(protected_system_prefix),
            agent_id=getattr(agent_config, "agent_id", None),
        )

    # Resolve tools inside the root command so API/WS/CLI flows share one path.
    tool_registry = getattr(getattr(motet, "stack", None), "tool_registry", None) or motet.tools
    schema_exporter = ToolSchemaExporter(tool_registry)
    resolved_tools = resolve_tools(
        agent_config.tool_filter,
        tool_registry,
        schema_exporter,
        max_tools=getattr(agent_config, "max_tools", None),
    )
    if spawn_contract and not spawn_contract.get("discover"):
        declared = [
            str(name).strip()
            for name in (spawn_contract.get("tools") or [])
            if str(name).strip()
        ]
        if declared:
            from motet.core.tools.builtin.spawn_agents import resolve_child_tool_schemas

            caged = resolve_child_tool_schemas(motet, declared)
            if caged:
                resolved_tools = caged

    input_text = extract_turn_input_text(history)

    # ADR-0121 Phase 1 reader: evaluate the pending-action marker from the
    # latest root assistant message before conversation analysis, so a
    # trivial-looking reply ("ok") answering "Should I send it?" routes as a
    # confirmation instead of skip-classifying as a pleasantry. The helper
    # loads the marker, classifies the reply, computes the deferral
    # carry-forward, and builds the analysis routing hint; failures degrade
    # to nothing-pending routing.
    # The newest root turn's tail is read once: it carries the marker and the
    # conversation's active skill ids (read by the skill hook).
    from motet.core.conversations.pending_action import (
        build_pending_action_system_message,
        evaluate_pending_action,
    )
    from motet.core.conversations.auth_stop import load_auth_stop
    from motet.core.conversations.transcript_replay import (
        EMPTY_ROOT_TURN_TAIL,
        load_root_turn_tail,
        warm_turn_history,
    )

    # One read of the conversation's newest entries serves the tail and prepare_context's history.
    warm_turn_history(motet, motet.conversation_id)
    root_turn_tail = load_root_turn_tail(motet, motet.conversation_id)
    pending = evaluate_pending_action(root_turn_tail, input_text)

    # Lifecycle events on the task stream (each write sets the stream's TTL).
    motet.stream_event("start", command_type="agent_turn")
    # Explicit per-agent non-terminal lifecycle marker (complements generic `start`).
    motet.stream_event("agent_turn_start", agent_id=qualified_id)
    cmd_metadata = (
        getattr(getattr(motet_cmd, "distributed_context", None), "metadata", None) or {}
    ) if motet_cmd is not None else {}
    finalize_root_agent_id, finalize_root_turn = _resolve_transcript_primary(
        cmd_metadata, qualified_id, parent_command_id, resolve_agent_id,
    )
    # Grab a deterministic sequence number early so sub-agents that start
    # later get higher numbers. The sequence is passed to finalize_turn via
    # FinalizeTurnData and then stored on the completed transcript row.
    # Redis is a hard requirement — if INCR fails the system is unhealthy.
    # Owner-keyed allocation: a resumable turn re-runs this line on every
    # journal re-entry and must get the same number back (ADR-0150).
    from motet.core.conversations.transcript_storage import allocate_transcript_sequence_once

    assert motet.redis is not None, "Redis is required for transcript sequence allocation"
    reserve_sequence = allocate_transcript_sequence_once(
        motet.conversation_id,
        motet.redis,
        owner_id=str(motet.command_id),
        tenant_id=getattr(motet, "tenant_id", None),
    )

    turn_hooks = getattr(agent_config, "turn_hooks", None)
    analysis_metadata: Dict[str, Any] = {}
    prepared_context_info: Dict[str, Any] = {}
    final_response = ""
    turn_result: Dict[str, Any] = {}
    history_limited_by = ""

    def _turn_history_sent() -> Optional[Dict[str, Any]]:
        return history_sent_record(prepared_context_info, limited_by=history_limited_by,
                                   usage=extract_turn_usage(turn_result))

    def _persist_history_only(assistant_response: str) -> None:
        persist_history_only(
            motet=motet,
            turn_hooks=turn_hooks,
            finalize_turn=finalize_turn,
            history=inbox.with_taken(history),
            assistant_response=assistant_response,
            qualified_id=qualified_id,
            finalize_root_turn=finalize_root_turn,
            finalize_root_agent_id=finalize_root_agent_id,
            reserve_sequence=reserve_sequence,
            pending_action_carry=pending.carry,
            thinking_text=extract_thinking_text(turn_result),
            thinking_ms=extract_thinking_ms(turn_result),
            model_calls=extract_model_calls(turn_result),
            tool_summaries=extract_tool_summaries(turn_result),
            media=extract_generated_media(turn_result, assistant_response),
            cost_usd=extract_turn_cost(turn_result),
            history_sent=_turn_history_sent(),
            spawn_children=extract_spawn_children(turn_result),
        )

    def _save_stopped(reply: str) -> None:
        inbox.drain()  # what the loop had not read is stored with the row, not answered
        for said in (m.content for m in inbox.taken if m.role == "assistant"):
            reply = reply.replace(said, "", 1).strip()  # the row has it in its own place
        from motet.core.orchestration.context.prompt_fit import TOKEN_CALIBRATION_KEY as calibration_key
        from motet.core.orchestration.context.prompt_fit import stored_calibration
        from motet.core.orchestration.turn.stopped_turn import store_stopped_exchange
        from motet.core.skills.turn_skills import active_skills_transcript_metadata

        store_stopped_exchange(
            motet, history=inbox.with_taken(history), reply=reply, agent_id=qualified_id, root_turn=finalize_root_turn,
            root_agent_id=finalize_root_agent_id, transcript_sequence=reserve_sequence,
            pending_action_carry=pending.carry,
            assistant_metadata={**active_skills_transcript_metadata(motet.metadata),
                                **stored_calibration(motet.metadata.get(calibration_key))},
            history_sent=_turn_history_sent(),
        )

    if stop is not None and not parent_command_id:
        stop.arm(_save_stopped)

    def _maybe_suspended_turn_response(result: Any) -> Optional[Dict[str, Any]]:
        from motet.core.orchestration.turn.runtime.result import TurnResult, TurnResultKind

        if isinstance(result, TurnResult):
            if result.kind not in (
                TurnResultKind.SUSPENDED,
                TurnResultKind.AUTH_REQUIRED,
            ):
                return None
            payload = result.payload
        else:
            payload = result
        return _suspended_turn_response(
            motet, payload, qualified_id, parent_command_id,
            analysis_metadata, prepared_context_info,
            _persist_history_only,
        )

    motet.stream_event("turn", state="PREPARING")

    from motet.core.orchestration.context.prompt_fit import (
        TOKEN_CALIBRATION_KEY,
        calibration_ratio,
        calibration_window,
        turn_calibration,
    )

    # The previous turn's calibration, when it ran the same model; the loop updates it and finalize stores it.
    calibration = turn_calibration(root_turn_tail.assistant_metadata.get(TOKEN_CALIBRATION_KEY),
                                   provider or DEFAULT_MODEL_PROVIDER, model_name or DEFAULT_MODEL_NAME)
    motet.metadata[TOKEN_CALIBRATION_KEY] = calibration
    history_tokens, history_limited_by = _turn_history_tokens(
        agent_config, effective_context, provider, model_name, policy=memory_policy,
        learned_window=calibration_window(calibration))
    logger.info("agent_turn_history_tokens", history_tokens=history_tokens, limited_by=history_limited_by,
                model_provider=provider, model_name=model_name, token_ratio=calibration.get("ratio"))
    prep = run_pre_reasoning_hooks(
        motet=motet,
        turn_hooks=turn_hooks,
        history=history,
        pending=pending,
        # A sub-agent turn starts with no carried skills of its own.
        root_turn_tail=root_turn_tail if finalize_root_turn else EMPTY_ROOT_TURN_TAIL,
        effective_context=effective_context,
        agent_config=agent_config,
        input_text=input_text,
        resolved_tools=resolved_tools,
        schema_exporter=schema_exporter,
        protected_system_prefix=protected_system_prefix,
        conversation_analysis=conversation_analysis,
        ConversationAnalysisData=ConversationAnalysisData,
        prepare_context=prepare_context,
        extract_analysis_metadata=_extract_analysis_metadata,
        build_pending_action_system_message=build_pending_action_system_message,
        model_provider=provider,
        model_name=model_name,
        history_tokens=history_tokens,
        token_ratio=calibration_ratio(calibration) if calibration.get("ratio") else None,
    )
    analysis_metadata = prep.analysis_metadata
    prepared_context_info = prep.prepared_context_info
    turn_skill_ref_payload = prep.turn_skill_ref_payload
    skill_catalog_ref_objs = prep.skill_catalog_ref_objs
    skill_catalog_messages = prep.skill_catalog_messages
    active_skill_messages = prep.active_skill_messages
    resolved_tools = prep.resolved_tools
    history = inbox.with_unanswered(history)

    motet.stream_event("turn", state="THINKING")

    metadata = dict(getattr(agent_config, "metadata", None) or {})
    metadata.setdefault("configured_agent_id", getattr(agent_config, "agent_id", "agent"))
    metadata.setdefault("configured_agent_qualified_id", qualified_id)
    if turn_skill_ref_payload:
        metadata["skill_refs"] = turn_skill_ref_payload
    if skill_catalog_ref_objs:
        metadata["skill_catalog_refs"] = [
            r.model_dump(mode="json", exclude_none=True) for r in skill_catalog_ref_objs
        ]

    stored_filter = (
        spawn_contract.get("tool_filter_metadata")
        if isinstance(spawn_contract, dict)
        else None
    )
    if isinstance(stored_filter, dict) and stored_filter:
        discovery_filter_metadata = dict(stored_filter)
    else:
        discovery_filter_metadata = get_discovery_filter_metadata(
            getattr(agent_config, "tool_filter", None),
        ) or {}

    def _turn_has_attachments(messages: List[Message]) -> bool:
        for msg in reversed(messages):
            if getattr(msg, "role", None) == "user":
                return bool(getattr(msg, "attachments", None))
        return False

    if _turn_has_attachments(history):
        for tool_name in (
            "core.artifact_read",
            "core.search_artifacts",
            "core.artifact_view",
        ):
            discovery_filter_metadata = ensure_required_tool(discovery_filter_metadata, tool_name)

    # ADR-0121: on a fresh confirm, pin the prior turn's tool shortlist so
    # tool discovery does not run semantic search over the literal text
    # "ok". Routing-only for heuristic markers — the loop still plans the
    # call; no prefilled execution (that requires Phase 2 agent-declared
    # markers with complete staged parameters).
    pending_pinned_tools: List[str] = []
    if (
        pending.marker is not None
        and pending.status == "fresh"
        and pending.reply == "confirm"
    ):
        shortlist = pending.marker.get("tool_shortlist")
        if isinstance(shortlist, list):
            pending_pinned_tools = [str(t) for t in shortlist if t]
        for tool_name in pending_pinned_tools:
            discovery_filter_metadata = ensure_required_tool(discovery_filter_metadata, tool_name)
            resolved_tools = ensure_tool_schema(resolved_tools, tool_name, schema_exporter)

    if skill_catalog_messages:
        discovery_filter_metadata = ensure_required_tool(
            discovery_filter_metadata,
            ACTIVATE_SKILL_TOOL,
        )
    if active_skill_messages:
        for tool_name in SKILL_WORKSPACE_TOOLS:
            discovery_filter_metadata = ensure_required_tool(discovery_filter_metadata, tool_name)

    if offered_handoffs:
        resolved_tools = ensure_tool_schema(
            resolved_tools, "core.handoff", schema_exporter
        )
        discovery_filter_metadata = ensure_required_tool(
            discovery_filter_metadata, "core.handoff"
        )

    # Always forward discovery filter metadata so agent YAML
    # required_tools / prefix / exclude survive even when no skill/pending
    # pins are present (Cursor facade turns).
    if discovery_filter_metadata:
        metadata["tool_filter_metadata"] = discovery_filter_metadata
        if motet_cmd is not None:
            # On the command too: spawn_agents and the meta tools read it from the metadata their calls inherit.
            motet_cmd.distributed_context.metadata["tool_filter_metadata"] = discovery_filter_metadata

    from motet.core.orchestration.turn.output_contract import (
        apply_output_contract,
        resolve_output_contract,
    )

    output_contract = resolve_output_contract(data, agent_config)
    no_tools_constrained = False

    # Issue #188: Continue after budget — shared checkpoint + fresh budget.
    # Prefer rehydrate when a budget_continue snapshot exists; otherwise
    # steer the normal agent path with the same continuation prompt.
    budget_continue_handled = False
    if effective_context.get("continue_after_budget"):
        from motet.core.orchestration.turn.budget_continue import (
            CONTINUE_AFTER_BUDGET_USER_MESSAGE,
            inject_budget_continue_steering,
        )

        continued = continue_after_budget(
            motet,
            history=history,
            stream_key=motet.stream_key,
            max_iterations=int(getattr(agent_config, "max_iterations", AGENT_MAX_ITERATIONS) or AGENT_MAX_ITERATIONS),
            max_model_calls=getattr(agent_config, "max_model_calls", None),
            input_text=input_text or CONTINUE_AFTER_BUDGET_USER_MESSAGE,
            model_provider=provider or None,
            model_name=model_name or None,
            model_profile_name=model_profile_name,
            enable_thinking=enable_thinking,
            reasoning_effort=reasoning_effort,
            tool_filter_metadata=discovery_filter_metadata,
        )
        if continued is not None:
            if continued.conversation_history:
                history = list(continued.conversation_history)
            suspended_response = _maybe_suspended_turn_response(continued)
            if suspended_response is not None:
                return suspended_response
            motet.stream_event("turn", state="RESPONDING")
            turn_result = continued.payload
            final_response = extract_response_text(turn_result)
            budget_continue_handled = True
        else:
            history = inject_budget_continue_steering(history)

    if not budget_continue_handled:
        # Forced mode + turn_gate. no_tools streams one reply; everything
        # else is run_agent on this worker. Resolved locally — no command
        # hop, and nothing predicts a strategy.
        going_on: List[Message] = []  # the history of a loop that answers what arrived during a no-tools reply
        decision = resolve_turn_mode(
            context=effective_context,
            message=last_user_message(history),
            pending_action=pending.routing_hint,
            # A sub-agent turn reads no tail of its own.
            after_auth_stop=finalize_root_turn and load_auth_stop(root_turn_tail) is not None,
        )
        if decision.mode == "no_tools":
            turn_result, going_on = answer_messages_without_tools(
                motet,
                inbox,
                messages=history,
                reason=decision.no_tools_reason,
                provider=provider or DEFAULT_MODEL_PROVIDER,
                model_name=model_name or DEFAULT_MODEL_NAME,
                output_contract=output_contract,
            )
            no_tools_constrained = output_contract is not None and not going_on
        if decision.mode != "no_tools" or going_on:
            first_result = turn_result if going_on else None
            turn_result = run_agent(
                motet,
                _agent_data_for_turn(
                    query=input_text or "",
                    history=going_on or history,
                    qualified_id=qualified_id,
                    agent_config=agent_config,
                    provider=provider,
                    model_name=model_name,
                    model_profile_name=model_profile_name,
                    enable_thinking=enable_thinking,
                    reasoning_effort=reasoning_effort,
                    resolved_tools=resolved_tools,
                    metadata=metadata,
                    effective_context=effective_context,
                ),
            )
            if first_result is not None:
                turn_result = with_first_reply(turn_result, first_result)
        suspended_response = _maybe_suspended_turn_response(turn_result)
        if suspended_response is not None:
            return suspended_response
        motet.stream_event("turn", state="RESPONDING")
        final_response = extract_response_text(turn_result)

    history = inbox.with_taken(history)
    if output_contract is not None:
        final_response, turn_result = apply_output_contract(
            motet,
            history=history,
            turn_result=turn_result if isinstance(turn_result, dict) else {},
            contract=output_contract,
            provider=provider or DEFAULT_MODEL_PROVIDER,
            model_name=model_name or DEFAULT_MODEL_NAME,
            final_response=final_response,
            already_constrained=no_tools_constrained,
        )
        stamp_text_before_tools(motet.metadata, ())  # the reply is read by a program: it reads back as written

    # A stop that cut the reply short ends here: finalize would be refused; agent_turn stores the exchange.
    from motet.core.orchestration.turn.runtime import raise_if_turn_cancelled

    raise_if_turn_cancelled(motet)

    # COMPLETING lifecycle + finalize hook.
    motet.stream_event("turn", state="COMPLETING")
    run_finalize_hook(
        motet=motet,
        turn_hooks=turn_hooks,
        finalize_turn=finalize_turn,
        history=history,
        final_response=final_response,
        qualified_id=qualified_id,
        finalize_root_turn=finalize_root_turn,
        finalize_root_agent_id=finalize_root_agent_id,
        reserve_sequence=reserve_sequence,
        pending_action_carry=pending.carry,
        thinking_text=extract_thinking_text(turn_result),
        thinking_ms=extract_thinking_ms(turn_result),
        model_calls=extract_model_calls(turn_result),
        tool_summaries=extract_tool_summaries(turn_result),
        media=extract_generated_media(turn_result, final_response),
        cost_usd=extract_turn_cost(turn_result),
        history_sent=_turn_history_sent(),
        spawn_children=extract_spawn_children(turn_result),
    )
    if stop is not None:
        stop.disarm()  # finalize stored the turn: a stop from here on has nothing to add
    # The next turn reads the row just stored.
    next_task_id = inbox.settle(held=hold_reason(turn_result.get("stop_reason") if isinstance(turn_result, dict) else None))
    # Optional fail-soft export hooks (e.g. Langfuse generation push).
    run_after_finalize_hooks(
        motet=motet,
        turn_hooks=turn_hooks,
        history=history,
        final_response=final_response,
        qualified_id=qualified_id,
        usage=extract_turn_usage(turn_result),
        cost_usd=extract_turn_cost(turn_result),
        model=resolve_turn_model(
            turn_result, provider=provider, model_name=model_name
        ),
        context=effective_context,
    )

    return complete_agent_turn(
        motet,
        turn_result,
        final_response,
        qualified_id,
        parent_command_id,
        prepared_context_info,
        analysis_metadata,
        history_sent=_turn_history_sent(),
        next_task_id=next_task_id,
    )



__all__ = [
    "agent_turn",
    "_agent_data_for_turn",
    # Turn-lifecycle helpers
    "_build_child_metadata",
    "_resolve_transcript_primary",
    "_suspended_turn_response",
]

# Decorator-based commands auto-register themselves via @motet.command
