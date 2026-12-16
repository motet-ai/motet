"""
Motet - Memory manager tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    Memory manager behaviour: identity context is required; metadata
    conversation ids file rows; long-term recall reads the principal's own
    facts and never filters the vector query by conversation; recalled
    items are injected with their text; keyword relevance is query
    coverage.

Dependencies:
    - motet.core.memory: MemoryManager, RedisStore, InMemoryStore

Usage:
    pytest tests/unit/core/test_memory.py -q

Notes:
    - Stores are InMemoryStore, RedisStore construction, or small doubles.
"""

import pytest
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from motet.core.memory.redis_store import RedisStore
from motet.core.memory.manager import MemoryManager
from motet.core.types import FactRecord, FactSource, MemoryItem


def test_redis_store_requires_tenant_id():
    with pytest.raises(ValueError, match="tenant_id is required"):
        RedisStore(redis_client=object(), project_id="default")
    store = RedisStore(redis_client=object(), project_id="default", tenant_id="acme")
    assert store._tenant_id == "acme"
    assert store._prefix.startswith("acme:mem:default:")


def test_memory_manager_store_requires_identity_context():
    manager = MemoryManager(SimpleNamespace(memory=object(), vector=None, config=None))

    try:
        manager.store_memory(content="x", type="note")
        assert False, "Expected ValueError when MotetContext is missing"
    except ValueError as e:
        assert "store_memory requires MotetContext" in str(e)


def test_memory_manager_recall_conversation_requires_identity_context():
    manager = MemoryManager(SimpleNamespace(memory=object(), vector=None, config=None))

    try:
        manager.recall_conversation(conversation_id="conv-1", limit=5)
        assert False, "Expected ValueError when MotetContext is missing"
    except ValueError as e:
        assert "recall_conversation requires MotetContext" in str(e)


def test_memory_manager_hybrid_retrieve_requires_identity_context():
    manager = MemoryManager(SimpleNamespace(memory=object(), vector=None, config=None))

    try:
        manager.hybrid_retrieve(query="hello", limit=5)
        assert False, "Expected ValueError when MotetContext is missing"
    except ValueError as e:
        assert "hybrid_retrieve requires MotetContext" in str(e)


def test_memory_manager_store_with_explicit_context_succeeds():
    class _Mem:
        def __init__(self) -> None:
            self.items = []

        def upsert(self, item):
            self.items.append(item)

    mem = _Mem()
    manager = MemoryManager(SimpleNamespace(memory=mem, vector=None, config=None))
    ctx = SimpleNamespace(
        principal_id="user-1",
        tenant_id="tenant-1",
        project_id="motet-1",
        conversation_id="conv-1",
    )

    result = manager.store_memory(
        content="hello",
        type="note",
        motet_context=ctx,
    )

    assert result.get("id")
    assert "memory" in (result.get("stored_in") or [])
    assert len(mem.items) == 1
    stored = mem.items[0]
    assert stored.principal_id == "user-1"
    assert stored.tenant_id == "tenant-1"
    assert stored.project_id == "motet-1"


def test_memory_manager_store_metadata_conversation_id_overrides_context():
    """Explicit metadata conversation_id files the item on that conversation.

    spawn_agents writes a child's brief/reply from the parent's tool context;
    the item must be indexed and tagged under the child id, not the parent's.
    """

    class _Mem:
        def __init__(self) -> None:
            self.items = []

        def upsert(self, item):
            self.items.append(item)

    mem = _Mem()
    manager = MemoryManager(SimpleNamespace(memory=mem, vector=None, config=None))
    ctx = SimpleNamespace(
        principal_id="user-1",
        tenant_id="tenant-1",
        project_id="motet-1",
        conversation_id="parent-conv",
    )

    result = manager.store_memory(
        content="child turn",
        type="conversation_transcript",
        metadata={"conversation_id": "iso-child"},
        motet_context=ctx,
    )

    assert result.get("id")
    stored = mem.items[0]
    assert stored.conversation_id == "iso-child"
    assert "conversation:iso-child" in (stored.tags or [])
    assert "conversation:parent-conv" not in (stored.tags or [])


def test_hybrid_retrieve_never_filters_vector_by_conversation():
    """Long-term recall: the vector query names the principal and project, never a conversation."""
    from motet.core.memory.inmemory import InMemoryStore

    class _Vector:
        def __init__(self):
            self.kwargs = None

        def query(self, query, top_k=5, **kwargs):
            self.kwargs = {"query": query, "top_k": top_k, **kwargs}
            return []

    vector = _Vector()
    manager = MemoryManager(SimpleNamespace(memory=InMemoryStore(), vector=vector, config=None))
    ctx = SimpleNamespace(
        principal_id="user-1",
        tenant_id="tenant-1",
        project_id="motet-1",
        conversation_id="conv-current",
        agent_id=None,
    )

    manager.hybrid_retrieve(query="boats", limit=3, motet_context=ctx)

    assert vector.kwargs is not None
    assert "conversation_id" not in vector.kwargs
    assert vector.kwargs["principal_id"] == "user-1" and vector.kwargs["project_id"] == "motet-1"


def test_hybrid_retrieve_recent_branch_reads_only_the_principals_facts():
    """The recent branch reads the principal's principal-scope rows: an older match is
    found past newer rows, while another principal's fact and the principal's own transcript
    and reply rows are never returned."""
    from motet.core.memory.inmemory import InMemoryStore

    now = datetime.now(timezone.utc)
    store = InMemoryStore()

    def _row(mid, content, *, principal="user-1", scope="principal", mtype="research_report",
             minutes=0, tags=("deep-research",)):
        fact = FactRecord(source=FactSource.INFERRED) if scope == "principal" else None
        store.upsert(MemoryItem(id=mid, type=mtype, content=content, tags=list(tags),
                                metadata={"topic": content}, tenant_id="tenant-1", project_id="motet-1",
                                principal_id=principal, scope_type=scope,
                                conversation_id=None if scope == "principal" else "conv-1",
                                created_at=now - timedelta(minutes=minutes), fact=fact))

    for i in range(6):
        _row(f"m{i}", f"unrelated topic {i}", minutes=i)
    _row("banana-hit", "banana market outlook report", minutes=7)
    _row("other-person", "banana prices for someone else", principal="user-2")
    _row("reply", "banana banana", mtype="assistant_response", scope="conversation", tags=("deep-research",))
    _row("transcript", "banana", mtype="conversation_transcript", scope="conversation")

    manager = MemoryManager(SimpleNamespace(memory=store, vector=None, config=None))
    ctx = SimpleNamespace(principal_id="user-1", tenant_id="tenant-1", project_id="motet-1",
                          conversation_id=None)

    found = manager.hybrid_retrieve(query="banana", limit=3, motet_context=ctx)

    assert [m.id for m in found] == ["banana-hit"]


def test_the_fact_block_goes_before_the_user_message_and_labels_each_fact():
    from motet.core.memory.facts import render_fact_block, select_turn_facts
    from motet.core.types import Message

    stated = MemoryItem(id="a", type="fact", content="The user lives in Lisbon", scope_type="principal",
                        fact=FactRecord(source=FactSource.USER_STATED, valid_from=datetime(2026, 10, 1, tzinfo=timezone.utc)))
    guess = MemoryItem(id="b", type="fact", content="The user may like jazz", scope_type="principal",
                       fact=FactRecord(source=FactSource.INFERRED, valid_from=datetime(2026, 10, 2, tzinfo=timezone.utc)))
    project = MemoryItem(id="c", type="fact", content="Our fiscal year starts in April", scope_type="global",
                         fact=FactRecord(source=FactSource.ADMIN, valid_from=datetime(2026, 9, 1, tzinfo=timezone.utc)))
    recalled, pinned = select_turn_facts([stated, guess], [project, stated])
    block = render_fact_block(recalled, pinned)
    manager = MemoryManager(SimpleNamespace(memory=None, vector=None, config=None))
    messages_in = [Message(role="user", content="query")]

    messages_out = manager.inject_fact_block(messages_in, block)

    assert [m.role for m in messages_out] == ["system", "user"]
    context = messages_out[0]
    assert context.metadata == {"source": "memory_recall", "cache_volatile": True}
    assert context.content.splitlines()[1:] == [
        "- [stated 2026-10-01] The user lives in Lisbon",
        "- [inferred, unconfirmed 2026-10-02] The user may like jazz",
        "- [project 2026-09-01] Our fiscal year starts in April",
    ]
    assert manager.inject_fact_block(messages_in, "") is messages_in


def test_the_turn_budget_skips_a_fact_that_does_not_fit_and_caps_the_count():
    from motet.core.memory.facts import select_turn_facts

    def _fact(i: int, words: int) -> MemoryItem:
        return MemoryItem(id=f"f{i}", type="fact", content=" ".join(["word"] * words), scope_type="principal",
                          fact=FactRecord(source=FactSource.USER_STATED))

    long_one, short = _fact(0, 600), [_fact(i, 3) for i in range(1, 12)]
    recalled, _pinned = select_turn_facts([long_one, *short])

    assert long_one not in recalled  # 3,000 characters: over the 600-token budget, skipped not cut
    assert [f.id for f in recalled] == [f"f{i}" for i in range(1, 9)]  # at most 8


def test_a_fact_without_text_is_refused_not_injected():
    """Every fact is rehydrated from KV, so an empty one is a bug, never an empty line."""
    from motet.core.memory.facts import render_fact_block

    empty = MemoryItem(id="hit", type="fact", content="", scope_type="principal",
                       fact=FactRecord(source=FactSource.USER_STATED))

    with pytest.raises(ValueError, match="no content"):
        render_fact_block([empty])


def test_keyword_relevance_is_query_coverage_not_jaccard():
    """Long reports that name the topic in the head must score high; buried hits must not."""
    manager = MemoryManager(SimpleNamespace(memory=None, vector=None, config=None))

    matching = (
        "# Synthesis of AI and Future Jobs Analyses\n\n"
        "## Executive Summary\n\n"
        "The integration of Artificial Intelligence into the workforce "
        + ("padding " * 400)
    )
    # Put the shared words past the head window so only the body can match.
    buried = (
        "# Synthesis of the Four-Day Work Week Analyses\n\n"
        "## Executive Summary\n\n"
        + ("padding " * 80)
        + "Shorter weeks reshape how teams plan for the future, and the jobs "
        "most affected are those with rigid coverage requirements."
    )

    match_score = manager._calculate_keyword_relevance(
        "AI and future jobs",
        matching,
        metadata={"topic": "AI and future jobs"},
    )
    buried_score = manager._calculate_keyword_relevance(
        "AI and future jobs",
        buried,
        metadata={"topic": "four-day work week"},
    )

    assert match_score >= 0.8
    assert buried_score < 0.5


def test_keyword_relevance_keeps_two_character_topic_words():
    """'AI' carries the topic; dropping it made 'future jobs' match unrelated panels."""
    manager = MemoryManager(SimpleNamespace(memory=None, vector=None, config=None))
    score = manager._calculate_keyword_relevance(
        "AI regulation",
        "# Synthesis of AI Regulation Analyses\n\nPolicy trade-offs.",
    )
    assert score >= 0.8
