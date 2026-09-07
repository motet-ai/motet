"""
Motet - MotetContext Runtime

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-04

Description:
    Compatibility shim for MotetContext. Implementation lives in
    motet.core.commands.context. Existing imports from this module
    continue to work.

Dependencies:
    - motet.core.commands.context: MotetContext package

Usage:
    from motet.core.commands.motet_context import MotetContext, get_motet_context
    from motet.core.commands.decorator import MotetContext, get_motet_context

Notes:
    - Must not import decorator at module level (avoids circular imports).
    - Prefer motet.core.commands.decorator for new call sites.
"""

from motet.core.commands.context import (
    MotetAgentsHelper,
    MotetCommandsHelper,
    MotetContext,
    MotetConversationsHelper,
    MotetMemoryHelper,
    MotetModelsHelper,
    MotetSchedulesHelper,
    MotetToolsHelper,
    MotetVaultHelper,
    MotetWorkflowsHelper,
    TemporaryObserver,
    _clear_motet_context,
    _set_motet_context,
    get_motet_context,
    remaining_command_timeout_seconds,
    resolve_current_identity,
    unwrap_child_envelope,
)

__all__ = [
    "MotetContext",
    "MotetToolsHelper",
    "MotetMemoryHelper",
    "MotetAgentsHelper",
    "MotetModelsHelper",
    "MotetWorkflowsHelper",
    "MotetSchedulesHelper",
    "MotetCommandsHelper",
    "MotetConversationsHelper",
    "MotetVaultHelper",
    "TemporaryObserver",
    "get_motet_context",
    "_set_motet_context",
    "_clear_motet_context",
    "remaining_command_timeout_seconds",
    "resolve_current_identity",
    "unwrap_child_envelope",
]
