"""
Motet - Prompt Policy Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-04

Description:
    Unit tests for ``motet.core.agents.prompt_policy`` — assembly order for
    ``client_system_primary`` vs default ``motet_system_primary``, protected-
    prefix re-merge after budgeting, and TokenBudgetProvider protection of
    the agent's prompt under every policy, client system messages, and
    Motet's own memory and files context: a long conversation never drops
    the agent's instructions.

Dependencies:
    - pytest
    - motet.core.agents.prompt_policy
    - motet.core.orchestration.context.token_budget.TokenBudgetProvider

Usage:
    pytest tests/unit/core/agents/test_prompt_policy.py -q
"""

from types import SimpleNamespace

from motet.core.agents.prompt_policy import (
    PROMPT_POLICY_CLIENT_SYSTEM_PRIMARY,
    PROMPT_POLICY_MOTET_SYSTEM_PRIMARY,
    assemble_turn_history,
    ensure_protected_system_prefix,
    extract_protected_prefix,
    is_prompt_policy_protected,
    prompt_policy_from_agent,
)
from motet.core.orchestration.context.token_budget import TokenBudgetProvider, approx_tokens
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import AUTHORED_PROMPT_KEY, Message


def test_prompt_policy_from_agent_reads_metadata() -> None:
    agent = SimpleNamespace(metadata={"prompt_policy": "client_system_primary"})
    assert prompt_policy_from_agent(agent) == PROMPT_POLICY_CLIENT_SYSTEM_PRIMARY
    assert prompt_policy_from_agent(SimpleNamespace(metadata=None)) == PROMPT_POLICY_MOTET_SYSTEM_PRIMARY


def test_assemble_motet_system_primary_prepends_agent_system() -> None:
    inbound = [
        Message(role="system", content="client system"),
        Message(role="user", content="hi"),
    ]
    history = assemble_turn_history(inbound, "You are Motet.", PROMPT_POLICY_MOTET_SYSTEM_PRIMARY)
    assert [m.role for m in history] == ["system", "system", "user"]
    assert history[0].content == "You are Motet."
    assert history[1].content == "client system"
    # The agent's prompt is authored (tool names converted for the model);
    # the inbound system message is data.
    assert history[0].metadata.get(AUTHORED_PROMPT_KEY) is True
    assert not (history[1].metadata or {}).get(AUTHORED_PROMPT_KEY)
    # The agent's prompt is protected from the history budget; the client's
    # system message under the default policy is not.
    assert is_prompt_policy_protected(history[0])
    assert history[0].metadata.get("source") == "agent_system_prompt"
    assert not is_prompt_policy_protected(history[1])


def test_assemble_client_system_primary_keeps_client_first() -> None:
    inbound = [
        Message(role="system", content="You operate in Cursor."),
        Message(role="user", content="fix the bug"),
    ]
    appendix = "Additional capabilities from this backend (Motet): ..."
    history = assemble_turn_history(
        inbound, appendix, PROMPT_POLICY_CLIENT_SYSTEM_PRIMARY
    )
    assert [m.role for m in history] == ["system", "system", "user"]
    assert history[0].content == "You operate in Cursor."
    assert history[0].metadata.get("source") == "client_system"
    assert history[0].metadata.get("prompt_policy_protect") is True
    assert history[1].content == appendix
    assert history[1].metadata.get("source") == "agent_system_appendix"
    assert history[1].metadata.get(AUTHORED_PROMPT_KEY) is True
    assert not history[0].metadata.get(AUTHORED_PROMPT_KEY)
    assert history[2].content == "fix the bug"


def test_ensure_protected_prefix_restores_trimmed_client_system() -> None:
    full = assemble_turn_history(
        [
            Message(role="system", content="CURSOR_SYSTEM " + ("word " * 100)),
            Message(role="user", content="latest"),
        ],
        "Motet appendix",
        PROMPT_POLICY_CLIENT_SYSTEM_PRIMARY,
    )
    prefix = extract_protected_prefix(full)
    trimmed = [Message(role="user", content="latest")]
    restored = ensure_protected_system_prefix(trimmed, prefix)
    assert len(restored) == 3
    assert restored[0].content.startswith("CURSOR_SYSTEM")
    assert restored[1].content == "Motet appendix"
    assert restored[2].content == "latest"


def test_token_budget_protects_prompt_policy_system_messages() -> None:
    client_system = Message(
        role="system",
        content=" ".join(["harness"] * 4000),
        metadata={"source": "client_system", "prompt_policy_protect": True},
    )
    appendix = Message(
        role="system",
        content="Motet appendix short",
        metadata={"source": "agent_system_appendix", "prompt_policy_protect": True},
    )
    user = Message(role="user", content=" ".join(["user"] * 10))
    state = ContextPipelineState(messages=[client_system, appendix, user])
    data = SimpleNamespace(max_context_tokens=50)
    motet = SimpleNamespace(
        conversation_id="c1",
        stack=SimpleNamespace(config=SimpleNamespace(history_tokens=50)),
    )
    logger = SimpleNamespace(
        warning=lambda *a, **k: None,
        info=lambda *a, **k: None,
    )
    out = TokenBudgetProvider().apply(state, data=data, motet=motet, logger=logger)
    roles_contents = [(m.role, (m.content or "")[:20]) for m in out.messages]
    assert any(r == "system" and c.startswith("harness") for r, c in roles_contents)
    assert any(r == "system" and "appendix" in c for r, c in roles_contents)
    assert is_prompt_policy_protected(client_system)


def _budget(messages, budget: int):
    state = ContextPipelineState(messages=list(messages))
    motet = SimpleNamespace(conversation_id="c1", stack=SimpleNamespace(config=SimpleNamespace(history_tokens=budget)))
    logger = SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)
    return TokenBudgetProvider().apply(state, data=SimpleNamespace(max_context_tokens=None), motet=motet,
                                       logger=logger).messages


def _long_conversation(exchanges: int, words: int):
    inbound = []
    for n in range(exchanges):
        inbound.append(Message(role="user", content=f"q{n} " + "word " * words))
        inbound.append(Message(role="assistant", content=f"a{n} " + "word " * words))
    inbound.append(Message(role="user", content="latest question"))
    return inbound


def test_a_long_conversation_keeps_the_agents_prompt() -> None:
    """The default policy's agent prompt survives a history past the budget, ahead of the newest turns."""
    agent_prompt = "AGENT_PROMPT " + "rule " * 600
    history = assemble_turn_history(_long_conversation(30, 250), agent_prompt, PROMPT_POLICY_MOTET_SYSTEM_PRIMARY)
    out = _budget(history, 5000)
    assert out[0].role == "system" and out[0].content.startswith("AGENT_PROMPT")
    assert out[-1].content == "latest question"
    assert len(out) < len(history)  # older turns were cut, the prompt was not
    assert approx_tokens(out) <= 5000


def test_motets_memory_and_files_context_survive_the_budget() -> None:
    facts = Message(role="system", content="FACTS " + "fact " * 300, metadata={"source": "memory_recall", "cache_volatile": True})
    files = Message(role="system", content="FILES " + "file " * 300, metadata={"source": "files", "cache_volatile": True})
    history = assemble_turn_history(_long_conversation(10, 100), "prompt", PROMPT_POLICY_MOTET_SYSTEM_PRIMARY)
    history[-1:-1] = [files, facts]
    out = _budget(history, 700)
    contents = [(m.content or "")[:6] for m in out]
    assert "FACTS " in contents and "FILES " in contents and out[0].content == "prompt"
    # Only system messages are protected by source: a user message is history.
    assert not is_prompt_policy_protected(Message(role="user", content="x", metadata={"source": "files"}))


def test_the_default_policy_prompt_is_restored_once_after_prepare_context() -> None:
    history = assemble_turn_history(_long_conversation(2, 5), "You are Motet.", PROMPT_POLICY_MOTET_SYSTEM_PRIMARY)
    prefix = extract_protected_prefix(history)
    assert [m.content for m in prefix] == ["You are Motet."]
    # prepare_context returned the prompt (with its metadata): kept once, first.
    assert [m.content for m in ensure_protected_system_prefix(list(history), prefix)].count("You are Motet.") == 1
    # prepare_context dropped it: put back first.
    restored = ensure_protected_system_prefix(history[1:], prefix)
    assert restored[0].content == "You are Motet." and len(restored) == len(history)
