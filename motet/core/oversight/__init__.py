"""
Motet - Oversight: an organization's control of what its agents do

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    The organization's tool policy (``tool_policy``: which tools its
    agents may call, need approval for, or may not call, per project and
    agent), approvals (``approvals``: a call that needs approval
    suspends its turn until an approver decides) and where the
    organization keeps the action record (``action_record``: the activity
    record's ``actions`` level, opted in per project or agent).

Dependencies:
    - motet.core.records: the catalog tables and their projections
    - motet.core.privacy: the approver grant and the access check

Usage:
    from motet.core.oversight.tool_policy import Effect, effect_for, tenant_rules

    effect_for(tenant_rules("acme"), "mcp.github.create_issue", project_id="default", agent_id="core.default")

Notes:
    - The modules import nothing heavy at module level: the loop and
      ``core.tool_execution`` read the policy on every call.
"""
