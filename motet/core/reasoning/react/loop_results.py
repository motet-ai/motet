"""
Motet - Agentic Loop Result / Usage Assembly

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Terminal-result and usage-accumulation helpers for the agentic loop (issue
    #147). Every path that ends an agentic turn — budget stop, stall stop, fast
    path, suspension, normal completion — returns the same dict shape, and every
    model call folds its usage and its cost into one running total.
    Those two concerns live here so that both the iteration conductor
    (agentic_loop) and the execution phases (loop_execution) can reach them
    without importing each other.

    This module exists to break an import cycle. agentic_loop imports
    loop_execution at module scope; loop_execution needs the result builder.
    loop_results has no intra-package imports, so both modules can depend on
    it at module scope without a cycle.

Dependencies:
    - typing only: this module is deliberately a leaf. Do not add imports from
      sibling react modules, or the cycle it exists to break comes back.
    - motet.core.tools.citations: the sources a tool's summary row carries
    - loop_observations.dispatched_tool_name: the name a ``core.tool_call`` row is recorded under

Usage:
    from motet.core.reasoning.react.loop_results import (
        accumulate_usage,
        build_loop_result,
        emit_usage_event,
        empty_usage_accumulator,
    )

    accumulated_usage = empty_usage_accumulator()
    accumulate_usage(accumulated_usage, stream_data)
    emit_usage_event(motet, accumulated_usage, stream_key=data.stream_key)
    return build_loop_result(
        "done", tool_results, iterations_used, "stop", accumulated_usage,
    )

Notes:
    - ``accumulate_tool_spend`` adds each tool call's envelope ``spend_usd``
      (model calls a tool made) to ``cost_usd``. What ``core.spawn_agents``
      calls report is also kept under ``spawn_cost_usd``, which
      ``rail_cost_usd`` leaves out of the dollar rail and no frame or
      result shows.
    - ``build_loop_result`` is the single writer of the loop's terminal contract
      (final_response / tool_results / iterations_used / stop_reason / usage,
      plus optional media, ``finalized``, display-only ``thinking_text``,
      display-only ``tool_summaries``, and display-only ``spawn_children``).
      Callers that hand-roll that dict will drift from the loop's other exit paths.
    - ``thinking_text`` is the joined provider reasoning for this loop only. It is
      for conversation GET / Chat Explorer reload. It is not assistant content.
      ``thinking_ms`` beside it is how long those model calls thought (each
      call's request-to-end-of-thinking time, summed).
    - ``model_calls`` is this loop's model calls as their activity rows read
      (step, label naming the model, status, duration_ms, model), so a
      reload shows the same steps the live rail did.
    - ``tool_summaries`` is the short name/status/preview list accumulated
      across this loop's tool rounds; a command's row also keeps the end of
      what it printed (``output``), and a tool with a plain-word row label
      keeps it (``label``). ``core.tool_call`` rows use the
      dispatched tool or workflow name. Optional duration_ms is the tool
      wall time. Spawn persist writes it on the nested transcript row. It is
      not a tool-call / tool-result replay item. A row's status (and
      ``code`` when it failed) is the tool result entry's, which the loop
      took from the outcome ``core.tool_execution`` decided; nothing here
      reads the result's shape. A failed row (status ``error`` / ``failed``)
      has no preview; the conversation display rows (``transcript_storage``)
      give it the fixed failure message.
    - ``spawn_children`` is the card-pointer list accumulated from
      ``core.spawn_agents`` envelopes this loop. It is written on the parent
      transcript row and omitted from next-turn model replay.
    - ``accumulate_usage`` mutates its first argument in place and assumes every
      token counter key is already present; agentic_loop seeds the zeroed dict at
      turn start. ``cost_usd`` is the exception: it is created on first priced
      model call so its absence stays distinguishable from a genuine zero.
    - The accumulator therefore holds a float alongside the int counters, which is
      why ``usage_accumulator`` is typed ``Dict[str, Any]`` on AgenticLoopData,
      LoopStateSnapshot, and TurnCheckpoint — a ``Dict[str, int]`` there rejects
      the cost on suspension.
    - ``_peel_usage_cost`` is the one split: tokens stay in ``usage``, dollars
      are top-level. The terminal result keeps a numeric ``0.0``; the chat
      ``usage`` frame only stamps ``cost_usd`` when priced (``> 0``).
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional

from motet.core.conversations.transcript_storage import TOOL_SUMMARY_OUTPUT_MAX, TOOL_SUMMARY_PREVIEW_MAX
from motet.core.tools.citations import tool_sources
from motet.core.reasoning.react.loop_observations import dispatched_tool_name
from motet.core.tools.result_formatting import FAILED_TOOL_STATUSES

_USAGE_COUNTER_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "reasoning_tokens",
    "tool_time_ms",
)


def empty_usage_accumulator() -> Dict[str, Any]:
    """Zeroed token/tool-time counters. ``cost_usd`` is added on first priced call."""
    return {key: 0 for key in _USAGE_COUNTER_KEYS}


# The part of ``cost_usd`` that ``core.spawn_agents`` children spent. It is shown
# in the turn's cost and left off the turn's dollar rail: each child has a rail of its own.
SPAWN_COST_KEY = "spawn_cost_usd"
_SPAWN_TOOL_NAMES = ("core.spawn_agents", "core.ask_agent")


def _peel_usage_cost(accumulated_usage: Dict[str, Any]) -> tuple[Dict[str, Any], Any]:
    usage = dict(accumulated_usage or {})
    usage.pop(SPAWN_COST_KEY, None)
    return usage, usage.pop("cost_usd", None)


def rail_cost_usd(accumulated_usage: Dict[str, Any]) -> float:
    """What the turn's dollar rail counts: the loop's model calls and its tools' model spend, less spawned children."""
    cost = float(accumulated_usage.get("cost_usd") or 0.0)
    spawned = float(accumulated_usage.get(SPAWN_COST_KEY) or 0.0)
    return max(cost - spawned, 0.0)


def accumulate_tool_spend(
    accumulated_usage: Dict[str, Any],
    tool_names: List[Any],
    child_metadata: Any,
) -> float:
    """Add each tool call's model spend to the turn's ``cost_usd``. Returns what was added.

    ``child_metadata`` is the tool join's per-child envelope metadata
    (``motet.last_join_metadata``), in the order of ``tool_names``. It is
    read from the children's envelopes, so a journal replay adds the same
    amounts a live run did. A call whose envelope reports no spend adds
    nothing and creates no ``cost_usd``: unknown, not free.
    """
    from motet.core.commands.response_models import metadata_spend

    if not isinstance(child_metadata, (list, tuple)):
        return 0.0
    added = 0.0
    for index, metadata in enumerate(child_metadata):
        spend = metadata_spend(metadata)
        if spend is None:
            continue
        accumulated_usage["cost_usd"] = float(accumulated_usage.get("cost_usd") or 0.0) + spend
        if index < len(tool_names) and tool_names[index] in _SPAWN_TOOL_NAMES:
            accumulated_usage[SPAWN_COST_KEY] = float(accumulated_usage.get(SPAWN_COST_KEY) or 0.0) + spend
        added += spend
    return added


def add_background_cost(usage: Optional[Dict[str, Any]], cost_usd: float, *, by_subagents: float) -> Dict[str, Any]:
    """``usage`` with what background work spent; ``by_subagents`` of it is counted as a waiting spawn's is."""
    total = {**empty_usage_accumulator(), **(usage or {})}
    for key, spent in (("cost_usd", cost_usd), (SPAWN_COST_KEY, by_subagents)):
        if spent > 0:
            total[key] = float(total.get(key) or 0.0) + spent
    return total


def _numeric_cost_usd(raw: Any, *, priced_only: bool) -> Optional[float]:
    """Parse a cost. ``priced_only`` drops ``<= 0`` so display never shows free."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        try:
            raw = float(raw)
        except ValueError:
            return None
    if not isinstance(raw, (int, float)):
        return None
    amount = float(raw)
    if priced_only and amount <= 0:
        return None
    return amount


def priced_cost_usd(raw: Any) -> Optional[float]:
    """Priced USD for a ``usage`` frame, or None when unknown (not free)."""
    return _numeric_cost_usd(raw, priced_only=True)


def usage_token_envelope(accumulated_usage: Dict[str, Any]) -> Dict[str, Any]:
    """Token/tool-time envelope with ``cost_usd`` removed."""
    usage, _raw = _peel_usage_cost(accumulated_usage)
    return usage


def duration_ms_from_payload(payload: Any) -> Optional[int]:
    """Non-negative tool wall time in milliseconds, or None."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("duration_ms")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw >= 0:
        return raw
    if isinstance(raw, float) and raw >= 0:
        return int(raw)
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _calls_by_id(tool_calls: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(tool_calls, list):
        return out
    for raw in tool_calls:
        if not isinstance(raw, dict):
            continue
        call_id = str(raw.get("tool_call_id") or raw.get("call_id") or "").strip()
        if call_id:
            out[call_id] = raw
    return out


def join_thinking_text(*parts: Any) -> Optional[str]:
    """Join non-empty reasoning strings for display persist. Empty → None."""
    chunks = [part.strip() for part in parts if isinstance(part, str) and part.strip()]
    return "\n\n".join(chunks) if chunks else None


def _preview_text(value: Any) -> Optional[str]:
    """One-line preview for a tool result. Never returns argument blobs or raw JSON.

    A structured result (a dict, or a string holding a JSON object or list,
    as ``core.tool_call`` returns its target's result) previews only its
    own ``preview`` field.
    """
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, dict):
        value = value.get("preview")
    if isinstance(value, str):
        return value.strip()[:TOOL_SUMMARY_PREVIEW_MAX] or None
    return None


def _printed_output(value: Any) -> str:
    """The end of what a command printed (a shell result's stdout, then its stderr), or "" for any other result."""
    payload = value.get("result") if isinstance(value, dict) and isinstance(value.get("result"), dict) else value
    if not isinstance(payload, dict):
        return ""
    parts = [payload[key] for key in ("stdout", "stderr") if isinstance(payload.get(key), str) and payload[key]]
    return "".join(part if part.endswith("\n") else part + "\n" for part in parts)[-TOOL_SUMMARY_OUTPUT_MAX:]


#: The status of a background call's row until its result is read, and of one whose turn ended first.
NO_RESULT = "no_result"


def background_start(result: Any) -> Optional[Dict[str, Any]]:
    """What ``core.tool_call`` says of a call it started without waiting (``call_id``, ``background``), or None."""
    meta = result.get("meta") if isinstance(result, dict) else None
    return meta if isinstance(meta, dict) and meta.get("background") and meta.get("call_id") else None


def summarize_tool_results(
    tool_results: Any,
    *,
    step: Optional[int] = None,
    tool_calls: Any = None,
    label_for: Optional[Callable[[str], Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    """Short {tool_name, label?, status, code?, preview?, output?, sources?, step?} rows from loop tool_results.

    ``core.tool_call`` is recorded under the dispatched tool or workflow name
    so chat reload shows the capability that ran, not the dispatcher. Each
    row's status and code are the entry's recorded outcome. A failed row has
    no preview, never its error text. A row carries the sources its result
    showed the model (``sources``: file places, web results, a bundle tool's
    or MCP tool's links), which the turn's citations are built from. A command's row keeps the end of what
    it printed (``output``: stdout then stderr, at most
    ``TOOL_SUMMARY_OUTPUT_MAX``), so a reload shows it under its step.
    ``label_for`` gives a tool's plain-word row label (``label``), the words
    the live ``tool_execution_started`` frame carried, so a reload shows them
    too; a tool without one is shown by its name. A call started in the
    background is a ``NO_RESULT`` row with its ``call_id``.
    """
    from motet.core.tools.builtin.start_conversation import find_conversation_offer

    out: List[Dict[str, Any]] = []
    if not isinstance(tool_results, list):
        return out
    calls = _calls_by_id(tool_calls)
    for entry in tool_results:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("tool_name") or "").strip()
        if not name:
            continue
        call_id = str(entry.get("tool_call_id") or "").strip()
        name = dispatched_tool_name(name, tool_call=calls.get(call_id), result=entry.get("result"))
        status = entry["status"]
        row: Dict[str, Any] = {"tool_name": name, "status": status}
        started = background_start(entry.get("result"))
        if started is not None:
            if started["background"] != "ok":
                continue  # the same call, running already, has its row
            # The result replaces the row when the loop reads it; a turn that ends first keeps it.
            row.update(status=NO_RESULT, call_id=started["call_id"])
        label = label_for(name) if label_for is not None else None
        if label:
            row["label"] = label
        if isinstance(step, int) and step > 0:
            row["step"] = step
        if status in FAILED_TOOL_STATUSES:
            # No preview here; the display rows give it the fixed failure message.
            code = entry.get("code")
            if isinstance(code, str) and code:
                row["code"] = code
        elif started is None:
            preview = _preview_text(entry.get("result"))
            if preview:
                row["preview"] = preview
            output = _printed_output(entry.get("result"))
            if output:
                row["output"] = output
            sources = tool_sources(name, entry.get("result"))
            if sources:
                row["sources"] = sources
            offer = find_conversation_offer(entry.get("result"))
            if offer is not None:
                row["conversation_offer"] = offer  # the card a reload shows
        duration_ms = duration_ms_from_payload(entry)
        if duration_ms is None:
            duration_ms = duration_ms_from_payload(entry.get("result"))
        if duration_ms is not None:
            row["duration_ms"] = duration_ms
        out.append(row)
    return out


def extend_tool_summaries(
    summaries: List[Dict[str, Any]],
    tool_results: Any,
    *,
    step: Optional[int] = None,
    tool_calls: Any = None,
    label_for: Optional[Callable[[str], Optional[str]]] = None,
) -> None:
    """Append this iteration's short tool rows onto the loop accumulator."""
    summaries.extend(
        summarize_tool_results(tool_results, step=step, tool_calls=tool_calls, label_for=label_for)
    )


def extend_spawn_children(
    accumulated: List[Dict[str, Any]],
    payload: Any,
) -> None:
    """Merge spawn card pointers from a spawn_agents envelope onto the loop.

    Early mint pointers and the completed fan-in share ``child_conversation_id``.
    The completed row overlays the early one so thinking, preview, and cost
    survive on the parent transcript.
    """
    if not isinstance(payload, dict):
        return
    raw: Any = None
    meta = payload.get("meta")
    if isinstance(meta, dict):
        raw = meta.get("spawn_children")
    if raw is None:
        inner = payload.get("result")
        if isinstance(inner, dict):
            inner_meta = inner.get("meta")
            if isinstance(inner_meta, dict):
                raw = inner_meta.get("spawn_children")
            if raw is None:
                raw = inner.get("spawn_children")
    if raw is None:
        raw = payload.get("spawn_children")
    if not isinstance(raw, list):
        return
    from motet.core.conversations.transcript_storage import overlay_spawn_child_pointer

    by_cid = {
        str(row.get("child_conversation_id") or "").strip(): index
        for index, row in enumerate(accumulated)
        if isinstance(row, dict) and str(row.get("child_conversation_id") or "").strip()
    }
    for row in raw:
        if not isinstance(row, dict):
            continue
        child_cid = str(row.get("child_conversation_id") or "").strip()
        if not child_cid:
            continue
        incoming = dict(row)
        existing_index = by_cid.get(child_cid)
        if existing_index is None:
            by_cid[child_cid] = len(accumulated)
            accumulated.append(incoming)
            continue
        accumulated[existing_index] = overlay_spawn_child_pointer(
            accumulated[existing_index], incoming
        )


def loop_display_fields(data: Any) -> Dict[str, Any]:
    """A loop's accumulated thinking, thinking time, model calls, tool summaries and spawn cards, as build_loop_result keywords."""
    return {
        "thinking_text": join_thinking_text(*data.thinking_parts),
        "thinking_ms": data.thinking_ms,
        "model_calls": list(data.model_calls or []),
        "tool_summaries": list(data.tool_summaries or []),
        "spawn_children": list(data.spawn_children or []),
    }


def _with_usage(result: Dict[str, Any], accumulated_usage: Dict[str, Any]) -> Dict[str, Any]:
    # Same peel as usage_stream_fields. Terminal results keep a numeric 0.0
    # (local / unpriced-but-reported); chat frames omit that as unknown.
    usage, raw = _peel_usage_cost(accumulated_usage)
    result["usage"] = usage
    cost = _numeric_cost_usd(raw, priced_only=False)
    if cost is not None:
        result["cost_usd"] = cost
    return result


def build_loop_result(
    final_response: str,
    tool_results: List[Dict[str, Any]],
    iterations_used: int,
    stop_reason: str,
    accumulated_usage: Dict[str, Any],
    *,
    media: Optional[List[Dict[str, Any]]] = None,
    finalized: bool = False,
    thinking_text: Optional[str] = None,
    thinking_ms: Optional[int] = None,
    model_calls: Optional[List[Dict[str, Any]]] = None,
    tool_summaries: Optional[List[Dict[str, Any]]] = None,
    spawn_children: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build standard loop return dict and attach usage (DRY).

    ``media`` (ADR-0113): artifact-backed media parts accumulated across iterations.
    Surfaced as a top-level ``media`` list so the terminal loop result carries images
    generated in earlier iterations even when its own ``tool_results`` is empty.

    ``finalized``: the loop asked the model for a tools-off write-up after a
    rail stop, and got text. The stop_reason stays the rail so parent
    Continue still works; spawn_agents treats this as an answer, not scaffolding.
    """
    payload = {
        "final_response": final_response,
        "tool_results": tool_results,
        "iterations_used": iterations_used,
        "stop_reason": stop_reason,
    }
    if media:
        payload["media"] = media
    if finalized:
        payload["finalized"] = True
    display_thinking = join_thinking_text(thinking_text)
    if display_thinking:
        payload["thinking_text"] = display_thinking
        if thinking_ms and thinking_ms > 0:
            payload["thinking_ms"] = int(thinking_ms)
    if model_calls:
        payload["model_calls"] = list(model_calls)
    display_summaries = list(tool_summaries or [])
    if display_summaries:
        payload["tool_summaries"] = display_summaries
    display_spawn = list(spawn_children or [])
    if display_spawn:
        payload["spawn_children"] = display_spawn
    return _with_usage(payload, accumulated_usage)


def usage_stream_fields(accumulated_usage: Dict[str, Any]) -> Dict[str, Any]:
    """Token envelope plus top-level ``cost_usd`` when the loop has a priced total.

    ``usage`` stays tokens; a dollar amount inside it would be read as a count.
    Absent ``cost_usd`` means unknown, not free.
    """
    usage, raw = _peel_usage_cost(accumulated_usage)
    fields = {key: value for key, value in usage.items() if value is not None}
    cost = priced_cost_usd(raw)
    if cost is not None:
        fields["cost_usd"] = cost
    return fields


def emit_usage_event(
    motet: Any,
    accumulated_usage: Dict[str, Any],
    *,
    stream_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Emit the chat ``usage`` frame for this running total. Returns the fields sent."""
    fields = usage_stream_fields(accumulated_usage)
    if stream_key is not None:
        motet.stream_event("usage", stream_key=stream_key, **fields)
    else:
        motet.stream_event("usage", **fields)
    return fields


def accumulate_usage(accumulated_usage: Dict[str, Any], usage_data: Dict[str, Any]) -> None:
    accumulated_usage["prompt_tokens"] += int(usage_data.get("prompt_tokens") or 0)
    accumulated_usage["completion_tokens"] += int(usage_data.get("completion_tokens") or 0)
    accumulated_usage["total_tokens"] += int(usage_data.get("total_tokens") or 0)
    accumulated_usage["cache_read_tokens"] += int(usage_data.get("cache_read_tokens") or 0)
    accumulated_usage["cache_creation_tokens"] += int(usage_data.get("cache_creation_tokens") or 0)
    accumulated_usage["reasoning_tokens"] += int(usage_data.get("reasoning_tokens") or 0)
    accumulated_usage["tool_time_ms"] += int(usage_data.get("tool_time_ms") or 0)

    # ADR-0018 cost, from the model command that priced this call. The key is
    # created on first sighting rather than seeded at zero: when no model call
    # reports a cost (tracking disabled or failed), the turn must surface no cost
    # at all, not a $0.00 that reads as free.
    call_cost = usage_data.get("cost_usd")
    if isinstance(call_cost, (int, float)):
        accumulated_usage["cost_usd"] = float(
            accumulated_usage.get("cost_usd") or 0.0
        ) + float(call_cost)
