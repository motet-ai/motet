"""
Motet Developer Kit (SDK)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Public API for bundle authors: the ``motet`` decorator namespace, the
    context protocol, models (the memory facts motet.memory
    returns and what motet.conversations.search finds among them), manifest validation, concurrency
    primitives, and test harnesses (MockMotetContext, run_resume_check,
    run_hibernate_wake_cycle). Use this package when
    building bundles that run on a Motet runtime.

Dependencies:
    - pydantic, pyyaml: models and manifest parsing
    - a bundle runs in its own bundle process, which implements the context
      over the seat's runtime; this package never imports the runtime

Usage:
    from motet_sdk import motet, MotetContext, run_resume_check

Notes:
    - Every name here is the bundle contract; bundle code imports from
      ``motet_sdk`` only.
"""

from motet_sdk.bundle_credentials import BundleSecretMissing
from motet_sdk.concurrency import (
    WorkerEvent,
    WorkerExecutor,
    WorkerLocal,
    WorkerLock,
    WorkerRLock,
    WorkerSemaphore,
    WorkerThread,
    worker_sleep,
    run_async_safe,
    run_blocking_io,
)
from motet_sdk.command import get_motet_context, resolve_current_identity
from motet_sdk.context import (
    AgentsHelper,
    ArtifactStore,
    CommandHandle,
    CommandsHelper,
    ConversationsHelper,
    EventBus,
    LockboxHelper,
    MemoryHelper,
    ModelsHelper,
    MotetContext,
    SchedulesHelper,
    StateHelper,
    ToolInfo,
    ToolsHelper,
    VaultHelper,
    WorkflowsHelper,
)
from motet_sdk.lockbox import LockboxEntry, LockboxEntryUnavailable
from motet_sdk.manifest import BundleManifest, load_manifest, validate_manifest
from motet_sdk.models import (
    ApplyExecutionError,
    ArtifactMetadata,
    BaseCommandData,
    CommandError,
    CommandExecutionError,
    CommandMetadata,
    ConversationMatch,
    ConversationPassage,
    ConversationSearchResult,
    DateRange,
    OlderSearch,
    Fact,
    FactRef,
    ForgetResult,
    GatherExecutionError,
    IdentityContext,
    StoreResult,
)
from motet_sdk.motet_namespace import motet
from motet_sdk.preparation import ArtifactFeatureMatch, ArtifactPrepManifest
from motet_sdk.resume_check import (
    ResumeCheckError,
    ResumeCheckReport,
    run_resume_check,
)
from motet_sdk.testing import MockMotetContext, run_hibernate_wake_cycle
from motet_sdk.tool_description import model_tool_name
from motet_sdk._version import get_version

__version__ = get_version()

__all__ = [
    "__version__",
    "get_motet_context",
    "resolve_current_identity",
    "motet",
    "MotetContext",
    "MemoryHelper",
    "ToolsHelper",
    "ToolInfo",
    "AgentsHelper",
    "ModelsHelper",
    "WorkflowsHelper",
    "SchedulesHelper",
    "CommandsHelper",
    "CommandHandle",
    "ConversationsHelper",
    "VaultHelper",
    "LockboxHelper",
    "LockboxEntry",
    "LockboxEntryUnavailable",
    "StateHelper",
    "EventBus",
    "ArtifactStore",
    "ArtifactMetadata",
    "Fact",
    "FactRef",
    "StoreResult",
    "ForgetResult",
    "ConversationSearchResult",
    "ConversationMatch",
    "ConversationPassage",
    "DateRange",
    "OlderSearch",
    "BaseCommandData",
    "CommandError",
    "CommandExecutionError",
    "GatherExecutionError",
    "ApplyExecutionError",
    "CommandMetadata",
    "IdentityContext",
    "BundleManifest",
    "BundleSecretMissing",
    "ArtifactFeatureMatch",
    "ArtifactPrepManifest",
    "load_manifest",
    "validate_manifest",
    "MockMotetContext",
    "run_hibernate_wake_cycle",
    "model_tool_name",
    "run_resume_check",
    "ResumeCheckError",
    "ResumeCheckReport",
    # Concurrency (pool-agnostic in the runtime)
    "WorkerLock",
    "WorkerRLock",
    "WorkerEvent",
    "WorkerSemaphore",
    "WorkerLocal",
    "WorkerThread",
    "WorkerExecutor",
    "worker_sleep",
    "run_async_safe",
    "run_blocking_io",
]
