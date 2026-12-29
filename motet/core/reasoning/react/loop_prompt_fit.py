"""
Motet - Agentic Loop Prompt Fit

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    The agentic loop's side of ``motet.core.orchestration.context.prompt_fit``:
    before each model call the turn's prompt is fitted under its prompt limit
    (older tool outputs cleared, then past turns cut), after it the provider's
    reported prompt tokens calibrate the turn's estimate, and a "prompt is
    too long" refusal fits the prompt to the window the refusal named and
    lets the loop send the call once more. The turn's calibration record
    lives in ``motet.metadata["token_calibration"]``, which ``agent_turn``
    seeds from the previous turn on the same model and finalize stores.
    ``output_saver`` saves tool outputs to the artifact store, for a fit that
    clears them and for a sub-agent's turn that stores them.

Dependencies:
    - motet.core.orchestration.context.prompt_fit: estimates, limits, fitting and the calibration record
    - structlog: one log line per fit and per refusal

Usage:
    from motet.core.reasoning.react.loop_prompt_fit import (
        fit_before_call, note_model_call, refit_after_refusal,
    )

    estimated = fit_before_call(motet, data, tools)
    try:
        stream_data = call_model()
    except CommandExecutionError as refusal:
        estimated = refit_after_refusal(motet, data, tools, refusal)
        if estimated is None:
            raise
        stream_data = call_model()
    note_model_call(motet, data, estimated, stream_data, first_call=True)

Notes:
    - The loop's model is ``data.model_provider`` / ``data.model_name``
      (the defaults when unset); a record for another model is replaced.
    - Within a turn the latest call's ratio (``live_ratio``) sizes the next
      call; the first call's ratio is what the next turn reads.
    - Fitting mutates ``data.conversation_history`` in place, so the
      snapshot a suspended turn keeps holds the fitted history.
    - An output cleared without a stored copy is saved first, as text, in
      one ``motet.join`` of ``core.create_artifact`` calls per fit (only on
      a turn that passes its limit), so its stub names the copy.
    - The first fit of a turn that clears outputs appends one notice, a
      trailing user message (``clearing_notice_text``), on a Motet-owned
      turn; a hosted-tools turn's messages are the client's and get none.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, MutableMapping, Optional

import structlog

from motet.core.orchestration.context.prompt_fit import (
    RETRY_WINDOW_SHARE,
    TOKEN_CALIBRATION_KEY,
    calibration_ratio,
    calibration_window,
    clearing_notice_text,
    context_window,
    fit_prompt,
    has_clearing_notice,
    is_prompt_too_long,
    note_call,
    note_window,
    prompt_limit,
    tools_tokens,
    window_from_refusal,
)
from motet.core.orchestration.context.token_budget import UNKNOWN_WINDOW_HISTORY_TOKENS, approx_tokens

from .agent_data import DEFAULT_MODEL_NAME, DEFAULT_MODEL_PROVIDER

logger = structlog.get_logger(__name__)


def _model(data: Any) -> tuple[str, str]:
    return (str(getattr(data, "model_provider", None) or DEFAULT_MODEL_PROVIDER),
            str(getattr(data, "model_name", None) or DEFAULT_MODEL_NAME))


def _calibration(motet: Any) -> MutableMapping[str, Any]:
    """The turn's calibration record (created empty when the turn seeded none)."""
    metadata = getattr(motet, "metadata", None)
    if not isinstance(metadata, dict):
        return {}
    record = metadata.get(TOKEN_CALIBRATION_KEY)
    if not isinstance(record, dict):
        record = {}
        metadata[TOKEN_CALIBRATION_KEY] = record
    return record


def output_saver(motet: Any, *, saved_when: str = "cleared") -> Callable[[List[Any]], List[Optional[str]]]:
    """Save tool outputs to the artifact store, in one parallel wait: those about to be cleared, or (``saved_when``
    "turn_end") those a sub-agent's turn stores.

    Each is stored as text (``kind`` ``tool_artifact``, deleted with its
    conversation) so its stub can name it for ``core.artifact_read``. A
    failed save leaves that output's stub saying to run the tool again.
    """
    def save(messages: List[Any]) -> List[Optional[str]]:
        from motet.core.commands.builtin.artifacts import create_artifact
        from motet.core.commands.command_data_classes import CreateArtifactData

        conversation_id = getattr(motet, "conversation_id", None)
        calls = [(create_artifact, CreateArtifactData(
            payload=str(getattr(m, "content", "") or "").encode("utf-8"),
            content_type="text/plain",
            kind="tool_artifact",
            filename=f"{str(getattr(m, 'name', None) or 'tool').replace('.', '_')}.txt",
            conversation_id=conversation_id,
            metadata={"tool_name": getattr(m, "name", None), "tool_call_id": getattr(m, "tool_call_id", None),
                      "conversation_id": conversation_id, "saved_when": saved_when},
            trigger_derivations=False,
            include_text_derivation_for_json=False,
        )) for m in messages]
        try:
            results = motet.join(calls)
        except Exception as exc:
            logger.warning("agentic_loop_cleared_output_save_failed", outputs=len(messages), error=str(exc),
                           error_type=type(exc).__name__)
            return [None] * len(messages)
        ids = [str(r.get("artifact_id") or "") or None if isinstance(r, dict) else None for r in results]
        return ids + [None] * (len(messages) - len(ids))

    return save


def _note_clearing(data: Any, cleared: int) -> bool:
    """Append the turn's one clearing notice when outputs were cleared and it has none yet.

    A trailing user message, like the loop's budget notices: the system
    prompt and the tools stay the cached prefix. A hosted-tools turn
    (``inject_meta_tools`` False) is the client's conversation and gets none.
    """
    if not cleared or not getattr(data, "inject_meta_tools", True):
        return False
    history = data.conversation_history
    if has_clearing_notice(history):
        return False
    from motet.core.types import Message

    history.append(Message(role="user", content=clearing_notice_text(cleared),
                           metadata={"content_kind": "outputs_cleared_notice"}))
    return True


def _estimate(data: Any, tools: Optional[List[Any]]) -> int:
    return approx_tokens(data.conversation_history) + tools_tokens(tools)


def fit_before_call(motet: Any, data: Any, tools: Optional[List[Any]]) -> int:
    """Fit the turn's prompt under its limit; returns the uncalibrated estimate of what will be sent."""
    provider, model = _model(data)
    calibration = _calibration(motet)
    limit = prompt_limit(provider, model, calibration_window(calibration))
    result = fit_prompt(data.conversation_history, tool_tokens=tools_tokens(tools),
                        ratio=calibration_ratio(calibration, live=True), limit=limit, save=output_saver(motet))
    if result.changed:
        logger.info("agentic_loop_prompt_fitted", model_provider=provider, model_name=model, limit=limit,
                    outputs_cleared=result.cleared, turns_cut=result.turns_cut, tokens=result.tokens,
                    noticed=_note_clearing(data, result.cleared))
    return _estimate(data, tools)


def note_model_call(motet: Any, data: Any, estimated: int, stream_data: Optional[Dict[str, Any]], *,
                    first_call: bool) -> None:
    """Calibrate the turn's estimate from the call's reported prompt tokens."""
    reported = int((stream_data or {}).get("prompt_tokens") or 0)
    provider, model = _model(data)
    note_call(_calibration(motet), provider=provider, model=model, estimated=estimated, reported=reported,
              first_call=first_call)


def refit_after_refusal(motet: Any, data: Any, tools: Optional[List[Any]], refusal: Any) -> Optional[int]:
    """After a "prompt is too long" refusal, fit the prompt to the window it named.

    Returns the new estimate when the prompt changed and the call should be
    sent once more; None when the refusal is something else or nothing could
    be cleared or cut.
    """
    details = getattr(refusal, "details", None)
    if not is_prompt_too_long(details):
        return None
    provider, model = _model(data)
    calibration = _calibration(motet)
    sent = _estimate(data, tools)
    provider_message = details.get("provider_message") if isinstance(details, dict) else None
    window, prompt_tokens = window_from_refusal(provider_message or getattr(refusal, "message", ""))
    note_window(calibration, provider=provider, model=model, window=window)
    if prompt_tokens:
        note_call(calibration, provider=provider, model=model, estimated=sent, reported=prompt_tokens,
                  first_call=False)
    window = window or context_window(provider, model, calibration_window(calibration))
    limit = int((window or 2 * UNKNOWN_WINDOW_HISTORY_TOKENS) * RETRY_WINDOW_SHARE)
    result = fit_prompt(data.conversation_history, tool_tokens=tools_tokens(tools),
                        ratio=calibration_ratio(calibration, live=True), limit=limit, retry=True,
                        exact=bool(prompt_tokens), save=output_saver(motet))
    logger.warning("agentic_loop_prompt_too_long", model_provider=provider, model_name=model, window=window,
                   prompt_tokens=prompt_tokens, limit=limit, outputs_cleared=result.cleared,
                   turns_cut=result.turns_cut, tokens=result.tokens, retried=result.changed,
                   noticed=_note_clearing(data, result.cleared))
    return _estimate(data, tools) if result.changed else None


__all__ = ["fit_before_call", "note_model_call", "output_saver", "refit_after_refusal"]
