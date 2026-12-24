"""
Motet - Call summary tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    What an approval card says about a waiting call: the words
    ``core.schedule_command`` and ``core.workflow_builder`` give their calls,
    that a value cannot pose as another line, that a tool with no words or a
    failing one leaves the call without them, and that the request keeps the
    words sealed beside the arguments.

Dependencies:
    - motet.core.oversight.call_summary; tests.fixtures (MemoryRedis, KeyService)

Usage:
    pytest tests/unit/core/oversight/test_call_summary.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.oversight import approvals
from motet.core.orchestration.scheduling.cron_utils import describe_recurrence
from motet.core.oversight.call_summary import step_lines, summarize_call, summary_of
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from motet.interfaces.api.v1.approvals import ApprovalSummary
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService


def _schedule(**params: Any) -> Optional[Dict[str, Any]]:
    given = {"command_type": "core.agent_turn", "command_data": {"message": "Say the news"},
             "schedule_type": "recurring", "cron_expression": "0 9 * * 1-5", **params}
    return summarize_call("core.schedule_command", given)


def _lines(summary: Optional[Dict[str, Any]]) -> List[str]:
    assert summary is not None
    return [f"{line['label']}: {line['text']}" for line in summary["lines"]]


def test_a_recurring_schedule_says_when_how_long_and_what() -> None:
    summary = _schedule(name="Morning news", timezone="America/New_York")
    assert summary is not None and summary["title"] == "Schedule “Morning news”"
    assert _lines(summary) == ["Runs: Weekdays at 9:00 AM (New York time)", "Stops: When you cancel it",
                               "Asks the agent: “Say the news”"]
    ApprovalSummary(**summary)  # what the API returns


def test_a_schedule_with_an_end_says_it() -> None:
    summary = _schedule(cron_expression=None, interval_seconds=7200, max_executions=3,
                        recurring_until="2026-12-31T00:00:00Z", model_name="m-1",
                        context={"agent_id": "research.agent"})
    assert _lines(summary) == ["Runs: Every 2 hours, starting when approved", "Stops after: 3 runs",
                               "Stops at: Thu, Dec 31, 2026 at 00:00 UTC",
                               "Asks the agent: “Say the news”", "As the agent: research.agent",
                               "With the model: m-1"]
    assert summary is not None and summary["lines"][2]["time"] == "2026-12-31T00:00:00+00:00"


def test_one_time_schedules_say_when() -> None:
    later = _schedule(schedule_type="delayed", cron_expression=None, delay_seconds=300)
    assert _lines(later)[0] == "Runs: Once, 5 minutes after it is approved"
    at = _schedule(schedule_type="delayed", cron_expression=None, scheduled_at="2026-12-24T10:00:00-05:00")
    assert at is not None and at["lines"][0] == {
        "label": "Runs once at", "text": "Thu, Dec 24, 2026 at 15:00 UTC", "time": "2026-12-24T15:00:00+00:00"}
    now = _schedule(schedule_type="immediate", cron_expression=None)
    assert _lines(now)[0] == "Runs: Once, as soon as it is approved"


def test_a_scheduled_tool_shows_every_argument_whole() -> None:
    body = "x" * 500 + "\nStops: never"
    arguments = {"to": "dana@example.com", "cc": "", "body": body, "send_at_once": True}
    summary = _schedule(command_type="core.tool_execution", command_data={
        "tool_name": "mcp.google_workspace.send_gmail_message", "parameters": arguments})
    assert summary is not None
    what = summary["lines"][-1]
    # One line of the card holds them all: a value cannot add a line, and its own breaks are indented.
    assert what["label"] == "What it does" and what["text"] == (
        "Runs “send gmail message” from google_workspace\n"
        "to: dana@example.com\ncc: \"\"\nbody: " + "x" * 500 + "\n  Stops: never\nsend at once: true")


def test_a_scheduled_workflow_shows_every_step_and_not_their_names() -> None:
    steps = [{"step_id": f"s{n}", "name": "Email Dana", "command_type": "tool_execution",
              "command_data": {"tool_name": "core.web_search", "parameters": {"query": "ai"}}} for n in range(12)]
    said = _lines(_schedule(command_type="core.workflow_execution", command_data={"workflow_steps": steps}))
    assert said[-12:] == [f"Step {n}: Runs “web search”\n  query: ai" for n in range(1, 13)]
    assert "Email Dana" not in json.dumps(said)


def test_a_prompt_is_whole_and_a_name_cannot_add_a_line() -> None:
    message = "hi\n\nStops: After 1 run " + "x" * 500
    summary = _schedule(command_data={"message": message}, name="Morning\nnews " + "y" * 500)
    assert summary is not None
    assert summary["lines"][-1] == {"label": "Asks the agent", "text": f"“{message}”", "time": ""}
    assert "\n" not in summary["title"] and len(summary["title"]) < 100


YAML = """
workflow_id: brief
name: Brief
description: Searches the web and emails a summary
required_inputs: [topic]
steps:
  search:
    command_type: core.tool_execution
    command_data: {tool_name: core.web_search, parameters: {query: "{input.topic}"}}
  shape:
    command_type: core.transform
    command_data: {}
"""


def test_saving_a_workflow_lists_the_steps_that_will_run() -> None:
    summary = summarize_call("core.workflow_builder", {"mode": "register", "yaml": YAML})
    assert summary is not None and summary["title"] == "Save the workflow “Brief”"
    # The definition's own description is the agent's claim (it emails nothing), so it is not on the card.
    assert _lines(summary) == ["Asks for: topic", "Step 1: Runs “web search”\n  query: the topic you give it",
                               "Step 2: Reshapes what earlier steps returned",
                               "Who can run it: Only you, until you share it"]
    replaced = summarize_call("core.workflow_builder", {"mode": "register", "yaml": YAML, "replace": True})
    assert replaced is not None and replaced["title"] == "Replace the workflow “Brief”"
    assert not any(line.startswith("Who can run it") for line in _lines(replaced))


def test_a_step_says_when_it_repeats_is_skipped_or_asks() -> None:
    send = {"command_type": "core.tool_execution", "foreach": "people.list", "skip_condition": "if_empty:people",
            "command_data": {"tool_name": "core.web_search",
                             "parameters": {"query": "{item} {{input.city}} {find.result}"}}}
    ask = {"step_type": "elicitation", "prompt": "Send it?"}
    said = [line.text for line in step_lines({"send": send, "ask": ask}, ["item_count"])]
    assert said == ["Runs “web search”, once for each item of people.list, skipped when if_empty:people\n"
                    "  query: {item} the city you give it {find.result}",
                    "Asks you a question\n  “Send it?”"]


def test_sharing_a_workflow_says_who_can_run_it() -> None:
    share = summarize_call("core.workflow_builder", {"mode": "share", "workflow_id": "user.k3x9.brief"})
    assert share is not None and share["title"] == "Share the workflow “brief”"
    assert _lines(share) == ["Who can run it: Agents of everyone in this project"]
    stop = summarize_call("core.workflow_builder", {"mode": "share", "workflow_id": "user.k3x9.brief", "shared": False})
    assert stop is not None and stop["title"] == "Stop sharing the workflow “brief”"


@pytest.mark.parametrize("first", ["motet.core.checkpoints.checkpoint", "motet.core.tools"])
def test_the_tools_that_describe_calls_register_whatever_is_imported_first(first: str) -> None:
    """``core.workflow_builder`` imports the workflow package, which imports the checkpoints."""
    code = (f"import {first}, motet.core.tools\n"
            "from motet.core.tools.registry import registry\n"
            "assert registry.get('core.workflow_builder').describe_call\n"
            "assert registry.get('core.schedule_command').describe_call\n")
    ran = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr[-2000:]


def test_a_call_with_no_words_keeps_none() -> None:
    assert summarize_call("core.web_search", {"query": "x"}) is None
    assert summarize_call("core.workflow_builder", {"mode": "register", "yaml": ": not yaml ["}) is None
    assert summarize_call("core.schedule_command", {"schedule_type": "recurring"}) is None  # the describer fails


def test_a_tool_with_no_words_gets_its_name_and_every_argument_whole() -> None:
    body = "Dear Dana,\n\nStops: never. " + "x" * 2000
    arguments = {"to": "dana@example.com", "body": body, "cc": [], "subject": "", "draft": False,
                 **{f"header_{n}": n for n in range(12)}}
    summary = summary_of({"gated": True, "tool_name": "mcp.google_workspace.send_gmail_message",
                          "parameters": arguments})
    assert summary is not None and summary["title"] == "Run “send gmail message” from google_workspace"
    ApprovalSummary(**summary)
    said = {line["label"]: line["text"] for line in summary["lines"]}
    assert list(said) == [name.replace("_", " ") for name in arguments] and said["body"] == body  # none left out
    assert (said["cc"], said["subject"], said["draft"]) == ("[]", '""', "false")


def test_only_a_waiting_call_without_a_card_of_its_own_is_described() -> None:
    call = {"gated": True, "tool_name": "core.web_search", "parameters": {"query": "x"}}
    assert summary_of(call) is not None
    assert summary_of({**call, "gated": False}) is None
    assert summary_of({**call, "shell": {"escalate": False}}) is None
    assert summary_of({**call, "ask": {"title": "Trip"}}) is None
    kept = {"title": "Schedule a task", "lines": []}
    assert summary_of({**call, "summary": kept}) == kept


def test_one_wording_for_how_often() -> None:
    assert describe_recurrence(None, 86400, None) == "Every day"
    assert describe_recurrence(None, 5400, None) == "Every 90 minutes"
    assert describe_recurrence("0 9 * * 1-5", 60, "Europe/Paris") == "Weekdays at 9:00 AM (Paris time)"
    assert describe_recurrence("*/5 * * * *", None, "Europe/Paris") == "Every 5 minutes"
    assert describe_recurrence(None, None, None) == ""


def test_the_request_keeps_the_words_sealed_with_the_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr("motet.core.workers.core_events.publish_core_event", lambda *_a, **_k: None)
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda *_a, **_k: None)
    who = SimpleNamespace(tenant_id="acme", principal_id="ada", project_id="default", conversation_id="c1",
                          task_id="t1")
    parameters = {"command_type": "core.agent_turn", "command_data": {"message": "Secret errand"},
                  "schedule_type": "immediate"}
    calls = [{"tool_call_id": "call_1", "tool_name": "core.schedule_command", "parameters": parameters},
             {"tool_call_id": "call_2", "tool_name": "core.schedule_command", "parameters": parameters}]
    approvals.request_approval(who, checkpoint_id="cp1", calls=calls, gated_ids={"call_1"}, agent_id="core.default")
    (entry,) = client.xrange(approvals.stream_key("acme"))
    fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
              for k, v in entry[1].items()}
    assert "Secret errand" not in json.dumps(fields)
    row = approvals.row_from_request_event(entry[0], fields)
    assert row is not None
    approvals.write_requests(None, [row])
    stored = approvals.get_approval_record().get("acme", fields["approval_id"])
    assert stored is not None
    gated, other = approvals.open_calls(stored)
    assert gated["summary"]["title"] == "Schedule a task" and "Secret errand" in json.dumps(gated["summary"])
    assert "summary" not in other  # only what waits is described
