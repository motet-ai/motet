"""
Motet - Call gate: which of a step's calls wait for a decision, and who decides

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Before a turn's step or a workflow's level runs, ``gate_calls`` says
    which calls wait and who decides the request they make together:

    - a tool with a call policy (``call_policy``, ``core.device_shell``'s
      command rules) says what each call needs: the person, then the
      approvers too when it says so. A call it refuses does not wait: the
      tool refuses it with the cause where it runs.
    - a tool registered with ``asks_person`` waits for the person on every
      call (``core.schedule_command``) or on the calls its predicate names
      (``core.workflow_builder``'s register and share), unless a
      tool-policy rule naming it allows it; where the person cannot be
      asked (``CallContext.person_can_wait`` false: a schedule's fire) the
      call does not wait, and ``core.tool_execution`` refuses it;
    - any other tool waits for the approvers when the organization's tool
      policy says ``approve`` (``tool_policy.effect_for_call``: a rule, or
      a tool of a trusted MCP server that no review read); a tool that asks
      the person and is put behind approval waits for both, the person first.

    A call already approved for the task (``approved`` says so) does not
    wait again. ``Gated.deciders`` combines the calls: the person when any
    command needs them (then the approvers too when any call does), the
    person or an approver for a workflow step its author asked to confirm,
    else the approvers. ``Gated.notes`` is what each call its policy holds
    keeps with it in the request (for a command: the device, why it asks,
    what "always allow" would save).

Dependencies:
    - motet.core.oversight.tool_policy: the organization's rules
    - motet.core.oversight.approvals: ``Deciders`` and ``call_target``
    - motet.core.oversight.call_policy: the tools that hold each call themselves
    - motet.core.tools.registry: the tools that ask the person (``asks_person``)

Usage:
    from motet.core.oversight.call_gate import CallContext, gate_calls

    ctx = CallContext(tenant_id="acme", principal_id="alice", conversation_id="c1", project_id="default",
                      agent_id="core.default")
    gated = gate_calls(calls, ctx, approved=lambda tool, params: False)
    gated.ids, gated.deciders, gated.notes
    asks_person("core.schedule_command", tenant_rules("acme"), params={}, project_id="default", agent_id="core.default")

Notes:
    - ``core.tool_call`` is checked on the target it names.
    - A loop that cannot wait at all (a client-tool turn, the
      OpenAI-compatible API, a sub-agent's workflow) does not call the
      gate; ``core.tool_execution`` refuses its call that needs a decision.
    - The broker seat holds each command to the same rules again before it
      reaches the device; this gate decides only whether the turn waits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from motet.core.oversight.approvals import Deciders, call_target


@dataclass(frozen=True)
class CallContext:
    """Whose call, where: what the rules are read for."""

    tenant_id: Optional[str]
    principal_id: Optional[str]
    conversation_id: Optional[str]
    project_id: Optional[str]
    agent_id: Optional[str]
    #: False where nobody is there to ask (a schedule's fire): a call that asks the person does not wait.
    person_can_wait: bool = True
    #: The conversations the person's messages of this turn mention.
    mentioned: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Gated:
    """The calls that wait, who decides them, and what each call its policy holds keeps with it."""

    ids: List[str] = field(default_factory=list)
    person: bool = False
    approvers: bool = False
    notes: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def deciders(self, *, author_confirms: bool = False) -> Deciders:
        """Who decides: the person (then the approvers) when a call's policy needs them, the person or an approver
        for a step its author asked to confirm, else the approvers."""
        if self.person:
            return Deciders.needed(person=True, approvers=self.approvers)
        return Deciders.PERSON_OR_APPROVERS if author_confirms else Deciders.APPROVERS


def asks_person(tool_name: str, rules: Iterable[Any], *, params: Mapping[str, Any], project_id: Optional[str],
                agent_id: Optional[str]) -> bool:
    """Whether a call to ``tool_name`` with ``params`` asks the person first: its tool was registered with
    ``asks_person`` (for every call, or for these arguments) and no tool-policy rule naming the tool allows it
    (``tool_policy.allowed_by_name``)."""
    import motet.core.tools  # noqa: F401  (registers the built-ins on the shared registry)
    from motet.core.oversight.tool_policy import allowed_by_name
    from motet.core.tools.registry import registry

    tool = registry.get(tool_name)
    if tool is None or not tool.asks_person_for(dict(params)):
        return False
    return not allowed_by_name(rules, tool_name, project_id=project_id, agent_id=agent_id)


def gate_calls(calls: Sequence[Mapping[str, Any]], ctx: CallContext, *,
               approved: Callable[[str, Dict[str, Any]], bool], rules: Optional[List[Any]] = None) -> Gated:
    """Which of ``calls`` (``tool_call_id``, ``tool_name``, ``parameters``) wait, and who decides (module notes)."""
    from motet.core.oversight.call_policy import call_policy
    from motet.core.oversight.tool_policy import Effect, effect_for_call, tenant_rules

    targets = [(str(call.get("tool_call_id") or ""), *call_target(call)) for call in calls]
    if rules is None:
        rules = tenant_rules(ctx.tenant_id) if targets else []
    ids: List[str] = []
    notes: Dict[str, Dict[str, Any]] = {}
    person = approvers = False
    for call_id, target, params in targets:
        if not call_id:
            continue
        policy = call_policy(target)
        if policy is not None:
            hold = policy.hold(params, ctx, rules)
            if not (hold.person or hold.approvers) or approved(target, params):
                continue
            ids.append(call_id)
            notes[call_id] = hold.note()
            person = person or hold.person
            approvers = approvers or hold.approvers
        else:
            effect = effect_for_call(rules, target, tenant_id=ctx.tenant_id, project_id=ctx.project_id,
                                     agent_id=ctx.agent_id)
            if effect is Effect.DENY:
                continue  # refused where it runs
            asked = asks_person(target, rules, params=params, project_id=ctx.project_id, agent_id=ctx.agent_id)
            if asked and not ctx.person_can_wait:
                continue  # nobody to ask: refused where it runs
            needs_approvers = effect is Effect.APPROVE
            if not (asked or needs_approvers) or approved(target, params):
                continue
            ids.append(call_id)
            person = person or asked
            approvers = approvers or needs_approvers
    return Gated(ids=ids, person=person, approvers=approvers, notes=notes)


__all__ = ["CallContext", "Gated", "asks_person", "gate_calls"]
