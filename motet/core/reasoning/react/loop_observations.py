"""
Motet - Agentic Loop Observation Formatting Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Observation formatting helpers for the agentic loop: workflow step
    summaries for LLM consumption, MCP result text extraction, and the
    per-tool observation clip applied before tool messages enter
    conversation history. Clip side comes from
    RegisteredTool.presentation.observation_clip (head or tail; default
    head). Head keeps the start of a result, where page text, lists and
    ranked results put what matters, within
    MOTET_AGENTIC_SNAPSHOT_OBSERVATION_MAX_CHARS (48k, matching
    http_get_browser preferred_tokens=12000). Tail is declared by the tools
    whose verdict comes last (the shells and process control)
    and keeps MOTET_AGENTIC_TOOL_OBSERVATION_MAX_CHARS (8k). Both budgets
    come from motet.core.tools.observation_budget. A tool whose output is
    already bounded sets presentation.observation_max_chars as its own
    ceiling (core.artifact_read: one head budget plus its footer), so a
    window the model asked for arrives whole. ``dispatched_tool_name``
    names the tool a result belongs to (a ``core.tool_call`` call's target),
    which owns its clip policy, its sources and its summary row.
    Image tools opt in with presentation.observation_media=image; in-band
    pixels are redacted here and attached as a MediaPart sidecar in
    loop_skills. Transcript-wide compaction is not here.

Dependencies:
    - motet.core.tools.observation_budget: The head and tail budgets
    - motet.core.tools.result_formatting: Shared MCP text unwrap

Usage:
    from motet.core.reasoning.react.loop_observations import (
        format_workflow_steps,
        extract_text_from_mcp_result,
        clip_observation,
        dispatched_tool_name,
        observation_clip_from_presentation,
        observation_limit_from_presentation,
        observation_media_from_presentation,
        _TOOL_OBSERVATION_MAX_CHARS,
    )

    text = format_workflow_steps(workflow_result)
    subject = dispatched_tool_name(tool_name, tool_call=tool_call)
    clip = observation_clip_from_presentation(presentation)
    clipped = clip_observation(
        text,
        limit=observation_limit_from_presentation(presentation),
        artifact_id=artifact_id,
        observation_clip=clip,
    )

Notes:
    - Clip policy stays local here: this is the only cut between a tool's
      result and the model context. The full result is a tool artifact that
      core.artifact_read pages from the offset the clip marker names. A
      result that crossed the queue as a view is clipped to no more than the
      view's own head and tail, so its one marker names true offsets.
    - MCP text unwrap lives in motet.core.tools.result_formatting and is
      re-exported here so loop_execution / tests keep a stable import path.
    - Naming: the helpers are public (no leading underscore) because they
      cross a module boundary; clip budgets stay module-private. A leading
      underscore here would make Pyright report the definition as unaccessed
      and the importer as reportPrivateUsage.
    - loop_execution is the production caller; agentic_loop does not use
      these helpers directly. Import and patch them here.
    - core.tool_call unwraps to the target name so catalog fetches read the
      target tool's presentation.observation_clip, not the dispatcher's.
    - A tool declares tail on register() (or MCP YAML: a service default with
      per-tool overrides); anything else, missing or unknown, is head. HTTP
      same-turn freshness stays on SNAPSHOT_TOOL_NAMES.
    - presentation.observation_max_chars (positive int) replaces the head or
      tail default budget for that tool. Missing, zero, or malformed values
      keep the default. The artifact_read pointer is appended only when the
      clip actually discarded text, so a tool under its own ceiling never
      invites a re-read of itself.
    - Image tools set presentation.observation_media=image. The loop attaches
      a vision sidecar from artifact ids; extract_text never dumps pixels.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from motet.core.tools.observation_budget import (
    HEAD_OBSERVATION_MAX_CHARS,
    TAIL_OBSERVATION_MAX_CHARS,
)
from motet.core.tools.presentation import (
    DISPATCH_TOOL_NAME,
    dispatch_target_name,
    normalize_tool_name,
)
from motet.core.tools.name_hints import model_tool_name
from motet.core.tools.result_formatting import (
    cut_back_to_line,
    cut_forward_to_line,
    extract_text_from_mcp_result,
)

_HEAD_CLIP = "head"
_TAIL_CLIP = "tail"
_OBSERVATION_MAX_CHARS_KEY = "observation_max_chars"


def format_workflow_steps(workflow_result: Dict[str, Any]) -> str:
    """
    Format workflow execution steps into readable text for LLM consumption.

    For the **final step** of a successful workflow, surfaces content without
    any length trimming so the LLM receives the actual workflow payload and
    does not need to fabricate a response from partial context.

    Primary output field resolution (in order):
    1. ``workflow_result["output_field"]`` — explicit declaration in the workflow
       YAML (e.g. ``output_field: digest_markdown``).  The named field is read
       from the final step's data and included verbatim.
    2. Fallback: the ``result`` key from the final step's data, also untrimmed.
       Intermediate steps always use this fallback.

    Workflow authors who want rich content (markdown, reports, summaries, etc.)
    surfaced to the LLM should declare ``output_field`` in their workflow YAML.
    Without it the LLM only sees whatever is in the ``result`` key of each step.

    Args:
        workflow_result: Workflow execution result dict produced by WorkflowExecutor,
            containing ``step_results``, ``workflow_id``, ``workflow_name``,
            ``execution_time_ms``, and optionally ``output_field``.

    Returns:
        Formatted text describing workflow execution and steps for LLM consumption.
    """
    if not isinstance(workflow_result, dict):
        return str(workflow_result)

    workflow_name = workflow_result.get("workflow_name", workflow_result.get("workflow_id", "Unknown Workflow"))
    step_results = workflow_result.get("step_results", {})
    execution_time_ms = workflow_result.get("execution_time_ms", 0)
    output_field = workflow_result.get("output_field")

    if not step_results:
        return f"Workflow '{workflow_name}' completed (no steps executed)"

    step_ids = list(step_results.keys())
    last_step_id = step_ids[-1] if step_ids else None

    lines = [
        f"✅ Workflow '{workflow_name}' completed successfully",
        f"Execution time: {execution_time_ms:.0f}ms",
        "",
        "**Workflow Steps:**",
    ]

    for step_id, step_result in step_results.items():
        if not isinstance(step_result, dict):
            continue

        if "status" not in step_result and ("tool_outcome" in step_result or "executed" in step_result):
            # A resumed run keeps a tool step's unwrapped result; its outcome says how it went.
            raw_outcome = step_result.get("tool_outcome")
            outcome: Dict[str, Any] = raw_outcome if isinstance(raw_outcome, dict) else {}
            step_status = str(outcome.get("status") or ("success" if step_result.get("executed") else "unknown"))
            step_data = step_result
        else:
            step_status = step_result.get("status", "unknown")
            step_data = step_result.get("data") or {}

        step_name = step_data.get("name", step_id) if isinstance(step_data, dict) else step_id
        tool_name = step_data.get("tool_name", "") if isinstance(step_data, dict) else ""

        status_icon = "✅" if step_status == "success" else "❌"
        lines.append(f"\n{status_icon} **{step_name}** ({step_id})")

        if tool_name:
            lines.append(f"   Tool: {tool_name}")

        if isinstance(step_data, dict):
            is_last_step = step_id == last_step_id

            if is_last_step and step_status == "success" and output_field:
                # Workflow declared its primary output field — surface it in full.
                rich_output = step_data.get(output_field)
                if rich_output:
                    lines.append(f"\n{rich_output}")
                else:
                    # The declared field was empty; fall back to result key.
                    result_val = step_data.get("result")
                    if isinstance(result_val, str) and result_val:
                        lines.append(f"   Result: {result_val}")
            else:
                # Intermediate steps, or final step without output_field declaration:
                # show the result key — no trim.
                step_result_data = step_data.get("result") or {}
                if isinstance(step_result_data, dict):
                    result_text = extract_text_from_mcp_result(step_result_data)
                    if result_text:
                        lines.append(f"   Result: {result_text}")
                elif isinstance(step_result_data, str) and step_result_data:
                    lines.append(f"   Result: {step_result_data}")

        if step_status != "success":
            error = step_result.get("error", "Unknown error")
            lines.append(f"   Error: {error}")

    return "\n".join(lines)


# extract_text_from_mcp_result is imported from result_formatting (shared with
# core.transform mcp_text). Re-exported so loop_execution and tests keep this path.


#: Max characters of a single tool result surfaced to the LLM. This clip is
#: the only guard between a large result (a 1 MiB shell capture, a whole book)
#: and the model context window.
#: Default 8k to keep multi-tool implement chunks from ballooning prompt tokens;
#: full results may still be in TOOL_ARTIFACT for artifact_read.
_TOOL_OBSERVATION_MAX_CHARS = TAIL_OBSERVATION_MAX_CHARS

#: Snapshot fetches already paid for the page body. Keep the article start so
#: the next model step can write up without a default artifact_read hop.
#: Still clipped — a whole page in every tool message is expensive on multi-fetch turns.
_SNAPSHOT_OBSERVATION_MAX_CHARS = HEAD_OBSERVATION_MAX_CHARS


def dispatched_tool_name(
    tool_name: Optional[str],
    *,
    tool_call: Optional[Dict[str, Any]] = None,
    result: Any = None,
) -> str:
    """The tool a call's result belongs to: the target of a ``core.tool_call`` call, else the tool itself.

    ``core.tool_call`` returns the target's payload, so the target's name owns
    the observation's clip policy (``http_get_browser``), the sources the
    model is shown and cited for, and the call's summary row. What the
    dispatcher reports it ran (a workflow's ``meta.tool_name``) wins over
    what the call asked for; both are canonical (``core__web_search`` reads
    ``core.web_search``).
    """
    name = (tool_name or "").strip()
    if name != DISPATCH_TOOL_NAME:
        return name

    # What the dispatcher reports it ran wins; otherwise what the call asked for.
    meta = result.get("meta") if isinstance(result, dict) else None
    if isinstance(meta, dict) and isinstance(meta.get("tool_name"), str):
        reported = normalize_tool_name(meta["tool_name"])
        if reported:
            return reported
    call = tool_call if isinstance(tool_call, dict) else {}
    params = call.get("parameters")
    if not isinstance(params, dict):
        params = call.get("arguments")
    return dispatch_target_name(name, params)


def normalize_observation_clip(value: Any) -> str:
    """Return ``head`` or ``tail``. Only an explicit ``tail`` is tail; anything else is ``head``."""
    if isinstance(value, str) and value.strip().lower() == _TAIL_CLIP:
        return _TAIL_CLIP
    return _HEAD_CLIP


def observation_clip_from_presentation(presentation: Optional[Dict[str, Any]]) -> str:
    """Read ``presentation.observation_clip``; default ``head``."""
    if not isinstance(presentation, dict):
        return _HEAD_CLIP
    return normalize_observation_clip(presentation.get("observation_clip"))


def observation_limit_from_presentation(presentation: Optional[Dict[str, Any]]) -> int:
    """Read ``presentation.observation_max_chars``; ``0`` means the clip-side default.

    A tool whose output is already bounded (``core.artifact_read`` caps its
    window at ``max_chars``) declares that bound here so the loop does not
    clip a window the model explicitly asked for. Only a positive integer
    counts; booleans, strings, and non-positive values fall back to the
    head or tail default.
    """
    if not isinstance(presentation, dict):
        return 0
    raw = presentation.get(_OBSERVATION_MAX_CHARS_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return raw if raw > 0 else 0


def clip_observation(
    text: str,
    limit: int = 0,
    *,
    artifact_id: Optional[str] = None,
    observation_clip: Optional[str] = None,
    total_chars: Optional[int] = None,
    head_chars: Optional[int] = None,
    tail_chars: Optional[int] = None,
    prefix_chars: int = 0,
) -> str:
    """Clip an observation string to ``limit`` chars, on line boundaries.

    ``limit`` of ``0`` selects the clip-side default (48k head, 8k tail);
    a tool's ``presentation.observation_max_chars`` arrives here as a
    positive ``limit`` and replaces that default. ``observation_clip`` None
    is head, the default side. Tail tools (pytest, compose, git) put the
    verdict at the end, so keep a short head and the remainder as tail.

    A cut lands just after a newline when one is in the last tenth of the
    kept part. The marker says which characters were cut and, with an
    ``artifact_id``, the ``core.artifact_read`` call that reads on from the
    first of them (named with ``model_tool_name``, as the model's tool list
    shows it); without one, that the rest was not stored.

    When ``text`` is a view (``result_view``: the head and tail of a result
    too large to carry), ``total_chars`` is the result text's full length
    and ``head_chars`` / ``tail_chars`` how much of each end the view
    holds. The kept part then never reaches past the view's head or into
    its tail's start, whatever ``limit`` is, so the model reads one marker
    (this one) and every offset in it is an offset in the result text.
    ``prefix_chars`` is the length of what the loop put before the result
    text (its Sources block). Offsets the marker names are the ones
    ``core.artifact_read`` pages by.
    """
    snapshot = normalize_observation_clip(observation_clip) == _HEAD_CLIP
    if limit == 0:
        limit = (
            _SNAPSHOT_OBSERVATION_MAX_CHARS if snapshot else _TOOL_OBSERVATION_MAX_CHARS
        )
    # A view that left text out: clip it even under the limit, and only inside the ends it holds.
    view_cut = (total_chars is not None and head_chars is not None
                and head_chars + (tail_chars or 0) < total_chars)
    if limit <= 0 or (len(text) <= limit and not view_cut):
        return text
    full = (total_chars + prefix_chars) if view_cut and total_chars is not None else len(text)
    head_cap = prefix_chars + (head_chars or 0) if view_cut else len(text)
    tail_cap = (tail_chars or 0) if view_cut else len(text)
    aid = (artifact_id or "").strip()
    read = model_tool_name("core.artifact_read")
    result_chars = full - prefix_chars

    def marker(first: int, last: int) -> str:
        start = max(first - prefix_chars, 0)
        span = f"characters {start:,}-{last - prefix_chars:,} of {result_chars:,} not shown"
        if aid:
            return f"...[{span}; read on with {read} artifact_id={aid} offset_chars={start}]..."
        return f"...[{span}; they were not stored]..."

    budget = max(limit - len(marker(full, full)) - 2, 64)
    if snapshot:
        head_end = cut_back_to_line(text, min(budget, head_cap))
        head = text[:head_end]
        return head + ("" if head.endswith("\n") else "\n") + marker(head_end, full)
    head_end = cut_back_to_line(text, min(budget // 4, head_cap))
    tail_start = cut_forward_to_line(text, max(len(text) - min(budget - budget // 4, tail_cap), head_end))
    head, tail = text[:head_end], text[tail_start:]
    gap_end = full - len(tail)
    return head + ("" if head.endswith("\n") else "\n") + marker(head_end, gap_end) + "\n" + tail
