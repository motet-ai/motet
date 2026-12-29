"""
Motet - Prompt Fit: calibrated token counts, cleared tool outputs and the retry when a prompt is too long

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    Keeps a turn's prompt within what its model takes. Three parts:

    - **Calibration.** Motet estimates tokens as characters / 4
      (``token_budget.message_tokens``). After a model call the provider's
      reported ``prompt_tokens`` against the estimate of what was sent is
      the model's ratio. The turn keeps it under ``TOKEN_CALIBRATION_KEY``
      in its metadata (``{"model": "provider/model", "ratio": r,
      "window": w}``) and stores it on its assistant message, so the next
      turn of the conversation reads it from the conversation's tail. A
      record is used only by a turn of the same model: after a switch the
      turn starts from the plain estimate. ``ratio`` is from the turn's
      first model call (the history's mix of text); ``live_ratio``, from
      the latest call, sizes the turn's own later calls and is not stored.
      ``window`` is the context window a provider's refusal named, when
      smaller than the catalog's.
    - **Cleared tool outputs.** Before each model call, when the
      calibrated estimate of the prompt passes the turn's prompt limit
      (``prompt_limit``: 80% of the model's context window, and no more
      than its first price step), older tool outputs (the turn's own, and
      earlier turns' results that a sub-agent's history holds in full) are
      replaced by a stub, oldest first, until the prompt is at most 60% of
      the limit. The newest round's outputs and outputs under 2,000
      characters are kept. An output with no stored copy is saved to the
      artifact store as it is cleared (the caller's ``save``), so the stub
      names its ``artifact_id`` and ``core.artifact_read``, and says several
      stored outputs can be read in one step. An output that
      may not be stored (``NO_STORE_KEY``: a deny-listed or sensitive tool)
      is cleared only on the retry, and its stub says to run the tool
      again, as does one whose save failed. The first time a turn's outputs
      are cleared the loop adds one notice (``clearing_notice_text``): how
      many are already cleared, note what you need from each new result as
      it arrives, and read back a cleared output the task needs before the
      final answer. When
      clearing is not enough, past turns are cut in blocks of
      ``HISTORY_BLOCK_TURNS``, oldest first, and the line before the oldest
      kept turn is rewritten.
    - **The retry.** A provider's "prompt is too long" refusal
      (``provider_prompt_too_long``) is answered once per model call: the
      prompt is fitted to 90% of the window the refusal named (else the
      model's), every clearable output cleared and past turns cut while it
      is over that; a refusal that names no token counts cuts at least one
      block unless outputs were cleared. Then the call is sent again.

Dependencies:
    - motet.core.orchestration.context.token_budget: the estimate, blocks and the earlier-turns line
    - motet.core.models.registry: context windows and price steps
    - motet.core.models.adapters.providers.message_history_sanitizer: tool-call spans a cut leaves orphaned
    - motet.core.tools.name_hints: ``core.artifact_read`` as the model's tool list shows it

Usage:
    from motet.core.orchestration.context.prompt_fit import fit_prompt, prompt_limit, note_call

    limit = prompt_limit("anthropic", "claude-haiku-5-5", learned_window=None)
    result = fit_prompt(history, tool_tokens=tools_tokens(tools), ratio=1.1, limit=limit)
    note_call(calibration, provider="anthropic", model="claude-haiku-5-5",
              estimated=40_000, reported=44_300, first_call=True)

Notes:
    - A tool message whose output went to the artifact store carries the
      id in ``metadata["artifact_id"]`` (set where the loop appends it).
    - ``left_out_output_text`` is the stub the history budget puts in place of
      a stored turn's result (``token_budget``). A chat's stored results are
      previews, under ``CLEAR_MIN_CHARS``, so neither replaces them.
    - The ratio is clamped to 0.5..3.0 and rounded to two places, so a
      small change does not move the history's cut.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, MutableMapping, Optional, Tuple

from ...types import TOOL_ARTIFACT_KEY
from .token_budget import (
    EARLIER_TURNS_SOURCE,
    HISTORY_BLOCK_TURNS,
    UNKNOWN_WINDOW_HISTORY_TOKENS,
    approx_tokens,
    earlier_turns_text,
    message_tokens,
    note_earlier_turns,
)

#: Key of the turn's calibration record in ``motet.metadata`` and on the stored assistant message.
TOKEN_CALIBRATION_KEY = "token_calibration"
#: ``metadata`` key of a tool message whose output was cleared.
CLEARED_KEY = "output_cleared"
#: ``metadata`` key of a tool message whose output may not be stored (a sensitive or deny-listed tool).
NO_STORE_KEY = "no_store"
PROMPT_LIMIT_WINDOW_SHARE = 0.8
CLEAR_TARGET_SHARE = 0.6
RETRY_WINDOW_SHARE = 0.9
CLEAR_MIN_CHARS = 2_000
PROMPT_TOO_LONG_CODE = "provider_prompt_too_long"
#: Opens the one notice a turn gets when its tool outputs start being cleared (a trailing user message).
CLEARING_NOTICE_PREFIX = "[outputs cleared]"
_RATIO_MIN, _RATIO_MAX = 0.5, 3.0
_SYSTEM_ROLES = ("system", "developer")

# A provider's refusal: (the window, the prompt's tokens), whichever it names.
_WINDOW_PATTERNS: Tuple[Tuple[re.Pattern[str], int, int], ...] = (
    (re.compile(r"(\d[\d,]*) tokens > (\d[\d,]*) maximum"), 2, 1),  # Anthropic
    (re.compile(r"maximum context length is (\d[\d,]*) tokens.*?(?:resulted in|requested) (\d[\d,]*)",
                re.S), 1, 2),  # OpenAI, DeepSeek
    (re.compile(r"input token count \((\d[\d,]*)\) exceeds the maximum number of tokens allowed \((\d[\d,]*)\)"),
     2, 1),  # Gemini
    (re.compile(r"maximum prompt length is (\d[\d,]*) but the request contains (\d[\d,]*)"), 1, 2),  # xAI
    (re.compile(r"maximum context length is (\d[\d,]*)"), 1, 0),
    (re.compile(r"token limit:? (\d[\d,]*)"), 1, 0),  # Moonshot
)


def _number(text: Optional[str]) -> Optional[int]:
    try:
        return int(str(text).replace(",", "")) if text else None
    except ValueError:
        return None


def window_from_refusal(text: Any) -> Tuple[Optional[int], Optional[int]]:
    """The context window and the prompt's tokens a "prompt is too long" refusal names (None when it names none)."""
    message = str(text or "")
    for pattern, window_group, tokens_group in _WINDOW_PATTERNS:
        match = pattern.search(message)
        if match:
            return _number(match.group(window_group)), _number(match.group(tokens_group)) if tokens_group else None
    return None, None


def model_key(provider: Optional[str], model: Optional[str]) -> str:
    """``provider/model``, the model a calibration record belongs to."""
    return f"{provider or ''}/{model or ''}"


def turn_calibration(stored: Optional[Mapping[str, Any]], provider: Optional[str],
                     model: Optional[str]) -> Dict[str, Any]:
    """The stored record when it belongs to this model; empty otherwise (a switched model starts over)."""
    if not isinstance(stored, Mapping) or stored.get("model") != model_key(provider, model):
        return {}
    record: Dict[str, Any] = {"model": stored["model"]}
    ratio = stored.get("ratio")
    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and ratio > 0:
        record["ratio"] = _clamped(float(ratio))
    window = stored.get("window")
    if isinstance(window, int) and not isinstance(window, bool) and window > 0:
        record["window"] = window
    return record


def _clamped(ratio: float) -> float:
    return round(min(max(ratio, _RATIO_MIN), _RATIO_MAX), 2)


def calibration_ratio(calibration: Optional[Mapping[str, Any]], *, live: bool = False) -> float:
    """The ratio to scale estimates by: the turn's latest call's when ``live``, else the stored one; 1.0 without."""
    if not calibration:
        return 1.0
    value = calibration.get("live_ratio") if live else None
    value = value if value is not None else calibration.get("ratio")
    return float(value) if isinstance(value, (int, float)) and value > 0 else 1.0


def calibration_window(calibration: Optional[Mapping[str, Any]]) -> Optional[int]:
    """The window a provider's refusal named for this model, or None."""
    window = (calibration or {}).get("window")
    return int(window) if isinstance(window, int) and window > 0 else None


def _for_model(calibration: MutableMapping[str, Any], provider: Optional[str], model: Optional[str]) -> None:
    key = model_key(provider, model)
    if calibration.get("model") != key:
        calibration.clear()
        calibration["model"] = key


def note_call(calibration: MutableMapping[str, Any], *, provider: Optional[str], model: Optional[str],
              estimated: int, reported: int, first_call: bool) -> None:
    """Record a model call's reported prompt tokens against the estimate of what was sent."""
    if estimated <= 0 or reported <= 0:
        return
    _for_model(calibration, provider, model)
    ratio = _clamped(reported / estimated)
    calibration["live_ratio"] = ratio
    if first_call or "ratio" not in calibration:
        calibration["ratio"] = ratio


def note_window(calibration: MutableMapping[str, Any], *, provider: Optional[str], model: Optional[str],
                window: Optional[int]) -> None:
    """Record the context window a provider's refusal named."""
    if not window or window <= 0:
        return
    _for_model(calibration, provider, model)
    known = calibration_window(calibration)
    calibration["window"] = min(window, known) if known else window


def stored_calibration(calibration: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """What the turn's assistant message keeps for the next turn: model, ratio and window (no live ratio)."""
    if not calibration or not calibration.get("model"):
        return {}
    record = {key: calibration[key] for key in ("model", "ratio", "window") if calibration.get(key) is not None}
    return {TOKEN_CALIBRATION_KEY: record} if len(record) > 1 else {}


def context_window(provider: Optional[str], model: Optional[str],
                   learned_window: Optional[int] = None) -> Optional[int]:
    """The model's context window: the catalog's, lowered to one a refusal named."""
    from motet.core.models.registry import get_model_spec

    spec = get_model_spec(provider, model) if provider and model else None
    window = getattr(spec, "context_window_tokens", None) if spec is not None else None
    if learned_window:
        window = min(int(window), learned_window) if window else learned_window
    return int(window) if window else None


def first_price_step(provider: Optional[str], model: Optional[str]) -> Optional[int]:
    """The prompt size, in tokens, where the model's price first goes up; None when it has none."""
    from motet.core.models.registry import get_model_spec

    spec = get_model_spec(provider, model) if provider and model else None
    tiers = list(getattr(getattr(spec, "pricing", None), "prompt_tiers", None) or [])
    return min(int(tier.above_prompt_tokens) for tier in tiers) if tiers else None


def prompt_limit(provider: Optional[str], model: Optional[str], learned_window: Optional[int] = None) -> int:
    """The turn's prompt limit: 80% of the context window (an unknown one counts as twice the unknown history),
    and no more than the first price step."""
    window = context_window(provider, model, learned_window) or 2 * UNKNOWN_WINDOW_HISTORY_TOKENS
    limit = int(window * PROMPT_LIMIT_WINDOW_SHARE)
    step = first_price_step(provider, model)
    return min(limit, step) if step else limit


def tools_tokens(tools: Optional[List[Any]]) -> int:
    """Estimated tokens of the tool schemas sent with a call (characters / 4 of their JSON)."""
    chars = 0
    for tool in tools or []:
        if hasattr(tool, "model_dump_json"):
            chars += len(tool.model_dump_json())
        else:
            chars += len(json.dumps(tool, default=str))
    return chars // 4


def is_prompt_too_long(details: Any) -> bool:
    """True when a failed model call's error details carry ``provider_prompt_too_long``."""
    return isinstance(details, Mapping) and details.get("code") == PROMPT_TOO_LONG_CODE


@dataclass
class FitResult:
    """What fitting a prompt did: outputs cleared, past turns cut, and the estimate after it."""

    cleared: int = 0
    turns_cut: int = 0
    tokens: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.cleared or self.turns_cut)


def _sequence(msg: Any) -> Optional[int]:
    from motet.core.conversations.transcript_replay import TURN_SEQUENCE_KEY

    value = (getattr(msg, "metadata", None) or {}).get(TURN_SEQUENCE_KEY)
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def is_large_output(msg: Any) -> bool:
    """Whether ``msg`` is a tool output long enough to be worth replacing by a stub, and is not one yet."""
    return (getattr(msg, "role", None) == "tool" and not (getattr(msg, "metadata", None) or {}).get(CLEARED_KEY)
            and len(getattr(msg, "content", "") or "") >= CLEAR_MIN_CHARS)


def _stub_start(msg: Any, why: str) -> Tuple[str, Optional[str]]:
    """How a tool output's stub opens (the tool, ``why`` the output is gone, its size), and its saved copy's id."""
    name = getattr(msg, "name", None) or "the tool"
    size = len(getattr(msg, "content", "") or "")
    return (f"[Output of {name} {why} ({size:,} characters).",
            (getattr(msg, "metadata", None) or {}).get(TOOL_ARTIFACT_KEY))


def cleared_output_text(msg: Any) -> str:
    """The stub a cleared tool output is replaced by."""
    from motet.core.tools.name_hints import model_tool_name

    head, artifact_id = _stub_start(msg, "cleared to keep this turn within the model's context")
    if artifact_id:
        return (f"{head} It is stored: call {model_tool_name('core.artifact_read')} with "
                f"artifact_id \"{artifact_id}\" to read it again; several stored outputs can be read in one step.]")
    return f"{head} Run the tool again if you need it.]"


def left_out_output_text(msg: Any) -> str:
    """The stub a stored turn's tool result is replaced by when the history does not fit."""
    from motet.core.tools.result_formatting import rest_of_result_hint

    head, artifact_id = _stub_start(msg, "left out of the history to fit")
    return f"{head} {rest_of_result_hint(artifact_id)}]"


def left_out_arguments(arguments_json: str) -> str:
    """A stored call's arguments for a history that does not fit: valid JSON, each long text cut to its start.

    The short values (a path, a query) stay, so a later turn still sees what the call was about.
    """
    from motet.core.tools.result_formatting import HISTORY_RESULT_CHARS

    def cut(value: Any) -> Any:
        if isinstance(value, dict):
            return {name: cut(item) for name, item in value.items()}
        if isinstance(value, list):
            return [cut(item) for item in value]
        if isinstance(value, str) and len(value) > HISTORY_RESULT_CHARS:
            return (f"{value[:HISTORY_RESULT_CHARS]}... [the rest of these {len(value):,} characters was sent, and is "
                    "left out of the history to fit]")
        return value

    try:
        text = json.dumps(cut(json.loads(arguments_json)), ensure_ascii=False)
    except ValueError:
        text = ""
    if text and len(text) < CLEAR_MIN_CHARS:
        return text
    return json.dumps({"left_out": f"{len(arguments_json):,} characters of arguments, to fit the history"})


def clearing_notice_text(cleared: int = 0) -> str:
    """The notice a turn gets once, when its tool outputs start being cleared.

    A cleared output can be read back, but each read costs a round and its
    text is cleared again later. The model's own messages are never cleared,
    so what it writes down from a result stays for the rest of the turn.
    ``cleared`` is how many outputs are gone when the notice is written: the
    model made no note of those, so it is told to read back the ones the
    task still needs before it answers.
    """
    from motet.core.tools.name_hints import model_tool_name

    read = model_tool_name("core.artifact_read")
    gone = (f"{cleared} output{'s are' if cleared != 1 else ' is'} already cleared" if cleared > 0
            else "Some outputs are already cleared")
    return (f"{CLEARING_NOTICE_PREFIX} This turn's tool outputs no longer fit in the model's context together, so "
            "the older ones were replaced by short notes, and later ones will be as the turn goes on. From now on, "
            "when a result arrives, put what you need from it (figures, names, quotes, links) in your own message "
            "before you call the next tool: your messages are never cleared. A cleared output is stored: read it "
            f"again with {read}, only the ones you need (max_chars reads a part), several in one step. {gone}: "
            "when the task needs something from one that is not in your own messages, read it back before your "
            "final answer. Do not leave it out, and do not ask whether to.")


def has_clearing_notice(messages: List[Any]) -> bool:
    """True when the turn already carries its clearing notice."""
    return any(getattr(m, "role", None) == "user" and isinstance(getattr(m, "content", None), str)
               and m.content.startswith(CLEARING_NOTICE_PREFIX) for m in messages)


def _clearable(messages: List[Any], *, everything: bool = False) -> List[int]:
    """Indexes of the tool outputs that may be cleared, oldest first (never the newest round's).

    A sub-agent's history holds earlier turns' results in full, so those are cleared with the turn's own.

    An output that may not be stored (``NO_STORE_KEY``) is cleared only when
    ``everything`` (the retry after a refusal), since nothing could bring it
    back but running the tool again.
    """
    last_assistant = max((i for i, m in enumerate(messages) if getattr(m, "role", None) == "assistant"), default=-1)
    out = []
    for index, msg in enumerate(messages[:max(last_assistant, 0)]):
        if is_large_output(msg) and (everything or not (getattr(msg, "metadata", None) or {}).get(NO_STORE_KEY)):
            out.append(index)
    return out


#: Saves outputs about to be cleared; returns each one's artifact id (None when it could not be saved).
SaveOutputs = Callable[[List[Any]], List[Optional[str]]]


def save_copies(outputs: List[Any], save: SaveOutputs) -> None:
    """Save those of ``outputs`` that have no saved copy and may be stored; each one's id goes on its message."""
    unsaved = [m for m in outputs if not (getattr(m, "metadata", None) or {}).get(TOOL_ARTIFACT_KEY)
               and not (getattr(m, "metadata", None) or {}).get(NO_STORE_KEY)]
    if not unsaved:
        return
    for msg, artifact_id in zip(unsaved, save(unsaved)):
        if artifact_id:
            msg.metadata = {**(msg.metadata or {}), TOOL_ARTIFACT_KEY: artifact_id}


def _clear(messages: List[Any], tokens: int, *, target: int, ratio: float, everything: bool,
           save: Optional[SaveOutputs]) -> Tuple[int, int]:
    chosen: List[Any] = []
    for index in _clearable(messages, everything=everything):
        if not everything and tokens <= target:
            break
        msg = messages[index]
        stub_tokens = len(cleared_output_text(msg)) // 4 + 20
        tokens -= int((message_tokens(msg) - stub_tokens) * ratio)
        chosen.append(msg)
    if not chosen:
        return 0, tokens
    if save is not None:
        save_copies(chosen, save)
    for msg in chosen:
        msg.content = cleared_output_text(msg)
        msg.content_parts = None
        msg.metadata = {**(msg.metadata or {}), CLEARED_KEY: True}
    return len(chosen), tokens


def _cut_block(messages: List[Any]) -> int:
    """Cut the oldest block of stored past turns and rewrite the earlier-turns line; returns turns cut."""
    from motet.core.models.adapters.providers.message_history_sanitizer import sanitize_orphan_tool_call_messages
    from motet.core.types import AUTHORED_PROMPT_KEY, Message

    sequences = sorted({seq for seq in (_sequence(m) for m in messages) if seq is not None})
    if not sequences:
        return 0
    cut = set(sequences[:HISTORY_BLOCK_TURNS])
    first_cut = next(i for i, m in enumerate(messages) if _sequence(m) in cut)
    kept = [m for m in messages if _sequence(m) not in cut
            and (getattr(m, "metadata", None) or {}).get("source") != EARLIER_TURNS_SOURCE]
    kept, _stats = sanitize_orphan_tool_call_messages(kept)
    messages[:] = kept
    if len(cut) < len(sequences):
        note_earlier_turns(messages)
    else:
        line = Message(role="system", content=earlier_turns_text(max(cut)),
                       metadata={"source": EARLIER_TURNS_SOURCE, AUTHORED_PROMPT_KEY: True})
        index = min(first_cut, len(messages))
        while index < len(messages) and getattr(messages[index], "role", None) in _SYSTEM_ROLES:
            index += 1
        messages.insert(index, line)
    return len(cut)


def fit_prompt(messages: List[Any], *, tool_tokens: int, ratio: float, limit: int,
               retry: bool = False, exact: bool = False, save: Optional[SaveOutputs] = None) -> FitResult:
    """Fit ``messages`` (changed in place) under ``limit`` calibrated tokens.

    Before a call (``retry`` False): under the limit nothing changes; over
    it, the turn's older tool outputs are cleared, oldest first, down to
    60% of the limit, then past turns are cut a block at a time while the
    prompt is still over the limit. On the retry after a refusal the
    provider has said the prompt does not fit, so every clearable output is
    cleared and past turns are cut while the prompt is over ``limit``; when
    the refusal named no token counts (``exact`` False) the estimate is not
    trusted and at least one block is cut, unless outputs were cleared.
    ``save`` stores, before they are cleared, the outputs that have no
    stored copy and may be stored, so every stub can name one.
    """
    def estimate() -> int:
        return int((approx_tokens(messages) + tool_tokens) * ratio)

    tokens = estimate()
    result = FitResult(tokens=tokens)
    if tokens <= limit and not retry:
        return result
    goal = limit if retry else int(limit * CLEAR_TARGET_SHARE)
    result.cleared, tokens = _clear(messages, tokens, target=goal, ratio=ratio, everything=retry, save=save)
    if result.cleared:
        tokens = estimate()
    must_cut = retry and not exact and not result.cleared
    while tokens > limit or must_cut:
        must_cut = False
        cut = _cut_block(messages)
        if not cut:
            break
        result.turns_cut += cut
        tokens = estimate()
    result.tokens = tokens
    return result


__all__ = [
    "CLEARED_KEY", "CLEARING_NOTICE_PREFIX", "CLEAR_MIN_CHARS", "FitResult",
    "clearing_notice_text", "has_clearing_notice", "NO_STORE_KEY", "PROMPT_TOO_LONG_CODE", "SaveOutputs", "RETRY_WINDOW_SHARE",
    "TOKEN_CALIBRATION_KEY", "TOOL_ARTIFACT_KEY", "calibration_ratio", "calibration_window", "cleared_output_text",
    "context_window", "first_price_step", "fit_prompt", "is_large_output", "is_prompt_too_long", "model_key",
    "note_call", "note_window", "prompt_limit", "save_copies", "stored_calibration", "tools_tokens", "turn_calibration",
    "window_from_refusal",
]
