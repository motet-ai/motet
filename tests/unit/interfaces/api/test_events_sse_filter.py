"""
Motet - Events SSE Tenant Filter Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Unit tests for GET /api/v1/events fail-closed tenant filtering (issue #233).
    Missing or mismatched data.tenant_id must not reach a subscriber. Within
    the tenant, an event goes to its person (from ``data`` or the
    publisher's ``provenance``) in its project, a project's event to that
    project, and an event naming neither to tenant admins only. A reasoning
    step a person's turn publishes reaches no colleague, and carries no text.

Dependencies:
    - pytest
    - motet.interfaces.api.v1.events

Usage:
    pytest tests/unit/interfaces/api/test_events_sse_filter.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

from motet.interfaces.api.v1.events import event_matches_caller_tenant, event_owner, event_visible_to


def test_sse_keeps_matching_tenant() -> None:
    event = {"kind": "command_started", "data": {"tenant_id": "acme"}}
    assert event_matches_caller_tenant(event, "acme") is True


def test_sse_drops_mismatched_tenant() -> None:
    event = {"kind": "command_started", "data": {"tenant_id": "other"}}
    assert event_matches_caller_tenant(event, "acme") is False


def test_sse_drops_missing_tenant() -> None:
    assert event_matches_caller_tenant({"kind": "circuit_breaker", "data": {}}, "acme") is False
    assert event_matches_caller_tenant({"kind": "circuit_breaker"}, "acme") is False
    assert event_matches_caller_tenant({"kind": "x", "data": {"tenant_id": ""}}, "acme") is False
    assert event_matches_caller_tenant({"kind": "x", "data": {"tenant_id": None}}, "acme") is False


def test_sse_drops_blank_caller_mismatch() -> None:
    event = {"kind": "command_started", "data": {"tenant_id": "acme"}}
    assert event_matches_caller_tenant(event, "") is False


def _visible(event: Dict[str, Any], principal: str, project: str, admin: bool = False) -> bool:
    return event_visible_to(event, principal_id=principal, project_id=project, tenant_admin=admin)


def test_an_event_goes_to_its_person_in_its_project() -> None:
    from_data = {"kind": "core.x_completed", "data": {"tenant_id": "acme", "principal_id": "alice", "project_id": "hr"}}
    from_provenance = {"kind": "shop.order_placed", "data": {"tenant_id": "acme", "item": "secret"},
                       "provenance": {"publisher": "shop", "principal_id": "alice", "project_id": "hr"}}
    for event in (from_data, from_provenance):
        assert event_owner(event) == ("alice", "hr")
        assert _visible(event, "alice", "hr")
        assert not _visible(event, "bob", "hr") and not _visible(event, "bob", "marketing", admin=True)
        assert not _visible(event, "alice", "marketing")


def test_a_project_event_goes_to_the_project_and_an_organization_event_to_admins() -> None:
    project_event = {"kind": "x", "data": {"tenant_id": "acme", "project_id": "hr"}}
    assert _visible(project_event, "bob", "hr") and not _visible(project_event, "bob", "marketing")
    org_event = {"kind": "webhook.orders.created", "data": {"tenant_id": "acme"}, "provenance": {"publisher": "core"}}
    assert not _visible(org_event, "bob", "hr")
    assert _visible(org_event, "admin", "hr", admin=True)


def test_a_reasoning_step_reaches_no_colleague_and_carries_no_text() -> None:
    """One person's turn in a private project: its reasoning step on the bus, as the route sees it."""
    from motet.core.reasoning.reasoning_events import emit_reasoning_event
    from motet.core.workers.observers import Event
    from motet_sdk.events import event_for_tenant, stamp_provenance

    published: List[Dict[str, Any]] = []
    streamed: List[Dict[str, Any]] = []
    ctx = SimpleNamespace(task_id="t1", publish_event=published.append,
                          stream_event=lambda event, stream_key=None, **fields: streamed.append(fields))
    emit_reasoning_event(ctx, strategy="agentic_loop", step=1, thought="Searching the merger memo",
                         action="core.search_artifacts", observation="Q3 layoffs: 40 people in Boston",
                         goal="Draft the layoff plan for Boston", stream_key="acme:task:t1:response")
    # What the runtime's publish_event does, then what the bus puts on the channel.
    event = stamp_provenance(event_for_tenant(published[0], "acme"), publisher="core", command_id="c1",
                             principal_id="alice", tenant_id="acme", project_id="hr-private")
    wire = Event.from_dict(event).to_dict()
    assert event_matches_caller_tenant(wire, "acme")
    assert not _visible(wire, "bob", "marketing") and not _visible(wire, "bob", "hr-private")
    assert _visible(wire, "alice", "hr-private")
    for text in ("Draft the layoff plan", "merger memo", "40 people"):
        assert text not in str(wire)
    assert wire["data"]["action"] == "core.search_artifacts" and wire["data"]["step"] == 1
    assert "Draft the layoff plan" in streamed[0]["data"]  # the person's own task stream keeps the whole step
