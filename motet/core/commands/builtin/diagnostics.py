"""
Motet - Diagnostic commands: what a seat's own event loop is doing, on request

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    ``core.loop_sample`` samples the event loop of the seat it is pinned to
    for a few seconds and returns what it saw: the share of samples the loop
    thread was busy, how late it ran a callback handed to it (its lag), the
    lines of Motet's code the busy samples were in, the process's and the
    machine's CPU share, memory, open files, threads and the loop's tasks,
    and on request the Valkey connections it opened and closed, the
    Valkey round trips it made (commands, peers, reply waits), by line, and
    a profile of where every thread's CPU went (``profile``).
    The platform sends it to a worker seat while the seat is loaded (the
    scale bench's capacity test), so a Firecracker seat, which no profiler
    can attach to, shows whether it runs out of processor or memory first.

Dependencies:
    - motet.core.workers.loop_sampler: the sample
    - motet.core.tenancy.caller: require_platform_process (a seat never sends it)

Usage:
    from motet.core.commands.builtin.diagnostics import loop_sample
    from motet.core.commands.command_data_classes import LoopSampleData

    cmd = loop_sample(task_id=..., conversation_id="bench", tenant_id="acme",
                      data=LoopSampleData(seconds=10), target_worker_id="core_1234abcd")

Notes:
    - Sent pinned (``target_worker_id``): a sample is of one seat.
    - Only a platform process sends it, under the platform tenant or the
      seat's own tenant; an entry the Valkey gateway stamped (a seat) is
      refused. Through the HTTP execute route only a platform admin runs it.
    - The wait yields the loop, so the seat keeps running every other
      command while it is sampled; the sample holds one command slot.
"""

from __future__ import annotations

from typing import Any, Dict

from motet import motet
from motet.core.commands.command_data_classes import LoopSampleData


@motet.command(
    description=(
        "Sample the event loop of the seat this command is pinned to for a few seconds: busy share, loop lag, the "
        "busiest code lines, CPU, memory, open files and threads, and optionally where every thread's CPU went. Sent by the "
        "platform to diagnose a loaded seat."
    ),
    timeout_seconds=60,
)
def loop_sample(data: LoopSampleData, motet: Any = None) -> Dict[str, Any]:
    """The seat's loop sample, for a platform process's request."""
    from motet.core.tenancy.caller import require_platform_process
    from motet.core.workers.loop_sampler import sample_loop
    from motet.core.workers.worker_utils import get_worker_id

    require_platform_process(motet, "core.loop_sample", str(getattr(motet, "tenant_id", "") or ""))
    report = sample_loop(data.seconds, top=data.top, connections=data.connections,
                         commands=data.commands, profile=data.profile)
    report["worker_id"] = get_worker_id()
    return report


__all__ = ["loop_sample"]
