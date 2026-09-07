"""
Motet - MotetContext Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-04

Description:
    Runtime MotetContext package. Re-exports the context class, WorkerLocal
    accessors, resource helpers, and composition unwrap helpers. Import from
    motet.core.commands.motet_context or motet.core.commands.decorator;
    this package is the implementation.

Dependencies:
    - core.py: MotetContext, get_motet_context
    - helpers.py: Motet*Helper facades
    - composition.py: unwrap_child_envelope, remaining timeout used by tests
    - observers.py: TemporaryObserver

Usage:
    from motet.core.commands.context import MotetContext, get_motet_context

Notes:
    - motet_context.py is a compatibility shim that re-exports this package.
    - Must not import decorator at module level (avoids circular imports).
"""

from motet.core.commands.context.composition import (
    unwrap_child_envelope,
)
from motet.core.commands.context.core import (
    MotetContext,
    _clear_motet_context,
    _set_motet_context,
    get_motet_context,
    remaining_command_timeout_seconds,
    resolve_current_identity,
)
from motet.core.commands.context.helpers import (
    MotetAgentsHelper,
    MotetCommandsHelper,
    MotetConversationsHelper,
    MotetMemoryHelper,
    MotetModelsHelper,
    MotetSchedulesHelper,
    MotetToolsHelper,
    MotetVaultHelper,
    MotetWorkflowsHelper,
)
from motet.core.commands.context.observers import TemporaryObserver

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
