"""
Motet - Orchestration Module

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Orchestration system for the Motet distributed framework.
    Owns the agent turn lifecycle, context preparation, and scheduling.
    Workflow runtime lives in peer package ``motet.core.workflow``.

Dependencies:
    - Distributed command system
    - Event bus and coordination

Usage:
    from motet.core.orchestration.orchestrator import DistributedOrchestrator

    orchestrator = DistributedOrchestrator()
    result = await orchestrator.run(stack, messages)

Notes:
    - Turn lifecycle is orchestration's primary job
    - Import from the submodules (``orchestrator``, ``turn``, ``context``,
      ``scheduling``); this package exports nothing itself
    - Import workflows from ``motet.core.workflow``, not this package
"""
