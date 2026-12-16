"""
Motet - Context Preparation Providers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    Exposes the provider pipeline used by prepare_context. The package groups
    context preparation stages by responsibility (history, memory, the Files
    section, attachments, the token budget) so a stage can change without
    expanding the command implementation.

Dependencies:
    - context.pipeline for provider ordering and execution
    - context.types for shared provider protocol and state

Usage:
    from motet.core.orchestration.context import run_context_pipeline

Notes:
    - This package is internal to the runtime orchestration layer.
"""

from __future__ import annotations

from .pipeline import DEFAULT_CONTEXT_PROVIDERS, run_context_pipeline
from .types import ContextPipelineState, ContextProvider

__all__ = [
    "ContextPipelineState",
    "ContextProvider",
    "DEFAULT_CONTEXT_PROVIDERS",
    "run_context_pipeline",
]
