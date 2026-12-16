"""
Motet - Shell policy: whether a command on a person's device runs, asks the person, needs approvers too, or is refused

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``decide`` holds a ``core.device_shell`` command to three layers of
    rules with the shared matcher (``motet_sdk.shell_rules``):

    - the organization's tool policy: rules on ``core.device_shell`` with a
      command pattern, and a rule on the tool itself as ``*``
      (``org_command_rules``);
    - the person's rules for the device that will run it
      (``motet.core.devices.registry.device_rules``);
    - the device's own deny list, as it reported it at ``describe``, so the
      person is never asked about a command the device refuses (the device
      still enforces it).

    Every subcommand must pass; ``deny`` beats ``approve`` beats ``ask``
    beats ``allow``, whichever layer the rule is in, so the person cannot
    override an organization's deny. A subcommand no rule matches runs
    without a prompt in the sandbox, and asks on a device that runs
    commands unsandboxed. A substitution, ``eval``, ``sh -c`` or a line the
    parser cannot read asks. ``escalate`` (run outside the sandbox) always
    asks the person, whatever the rules say, and is refused when the
    device's ``exec_escalation`` is off.

    ``ask`` means the person whose device it is decides; ``approve`` means
    the person and then the organization's approvers.

    Two places decide with it, on the device the call will run on: the
    turn's loop and a workflow's level before a step runs (``for_call``
    through ``CALL_POLICY``, the oversight hook; the device and the
    person's rules from ``call_device``), and the device broker seat
    before the leaf goes to the device (``for_device``, the device it
    selected), which is the authority: a call that needs the person runs
    only with their approval for those very arguments in its task.

Dependencies:
    - motet_sdk.shell_rules: the split and the matcher
    - motet.core.oversight.tool_policy: the organization's rules
    - motet.core.devices.presence: who is online, what each device said at describe, the conversation's last
    - motet.core.devices.registry: the person's rules for that device

Usage:
    from motet.core.devices.shell_policy import for_call

    decision = for_call(tenant_id="acme", principal_id="alice", conversation_id="c1", project_id="default",
                        agent_id="core.default", params={"command": "git push"}, tool_rules=tenant_rules("acme"))
    decision.person, decision.approvers, decision.refusal

Notes:
    - A call whose person has no described device offering the tool is
      held to the organization's rules only: it cannot run, and the broker
      says why.
    - ``suggested_patterns`` is what "always allow" saves; empty for an
      escalation and whenever a rule or a forced prompt asks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import structlog

from motet.core.devices.registry import PERSON_SOURCE as SOURCE_PERSON
from motet.core.utils.redis_decode import redis_text
from motet_sdk.shell_rules import CommandRule, Effect, ShellRulesUnavailable, Verdict, evaluate, stricter

logger = structlog.get_logger(__name__)

SOURCE_ORGANIZATION = "organization"
SOURCE_DEVICE = "device"

NEEDS_PERSON = ("This command on the person's device needs their approval ({why}), and this call cannot wait for it: "
                "it came from a bundle's command, a client that runs its own tools, or a workflow a sub-agent "
                "started. It did not run. Ask the person to run it from a chat, where it waits for their approval{or_rule}.")
ESCALATION_OFF = ("The person's device does not run commands outside its sandbox (its exec_escalation is off), so "
                  "this did not run. The person turns it on with motet device configure --exec-escalation.")
UNREADABLE = "Commands on the person's device cannot be checked right now ({error}), so this did not run."


@dataclass(frozen=True)
class DeviceShell:
    """How one device runs commands, as it said at ``describe``."""

    device_id: str
    sandboxed: bool = True
    escalation: bool = False
    deny: Tuple[str, ...] = ()

    @classmethod
    def from_described(cls, device_id: str, shell: Mapping[str, Any]) -> "DeviceShell":
        return cls(device_id=device_id, sandboxed=bool(shell.get("sandboxed", True)),
                   escalation=bool(shell.get("escalation", False)), deny=tuple(shell.get("deny") or ()))


@dataclass(frozen=True)
class ShellDecision:
    """What the rules make of one command on one device."""

    effect: Effect
    device_id: Optional[str] = None
    escalate: bool = False
    reason: str = ""
    refusal: str = ""
    verdict: Optional[Verdict] = None
    asks: Tuple[str, ...] = field(default=())

    @property
    def person(self) -> bool:
        """The person whose device it is decides."""
        return self.effect in (Effect.ASK, Effect.APPROVE)

    @property
    def approvers(self) -> bool:
        """The organization's approvers decide too, after the person."""
        return self.effect is Effect.APPROVE

    @property
    def suggested_patterns(self) -> Tuple[str, ...]:
        if self.escalate or self.verdict is None:
            return ()
        return tuple(self.verdict.suggested_patterns())

    def note(self) -> Dict[str, Any]:
        """What an approval request keeps about it (sealed with the call): the device, why it asks, what to save."""
        return {"device_id": self.device_id or "", "escalate": self.escalate, "reason": self.reason,
                "asks": list(self.asks), "suggested_patterns": list(self.suggested_patterns)}


def shell_arguments(params: Mapping[str, Any]) -> Dict[str, Any]:
    """A ``core.device_shell`` call's arguments as its tool reads them (defaults filled in): what an approval binds."""
    from pydantic import ValidationError

    # The tools package registers the built-ins, the device tools among them, when it is imported: import it
    # before devices.tools, or a process that reaches here first registers them from a half-imported module.
    import motet.core.tools  # noqa: F401
    from motet.core.devices.tools import DeviceShellParams

    try:
        return DeviceShellParams.model_validate(dict(params)).model_dump()
    except ValidationError:
        return dict(params)  # not a valid call: the tool refuses it before any approval matters


def needs_approval(decision: ShellDecision) -> str:
    """What the agent reads when a command that needs the person reaches the device without their approval."""
    why = "; ".join(decision.asks) or "a rule asks for it"
    or_rule = "" if decision.escalate else ", or to allow it in their rules for the device"
    return NEEDS_PERSON.format(why=why, or_rule=or_rule)


def org_command_rules(rules: Iterable[Any], *, project_id: Optional[str], agent_id: Optional[str]) -> List[CommandRule]:
    """The organization's rules that apply to ``core.device_shell`` here, as command rules (a rule on the tool is ``*``)."""
    from motet.core.oversight.tool_policy import COMMAND_TOOL

    out: List[CommandRule] = []
    for rule in rules:
        if not rule.applies(COMMAND_TOOL, project_id=project_id, agent_id=agent_id):
            continue
        if rule.command:
            out.append(CommandRule(rule.command, rule.effect, SOURCE_ORGANIZATION, rule.rule_id))
        elif rule.effect is not Effect.ALLOW:
            out.append(CommandRule("*", rule.effect, SOURCE_ORGANIZATION, rule.rule_id))
    return out


def _denied(verdict: Verdict) -> str:
    part = verdict.denied_by()
    if part is None or part.rule is None:
        return "The rules for the person's device do not allow this command, so it did not run."
    text, pattern = part.subcommand.text, part.rule.pattern
    if part.rule.source == SOURCE_PERSON:
        return f"The person's own rules for this device do not allow {text!r} ({pattern!r}), so it did not run."
    if part.rule.source == SOURCE_DEVICE:
        return f"The person's device refuses {text!r} (its deny list has {pattern!r}), so it did not run."
    return (f"Your organization's tool policy does not allow {text!r} on the person's device ({pattern!r}), "
            "so it did not run. Tell the person; an admin can change the rule.")


def decide(command: str, *, escalate: bool = False, reason: str = "", org_rules: Iterable[CommandRule] = (),
           device: Optional[DeviceShell] = None, person_rules: Iterable[CommandRule] = ()) -> ShellDecision:
    """Hold ``command`` to the three layers of rules on ``device`` (see the module notes)."""
    rules = list(org_rules)
    if device is not None:
        rules += list(person_rules)
        rules += [CommandRule(p, Effect.DENY, SOURCE_DEVICE) for p in device.deny]
    default = Effect.ASK if device is not None and not device.sandboxed else Effect.ALLOW
    device_id = device.device_id if device is not None else None
    try:
        verdict = evaluate(command, rules, default=default)
    except ShellRulesUnavailable as exc:
        logger.error("device_shell_rules_unavailable", error=str(exc))
        return ShellDecision(effect=Effect.DENY, device_id=device_id, escalate=escalate, reason=reason,
                             refusal=UNREADABLE.format(error=exc))
    effect = verdict.effect
    asks = list(verdict.reasons)
    if escalate and effect is not Effect.DENY:
        if device is not None and not device.escalation:
            return ShellDecision(effect=Effect.DENY, device_id=device_id, escalate=True, reason=reason,
                                 refusal=ESCALATION_OFF, verdict=verdict)
        effect = stricter(effect, Effect.ASK)
        asks.append("it runs outside the device's sandbox")
    elif default is Effect.ASK and effect is Effect.ASK and not asks:
        asks.append("the device runs commands without a sandbox")
    return ShellDecision(effect=effect, device_id=device_id, escalate=escalate, reason=reason,
                         refusal=_denied(verdict) if effect is Effect.DENY else "", verdict=verdict, asks=tuple(asks))


def _person_rules(tenant_id: str, device_id: str) -> List[CommandRule]:
    from motet.core.devices.registry import device_rules

    return [rule.as_command_rule() for rule in device_rules(tenant_id, device_id)]


def for_device(params: Mapping[str, Any], *, tenant_id: str, project_id: Optional[str], agent_id: Optional[str],
               tool_rules: Iterable[Any], device: Optional[DeviceShell],
               person_rules: Optional[List[CommandRule]] = None) -> ShellDecision:
    """``decide`` for a call's parameters on ``device``, with the person's rules for it (read when not given)."""
    if person_rules is None:
        person_rules = _person_rules(tenant_id, device.device_id) if device is not None else []
    return decide(str(params.get("command") or ""), escalate=bool(params.get("escalate")),
                  reason=str(params.get("reason") or ""),
                  org_rules=org_command_rules(tool_rules, project_id=project_id, agent_id=agent_id), device=device,
                  person_rules=person_rules)


def call_device(tenant_id: str, principal_id: str, *, named: Optional[str],
                conversation_id: Optional[str]) -> Tuple[Optional[DeviceShell], List[CommandRule]]:
    """The device a person's ``device_shell`` call would run on, as presence says (``presence.choose_device``),
    and the person's rules for it; no device when none of theirs that is online offers the tool.

    Two round trips: who is online, then one pipeline for what each said at describe, each one's rules and the
    conversation's last device.
    """
    from motet.core.devices import presence, registry
    from motet.core.distributed.redis_manager import get_sync_redis_client

    online = presence.online_devices(tenant_id, principal_id)
    if not online:
        return None, []
    pipe = get_sync_redis_client("devices").pipeline(transaction=False)
    pipe.mget([presence.offers_key(tenant_id, d) for d in online])
    for device_id in online:
        pipe.hgetall(registry.rules_key(tenant_id, device_id))
    if conversation_id:
        pipe.get(presence.last_key(tenant_id, conversation_id))
    replies = pipe.execute()
    offers, rules = replies[0], dict(zip(online, replies[1:1 + len(online)]))
    found = [d for d in (presence.described_from(i, r) for i, r in zip(online, offers))
             if d is not None and "device_shell" in d.tools]
    found.sort(key=lambda d: d.linked_at, reverse=True)
    # The conversation's last device decides only between several.
    last_raw = replies[-1] if conversation_id and not named and len(found) > 1 else None
    last = redis_text(last_raw) if last_raw is not None else None
    chosen = next((d for d in found if d.device_id == presence.choose_device(
        [d.device_id for d in found], named=named, last=last)), None)
    if chosen is None:
        return None, []
    return (DeviceShell.from_described(chosen.device_id, chosen.shell),
            [rule.as_command_rule() for rule in registry.rules_from(rules[chosen.device_id])])


def for_call(params: Mapping[str, Any], *, tenant_id: str, principal_id: str, conversation_id: Optional[str],
             project_id: Optional[str], agent_id: Optional[str], tool_rules: Iterable[Any]) -> ShellDecision:
    """``decide`` for a call's parameters on the device presence says it would run on (a turn's or a workflow's check)."""
    device, person_rules = call_device(tenant_id, principal_id, named=params.get("device_id") or None,
                                       conversation_id=conversation_id)
    return for_device(params, tenant_id=tenant_id, project_id=project_id, agent_id=agent_id, tool_rules=tool_rules,
                      device=device, person_rules=person_rules)


class _ShellCallPolicy:
    """``core.device_shell``'s call policy (``motet.core.oversight.call_policy``)."""

    def hold(self, params: Mapping[str, Any], ctx: Any, rules: Iterable[Any]) -> ShellDecision:
        return for_call(params, tenant_id=str(ctx.tenant_id or ""), principal_id=str(ctx.principal_id or ""),
                        conversation_id=ctx.conversation_id, project_id=ctx.project_id, agent_id=ctx.agent_id,
                        tool_rules=rules)

    def arguments(self, params: Mapping[str, Any]) -> Dict[str, Any]:
        return shell_arguments(params)


CALL_POLICY = _ShellCallPolicy()


__all__ = ["CALL_POLICY", "DeviceShell", "ESCALATION_OFF", "NEEDS_PERSON", "SOURCE_DEVICE", "SOURCE_ORGANIZATION", "SOURCE_PERSON", "ShellDecision",
           "call_device", "decide", "for_call", "for_device", "needs_approval", "org_command_rules", "shell_arguments"]
