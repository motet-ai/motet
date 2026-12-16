"""
Motet - Local waits: which sequential waits run in the caller's slice

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The rule behind ``motet.do`` and ``motet.maybe``: a sequential wait on a
    core command that this worker would run itself runs in the calling slice
    (``motet.core.workers.command_tasks.run_command_in_slice``) instead of
    being enqueued to this worker's own queue and picked up a hop later. The
    child keeps its command id, its lifecycle events, its audit row and its
    outcome record; only the queue and the slot claim are skipped.

    "Would run itself" is decided from what the router keys on, with no
    roster read: this process is a worker with a usable cached context; the
    child is a core command and not a bundle's (never a ``<bundle>.<name>``
    command or ``core.tool_execution`` of a bundle tool); its component
    (``component_of``) is one this worker serves; its tenant is the one this
    worker serves; it carries no pin to another worker; it is not
    ``resumable`` (a resumable child has its own journal and slot); and the
    slice is not already ``MAX_DEPTH`` inlined waits deep.

Dependencies:
    - motet.core.workers.components: ``component_of``
    - motet.core.workers.tasks: ``get_usable_cached_worker_context``
    - motet.core.workers.worker_assignment: ``assigned_product_tenant_id``
    - motet.core.bundles.hosting: ``bundle_of_call``

Usage:
    from motet.core.commands.local_waits import runs_in_this_slice

    if runs_in_this_slice(child, worker_context=motet._worker_context):
        envelope = run_command_in_slice(child, worker_context=motet._worker_context)

Notes:
    - ``join`` / ``apply`` (parallel), ``dispatch`` (fire-and-forget) and
      ``suspend=True`` waits (the slot is released) never use this rule;
      they keep the queue.
    - The depth counter is a context variable the in-slice runner holds
      while the child runs, so nested inlined waits are bounded.
"""

from __future__ import annotations

import contextvars
from typing import Any, Mapping, Optional

# Inlined waits nest (an inlined child's own sequential waits follow the same rule) up to this depth; the
# next level is a queued child.
MAX_DEPTH = 8

_depth: contextvars.ContextVar[int] = contextvars.ContextVar("motet_inline_depth", default=0)


def inline_depth() -> int:
    """How many inlined waits deep the current slice is."""
    return _depth.get()


def enter_inline() -> contextvars.Token:
    """Count one more inlined wait; the token resets it (``leave_inline``)."""
    return _depth.set(_depth.get() + 1)


def leave_inline(token: contextvars.Token) -> None:
    _depth.reset(token)


def why_not_in_this_slice(command: Any, *, worker_context: Optional[Mapping[str, Any]]) -> str:
    """Why ``command`` keeps the queue, or "" when it runs in the calling slice."""
    from motet.core.bundles.hosting import bundle_of_call
    from motet.core.workers.components import command_component
    from motet.core.workers.tasks import get_usable_cached_worker_context
    from motet.core.workers.worker_assignment import assigned_product_tenant_id

    if not worker_context or not worker_context.get("worker_id"):
        return "the caller is not a worker slice"
    cached = get_usable_cached_worker_context()
    if cached is None:
        return "this process serves nothing"
    if _depth.get() >= MAX_DEPTH:
        return f"{MAX_DEPTH} inlined waits deep"
    ctx = getattr(command, "distributed_context", None)
    if getattr(ctx, "target_worker_id", None):
        return "pinned to a worker"
    if bool(getattr(command, "_get_resumable", lambda: False)()):
        return "a resumable command has its own journal and slot"
    command_type = str(command.get_command_type() if hasattr(command, "get_command_type") else "")
    data = getattr(command, "data", None)
    tenant = str(getattr(ctx, "tenant_id", "") or "")
    if not command_type.startswith("core.") or bundle_of_call(command_type, data, tenant_id=tenant or None):
        return "a bundle's command runs in its bundle process"
    component = command_component(command, command_type)
    if component not in set(cached.get("serves") or ()):
        return f"the {component} component is not served here"
    own_tenant = assigned_product_tenant_id()
    if own_tenant and tenant != own_tenant:
        return f"tenant {tenant or '(none)'} is not this worker's"
    return ""


def runs_in_this_slice(command: Any, *, worker_context: Optional[Mapping[str, Any]]) -> bool:
    """True when a sequential wait on ``command`` runs in the calling slice (see the module description)."""
    return why_not_in_this_slice(command, worker_context=worker_context) == ""


__all__ = ["MAX_DEPTH", "enter_inline", "inline_depth", "leave_inline", "runs_in_this_slice", "why_not_in_this_slice"]
