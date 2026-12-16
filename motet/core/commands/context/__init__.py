"""
Motet - MotetContext Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Runtime MotetContext package. Re-exports the context class, WorkerLocal
    accessors, resource helpers, and composition unwrap helpers. Import from
    this package or from motet.core.commands.decorator.

Dependencies:
    - core.py: MotetContext, get_motet_context, get_motet_context_optional
    - helpers.py: Motet*Helper facades
    - state.py: MotetStateHelper (motet.state)
    - composition.py: unwrap_child_envelope, remaining timeout used by tests
    - observers.py: TemporaryObserver

Usage:
    from motet.core.commands.context import MotetContext, get_motet_context

Notes:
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
    get_motet_context_optional,
    remaining_command_timeout_seconds,
)
from motet.core.commands.context.helpers import (
    CommandHandle,
    MotetAgentsHelper,
    MotetCommandsHelper,
    MotetConversationsHelper,
    MotetEventsHelper,
    MotetMemoryHelper,
    MotetModelsHelper,
    MotetSchedulesHelper,
    MotetToolsHelper,
    MotetVaultHelper,
    MotetWorkflowsHelper,
)
from motet.core.commands.context.observers import TemporaryObserver
from motet.core.commands.context.state import MotetStateHelper

__all__ = [
    "MotetContext",
    "CommandHandle",
    "MotetToolsHelper",
    "MotetMemoryHelper",
    "MotetAgentsHelper",
    "MotetModelsHelper",
    "MotetWorkflowsHelper",
    "MotetSchedulesHelper",
    "MotetCommandsHelper",
    "MotetConversationsHelper",
    "MotetVaultHelper",
    "MotetEventsHelper",
    "MotetStateHelper",
    "TemporaryObserver",
    "get_motet_context",
    "get_motet_context_optional",
    "_set_motet_context",
    "_clear_motet_context",
    "remaining_command_timeout_seconds",
    "unwrap_child_envelope",
]
