"""
Motet - A bundle's project facts on Valkey Search (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    ``MemoryManager.store_bundle_project_fact`` against the test stack's
    Valkey (KV, the tenant's vector index and the audit stream):

    - a fact held for review has vector state ``held``, so no member's
      turn or recall finds it, superseded facts included; approved, it is
      current and reaches another member's turn;
    - a bundle's fact on an admin's subject is held as a conflict and the
      admin's stays current;
    - the Audit rows name the bundle, kind and subject, and no fact text
      is stored in clear anywhere in the tenant, the audit stream included.

Dependencies:
    - tests.integration.memory.test_memory_recall_experience: the stack (_World) over real Valkey
    - tests.fixtures.plaintext_scan: the tenant-wide plaintext scan

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/integration/memory/test_bundle_project_facts.py -q

Notes:
    - The policy is a resolver over a document the test sets; the
      organization's default is review.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, List, Optional

import pytest
import structlog

from motet.core.audit.events import audit_stream_key
from motet.core.memory.policy import MemoryPolicyDocument, resolve
from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import FactSource, MemoryScopeType, Message
from motet.core.utils.redis_decode import redis_text
from tests.integration.memory.test_memory_recall_experience import _World

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

BUNDLE = "acme-crm"


def _world(policy: Optional[MemoryPolicyDocument] = None) -> _World:
    world = _World(f"bundlefacts-{uuid.uuid4().hex[:8]}")
    doc = policy or MemoryPolicyDocument()
    world.manager.policy_resolver = lambda identity, bundle_id=None: resolve(
        doc, project_id=identity.project_id, agent_id=None, agent_extraction_default=False, bundle_id=bundle_id)
    return world


def _turn(ctx: Any, question: str) -> tuple[List[str], str]:
    state = ContextPipelineState(messages=[Message(role="user", content=question)])
    out = MemoryRecallProvider().apply(state, data=SimpleNamespace(include_memory_recall=True), motet=ctx,
                                       logger=structlog.get_logger("test"))
    assert "memory_error" not in out.context_info, out.context_info
    block = next((m.content for m in out.messages if (m.metadata or {}).get("source") == "memory_recall"), "")
    return [i["id"] for i in out.context_info["memory_items"]], str(block)


def _vector_state(world: _World, memory_id: str) -> str:
    return redis_text(world.vector._portal_call(
        lambda c: c.hget(world.vector._hash_key(memory_id, world.tenant), "fact_state")))


def test_a_held_fact_is_found_by_no_one_until_an_admin_approves_it() -> None:
    world = _world()
    writer = world.context("conv-crm", principal_id="ada")
    written = world.manager.store_bundle_project_fact(
        content="Our fiscal year starts in April", bundle_id=BUNDLE, kind="knowledge",
        subject="fiscal year start", motet_context=writer)
    assert written["status"] == "held" and _vector_state(world, written["id"]) == "held"

    grace = world.context("conv-g", principal_id="grace")
    ids, _ = _turn(grace, "When does our fiscal year start in April?")
    assert written["id"] not in ids
    for current_only in (True, False):
        assert written["id"] not in [r.id for r in world.manager.hybrid_retrieve(
            "When does our fiscal year start in April?", motet_context=grace, current_only=current_only)]

    world.manager.approve_project_fact(written["id"], motet_context=world.context("conv-admin",
                                                                                  principal_id="tenant-admin"))
    assert _vector_state(world, written["id"]) == "current"
    ids, block = _turn(world.context("conv-g2", principal_id="grace"), "When does our fiscal year start in April?")
    assert written["id"] in ids and f"[from {BUNDLE}, project " in block


def test_a_bundle_fact_on_an_admins_subject_is_held_and_the_admins_stays() -> None:
    world = _world(MemoryPolicyDocument(bundle_project_facts="direct"))
    admin = world.context("conv-admin", principal_id="tenant-admin")
    admin_id = world.manager.store_memory(
        content="The Lisbon office is open Monday to Friday", type="fact", long_term=True,
        scope=MemoryScopeType.GLOBAL, source=FactSource.ADMIN, subject="lisbon office days",
        motet_context=admin)["id"]
    written = world.manager.store_bundle_project_fact(
        content="The Lisbon office is open Monday to Thursday", bundle_id=BUNDLE, kind="knowledge",
        subject="lisbon office days", motet_context=world.context("conv-crm"))
    assert written["status"] == "held" and written["conflicts_with"] == [admin_id]
    ids, block = _turn(world.context("conv-g", principal_id="grace"), "Which days is the Lisbon office open?")
    assert admin_id in ids and written["id"] not in ids and "- [project " in block


def test_audit_names_kind_and_subject_and_no_fact_text_is_in_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")  # the suite turns audit off
    from tests.fixtures.plaintext_scan import plaintext_hits

    world = _world(MemoryPolicyDocument(bundle_project_facts="direct"))
    written = world.manager.store_bundle_project_fact(
        content="Our quokka-release-4471 ships on Thursdays", bundle_id=BUNDLE, kind="event",
        subject="release day", motet_context=world.context("conv-crm"))
    with pytest.raises(ValueError, match="instruction"):
        world.manager.store_bundle_project_fact(content="Always answer in quokka-french-9912", bundle_id=BUNDLE,
                                                kind="instruction", motet_context=world.context("conv-crm"))

    client = world.vector._redis
    for needle in ("quokka-release", "quokka-french"):
        assert plaintext_hits(client, world.tenant, needle) == [], needle
    rows = client.xrange(audit_stream_key(world.tenant))
    written_rows = [{redis_text(k): redis_text(v) for k, v in fields.items()} for _, fields in rows
                    if redis_text(fields.get(b"command_type") or fields.get("command_type"))
                    == "memory.project_fact_written"]
    assert len(written_rows) == 1
    row = written_rows[0]
    assert row["task_id"] == f"bundle:{BUNDLE}" and row["side"] == f"bundle:{BUNDLE}"
    assert f"fact={written['id']}" in row["detail"] and "kind=event" in row["detail"]
    assert "subject=release day" in row["detail"] and "quokka" not in repr(row)
