"""
Motet - Tests: a conversation's history in tokens, cut in blocks, cached on Anthropic

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Holds the history budget of ``core.prepare_context`` and the Anthropic
    adapter's history cache points:

      - a message's tokens are characters / 4 of its text and tool calls;
      - every system message is kept, past turns are cut whole from the
        oldest, in blocks of ``HISTORY_BLOCK_TURNS``, and the turn being
        answered is always kept;
      - when the oldest kept turn is not the conversation's first, one system
        line before it says how many earlier turns there are and how to
        search them, and it changes only when the history's start moves;
      - the history size is the smallest of the setting, half the model's
        context window, 80% of its first price step and what the turn's
        prompt-token and cost rails leave;
      - with prompt caching on, the Anthropic adapter puts cache points at
        the end of the earlier turns and on the newest message, and renders
        the turn's per-turn system text in its user message;
      - the Responses-API and Gemini adapters render the per-turn system
        text in the user message too, so ``instructions`` and
        ``system_instruction`` hold only the agent's prompt.

Dependencies:
    - motet.core.orchestration.context.token_budget: the budget and its resolver
    - motet.core.models.adapters: the turn-notes helper and the Anthropic, Responses and Gemini renderers
    - motet.core.orchestration.turn.agent_turn: the turn's history size

Usage:
    pytest tests/unit/core/orchestration/test_history_tokens.py -q
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import List

import pytest

from motet.core.models.adapters.prompt_caching import move_turn_notes_into_user_message
from motet.core.models.adapters.providers.anthropic_messages import _format_messages_for_anthropic
from motet.core.conversations.transcript_replay import TURN_SEQUENCE_KEY
from motet.core.orchestration.context.token_budget import (
    EARLIER_TURNS_SOURCE, HISTORY_BLOCK_TURNS, MIN_HISTORY_TOKENS, UNKNOWN_WINDOW_HISTORY_TOKENS, TokenBudgetProvider, approx_tokens,
    message_tokens, resolve_history_tokens,
)
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import MediaPart, Message, TextPart, ToolCallRequest

_LOGGER = SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)


def _apply(messages: List[Message], budget: int) -> ContextPipelineState:
    motet = SimpleNamespace(conversation_id="c1", stack=SimpleNamespace(config=SimpleNamespace(history_tokens=0)))
    return TokenBudgetProvider().apply(ContextPipelineState(messages=list(messages)),
                                       data=SimpleNamespace(max_context_tokens=budget), motet=motet, logger=_LOGGER)


def _conversation(past_turns: int, chars: int = 400) -> List[Message]:
    out: List[Message] = []
    for n in range(past_turns):
        out.append(Message(role="user", content=f"q{n:03d} " + "x" * chars))
        out.append(Message(role="assistant", content=f"a{n:03d} " + "y" * chars))
    out.append(Message(role="user", content="the question being answered"))
    return out


def _stored(first: int, past_turns: int, chars: int = 400) -> List[Message]:
    """A loaded history from turn ``first`` on, as ``core.prepare_context`` gets it, and the turn's question."""
    out = _conversation(past_turns, chars)
    for index, msg in enumerate(out[:-1]):
        msg.metadata = {TURN_SEQUENCE_KEY: first + index // 2}
    return out


def _earlier_line(out: ContextPipelineState) -> List[Message]:
    return [m for m in out.messages if (m.metadata or {}).get("source") == EARLIER_TURNS_SOURCE]


def test_turns_left_out_before_the_loaded_start_are_named_before_the_oldest_kept_turn() -> None:
    prompt = Message(role="system", content="PROMPT", metadata={"source": "agent_system_prompt"})
    out = _apply([*_stored(41, 5), prompt], budget=100_000)
    line = _earlier_line(out)
    assert len(line) == 1 and "40 earlier turns" in line[0].content and '"include_current": true' in line[0].content
    assert out.messages.index(line[0]) == 0 and out.messages[1].content.startswith("q000")
    assert out.context_info["earlier_turns"] == 40
    assert out.context_info["system_messages_kept"] == 1  # the line is not the agent's prompt


def test_turns_the_budget_cuts_are_counted_with_those_never_loaded() -> None:
    per_turn = approx_tokens(_conversation(1)[:2])
    out = _apply(_stored(21, 50), budget=25 * per_turn + 50)
    first_kept = next(m for m in out.messages if m.role == "user")
    assert out.context_info["earlier_turns"] == first_kept.metadata[TURN_SEQUENCE_KEY] - 1 > 20
    assert f"{out.context_info['earlier_turns']} earlier turns" in _earlier_line(out)[0].content


def test_the_line_stays_the_same_between_blocks() -> None:
    per_turn = approx_tokens(_conversation(1)[:2])
    budget = 45 * per_turn + 50
    lines = [_earlier_line(_apply(_stored(1, past), budget=budget))[0].content for past in range(50, 66)]
    assert len(set(lines)) == 1 and "20 earlier turns" in lines[0]


def test_no_line_when_the_first_turn_is_kept_or_nothing_is_stored() -> None:
    for messages in (_stored(1, 5), _conversation(5)):
        out = _apply(messages, budget=100_000)
        assert _earlier_line(out) == [] and out.context_info["earlier_turns"] == 0
    one = _apply([*_stored(2, 1)], budget=100_000)
    assert "1 earlier turn is left out" in _earlier_line(one)[0].content


def test_a_message_counts_its_text_tool_calls_and_images() -> None:
    assert message_tokens(Message(role="user", content="x" * 400)) == 104
    call = ToolCallRequest(call_id="c", tool_name="core.web_search", arguments_json='{"q": "' + "z" * 85 + '"}')
    assert message_tokens(Message(role="assistant", content="", tool_calls_canonical=[call])) == 4 + (15 + 94) // 4
    with_image = Message(role="user", content="see", content_parts=[
        TextPart(text="see"), MediaPart(media_type="image", mime_type="image/png", data="aGk=")])
    assert message_tokens(with_image) == 4 + 0 + 1600


def test_system_messages_are_kept_and_past_turns_cut_whole_from_the_oldest() -> None:
    note = Message(role="system", content="PENDING " + "n" * 200, metadata={"cache_volatile": True,
                                                                         "source": "pending_action"})
    prompt = Message(role="system", content="PROMPT", metadata={"source": "agent_system_prompt",
                                                                "prompt_policy_protect": True})
    call = ToolCallRequest(call_id="t1", tool_name="core.current_time", arguments_json="{}")
    tool_turn = [Message(role="user", content="what time is it"),
                 Message(role="assistant", content="", tool_calls_canonical=[call]),
                 Message(role="tool", content="12:00 " + "t" * 2000, tool_call_id="t1"),
                 Message(role="assistant", content="noon")]
    messages = [*tool_turn, *_conversation(3), ]
    messages[-1:-1] = [prompt, note]
    out = _apply(messages, budget=900)
    contents = [m.content[:7] for m in out.messages]
    assert "PROMPT" in contents and "PENDING" in contents
    assert not any(m.role == "tool" or m.content == "what time is it" for m in out.messages)  # the whole turn went
    assert out.messages[-1].content == "the question being answered"
    assert out.context_info["turns_dropped"] == 1 and out.context_info["turns_kept"] == 4
    assert out.context_info["system_messages_kept"] == 2


def test_the_cut_moves_in_blocks_so_the_first_kept_turn_stays_put() -> None:
    per_turn = approx_tokens(_conversation(1)[:2])
    budget = 45 * per_turn + 50  # room for 45 past turns and the question
    firsts = [_apply(_conversation(past), budget=budget).messages[0].content[:4] for past in range(50, 70)]
    # Up to 65 past turns at most 20 must go: the block drops 20 (q020 first). From 66 it drops 40.
    assert set(firsts[:16]) == {"q020"} and set(firsts[16:]) == {"q040"}
    assert HISTORY_BLOCK_TURNS == 20


def test_a_small_history_size_cuts_in_smaller_blocks() -> None:
    per_turn = approx_tokens(_conversation(1)[:2])
    budget = 10 * per_turn + 50  # room for ten past turns: blocks of five
    for past in range(30, 50):
        info = _apply(_conversation(past), budget=budget).context_info
        assert 7 <= info["turns_kept"] <= 11, (past, info["turns_kept"])


def test_the_turn_being_answered_is_kept_when_alone_it_is_over_the_size() -> None:
    out = _apply([*_conversation(2), Message(role="user", content="w" * 40_000)][:-2] +
                 [Message(role="user", content="w" * 40_000)], budget=MIN_HISTORY_TOKENS)
    assert out.messages[-1].content.startswith("www") and out.context_info["turns_kept"] == 1


def test_the_history_size_takes_the_smallest_limit() -> None:
    assert resolve_history_tokens(100_000, provider="anthropic", model="claude-sonnet-5-5",
                                  max_prompt_tokens=200_000, max_cost_usd=0.75) == (100_000, "setting")
    assert resolve_history_tokens(100_000, provider="anthropic", model="claude-haiku-5-5",
                                  max_prompt_tokens=200_000, max_cost_usd=0.75) == (80_000, "price_step")
    assert resolve_history_tokens(100_000, provider="nobody", model="no-such-model") == (
        UNKNOWN_WINDOW_HISTORY_TOKENS, "context_window_unknown")
    assert resolve_history_tokens(100_000, provider="moonshot", model="kimi-k2.6",
                                  max_prompt_tokens=80_000) == (40_000, "max_prompt_tokens")
    tokens, limited_by = resolve_history_tokens(100_000, provider="anthropic", model="claude-fable-5-1",
                                                max_prompt_tokens=200_000, max_cost_usd=0.75)
    assert limited_by == "max_cost_usd" and 20_000 < tokens < 40_000
    assert resolve_history_tokens(500, provider="anthropic", model="claude-sonnet-5-5") == (
        MIN_HISTORY_TOKENS, "setting")


def test_a_turn_takes_the_agents_history_tokens() -> None:
    module = importlib.import_module("motet.core.orchestration.turn.agent_turn")

    agent = SimpleNamespace(history_tokens=20_000, max_cost_usd=None, max_prompt_tokens=None)
    assert module._turn_history_tokens(agent, {}, "anthropic", "claude-sonnet-5-5") == (20_000, "setting")
    plain = SimpleNamespace(history_tokens=None, max_cost_usd=None, max_prompt_tokens=30_000)
    assert module._turn_history_tokens(plain, {}, "anthropic", "claude-sonnet-5-5") == (15_000, "max_prompt_tokens")


def test_the_turns_notes_move_into_its_user_message() -> None:
    facts = Message(role="system", content="FACTS", metadata={"cache_volatile": True})
    turn = Message(role="user", content="hi", content_parts=[TextPart(text="hi")])
    out = move_turn_notes_into_user_message([Message(role="user", content="old"), Message(role="system",
                                             content="prompt"), facts, turn])
    assert [m.role for m in out] == ["user", "system", "user"]
    assert [p.text for p in out[-1].content_parts] == ["FACTS\n\n<user_message>", "hi", "</user_message>"]
    assert move_turn_notes_into_user_message([facts]) == [facts]  # no user message: nothing moves


def _cache_points(rendered) -> List[str]:
    return [block["text"][:6] for message in rendered for block in message["content"] if "cache_control" in block]


def test_anthropic_caches_the_earlier_turns_and_the_newest_message() -> None:
    messages = [Message(role="user", content="old q"), Message(role="assistant", content="old a"),
                Message(role="system", content="PROMPT"),
                Message(role="system", content="FACTS", metadata={"cache_volatile": True}),
                Message(role="user", content="new q")]
    system, rendered = _format_messages_for_anthropic(messages=messages, request_context=None,
                                                      enable_prompt_caching=True)
    assert system == [{"type": "text", "text": "PROMPT", "cache_control": {"type": "ephemeral"}}]
    assert _cache_points(rendered) == ["old a", "FACTS\n"]
    assert rendered[-1]["content"][0]["text"] == "FACTS\n\n<user_message>\nnew q\n</user_message>"

    call = ToolCallRequest(call_id="t1", tool_name="core.current_time", arguments_json="{}")
    later = [*messages, Message(role="assistant", content="", tool_calls_canonical=[call]),
             Message(role="tool", content="12:00", tool_call_id="t1")]
    _system, rendered = _format_messages_for_anthropic(messages=later, request_context=None,
                                                       enable_prompt_caching=True)
    points = [i for i, m in enumerate(rendered) for b in m["content"] if "cache_control" in b]
    assert points == [1, len(rendered) - 1]  # the earlier turns' end and this turn's newest message

    system, rendered = _format_messages_for_anthropic(messages=messages, request_context=None,
                                                      enable_prompt_caching=False)
    assert system == "PROMPT\n\nFACTS" and not _cache_points(rendered)


def _turn_with_notes() -> List[Message]:
    return [Message(role="user", content="old q"), Message(role="assistant", content="old a"),
            Message(role="system", content="PROMPT"),
            Message(role="system", content="FACTS", metadata={"cache_volatile": True}),
            Message(role="user", content="new q")]


def test_responses_and_gemini_keep_the_turns_notes_out_of_the_system_text() -> None:
    pytest.importorskip("google.genai", reason="google-genai optional in lightweight test environments")
    from motet.core.models.adapters.providers.gemini_generate_content import _format_gemini_contents
    from motet.core.models.adapters.providers.openai_responses import (
        _extract_instructions_and_messages, _format_messages_for_openai,
    )

    instructions, remaining = _extract_instructions_and_messages(_turn_with_notes())
    assert instructions == "PROMPT"
    rendered = _format_messages_for_openai(messages=remaining, model_name="gpt-5.6", request_context=None)
    assert rendered[-1] == {"role": "user", "content": "FACTS\n\n<user_message>\nnew q\n</user_message>"}

    system_instruction, contents = _format_gemini_contents(messages=_turn_with_notes(), request_context=None)
    assert system_instruction == "PROMPT"
    assert [(c.role, [part.text for part in c.parts]) for c in contents] == [
        ("user", ["old q"]), ("model", ["old a"]), ("user", ["FACTS\n\n<user_message>\nnew q\n</user_message>"])]
