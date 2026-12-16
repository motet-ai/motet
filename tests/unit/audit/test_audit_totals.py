"""
Motet - Command audit totals tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The fleet's model and tool call totals on ``/metrics`` come from the
    command audit record as the ingest writes it. A model call is counted
    under the provider and model it resolved, a tool call under its group
    (a core tool by name, an MCP server, a bundle, workflows); only calls
    that ended (completed, failed) count, a failed one as an error too. The
    totals render as Prometheus counters and histograms that Prometheus's
    own parser reads. The totals key is in a key family of the platform's
    Valkey (a hosted stack refuses an unclassified key). In an ingest pass against a real Valkey, a batch's
    totals are added once, after its entries are acknowledged, in one write
    for the pass; a batch the database refused adds nothing.

Dependencies:
    - pytest; prometheus_client's text parser
    - motet.core.audit.totals, motet.core.audit.ingest
    - the Valkey the unit tests use (``MOTET_REDIS_URL``) for the ingest pass

Usage:
    pytest tests/unit/audit/test_audit_totals.py -q

Notes:
    - The pass test uses a totals key and a tenant id of its own and deletes them.
"""

from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List

import pytest

from motet.core.audit import ingest, totals
from motet.core.audit.events import audit_stream_key, dispatched_event


def _row(command_type: str, status: str, ms: Any = 1200, **extra: Any) -> Dict[str, Any]:
    return {"command_type": command_type, "status": status, "duration_ms": ms, **extra}


def test_tool_groups_stay_few_whatever_the_number_of_tools() -> None:
    assert totals.tool_group("mcp.github.list_issues") == "mcp.github"
    assert totals.tool_group("mcp.acme_crm.find_account") == "mcp.acme_crm"
    assert totals.tool_group("core.web_search") == "core.web_search"
    assert totals.tool_group("roundtable.summarize") == "roundtable"
    assert totals.tool_group("workflow_web_research") == "workflow"


def test_only_calls_that_ended_are_counted_and_a_failure_is_an_error() -> None:
    model = {"model_provider": "anthropic", "model_name": "claude-haiku-5-5"}
    rows = [
        _row("core.model_stream", "completed", 800, **model),
        _row("core.model_stream", "failed", 31000, error_class="ProviderError", **model),
        _row("core.model_inference", "started", None, **model),        # not ended
        _row("core.model_stream", "suspended", 50, **model),           # a slice, not a call
        _row("core.model_stream", "cancelled", 50, **model),           # stopped, not an error
        _row("core.tool_execution", "completed", 90, tool_name="mcp.github.list_issues"),
        _row("core.tool_execution", "completed", None, tool_name="mcp.github.get_issue"),  # no time: counted, not timed
        _row("core.tool_execution", "failed", 400, tool_name="core.http_get"),
        _row("core.agent_turn", "completed", 5000, **model),           # a turn names its model, it is not a model call
        _row("core.tool_execution", "completed", 10),                  # no tool named
    ]
    assert totals.fold(rows) == {
        "model|anthropic|claude-haiku-5-5|calls": 2,
        "model|anthropic|claude-haiku-5-5|errors": 1,
        "model|anthropic|claude-haiku-5-5|ms": 31800,
        "model|anthropic|claude-haiku-5-5|timed": 2,
        "model|anthropic|claude-haiku-5-5|b1": 1,
        "model|anthropic|claude-haiku-5-5|b60": 1,
        "tool|mcp.github|calls": 2,
        "tool|mcp.github|ms": 90,
        "tool|mcp.github|timed": 1,
        "tool|mcp.github|b0.1": 1,
        "tool|core.http_get|calls": 1,
        "tool|core.http_get|errors": 1,
        "tool|core.http_get|ms": 400,
        "tool|core.http_get|timed": 1,
        "tool|core.http_get|b0.5": 1,
    }
    assert totals.fold([_row("core.model_stream", "completed", 400_000, model_provider="openai",
                             model_name="a|b")]) == {"model|openai|a_b|calls": 1, "model|openai|a_b|ms": 400_000,
                                                     "model|openai|a_b|timed": 1, "model|openai|a_b|binf": 1}


class _Hash:
    def __init__(self, fields: Dict[str, int]) -> None:
        self.fields = fields

    def hgetall(self, _key: str) -> Dict[str, str]:
        return {k: str(v) for k, v in self.fields.items()}


def test_the_totals_render_as_prometheus_counters_and_histograms() -> None:
    from prometheus_client.parser import text_string_to_metric_families

    fields: Dict[str, Any] = {**totals.fold([
        _row("core.model_stream", "completed", 800, model_provider="anthropic", model_name="claude-haiku-5-5"),
        _row("core.model_stream", "failed", 2000, model_provider="anthropic", model_name="claude-haiku-5-5"),
        _row("core.tool_execution", "completed", 90, tool_name='mcp.we"ird.tool'),
    ]), "model|junk": 3, "other|x|calls": 1, "tool|core.http_get|calls": "x"}
    text = totals.metrics_lines(_Hash(fields))  # fields of another shape are skipped
    families = {f.name: f for f in text_string_to_metric_families(text)}
    # Every sample belongs to its declared family (the parser files a stray sample as an untyped family of its own).
    assert {(f.name, f.type) for f in families.values()} == {
        ("motet_model_calls", "counter"), ("motet_model_call_errors", "counter"),
        ("motet_model_call_duration_seconds", "histogram"), ("motet_tool_calls", "counter"),
        ("motet_tool_call_errors", "counter"), ("motet_tool_call_duration_seconds", "histogram")}
    samples = {(s.name, tuple(sorted(s.labels.items()))): s.value
               for family in families.values() for s in family.samples}
    haiku = (("model", "claude-haiku-5-5"), ("provider", "anthropic"))

    def bucket(le: str) -> Any:
        return ("motet_model_call_duration_seconds_bucket", tuple(sorted(haiku + (("le", le),))))

    assert samples[("motet_model_calls_total", haiku)] == 2
    assert samples[("motet_model_call_errors_total", haiku)] == 1
    assert samples[bucket("0.5")] == 0 and samples[bucket("1")] == 1
    assert samples[bucket("2.5")] == 2  # cumulative
    assert samples[bucket("+Inf")] == 2
    assert samples[("motet_model_call_duration_seconds_sum", haiku)] == 2.8
    assert samples[("motet_model_call_duration_seconds_count", haiku)] == 2
    assert samples[("motet_tool_calls_total", (("tool", 'mcp.we"ird'),))] == 1
    assert samples[("motet_tool_call_errors_total", (("tool", 'mcp.we"ird'),))] == 0
    # An empty hash still declares the families, and parses.
    assert {f.name for f in text_string_to_metric_families(totals.metrics_lines(_Hash({})))} >= {
        "motet_model_calls", "motet_tool_calls"}


def test_a_failed_write_is_logged_and_the_pass_goes_on() -> None:
    from structlog.testing import capture_logs

    class _Broken:
        def pipeline(self, transaction: bool = True) -> Any:
            raise ConnectionError("valkey gone")

    with capture_logs() as logs:
        totals.add(_Broken(), {"tool|core.http_get|calls": 1})
        totals.add(_Broken(), {})  # nothing to add: no write, no log
    assert [(e["event"], e["log_level"], e["fields"]) for e in logs] == [("audit_totals_write_failed", "warning", 1)]


def test_the_audit_keys_are_in_a_family_of_the_platform_plane() -> None:
    """A hosted stack refuses a key no inventory family covers; the unit tests' Valkey does not check."""
    from motet.core.valkey_gateway.planes import PLATFORM_PLANE, plane_of

    assert plane_of(totals.TOTALS_KEY) == PLATFORM_PLANE
    assert plane_of(ingest.PASSES_KEY) == PLATFORM_PLANE


# --- a pass against a real Valkey ---------------------------------------------------------------


class _Conn:
    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield

    def __enter__(self) -> "_Conn":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def valkey(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    import redis

    client = redis.Redis.from_url(os.environ.get("MOTET_REDIS_URL") or "redis://localhost:6379/15",
                                  decode_responses=True, socket_connect_timeout=1)
    try:
        client.ping()
    except redis.ConnectionError:
        pytest.skip("no Valkey to run the pass on")
    tenant = f"tt{uuid.uuid4().hex[:10]}"
    monkeypatch.setattr(totals, "TOTALS_KEY", f"{tenant}:totals")
    monkeypatch.setattr(ingest, "PASSES_KEY", f"{tenant}:passes")
    monkeypatch.setenv("MOTET_AUDIT_DATABASE_URL", "postgresql://unit")
    monkeypatch.setattr("motet.core.records.changed.records_changed", lambda *a, **k: None)
    client.tenant = tenant  # type: ignore[attr-defined]
    try:
        yield client
    finally:
        keys = list(client.scan_iter(match=f"{tenant}:*"))
        if keys:
            client.delete(*keys)
        client.close()


def _final(tenant: str, command_id: str, status: str, ms: int) -> Dict[str, str]:
    fields = dispatched_event({"command_id": command_id, "command_type": "core.model_stream", "tenant_id": tenant,
                               "principal_id": "user-1", "created_at": "2026-12-11T12:00:00"}, queue_name="worker.w1")
    return {**fields, "event": status, "duration_ms": str(ms), "model_provider": "anthropic",
            "model_name": "claude-haiku-5-5"}


def test_a_pass_adds_what_it_acknowledged_once_and_a_refused_batch_nothing(valkey: Any,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = valkey.tenant
    refuse = {"on": True}
    written: List[str] = []

    def _write(_conn: Any, rows: List[Dict[str, Any]]) -> int:
        if refuse["on"]:
            raise RuntimeError("database unavailable")
        written.extend(r["command_id"] for r in rows)
        return len(rows)

    audit = ingest.StreamSpec("audit", audit_stream_key, ingest._audit_row, _write)
    monkeypatch.setattr(ingest, "AUDIT", audit)
    key = audit_stream_key(tenant)
    valkey.xadd(key, _final(tenant, "m-1", "completed", 700))
    valkey.xadd(key, _final(tenant, "m-2", "failed", 3000))

    def _pass() -> Dict[str, Any]:
        return ingest.ingest_once(redis=valkey, connect=lambda *a, **k: _Conn(), tenants=[tenant], consumer="p",
                                  streams=(audit,), housekeeping=False)

    report = _pass()
    assert report["failed"] and not valkey.exists(totals.TOTALS_KEY)  # refused: kept pending, nothing counted
    refuse["on"] = False
    _pass()
    assert written == ["m-1", "m-2"] and valkey.xlen(key) == 0
    stored = valkey.hgetall(totals.TOTALS_KEY)
    prefix = "model|anthropic|claude-haiku-5-5"
    assert {k: int(v) for k, v in stored.items()} == {
        f"{prefix}|calls": 2, f"{prefix}|errors": 1, f"{prefix}|ms": 3700, f"{prefix}|timed": 2,
        f"{prefix}|b1": 1, f"{prefix}|b5": 1}
    _pass()  # nothing new: nothing added
    assert int(valkey.hget(totals.TOTALS_KEY, f"{prefix}|calls")) == 2
    valkey.xadd(key, _final(tenant, "m-3", "completed", 100))
    _pass()
    assert int(valkey.hget(totals.TOTALS_KEY, f"{prefix}|calls")) == 3
    assert "motet_model_calls_total" in totals.metrics_lines(valkey)
