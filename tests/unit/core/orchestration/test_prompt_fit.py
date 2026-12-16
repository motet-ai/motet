"""
Motet - Prompt Fit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    A turn's prompt stays within what its model takes:
      - a provider's "prompt is too long" refusal is its own code, and the
        window and prompt size it names are read from its words;
      - a calibration record is used only by a turn of the same model, the
        first call's ratio is what the next turn reads, and the history
        budget scales its estimates by it;
      - a local model's window is llama.cpp's ``n_ctx``, and a window a
        refusal named lowers the history size;
      - over the prompt limit, the turn's own older tool outputs are cleared
        (never the newest round's, small ones or stored history), with a
        stub that names the stored copy, and past turns are cut in blocks
        with the earlier-turns line rewritten;
      - the loop's refit after a refusal clears and cuts, records the window
        and asks for one more call; any other failure asks for none;
      - the organization's history default and ceiling resolve from the
        memory policy, the agent's own value inside the ceiling.

Dependencies:
    - motet.core.orchestration.context.prompt_fit / token_budget: under test
    - motet.core.reasoning.react.loop_prompt_fit: the loop's side
    - motet.core.memory.policy: the history settings' resolution
    - anthropic, openai, httpx2: real SDK exceptions for the error code

Usage:
    pytest tests/unit/core/orchestration/test_prompt_fit.py -q
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.conversations.transcript_replay import TURN_SEQUENCE_KEY
from motet.core.memory.policy import MemoryPolicyDocument, MemoryScopePolicy, ProjectMemoryPolicy, resolve
from motet.core.orchestration.context.prompt_fit import (
    CLEARED_KEY,
    CLEARING_NOTICE_PREFIX,
    NO_STORE_KEY,
    TOKEN_CALIBRATION_KEY,
    TOOL_ARTIFACT_KEY,
    clearing_notice_text,
    context_window,
    fit_prompt,
    has_clearing_notice,
    note_call,
    note_window,
    prompt_limit,
    stored_calibration,
    turn_calibration,
    window_from_refusal,
)
from motet.core.orchestration.context.token_budget import (
    EARLIER_TURNS_SOURCE,
    TokenBudgetProvider,
    resolve_history_tokens,
)
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.reasoning.react.loop_prompt_fit import fit_before_call, note_model_call, refit_after_refusal
from motet.core.tools.name_hints import model_tool_name
from motet.core.types import Message, ToolCallRequest

_LOGGER = SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)
ANTHROPIC_TOO_LONG = "prompt is too long: 250000 tokens > 200000 maximum"


# --- the refusal -----------------------------------------------------------------


def test_a_too_long_prompt_is_its_own_code_on_every_sdk() -> None:
    anthropic = pytest.importorskip("anthropic")
    openai = pytest.importorskip("openai")
    httpx2 = pytest.importorskip("httpx2")
    from motet.core.models.adapters.provider_errors import ProviderErrorCode, provider_error_from

    body = {"type": "error", "error": {"type": "invalid_request_error", "message": ANTHROPIC_TOO_LONG}}
    response = httpx2.Response(400, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"),
                               json=body)
    mapped = provider_error_from(anthropic.BadRequestError("400", response=response, body=body), "anthropic")
    assert mapped is not None and mapped.code == ProviderErrorCode.PROMPT_TOO_LONG.value
    assert mapped.retryable is False

    oa_body = {"message": "This model's maximum context length is 128000 tokens. However, your messages "
                          "resulted in 150000 tokens.", "type": "invalid_request_error",
               "code": "context_length_exceeded"}
    oa_response = httpx2.Response(400, request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
                                  json={"error": oa_body})
    oa = provider_error_from(openai.BadRequestError("400", response=oa_response, body=oa_body), "openai")
    assert oa is not None and oa.code == ProviderErrorCode.PROMPT_TOO_LONG.value

    plain = {"type": "error", "error": {"type": "invalid_request_error", "message": "max_tokens: too big"}}
    plain_response = httpx2.Response(400, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"),
                                     json=plain)
    other = provider_error_from(anthropic.BadRequestError("400", response=plain_response, body=plain), "anthropic")
    assert other is not None and other.code == ProviderErrorCode.BAD_REQUEST.value


@pytest.mark.parametrize(("text", "expected"), [
    (ANTHROPIC_TOO_LONG, (200_000, 250_000)),
    ("This model's maximum context length is 128000 tokens. However, your messages resulted in 150000 tokens.",
     (128_000, 150_000)),
    ("The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).",
     (1_048_576, 1_200_000)),
    ("This model's maximum prompt length is 131072 but the request contains 150000 tokens.", (131_072, 150_000)),
    ("Invalid request: Your request exceeded model token limit: 262144", (262_144, None)),
    ("the request is bad", (None, None)),
])
def test_the_window_and_prompt_size_come_from_the_refusals_words(text: str, expected: Any) -> None:
    assert window_from_refusal(text) == expected


# --- calibration -----------------------------------------------------------------


def test_a_record_is_used_only_by_the_same_model() -> None:
    stored = {"model": "anthropic/claude-haiku-5-5", "ratio": 1.18, "window": 150_000}
    assert turn_calibration(stored, "anthropic", "claude-haiku-5-5") == stored
    assert turn_calibration(stored, "openai", "gpt-6-luna") == {}
    assert turn_calibration({"model": "anthropic/claude-haiku-5-5", "ratio": 9.0}, "anthropic",
                            "claude-haiku-5-5")["ratio"] == 3.0
    assert turn_calibration(None, "anthropic", "claude-haiku-5-5") == {}


def test_the_first_call_sets_the_stored_ratio_and_later_calls_the_live_one() -> None:
    record: Dict[str, Any] = {}
    note_call(record, provider="anthropic", model="claude-haiku-5-5", estimated=10_000, reported=11_000,
              first_call=True)
    note_call(record, provider="anthropic", model="claude-haiku-5-5", estimated=20_000, reported=30_000,
              first_call=False)
    assert record == {"model": "anthropic/claude-haiku-5-5", "ratio": 1.1, "live_ratio": 1.5}
    assert stored_calibration(record) == {TOKEN_CALIBRATION_KEY: {"model": "anthropic/claude-haiku-5-5",
                                                                  "ratio": 1.1}}
    note_call(record, provider="openai", model="gpt-6-luna", estimated=10_000, reported=9_000, first_call=False)
    assert record == {"model": "openai/gpt-6-luna", "live_ratio": 0.9, "ratio": 0.9}
    note_window(record, provider="openai", model="gpt-6-luna", window=200_000)
    note_window(record, provider="openai", model="gpt-6-luna", window=300_000)
    assert record["window"] == 200_000
    assert stored_calibration({}) == {}


def _stored(first: int, past_turns: int, chars: int = 400) -> List[Message]:
    out: List[Message] = []
    for n in range(past_turns):
        seq = {TURN_SEQUENCE_KEY: first + n}
        out.append(Message(role="user", content=f"q{n:03d} " + "x" * chars, metadata=dict(seq)))
        out.append(Message(role="assistant", content=f"a{n:03d} " + "y" * chars, metadata=dict(seq)))
    out.append(Message(role="user", content="the question being answered"))
    return out


def _budget(messages: List[Message], budget: int, ratio: Any = None) -> ContextPipelineState:
    motet = SimpleNamespace(conversation_id="c1", stack=SimpleNamespace(config=SimpleNamespace(history_tokens=0)))
    return TokenBudgetProvider().apply(ContextPipelineState(messages=list(messages)),
                                       data=SimpleNamespace(max_context_tokens=budget, token_ratio=ratio),
                                       motet=motet, logger=_LOGGER)


def test_the_history_budget_scales_its_estimate_by_the_ratio() -> None:
    plain = _budget(_stored(1, 60), budget=12_000).context_info
    doubled = _budget(_stored(1, 60), budget=12_000, ratio=2.0).context_info
    assert plain["token_ratio"] == 1.0 and doubled["token_ratio"] == 2.0
    assert doubled["turns_kept"] < plain["turns_kept"]
    assert doubled["history_tokens"] <= 12_000


def test_a_local_model_takes_its_n_ctx_and_a_named_window_lowers_the_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_LOCAL_N_CTX", raising=False)
    assert context_window("local", "gemma-4-e4b") == 16_384
    assert resolve_history_tokens(100_000, provider="local", model="gemma-4-e4b") == (8_192, "context_window")
    monkeypatch.setenv("MOTET_LOCAL_N_CTX", "32768")
    assert resolve_history_tokens(100_000, provider="local", model="gemma-4-e4b") == (16_384, "context_window")
    assert resolve_history_tokens(100_000, provider="anthropic", model="claude-sonnet-5-5",
                                  learned_window=120_000) == (60_000, "context_window")
    assert resolve_history_tokens(40_000, provider="anthropic", model="claude-sonnet-5-5",
                                  setting_label="ceiling") == (40_000, "ceiling")


def test_every_hosted_chat_model_records_its_window() -> None:
    from motet.core.models.specs import CAP_TOOL_USE, MODEL_REGISTRY

    missing = [f"{provider}/{name}" for provider, models in MODEL_REGISTRY.items() if provider not in ("local", "mock")
               for name, spec in models.items()
               if CAP_TOOL_USE in spec.capabilities and not spec.context_window_tokens]
    assert missing == []


def test_the_prompt_limit_is_most_of_the_window_and_never_past_the_price_step() -> None:
    assert prompt_limit("anthropic", "claude-sonnet-5-5") == 800_000
    assert prompt_limit("anthropic", "claude-haiku-5-5") == 100_000
    assert prompt_limit("nobody", "no-such-model") == 51_200
    assert prompt_limit("anthropic", "claude-sonnet-5-5", learned_window=100_000) == 80_000


@pytest.mark.parametrize("provider,model,step,factor", [
    ("anthropic", "claude-haiku-5-5", 100_000, 5),
    ("openai", "gpt-5.5", 272_000, 2),
    ("openai", "gpt-5.4", 272_000, 2),
    ("openai", "gpt-5.6", 272_000, 2),
    ("openai", "gpt-5.6-terra", 272_000, 2),
    ("openai", "gpt-5.6-luna", 272_000, 2),
    ("openai", "gpt-6-astra", 272_000, 2),
    ("openai", "gpt-6-luna", 272_000, 2),
    ("xai", "grok-4.5", 199_999, 2),
    ("xai", "grok-4.6", 199_999, 2),
    ("gemini", "gemini-3.1-pro-preview", 200_000, 2),
])
def test_a_long_prompt_price_is_recorded_and_holds_the_prompt(provider: str, model: str, step: int,
                                                               factor: int) -> None:
    from motet.core.models.registry import get_model_spec

    pricing = get_model_spec(provider, model).pricing
    assert pricing.for_prompt(step).input_per_1k == pricing.input_per_1k
    assert pricing.for_prompt(step + 1).input_per_1k == pricing.input_per_1k * factor
    assert prompt_limit(provider, model, None) == step


# --- clearing and cutting -------------------------------------------------------------


def _turn_with_tools(rounds: int, chars: int, *, artifact_every: int = 2) -> List[Message]:
    out = _stored(1, 30)
    for n in range(rounds):
        call = ToolCallRequest(call_id=f"c{n}", tool_name="core.http_get", arguments_json="{}")
        out.append(Message(role="assistant", content="", tool_calls_canonical=[call]))
        metadata = {TOOL_ARTIFACT_KEY: f"art-{n}"} if n % artifact_every == 0 else {}
        out.append(Message(role="tool", tool_call_id=f"c{n}", name="core.http_get", content=f"out{n} " + "z" * chars,
                           metadata=metadata))
    return out


def _tools(messages: List[Message]) -> List[Message]:
    return [m for m in messages if m.role == "tool"]


def test_under_the_limit_nothing_changes() -> None:
    messages = _turn_with_tools(4, 8_000)
    result = fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=1_000_000)
    assert not result.changed and all(not m.metadata.get(CLEARED_KEY) for m in messages)


def test_over_the_limit_the_oldest_outputs_are_cleared_with_a_stub_naming_the_stored_copy() -> None:
    messages = _turn_with_tools(6, 40_000)
    result = fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=50_000)
    tools = _tools(messages)
    assert result.cleared >= 3 and result.turns_cut == 0 and result.tokens <= 30_000
    assert tools[0].metadata[CLEARED_KEY] and "art-0" in tools[0].content
    assert model_tool_name("core.artifact_read") in tools[0].content
    assert "Run the tool again" in tools[1].content
    # The newest round is never cleared.
    assert tools[-1].content.startswith("out5") and not tools[-1].metadata.get(CLEARED_KEY)
    # Stored history is never touched.
    assert messages[0].content.startswith("q000")


def test_an_output_without_a_copy_is_saved_as_it_is_cleared() -> None:
    messages = _turn_with_tools(6, 40_000)
    saved: List[List[str]] = []

    def save(outputs: List[Any]) -> List[Any]:
        saved.append([m.tool_call_id for m in outputs])
        return [f"saved-{m.tool_call_id}" for m in outputs]

    fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=50_000, save=save)
    tools = _tools(messages)
    # Only outputs with no stored copy are saved, all in one call.
    assert len(saved) == 1 and "c0" not in saved[0] and "c1" in saved[0]
    assert '"saved-c1"' in tools[1].content and tools[1].metadata[TOOL_ARTIFACT_KEY] == "saved-c1"
    assert "Run the tool again" not in tools[1].content and "art-0" in tools[0].content


def test_a_failed_save_leaves_the_stub_saying_run_again() -> None:
    messages = _turn_with_tools(6, 40_000)
    fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=50_000, save=lambda outputs: [None] * len(outputs))
    assert "Run the tool again" in _tools(messages)[1].content


def test_an_output_that_may_not_be_stored_is_cleared_only_on_the_retry() -> None:
    messages = _turn_with_tools(4, 40_000, artifact_every=99)
    for m in _tools(messages):
        m.metadata = {NO_STORE_KEY: True}
    asked: List[Any] = []
    fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=50_000, save=lambda o: asked.extend(o) or [])
    assert not any(m.metadata.get(CLEARED_KEY) for m in _tools(messages))
    result = fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=50_000, retry=True, exact=True,
                        save=lambda o: asked.extend(o) or [])
    assert result.cleared == 3 and not asked
    assert "Run the tool again" in _tools(messages)[0].content


def test_which_outputs_may_be_stored() -> None:
    from motet.core.commands.builtin.tool import tool_output_may_be_stored

    on = SimpleNamespace(store_tool_artifacts=True, tool_artifact_denylist="core.http_get",
                         tool_artifact_allowlist="mcp.acme.auth_report")
    assert tool_output_may_be_stored("core.web_search", on)
    assert not tool_output_may_be_stored("core.http_get", on)
    assert not tool_output_may_be_stored("mcp.google.oauth_status", on)
    assert tool_output_may_be_stored("mcp.acme.auth_report", on)
    assert not tool_output_may_be_stored("core.web_search", SimpleNamespace(store_tool_artifacts=False))


def test_the_loop_saves_cleared_outputs_in_one_join() -> None:
    motet, data = _loop(_turn_with_tools(6, 300_000, artifact_every=99))
    data.model_name = "claude-haiku-5-5"  # a 100,000-token prompt limit (its price step)
    joined: List[Any] = []

    def join(calls: List[Any]) -> List[Dict[str, Any]]:
        joined.append(calls)
        return [{"artifact_id": f"a{n}"} for n in range(len(calls))]

    motet.join = join
    motet.conversation_id = "conv-1"
    fit_before_call(motet, data, [])
    assert len(joined) == 1
    first = joined[0][0][1]
    assert first.kind == "tool_artifact" and first.content_type == "text/plain" and first.conversation_id == "conv-1"
    # out0 already has a stored copy (art-0); out1 is the first one saved.
    assert first.payload.startswith(b"out1 ") and not first.trigger_derivations
    tools = _tools(data.conversation_history)
    assert "art-0" in tools[0].content and '"a0"' in tools[1].content


def test_a_stub_says_several_stored_outputs_can_be_read_in_one_step() -> None:
    messages = _turn_with_tools(6, 40_000)
    fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=50_000)
    tools = _tools(messages)
    assert "several stored outputs can be read in one step" in tools[0].content
    # An output with no copy has nothing to read back.
    assert "one step" not in tools[1].content


def test_the_first_clearing_of_a_turn_adds_one_notice_at_the_end() -> None:
    motet, data = _loop(_turn_with_tools(6, 300_000))
    data.model_name = "claude-haiku-5-5"
    motet.join = lambda calls: [{"artifact_id": f"a{n}"} for n in range(len(calls))]
    before = fit_before_call(motet, data, [])
    history = data.conversation_history
    notice = history[-1]
    assert notice.role == "user" and notice.content.startswith(CLEARING_NOTICE_PREFIX)
    gone = sum(1 for m in _tools(history) if m.metadata.get(CLEARED_KEY))
    assert gone > 1 and notice.content == clearing_notice_text(gone)
    assert model_tool_name("core.artifact_read") in notice.content
    # It says how many outputs went before the model could note them, and to read back what the task needs.
    assert f"{gone} outputs are already cleared" in notice.content
    assert "read it back before your final answer" in notice.content
    assert has_clearing_notice(history)
    # The estimate returned is of the prompt as it will be sent, notice included.
    assert before == fit_before_call(motet, data, [])
    # Later clearing in the same turn adds no second notice.
    for n in range(6, 12):
        call = ToolCallRequest(call_id=f"c{n}", tool_name="core.http_get", arguments_json="{}")
        history.append(Message(role="assistant", content="", tool_calls_canonical=[call]))
        history.append(Message(role="tool", tool_call_id=f"c{n}", name="core.http_get", content="z" * 300_000,
                               metadata={TOOL_ARTIFACT_KEY: f"art-{n}"}))
    fit_before_call(motet, data, [])
    assert sum(m.metadata.get(CLEARED_KEY, False) for m in _tools(history)) > 5
    assert sum(1 for m in history if m.role == "user" and m.content.startswith(CLEARING_NOTICE_PREFIX)) == 1
    # The notice itself is never cleared.
    assert notice in history and notice.content == clearing_notice_text(gone)


def test_the_notice_counts_one_output_in_the_singular() -> None:
    assert "1 output is already cleared" in clearing_notice_text(1)
    assert "Some outputs are already cleared" in clearing_notice_text()


def test_a_fit_that_clears_nothing_adds_no_notice() -> None:
    motet, data = _loop(_turn_with_tools(4, 8_000))
    fit_before_call(motet, data, [])
    assert not has_clearing_notice(data.conversation_history)
    # Past turns cut without an output cleared: still none.
    motet, data = _loop(_stored(1, 400, chars=4_000))
    data.model_name = "claude-haiku-5-5"
    fit_before_call(motet, data, [])
    assert not has_clearing_notice(data.conversation_history)


def test_a_hosted_tools_turn_gets_no_notice() -> None:
    motet, data = _loop(_turn_with_tools(6, 300_000))
    data.model_name = "claude-haiku-5-5"
    data.inject_meta_tools = False
    motet.join = lambda calls: [{"artifact_id": f"a{n}"} for n in range(len(calls))]
    fit_before_call(motet, data, [])
    assert any(m.metadata.get(CLEARED_KEY) for m in _tools(data.conversation_history))
    assert not has_clearing_notice(data.conversation_history)


def test_small_outputs_are_kept() -> None:
    messages = _turn_with_tools(6, 1_000)
    fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=1_000)
    assert all(not m.metadata.get(CLEARED_KEY) for m in _tools(messages))


def test_when_clearing_is_not_enough_past_turns_go_a_block_at_a_time() -> None:
    messages = _turn_with_tools(2, 4_000)
    result = fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=3_500)
    assert result.turns_cut == 20
    lines = [m for m in messages if (m.metadata or {}).get("source") == EARLIER_TURNS_SOURCE]
    assert len(lines) == 1 and "20 earlier turns" in lines[0].content
    assert next(m for m in messages if m.role == "user").content.startswith("q020")


def test_cutting_every_past_turn_still_names_them() -> None:
    messages = _stored(1, 10) + []
    result = fit_prompt(messages, tool_tokens=0, ratio=1.0, limit=10)
    assert result.turns_cut == 10
    lines = [m for m in messages if (m.metadata or {}).get("source") == EARLIER_TURNS_SOURCE]
    assert len(lines) == 1 and "10 earlier turns" in lines[0].content
    assert messages[-1].content == "the question being answered"


# --- the loop's side --------------------------------------------------------------


def _loop(messages: List[Message]) -> tuple[Any, Any]:
    motet = SimpleNamespace(metadata={})
    data = SimpleNamespace(conversation_history=messages, model_provider="anthropic", model_name="claude-sonnet-5-5")
    return motet, data


def test_the_loop_calibrates_from_the_reported_tokens() -> None:
    motet, data = _loop(_stored(1, 4))
    estimated = fit_before_call(motet, data, [])
    note_model_call(motet, data, estimated, {"prompt_tokens": int(estimated * 1.25)}, first_call=True)
    record = motet.metadata[TOKEN_CALIBRATION_KEY]
    assert record["model"] == "anthropic/claude-sonnet-5-5" and record["ratio"] == 1.25


def test_a_refusal_clears_cuts_records_the_window_and_asks_for_one_more_call() -> None:
    motet, data = _loop(_turn_with_tools(3, 30_000))
    refusal = SimpleNamespace(message="refused", details={"code": "provider_prompt_too_long",
                                                         "provider_message": "prompt is too long: 60000 tokens > "
                                                                             "20000 maximum"})
    estimate = refit_after_refusal(motet, data, [], refusal)
    assert estimate is not None
    record = motet.metadata[TOKEN_CALIBRATION_KEY]
    assert record["window"] == 20_000 and record["live_ratio"] > 1.0
    assert any(m.metadata.get(CLEARED_KEY) for m in _tools(data.conversation_history))
    assert has_clearing_notice(data.conversation_history)
    assert estimate * record["live_ratio"] <= 20_000 * 0.9


def test_another_failure_asks_for_no_retry() -> None:
    motet, data = _loop(_turn_with_tools(3, 30_000))
    refusal = SimpleNamespace(message="refused", details={"code": "provider_bad_request"})
    assert refit_after_refusal(motet, data, [], refusal) is None
    assert not any(m.metadata.get(CLEARED_KEY) for m in _tools(data.conversation_history))


def test_a_refusal_with_nothing_left_to_clear_or_cut_asks_for_no_retry() -> None:
    motet, data = _loop([Message(role="user", content="x" * 100)])
    refusal = SimpleNamespace(message="refused", details={"code": "provider_prompt_too_long",
                                                         "provider_message": "prompt is too long"})
    assert refit_after_refusal(motet, data, [], refusal) is None


# --- who sets the history size ------------------------------------------------------


def test_the_organizations_default_and_ceiling_resolve_most_specific_first() -> None:
    doc = MemoryPolicyDocument(
        history_tokens=60_000, history_tokens_max=150_000,
        projects={"p1": ProjectMemoryPolicy(history_tokens_max=80_000,
                                            agents={"core.default": MemoryScopePolicy(history_tokens=30_000)})},
    )
    org = resolve(doc, project_id="p2", agent_id="core.default", agent_extraction_default=True)
    assert (org.history_tokens, org.history_tokens_max) == (60_000, 150_000)
    project = resolve(doc, project_id="p1", agent_id="core.default", agent_extraction_default=True)
    assert (project.history_tokens, project.history_tokens_max) == (30_000, 80_000)
    empty = resolve(None, project_id="p1", agent_id="core.default", agent_extraction_default=True)
    assert (empty.history_tokens, empty.history_tokens_max) == (None, None)


def test_the_agents_own_size_wins_inside_the_ceiling() -> None:
    module = importlib.import_module("motet.core.orchestration.turn.agent_turn")
    policy = SimpleNamespace(history_tokens=60_000, history_tokens_max=50_000)
    agent = SimpleNamespace(history_tokens=120_000, max_cost_usd=None, max_prompt_tokens=None)
    assert module._history_setting(agent, policy) == (50_000, "ceiling")
    plain = SimpleNamespace(history_tokens=None, max_cost_usd=None, max_prompt_tokens=None)
    assert module._history_setting(plain, SimpleNamespace(history_tokens=40_000, history_tokens_max=None)) == (
        40_000, "setting")
    assert module._history_setting(agent, None) == (120_000, "setting")
    assert module._turn_history_tokens(agent, {}, "anthropic", "claude-sonnet-5-5", policy=policy) == (
        50_000, "ceiling")
