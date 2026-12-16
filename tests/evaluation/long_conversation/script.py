"""
Motet - Long-conversation evaluation: the conversation's script

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Builds the turn-by-turn script of the long-conversation evaluation from
    ``conversation.yaml``: the setup turns (a fact and an instruction the
    person gives), an early round of the three probes while the history is
    short, filler turns that grow the history by about 260 words each, and
    the probes again at each checkpoint, the last group ending the
    conversation. A probe may belong to one agent (``agent``): a run asks
    the probes of its own agent and those that name none. A probe with
    ``rounds`` asks a different question in each group, so an answer given
    earlier in the conversation never answers a later one.

Dependencies:
    - yaml: the checked-in script

Usage:
    from tests.evaluation.long_conversation.script import build_script, load_spec

    spec = load_spec()                                    # the script's own agent
    spec = load_spec(agent_id="prompt-probe.keeper")      # the same script for another agent
    turns = build_script(spec, total_turns=80)

Notes:
    - The script is deterministic: the same spec and length give the same
      turns, so runs of two builds compare turn for turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

HERE = Path(__file__).resolve().parent


@dataclass
class Probe:
    id: str
    say: str = ""
    expect_all: List[str] = field(default_factory=list)
    expect_exact: Optional[str] = None
    agent: Optional[str] = None  # asked only in a run of this agent; None: every run
    rounds: List[Dict[str, Any]] = field(default_factory=list)  # one question per probe group, in order

    def at(self, round_index: int) -> "Probe":
        """The probe as its ``round_index``-th group asks and scores it."""
        if not self.rounds:
            return self
        chosen = self.rounds[round_index]
        return replace(self, say=str(chosen["say"]), expect_all=list(chosen.get("expect_all") or []),
                       expect_exact=chosen.get("expect_exact"), rounds=[])


@dataclass
class Spec:
    agent_id: str
    setup: List[Dict[str, str]]
    probes: Dict[str, Probe]
    checkpoints: List[int]
    filler_ask: str
    topics: List[str]


@dataclass
class Turn:
    number: int  # 1-based
    kind: str  # setup | filler | probe
    say: str
    probe: Optional[str] = None  # probe id
    phase: Optional[str] = None  # early | checkpoint-<n> | end
    round: int = 0  # which probe group this is, from 0: a probe with rounds asks its round-th question


def load_spec(path: Optional[Path] = None, agent_id: Optional[str] = None) -> Spec:
    """The script, for ``agent_id`` when given, else for the agent the file names."""
    raw: Dict[str, Any] = yaml.safe_load((path or HERE / "conversation.yaml").read_text(encoding="utf-8"))
    probes = {pid: Probe(id=pid, say=str(p.get("say") or ""), expect_all=list(p.get("expect_all") or []),
                         expect_exact=p.get("expect_exact"), agent=p.get("agent"),
                         rounds=list(p.get("rounds") or []))
              for pid, p in (raw.get("probes") or {}).items()}
    return Spec(agent_id=str(agent_id or raw.get("agent_id") or "core.default"), setup=list(raw.get("setup") or []),
                probes=probes, checkpoints=sorted(int(c) for c in raw.get("checkpoints") or []),
                filler_ask=str(raw["filler"]["ask"]), topics=list(raw["filler"]["topics"]))


def probe_order(spec: Spec) -> Tuple[str, ...]:
    """The probes a run of ``spec.agent_id`` asks, in the file's order."""
    return tuple(pid for pid, probe in spec.probes.items() if probe.agent in (None, spec.agent_id))


def minimum_turns(spec: Spec) -> int:
    """Setup, the early probes, and one probe group to end on."""
    return len(spec.setup) + 2 * len(probe_order(spec))


def build_script(spec: Spec, total_turns: int) -> List[Turn]:
    """The conversation, ``total_turns`` long; checkpoints past the end are skipped."""
    if total_turns < minimum_turns(spec):
        raise ValueError(f"a conversation needs at least {minimum_turns(spec)} turns")
    turns: List[Turn] = []

    def add(kind: str, say: str, probe: Optional[str] = None, phase: Optional[str] = None) -> None:
        turns.append(Turn(number=len(turns) + 1, kind=kind, say=say, probe=probe, phase=phase))

    order = probe_order(spec)
    groups = 0

    def probes(phase: str) -> None:
        nonlocal groups
        for pid in order:
            probe = spec.probes[pid]
            if probe.rounds and groups >= len(probe.rounds):
                raise ValueError(f"probe {pid} has {len(probe.rounds)} rounds; this script asks it more often")
            turns.append(Turn(number=len(turns) + 1, kind="probe", say=probe.at(groups).say, probe=pid,
                              phase=phase, round=groups))
        groups += 1

    for step in spec.setup:
        add("setup", step["say"])
    probes("early")
    end_group = total_turns - len(order) + 1
    checkpoints = [c for c in spec.checkpoints if len(turns) < c and c + len(order) <= end_group]
    topic = 0
    while len(turns) < end_group - 1:
        if checkpoints and len(turns) + 1 == checkpoints[0]:
            probes(f"checkpoint-{checkpoints.pop(0)}")
            continue
        add("filler", spec.filler_ask.format(topic=spec.topics[topic % len(spec.topics)]))
        topic += 1
    probes("end")
    return turns
