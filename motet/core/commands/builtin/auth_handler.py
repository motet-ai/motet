"""
Motet - Auth Required Handler

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    What every reasoning strategy does when a tool call could not use the
    caller's own account or token (the tool's ``auth_required`` answer):
    detect it, stream the ``auth_required`` frame, word the turn's stored
    text, and build the early return.

    ``AUTH_CARD_FIELDS`` is the one list of what the thread's card reads,
    and ``auth_card_fields`` the one function that fills it: the service,
    the message, the entry's ``state`` (``needs_connection``,
    ``needs_consent``, ``needs_reconnect``, ``not_a_person``), the one
    ``action`` that fixes it, the lockbox ``entry`` and its ``kind``
    (``sign_in`` or ``token``), the ``consumer`` to allow, and the
    endpoints, and for a skills bundle's use what allowing it means
    (``bundle_type``, ``publisher``, ``hosts``, ``access``). The tool's answer (``tool._auth_required``), the sign-in
    tools' answers, the loop's ``auth_required`` frame, the turn's result
    and its ``end`` / ``agent_turn_auth_required`` frame, and a paused
    workflow's challenge are all built with it, so none can carry fewer
    fields than another.

    The stored text (``auth_instruction``) says where the person acts: the
    Lockbox for a tool's or a bundle's use, and the Workspace view's
    Credentials when the consumer is the agent's own code in a chat's
    workspace, and the thread's prompt or the Lockbox when it is one of
    the person's schedules or a skills bundle.

Dependencies:
    - structlog: Structured logging
    - MotetContext: For streaming events and accessing context
    - motet.core.security.lockbox: whether a service takes a token, for an
      answer that does not say its kind
    - motet.core.security.lockbox_uses: whether a consumer is the agent's own code

Usage:
    from motet.core.commands.builtin.auth_handler import (
        check_auth_required, handle_auth_required, AuthRequiredResult
    )
    
    # In any reasoning strategy after tool execution:
    tool_result = motet.do(tool_execution, data=tool_data)
    
    if check_auth_required(tool_result):
        return handle_auth_required(
            tool_result=tool_result,
            tool_name="mcp.google_workspace.gmail_send",
            tool_call_id="call_123",
            motet=motet,
            iteration=current_iteration,
            strategy_name="agentic_loop"
        )

Notes:
    - Used by all reasoning strategies (auto, agentic, no_tools)
    - The ``auth_required`` frame, the turn's ``end`` and its result carry
      the same fields (``AUTH_CARD_FIELDS``); ``required_scopes`` is a list.
      With ``needs_scopes`` (a skills bundle's, or a tools bundle's whose
      manifest names scopes for the entry) it is what the card's Reconnect
      asks for, and a card with none has no action: ``missing_scopes`` and
      ``scopes_not_offered`` say what the sign-in lacks and cannot be given
    - An answer that names no ``kind`` is a sign-in's when it has an
      ``authorization_endpoint``; otherwise the lockbox's template for the
      entry decides, so a service that takes a token is never offered a
      sign-in
    - A turn that stops here stores its text, not the card: a reloaded
      conversation shows ``to_user_message``, which names the action and
      points at the lockbox; for the card that raises the agent's code to
      read and write (``reason`` ``access_level``, ``access`` ``write``) it
      points at the prompt and the Workspace view
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Type-only import to avoid circular import at runtime.
    from motet.core.commands.decorator import MotetContext

import structlog
from dataclasses import dataclass
from typing import Dict, Any, Optional, List

logger = structlog.get_logger(__name__)


STATE_NEEDS_CONNECTION = "needs_connection"
STATE_NEEDS_CONSENT = "needs_consent"
STATE_NEEDS_RECONNECT = "needs_reconnect"
STATE_NEEDS_SCOPES = "needs_scopes"
STATE_NOT_A_PERSON = "not_a_person"
KIND_SIGN_IN = "sign_in"
KIND_TOKEN = "token"

#: The one action that fixes each state; a call that runs as no person has none.
AUTH_ACTIONS: Dict[str, str] = {
    STATE_NEEDS_CONNECTION: "connect", STATE_NEEDS_CONSENT: "allow", STATE_NEEDS_RECONNECT: "reconnect",
    STATE_NOT_A_PERSON: "",
}

#: What the thread's card reads from an ``auth_required`` answer. The tool's answer, the loop's frame, the
#: turn's result and ``end`` frame, and a paused workflow's challenge carry exactly these (``auth_card_fields``).
AUTH_CARD_FIELDS: tuple[str, ...] = (
    "service_id", "display_name", "message", "state", "action", "entry", "kind", "consumer", "reason",
    "authorization_endpoint", "entry_endpoint", "allow_endpoint", "required_scopes",
    "missing_scopes", "scopes_not_offered",
    "bundle_type", "publisher", "hosts", "access",
)


def _entry_takes_a_token(entry: str) -> bool:
    """Whether the lockbox's template for ``entry`` takes a pasted token (it may also take a sign-in)."""
    try:
        from motet.core.commands.context import get_motet_context_optional
        from motet.core.security.lockbox import entry_kinds

        kinds = entry_kinds(entry, getattr(get_motet_context_optional(), "tenant_id", None))
    except Exception as exc:
        logger.warning("auth_card_entry_kind_unknown", entry=entry, error=str(exc), error_type=type(exc).__name__)
        return False
    return KIND_TOKEN in kinds


def _card_action(source: Dict[str, Any], state: str) -> str:
    """The one action the card offers: the state's, and none for a call that runs as no person, for scopes no
    reconnect can ask for, or for a use the organization does not allow (``lockbox_services.NARROWING_REASONS``)."""
    from motet.core.security.lockbox_services import NARROWING_REASONS

    if state == STATE_NOT_A_PERSON or str(source.get("reason") or "") in NARROWING_REASONS:
        return ""
    if state == STATE_NEEDS_SCOPES:
        return "reconnect" if source.get("required_scopes") else ""
    return str(source.get("action") or AUTH_ACTIONS.get(state, "connect"))


def auth_card_fields(source: Dict[str, Any]) -> Dict[str, Any]:
    """Every ``AUTH_CARD_FIELDS`` key from an ``auth_required`` answer, a loop result or a frame.

    A field the source names is kept; one it does not is filled in: the
    state is ``needs_connection``, the entry and the consumer are the
    service's own, and the action follows the state. ``kind`` is the
    source's; without one it is a sign-in when the source has an
    ``authorization_endpoint``, a token when the lockbox's template for the
    entry takes a token (a pasted token works wherever the service takes
    one; the card offers the service's sign-in beside it when the platform
    has one), and a sign-in otherwise. A token entry has no
    ``authorization_endpoint`` (None): there is no sign-in to start.
    """
    service_id = str(source.get("service_id") or "unknown")
    display_name = str(source.get("display_name") or service_id)
    state = str(source.get("state") or STATE_NEEDS_CONNECTION)
    entry = str(source.get("entry") or service_id)
    kind = str(source.get("kind") or "")
    if kind not in (KIND_SIGN_IN, KIND_TOKEN):
        if source.get("authorization_endpoint"):
            kind = KIND_SIGN_IN
        else:
            kind = KIND_TOKEN if _entry_takes_a_token(entry) else KIND_SIGN_IN
    consumer = str(source.get("consumer") or f"mcp:{service_id}")
    sign_in = kind == KIND_SIGN_IN
    return {
        "service_id": service_id,
        "display_name": display_name,
        "message": str(source.get("message") or f"{display_name} requires authorization"),
        "state": state,
        "action": _card_action(source, state),
        "entry": entry,
        "kind": kind,
        "consumer": consumer,
        "reason": str(source.get("reason") or ""),
        "authorization_endpoint": (source.get("authorization_endpoint") or f"/api/v1/oauth/{service_id}/initiate")
        if sign_in else None,
        "entry_endpoint": str(source.get("entry_endpoint") or f"/api/v1/lockbox/entries/{entry}"),
        "allow_endpoint": str(source.get("allow_endpoint") or f"/api/v1/lockbox/entries/{entry}/uses/{consumer}"),
        "required_scopes": list(source.get("required_scopes") or []),
        "missing_scopes": [str(scope) for scope in source.get("missing_scopes") or []],
        "scopes_not_offered": [str(scope) for scope in source.get("scopes_not_offered") or []],
        # A skills bundle's use: what allowing it means (who published it, where it acts as the person, the level
        # its installed version declares). Empty for any other use.
        "bundle_type": str(source.get("bundle_type") or ""),
        "publisher": str(source.get("publisher") or ""),
        "hosts": [str(host) for host in source.get("hosts") or []],
        "access": str(source.get("access") or ""),
    }


def auth_instruction(fields: Dict[str, Any]) -> str:
    """What the person does next, for the turn's stored text: the action for the state, and where to do it."""
    from motet.core.security.lockbox_uses import (
        REASON_ACCESS_LEVEL, code_place, consumer_bundle, consumer_schedule, is_workspace_code,
    )

    from motet.core.security.lockbox_services import REASON_NOT_PROJECTED, narrowing_words

    name, state = fields["display_name"], fields["state"]
    if state == STATE_NOT_A_PERSON:
        return f"{name} cannot be used here: it acts as a signed-in person."
    narrowed = narrowing_words(str(fields.get("reason") or ""), name)
    if narrowed:
        if fields.get("reason") == REASON_NOT_PROJECTED:
            return f"{narrowed}, then ask the agent again."
        return f"{narrowed}. An admin of your organization decides that."
    consumer = str(fields.get("consumer") or "")
    skill = consumer_bundle(consumer) if fields.get("bundle_type") == "skills" else ""
    if state == STATE_NEEDS_SCOPES:
        if not skill:
            # A tools bundle's code asked, by the bundle's name.
            tools = consumer_bundle(consumer) or "this tool"
            if fields.get("required_scopes"):
                return (f"Reconnect {name} on the prompt in this chat to grant what {tools} needs. If the prompt is "
                        "gone, ask the agent to try again.")
            return f"The {name} sign-in does not offer what {tools} needs, so there is nothing to reconnect."
        if fields.get("required_scopes"):
            return (f"Reconnect {name} on the prompt in this chat to grant what {skill}'s skills need. If the "
                    "prompt is gone, ask the agent to try the skill again.")
        return f"The {name} sign-in does not offer what {skill}'s skills need, so there is nothing to reconnect."
    if skill and state == STATE_NEEDS_CONSENT:
        # A skill asked: its bundle is allowed on the thread's prompt, or in the Lockbox.
        return (f"To let {skill}'s skills act as you at {name}, allow them on the prompt in this chat, or in your "
                "Lockbox under Used by.")
    if consumer_schedule(consumer) and state == STATE_NEEDS_CONSENT:
        # One of the person's schedules asked: it is allowed on the thread's prompt, or in the Lockbox.
        return (f"To let this schedule's runs use {name} as you, allow it on the prompt in this chat, or in your "
                "Lockbox under Used by.")
    if is_workspace_code(consumer) and fields.get("reason") == REASON_ACCESS_LEVEL and fields.get("access") == "write":
        # The agent's code holds the entry read only and asked to change something: only the person raises it.
        place = code_place(consumer)
        return (f"To let the agent's code in {place} change things on {name} as you, allow read and write on the "
                "prompt in this chat, or under Credentials in the Workspace view.")
    # The agent asked for its own code: the Workspace view is where that code is given an entry.
    give = (f"give {code_place(consumer)}'s code access in the Workspace view, under Credentials"
            if is_workspace_code(consumer) else "")
    if state == STATE_NEEDS_CONSENT:
        return (f"To continue, {give}." if give
                else f"Allow {name} in this project to continue (your Lockbox, under Used by).")
    token = fields["kind"] == KIND_TOKEN
    if state == STATE_NEEDS_RECONNECT:
        verb, how = "Reconnect", "saving a new token" if token else "signing in again"
    else:
        verb, how = "Connect", "adding a token of your own" if token else "signing in"
    if skill:
        give = f"allow {skill}'s skills to use it, under Used by"
    return f"{verb} {name} in your Lockbox by {how}{f', then {give}' if give else ' to continue'}."


@dataclass
class AuthRequiredResult:
    """
    What a strategy needs when a tool call could not use the caller's entry.

    ``fields`` holds the card's fields (``AUTH_CARD_FIELDS``); the strategy
    stops the turn, stores ``to_user_message`` and returns
    ``to_reasoning_response``.
    """
    fields: Dict[str, Any]
    tool_name: str
    tool_call_id: str

    @property
    def service_id(self) -> str:
        return str(self.fields["service_id"])

    @property
    def display_name(self) -> str:
        return str(self.fields["display_name"])

    @property
    def message(self) -> str:
        return str(self.fields["message"])

    @property
    def authorization_endpoint(self) -> Optional[str]:
        found: Optional[str] = self.fields["authorization_endpoint"]
        return found

    @property
    def required_scopes(self) -> List[str]:
        return list(self.fields["required_scopes"])

    def to_dict(self) -> Dict[str, Any]:
        """The card's fields and the call they answer, for JSON."""
        return {**self.fields, "tool_name": self.tool_name, "tool_call_id": self.tool_call_id}

    def to_user_message(self) -> str:
        """The turn's text: why it stopped and what the person does next. A reloaded conversation shows this."""
        return f"⚠️ {self.message}\n\n{auth_instruction(self.fields)}"
    
    def to_reasoning_response(self, iterations_used: int = 0) -> Dict[str, Any]:
        """
        Format as reasoning strategy response for early return.
        
        Args:
            iterations_used: Number of iterations completed before auth required
            
        Returns:
            Standardized response dict for reasoning strategies
        """
        return {
            "final_response": self.to_user_message(),
            "tool_results": [{
                "tool_call_id": self.tool_call_id,
                "tool_name": self.tool_name,
                "result": self.to_dict(),
                "status": "auth_required"
            }],
            "iterations_used": iterations_used,
            "stop_reason": "auth_required",
            "auth_required": True,
            **self.fields,
        }


def check_auth_required(tool_result: Any) -> bool:
    """
    Check if tool result indicates OAuth authorization is required.
    
    Handles multiple result formats:
    - Top-level auth_required flag (after motet.do() unwrapping)
    - Nested result.auth_required (direct tool_execution calls)
    - Nested data.auth_required (a wrapped command envelope)
    
    Args:
        tool_result: Result from tool_execution (may be wrapped or unwrapped)
        
    Returns:
        True if authorization is required, False otherwise
    """
    if not isinstance(tool_result, dict):
        return False
    
    # Check top-level (after motet.do()/motet.join() unwrapping)
    if tool_result.get("auth_required") is True:
        return True
    
    # Check nested 'result' field (direct tool_execution result)
    nested_result = tool_result.get("result", {})
    if isinstance(nested_result, dict) and nested_result.get("auth_required") is True:
        return True
    
    # Check nested 'data' field (wrapped command envelope)
    nested_data = tool_result.get("data", {})
    if isinstance(nested_data, dict) and nested_data.get("auth_required") is True:
        return True
    
    return False


def extract_auth_info(tool_result: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extract auth_required info from tool result.
    
    Handles nested structures and provides defaults for missing fields.
    
    Supported structures:
    - Direct: {"service_id": "...", "display_name": "...", "auth_required": True}
    - Nested auth_info: {"auth_required": True, "auth_info": {"service_id": "...", ...}}
    - Nested result: {"result": {"auth_required": True, "service_id": "...", ...}}
    - Nested data: {"data": {"auth_required": True, "service_id": "...", ...}}
    
    Args:
        tool_result: Tool result containing auth_required info
        
    Returns:
        The card's fields (``auth_card_fields``): every ``AUTH_CARD_FIELDS`` key
    """
    # Try to find the auth info in various locations
    auth_info = tool_result
    
    # Priority 1: Check for nested "auth_info" field (from tool discovery / execution helpers)
    if isinstance(tool_result.get("auth_info"), dict):
        auth_info = tool_result["auth_info"]
    # Priority 2: Check nested "data.result" field (from tool_execution command response)
    elif isinstance(tool_result.get("data"), dict):
        data = tool_result["data"]
        if isinstance(data.get("result"), dict) and data["result"].get("auth_required"):
            auth_info = data["result"]
        # Priority 2b: Check nested "data" field directly
        elif data.get("auth_required"):
            auth_info = data
    # Priority 3: Check nested "result" field (top-level)
    elif isinstance(tool_result.get("result"), dict) and tool_result["result"].get("auth_required"):
        auth_info = tool_result["result"]
    # Priority 4: Use top-level (direct auth_required response)
    # auth_info already set to tool_result
    
    return auth_card_fields(auth_info)


def handle_auth_required(
    tool_result: Dict[str, Any],
    tool_name: str,
    tool_call_id: str,
    motet: "MotetContext",  # Forward reference to avoid circular import
    iteration: int = 0,
    strategy_name: str = "unknown",
    emit_events: bool = True
) -> AuthRequiredResult:
    """
    Handle auth_required result from tool execution (ADR-0057).
    
    Performs all necessary actions when OAuth authorization is needed:
    1. Extracts auth info from tool result
    2. Logs the auth requirement
    3. Streams auth_required event to UI (if emit_events=True)
    4. Emits reasoning_step event (if emit_events=True)
    5. Returns AuthRequiredResult for strategy to use
    
    Args:
        tool_result: Tool execution result containing auth_required info
        tool_name: Name of the tool that requires auth
        tool_call_id: ID of the tool call (for conversation history)
        motet: MotetContext for streaming events and context
        iteration: Current iteration number (for reasoning_step event)
        strategy_name: Name of the reasoning strategy (for logging/events)
        emit_events: Whether to emit events (set False for testing)
        
    Returns:
        AuthRequiredResult with all auth info and helper methods
        
    Example:
        ```python
        if check_auth_required(tool_result):
            auth_result = handle_auth_required(
                tool_result=tool_result,
                tool_name="mcp.google_workspace.gmail_send",
                tool_call_id="call_123",
                motet=motet,
                iteration=3,
                strategy_name="agentic_loop"
            )
            
            # Add to conversation history
            conversation_history.append(Message(
                role="tool",
                tool_call_id=tool_call_id,
                content=auth_result.to_user_message()
            ))
            
            # Return early from reasoning strategy
            return auth_result.to_reasoning_response(iterations_used=3)
        ```
    """
    fields = extract_auth_info(tool_result)

    logger.info(f"{strategy_name}_auth_required",
               tool_name=tool_name,
               service_id=fields["service_id"],
               display_name=fields["display_name"],
               state=fields["state"],
               kind=fields["kind"],
               iteration=iteration)

    if emit_events:
        # The frame the thread's card is drawn from: every card field, as on the turn's end.
        # The fields ride the encrypted JSON envelope, so required_scopes stays a list.
        motet.stream_event("auth_required", **fields)

        # The step on the event bus (metadata only; the client has the auth_required frame above).
        from motet.core.reasoning.reasoning_events import emit_reasoning_event

        emit_reasoning_event(motet, strategy=strategy_name, step=iteration,
                             thought=f"{tool_name} requires authorization", action=tool_name)

        # Stream chain stopped event
        motet.stream_event(f"{strategy_name}_stopped", reason="auth_required")

    return AuthRequiredResult(fields=fields, tool_name=tool_name, tool_call_id=tool_call_id)


def process_tool_results_for_auth(
    tool_results: List[Dict[str, Any]],
    tool_calls: List[Dict[str, Any]],
    motet: "MotetContext",
    iteration: int = 0,
    strategy_name: str = "unknown"
) -> Optional[AuthRequiredResult]:
    """
    Process multiple tool results and check for auth_required.
    
    Convenience function for reasoning strategies that execute tools in parallel.
    Returns the first auth_required result found, or None if all tools succeeded.
    
    Args:
        tool_results: List of tool execution results (from motet.join())
        tool_calls: List of tool call info (tool_name, tool_call_id, parameters)
        motet: MotetContext for streaming events
        iteration: Current iteration number
        strategy_name: Name of the reasoning strategy
        
    Returns:
        AuthRequiredResult if any tool requires auth, None otherwise
        
    Example:
        ```python
        # After parallel tool execution
        results = motet.join(execution_commands, fail_fast=False)
        
        auth_result = process_tool_results_for_auth(
            tool_results=results,
            tool_calls=unique_tool_calls,
            motet=motet,
            iteration=current_iteration,
            strategy_name="agentic_loop"
        )
        
        if auth_result:
            return auth_result.to_reasoning_response(iterations_used)
        ```
    """
    for idx, tool_result in enumerate(tool_results):
        if check_auth_required(tool_result):
            tool_call = tool_calls[idx] if idx < len(tool_calls) else {}
            return handle_auth_required(
                tool_result=tool_result,
                tool_name=tool_call.get("tool_name", "unknown"),
                tool_call_id=tool_call.get("tool_call_id", f"call_{idx}"),
                motet=motet,
                iteration=iteration,
                strategy_name=strategy_name
            )
    
    return None


__all__ = [
    "AUTH_ACTIONS",
    "AUTH_CARD_FIELDS",
    "AuthRequiredResult",
    "auth_card_fields",
    "auth_instruction",
    "check_auth_required",
    "extract_auth_info",
    "handle_auth_required",
    "process_tool_results_for_auth"
]

