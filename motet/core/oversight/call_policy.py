"""
Motet - Call policies: tools that hold each call to finer rules than the tool policy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    The organization's tool policy holds most tools by name. A tool whose
    calls need finer rules has a ``CallPolicy``, and the oversight code
    asks it rather than naming the tool:

    - ``hold``: whether this call waits for a decision, and who decides
      (``call_gate.gate_calls``, before a turn's step or a workflow's
      level runs);
    - ``arguments``: the arguments an approval binds, as the tool reads
      them (``approvals.approval_arguments_hash``);
    - a tool with a call policy checks its approvals where it runs, so
      ``enforce_tool_policy`` leaves an organization ``approve`` rule on it
      to the tool. A ``deny`` on the tool still refuses it there.

    ``core.device_shell`` is the one such tool: its policy holds each
    command to command patterns, the person's rules for the device and
    the device's own (``motet.core.devices.shell_policy``).

Dependencies:
    - motet_sdk.link.device: the device tools' names
    - the policy modules named in ``POLICIES``, imported on first use

Usage:
    from motet.core.oversight.call_policy import call_policy

    policy = call_policy("core.device_shell")
    if policy is not None:
        hold = policy.hold(params, ctx, rules)
        hold.person, hold.approvers, hold.note()

Notes:
    - ``POLICIES`` names each policy by module path, so asking for one never
      depends on whether the tool's module was imported first.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any, Dict, Iterable, Mapping, Optional, Protocol

from motet_sdk.link.device import device_tool_name

if TYPE_CHECKING:
    from motet.core.oversight.call_gate import CallContext


class CallHold(Protocol):
    """What one call needs before it runs."""

    @property
    def person(self) -> bool:
        """The person the call acts for decides."""

    @property
    def approvers(self) -> bool:
        """The organization's approvers decide (after the person, when the person does too)."""

    def note(self) -> Dict[str, Any]:
        """What the approval request keeps with the call (sealed with it)."""


class CallPolicy(Protocol):
    """A tool's own rules for each of its calls."""

    def hold(self, params: Mapping[str, Any], ctx: "CallContext", rules: Iterable[Any]) -> CallHold:
        """What ``params`` needs here, under the organization's ``rules``."""

    def arguments(self, params: Mapping[str, Any]) -> Dict[str, Any]:
        """The arguments an approval of this call binds."""


#: Each tool with a call policy, and where the policy lives (``module:attribute``).
POLICIES: Dict[str, str] = {
    device_tool_name("device_shell"): "motet.core.devices.shell_policy:CALL_POLICY",
    "core.ask_agent": "motet.core.orchestration.turn.asks:CALL_POLICY",
}


def call_policy(tool_name: str) -> Optional[CallPolicy]:
    """``tool_name``'s call policy; None for a tool the tool policy holds by name only."""
    where = POLICIES.get(tool_name)
    if where is None:
        return None
    module, attribute = where.split(":", 1)
    policy: CallPolicy = getattr(importlib.import_module(module), attribute)
    return policy


__all__ = ["CallHold", "CallPolicy", "POLICIES", "call_policy"]
