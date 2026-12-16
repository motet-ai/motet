"""
Motet - Chat CLI

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-12

Description:
    CLI commands for chatting with the AI agent. Persists conversation_id in
    ~/.motet/config.json so follow-up messages keep context. ``--agent``
    names the agent (the default agent otherwise); a conversation stays with
    the agent it started with, so a follow-up needs no ``--agent`` and
    naming another agent starts a new conversation. Optional flags
    mirror ChatRequest fields from POST /api/v1/chat (model flags map to
    overrides: model_provider, model_name, model_profile_name). The agent
    searches the person's files itself; there are no file-scope flags.
    With ``--stream`` the command reads the turn's server-sent events and
    prints the reply's text as its ``token`` frames arrive; another agent's
    text in the same turn (an invited or spawned agent) is printed whole,
    headed ``[agent-id]``, when that agent finishes, so agents answering at
    once never mix. An ``error`` frame ends the command with that message,
    and a frame it cannot read is reported on stderr.
    With ``--json`` the output is for a program: without ``--stream`` the
    route's whole answer as one JSON document; with ``--stream`` one JSON
    object a line for every frame of the turn,
    ``{"event": <name>, "data": {...}}`` (and ``"id"`` when the frame has
    one), so a script sees tool calls, thinking, usage and the stop reason
    as well as the reply. A turn that fails ends the lines with
    ``{"ok": false, "error": {...}}`` and exit 1.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API requests and their errors
    - motet_sdk.cli._config: the saved conversation and its agent
    - motet_sdk.cli._output: CliError (the command's failure), the ``--json``
      option and the error document

Usage:
    motet chat --message "Hello"       # Chat with AI agent (keeps context)
    motet chat --message "Hi" --stream # Stream response
    motet chat --message "Hi" --json   # The whole answer as JSON
    motet chat --message "Hi" --stream --json | jq -r 'select(.event == "token").data.t'
    motet chat --message "New topic" --new  # Start a new conversation
    motet chat --message "Debate this" --agent roundtable.facilitator --stream
    motet chat --message "And the counter-argument?"   # same conversation, same agent
    motet chat --message "Hello" --provider openai --model-name gpt-4o
    motet chat --message "Hi" --model-profile my-profile

Notes:
    - Aligns with API structure (api/v1/chat.py)
    - Uses conversation_id from config for session continuity
    - A request the API refuses (a 4xx: an agent it does not know, or one
      that may not be used from the ``cli`` surface) leaves the saved
      conversation as it was before the command ran
"""

import json
import uuid
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import click

from ._api import api_request, api_url_option
from ._auth import get_api_headers
from ._config import get_chat_agent_id, get_chat_conversation_id, set_chat_conversation
from ._output import CliError, emit_json, error_document, json_option


def _frames(lines: Iterable[bytes]) -> Iterator[Tuple[str, str, Any]]:
    """Each frame of a streamed turn as ``(id, event, data)``; ``id`` is "" when the frame has none.

    A frame is an optional ``id:`` line, an ``event:`` line and a ``data:``
    line of JSON, ended by a blank line. A ``data:`` line that is not JSON
    is reported on stderr and skipped.
    """
    entry, event = "", ""
    for raw in lines:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        if not line.strip():
            entry, event = "", ""
        elif line.startswith("id:"):
            entry = line[len("id:"):].strip()
        elif line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            try:
                data = json.loads(line[len("data:"):])
            except json.JSONDecodeError:
                click.echo(f"\nmotet: skipped a {event or 'stream'} frame that is not JSON", err=True)
                continue
            yield entry, event, data
            entry, event = "", ""  # a frame has one data line


def _turn_error(frame: Any) -> CliError:
    """The failure an ``error`` frame reports."""
    frame = frame if isinstance(frame, dict) else {}
    return CliError(str(frame.get("error") or "The turn failed."), kind="api", details=frame,
                    hint="Try again." if frame.get("retryable") else None)


class _StreamPrinter:
    """Prints a streamed turn for a person: the conversation's agent's text as it arrives, another agent's whole.

    The conversation's agent is the one whose ``agent_turn_start`` comes
    first. Text from any other agent (a nested turn: an invited panelist, a
    spawned helper, a workflow step's agent) is held per agent and printed
    as one block, headed by its agent id, when that agent's
    ``agent_turn_complete`` arrives; what is still held at the end is
    printed then. Two agents answering at once therefore never mix.
    """

    def __init__(self) -> None:
        self.root: Optional[str] = None
        self.printed = False      # any of the conversation's agent's text printed
        self.mid_line = False     # the last thing printed did not end a line
        self.wrote = False        # anything printed at all
        self.held: Dict[str, List[str]] = {}

    def _nested(self, frame: Dict[str, Any]) -> Optional[str]:
        agent = frame.get("agent_id")
        if frame.get("parent_agent_id") or (agent and self.root and agent != self.root):
            return str(agent or frame.get("parent_agent_id"))
        return None

    def _write(self, text: str) -> None:
        if text:
            click.echo(text, nl=False)
            self.mid_line, self.wrote = not text.endswith("\n"), True

    def _block(self, agent: str, text: str) -> None:
        if self.mid_line:
            click.echo()
        click.echo(f"[{agent}] {text.strip()}")
        self.mid_line, self.wrote = False, True

    def frame(self, event: str, frame: Dict[str, Any]) -> None:
        if event == "agent_turn_start" and self.root is None and not frame.get("parent_agent_id"):
            self.root = frame.get("agent_id") or None
            return
        nested = self._nested(frame)
        if event == "token":
            if nested:
                self.held.setdefault(nested, []).append(str(frame.get("t", "")))
            else:
                self._write(str(frame.get("t", "")))
                self.printed = True
        elif event == "agent_turn_complete" and nested:
            text = "".join(self.held.pop(nested, [])) or str(frame.get("final_response") or "")
            if text.strip():
                self._block(nested, text)
            elif frame.get("stop_reason") == "error":
                self._block(nested, "(its turn failed)")
        elif event == "end" and not nested:
            self.flush()
            if not self.printed and frame.get("content"):
                self._write(str(frame["content"]))
                self.printed = True

    def flush(self) -> None:
        """Print every nested agent's text still held."""
        for agent, parts in list(self.held.items()):
            text = "".join(parts)
            if text.strip():
                self._block(agent, text)
        self.held.clear()


def _print_stream(lines: Iterable[bytes]) -> None:
    """Print a streamed turn's reply as its ``token`` frames arrive, then a newline (``_StreamPrinter``).

    The ``end`` frame's ``content`` is printed when no token came (a reply
    that was not streamed); an ``error`` frame raises its message.
    """
    printer = _StreamPrinter()
    for _entry, event, frame in _frames(lines):
        if not isinstance(frame, dict):
            continue
        if event == "error":
            printer.flush()
            if printer.mid_line:
                click.echo()
            raise _turn_error(frame)
        printer.frame(event, frame)
    printer.flush()
    if printer.mid_line or not printer.wrote:
        click.echo()


def _print_stream_json(lines: Iterable[bytes]) -> Optional[CliError]:
    """Print every frame of a streamed turn as one JSON object a line; the turn's failure, if it reported one.

    Each line is ``{"event": <name>, "data": <the frame>}``, with ``"id"``
    first when the frame has one. Nothing is left out or reordered.
    """
    failure: Optional[CliError] = None
    for entry, event, frame in _frames(lines):
        record = {"id": entry} if entry else {}
        record.update(event=event, data=frame)
        click.echo(json.dumps(record, default=str))
        if event == "error":
            failure = _turn_error(frame)
    return failure


_DEFAULT_AGENT_IDS = ("", "default", "core.default")


def _same_agent(a: Optional[str], b: Optional[str]) -> bool:
    """Whether two agent ids name one agent; no id, ``default`` and ``core.default`` are the default agent."""
    first, second = (a or "").strip(), (b or "").strip()
    return first == second or (first in _DEFAULT_AGENT_IDS and second in _DEFAULT_AGENT_IDS)


@click.command("chat")
@click.option("--message", "message_text", required=True, help="User message to send to the agent")
@click.option("--stream", is_flag=True, default=False, help="Stream response tokens")
@json_option("Print JSON on stdout: the whole answer, or with --stream one object a line for every frame of the "
             "turn ({\"event\", \"data\"}); a failure prints {\"ok\": false, \"error\": {...}} and exits non-zero")
@click.option("--new", "new_conversation", is_flag=True, help="Start a new conversation (ignore saved session)")
@click.option(
    "--agent",
    "agent_id",
    default=None,
    help="Agent to chat with, such as roundtable.facilitator (motet agents list). Default: the saved "
         "conversation's agent, or the default agent in a new one. Another agent starts a new conversation.",
)
@click.option(
    "--provider",
    type=click.Choice(["mock", "openai", "anthropic"]),
    default=None,
    help="Model provider for this request (sent as overrides.model_provider).",
)
@click.option(
    "--model-name",
    default=None,
    help="Concrete model id for this request (overrides.model_name).",
)
@click.option(
    "--model-profile",
    default=None,
    help="Model profile name for routing (overrides.model_profile_name).",
)
@api_url_option()
def chat_command(
    message_text: str,
    stream: bool,
    as_json: bool,
    new_conversation: bool,
    agent_id: str | None,
    provider: str | None,
    model_name: str | None,
    model_profile: str | None,
    api_url: str,
) -> None:
    """Chat with an agent via API. Uses the saved conversation, and its agent, to keep context between runs."""

    url = f"{api_url.rstrip('/')}/api/v1/chat"
    saved_conversation, saved_agent = get_chat_conversation_id(), get_chat_agent_id()
    conversation_id = None if new_conversation else saved_conversation
    agent = (agent_id or "").strip() or None
    if conversation_id and agent and not _same_agent(agent, saved_agent):
        # A conversation is with one agent: another agent gets a conversation of its own.
        click.echo(f"motet: started a new conversation with {agent}", err=True)
        conversation_id = None
    started = not conversation_id
    if started:
        conversation_id = str(uuid.uuid4())
        set_chat_conversation(conversation_id, agent)
    else:
        agent = saved_agent
    payload = {
        "messages": [{"role": "user", "content": message_text}],
        "stream": stream,
        "conversation_id": conversation_id,
        "surface_id": "cli",
    }
    if agent:
        payload["agent_id"] = agent
    overrides: dict[str, str] = {}
    if provider:
        overrides["model_provider"] = provider
    if model_name:
        overrides["model_name"] = model_name
    if model_profile:
        overrides["model_profile_name"] = model_profile
    if overrides:
        payload["overrides"] = overrides

    headers = get_api_headers()
    timeout = 300 if stream else 60
    try:
        response = api_request(
            "POST", url, headers=headers, json=payload, stream=stream, timeout=timeout
        )
    except CliError as exc:
        if started and exc.status is not None and 400 <= exc.status < 500:
            # Refused before any turn ran (an unknown agent, say): keep the conversation the person had.
            set_chat_conversation(saved_conversation, saved_agent)
        raise
    if stream and as_json:
        failure = _print_stream_json(response.iter_lines())
        if failure is not None:
            # One line, like every line before it; the root group's document is indented.
            click.echo(json.dumps(error_document(failure), default=str))
            click.get_current_context().exit(failure.exit_code)
    elif stream:
        _print_stream(response.iter_lines())
    elif as_json:
        emit_json(response.json())
    else:
        click.echo(response.json().get("content", ""))
