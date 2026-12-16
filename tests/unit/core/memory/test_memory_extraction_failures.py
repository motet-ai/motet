"""
Motet - Memory extraction and summaries: failures are never silent (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    On dev-ovh the extraction model's provider refused every call (no
    credit) and ``core.memory_extract`` completed with no log line at all.
    These tests pin what a quiet extraction leaves behind:

    - a failed model call is ``outcome: "model_failed"`` with the
      provider's code, message and ``retryable``, nothing written, one
      ``memory_extraction_failed`` error line (tenant, conversation,
      model, code, message) and one ``memory_extraction_done`` line;
    - every other return (``no_user_text``, ``refused``, ``malformed``,
      ``nothing``, ``stored``) logs ``memory_extraction_done`` with its
      outcome; a failed write logs ``memory_extraction_failed`` and raises;
    - summaries do the same (``work="summary"``, ``memory_summary_done``);
    - the command completes with ``model_failed`` rather than failing, and
      counts the failure toward the organization's extraction health:
      three in a row read as ``failing`` and log
      ``memory_extraction_failing`` once; an answer ends the streak.

Dependencies:
    - tests.unit.core.memory.test_memory_recall_experience: the stack stand-in (_World)
    - motet.core.memory.extraction, summaries, extraction_health
    - motet.core.commands.builtin.memory_extraction: extract_turn
    - motet.core.models.adapters.provider_errors: ProviderError

Usage:
    pytest tests/unit/core/memory/test_memory_extraction_failures.py -q

Notes:
    - The model is a stand-in that raises what ``motet.do(model_inference)``
      raises: a ``CommandExecutionError`` whose details are a
      ``ProviderError``'s fields.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from motet.core.commands.command_data_classes import MemoryExtractData
from motet.core.commands.response_models import CommandExecutionError
from motet.core.memory import extraction as ex
from motet.core.memory import extraction_health as health
from motet.core.memory import summaries as sm
from motet.core.memory.policy import resolve
from motet.core.models.adapters.provider_errors import ProviderError, ProviderErrorCode
from motet.core.types import Message
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.conversation_turns import chat_turns
from tests.unit.core.memory.test_memory_recall_experience import TENANT, _World

CHAT_POLICY = resolve(None, project_id="default", agent_id="core.default", agent_extraction_default=True)
MODEL = "anthropic:claude-haiku-5-5"
CREDIT_TEXT = "Your credit balance is too low to access the Anthropic API."


@pytest.fixture
def world() -> _World:
    return _World()


def _billing() -> ProviderError:
    return ProviderError(provider="anthropic", code=ProviderErrorCode.BILLING, message=CREDIT_TEXT,
                         status_code=400, provider_error_type="invalid_request_error", request_id="req_1")


def _failing_model(exc: Optional[BaseException] = None):
    """What ``motet.do(model_inference, ...)`` raises when the provider refused the call."""
    error = exc or _billing()

    def call(messages: List[Message], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
        if isinstance(error, ProviderError):
            raise CommandExecutionError("ProviderError", str(error), error.details(), error.retryable,
                                        "core.model_inference", "cmd-m")
        raise error

    return call


def _answer(ops: List[Dict[str, Any]], finish_reason: str = "stop"):
    def call(messages: List[Message], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
        return json.dumps({"operations": ops}), finish_reason, 0.0002
    return call


def _turn(user: str = "I moved to Porto last month.", conv: str = "conv-a") -> ex.TurnInput:
    return ex.TurnInput(user_texts=[user], turn_id="turn-1", conversation_id=conv)


def _events(logs: List[Dict[str, Any]], name: str) -> List[Dict[str, Any]]:
    return [entry for entry in logs if entry.get("event") == name]


# --- run_extraction --------------------------------------------------------------


def test_a_failed_model_call_is_model_failed_with_the_providers_code_and_an_error_line(world: _World) -> None:
    ctx = world.context("conv-a")
    with capture_logs() as logs:
        report = ex.run_extraction(world.manager, ctx, _turn(), CHAT_POLICY, call_model=_failing_model(),
                                   model=MODEL)

    assert report.outcome == "model_failed"
    assert report.error_code == "provider_billing" and report.retryable is False
    assert CREDIT_TEXT in report.error
    assert report.written == [] and world.manager.list_facts(motet_context=ctx) == []
    [failed] = _events(logs, "memory_extraction_failed")
    assert failed["log_level"] == "error"
    assert failed["tenant_id"] == TENANT and failed["conversation_id"] == "conv-a" and failed["model"] == MODEL
    assert failed["error_code"] == "provider_billing" and CREDIT_TEXT in failed["error"]
    assert failed["stage"] == "model" and failed["work"] == "extract"
    [done] = _events(logs, "memory_extraction_done")
    assert done["outcome"] == "model_failed" and done["error_code"] == "provider_billing"
    assert report.as_dict()["error_code"] == "provider_billing"


def test_a_retryable_failure_says_so(world: _World) -> None:
    limited = ProviderError(provider="anthropic", code=ProviderErrorCode.RATE_LIMITED, message="slow down",
                            status_code=429)
    report = ex.run_extraction(world.manager, world.context("conv-a"), _turn(), CHAT_POLICY,
                               call_model=_failing_model(limited))
    assert report.outcome == "model_failed" and report.error_code == "provider_rate_limited"
    assert report.retryable is True


def test_any_other_model_failure_is_still_reported(world: _World) -> None:
    with capture_logs() as logs:
        report = ex.run_extraction(world.manager, world.context("conv-a"), _turn(), CHAT_POLICY,
                                   call_model=_failing_model(RuntimeError("portal closed")))
    assert report.outcome == "model_failed" and report.error_code == "model_call_failed"
    assert report.error == "portal closed"
    assert len(_events(logs, "memory_extraction_failed")) == 1


@pytest.mark.parametrize(
    ("user", "call", "outcome"),
    [
        ("   ", _answer([]), "no_user_text"),
        ("I moved to Porto.", _answer([], finish_reason="refusal"), "refused"),
        ("I moved to Porto.", lambda m, c: ("not json", "stop", 0.0), "malformed"),
        ("I moved to Porto.", _answer([]), "nothing"),
        ("I moved to Porto.", _answer([{
            "op": "ADD", "kind": "profile", "subject": "home city", "text": "You live in Porto.",
            "source": "user_stated", "evidence_span": "I moved to Porto", "confidence": 0.95, "target": "",
            "sensitive": "none"}]), "stored"),
    ],
)
def test_every_return_logs_one_done_line_with_its_outcome(world: _World, user: str, call: Any,
                                                          outcome: str) -> None:
    with capture_logs() as logs:
        report = ex.run_extraction(world.manager, world.context("conv-a"), _turn(user), CHAT_POLICY,
                                   call_model=call, model=MODEL)

    assert report.outcome == outcome
    [done] = _events(logs, "memory_extraction_done")
    assert done["outcome"] == outcome and done["model"] == MODEL
    assert done["tenant_id"] == TENANT and done["conversation_id"] == "conv-a"
    assert _events(logs, "memory_extraction_failed") == []


def test_a_failed_write_logs_and_raises(world: _World) -> None:
    call = _answer([{"op": "ADD", "kind": "profile", "subject": "home city", "text": "You live in Porto.",
                     "source": "user_stated", "evidence_span": "I moved to Porto", "confidence": 0.95,
                     "target": "", "sensitive": "none"}])
    with capture_logs() as logs, patch.object(world.manager, "store_memory", side_effect=RuntimeError("store down")), \
            pytest.raises(RuntimeError, match="store down"):
        ex.run_extraction(world.manager, world.context("conv-a"), _turn(), CHAT_POLICY, call_model=call)

    [failed] = _events(logs, "memory_extraction_failed")
    assert failed["stage"] == "write" and failed["error"] == "store down"


# --- summaries ----------------------------------------------------------------------


def test_a_summary_whose_model_call_fails_is_model_failed_and_logged(world: _World) -> None:
    ctx = world.context("conv-a")
    history = chat_turns("Plan a weekend in Porto", "Book the train as well", reply="Sure")
    with capture_logs() as logs:
        report = sm.run_summary(world.manager, ctx, "conv-a", history, call_model=_failing_model(), model=MODEL)

    assert report.outcome == "model_failed" and report.error_code == "provider_billing"
    assert report.retryable is False and CREDIT_TEXT in report.error
    [failed] = _events(logs, "memory_extraction_failed")
    assert failed["work"] == "summary" and failed["conversation_id"] == "conv-a" and failed["model"] == MODEL
    [done] = _events(logs, "memory_summary_done")
    assert done["outcome"] == "model_failed"


def test_an_empty_conversation_still_logs_its_outcome(world: _World) -> None:
    with capture_logs() as logs:
        report = sm.run_summary(world.manager, world.context("conv-a"), "conv-a", [], call_model=_failing_model())
    assert report.outcome == "empty_conversation"
    assert [e["outcome"] for e in _events(logs, "memory_summary_done")] == ["empty_conversation"]


# --- the command and the organization's extraction health ------------------------------


def _run_command(world: _World, redis: MemoryRedis, call: Any) -> Dict[str, Any]:
    from motet.core.commands.builtin import memory_extraction as cmd

    ctx = world.context("conv-a")
    ctx.task_id = "turn-1"
    data = MemoryExtractData(user_texts=["I moved to Porto last month."], turn_id="turn-1", agent_id="core.default")
    with patch.object(cmd, "_policy", return_value=CHAT_POLICY), \
            patch.object(cmd, "_gate", return_value=None), \
            patch.object(cmd, "_manager", return_value=world.manager), \
            patch.object(health, "_redis", return_value=redis):
        return cmd.extract_turn(ctx, data, call_model=call)


def test_the_command_completes_with_model_failed_and_counts_the_failure(world: _World) -> None:
    redis = MemoryRedis()

    out = _run_command(world, redis, _failing_model())

    assert out["outcome"] == "model_failed" and out["error_code"] == "provider_billing"
    assert out["retryable"] is False and CREDIT_TEXT in out["error"]
    assert out["model"].startswith(CHAT_POLICY.extraction_model.provider + ":")
    assert out["consecutive_failures"] == 1
    state = health.extraction_health(TENANT, redis=redis)
    assert state["consecutive_failures"] == 1 and state["last_error_code"] == "provider_billing"
    assert state["failing"] is False
    # Only the code is kept, never the provider's message.
    assert CREDIT_TEXT not in json.dumps(redis.hgetall(health.health_key(TENANT)))


def test_three_failures_in_a_row_read_as_failing_and_an_answer_ends_the_streak(world: _World) -> None:
    redis = MemoryRedis()

    with capture_logs() as logs:
        for _ in range(health.FAILING_AFTER + 1):
            _run_command(world, redis, _failing_model())

    state = health.extraction_health(TENANT, redis=redis)
    assert state["failing"] is True and state["consecutive_failures"] == health.FAILING_AFTER + 1
    assert state["failures_total"] == health.FAILING_AFTER + 1
    assert len(_events(logs, "memory_extraction_failing")) == 1

    _run_command(world, redis, _answer([], finish_reason="refusal"))  # a refusal is an answer
    state = health.extraction_health(TENANT, redis=redis)
    assert state["consecutive_failures"] == 0 and state["failing"] is False
    assert state["last_success_at"] is not None and state["failures_total"] == health.FAILING_AFTER + 1


def test_health_that_cannot_be_recorded_never_fails_the_command(world: _World) -> None:
    class Down(MemoryRedis):
        def pipeline(self, transaction: bool = True) -> Any:
            raise ConnectionError("valkey down")

    with capture_logs() as logs:
        out = _run_command(world, Down(), _failing_model())

    assert out["outcome"] == "model_failed" and "consecutive_failures" not in out
    assert len(_events(logs, "memory_extraction_health_not_recorded")) == 1


def test_an_organization_without_a_record_reads_healthy() -> None:
    state = health.extraction_health("nobody", redis=MemoryRedis())
    assert state == {"consecutive_failures": 0, "failures_total": 0, "last_failure_at": None,
                     "last_error_code": None, "last_success_at": None, "failing": False}
