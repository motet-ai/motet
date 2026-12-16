"""
Motet - Scripted mock model (``mock-script``)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The ``mock`` provider's ``mock-script`` model: a stand-in that plays a
    turn of a stated shape, so a bench can load the runtime with long agent
    turns without a model provider's time, price or variance. The newest
    user message that carries a ``bench-script:`` line sets the shape: how
    many model calls the turn makes, how many tool calls each of them asks
    for and of which tool, how long each call takes and how many words each
    streams. Every call streams its words over its wait, as a model does;
    every call but the last then asks for its tool calls. The call's
    place in the turn is read from the request itself (the assistant
    messages since the script), so any worker can serve any call of a turn
    and a resumed turn carries on where it was.

Dependencies:
    - motet.core.types: canonical request, stream events and usage
    - motet.core.workers.concurrency_primitives: ``worker_sleep`` for the scripted waits

Usage:
    # one turn of 11 model calls, 2 s a call: ten say 40 words and ask for core.current_time, the last says 150
    messages = [{"role": "user", "content": "bench-script: calls=11 tools=1 delay=2 say=40 words=150"}]
    AgentTurnData(messages=messages, overrides={"model_provider": "mock", "model_name": "mock-script"})

    script = parse_script(request.messages)      # None when no message carries a script
    for event in scripted_stream(request, script): ...

Notes:
    - Script keys: ``calls`` (model calls in the turn, default 1), ``tools`` (tool calls asked for by each call
      but the last, default 1), ``delay`` (seconds a call takes, default 0), ``words`` (words of the last call's
      reply, default 40), ``say`` (words each earlier call streams before its tool calls, default 0), ``tool`` (canonical tool name, default ``core.current_time``) and ``args`` (the tool's
      arguments as JSON, the rest of the line; default ``{"timezone": "UTC", "call": "{n}"}`` for the default
      tool, else ``{}``).
    - ``{n}`` in the arguments becomes the tool call's number in the turn, so no two calls are the same: the
      agent loop ends a turn whose steps only repeat calls it has made. The default tool ignores ``call``.
    - A tool call names its tool canonically, whether or not the request lists it; the shared inbound helper
      reads a canonical name as it is.
    - Limits: 200 calls, 16 tools a call, 600 s a call, 5,000 words a call. A value outside them is clamped.
    - Usage is made up from sizes: a prompt token for every four characters of the request's messages, an
      output token for every word and 30 for each tool call asked for.
    - A call's wait: a third before its first word, the rest in up to twenty pauses between its words. A call
      with no words waits once.
    - A request with no script gets a one-line reply saying so; ``MockAdapter`` sends ``mock-small`` requests to
      its own echo and never here.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from ....types import (
    LLMRequest,
    LLMStreamEvent,
    LLMUsage,
    StopEvent,
    StopReason,
    TextDeltaEvent,
    ToolCallCompleteEvent,
    UsageEvent,
)

SCRIPT_MODEL = "mock-script"
SCRIPT_MARK = "bench-script:"
DEFAULT_TOOL = "core.current_time"
DEFAULT_ARGS = {"timezone": "UTC", "call": "{n}"}
CALL_NUMBER = "{n}"
MAX_CALLS = 200
MAX_TOOLS = 16
MAX_DELAY_S = 600.0
MAX_WORDS = 5000
NO_SCRIPT_REPLY = "mock-script: no bench-script line in the conversation."
_PAIR = re.compile(r"(\w+)=(\S+)")


@dataclass(frozen=True)
class Script:
    """One turn's shape."""

    calls: int = 1
    tools: int = 1
    delay: float = 0.0
    words: int = 40
    say: int = 0
    tool: str = DEFAULT_TOOL
    args: Dict[str, Any] = field(default_factory=dict)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _text(message: Any) -> str:
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", "")
    return content if isinstance(content, str) else ""


def _role(message: Any) -> str:
    role = message.get("role") if isinstance(message, dict) else getattr(message, "role", "")
    return str(role or "")


def script_from_line(line: str) -> Script:
    """The script a ``bench-script:`` line states; unknown keys and unreadable values keep the defaults."""
    body = line.split(SCRIPT_MARK, 1)[1]
    args: Optional[Dict[str, Any]] = None
    if " args=" in body:
        body, _, raw = body.partition(" args=")
        try:
            parsed = json.loads(raw.strip())
            args = parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            args = None
    pairs = dict(_PAIR.findall(body))

    def number(key: str, default: float) -> float:
        try:
            return float(pairs[key])
        except (KeyError, ValueError):
            return default

    tool = pairs.get("tool", DEFAULT_TOOL)
    if args is None:
        args = dict(DEFAULT_ARGS) if tool == DEFAULT_TOOL else {}
    return Script(
        calls=int(_clamp(number("calls", 1), 1, MAX_CALLS)),
        tools=int(_clamp(number("tools", 1), 1, MAX_TOOLS)),
        delay=_clamp(number("delay", 0.0), 0.0, MAX_DELAY_S),
        words=int(_clamp(number("words", 40), 1, MAX_WORDS)),
        say=int(_clamp(number("say", 0), 0, MAX_WORDS)),
        tool=tool,
        args=args,
    )


def parse_script(messages: List[Any]) -> Optional[Script]:
    """The script of the newest user message that carries one, or None."""
    for message in reversed(list(messages or [])):
        if _role(message) != "user":
            continue
        for line in _text(message).splitlines():
            if SCRIPT_MARK in line:
                return script_from_line(line)
    return None


def calls_made(messages: List[Any]) -> int:
    """Model calls this turn has already made: the assistant messages after the newest scripted user message."""
    made = 0
    for message in reversed(list(messages or [])):
        role = _role(message)
        if role == "user" and SCRIPT_MARK in _text(message):
            break
        if role == "assistant":
            made += 1
    return made


def _sleep(seconds: float) -> None:
    # Imported at the call: the adapters package loads before the worker package on some paths.
    from ....workers.concurrency_primitives import worker_sleep

    worker_sleep(seconds)


def _speak(words: int, delay: float) -> Iterator[LLMStreamEvent]:
    """``words`` text deltas over ``delay`` seconds: a third before the first, the rest in up to twenty pauses."""
    if not words:
        if delay:
            _sleep(delay)
        return
    if delay:
        _sleep(delay / 3)
    pause_every = max(1, words // 20)
    pause = (delay * 2 / 3) / max(1, words // pause_every)
    for index in range(words):
        yield TextDeltaEvent(text=f"word{index + 1} ")
        if delay and (index + 1) % pause_every == 0:
            _sleep(pause)


def _prompt_tokens(request: LLMRequest) -> int:
    return max(1, sum(len(_text(m)) for m in request.messages or []) // 4)


def scripted_stream(request: LLMRequest, script: Optional[Script]) -> Iterator[LLMStreamEvent]:
    """This call's events: its tool calls after the script's wait, or the turn's last reply streamed over it."""
    prompt_tokens = _prompt_tokens(request)
    if script is None:
        yield TextDeltaEvent(text=NO_SCRIPT_REPLY)
        yield UsageEvent(usage=LLMUsage(prompt_tokens=prompt_tokens, output_tokens=8, total_tokens=prompt_tokens + 8))
        yield StopEvent(reason=StopReason.NATURAL_STOP)
        return

    made = calls_made(request.messages)
    last = made >= script.calls - 1
    words = script.words if last else script.say
    yield from _speak(words, script.delay)
    output = words
    if not last:
        arguments = json.dumps(script.args)
        for index in range(script.tools):
            number = made * script.tools + index + 1
            yield ToolCallCompleteEvent(call_id=f"mock_{uuid.uuid4().hex[:24]}", tool_name=script.tool,
                                        arguments_json=arguments.replace(CALL_NUMBER, str(number)))
        output += 30 * script.tools
    yield UsageEvent(usage=LLMUsage(prompt_tokens=prompt_tokens, output_tokens=output, total_tokens=prompt_tokens + output))
    yield StopEvent(reason=StopReason.NATURAL_STOP if last else StopReason.TOOL_CALLS)


__all__ = ["SCRIPT_MARK", "SCRIPT_MODEL", "Script", "calls_made", "parse_script", "script_from_line", "scripted_stream"]
