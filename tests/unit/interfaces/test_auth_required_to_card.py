"""
Motet - Auth Required, From The Tool's Answer To The Card's Frame

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    One path, end to end: a tool's ``auth_required`` answer
    (``tool._auth_required``) goes through the
    loop's handler (``handle_auth_required``), the turn's outcome gate
    (``apply_turn_outcome_gate``), the task stream and the chat route's
    frame builder, and the frames a client receives carry every field the
    thread's card reads: the entry's state, its kind, the action, the
    consumer and the endpoints. A token service's frame says ``token`` and
    names no sign-in; ``needs_consent`` and ``needs_reconnect`` arrive as
    themselves. A nested turn's ``agent_turn_auth_required`` and a paused
    workflow's challenge carry the same fields.

    The frames are also the web client's test data: they are held equal to
    ``authRequiredFrames.json`` in the client web package, which the
    card's own tests read (``lockboxRules.test.ts``,
    ``LockboxCard.test.tsx``). A change to what the runtime sends fails
    here until the file is written again, and the card's tests then run
    against the new frames.

Dependencies:
    - motet.core.commands.builtin.tool: the answer
    - motet.core.commands.builtin.auth_handler: the handler and the one list of fields
    - motet.core.orchestration.turn.outcome: the turn's gate
    - motet.interfaces.api.v1.chat: the client frame
    - tests.unit.interfaces.test_chat_client_frames: the stream stand-ins

Usage:
    pytest tests/unit/interfaces/test_auth_required_to_card.py -q
    MOTET_WRITE_AUTH_FRAMES=1 pytest tests/unit/interfaces/test_auth_required_to_card.py -q   # write the file again

Notes:
    - No network, no vault: the answers are built from a server's ``auth``.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest

from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.builtin.auth_handler import (
    AUTH_CARD_FIELDS,
    auth_instruction,
    auth_card_fields,
    check_auth_required,
    extract_auth_info,
    handle_auth_required,
)
from motet.core.orchestration.orchestrator import DistributedOrchestrator
from motet.core.orchestration.turn.outcome import apply_turn_outcome_gate, classify_loop_outcome
from motet.core.security import lockbox_templates as templates
from motet.interfaces.api.v1.chat import _client_frame
from tests.unit.interfaces.test_chat_client_frames import _FakeRedis, _Recorder, _record

ROOT = Path(__file__).resolve().parents[3]
FRAMES_FILE = (ROOT / "motet" / "interfaces" / "frontend" / "packages" / "motet-client" / "src" / "api"
               / "fixtures" / "authRequiredFrames.json")

GITHUB = {"type": "api_key", "entry": "github", "from": "person", "env_var": "GITHUB_PERSONAL_ACCESS_TOKEN",
          "display_name": "GitHub"}
GOOGLE = {"type": "oauth2", "display_name": "Google Workspace", "scopes": ["calendar.readonly"]}

# case -> (server, its auth, the entry, the state the lockbox answered, the reason)
ANSWERS: Dict[str, Tuple[str, Dict[str, Any], str, str, str]] = {
    "token_needs_connection": ("github", GITHUB, "github", "needs_connection", ""),
    "token_needs_consent": ("github", GITHUB, "github", "needs_consent", ""),
    "token_needs_reconnect": ("github", GITHUB, "github", "needs_reconnect", "check_failed"),
    "sign_in_needs_connection": ("google_workspace", GOOGLE, "google_workspace", "needs_connection", ""),
    "sign_in_needs_consent": ("google_workspace", GOOGLE, "google_workspace", "needs_consent", ""),
    "sign_in_needs_reconnect": ("google_workspace", GOOGLE, "google_workspace", "needs_reconnect", "refresh_refused"),
    "no_person": ("github", GITHUB, "github", "not_a_person", ""),
}


@pytest.fixture(autouse=True)
def _shipped_templates() -> Any:
    templates.reload_templates(ROOT / "config" / "lockbox_templates.yaml")
    yield
    templates.reload_templates()


# The agent asked for an account for its own code (core.lockbox_ask with for_code): case -> (state, the use).
CODE_ANSWERS: Dict[str, Tuple[str, str]] = {
    "code_needs_connection": ("needs_connection", "conversation:c1"),
    "code_needs_consent": ("needs_consent", "conversation:c1"),
    "code_workspace_needs_consent": ("needs_consent", "workspace:w9"),
}


# The agent's code holds GitHub read only and asked for read and write (for_code with access "write"): case ->
# (the use the card raises, whether the chat holds it through the use for all chats).
RAISE_ANSWERS: Dict[str, Tuple[str, bool]] = {
    "code_raise_write": ("conversation:c1", False),
    "code_raise_write_all_chats": ("conversation:c1", True),
    "code_workspace_raise_write": ("workspace:w9", False),
}


# The agent asked for one of the person's schedules (core.lockbox_ask with for_schedule): case -> (state, reason).
SCHEDULE_ANSWERS: Dict[str, Tuple[str, str]] = {
    "schedule_needs_connection": ("needs_connection", ""),
    "schedule_needs_consent": ("needs_consent", ""),
    # Allowed for something else than the schedule runs now: the card's answer approves what it runs now.
    "schedule_changed": ("needs_consent", "schedule_changed"),
    "schedule_changed_needs_reconnect": ("needs_reconnect", "schedule_changed"),
}


# An activated skill asked for the person's account (core.lockbox_ask with for_skill): case -> (state, reason).
SKILL_ANSWERS: Dict[str, Tuple[str, str]] = {
    "skill_needs_connection": ("needs_connection", ""),
    "skill_needs_consent": ("needs_consent", ""),
    "skill_asks_more": ("needs_consent", "bundle_asks_more"),
}

DRIVE = "https://www.googleapis.com/auth/drive"
CHAT = "https://www.googleapis.com/auth/chat.spaces"
# A skill's bundle needs scopes the person's Google sign-in does not hold: case -> the scopes it lacks.
SCOPE_ANSWERS: Dict[str, Tuple[str, ...]] = {
    "skill_needs_scopes": (DRIVE,),
    "skill_scopes_not_offered": (CHAT,),
    "skill_scopes_part_offered": (DRIVE, CHAT),
}


# A tools bundle's code asked for an entry whose manifest names scopes (``permissions.entries`` mapping) and the
# person's Google sign-in does not hold them: case -> the scopes it lacks. Built as the bundle seat builds it.
TOOLS_SCOPE_ANSWERS: Dict[str, Tuple[str, ...]] = {
    "tools_needs_scopes": (DRIVE,),
    "tools_scopes_not_offered": (CHAT,),
}


# The organization does not allow the use (``lockbox_services.Narrowing``): case -> (reason, the use asking).
NARROWED_ANSWERS: Dict[str, Tuple[str, str]] = {
    "narrowed_code": ("organization_not_for_code", "conversation:c1"),
    "narrowed_skills": ("organization_not_for_skills", "bundle:gh-skills"),
    "narrowed_not_offered": ("organization_not_offered", "schedule:sched-1"),
    "narrowed_unknown": ("organization_services_unknown", "conversation:c1"),
}


def _answer(case: str) -> Dict[str, Any]:
    if case in NARROWED_ANSWERS:
        from motet.core.tools.builtin.lockbox_ask import narrowed_card

        reason, consumer = NARROWED_ANSWERS[case]
        return {"auth_required": True, **narrowed_card("github", "GitHub", "token", reason, consumer)}
    if case in TOOLS_SCOPE_ANSWERS:
        from motet.core.tools.builtin.lockbox_ask import scopes_card

        return {"auth_required": True, **scopes_card("google_workspace", "Google Workspace", "sign_in",
                                                     "scopes_missing", "mail-tools", TOOLS_SCOPE_ANSWERS[case],
                                                     skills=False)}
    if case in SCOPE_ANSWERS:
        from motet.core.security.lockbox_bundles import AskingBundle
        from motet.core.tools.builtin.lockbox_ask import skill_card

        bundle = AskingBundle("gh-skills", version="1.2.0", publisher="acme", kind="skills",
                               hosts=("*.googleapis.com",), access="read", scopes_needed=SCOPE_ANSWERS[case])
        return {"auth_required": True, **skill_card("google_workspace", "Google Workspace", "needs_scopes", "sign_in",
                                                    "scopes_missing", bundle, SCOPE_ANSWERS[case])}
    if case in SKILL_ANSWERS:
        from motet.core.security.lockbox_bundles import AskingBundle
        from motet.core.tools.builtin.lockbox_ask import skill_card

        state, reason = SKILL_ANSWERS[case]
        bundle = AskingBundle("gh-skills", version="1.2.0", publisher="acme", kind="skills",
                               hosts=("api.github.com", "uploads.github.com", "github.com"), access="write")
        return {"auth_required": True, **skill_card("github", "GitHub", state, "token", reason, bundle)}
    if case in SCHEDULE_ANSWERS:
        from motet.core.tools.builtin.lockbox_ask import schedule_card

        state, reason = SCHEDULE_ANSWERS[case]
        return {"auth_required": True, **schedule_card("github", "GitHub", state, "token", reason,
                                                       "schedule:sched-1", '"PR digest"')}
    if case in RAISE_ANSWERS:
        from motet.core.tools.builtin.lockbox_ask import raise_card

        consumer, all_chats = RAISE_ANSWERS[case]
        return {"auth_required": True, **raise_card("github", "GitHub", consumer, through_all_chats=all_chats)}
    if case in CODE_ANSWERS:
        from motet.core.tools.builtin.lockbox_ask import code_card

        state, consumer = CODE_ANSWERS[case]
        return {"auth_required": True, **code_card("github", "GitHub", state, "token", "", consumer)}
    server, auth, entry, state, reason = ANSWERS[case]
    return tool_mod._auth_required(server, auth, entry, state, reason=reason)


def _through_the_turn(answer: Dict[str, Any], *, parent_command_id: Optional[str] = None) -> Tuple[
        _Recorder, Dict[str, Any]]:
    """The handler, then the turn's gate, as the loop and ``agent_turn`` call them; (what was streamed, the result)."""
    motet = _Recorder()
    assert check_auth_required(answer)
    handled = handle_auth_required(answer, tool_name=f"mcp.{answer['service_id']}.list_commits",
                                   tool_call_id="call_1", motet=motet, iteration=1, strategy_name="agentic_loop")
    payload = handled.to_reasoning_response(iterations_used=1)
    result = apply_turn_outcome_gate(motet, classify_loop_outcome(payload), payload, "core.default",
                                     parent_command_id, {}, {})
    assert result is not None
    return motet, result


async def _client_frames(records: List[Tuple[str, Dict[str, Any]]]) -> List[Tuple[str, Dict[str, Any]]]:
    """The frames a chat client receives for what a turn streamed."""
    entries = [_record(name, fields) for name, fields in records]
    turn_task = asyncio.ensure_future(asyncio.sleep(0))
    with patch("motet.core.distributed.redis_manager.get_redis_client", return_value=_FakeRedis(entries)), patch(
        "motet.core.security.envelope_decode_helpers.decode_command_stream_envelope",
        side_effect=lambda envelope_json, **_k: json.loads(envelope_json),
    ):
        events = [ev async for ev in DistributedOrchestrator()._consume_command_stream("task-1", "conv-1", turn_task, "t")]
    return [f for f in (_client_frame(ev, "task-1") for ev in events) if f is not None]


def _card(frame: Dict[str, Any]) -> Dict[str, Any]:
    return {name: frame.get(name) for name in AUTH_CARD_FIELDS}


async def _frames_of(case: str) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """(the ``auth_required`` frame, the ``end`` frame, the turn's result) for one case."""
    motet, result = _through_the_turn(_answer(case))
    frames = await _client_frames(motet.records)
    auth = next(body for name, body in frames if name == "auth_required")
    end = next(body for name, body in frames if name == "end")
    return auth, end, result


# ------------------------------------------------------------------ the frames


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(ANSWERS))
async def test_every_field_the_card_reads_reaches_the_frame_the_end_and_the_result(case: str) -> None:
    server, _auth, entry, state, reason = ANSWERS[case]
    answer = _answer(case)
    auth, end, result = await _frames_of(case)
    # Nothing the tool said is lost on the way, and the three places say the same.
    said = {name: answer.get(name) for name in AUTH_CARD_FIELDS if name != "reason"}
    for where in (auth, end, result):
        assert {name: where.get(name) for name in said} == said
    assert _card(end) == _card(auth) and _card(result) == {**_card(auth), "reason": reason}
    assert (auth["state"], auth["entry"], auth["consumer"]) == (state, entry, f"mcp:{server}")
    assert (auth.get("reason") or "") == reason
    assert end["stop_reason"] == "auth_required" and end["auth_required"] is True
    assert result["outcome"] == "auth_required" and result["auth_required"] is True


@pytest.mark.asyncio
async def test_a_token_services_frame_says_token_and_names_no_sign_in() -> None:
    auth, end, _ = await _frames_of("token_needs_connection")
    assert (auth["kind"], auth["action"], auth["state"]) == ("token", "connect", "needs_connection")
    # No sign-in to start: the frame carries no authorization endpoint for the card to press.
    assert auth.get("authorization_endpoint") is None and end.get("authorization_endpoint") is None
    assert auth["entry_endpoint"] == "/api/v1/lockbox/entries/github"
    assert auth["allow_endpoint"] == "/api/v1/lockbox/entries/github/uses/mcp:github"
    assert "token of your own" in auth["message"]


@pytest.mark.asyncio
async def test_consent_and_reconnect_arrive_as_themselves() -> None:
    consent, _, _ = await _frames_of("token_needs_consent")
    assert (consent["state"], consent["action"], consent["kind"]) == ("needs_consent", "allow", "token")
    again, _, _ = await _frames_of("token_needs_reconnect")
    assert (again["state"], again["action"], again["reason"]) == ("needs_reconnect", "reconnect", "check_failed")
    signed, _, _ = await _frames_of("sign_in_needs_reconnect")
    assert (signed["state"], signed["action"], signed["kind"]) == ("needs_reconnect", "reconnect", "sign_in")
    assert signed["authorization_endpoint"] == "/api/v1/oauth/google_workspace/initiate"
    nobody, _, _ = await _frames_of("no_person")
    assert (nobody["state"], nobody["action"]) == ("not_a_person", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CODE_ANSWERS))
async def test_the_agents_request_for_its_own_code_reaches_the_frame_with_its_use(case: str) -> None:
    state, consumer = CODE_ANSWERS[case]
    auth, end, result = await _frames_of(case)
    assert (auth["state"], auth["entry"], auth["kind"], auth["consumer"]) == (state, "github", "token", consumer)
    assert auth["allow_endpoint"] == f"/api/v1/lockbox/entries/github/uses/{consumer}"
    place = "this workspace" if consumer.startswith("workspace:") else "this chat"
    assert f"agent's code in {place}" in auth["message"] and "read only" in auth["message"]
    assert _card(end) == _card(auth) and result["outcome"] == "auth_required"
    # A reloaded chat is sent to the Workspace view, where that code is given an entry.
    assert f"give {place}'s code access in the Workspace view" in str(result["final_response"])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(RAISE_ANSWERS))
async def test_the_agents_request_to_raise_its_code_reaches_the_frame_with_write_and_its_use(case: str) -> None:
    consumer, all_chats = RAISE_ANSWERS[case]
    auth, end, result = await _frames_of(case)
    assert (auth["state"], auth["action"], auth["reason"], auth["access"], auth["consumer"]) == (
        "needs_consent", "allow", "access_level", "write", consumer)
    assert auth["allow_endpoint"] == f"/api/v1/lockbox/entries/github/uses/{consumer}"
    # The card says plainly what read and write lets the agent do as the person, injected or not.
    assert "push, merge, comment or delete as you" in auth["message"]
    # What an injected agent could do with it is the card's own "What this allows" (``RAISE_WARNING``).
    assert ("Your other chats stay read only." in auth["message"]) is all_chats
    assert _card(end) == _card(auth) and result["outcome"] == "auth_required"
    place = "this workspace" if consumer.startswith("workspace:") else "this chat"
    assert str(result["final_response"]).endswith(
        f"To let the agent's code in {place} change things on GitHub as you, allow read and write on the prompt in "
        "this chat, or under Credentials in the Workspace view.")


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "action", "adds", "absent"), [
    ("skill_needs_scopes", "reconnect", [DRIVE], []),
    ("skill_scopes_not_offered", "", [], [CHAT]),
    ("skill_scopes_part_offered", "reconnect", [DRIVE], [CHAT]),
])
async def test_missing_scopes_reach_the_frame_with_the_one_reconnect_that_can_grant_them(
        case: str, action: str, adds: list, absent: list) -> None:
    auth, end, result = await _frames_of(case)
    for frame in (auth, end, result):
        assert (frame["state"], frame["action"], frame["kind"]) == ("needs_scopes", action, "sign_in")
        assert (frame["required_scopes"], frame["scopes_not_offered"]) == (adds, absent)
        assert frame["missing_scopes"] == list(SCOPE_ANSWERS[case])
    if adds:
        assert auth["authorization_endpoint"] == ("/api/v1/oauth/google_workspace/initiate?add_scopes="
                                                  "https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive")
    # A reloaded conversation shows the turn's text, which says what the person can do.
    text = str(_through_the_turn(_answer(case))[1]["final_response"])
    assert text.endswith("ask the agent to try the skill again." if adds else
                         "The Google Workspace sign-in does not offer what gh-skills's skills need, so there is "
                         "nothing to reconnect.")


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "action", "adds", "absent"), [
    ("tools_needs_scopes", "reconnect", [DRIVE], []),
    ("tools_scopes_not_offered", "", [], [CHAT]),
])
async def test_a_tools_bundles_missing_scopes_reach_the_frame_with_the_same_reconnect(
        case: str, action: str, adds: list, absent: list) -> None:
    auth, end, result = await _frames_of(case)
    for frame in (auth, end, result):
        assert (frame["state"], frame["action"], frame["kind"]) == ("needs_scopes", action, "sign_in")
        assert (frame["required_scopes"], frame["scopes_not_offered"]) == (adds, absent)
        assert (frame["consumer"], frame["bundle_type"]) == ("bundle:mail-tools", "")
    if adds:
        assert auth["authorization_endpoint"] == ("/api/v1/oauth/google_workspace/initiate?add_scopes="
                                                  "https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive")
        assert auth["message"].startswith("mail-tools needs https://www.googleapis.com/auth/drive from Google")
        assert "what the sign-in already allows is kept" in auth["message"]
    else:
        assert "skills" not in auth["message"]
    text = str(_through_the_turn(_answer(case))[1]["final_response"])
    assert text.endswith("Reconnect Google Workspace on the prompt in this chat to grant what mail-tools needs. If "
                         "the prompt is gone, ask the agent to try again." if adds else
                         "The Google Workspace sign-in does not offer what mail-tools needs, so there is nothing to "
                         "reconnect.")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(SKILL_ANSWERS))
async def test_a_skills_request_reaches_the_frame_with_what_allowing_its_bundle_means(case: str) -> None:
    state, reason = SKILL_ANSWERS[case]
    auth, end, result = await _frames_of(case)
    for frame in (auth, end, result):
        assert (frame["state"], frame["consumer"], frame["bundle_type"]) == (state, "bundle:gh-skills", "skills")
        assert (frame["publisher"], frame["access"]) == ("acme", "write")
        assert frame["hosts"] == ["api.github.com", "uploads.github.com", "github.com"]
        assert frame["allow_endpoint"] == "/api/v1/lockbox/entries/github/uses/bundle:gh-skills"
        assert (frame.get("reason") or "") == reason
    # A reloaded conversation shows the turn's text, which says where the person allows the skill.
    text = str(_through_the_turn(_answer(case))[1]["final_response"])
    if state == "needs_consent":
        assert text.endswith("To let gh-skills's skills act as you at GitHub, allow them on the prompt in this "
                             "chat, or in your Lockbox under Used by.")
    else:
        assert text.endswith("Connect GitHub in your Lockbox by adding a token of your own, then allow gh-skills's "
                             "skills to use it, under Used by.")


def test_any_other_answer_carries_no_skills_facts() -> None:
    fields = auth_card_fields(_answer("token_needs_consent"))
    assert (fields["bundle_type"], fields["publisher"], fields["hosts"], fields["access"]) == ("", "", [], "")


def test_a_nested_turn_and_its_parent_carry_the_same_fields() -> None:
    answer = _answer("token_needs_consent")
    motet, result = _through_the_turn(answer, parent_command_id="cmd-parent")
    nested = next(fields for name, fields in motet.records if name == "agent_turn_auth_required")
    assert not [name for name, _ in motet.records if name == "end"]  # a nested turn does not end the stream
    expected = {name: answer[name] for name in AUTH_CARD_FIELDS if answer.get(name) is not None}
    assert {name: nested[name] for name in expected} == expected
    # The parent's loop reads the child turn's result as a tool result, and its card says the same.
    assert check_auth_required(result)
    assert extract_auth_info(result) == auth_card_fields(answer)


def test_the_turns_stored_text_names_the_action_for_a_reloaded_conversation() -> None:
    def text(case: str) -> str:
        return str(_through_the_turn(_answer(case))[1]["final_response"])

    assert text("token_needs_connection").endswith("Connect GitHub in your Lockbox by adding a token of your own to continue.")
    assert text("token_needs_consent").endswith("Allow GitHub in this project to continue (your Lockbox, under Used by).")
    assert text("token_needs_reconnect").endswith("Reconnect GitHub in your Lockbox by saving a new token to continue.")
    assert text("sign_in_needs_connection").endswith("Connect Google Workspace in your Lockbox by signing in to continue.")
    assert "Please authorize" not in "".join(text(case) for case in ANSWERS)


# ------------------------------------------------------- the other answers


def test_an_answer_that_names_no_kind_is_never_a_sign_in_for_a_token_service() -> None:
    # An answer from before states: a sign-in's when it names where the sign-in starts ...
    signed = auth_card_fields({"service_id": "google_workspace", "authorization_endpoint": "/api/v1/oauth/google_workspace/initiate"})
    assert (signed["kind"], signed["state"], signed["action"]) == ("sign_in", "needs_connection", "connect")
    # ... and a token's when the lockbox's template for the entry takes only a token.
    token = auth_card_fields({"service_id": "github"})
    assert token["kind"] == "token" and token["authorization_endpoint"] is None
    assert auth_card_fields({"service_id": "linear"})["kind"] == "sign_in"  # no template: a sign-in server
    # A kind the answer names is kept, whatever else it carries.
    kept = auth_card_fields({"service_id": "github", "kind": "token", "authorization_endpoint": "/x"})
    assert kept["kind"] == "token" and kept["authorization_endpoint"] is None


def test_a_paused_workflows_challenge_carries_the_cards_fields() -> None:
    from motet.core.workflow.checkpoint import PendingInteraction, WorkflowSuspendReason

    answer = _answer("token_needs_reconnect")
    challenge = {**answer, **extract_auth_info(answer)}  # as executor_suspend builds it
    held = PendingInteraction(interaction_id="oauth-1", kind=WorkflowSuspendReason.OAUTH, step_id="s1",
                              tool_name="mcp.github.list_commits", auth_challenge=challenge)
    assert {name: (held.auth_challenge or {}).get(name) for name in AUTH_CARD_FIELDS} == auth_card_fields(answer)
    assert (held.auth_challenge or {})["kind"] == "token"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(NARROWED_ANSWERS))
async def test_a_use_the_organization_does_not_allow_reaches_the_frame_with_no_action(case: str) -> None:
    auth, end, result = await _frames_of(case)
    reason, consumer = NARROWED_ANSWERS[case]
    for fields in (auth, _card(end)):
        assert (fields["state"], fields["reason"], fields["action"], fields["consumer"]) == (
            "needs_consent", reason, "", consumer)
        assert fields["message"].startswith("Your organization")
    if reason == "organization_services_unknown":
        # Not a refusal: nothing for an admin to decide, and the person tries again shortly.
        assert "Try again in a minute" in auth["message"] and "admin" not in auth["message"]
        assert auth_instruction(auth_card_fields(_answer(case))).endswith(", then ask the agent again.")
    else:
        assert "an admin of your organization decides" in auth["message"]
        assert "An admin of your organization decides that." in auth_instruction(auth_card_fields(_answer(case)))


# ------------------------------------------------- the web client's test data


@pytest.mark.asyncio
async def test_the_frames_are_the_ones_the_cards_tests_read() -> None:
    cases: Dict[str, Dict[str, Any]] = {}
    for case in sorted([*ANSWERS, *CODE_ANSWERS, *RAISE_ANSWERS, *SCHEDULE_ANSWERS, *SKILL_ANSWERS, *SCOPE_ANSWERS,
                        *TOOLS_SCOPE_ANSWERS, *NARROWED_ANSWERS]):
        auth, end, _ = await _frames_of(case)
        cases[case] = {"auth_required": auth, "end_card_fields": {k: v for k, v in _card(end).items() if v is not None}}
    document = {
        "about": "The auth_required frames a chat client receives, one for each state of a token service and of a "
                 "sign-in service, and those the agent's request for its own code (read, or raised to read and write), "
                 "for a schedule or for a skill "
                 "sends, a tools bundle's call that needs scopes, and a use the organization does not allow. Written by tests/unit/interfaces/test_auth_required_to_card.py "
                 "(MOTET_WRITE_AUTH_FRAMES=1) and held equal to the runtime by it; the card's tests read it.",
        "cases": cases,
    }
    if os.environ.get("MOTET_WRITE_AUTH_FRAMES") == "1":
        FRAMES_FILE.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    stored = json.loads(FRAMES_FILE.read_text())
    assert stored == json.loads(json.dumps(document)), (
        f"{FRAMES_FILE.name} no longer matches the frames the runtime sends. Write it again "
        "(MOTET_WRITE_AUTH_FRAMES=1) and run the web packages' tests against it.")
