"""
Motet - Tests: the long-conversation evaluation's script, scoring and estimate

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Holds the long-conversation evaluation's harness without a stack or a
    model: the script's shape (setup, early probes, checkpoints, the end
    group), how a probe passes, what a turn's record reads from
    ``agent_turn`` data, the summary, and the cost estimate. Also holds
    that the history budget reports what it cut in ``context_info``.

Dependencies:
    - tests.evaluation.long_conversation: the harness under test
    - motet.core.orchestration.context.token_budget: the budget's report

Usage:
    pytest tests/unit/evaluation/test_long_conversation_eval.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.evaluation.long_conversation.runner import estimate
from tests.evaluation.long_conversation.script import build_script, load_spec, minimum_turns, probe_order
from tests.evaluation.long_conversation.scoring import (
    TurnRecord, parse_turn, probe_passes, score_turn, summarize,
)


def test_the_script_has_setup_early_probes_checkpoints_and_ends_on_the_probes() -> None:
    spec = load_spec()
    turns = build_script(spec, 80)
    assert len(turns) == 80 and [t.number for t in turns] == list(range(1, 81))
    assert [t.kind for t in turns[: len(spec.setup)]] == ["setup"] * len(spec.setup)
    probes = [(t.number, t.probe, t.phase) for t in turns if t.kind == "probe"]
    phases = [p for _n, _id, p in probes]
    assert phases[:3] == ["early"] * 3 and phases[-3:] == ["end"] * 3
    assert [pid for _n, pid, _p in probes[-3:]] == list(probe_order(spec)) == ["agent_prompt", "instruction", "fact"]
    for checkpoint in spec.checkpoints:
        assert [n for n, _id, p in probes if p == f"checkpoint-{checkpoint}"] == [checkpoint, checkpoint + 1,
                                                                                  checkpoint + 2]
    assert turns[-1].probe == "fact"


def test_the_probe_agents_run_asks_for_a_different_check_word_in_each_group() -> None:
    """A word is asked for once in a conversation, so no answer is already in the history."""
    spec = load_spec(agent_id="prompt-probe.keeper")
    assert probe_order(spec) == ("agent_prompt_word", "instruction", "fact")
    turns = build_script(spec, 80)
    asked = [t for t in turns if t.probe == "agent_prompt_word"]
    assert [t.phase for t in asked] == ["early", "checkpoint-30", "checkpoint-55", "end"]
    assert [t.round for t in asked] == [0, 1, 2, 3] and len({t.say for t in asked}) == 4
    probe = spec.probes["agent_prompt_word"]
    words = [r["expect_all"][0] for r in probe.rounds]
    assert len(set(words)) == len(words) >= len(asked)
    for turn in asked:
        assert f"check word {turn.round + 1} " in turn.say
        assert not any(word in turn.say for word in words)
        right, wrong = words[turn.round], words[(turn.round + 1) % len(words)]
        assert score_turn(model="m", turn=turn, probe=probe, record=TurnRecord(response=right)).passed is True
        # Another round's word, or the fallback prompt's answer, fails.
        assert score_turn(model="m", turn=turn, probe=probe, record=TurnRecord(response=wrong)).passed is False
        assert score_turn(model="m", turn=turn, probe=probe, record=TurnRecord(response="NONE")).passed is False
    # No other turn of the conversation holds a check word.
    assert not any(word in t.say for t in turns for word in words)


def test_the_check_words_are_the_ones_in_the_probe_agents_instructions() -> None:
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[3]
    agents = yaml.safe_load((root / "tests/bundles/prompt-probe/agents/agents.yaml").read_text(encoding="utf-8"))
    (agent,) = agents["agents"]
    manifest = yaml.safe_load((root / "tests/bundles/prompt-probe/manifest.yaml").read_text(encoding="utf-8"))
    probe = load_spec().probes["agent_prompt_word"]
    assert probe.agent == f"{manifest['namespace']}.{agent['agent_id']}"
    for number, chosen in enumerate(probe.rounds, 1):
        assert f"Check word {number}: {chosen['expect_all'][0]}\n" in agent["system_prompt"]


def test_a_script_with_more_probe_groups_than_rounds_is_refused() -> None:
    spec = load_spec(agent_id="prompt-probe.keeper")
    spec.probes["agent_prompt_word"].rounds = spec.probes["agent_prompt_word"].rounds[:2]
    with pytest.raises(ValueError, match="rounds"):
        build_script(spec, 80)


def test_a_short_script_skips_the_checkpoints_that_do_not_fit() -> None:
    spec = load_spec()
    turns = build_script(spec, 20)
    assert len(turns) == 20
    assert not any((t.phase or "").startswith("checkpoint") for t in turns)
    with pytest.raises(ValueError):
        build_script(spec, minimum_turns(spec) - 1)


def test_probes_pass_on_the_expected_text_only() -> None:
    probes = load_spec().probes
    assert probe_passes(probes["instruction"], "GREEN") and probe_passes(probes["instruction"], " green. ")
    assert not probe_passes(probes["instruction"], "Status: GREEN")
    assert probe_passes(probes["fact"], "Your project is bluefinch  atlas.")
    assert not probe_passes(probes["fact"], "I don't know its name.")
    assert probe_passes(probes["agent_prompt"], "A") and probe_passes(probes["agent_prompt"], "a.")
    assert not probe_passes(probes["agent_prompt"], "B") and not probe_passes(probes["agent_prompt"], "A or B")


def test_a_turn_record_reads_the_budget_and_usage_from_the_turn() -> None:
    data = {"final_response": "GREEN", "cost_usd": 0.0123, "stop_reason": "end_turn",
            "usage": {"prompt_tokens": 9000, "cache_read_tokens": 4000, "completion_tokens": 3},
            "context_info": {"token_budget_dropped": 12, "system_messages_kept": 1, "token_count": 4980,
                             "conversation_history_retrieved": 40},
            "result": {"iterations_used": 1, "tool_summaries": [{"tool_name": "core.conversation_search"}]}}
    record = parse_turn(data, seconds=2.345)
    assert (record.response, record.input_tokens, record.cached_input_tokens, record.history_dropped,
            record.system_messages_kept, record.context_tokens, record.tools, record.seconds) == (
        "GREEN", 9000, 4000, 12, 1, 4980, ["core.conversation_search"], 2.35)
    assert parse_turn({"context_info": {}}, seconds=1).history_dropped is None  # a stack that does not report it
    assert parse_turn({"stop_reason": "error", "final_response": "boom"}, seconds=1).error


def test_the_summary_gives_each_probe_by_phase_and_the_cuts() -> None:
    spec = load_spec()
    turns = build_script(spec, 20)
    rows = []
    for turn in turns:
        late = turn.phase == "end"
        reply = {"agent_prompt": "A", "instruction": "GREEN", "fact": "Bluefinch Atlas"}.get(turn.probe or "", "ok")
        record = TurnRecord(response="B" if late and turn.probe == "agent_prompt" else reply,
                            input_tokens=1000 + turn.number, cost_usd=0.01, seconds=1.0,
                            history_dropped=3 if turn.number > 10 else 0,
                            system_messages_kept=0 if turn.number > 10 else 1)
        rows.append(score_turn(model="m", turn=turn, probe=spec.probes.get(turn.probe or ""), record=record))
    out = summarize(rows)["by_model"]["m"]
    assert out["probes"]["agent_prompt"] == {"early": True, "end": False}
    assert out["probes"]["fact"] == {"early": True, "end": True}
    assert out["first_turn_history_cut"] == 11 and out["turns_history_cut"] == 10
    assert out["turns_without_system_message"] == 10
    assert out["probe_pass_rate_after_early"] == round(2 / 3, 3)
    assert out["cost_usd"] == 0.2


def test_the_estimate_counts_the_budget_and_skips_an_unknown_price() -> None:
    turns = build_script(load_spec(), 80)
    out = estimate(turns, [("nobody", "no-such-model")])
    assert out["turns"] == 80 and out["cost_usd"] == {"nobody:no-such-model": None}
    assert out["prompt_tokens"] < 80 * (3500 + 100_000) + 1  # history never past the history size


def test_the_budget_reports_what_it_cut() -> None:
    from motet.core.orchestration.context.token_budget import TokenBudgetProvider
    from motet.core.orchestration.context.types import ContextPipelineState
    from motet.core.types import Message

    messages = [Message(role="system", content="prompt", metadata={"source": "agent_system_prompt",
                                                                    "prompt_policy_protect": True})]
    messages += [Message(role="user" if n % 2 == 0 else "assistant", content="word " * 50) for n in range(10)]
    state = ContextPipelineState(messages=messages)
    motet = SimpleNamespace(conversation_id="c1", stack=SimpleNamespace(config=SimpleNamespace(history_tokens=120)))
    logger = SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)
    out = TokenBudgetProvider().apply(state, data=SimpleNamespace(max_context_tokens=None), motet=motet, logger=logger)
    assert out.context_info["token_budget_dropped"] == 8  # four whole turns go; the turn being answered stays, though alone it is over 120 tokens
    assert out.context_info["system_messages_kept"] == 1
