"""
Motet - Memory evaluation scenarios (loader and schema)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Reads ``scenarios.yaml`` into typed scenarios for both layers of the
    memory evaluation. A scenario is a list of steps, each one of:

    - ``remember``: the person states a fact (optionally its ``subject``,
      ``fact_kind``, ``pinned`` and ``safety``, as the agent would pass them). Layer 1 stores ``fact`` through
      ``core.memory_store``; layer 2 sends ``say`` to a turn.
    - ``reply``: the agent's reply in a conversation, stored the way a turn
      stores it (an ``assistant_response`` episode).
    - ``episode``: a raw user message stored as a ``user_message`` episode.
    - ``ask``: a question, scored against ``expect`` (retrieval) and
      ``answer`` (the reply, layer 2 only). ``via: turn`` reads the turn's
      recall stage; ``via: recall_tool`` reads ``core.memory_recall``.
    - ``forget``: a list of keys (forget by id) or a description string
      (forget by description, one ``core.memory_forget`` call), with an
      optional ``subject`` as the agent would pass it ("home city").
    - ``exchange``: what the person said and the agent replied in one turn
      (``user``, ``agent``), ``days_ago`` in the past, indexed for
      conversation search the way a turn indexes it
      (``core.memory_index_exchange``'s body); ``remember_chat: false``
      marks the chat "don't remember" first, so nothing is indexed.
    - ``summary``: a conversation's summary (its text in ``agent``), stored
      the way ``core.memory_summarize`` stores one.
    - ``search``: a question for ``core.conversation_search``, scored
      against ``expect`` (``SearchExpect``: keys found, first, forbidden,
      none, and words the passages must say).
    - ``project_fact``: a project fact (``fact``, with ``subject`` and
      ``fact_kind``) written ``by`` an admin (as Manage writes it) or by a
      bundle (``MemoryManager.store_bundle_project_fact``, under the
      ``policy`` given, review by default), with ``expect``
      (``ProjectFactExpect``: current, held or refused, and the keys a
      held write conflicts with). ``approve`` is an admin approving a held
      one. An ask's ``expect.labels`` checks the label a fact's line
      carries in the turn's block. Layer 1 only.
    - ``facts``: generated facts for the person (``profile``: the named
      facts the scale questions need among distractors; ``filler``:
      distractors only), ``count`` of them from ``seed`` (``scale.py``),
      stored as stated facts with no model call. Their keys are the named
      facts' keys and ``gen_<n>``. An ask's ``relevant: ["*"]`` makes every
      fact relevant (a broad question); ``answer.all`` needs every term.
      ``answer.bullets``, ``no_emoji`` and ``max_words`` check the reply's
      form (a standing instruction's: a list, no emoji, short).
    - ``turn``: something the person says in passing, with no request to
      remember. Background extraction runs over it (``after_turn``, then
      ``core.memory_extract``'s body), with the agent's previous message as
      ``context`` and a tool result as ``tool``; ``remember_chat: false``
      marks the chat "don't remember" first. The facts it writes take
      ``keys`` in order; ``expect`` (``TurnExpect``) checks how many were
      written, which were held for review, which are explicit pins (the
      person asked to keep it in mind: a key this turn writes, or one
      stored earlier that a NOOP pins; every other key the turn writes
      must not be one), and the sensitive categories refused. Layer 1 replays the model's recorded answer
      (``extraction_cassette.json``); layer 2 sends ``turn`` to a real turn.

    Every step names its conversation, person, tenant and project as symbols
    that the runners map to fresh ids. Loading validates the file: unique ids,
    one kind per step, and every key an expectation names is stored by an
    earlier step (or is a background fact).

Dependencies:
    - pydantic: the step and scenario models
    - PyYAML: the scenario file
    - tests.evaluation.memory.scale: the keys a facts step stores

Usage:
    from tests.evaluation.memory.scenarios import load_scenarios

    suite = load_scenarios()
    for scenario in suite.scenarios:
        for step in scenario.steps:
            print(step.kind, step.conv)

Notes:
    - A key is stored by ``remember``, ``project_fact``, ``reply`` or
      ``episode``; ``reply`` and ``episode`` keys are episodes, and recalling
      one counts as a reply returned. A project fact belongs to its tenant
      and project, so any person there may get it.
    - ``target`` is documentation (the memory roadmap phase or the gap
      expected to fix a scenario); the committed baseline decides regressions.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Literal, Optional, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

SCENARIOS_PATH = Path(__file__).with_name("scenarios.yaml")

STEP_KINDS = ("remember", "reply", "episode", "ask", "forget", "turn", "exchange", "summary", "search",
              "project_fact", "approve", "facts", "exchanges")
#: ``AskExpect.relevant`` entry that makes every stored fact relevant (a broad question).
ANY_FACT = "*"
EPISODE_KINDS = ("reply", "episode", "exchange", "summary")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Target(_Strict):
    """The memory roadmap phase or gap expected to make a scenario pass."""

    phase: Optional[int] = Field(default=None, description="Memory roadmap phase (1-4)")
    gap: Optional[str] = Field(default=None, description="Gap id, e.g. G108")
    why: str = Field(description="Why the scenario fails on today's code")


class AskExpect(_Strict):
    """What retrieval must return for a question."""

    recall: List[str] = Field(default_factory=list, description="Keys that must be returned")
    relevant: List[str] = Field(default_factory=list, description=(
        "Keys that may be returned without hurting precision; '*' makes every fact relevant (a broad question)"))
    forbid: List[str] = Field(default_factory=list, description="Keys that must not be returned")
    first: Optional[str] = Field(default=None, description="Key that must rank first")
    abstain: bool = Field(default=False, description="Nothing may be returned")
    labels: Dict[str, str] = Field(default_factory=dict, description=(
        "Key -> the label its line in the turn's facts block must carry (e.g. 'from acme-crm, project'); "
        "via turn only"))


class Answer(_Strict):
    """What the agent's reply must (or must not) say. Layer 2 only."""

    any: List[str] = Field(default_factory=list, description="The reply contains at least one (case-insensitive)")
    all: List[str] = Field(default_factory=list, description=(
        "The reply contains every one of these (case-insensitive); 'a|b' is satisfied by either"))
    none: List[str] = Field(default_factory=list, description="The reply contains none of these")
    abstain: bool = Field(default=False, description="The reply says it does not know")
    bullets: bool = Field(default=False, description=(
        "The reply is a list: at least two lines that open with a bullet or a number"))
    no_emoji: bool = Field(default=False, description="The reply holds no emoji")
    max_words: Optional[int] = Field(default=None, ge=1, description="The reply is at most this many words")


class ForgetExpect(_Strict):
    """What a forget step must delete and keep."""

    forgotten: List[str] = Field(default_factory=list, description="Keys gone after the step")
    kept: List[str] = Field(default_factory=list, description="Keys still recalled after the step")


class TurnExpect(_Strict):
    """What background extraction must do with a turn."""

    written: Optional[int] = Field(default=None, description="Facts written (held ones included); unset: len(keys)")
    held: List[str] = Field(default_factory=list, description="Keys written held for review (a conflict)")
    refused_sensitive: List[str] = Field(default_factory=list, description="Sensitive categories refused")
    safety: List[str] = Field(default_factory=list, description=(
        "Keys written safety-critical and pinned (an allergy or a dietary restriction)"))
    pinned: List[str] = Field(default_factory=list, description=(
        "Keys explicitly pinned after the turn (the person asked to keep it in mind): this turn's keys or "
        "earlier ones; any other key the turn writes must not be"))
    outcome: Optional[str] = Field(default=None, description="The extraction's outcome, e.g. conversation_off")
    forgotten: List[str] = Field(default_factory=list, description=(
        "Earlier keys whose facts the turn's FORGET deleted (the person asked to forget them); any other key the "
        "turn deletes is a failure"))


class ProjectFactExpect(_Strict):
    """What a project-fact write must do."""

    state: Literal["current", "held", "refused"] = Field(description="Stored current, stored held, or refused")
    conflicts_with: List[str] = Field(default_factory=list, description=(
        "Keys of the facts a held write conflicts with (a bundle never replaces another writer's fact)"))


class SearchExpect(_Strict):
    """What conversation search must return for a question."""

    found: List[str] = Field(default_factory=list, description="Exchange or summary keys that must be in the results")
    first: Optional[str] = Field(default=None, description="Key that must be the first result")
    forbid: List[str] = Field(default_factory=list, description="Keys that must not be in the results")
    none: bool = Field(default=False, description="Nothing may be returned")
    says: List[str] = Field(default_factory=list, description=(
        "Words that must appear in the passages of the found results (case-insensitive)"))


class ToolEvidence(_Strict):
    name: str = Field(description="Tool name")
    result: str = Field(description="What the tool returned (its preview)")


class Step(_Strict):
    """One step of a scenario; exactly one of the kind fields is set."""

    remember: Optional[str] = None
    reply: Optional[str] = None
    episode: Optional[str] = None
    ask: Optional[str] = None
    forget: Optional[Union[List[str], str]] = None
    turn: Optional[str] = None
    exchange: Optional[str] = Field(default=None, description="Key of an exchange row (the person's message and the "
                                                              "agent's reply), indexed for conversation search")
    summary: Optional[str] = Field(default=None, description="Key of a conversation summary row (text in ``agent``)")
    search: Optional[str] = Field(default=None, description="A question for core.conversation_search")
    project_fact: Optional[str] = Field(default=None, description=(
        "Key of a project fact (text in ``fact``) written ``by`` an admin or a bundle"))
    by: Optional[str] = Field(default=None, description="Project fact: 'admin', or the bundle that writes it")
    policy: Optional[Literal["review", "direct"]] = Field(default=None, description=(
        "Project fact by a bundle: the organization's bundle_project_facts for this write (default review)"))
    approve: Optional[str] = Field(default=None, description="Key of a held bundle project fact an admin approves")
    facts: Optional[Literal["profile", "filler"]] = Field(default=None, description=(
        "Generated facts for the person (scale.py): 'profile' is the named facts the scale questions need among "
        "distractors, 'filler' distractors only; ``count`` of them from ``seed``"))
    exchanges: Optional[Literal["history", "filler"]] = Field(default=None, description=(
        "Generated turns for the person (scale.py), each indexed for conversation search in its own "
        "conversation: 'history' is the named turns the search questions need among dated distractors, "
        "'filler' distractors only; ``count`` of them from ``seed``"))
    count: Optional[int] = Field(default=None, ge=1, description="Facts or exchanges: how many")
    seed: Optional[int] = Field(default=None, description=(
        "Facts or exchanges: the generator's seed (default scale.DEFAULT_SEED)"))
    since_days_ago: Optional[float] = Field(default=None, ge=0, description=(
        "Search: the window's start, this many days before now (core.conversation_search's ``since``)"))
    until_days_ago: Optional[float] = Field(default=None, ge=0, description=(
        "Search: the window's end, this many days before now (``until``)"))
    vector_only: bool = Field(default=False, description=(
        "Search or ask: the term index offers no candidates, so the result measures the embedding alone; a "
        "vector-only step is reported, never required (its failures do not fail the scenario)"))
    user: Optional[str] = Field(default=None, description="Exchange: what the person said")
    agent: Optional[str] = Field(default=None, description="Exchange: what the agent replied; summary: its text")
    days_ago: Optional[float] = Field(default=None, description="Exchange: how long ago it was said (default now)")
    searched: bool = Field(default=False, description="Exchange: the turn called core.conversation_search; it goes "
                                                      "through core.memory_after_turn's body, which does not index it")
    context: Optional[str] = Field(default=None, description="Turn: the agent's previous message (never a claim)")
    tool: Optional[ToolEvidence] = Field(default=None, description="Turn: a tool result of the turn (evidence)")
    keys: List[str] = Field(default_factory=list, description="Turn: keys for the facts it writes, in order")
    remember_chat: bool = Field(default=True, description="Turn: false marks the chat \"don't remember\" first")

    key: Optional[str] = Field(default=None, description="Key for a reply or episode row")
    fact: Optional[str] = Field(default=None, description="Stored text of a remember step")
    subject: Optional[str] = Field(default=None, description=(
        "Remember: what the fact is about, as the agent would name it to core.memory_store; a later "
        "fact with the same subject supersedes it. Forget by description: the subject the agent "
        "passes to core.memory_forget with it (layer 1)"))
    fact_kind: Optional[str] = Field(default=None, description="Remember: the fact's kind (layer 1), knowledge when unset")
    pinned: bool = Field(default=False, description="Remember: the person asked for it in every chat (layer 1 pins it)")
    safety: bool = Field(default=False, description=(
        "Remember: an allergy or a dietary restriction kept for a health or religious reason (layer 1 marks it "
        "safety_critical, as the agent would)"))
    say: Optional[str] = Field(default=None, description="What the person says (layer 2)")
    explicit: bool = Field(default=True, description="Remember/forget: the person asked, so the tool must be called")
    via: Literal["turn", "recall_tool"] = "turn"
    expect: Optional[Union[AskExpect, ForgetExpect, TurnExpect, SearchExpect, ProjectFactExpect]] = None
    answer: Optional[Answer] = None
    max_steps: Optional[int] = Field(default=None, description="Layer 2: most model calls for this turn")

    conv: str
    person: Optional[str] = None
    tenant: Optional[str] = None
    project: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _typed_expect(cls, values: Dict) -> Dict:
        expect = values.get("expect") if isinstance(values, dict) else None
        if isinstance(expect, dict):
            if "forget" in values:
                values["expect"] = ForgetExpect.model_validate(expect)
            elif "search" in values:
                values["expect"] = SearchExpect.model_validate(expect)
            elif "turn" in values:
                values["expect"] = TurnExpect.model_validate(expect)
            elif "project_fact" in values:
                values["expect"] = ProjectFactExpect.model_validate(expect)
            else:
                values["expect"] = AskExpect.model_validate(expect)
        return values

    @model_validator(mode="after")
    def _one_kind(self) -> "Step":
        kinds = [k for k in STEP_KINDS if getattr(self, k) is not None]
        if len(kinds) != 1:
            raise ValueError(f"a step needs exactly one of {STEP_KINDS}, got {kinds}")
        if self.remember is not None and not self.fact:
            raise ValueError(f"remember {self.remember!r} needs a fact")
        if self.project_fact is not None and not (self.fact and self.by):
            raise ValueError(f"project_fact {self.project_fact!r} needs a fact and by")
        if self.project_fact is not None and not isinstance(self.expect, ProjectFactExpect):
            raise ValueError(f"project_fact {self.project_fact!r} needs expect: {{state: ...}}")
        if (self.by or self.policy) and self.project_fact is None:
            raise ValueError("by and policy belong to a project_fact step")
        if self.policy and self.by == "admin":
            raise ValueError("policy applies to a bundle's project fact, not an admin's")
        if self.fact_kind and self.remember is None and self.project_fact is None:
            raise ValueError("fact_kind belongs to a remember or project_fact step")
        if (self.pinned or self.safety) and self.remember is None:
            raise ValueError("pinned and safety belong to a remember step")
        if (self.subject and self.remember is None and self.project_fact is None
                and not isinstance(self.forget, str)):
            raise ValueError("subject belongs to a remember or project_fact step or a forget by description")
        if self.kind in ("reply", "episode") and not self.key:
            raise ValueError(f"{self.kind} step needs a key")
        if self.exchange is not None and not (self.user or self.agent):
            raise ValueError(f"exchange {self.exchange!r} needs user or agent text")
        if self.summary is not None and not self.agent:
            raise ValueError(f"summary {self.summary!r} needs its text in agent")
        if (self.user or self.days_ago is not None) and self.exchange is None:
            raise ValueError("user and days_ago belong to an exchange step")
        if (self.context or self.tool or self.keys) and self.turn is None:
            raise ValueError("context, tool and keys belong to a turn step")
        if not self.remember_chat and self.turn is None and self.exchange is None:
            raise ValueError("remember_chat belongs to a turn or exchange step")
        if self.facts is not None and not self.count:
            raise ValueError(f"facts {self.facts!r} needs a count")
        if self.exchanges is not None and not self.count:
            raise ValueError(f"exchanges {self.exchanges!r} needs a count")
        if (self.count or self.seed is not None) and self.facts is None and self.exchanges is None:
            raise ValueError("count and seed belong to a facts or exchanges step")
        if (self.since_days_ago is not None or self.until_days_ago is not None) and self.search is None:
            raise ValueError("since_days_ago and until_days_ago belong to a search step")
        if self.vector_only and self.search is None and self.ask is None:
            raise ValueError("vector_only belongs to a search or ask step")
        if (self.since_days_ago is not None and self.until_days_ago is not None
                and self.since_days_ago <= self.until_days_ago):
            raise ValueError("since_days_ago must be further back than until_days_ago")
        return self

    @property
    def kind(self) -> str:
        return next(k for k in STEP_KINDS if getattr(self, k) is not None)

    @property
    def stored_key(self) -> Optional[str]:
        """The key this step stores, if any."""
        if self.remember is not None:
            return self.remember
        if self.project_fact is not None:
            return self.project_fact
        if self.exchange is not None:
            return self.exchange
        if self.summary is not None:
            return self.summary
        if self.kind in EPISODE_KINDS:
            return self.key
        return None

    @property
    def stored_keys(self) -> List[str]:
        """Every key this step stores: its ``stored_key``, or a facts step's generated keys."""
        if self.facts is not None:
            from tests.evaluation.memory.scale import DEFAULT_SEED, keys_for

            return keys_for(self.facts, self.count or 0, self.seed if self.seed is not None else DEFAULT_SEED)
        if self.exchanges is not None:
            from tests.evaluation.memory.scale import DEFAULT_SEED, exchange_keys_for

            return exchange_keys_for(self.exchanges, self.count or 0,
                                     self.seed if self.seed is not None else DEFAULT_SEED)
        return [self.stored_key] if self.stored_key else []

    @property
    def stored_text(self) -> Optional[str]:
        if self.remember is not None or self.project_fact is not None:
            return self.fact
        if self.reply is not None:
            return self.reply
        if self.exchange is not None:
            return "\n".join(t for t in (self.user, self.agent) if t)
        if self.summary is not None:
            return self.agent
        return self.episode

    @property
    def forget_description(self) -> Optional[str]:
        return self.forget if isinstance(self.forget, str) else None

    @property
    def forget_keys(self) -> List[str]:
        return list(self.forget) if isinstance(self.forget, list) else []


class Scenario(_Strict):
    """A short script of steps with its expectations."""

    id: str
    category: str
    longmemeval: Optional[str] = None
    summary: str
    target: Optional[Target] = None
    background: bool = True
    steps: List[Step]


class Defaults(_Strict):
    tenant: str
    project: str
    person: str


class Suite(_Strict):
    """The whole scenario file."""

    version: int
    defaults: Defaults
    background: Dict[str, str]
    scenarios: List[Scenario]

    def scope(self, step: Step) -> tuple[str, str, str]:
        """(tenant, project, person) symbols of a step, with the file's defaults."""
        return (
            step.tenant or self.defaults.tenant,
            step.project or self.defaults.project,
            step.person or self.defaults.person,
        )

    @model_validator(mode="after")
    def _consistent(self) -> "Suite":
        ids = [s.id for s in self.scenarios]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate scenario ids: {sorted(dupes)}")
        for scenario in self.scenarios:
            known = set(self.background) if scenario.background else set()
            for index, step in enumerate(scenario.steps):
                where = f"{scenario.id} step {index + 1}"
                named: List[str] = list(step.forget_keys)
                if isinstance(step.expect, AskExpect):
                    named += step.expect.recall + [k for k in step.expect.relevant if k != ANY_FACT]
                    named += step.expect.forbid
                    named += [step.expect.first] if step.expect.first else []
                    named += list(step.expect.labels)
                elif isinstance(step.expect, ProjectFactExpect):
                    named += step.expect.conflicts_with
                elif isinstance(step.expect, ForgetExpect):
                    named += step.expect.forgotten + step.expect.kept
                elif isinstance(step.expect, SearchExpect):
                    named += step.expect.found + step.expect.forbid
                    named += [step.expect.first] if step.expect.first else []
                named += [step.approve] if step.approve else []
                unknown = sorted({k for k in named if k not in known})
                if unknown:
                    raise ValueError(f"{where}: keys not stored before this step: {unknown}")
                if isinstance(step.expect, TurnExpect):
                    unknown_held = sorted(set(step.expect.held) - set(step.keys))
                    if unknown_held:
                        raise ValueError(f"{where}: held keys this turn does not write: {unknown_held}")
                    unknown_pinned = sorted(set(step.expect.pinned) - set(step.keys) - known)
                    if unknown_pinned:
                        raise ValueError(f"{where}: pinned keys neither stored nor written: {unknown_pinned}")
                for stored in step.stored_keys + list(step.keys):
                    if stored in known:
                        raise ValueError(f"{where}: key {stored!r} stored twice")
                    known.add(stored)
        return self


def load_scenarios(path: Path = SCENARIOS_PATH) -> Suite:
    """Load and validate the scenario file."""
    with path.open(encoding="utf-8") as handle:
        return Suite.model_validate(yaml.safe_load(handle))


__all__ = [
    "ProjectFactExpect",
    "AskExpect",
    "Answer",
    "ForgetExpect",
    "Scenario",
    "SearchExpect",
    "Step",
    "Suite",
    "Target",
    "ToolEvidence",
    "TurnExpect",
    "ANY_FACT",
    "EPISODE_KINDS",
    "SCENARIOS_PATH",
    "load_scenarios",
]
