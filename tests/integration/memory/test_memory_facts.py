"""
Motet - Memory facts on Valkey Search (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    The fact record on the Docker test stack's Valkey with Valkey Search,
    each test in fresh tenants:

    - a supersede chain (Boston, Lisbon, Porto under one subject): the
      vector rows hold ``fact_state`` current/superseded and no text, the
      turn's KNN (``@fact_state:{current}``) injects only Porto, and recall
      with superseded facts finds all three;
    - no fact text, subject or entity is stored in clear: after a store,
      supersede, edit, confirm and forget, a scan of every key of the
      tenant and every change-log payload (base64 decoded) finds none of
      them;
    - project facts: one KNN reaches the person's facts or the project's
      (an OR filter), for every person and agent in the project, never
      another project or tenant;
    - supersede never crosses a person, a project or a tenant;
    - a forget cascades to the superseded facts and deletes their vectors.

Dependencies:
    - tests.integration.memory.test_memory_recall_experience: _World (RedisStore + ValkeyVectorStore,
      hashed bag-of-words vectors)
    - motet.core.tools.builtin: memory_store, memory_recall tools

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= \\
        test-runner pytest tests/integration/memory/test_memory_facts.py -q

Notes:
    - No Postgres and no embedding server: the vectors are the recall
      experience test's hashed words.
"""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import structlog

from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.tools.builtin import memory_store as memory_store_tool
from motet.core.types import FactSource, MemoryScopeType, Message
from motet.core.utils.redis_decode import redis_text
from tests.integration.memory.test_memory_recall_experience import _World

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]


def _world() -> _World:
    return _World(f"facts-{uuid.uuid4().hex[:8]}")


def _remember(ctx: Any, content: str, *, subject: Optional[str] = None, kind: str = "profile") -> Dict[str, Any]:
    params: Dict[str, Any] = {"content": content, "source": "user_stated", "kind": kind}
    if subject:
        params["subject"] = subject
    with patch.object(memory_store_tool, "get_motet_context_optional", return_value=ctx):
        result = memory_store_tool.run(params)
    assert result.get("status") == "success", result
    return result


def _turn_ids(ctx: Any, question: str) -> List[str]:
    state = ContextPipelineState(messages=[Message(role="user", content=question)])
    out = MemoryRecallProvider().apply(state, data=SimpleNamespace(include_memory_recall=True), motet=ctx,
                                       logger=structlog.get_logger("test"))
    assert "memory_error" not in out.context_info, out.context_info
    return [i["id"] for i in out.context_info["memory_items"]]


def _vector_field(world: _World, memory_id: str, field: str) -> str:
    return redis_text(world.vector._portal_call(lambda c: c.hget(world.vector._hash_key(memory_id, world.tenant),
                                                                 field)))


def _search(world: _World, query: str) -> List[str]:
    index = world.vector._index_for(world.tenant)
    for _ in range(30):
        reply = world.vector._portal_execute("FT.SEARCH", index, query, "RETURN", "1", "memory_id", "DIALECT", "2")
        if reply and int(reply[0]) > 0:
            return [redis_text(reply[i + 1][1]) for i in range(1, len(reply), 2)]
        time.sleep(0.1)
    return []


def test_a_supersede_chain_on_valkey_search() -> None:
    world = _world()
    a = world.context("conv-a")
    boston = _remember(a, "The user lives in Boston city", subject="home city")["memory_id"]
    lisbon = _remember(world.context("conv-b"), "The user lives in Lisbon city", subject="home city")["memory_id"]
    porto_result = _remember(world.context("conv-c"), "The user lives in Porto city", subject="home city")
    porto = porto_result["memory_id"]
    # core.memory_store writes facts to the person: "The user lives in …" is stored as "You live in …".
    assert porto_result["superseded"] == [{"id": lisbon, "text": "You live in Lisbon city"}]

    assert [_vector_field(world, m, "fact_state") for m in (boston, lisbon, porto)] == [
        "superseded", "superseded", "current"]
    assert _vector_field(world, porto, "text") == ""  # the text stays sealed in KV
    assert set(_search(world, "@fact_state:{superseded}")) == {boston, lisbon}

    ids = _turn_ids(world.context("conv-d"), "Which city does the user live in?")
    assert porto in ids and boston not in ids and lisbon not in ids

    d = world.context("conv-d")
    # Facts are stored to the person ("You live in …"), so the question names the words they hold.
    history = world.manager.hybrid_retrieve("live city Boston Lisbon Porto", motet_context=d,
                                            current_only=False)
    assert {h.id for h in history} == {boston, lisbon, porto}


def test_project_facts_reach_the_project_and_nowhere_else() -> None:
    world = _world()
    admin = world.context("conv-admin", principal_id="tenant-admin")
    project_fact = world.manager.store_memory(
        content="Our fiscal year starts in April", type="fact", long_term=True, scope=MemoryScopeType.GLOBAL,
        source=FactSource.ADMIN, subject="fiscal year start", motet_context=admin)["id"]
    grace_fact = _remember(world.context("conv-g", principal_id="grace"), "Grace's fiscal notes are in April folder",
                           kind="knowledge")["memory_id"]

    ada_ids = _turn_ids(world.context("conv-a"), "When does our fiscal year start in April?")
    assert project_fact in ada_ids and grace_fact not in ada_ids  # the project's fact, not Grace's

    agent_turn = world.context("conv-agent")
    agent_turn.agent_id = "core.default"  # chat turns carry their agent; project facts belong to none
    own = _remember(agent_turn, "The user's April fiscal year checklist is in the drive", kind="knowledge")["memory_id"]
    agent_ids = _turn_ids(agent_turn, "When does our fiscal year start in April?")
    assert project_fact in agent_ids and own in agent_ids

    assert project_fact not in _turn_ids(world.context("conv-s", project_id="staging"),
                                         "When does our fiscal year start in April?")
    other = _world()
    assert _turn_ids(other.context("conv-x"), "When does our fiscal year start in April?") == []


def test_supersede_stays_with_its_person_project_and_tenant() -> None:
    world = _world()
    ada = _remember(world.context("conv-a"), "The user lives in Boston city", subject="home city")["memory_id"]
    staging = _remember(world.context("conv-s", project_id="staging"), "The user lives in Oslo city",
                        subject="home city")["memory_id"]
    grace = _remember(world.context("conv-g", principal_id="grace"), "The user lives in Rome city",
                      subject="home city")
    other = _world()
    elsewhere = _remember(other.context("conv-x"), "The user lives in Paris city", subject="home city")

    assert grace["superseded"] == [] and elsewhere["superseded"] == []
    assert _vector_field(world, ada, "fact_state") == "current"
    assert _vector_field(world, staging, "fact_state") == "current"


def test_forget_cascades_and_deletes_the_vectors() -> None:
    world = _world()
    a = world.context("conv-a")
    old = _remember(a, "The user works as a nurse at the hospital", subject="job")["memory_id"]
    new = _remember(a, "The user teaches chemistry at the school", subject="job")["memory_id"]
    keep = _remember(a, "The user is vegetarian", kind="preference")["memory_id"]

    result = world.manager.forget(memory_ids=[new], motet_context=world.context("conv-b"))

    assert set(result["ids"]) == {new, old} and result["vector_deleted"] == 2
    assert [c["id"] for c in result["cascaded"]] == [old]
    assert _vector_field(world, old, "fact_state") == "" and _vector_field(world, new, "fact_state") == ""
    assert _vector_field(world, keep, "fact_state") == "current"


def test_no_fact_text_is_stored_in_clear_anywhere_in_the_tenant() -> None:
    from tests.fixtures.plaintext_scan import plaintext_hits

    world = _world()
    a = world.context("conv-a")
    first = _remember(a, "The user's password hint is zebra-quokka-7731", subject="hint quokka-subject-5150",
                      kind="knowledge")["memory_id"]
    second = _remember(a, "The user's hint is now zebra-quokka-8842", subject="hint quokka-subject-5150",
                       kind="knowledge")["memory_id"]
    edited = world.manager.update_fact(second, motet_context=a, text="The hint is zebra-quokka-9953",
                                       entities=["quokka-entity-6262"])
    world.manager.update_fact(edited["id"], motet_context=a, pinned=True, confirm=True)
    world.manager.forget(memory_ids=[first], motet_context=a)
    assert _turn_ids(world.context("conv-b"), "What is the user's hint zebra-quokka?")  # still recalled from KV

    client = world.vector._redis
    for needle in ("zebra-quokka", "quokka-subject", "quokka-entity"):
        assert plaintext_hits(client, world.tenant, needle) == [], needle

    # The scan finds a planted string, in a hash and base64-encoded in a change-log payload.
    from motet.core.records import change_log

    probe = f"{world.tenant}:memvec:probe"
    pipe = client.pipeline(transaction=False)
    pipe.hset(probe, mapping={"text": "zebra-quokka-probe"})
    change_log.put_hash(pipe, world.tenant, "memvec:probe", {"blob": b"zebra-quokka-probe"}, family="vector")
    pipe.execute()
    planted = plaintext_hits(client, world.tenant, "zebra-quokka-probe")
    assert any("#text" in h for h in planted) and any("@" in h for h in planted), planted
    client.delete(probe)
