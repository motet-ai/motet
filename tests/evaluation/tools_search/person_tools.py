"""
Motet - Tool search evaluation, the per-person case

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Two people whose own MCP servers list tools the evaluation's catalog
    lacks (added tools), and the questions that should find them. Layer 1
    (``layer1.py``) embeds each person's added tools the way a worker's
    listing does (``motet.core.mcp.person_tool_vectors``, under the keyed
    vector transform), builds each person's side pool
    (``motet.core.mcp.person_tool_search.PersonToolPool``) and asks:

    - every person question as its person: is the added tool in the top 5,
      hybrid, vector-only and keyword-only (the keyword rank is where a
      word only an added tool has shows its weight);
    - every person question as the other person: the tool must be nowhere
      in what the search returns (a leak fails the run);
    - every catalog question again as each person: recall at 5 with a side
      pool beside the catalog, and the questions an added tool pushed out
      of the top 5.

    This module holds the data and the scoring; it reaches no service.

Dependencies:
    - tests.evaluation.tools_search.catalog: the catalog the added tools must not be in

Usage:
    from tests.evaluation.tools_search.person_tools import PEOPLE, PERSON_QUERIES, summarize_person_case

Notes:
    - The tools are fiction written for the evaluation, in the shape a
      server's ``tools/list`` gives (``name``, ``description``,
      ``inputSchema``). Several share a verb or a subject with a catalog
      tool, so the added tool has to outrank a real neighbour.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

TOP_K = 5


def _tool(name: str, description: str, **params: str) -> Dict[str, Any]:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object",
                            "properties": {k: {"type": "string", "description": v} for k, v in params.items()}}}


# {person: {server: [tool as its server lists it]}}
PEOPLE: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
    "eval-ana": {
        "github": [
            _tool("create_gist", "Publish a snippet of text or code as a gist under the signed-in account, public or "
                  "secret.", content="The snippet", filename="Its file name", visibility="public or secret"),
            _tool("list_codespaces", "List the account's cloud development environments (codespaces) with their "
                  "state and machine size.", state="Only environments in this state"),
            _tool("rerun_workflow_job", "Run a failed continuous-integration job of a workflow run again.",
                  run_id="The workflow run", job="The job to run again"),
        ],
        "slack": [
            _tool("schedule_message", "Schedule a message to be posted to a channel at a later time.",
                  channel="The channel", text="The message", post_at="When to post it"),
            _tool("set_status", "Set the signed-in person's status text and emoji, with an optional expiry.",
                  text="Status text", emoji="Status emoji", expires="When it clears"),
        ],
    },
    "eval-ben": {
        "stripe": [
            _tool("create_coupon", "Create a discount coupon customers can redeem at checkout, as a percentage or "
                  "an amount off.", percent_off="Percentage off", duration="once, repeating or forever"),
            _tool("list_disputes", "List chargebacks and payment disputes raised against the account, newest first.",
                  status="Only disputes in this state"),
        ],
        "zendesk": [
            _tool("merge_tickets", "Merge duplicate support tickets into one, keeping the conversation of each.",
                  target_id="The ticket to keep", source_ids="The tickets merged into it"),
            _tool("apply_quoglin_macro", "Apply a quoglin macro to a ticket.", ticket_id="The ticket",
                  macro="The macro"),
        ],
    },
}


@dataclass(frozen=True)
class PersonQuery:
    """One question, the person who asks it and the added tool that answers."""

    id: str
    person: str
    query: str
    expect: str


PERSON_QUERIES: List[PersonQuery] = [
    PersonQuery("ana_gist", "eval-ana", "share this code snippet publicly as a gist", "mcp.github.create_gist"),
    PersonQuery("ana_codespaces", "eval-ana", "which cloud dev environments do I have running",
                "mcp.github.list_codespaces"),
    PersonQuery("ana_rerun_ci", "eval-ana", "the build failed, run that CI job again",
                "mcp.github.rerun_workflow_job"),
    PersonQuery("ana_schedule_slack", "eval-ana", "post this to the ops channel tomorrow at nine",
                "mcp.slack.schedule_message"),
    PersonQuery("ana_status", "eval-ana", "mark me as out sick until Monday", "mcp.slack.set_status"),
    PersonQuery("ben_coupon", "eval-ben", "make a 20 percent discount code for the spring sale",
                "mcp.stripe.create_coupon"),
    PersonQuery("ben_disputes", "eval-ben", "show me the chargebacks we got this month", "mcp.stripe.list_disputes"),
    PersonQuery("ben_merge_tickets", "eval-ben", "these two support tickets are duplicates, combine them",
                "mcp.zendesk.merge_tickets"),
    # A word only this added tool has: the keyword half's weight for a token the catalog's table never saw.
    PersonQuery("ben_quoglin", "eval-ben", "quoglin", "mcp.zendesk.apply_quoglin_macro"),
]


def added_names(person: str) -> List[str]:
    """The canonical names of one person's added tools."""
    return [f"mcp.{server}.{tool['name']}" for server, tools in PEOPLE[person].items() for tool in tools]


def other_people(person: str) -> List[str]:
    return [p for p in PEOPLE if p != person]


class EvalKeys:
    """A tenant key for the run's vector transform (the ranking does not depend on which key it is)."""

    def get_tenant_key(self, tenant_id: str) -> bytes:
        return hashlib.sha256(f"tools-search-eval:{tenant_id}".encode("utf-8")).digest()

    def derivation_key(self, tenant_id: str) -> Tuple[int, bytes]:
        """The key the vector transform derives from, at version 1 (the run never rotates it)."""
        return 1, self.get_tenant_key(tenant_id)


def _rank(ranked: Sequence[str], name: str, at: int = TOP_K) -> Optional[int]:
    for pos, found in enumerate(ranked[:at], start=1):
        if found == name:
            return pos
    return None


def score_person_query(query: PersonQuery, *, ranked_hybrid: Sequence[str], ranked_vector: Sequence[str],
                       ranked_keyword: Sequence[str], seen_by_others: Dict[str, Sequence[str]]) -> Dict[str, Any]:
    """One person question's case: the tool's rank on each path, and who else was returned it.

    ``seen_by_others``: each other person's full answer to the same question (no two people here have an
    added tool of the same name, so the name in another person's answer is a leak).
    """
    leaked_to = sorted(person for person, ranked in seen_by_others.items() if query.expect in ranked)
    case = {"person": query.person, "query": query.query, "expected": query.expect,
            "rank_hybrid": _rank(ranked_hybrid, query.expect), "rank_vector": _rank(ranked_vector, query.expect),
            "rank_keyword": _rank(ranked_keyword, query.expect, at=len(ranked_keyword)),
            "ranked_hybrid": list(ranked_hybrid[:TOP_K]), "leaked_to": leaked_to}
    case["passed"] = case["rank_hybrid"] is not None and not leaked_to
    return case


def summarize_person_case(cases: Dict[str, Dict[str, Any]], *, catalog_ranks: Dict[str, Optional[int]],
                          catalog_ranks_with_pool: Dict[str, Dict[str, Optional[int]]]) -> Dict[str, Any]:
    """The per-person metrics.

    ``catalog_ranks``: each catalog question's tools-only rank at 5 (None for
    a miss). ``catalog_ranks_with_pool``: the same per person, asked with
    that person's side pool.
    """
    def ratio(hits: int, total: int) -> Optional[float]:
        return round(hits / total, 4) if total else None

    ranks = [c["rank_hybrid"] for c in cases.values()]
    vector = [c["rank_vector"] for c in cases.values()]
    pooled: List[Tuple[str, str, Optional[int]]] = [(person, qid, rank)
                                                    for person, by_query in catalog_ranks_with_pool.items()
                                                    for qid, rank in by_query.items()]
    displaced = sorted({f"{qid} (as {person})" for person, qid, rank in pooled
                        if rank is None and catalog_ranks.get(qid) is not None})
    return {
        "person_queries": len(cases),
        "person_recall_at_5": ratio(sum(1 for r in ranks if r is not None), len(ranks)),
        "person_recall_at_1": ratio(sum(1 for r in ranks if r == 1), len(ranks)),
        "person_vector_only_recall_at_5": ratio(sum(1 for r in vector if r is not None), len(vector)),
        "person_leaks": sum(len(c["leaked_to"]) for c in cases.values()),
        "recall_at_5_with_person_tools": ratio(sum(1 for _p, _q, rank in pooled if rank is not None), len(pooled)),
        "displaced_by_person_tools": displaced,
    }


__all__ = ["EvalKeys", "PEOPLE", "PERSON_QUERIES", "PersonQuery", "TOP_K", "added_names", "other_people",
           "score_person_query", "summarize_person_case"]
