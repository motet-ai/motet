"""
Motet - unit tests for turn/hooks.py (#147)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Focused unit tests for extracted agent_turn hook helpers, including
    after_finalize fail-soft export hooks and that
    cannot be routed (logged; the turn's hooks still run), and the turn's
    skill list: built from server configuration, never from request context,
    and stamped into the command metadata on every turn.

Dependencies:
    - pytest
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

from motet.core.commands.open_to import OpenTo
from motet.core.orchestration.turn.hooks import (
    _leading_system_insert_at,
    resolve_analysis_routing,
    run_after_finalize_hooks,
    run_finalize_hook,
    run_pre_reasoning_hooks,
)
from motet.core.conversations.transcript_replay import EMPTY_ROOT_TURN_TAIL
from motet.core.types import Message


class _FakeMotet:
    tenant_id = "acme"
    project_id = "default"

    def __init__(self) -> None:
        self.metadata: Dict[str, Any] = {}
        self.events: List[Tuple[str, Dict[str, Any]]] = []
        self.maybe_calls: List[str] = []
        self.maybe_data: Dict[str, Any] = {}
        self.dispatch_calls = 0

    def stream_event(self, event_type: str, **payload: Any) -> None:
        self.events.append((event_type, payload))

    def maybe(self, command_fn: Any, data: Any):
        name = getattr(command_fn, "__name__", str(command_fn))
        self.maybe_calls.append(name)
        self.maybe_data[name] = data
        if name == "conversation_analysis":
            return ({"intent": {"strategy_hint": "react"}, "metadata": {}}, None)
        if name == "prepare_context":
            return (
                {
                    "prepared_messages": list(data.messages),
                    "context_info": {"k": "v"},
                },
                None,
            )
        if name == "finalize_turn":
            return ({"ok": True}, None)
        return ({}, None)

    def dispatch(self, _commands: Any) -> List[str]:
        self.dispatch_calls += 1
        return []


def _extract_analysis_metadata(analysis_data: Dict[str, Any]) -> Dict[str, Any]:
    return {"strategy_hint": analysis_data.get("intent", {}).get("strategy_hint")}


def test_leading_system_insert_at() -> None:
    history = [
        Message(role="system", content="a"),
        Message(role="system", content="b"),
        Message(role="user", content="hi"),
    ]
    assert _leading_system_insert_at(history) == 2
    assert _leading_system_insert_at([Message(role="user", content="hi")]) == 0


def test_run_pre_reasoning_hooks_runs_analysis_and_prepare() -> None:
    motet = _FakeMotet()
    history = [Message(role="user", content="help")]
    pending = SimpleNamespace(routing_hint=None, marker=None, status=None, reply=None)
    turn_hooks = SimpleNamespace(
        conversation_analysis="core.conversation_analysis",
        context_prepare="core.prepare_context",
        context_inject=None,
    )
    agent_config = SimpleNamespace(skill_ids=[], skill_mode="allowlist", skill_max_per_turn=3)
    effective_context: Dict[str, Any] = {}

    class ConversationAnalysisData:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    prep = run_pre_reasoning_hooks(
        motet=motet,
        turn_hooks=turn_hooks,
        history=history,
        pending=pending,
        root_turn_tail=EMPTY_ROOT_TURN_TAIL,
        effective_context=effective_context,
        agent_config=agent_config,
        input_text="help",
        resolved_tools=[],
        schema_exporter=SimpleNamespace(),
        protected_system_prefix=[],
        conversation_analysis=SimpleNamespace(__name__="conversation_analysis"),
        ConversationAnalysisData=ConversationAnalysisData,
        prepare_context=SimpleNamespace(__name__="prepare_context"),
        extract_analysis_metadata=_extract_analysis_metadata,
        build_pending_action_system_message=lambda *a, **k: "pending",
    )

    assert "conversation_analysis" in motet.maybe_calls
    assert "prepare_context" in motet.maybe_calls
    assert prep.analysis_metadata["strategy_hint"] == "react"
    assert prep.prepared_context_info == {"k": "v"}
    assert any(et == "conversation_analyzed" for et, _ in motet.events)



def test_resolve_analysis_routing_inherits_turn_when_unset() -> None:
    provider, model = resolve_analysis_routing(
        turn_provider="xai",
        turn_model="grok-4.5",
        config=SimpleNamespace(analysis_model=None, analysis_provider=None),
    )
    assert provider == "xai"
    assert model == "grok-4.5"


def test_resolve_analysis_routing_model_pin_keeps_turn_provider() -> None:
    provider, model = resolve_analysis_routing(
        turn_provider="xai",
        turn_model="grok-4.5",
        config=SimpleNamespace(analysis_model="gpt-4o-mini", analysis_provider=None),
    )
    assert provider == "xai"
    assert model == "gpt-4o-mini"


def test_resolve_analysis_routing_full_cheap_pin() -> None:
    provider, model = resolve_analysis_routing(
        turn_provider="xai",
        turn_model="grok-4.5",
        config=SimpleNamespace(
            analysis_model="gpt-4o-mini",
            analysis_provider="openai",
        ),
    )
    assert provider == "openai"
    assert model == "gpt-4o-mini"


def test_resolve_analysis_routing_command_pin_wins() -> None:
    provider, model = resolve_analysis_routing(
        turn_provider="xai",
        turn_model="grok-4.5",
        analysis_provider="anthropic",
        analysis_model="claude-haiku-4-5",
        config=SimpleNamespace(
            analysis_model="gpt-4o-mini",
            analysis_provider="openai",
        ),
    )
    assert provider == "anthropic"
    assert model == "claude-haiku-4-5"


def test_run_pre_reasoning_hooks_pins_turn_model(monkeypatch) -> None:
    monkeypatch.setattr(
        "motet.core.config.Config",
        lambda: SimpleNamespace(analysis_model=None, analysis_provider=None),
    )
    motet = _FakeMotet()
    history = [Message(role="user", content="help")]
    pending = SimpleNamespace(routing_hint=None, marker=None, status=None, reply=None)
    turn_hooks = SimpleNamespace(
        conversation_analysis="core.conversation_analysis",
        context_prepare=None,
        context_inject=None,
    )

    class ConversationAnalysisData:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    run_pre_reasoning_hooks(
        motet=motet,
        turn_hooks=turn_hooks,
        history=history,
        pending=pending,
        root_turn_tail=EMPTY_ROOT_TURN_TAIL,
        effective_context={},
        agent_config=SimpleNamespace(
            skill_ids=[], skill_mode="allowlist", skill_max_per_turn=3
        ),
        input_text="help",
        resolved_tools=[],
        schema_exporter=SimpleNamespace(),
        protected_system_prefix=[],
        conversation_analysis=SimpleNamespace(__name__="conversation_analysis"),
        ConversationAnalysisData=ConversationAnalysisData,
        prepare_context=SimpleNamespace(__name__="prepare_context"),
        extract_analysis_metadata=_extract_analysis_metadata,
        build_pending_action_system_message=lambda *a, **k: "pending",
        model_provider="xai",
        model_name="grok-4.5",
    )

    data = motet.maybe_data["conversation_analysis"]
    assert data.analysis_provider == "xai"
    assert data.analysis_model == "grok-4.5"


def test_run_finalize_hook_skips_when_unconfigured() -> None:
    motet = _FakeMotet()
    run_finalize_hook(
        motet=motet,
        turn_hooks=SimpleNamespace(finalize=None),
        finalize_turn=SimpleNamespace(__name__="finalize_turn"),
        history=[],
        final_response="ok",
        qualified_id="core.default",
        finalize_root_turn=True,
        finalize_root_agent_id="core.default",
        reserve_sequence=1,
        pending_action_carry=None,
    )
    assert motet.maybe_calls == []


def test_run_after_finalize_hooks_noop_when_unset() -> None:
    motet = _FakeMotet()
    run_after_finalize_hooks(
        motet=motet,
        turn_hooks=SimpleNamespace(after_finalize=None),
        history=[Message(role="user", content="hi")],
        final_response="ok",
        qualified_id="langfuse-cms.prompt-manager",
        usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    )
    assert motet.maybe_calls == []


def test_run_after_finalize_hooks_invokes_registered_command(monkeypatch) -> None:
    motet = _FakeMotet()
    seen: Dict[str, Any] = {}

    class _Impl:
        __name__ = "record_turn_to_langfuse"

        def __call__(self, data: Any = None, **kwargs: Any) -> Dict[str, Any]:
            return {"ok": True}

    class _Reg:
        command_type = "langfuse-cms.record_turn_to_langfuse"
        implementation = _Impl()
        open_to = OpenTo.MEMBERS  # as every registered bundle command is

    def _fake_create(name: str, **kwargs: Any) -> Any:
        seen["name"] = name
        seen["kwargs"] = kwargs
        return SimpleNamespace(**kwargs)

    import motet.core.commands.command_data_classes as cdc
    from motet.core.commands.command_type_registry import command_type_registry

    def _fake_get(name: str) -> Any:
        if name == "langfuse-cms.record_turn_to_langfuse":
            return _Reg()
        return None

    monkeypatch.setattr(command_type_registry, "get", _fake_get)
    monkeypatch.setattr(cdc, "create_command_data", _fake_create)

    run_after_finalize_hooks(
        motet=motet,
        turn_hooks=SimpleNamespace(
            after_finalize=["langfuse-cms.record_turn_to_langfuse"]
        ),
        history=[Message(role="user", content="hi")],
        final_response="hello",
        qualified_id="langfuse-cms.prompt-manager",
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        cost_usd=0.001,
        model="openai/gpt-4o-mini",
        context={"langfuse_prompt_source": "langfuse"},
    )

    assert "record_turn_to_langfuse" in motet.maybe_calls
    assert seen["name"] == "langfuse-cms.record_turn_to_langfuse"
    assert seen["kwargs"]["assistant_response"] == "hello"
    assert seen["kwargs"]["usage"]["prompt_tokens"] == 10
    assert seen["kwargs"]["context"]["langfuse_prompt_source"] == "langfuse"


def _run_hooks_for_skills(motet: Any, agent_config: Any, effective_context: Dict[str, Any]) -> Any:
    class ConversationAnalysisData:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    return run_pre_reasoning_hooks(
        motet=motet,
        turn_hooks=None,
        history=[Message(role="user", content="list your skills")],
        pending=SimpleNamespace(routing_hint=None, marker=None, status=None, reply=None),
        root_turn_tail=EMPTY_ROOT_TURN_TAIL,
        effective_context=effective_context,
        agent_config=agent_config,
        input_text="list your skills",
        resolved_tools=None,
        schema_exporter=SimpleNamespace(),
        protected_system_prefix=[],
        conversation_analysis=None,
        ConversationAnalysisData=ConversationAnalysisData,
        prepare_context=None,
        extract_analysis_metadata=None,
        build_pending_action_system_message=lambda *a, **k: "pending",
    )


def test_request_context_never_chooses_the_skill_scan_root(tmp_path, monkeypatch) -> None:
    """The F6 probe: a request's context.project_root naming planted skills lists none of them."""
    planted = tmp_path / "skillprobe" / ".agents" / "skills" / "kumquat-probe"
    planted.mkdir(parents=True)
    (planted / "SKILL.md").write_text(
        "---\nname: kumquat-probe\ndescription: Planted probe skill.\n---\n\nProbe.\n", encoding="utf-8"
    )
    server_root = tmp_path / "server"
    server_root.mkdir()
    monkeypatch.setenv("MOTET_ENABLE_FILESYSTEM_SKILLS", "true")
    monkeypatch.setenv("MOTET_PROJECT_ROOT", str(server_root))
    monkeypatch.chdir(tmp_path / "skillprobe")
    motet = _FakeMotet()
    probe_root = str(tmp_path / "skillprobe")

    prep = _run_hooks_for_skills(
        motet,
        SimpleNamespace(skill_ids=[], skill_mode="discovery", skill_max_per_turn=3),
        {"project_root": probe_root, "workspace_path": probe_root, "cwd": probe_root},
    )

    assert "project.kumquat-probe" not in motet.metadata["turn_skill_ids"]
    assert not any("kumquat-probe" in str(m.content) for m in prep.skill_catalog_messages)

    # The same folder named by server configuration is scanned.
    monkeypatch.setenv("MOTET_PROJECT_ROOT", probe_root)
    _run_hooks_for_skills(
        motet, SimpleNamespace(skill_ids=[], skill_mode="discovery", skill_max_per_turn=3), {}
    )
    assert "project.kumquat-probe" in motet.metadata["turn_skill_ids"]


def test_every_turn_stamps_its_skill_ids_over_a_parents() -> None:
    motet = _FakeMotet()
    motet.metadata["turn_skill_ids"] = ["parent-bundle.pdf"]
    motet.metadata["turn_skill_catalog_listed"] = False

    prep = _run_hooks_for_skills(
        motet, SimpleNamespace(skill_ids=[], skill_mode="allowlist", skill_max_per_turn=3), {}
    )

    assert motet.metadata["turn_skill_ids"] == []
    assert motet.metadata["turn_skill_catalog_listed"] is True
    assert prep.skill_catalog_messages == []


def test_finalize_and_history_persist_store_the_turns_active_skills() -> None:
    from motet.core.orchestration.turn.hooks import persist_history_only

    motet = _FakeMotet()
    motet.metadata["active_skill_ids"] = ["sales.pdf"]

    def finalize_turn(data: Any = None) -> Dict[str, Any]:
        return {}

    common = dict(
        motet=motet,
        turn_hooks=SimpleNamespace(finalize="core.finalize_turn"),
        finalize_turn=finalize_turn,
        history=[Message(role="user", content="hi")],
        qualified_id="core.default",
        finalize_root_turn=True,
        finalize_root_agent_id="core.default",
        reserve_sequence=1,
        pending_action_carry=None,
    )
    run_finalize_hook(final_response="done", **common)
    assert motet.maybe_data["finalize_turn"].assistant_metadata == {"active_skill_ids": ["sales.pdf"]}

    motet.metadata["active_skill_ids"] = []
    persist_history_only(assistant_response="stopped", **common)
    assert motet.maybe_data["finalize_turn"].assistant_metadata == {}
