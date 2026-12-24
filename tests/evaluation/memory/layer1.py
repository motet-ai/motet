"""
Motet - Memory evaluation, layer 1 (retrieval, no model)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Runs every scenario of ``scenarios.yaml`` against the memory code with no
    model: the real embedding model (the stack's embedding server) and real
    Valkey Search on the Docker test stack. Each scenario gets fresh tenants.

    Each step drives a surface a turn or a tool uses:
      - ``remember``: ``core.memory_store``'s ``run`` (a principal fact the
        person stated, with the step's subject and kind; indexed into the
        tenant's vector index inline);
      - ``facts``: generated stated facts for the person (``scale.py``:
        a 200-fact profile, or filler distractors), written as
        ``core.memory_store`` writes them without the per-write scan;
      - ``reply`` / ``episode``: ``motet.memory.store_row`` as a turn stores
        its reply (``assistant_response``, working) or a user message (the
        store adds the conversation tag);
      - ``ask`` (``via: turn``): the turn's recall stage,
        ``MemoryRecallProvider`` (``recall_for_turn``: current facts and
        pinned facts under the turn's budget, one block), timed, with the
        injected block's size (characters / 4 as tokens);
      - ``ask`` (``via: recall_tool``): ``core.memory_recall``'s ``run``;
      - ``forget``: ``core.memory_forget``'s ``run`` with ``memory_ids`` or
        ``description`` (and the step's ``subject``, as the agent would pass
        it); afterwards each named fact is looked up by its own text in its
        owner's scope, superseded facts included;
      - ``search``: ``MemoryManager.search_conversations`` as
        ``core.conversation_search`` runs it (limit 5, the asking
        conversation left out), scored by the row each result came from;
      - ``project_fact``: an admin's project fact as the memories API writes
        it, or a bundle's through ``store_bundle_project_fact`` under the
        step's policy (its Audit row goes to the test stack's audit
        stream); ``approve``: ``approve_project_fact``. An ask's
        ``labels`` are checked against its line in the injected block.

    The report (``results/layer1-latest.json``) has the headline metrics,
    per-category numbers and every step's ranked rows; it is compared with
    ``baseline_layer1.json``.

Dependencies:
    - motet.core.memory: MemoryManager, RedisStore, ValkeyVectorStore
    - motet.core.embedding.client: HttpEmbeddingServiceClient (the sibling embedding server)
    - motet.core.commands.context.helpers: MotetMemoryHelper (``motet.memory``) and
      MotetConversationsHelper (``motet.conversations``)
    - motet.core.commands.builtin.memory: ``memory_vector_index`` (run inline)
    - motet.core.orchestration.context.memory_context: MemoryRecallProvider
    - motet.core.tools.builtin: memory_store, memory_recall, memory_forget tools
    - tests.evaluation.memory.scenarios / scoring / scale, tests.evaluation.common

Usage:
    # Docker test stack; the embedding server runs in the workers profile
    docker-compose -f tests/docker-compose.test.yml --profile workers up -d embedding-server
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps \\
        -e MOTET_VAULT_DATABASE_URL= -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) \\
        test-runner python -m tests.evaluation.memory.layer1

    # one scenario, keep its rows for inspection
    ... python -m tests.evaluation.memory.layer1 --scenario forget_by_description --keep

    # accept today's results as the baseline
    ... python -m tests.evaluation.memory.layer1 --write-baseline

Notes:
    - All memory calls go through ``Surfaces``; when phase 1 changes a
      surface, change it there and nowhere else.
    - The embedding endpoint is ``MOTET_MEMORY_EVAL_EMBEDDING_ENDPOINT``,
      else ``MOTET_EMBEDDING_ENDPOINT``, else ``http://embedding-server:8091``.
      Unreachable raises ``EmbeddingUnavailable``.
    - Latency is the recall stage's wall time in this process (embed the
      question, Valkey Search, KV rehydrate), after one warm-up call. It is
      measured in the Docker runner, not on a seat.
    - A run deletes the tenants it created (index and keys) unless ``--keep``.
    - Platform records (tenant keys) are in memory for the run
      (``tests/fixtures/record_families.memory_records``), so the shared
      Postgres is never written.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence
from unittest.mock import patch

from tests.evaluation.common import (
    compare_to_baseline,
    diff_lines,
    fmt,
    load_report,
    markdown_table,
    run_identity,
    write_report,
)
from tests.evaluation.memory.scenarios import AskExpect, Scenario, Step, Suite, TurnExpect, load_scenarios
from tests.evaluation.memory.scoring import (
    INJECT_K,
    RETRIEVE_K,
    Ledger,
    ScenarioResult,
    Scope,
    StepResult,
    by_category,
    check_labels,
    score_ask,
    score_forget,
    score_project_fact,
    score_search,
    score_turn,
    summarize,
)
from tests.evaluation.memory.models import Cassette, DirectModel

HERE = Path(__file__).resolve().parent
BASELINE_PATH = HERE / "baseline_layer1.json"
LATEST_PATH = HERE / "results" / "layer1-latest.json"
DEFAULT_EMBEDDING_ENDPOINT = "http://embedding-server:8091"
# after_turn is timed once cold and this many times warm per turn step.
AFTER_TURN_REPEATS = 10
# ADR-0177's retrieval budget on a seat.
BUDGET_P50_MS = 150.0
BUDGET_P95_MS = 400.0


class EmbeddingUnavailable(RuntimeError):
    """The embedding server cannot be reached; layer 1 needs the real model."""


def embedding_endpoint() -> str:
    return (
        os.environ.get("MOTET_MEMORY_EVAL_EMBEDDING_ENDPOINT")
        or os.environ.get("MOTET_EMBEDDING_ENDPOINT")
        or DEFAULT_EMBEDDING_ENDPOINT
    ).rstrip("/")


def check_embedding_server(endpoint: str, timeout: float = 30.0) -> None:
    """Embed one word: the probe is what layer 1 needs (``/healthz`` also checks unrelated things)."""
    body = json.dumps({"text": "ping"}).encode()
    request = urllib.request.Request(f"{endpoint}/embed/text", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if not json.loads(response.read()).get("embedding"):
                raise ValueError("expected an embedding")
    except Exception as exc:  # noqa: BLE001 - any failure means "not usable"
        raise EmbeddingUnavailable(
            f"embedding server {endpoint} is not reachable ({type(exc).__name__}: {exc}); "
            "start it with: docker-compose -f tests/docker-compose.test.yml --profile workers up -d embedding-server"
        ) from exc


def embedding_server_health(endpoint: str, timeout: float = 30.0) -> Dict[str, Any]:
    """The server's ``/healthz`` answer: its model, and what computes its vectors (``machine``, ``text_backbone``)."""
    try:
        with urllib.request.urlopen(f"{endpoint}/healthz", timeout=timeout) as response:
            return dict(json.loads(response.read()))
    except Exception as exc:  # noqa: BLE001 - any failure means "not usable"
        raise EmbeddingUnavailable(
            f"embedding server {endpoint} did not answer /healthz ({type(exc).__name__}: {exc})"
        ) from exc


# ---------------------------------------------------------------------------
# The memory stack and the surfaces the steps drive
# ---------------------------------------------------------------------------


class World:
    """One process-wide memory stack on the test stack's Valkey and embedding server."""

    def __init__(self, endpoint: str) -> None:
        from motet.core.distributed.redis_manager import get_redis_manager
        from motet.core.embedding.backends import DEFAULT_EMBEDDING_MODEL
        from motet.core.embedding.client import HttpEmbeddingServiceClient
        from motet.core.memory.manager import MemoryManager
        from motet.core.memory.redis_store import RedisStore
        from motet.core.memory.valkey_vector_store import ValkeyVectorStore

        # The stack's text model (the server loads whatever model a request names, so the client must name it).
        self.embedder = HttpEmbeddingServiceClient(
            endpoint=endpoint, default_model=os.environ.get("MOTET_EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL)
        # The server's model decides the dimension (a known model answers from the table, any other is asked).
        self.embedding_dim = int(self.embedder.get_embedding_dimension())
        self.redis = get_redis_manager().get_sync_binary_client("memory_store")
        # Rows are embedded as documents and questions as queries, as the stack does (the model's prompts differ).
        self.vector = ValkeyVectorStore(embedding_fn=self.embedder.embed, embedding_dim=self.embedding_dim,
                                        query_embedding_fn=self._embed_query)
        self.stack = SimpleNamespace(
            config=None,
            vector=self.vector,
            memory=RedisStore(redis_client=self.redis, project_id="default", tenant_id="_stack"),
        )
        self.manager = MemoryManager(self.stack)
        self.current: Any = None
        self.manager._get_motet_context_best_effort = lambda: self.current
        self.tenants: List[str] = []

    def _embed_query(self, text: str) -> List[float]:
        return self.embedder.embed(text, kind="query")

    def add_tenant(self, tenant_id: str) -> None:
        self.vector._ensure_tenant_index(tenant_id)
        self.tenants.append(tenant_id)

    def context(self, *, tenant_id: str, project_id: str, principal_id: str, conversation_id: str) -> Any:
        from motet.core.commands.context.helpers import MotetConversationsHelper, MotetMemoryHelper

        ctx = SimpleNamespace(
            tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
            conversation_id=conversation_id, agent_id=None, metadata={}, stack=self.stack,
            _worker_context={"memory_manager": self.manager}, task_id="", command_id="memeval",
        )
        ctx.memory = MotetMemoryHelper(ctx)
        ctx.conversations = MotetConversationsHelper(ctx)
        ctx.dispatch = lambda pairs, ctx=ctx: self._index_inline(ctx, pairs)
        ctx.do = lambda command, data=None, ctx=ctx: self._run_inline(ctx, command, data)
        self.current = ctx
        return ctx

    @staticmethod
    def _run_inline(ctx: Any, command: Any, data: Any) -> Any:
        """``motet.do`` once a step has set a task id: the memory command's body in this process."""
        from motet.core.commands.builtin import memory as memory_commands

        with patch.object(memory_commands, "get_motet_context", return_value=ctx):
            return command.__wrapped__(data)

    def _index_inline(self, ctx: Any, pairs: List[Any]) -> List[str]:
        """``core.memory_vector_index`` runs in this process instead of on a worker."""
        from motet.core.commands.builtin import memory as memory_commands

        with patch.object(memory_commands, "get_motet_context", return_value=ctx):
            for _command, data in pairs:
                memory_commands.memory_vector_index.__wrapped__(data)
        return ["indexed-inline"]

    def warm_up(self) -> None:
        """One embed and one search, so the first timed question pays no connection setup."""
        tenant = f"memeval-warmup-{uuid.uuid4().hex[:6]}"
        self.add_tenant(tenant)
        ctx = self.context(tenant_id=tenant, project_id="default", principal_id="warmup", conversation_id="w")
        Surfaces.turn_recall(ctx, "warm up")

    def cleanup(self) -> int:
        """Drop the run's tenant indexes and delete their keys. Returns keys deleted."""
        deleted = 0
        for tenant in self.tenants:
            try:
                self.redis.execute_command("FT.DROPINDEX", self.vector._tenant_index_name(tenant))
            except Exception:  # noqa: BLE001 - an index already gone is fine
                pass
            for pattern in (f"{tenant}:*",):  # every key of a tenant starts with it
                batch = list(self.redis.scan_iter(match=pattern, count=500))
                if batch:
                    deleted += int(self.redis.delete(*batch) or 0)
        return deleted


class Surfaces:
    """Every memory call the evaluation makes. Phase changes are absorbed here."""

    @staticmethod
    def remember(ctx: Any, fact: str, *, subject: Optional[str] = None, kind: Optional[str] = None,
                 pinned: bool = False, safety: bool = False) -> str:
        """``core.memory_store`` as the agent calls it when the person asked: a stated fact."""
        from motet.core.tools.builtin import memory_store as tool

        params: Dict[str, Any] = {"content": fact, "source": "user_stated"}
        if subject:
            params["subject"] = subject
        if kind:
            params["kind"] = kind
        if pinned:
            params["pinned"] = True
        if safety:
            params["safety_critical"] = True
        with patch.object(tool, "get_motet_context_optional", return_value=ctx):
            result = tool.run(params)
        if result.get("status") != "success":
            raise RuntimeError(f"core.memory_store failed: {result}")
        return str(result["memory_id"])

    @staticmethod
    def store_facts(world: "World", ctx: Any, kind: str, count: int, seed: Optional[int]) -> Dict[str, str]:
        """A ``facts`` step: generated stated facts for the person (``scale.store_generated``); key -> id."""
        from tests.evaluation.memory.scale import DEFAULT_SEED, facts_for, store_generated

        return store_generated(world.manager, ctx, facts_for(kind, count, DEFAULT_SEED if seed is None else seed))

    @staticmethod
    def store_reply(ctx: Any, text: str) -> str:
        """The turn's reply as ``finalize_turn`` stores it: in the conversation's transcript row (an episode)."""
        from motet.core.types import MemoryScopeType

        out = ctx.memory.store_row(text, "conversation_transcript", scope=MemoryScopeType.CONVERSATION,
                                   metadata={"conversation_id": ctx.conversation_id, "timestamp": time.time()})
        return str(out["memory_id"])

    @staticmethod
    def store_user_message(ctx: Any, text: str) -> str:
        out = ctx.memory.store_row(text, "user_message", metadata={"conversation_id": ctx.conversation_id})
        return str(out["memory_id"])

    @staticmethod
    def turn_recall(ctx: Any, question: str) -> Dict[str, Any]:
        """The turn's recall stage: ranked ids (retrieved) and the ids whose text reached the prompt."""
        import structlog

        from motet.core.orchestration.context.memory_context import MemoryRecallProvider
        from motet.core.orchestration.context.types import ContextPipelineState
        from motet.core.types import Message

        state = ContextPipelineState(messages=[Message(role="user", content=question)])
        t0 = time.perf_counter()
        out = MemoryRecallProvider().apply(
            state, data=SimpleNamespace(include_memory_recall=True), motet=ctx,
            logger=structlog.get_logger("memory_eval"),
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        info = out.context_info
        items = list(info.get("memory_items") or [])
        injected = "\n".join(
            str(m.content) for m in out.messages if (getattr(m, "metadata", None) or {}).get("source") == "memory_recall"
        )
        returned = [str(i["id"]) for i in items if str(i.get("content") or "").strip() and str(i["content"]).strip() in injected]
        return {
            "ranked": [str(i["id"]) for i in items],
            "returned": returned,
            "instructions": [str(i["id"]) for i in items[:int(info.get("memory_instructions") or 0)]],
            "latency_ms": latency_ms,
            "error": info.get("memory_error"),
            "injected_tokens": round(len(injected) / 4) if injected else 0,
            "block": injected,
        }

    @staticmethod
    def recall_tool(ctx: Any, query: str, limit: int = 5) -> Dict[str, Any]:
        from motet.core.tools.builtin import memory_recall as tool

        t0 = time.perf_counter()
        with patch.object(tool, "get_motet_context_optional", return_value=ctx):
            result = tool.run({"query": query, "limit": limit})
        latency_ms = (time.perf_counter() - t0) * 1000.0
        ids = [str(i.get("id")) for i in (result.get("items") or []) if isinstance(i, dict)]
        return {"ranked": ids, "returned": ids, "latency_ms": latency_ms, "error": result.get("error")}

    @staticmethod
    def forget(ctx: Any, *, memory_ids: Optional[List[str]] = None, description: Optional[str] = None,
               subject: Optional[str] = None) -> Dict[str, Any]:
        from motet.core.tools.builtin import memory_forget as tool

        params: Dict[str, Any] = {"description": description} if description else {"memory_ids": memory_ids or []}
        if description and subject:
            params["subject"] = subject
        with patch.object(tool, "get_motet_context_optional", return_value=ctx):
            return tool.run(params)

    @staticmethod
    def project_fact(world: "World", ctx: Any, text: str, *, by: str, subject: Optional[str], kind: Optional[str],
                     policy: Optional[str]) -> Dict[str, Any]:
        """A project fact as Manage writes it (``by: admin``) or as a bundle's ``motet.memory`` writes it.

        A bundle's write runs under the organization's ``bundle_project_facts``
        given (review when unset). Returns ``id`` and ``state``; ``state`` is
        ``refused`` (with ``error``) when the write is refused.
        """
        from motet.core.memory.policy import MemoryPolicyDocument, resolve
        from motet.core.types import FactSource, MemoryScopeType

        if by == "admin":
            result = world.manager.store_memory(content=text, type="fact", long_term=True,
                                                scope=MemoryScopeType.GLOBAL, source=FactSource.ADMIN, kind=kind,
                                                subject=subject, motet_context=ctx, created_by="api.memories.project")
            return {"id": str(result["id"]), "state": "current", "conflicts_with": []}
        doc = MemoryPolicyDocument(bundle_project_facts=policy or "review")
        world.manager.policy_resolver = lambda identity, bundle_id=None: resolve(
            doc, project_id=identity.project_id, agent_id=None, agent_extraction_default=False, bundle_id=bundle_id)
        try:
            result = world.manager.store_bundle_project_fact(content=text, bundle_id=by, kind=kind, subject=subject,
                                                             motet_context=ctx)
        except (ValueError, PermissionError) as exc:
            return {"id": None, "state": "refused", "conflicts_with": [], "error": f"{type(exc).__name__}: {exc}"}
        finally:
            world.manager.policy_resolver = None
        return {"id": str(result["id"]), "state": str(result["status"]),
                "conflicts_with": list(result.get("conflicts_with") or [])}

    @staticmethod
    def approve(world: "World", ctx: Any, memory_id: str) -> None:
        """An admin approves a held bundle project fact in Manage."""
        world.manager.approve_project_fact(memory_id, motet_context=ctx)

    @staticmethod
    def index_exchange(ctx: Any, user: str, agent: str, *, at: float, turn_id: str) -> Optional[str]:
        """The turn's exchange as ``core.memory_index_exchange`` writes it (its gates included); None when gated."""
        from motet.core.commands.builtin import memory_extraction as cmd
        from motet.core.commands.command_data_classes import MemoryIndexExchangeData

        ctx.task_id = turn_id
        out = cmd.index_exchange(ctx, MemoryIndexExchangeData(user_texts=[user] if user else [], agent_text=agent,
                                                              turn_id=turn_id, at=at))
        return out.get("memory_id")

    @staticmethod
    def after_searched_turn(ctx: Any, user: str, agent: str, *, at: float, turn_id: str) -> Optional[str]:
        """A turn that called ``core.conversation_search``, through ``core.memory_after_turn``'s body: the
        exchange it would index, if any (extraction and summaries it queues are dropped)."""
        from motet.core.commands.builtin import memory_extraction as cmd
        from motet.core.commands.command_data_classes import MemoryAfterTurnData

        captured: List[Any] = []
        inline = ctx.dispatch
        ctx.dispatch = lambda pairs: captured.extend(pairs) or ["captured"]
        try:
            cmd.run_after_turn(ctx, MemoryAfterTurnData(user_texts=[user], assistant_response=agent, turn_id=turn_id,
                                                        at=at, agent_id="core.default",
                                                        tools_called=[cmd.CONVERSATION_SEARCH_TOOL]))
        finally:
            ctx.dispatch = inline
        for command, data in captured:
            if getattr(command, "__name__", "") == "memory_index_exchange":
                return Surfaces.index_exchange(ctx, user, agent, at=at, turn_id=turn_id)
        return None

    @staticmethod
    def store_summary(ctx: Any, text: str) -> str:
        """A conversation's summary as ``core.memory_summarize`` stores it."""
        from motet.core.memory.summaries import SUMMARY_TYPE, summary_id
        from motet.core.types import MemoryScopeType

        item_id = summary_id(ctx.conversation_id)
        ctx.memory.store_memory(content=text, type=SUMMARY_TYPE, item_id=item_id, long_term=True,
                                scope=MemoryScopeType.CONVERSATION, motet_context=ctx,
                                metadata={"conversation_id": ctx.conversation_id})
        return item_id

    @staticmethod
    def without_term_index(vector_only: bool) -> Any:
        """The sealed term index offering no candidates while ``vector_only``: the embedding alone is measured."""
        from contextlib import nullcontext

        from motet.core.memory.redis_store import RedisStore

        return patch.object(RedisStore, "term_candidates", return_value=[]) if vector_only else nullcontext()

    @staticmethod
    def search(ctx: Any, question: str, *, since: Optional[datetime] = None, until: Optional[datetime] = None,
               vector_only: bool = False) -> Dict[str, Any]:
        """The search ``core.conversation_search`` runs (limit 5, the asking conversation left out).

        It calls the memory manager, not the agent's tool: scoring names the
        exchange or summary row each result came from (``memory_id``), and
        the tool returns the SDK's public result, which carries no row ids.
        ``since`` / ``until`` are the tool's window. ``vector_only`` runs the
        same search with the term index offering no candidates, to measure
        the embedding alone.
        """
        t0 = time.perf_counter()
        try:
            with Surfaces.without_term_index(vector_only):
                result = ctx.memory.search_conversations(question, limit=5, since=since, until=until,
                                                         exclude_conversation=ctx.conversation_id, motet_context=ctx)
        except Exception as exc:  # noqa: BLE001 - a raising search is a failed step, reported
            return {"results": [], "latency_ms": (time.perf_counter() - t0) * 1000.0,
                    "error": f"{type(exc).__name__}: {exc}"}
        return {"results": list(result.get("results") or []), "latency_ms": (time.perf_counter() - t0) * 1000.0,
                "error": None}

    @staticmethod
    def is_recalled(ctx: Any, memory_id: str, text: str) -> bool:
        """Whether a row is still found by recall when asked with its own text, superseded facts included."""
        facts = ctx.memory.recall(query=text, limit=20, include_superseded=True)
        return any(fact.id == memory_id for fact in facts)


# ---------------------------------------------------------------------------
# Running scenarios
# ---------------------------------------------------------------------------


@dataclass
class ScenarioRun:
    suite: Suite
    scenario: Scenario
    world: World
    run_tag: str
    index: int
    cassette: Optional[Cassette] = None
    recorder: Optional[DirectModel] = None

    def __post_init__(self) -> None:
        self.ledger = Ledger()
        self._tenants: Dict[str, str] = {}

    def tenant_id(self, symbol: str) -> str:
        if symbol not in self._tenants:
            tenant = f"memeval-{self.run_tag}-{self.index:02d}-{symbol}"
            self.world.add_tenant(tenant)
            self._tenants[symbol] = tenant
        return self._tenants[symbol]

    def ctx(self, scope: Scope, conv: str) -> Any:
        tenant, project, person = scope
        return self.world.context(
            tenant_id=self.tenant_id(tenant), project_id=project, principal_id=person,
            conversation_id=f"memeval-{self.run_tag}-{self.scenario.id}-{conv}",
        )

    def owner_ctx(self, key: str) -> Any:
        return self.ctx(self.ledger.by_key[key].scope, "check")

    def run(self) -> ScenarioResult:
        defaults = self.suite.defaults
        home: Scope = (defaults.tenant, defaults.project, defaults.person)
        if self.scenario.background:
            ctx = self.ctx(home, "bg")
            for key, text in self.suite.background.items():
                self.ledger.add(key, Surfaces.remember(ctx, text), scope=home, episode=False, text=text)
        steps = [self._step(i + 1, step) for i, step in enumerate(self.scenario.steps)]
        steps = [s for s in steps if s is not None]
        target = self.scenario.target.model_dump(exclude_none=True) if self.scenario.target else None
        return ScenarioResult(self.scenario.id, self.scenario.category, self.scenario.longmemeval, target, steps)

    def _step(self, index: int, step: Step) -> Optional[StepResult]:
        scope = self.suite.scope(step)
        ctx = self.ctx(scope, step.conv)
        kind = step.kind
        if kind in ("remember", "reply", "episode"):
            text = step.stored_text or ""
            if kind == "remember":
                memory_id = Surfaces.remember(ctx, text, subject=step.subject, kind=step.fact_kind,
                                              pinned=step.pinned, safety=step.safety)
            elif kind == "reply":
                memory_id = Surfaces.store_reply(ctx, text)
            else:
                memory_id = Surfaces.store_user_message(ctx, text)
            self.ledger.add(step.stored_key or "", memory_id, scope=scope, episode=kind != "remember", text=text)
            return None
        if kind == "facts":
            from tests.evaluation.memory.scale import facts_for

            ids = Surfaces.store_facts(self.world, ctx, step.facts or "", step.count or 0, step.seed)
            texts = {f.key: f.text for f in facts_for(step.facts or "", step.count or 0,
                                                      *([step.seed] if step.seed is not None else []))}
            for key, memory_id in ids.items():
                self.ledger.add(key, memory_id, scope=scope, episode=False, text=texts[key])
            return None
        if kind == "exchanges":
            from tests.evaluation.memory.scale import DEFAULT_SEED, exchanges_for

            turns = exchanges_for(step.exchanges or "", step.count or 0, DEFAULT_SEED if step.seed is None else step.seed)
            now = time.time()
            for n, turn in enumerate(turns):
                # Each generated turn in its own conversation, as the person's chats would be.
                turn_ctx = self.ctx(scope, f"{step.conv}-{n}")
                turn_id = f"memeval-{self.run_tag}-{self.scenario.id}-x{index}-{n}"
                memory_id = Surfaces.index_exchange(turn_ctx, turn.user, turn.agent, at=now - 86400.0 * turn.days_ago,
                                                    turn_id=turn_id)
                self.ledger.add(turn.key, memory_id or f"not-indexed-{index}-{n}", scope=scope, episode=True,
                                text=f"{turn.user}\n{turn.agent}")
            return None
        if kind == "exchange":
            tenant, project, person = scope
            if not step.remember_chat:
                from motet.core.conversations.registry import set_memory_extraction_sync

                set_memory_extraction_sync(project, self.tenant_id(tenant), person, ctx.conversation_id, False,
                                           create=True, agent_id="core.default", surface_id="memeval")
            at = time.time() - 86400.0 * float(step.days_ago or 0)
            turn_id = f"memeval-{self.run_tag}-{self.scenario.id}-x{index}"
            if step.searched:
                memory_id = Surfaces.after_searched_turn(ctx, step.user or "", step.agent or "", at=at,
                                                         turn_id=turn_id)
            else:
                memory_id = Surfaces.index_exchange(ctx, step.user or "", step.agent or "", at=at, turn_id=turn_id)
            self.ledger.add(step.stored_key or "", memory_id or f"not-indexed-{index}", scope=scope, episode=True,
                            text=step.stored_text or "")
            return None
        if kind == "project_fact":
            text = step.fact or ""
            written = Surfaces.project_fact(self.world, ctx, text, by=step.by or "admin", subject=step.subject,
                                            kind=step.fact_kind, policy=step.policy)
            self.ledger.add(step.stored_key or "", written["id"] or f"refused-{index}", scope=scope, episode=False,
                            text=text, project=True)
            return score_project_fact(step, index, self.ledger, state=written["state"],
                                      conflicts_with=written["conflicts_with"], error=written.get("error"))
        if kind == "approve":
            row = self.ledger.by_key[step.approve or ""]
            try:
                Surfaces.approve(self.world, ctx, row.memory_id)
                return None
            except Exception as exc:  # noqa: BLE001 - a raising surface is a failed step, reported
                return StepResult(index=index, kind="approve", text=step.approve or "", passed=False,
                                  failures=[f"approve failed: {type(exc).__name__}: {exc}"])
        if kind == "summary":
            memory_id = Surfaces.store_summary(ctx, step.agent or "")
            self.ledger.add(step.stored_key or "", memory_id, scope=scope, episode=True, text=step.agent or "")
            return None
        if kind == "search":
            now = datetime.now(timezone.utc)
            since = now - timedelta(days=step.since_days_ago) if step.since_days_ago is not None else None
            until = now - timedelta(days=step.until_days_ago) if step.until_days_ago is not None else None
            try:
                seen = Surfaces.search(ctx, step.search or "", since=since, until=until, vector_only=step.vector_only)
            except Exception as exc:  # noqa: BLE001 - a raising surface is a failed step, reported
                seen = {"results": [], "latency_ms": None, "error": f"{type(exc).__name__}: {exc}"}
            return score_search(step, index, self.ledger, asker=scope, results=seen["results"],
                                latency_ms=seen["latency_ms"], error=seen["error"])
        if kind == "turn":
            return self._turn(index, step, scope, ctx)
        if kind == "ask":
            question = step.ask or ""
            try:
                with Surfaces.without_term_index(step.vector_only):
                    seen = (Surfaces.turn_recall(ctx, question) if step.via == "turn"
                            else Surfaces.recall_tool(ctx, question))
            except Exception as exc:  # noqa: BLE001 - a raising surface is a failed step, reported
                seen = {"ranked": [], "returned": [], "latency_ms": None, "error": f"{type(exc).__name__}: {exc}"}
            result = score_ask(step, index, self.ledger, asker=scope, ranked=seen["ranked"],
                               returned=seen["returned"], latency_ms=seen["latency_ms"], error=seen["error"],
                               injected_tokens=seen.get("injected_tokens"), instructions=seen.get("instructions") or ())
            if isinstance(step.expect, AskExpect) and step.expect.labels:
                result = check_labels(result, step, self.ledger, str(seen.get("block") or ""))
            return result
        # forget
        ids = [self.ledger.by_key[k].memory_id for k in step.forget_keys]
        try:
            tool_result = Surfaces.forget(ctx, memory_ids=ids, description=step.forget_description,
                                          subject=step.subject)
        except Exception as exc:  # noqa: BLE001
            tool_result = {"error": f"{type(exc).__name__}: {exc}"}
        expect = step.expect
        named = list(getattr(expect, "forgotten", [])) + list(getattr(expect, "kept", []))
        present = {k: Surfaces.is_recalled(self.owner_ctx(k), self.ledger.by_key[k].memory_id,
                                           self.ledger.by_key[k].text) for k in named}
        return score_forget(step, index, self.ledger, asker=scope, present_after=present, tool_result=tool_result)

    def _turn(self, index: int, step: Step, scope: Scope, ctx: Any) -> StepResult:
        """Background extraction over something said in passing: ``after_turn``, then the command's body.

        The model's answer is replayed from the cassette (or recorded live
        with ``--record-extraction``); the facts written take the step's
        keys in order, and any extra ones take ``<step>_extra<n>``.
        """
        from motet.core.commands.builtin import memory_extraction as cmd
        from motet.core.conversations.registry import set_memory_extraction_sync
        from motet.core.types import Message

        tenant, project, person = scope
        ctx.agent_id = "core.default"
        ctx.task_id = f"memeval-{self.run_tag}-{self.scenario.id}-turn{index}"
        if not step.remember_chat:
            set_memory_extraction_sync(project, self.tenant_id(tenant), person, ctx.conversation_id, False,
                                       create=True, agent_id="core.default", surface_id="memeval")
        messages = ([Message(role="assistant", content=step.context)] if step.context else []) + [
            Message(role="user", content=step.turn or "")]
        tools = [{"tool_name": step.tool.name, "status": "success", "preview": step.tool.result}] if step.tool else None
        captured: List[Any] = []
        inline = ctx.dispatch
        ctx.dispatch = lambda pairs: captured.extend(pairs) or ["captured"]
        after_turn_ms: List[float] = []
        work_ms: List[float] = []
        try:
            # What finalize_turn adds before the turn's end (after_turn: one dispatched core.memory_after_turn),
            # then that command's body on real Valkey (the policy, the chat's switch, the summary schedule, the
            # person's due summaries). Every dispatch is captured here.
            for repeat in range(1 + AFTER_TURN_REPEATS):
                captured.clear()
                t0 = time.perf_counter()
                result = cmd.after_turn(ctx, messages=messages, agent_id="core.default", root_turn=True,
                                        tool_summaries=tools)
                after_turn_ms.append((time.perf_counter() - t0) * 1000.0)
                handed = [data for command, data in captured if getattr(command, "__name__", "") == "memory_after_turn"]
                captured.clear()
                t0 = time.perf_counter()
                work = cmd.run_after_turn(ctx, handed[0]) if handed else {"skipped": result.get("skipped")}
                work_ms.append((time.perf_counter() - t0) * 1000.0)
                if repeat == 0:
                    queued, first = {**result, **work}, list(captured)
            captured[:] = first
        finally:
            ctx.dispatch = inline
        key = f"{self.scenario.id}:{index}"
        report: Dict[str, Any] = {"outcome": queued.get("skipped") or "not_dispatched", "facts_written": 0,
                                  "after_turn_ms": [round(ms, 2) for ms in after_turn_ms],
                                  "after_turn_work_ms": [round(ms, 2) for ms in work_ms]}
        error = queued.get("error")
        for command, data in captured:
            if getattr(command, "__name__", "") != "memory_extract":
                continue
            cassette = self.cassette or Cassette()
            call = cassette.recorder(key, self.recorder) if self.recorder else cassette.replay(key)
            try:
                report = dict(cmd.extract_turn(ctx, data, call_model=call))
            except Exception as exc:  # noqa: BLE001 - a failed extraction is a failed step
                error = f"{type(exc).__name__}: {exc}"
            if report.get("outcome") == "model_failed":
                # The command completes when the model call fails; the step still failed.
                error = f"model_failed ({report.get('error_code')}): {report.get('error')}"
            if key in cassette.missing:
                error = f"no recorded answer for {key} (run with --record-extraction)"
            report["stale"] = key in cassette.stale
            report["after_turn_ms"] = [round(ms, 2) for ms in after_turn_ms]
            report["after_turn_work_ms"] = [round(ms, 2) for ms in work_ms]
        written = [w for w in report.get("written") or []
                   if w.get("op") not in ("NOOP", "FORGET") and not w.get("already") and not w.get("duplicate_of")]
        forgotten_ids = {str(i) for w in report.get("written") or [] if w.get("op") == "FORGET"
                         for i in [*(w.get("ids") or []), *(w.get("cascaded") or [])]}
        forgotten_keys = [k for k, entry in self.ledger.by_key.items() if entry.memory_id in forgotten_ids]
        report["facts_written"] = len(written)
        kv = self.world.manager._scoped_kv_store(ctx)
        written_keys: List[str] = []
        held_keys: List[str] = []
        safety_keys: List[str] = []
        for n, entry in enumerate(written):
            fact_key = step.keys[n] if n < len(step.keys) else f"{self.scenario.id}_t{index}_extra{n}"
            row = kv.get(str(entry["id"]))
            self.ledger.add(fact_key, str(entry["id"]), scope=scope, episode=False, text=row.content if row else "")
            written_keys.append(fact_key)
            if row is not None and row.fact is not None and row.fact.held:
                held_keys.append(fact_key)
            if row is not None and row.fact is not None and row.fact.safety_critical and row.fact.pinned:
                safety_keys.append(fact_key)
        # Explicit pins: what this turn wrote, and earlier keys it names (a NOOP pins a stored fact).
        expect = step.expect if isinstance(step.expect, TurnExpect) else TurnExpect()
        earlier = [k for k in expect.pinned if k not in written_keys and k in self.ledger.by_key]
        pinned_keys: List[str] = []
        for fact_key in [*written_keys, *earlier]:
            row = kv.get(self.ledger.by_key[fact_key].memory_id)
            if row is not None and row.fact is not None and row.fact.pinned_explicitly:
                pinned_keys.append(fact_key)
        return score_turn(step, index, report, held_keys=held_keys, written_keys=written_keys, error=error,
                          safety_keys=safety_keys, pinned_keys=pinned_keys, forgotten_keys=forgotten_keys)


def _run_one(suite: Suite, scenario: Scenario, world: World, run_tag: str, index: int,
             cassette: Optional[Cassette] = None, recorder: Optional[DirectModel] = None) -> ScenarioResult:
    """One scenario; a surface that raises outside a question or forget fails the scenario, not the run."""
    try:
        return ScenarioRun(suite, scenario, world, run_tag, index, cassette, recorder).run()
    except Exception as exc:  # noqa: BLE001 - reported as the scenario's failure
        error = f"{type(exc).__name__}: {exc}"
        target = scenario.target.model_dump(exclude_none=True) if scenario.target else None
        crashed = StepResult(index=0, kind="setup", text="", passed=False, failures=[f"scenario raised: {error}"], error=error)
        return ScenarioResult(scenario.id, scenario.category, scenario.longmemeval, target, [crashed])


def _memory_settings() -> Dict[str, Any]:
    try:
        from motet.core.memory import constants
    except Exception:  # noqa: BLE001
        return {}
    from motet.core.memory.floors import floors

    model = os.environ.get("MOTET_EMBEDDING_MODEL") or None
    floor = floors(model)
    names = ("RECALL_MIN_KEYWORD_RELEVANCE", "FACT_TOKENS_PER_TURN", "PINNED_FACTS_PER_TURN")
    return {"embedding_model": model or "configured", **{n.lower(): getattr(constants, n) for n in names if hasattr(constants, n)},
            **{f"floor_{name}": value for name, value in vars(floor).items()}}


def run_layer1(
    *,
    only: Optional[Sequence[str]] = None,
    keep: bool = False,
    endpoint: Optional[str] = None,
    record_extraction: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the scenarios and return the report.

    ``record_extraction`` (``provider:model``) calls that model live for
    every turn step and saves its answers to the cassette; otherwise turn
    steps replay the cassette.
    """
    endpoint = endpoint or embedding_endpoint()
    check_embedding_server(endpoint)
    suite = load_scenarios()
    scenarios = [s for s in suite.scenarios if not only or s.id in only]
    unknown = sorted(set(only or []) - {s.id for s in suite.scenarios})
    if unknown:
        raise ValueError(f"unknown scenario ids: {unknown}")

    from tests.fixtures.record_families import memory_records

    world = World(endpoint)
    run_tag = uuid.uuid4().hex[:6]
    cassette = Cassette.load()
    recorder = DirectModel(*record_extraction.split(":", 1)) if record_extraction else None
    results: List[ScenarioResult] = []
    started = time.perf_counter()
    # In-memory platform records (tenant keys among them): the run touches
    # no shared Postgres and does not depend on its migration state.
    with memory_records():
        try:
            world.warm_up()
            for index, scenario in enumerate(scenarios):
                results.append(_run_one(suite, scenario, world, run_tag, index, cassette, recorder))
        finally:
            cleaned = 0 if keep else world.cleanup()
    if recorder is not None:
        cassette.save(recorder.label)
    metrics = summarize(results)
    return {
        **run_identity(),
        "layer": 1,
        "environment": {
            "embedding_endpoint": endpoint,
            "embedding_model": getattr(world.embedder, "default_model", None),
            "where": os.environ.get("MOTET_MEMORY_EVAL_WHERE", "docker test stack (test-runner)"),
            "run_tag": run_tag,
            "seconds": round(time.perf_counter() - started, 1),
            "keys_cleaned": cleaned,
            "extraction_answers": f"recorded live ({recorder.label})" if recorder else
            f"replayed from {cassette.path.name}",
        },
        "settings": {**_memory_settings(), "inject_k": INJECT_K, "retrieve_k": RETRIEVE_K},
        "budgets": {"turn_recall_p50_ms": BUDGET_P50_MS, "turn_recall_p95_ms": BUDGET_P95_MS},
        "metrics": metrics,
        "by_category": by_category(results),
        "cases": {r.id: r.to_case() for r in results},
    }


# ---------------------------------------------------------------------------
# Printing
# ---------------------------------------------------------------------------


def render(report: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> str:
    m = report["metrics"]
    b = (baseline or {}).get("metrics", {})
    rows = []
    for name in ("scenarios_passed", "recall_at_3", "recall_at_5", "precision", "abstention",
                 "forbidden_returned", "isolation_violations", "replies_returned", "step_errors",
                 "turn_recall_p50_ms", "turn_recall_p95_ms", "recall_tool_p50_ms", "recall_tool_p95_ms",
                 "injected_tokens_mean", "injected_tokens_max", "extraction_turns_passed",
                 "extraction_facts_written", "extraction_cost_per_1000_turns_usd", "after_turn_p50_ms",
                 "after_turn_p95_ms", "after_turn_work_p50_ms", "after_turn_work_p95_ms", "search_passed",
                 "search_recall", "search_precision", "search_p50_ms", "search_p95_ms", "recall_vector_only_at_5",
                 "search_scale_recall",
                 "search_scale_vector_only_recall", "search_scale_p50_ms", "search_scale_p95_ms"):
        value = m.get(name)
        shown = f"{value}/{m['scenarios_total']}" if name == "scenarios_passed" else fmt(value)
        budget = {"turn_recall_p50_ms": BUDGET_P50_MS, "turn_recall_p95_ms": BUDGET_P95_MS}.get(name)
        rows.append([name, shown, fmt(b.get(name)), fmt(budget) if budget else ""])
    out = [f"Memory evaluation, layer 1 — {report['date']} at {report['commit']} ({report['environment']['where']})", "",
           markdown_table(["metric", "now", "baseline", "budget"], rows), ""]
    cat_rows = [[name, f"{c['scenarios_passed']}/{c['scenarios_total']}", fmt(c["recall_at_3"]),
                 fmt(c["recall_at_5"]), fmt(c["precision"])] for name, c in report["by_category"].items()]
    out += [markdown_table(["category", "passed", "recall@3", "recall@5", "precision"], cat_rows), ""]
    case_rows = []
    for case_id, case in report["cases"].items():
        target = case.get("target") or {}
        tag = f"phase {target['phase']}" if "phase" in target else target.get("gap", "")
        case_rows.append([case_id, "pass" if case["passed"] else "FAIL", tag,
                          "; ".join(case["failures"])[:160]])
    out += [markdown_table(["scenario", "result", "target", "why"], case_rows), ""]
    out += diff_lines(compare_to_baseline(report, baseline))
    return "\n".join(out)


def gate_problems(report: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> List[str]:
    """Why a run should fail CI: leaks, returned replies, regressions against the baseline."""
    m = report["metrics"]
    problems = []
    if m["isolation_violations"]:
        problems.append(f"{m['isolation_violations']} isolation violation(s)")
    if m["replies_returned"]:
        problems.append(f"{m['replies_returned']} reply/episode row(s) returned as facts")
    regressions = compare_to_baseline(report, baseline)["regressions"]
    if regressions:
        problems.append("regressed: " + ", ".join(regressions))
    return problems


def _quiet_logs() -> None:
    import structlog

    logging.basicConfig(level=logging.WARNING)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Memory evaluation, layer 1 (retrieval, no model)")
    parser.add_argument("--scenario", action="append", help="Run only this scenario id (repeatable)")
    parser.add_argument("--keep", action="store_true", help="Keep the run's tenants (index and rows)")
    parser.add_argument("--report", type=Path, default=LATEST_PATH, help="Where to write the JSON report")
    parser.add_argument("--write-baseline", action="store_true", help="Also write the report as the baseline")
    parser.add_argument("--record-extraction", nargs="?", const="anthropic:claude-haiku-5-5", default=None,
                        metavar="PROVIDER:MODEL",
                        help="Call this extraction model live for turn steps and save its answers to the cassette "
                             "(needs its MOTET_<PROVIDER>_API_KEY; spends a few cents at most)")
    args = parser.parse_args(argv)
    _quiet_logs()
    try:
        report = run_layer1(only=args.scenario, keep=args.keep, record_extraction=args.record_extraction)
    except EmbeddingUnavailable as exc:
        print(f"layer 1 cannot run: {exc}", file=sys.stderr)
        return 2
    baseline = load_report(BASELINE_PATH)
    write_report(args.report, report)
    if args.write_baseline:
        write_report(BASELINE_PATH, report)
    print(render(report, baseline))
    print(f"\nreport: {args.report}")
    problems = gate_problems(report, None if args.write_baseline else baseline)
    for problem in problems:
        print(f"GATE: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
