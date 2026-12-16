"""
Motet - Component Filter

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    The router's one rule about code: an unpinned command goes to a worker
    that serves its component; a pinned command goes to a worker whose image
    implements it. A worker row carries both lists
    (``motet.core.workers.components``), and the routing context carries the
    command's component. Placement (tenant, device, health, load) is left to
    the filters after this one.

Dependencies:
    - .base.WorkerFilter: the filter interface

Usage:
    from motet.core.workers.routing.filters.component import ComponentFilter
    kept = ComponentFilter().filter_workers(workers, routing_context)

Notes:
    - The pinned half is what lets ``join`` / ``apply`` run their coordinator
      (the ``runtime`` component) on the worker that called them, a bundle
      seat or a platform member included, and lets a command pinned to a
      person's device reach it.
"""

from typing import Any, Dict, List

from .base import WorkerFilter


def is_pinned(context: Any) -> bool:
    """Whether the command is pinned to one worker."""
    return bool(getattr(context, "require_specific_worker", False) and getattr(context, "target_worker_id", None))


class ComponentFilter(WorkerFilter):
    """Keep the workers that serve the command's component, or implement it when pinned."""

    def filter_workers(self, workers: List[Dict[str, Any]], context: Any) -> List[Dict[str, Any]]:
        component = getattr(context, "component", None)
        field = "implements" if is_pinned(context) else "serves"
        return [w for w in workers if component in set(w.get(field) or ())]
