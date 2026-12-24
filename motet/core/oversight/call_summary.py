"""
Motet - Call summaries: a waiting call in words a person can check

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    What an approval card says before anyone reads a call's arguments: a
    title and a few labelled lines ("Runs: Weekdays at 9:00 AM (UTC time)",
    "What it does: Asks the agent ..."). A tool that wants one registers a
    ``describe_call`` beside its ``asks_person``; the summary is built from
    the call's own arguments by that code, never written by the model, and
    the arguments stay readable next to it.

    ``summarize_call`` builds it where the request is raised, and the request
    keeps it. ``summary_of`` is what a reader is given: those words, or for a
    tool with no ``describe_call``, one that returns None or one that fails,
    "Run <tool>" with every argument whole.

Dependencies:
    - motet.core.tools.registry: a tool's ``describe_call``
    - structlog: a describer that failed

Usage:
    from motet.core.oversight.call_summary import CallSummary, SummaryLine, quoted, summarize_call

    def describe(params):
        return CallSummary("Send a note", (SummaryLine("To", quoted(params["to"])),))

    summarize_call("core.send_note", {"to": "Dana"})

Notes:
    - A value from the arguments goes into a line through ``one_line`` or
      ``quoted``: whitespace collapsed and cut short, so no value can look
      like another line of the card.
    - ``SummaryLine.time`` is the same instant as its text, as ISO 8601, for
      a client that shows the reader's own time.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import structlog

logger = structlog.get_logger(__name__)

#: Where a name or a setting in a title or a line is cut. An argument or a prompt never is.
VALUE_MAX_CHARS = 240


@dataclass(frozen=True)
class SummaryLine:
    """One labelled line; ``time`` is its instant when the text is one."""

    label: str
    text: str
    time: str = ""


@dataclass(frozen=True)
class CallSummary:
    """A call in words: what it is, then what it runs, when and how often."""

    title: str
    lines: Tuple[SummaryLine, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {"title": self.title,
                "lines": [{"label": line.label, "text": line.text, "time": line.time} for line in self.lines]}


def one_line(value: Any, limit: int = VALUE_MAX_CHARS) -> str:
    """``value`` as one short line of text."""
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else f"{text[:limit].rstrip()}…"


def quoted(value: Any, limit: int = VALUE_MAX_CHARS) -> str:
    return f"“{one_line(value, limit)}”"


def tool_words(tool_name: Any) -> str:
    """A tool's name as words: ``mcp.google_workspace.send_message`` is "send message" from google_workspace."""
    name = one_line(str(tool_name or ""), 120)
    head, _, last = name.rpartition(".")
    if name.startswith("workflow_"):
        return f"the workflow {quoted(name[len('workflow_'):])}"
    words = quoted(last.replace("_", " ") or name)
    if head in ("", "core"):
        return words
    return f"{words} from {head[len('mcp.'):] if head.startswith('mcp.') else head}"


def _whole(value: Any) -> str:
    """An argument as it was written; a structure as indented JSON, and an empty string as ``""``."""
    if isinstance(value, str) and value:
        return value
    return json.dumps(value, default=str, ensure_ascii=False, indent=2)


def argument_lines(arguments: Any) -> List[SummaryLine]:
    """One line for every argument, whole, its name in words. Nothing is left out or cut: any argument can be
    the one that matters."""
    if not isinstance(arguments, Mapping):
        return []
    return [SummaryLine(one_line(str(key).replace("_", " "), 120), _whole(value)) for key, value in arguments.items()]


def _indented(text: str) -> str:
    """``text`` with its own line breaks indented, so it cannot read as a line of what holds it."""
    return text.replace("\n", "\n  ")


def other_agent(agent_id: Any) -> str:
    """The agent a call names, or "" for the default one, which a card need not say."""
    name = str(agent_id or "")
    return "" if name == "core.default" else one_line(name, 80)


def command_words(command_type: Any, data: Any) -> Tuple[str, str]:
    """What running ``command_type`` with ``data`` does, and all of what it is given.

    Returns the words ("runs “web search”", "asks the agent") and the text under them: the whole prompt, quoted,
    or a "name: value" line for every argument.
    """
    data = data if isinstance(data, Mapping) else {}
    kind = str(command_type or "")
    kind = kind if "." in kind or not kind else f"core.{kind}"
    if kind == "core.agent_turn":
        said = data.get("message") or "\n".join(
            str(m.get("content") or "") for m in data.get("messages") or [] if isinstance(m, Mapping))
        agent = other_agent(data.get("agent_id"))
        who = f"the agent {agent}" if agent else "the agent"
        said = str(said).strip()
        return (f"asks {who}", f"“{said}”") if said else (f"starts a turn of {who}", "")
    if kind == "core.tool_execution":
        words, given = f"runs {tool_words(data.get('tool_name'))}", data.get("parameters")
    elif kind == "core.workflow_execution":
        name = data.get("workflow_name") or data.get("workflow_id")
        words, given = (f"runs the workflow {quoted(name)}" if name else "runs a workflow"), data.get("context")
    elif kind == "core.transform":
        return "reshapes what earlier steps returned", ""
    else:
        words, given = f"runs the command {one_line(kind, 80)}", data
    return words, "\n".join(_indented(f"{line.label}: {line.text}") for line in argument_lines(given))


def _inputs_in_words(text: str, inputs: Sequence[str]) -> str:
    """A step's placeholders for the workflow's inputs as words: ``{input.topic}`` is "the topic you give it".
    A placeholder for anything else (an earlier step's result) stays as written."""
    def said(match: "re.Match[str]") -> str:
        prefix, name = match.group(1), match.group(2)
        if not prefix and name not in inputs:
            return match.group(0)
        return f"the {name.replace('_', ' ')} you give it"

    return re.sub(r"\{\{?(input\.)?([A-Za-z_]\w*)\}\}?", said, text)


def _step_words(step: Mapping[str, Any]) -> str:
    """What one step does: what runs with all it is given, and whether it repeats or can be skipped.

    The step's name is left out: its author writes it, and it can claim something else than the step does.
    """
    if step.get("step_type") == "elicitation":
        asked = str(step.get("prompt") or step.get("elicitation_prompt") or "").strip()
        words, given = "asks you a question", f"“{asked}”" if asked else ""
    else:
        words, given = command_words(step.get("command_type"), step.get("command_data"))
    if step.get("foreach"):
        words += f", once for each item of {one_line(step['foreach'], 80)}"
    elif step.get("until"):
        words += f", again until {one_line(step['until'], 80)}"
    if step.get("skip_condition"):
        words += f", skipped when {one_line(step['skip_condition'], 80)}"
    words = words[:1].upper() + words[1:]
    return f"{words}\n  {_indented(given)}" if given else words


def step_lines(steps: Any, inputs: Sequence[str] = ()) -> List[SummaryLine]:
    """A line for every step of a workflow definition (a map by id, or a list)."""
    listed = list(steps.values()) if isinstance(steps, Mapping) else list(steps or [])
    return [SummaryLine(f"Step {number}", _inputs_in_words(_step_words(step if isinstance(step, Mapping) else {}),
                                                          inputs))
            for number, step in enumerate(listed, start=1)]


def instant_line(label: str, when: datetime) -> SummaryLine:
    """A time as a line: in words (UTC), with the instant for a client's own clock. No zone means UTC."""
    at = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    return SummaryLine(label, f"{at:%a, %b} {at.day}, {at.year} at {at:%H:%M} UTC", at.isoformat())


def generic_summary(tool_name: str, params: Mapping[str, Any]) -> Dict[str, Any]:
    """The words for a call whose tool gives none: its name and every argument, whole.

    Nothing is cut: for a tool Motet knows nothing about, any argument can be the one that matters. A value
    keeps its line breaks, and a card draws such a value as a block under its label so it cannot pose as
    another line.
    """
    return CallSummary(f"Run {tool_words(tool_name)}", tuple(argument_lines(params))).to_dict()


def summary_of(call: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """What a card says of a call a request holds: its tool's words for it, or else its name and arguments.

    None for a call that does not wait, and for one with its own card (a command on the person's device, a
    question to another of their conversations).
    """
    if not call.get("gated") or call.get("shell") or call.get("ask"):
        return None
    kept = call.get("summary")
    if isinstance(kept, dict):
        return kept
    return generic_summary(str(call.get("tool_name") or ""), call.get("parameters") or {})


def summarize_call(tool_name: str, params: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The call's summary as the request keeps it, or None when its tool gives none."""
    import motet.core.tools  # noqa: F401  (registers the built-ins on the shared registry)
    from motet.core.tools.registry import registry

    tool = registry.get(tool_name)
    if tool is None or tool.describe_call is None:
        return None
    try:
        summary = tool.describe_call(dict(params))
    except Exception as exc:
        # The request goes on with its arguments shown; a description is never a reason to drop it.
        logger.warning("call_summary_failed", tool_name=tool_name, error=str(exc), error_type=type(exc).__name__,
                       exc_info=True)
        return None
    return summary.to_dict() if summary else None


__all__ = ["CallSummary", "SummaryLine", "argument_lines", "command_words", "generic_summary", "instant_line",
           "one_line", "other_agent", "quoted", "step_lines", "summarize_call", "summary_of", "tool_words"]
