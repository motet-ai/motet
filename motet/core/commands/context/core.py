"""
Motet - MotetContext Core

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
        MotetContext identity, resource properties, init, and WorkerLocal
    storage. Streaming and composition arrive via mixins. motet.vault is
    a bound helper: credential calls use this command's identity, and
    platform credentials and tenant encryption keys are refused to it.
    runtime_vault_client is the client behind it, for runtime code that
    reads the platform's provider keys (model inference).
    motet.lockbox gives a tools bundle's code the Lockbox entries of the
    person the command runs as, on the bundle's own seat.
    motet.state is the running bundle's own key-value state.
    motet.publish_event publishes as the command's tenant: an event with no
    tenant_id is given it, and one naming another tenant is refused. Bundle
    code publishes only {bundle}.* kinds (a kind without a dot is put under
    the bundle's name), and every event is stamped with an event_id and the
    runtime's provenance (publisher, command, principal, tenant, depth).
    motet.observe_events is refused to bundle code whose manifest does not
    declare events observe for the kinds; in the default own scope the
    observer sees only the bundle's own events and commands and those of
    the conversation or task it runs in. get_motet_context_optional is
    the running command's context or None, for code that also runs
    outside a command (builtin tools).

Dependencies:
    - WorkerLocal: per-task MotetContext storage (contextvars)
    - PortalRedisClient: portal-aware redis facade
    - Motet*Helper: resource facades
    - MotetStateHelper: the bundle's key-value state (motet.state)
    - MotetStreamingMixin / MotetCompositionMixin
    - motet_sdk.events: the event tenant, namespace and provenance rules publish_event applies
    - motet_sdk.permissions: the observe scope observe_events applies

Usage:
    from motet.core.commands.context import MotetContext, get_motet_context
    from motet.core.commands.decorator import MotetContext, get_motet_context
    from motet.core.commands.context import get_motet_context_optional

    motet = get_motet_context_optional()  # None outside a command

Notes:
    - Must not import decorator at module level (avoids circular imports).
    - Builtin command imports stay lazy inside Motet*Helper methods.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple

from motet_sdk.streams import ToolOutputBudget

import structlog

from motet.core.commands.context.composition import MotetCompositionMixin
from motet.core.commands.context.helpers import (
    MotetAgentsHelper,
    MotetEventsHelper,
    MotetCommandsHelper,
    MotetConversationsHelper,
    MotetLockboxHelper,
    MotetMemoryHelper,
    MotetModelsHelper,
    MotetSchedulesHelper,
    MotetToolsHelper,
    MotetVaultHelper,
    MotetWorkflowsHelper,
)
from motet.core.commands.context.observers import TemporaryObserver
from motet.core.commands.context.state import MotetStateHelper
from motet.core.commands.context.streaming import MotetStreamingMixin
from motet.core.commands.distributed import DistributedCommand
from motet.core.workers.concurrency_primitives import WorkerLocal, WorkerLock

if TYPE_CHECKING:
    from motet.core.commands.continuation import ContinuationJournal
    from motet.core.artifacts.permitted_store import PermittedArtifactStore
    from motet.core.artifacts.scoped_store import ScopedArtifactStore

logger = structlog.get_logger(__name__)

def remaining_command_timeout_seconds(command: Any) -> Optional[int]:
    """Seconds left on a command's communicator budget."""
    if command is None:
        return None
    ctx = getattr(command, "distributed_context", None)
    raw_total = getattr(ctx, "timeout_seconds", None) if ctx is not None else None
    try:
        total = int(raw_total) if raw_total is not None else None
    except (TypeError, ValueError):
        return None
    if total is None or total < 1:
        return None
    started = getattr(command, "distribution_started_at", None)
    if started is None and ctx is not None:
        started = getattr(ctx, "created_at", None)
    return max(1, int(total - _elapsed_seconds(started)))


def _elapsed_seconds(started: Any) -> float:
    if started is None:
        return 0.0
    parsed = started
    if isinstance(started, str):
        try:
            parsed = datetime.fromisoformat(started.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
    if not isinstance(parsed, datetime):
        return 0.0
    if parsed.tzinfo is not None:
        now = datetime.now(timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
    else:
        now = datetime.utcnow()
    return max(0.0, (now - parsed).total_seconds())


# Per-task MotetContext. WorkerLocal is contextvars so nested portal
# children on the same OS thread do not share identity.
_motet_context = WorkerLocal()

def get_motet_context() -> 'MotetContext':
    """
    Get the current MotetContext from task-local storage.
    
    This allows decorated commands to access MotetContext without requiring
    it as an explicit parameter. The context is automatically set by the
    @motet.command decorator during execution.
    
    Uses WorkerLocal (contextvars) so concurrent join/apply children on
    the same worker thread each see their own context.
    
    Returns:
        MotetContext: The current motet context
        
    Raises:
        RuntimeError: If called outside of a @motet.command
        
    Example:
        @motet.command()
        def my_command(data: MyData) -> Dict[str, Any]:
            # Access motet context without parameter
            motet = get_motet_context()
            task_id = motet.task_id
            result = motet.do(other_command, ...)
            return {"result": result}
            
        # Or with helper functions
        def helper_function():
            motet = get_motet_context()
            return motet.task_id
    """
    if not hasattr(_motet_context, 'current'):
        raise RuntimeError(
            "MotetContext not available. "
            "This function must be called within a @motet.command execution context."
        )
    context: "MotetContext" = _motet_context.current
    return context


def get_motet_context_optional() -> Optional['MotetContext']:
    """The running command's MotetContext, or None outside a ``@motet.command``.

    For code that runs both inside a command and outside one (a builtin
    tool called directly in a test or a local harness).
    """
    try:
        return get_motet_context()
    except RuntimeError:
        return None


def _set_motet_context(motet: 'MotetContext') -> None:
    """
    Internal: Set the current MotetContext in worker-local storage.
    
    This is called automatically by the @motet.command decorator.
    Do not call this directly in user code.
    
    Args:
        motet: MotetContext to set
    """
    _motet_context.current = motet


def _clear_motet_context() -> None:
    """
    Internal: Clear the current MotetContext from worker-local storage.
    
    This is called automatically by the @motet.command decorator
    to clean up after execution. Do not call this directly in user code.
    Prevents memory leaks in worker pools.
    """
    if hasattr(_motet_context, 'current'):
        del _motet_context.current


def runtime_vault_client(motet: 'MotetContext') -> Any:
    """The vault client behind ``motet.vault``, for runtime code only; None when the vault is off.

    It reads what ``motet.vault`` refuses (the platform's provider keys), so
    it is not on the SDK and bundle code never reaches it.
    """
    client = None
    command = getattr(motet, "_command", None)
    if command:
        client = command.get_vault_client()
    if client is None:
        client = (getattr(motet, "_worker_context", None) or {}).get("vault_client")
    return client


class MotetContext(MotetStreamingMixin, MotetCompositionMixin):
    """
    Unified context for decorated distributed commands.

    Strongly-typed access to identity, resource helpers, composition,
    streaming, and response formatting. Bundle authors type the second
    command parameter as MotetContext (SDK Protocol); this class is the
    runtime implementation.

    Attributes:
        task_id: Current task identifier
        conversation_id: Current conversation identifier
        command_id: Current command identifier
        tenant_id: Tenant context
        principal_id: User/principal context
        project_id: project identifier
        metadata: Command metadata
        stream_key: Redis stream key (for streaming commands)
        bundle_id: The bundle that registered this command (None outside a bundle)
        redis: Portal-aware Redis client (redis-py-shaped; safe on the worker loop)

    Resource Access:
        state: The bundle's key-value state (get / set / delete / keys, by scope)
        memory: Memory helper (store / recall / tag / forget)
        tools: Tools helper (get / list / execute)
        agents: Agents helper (list / get / turn)
        models: Models helper (list / get / infer / stream)
        workflows: Workflows helper (list / get / run)
        schedules: Schedules helper (create / list)
        commands: Commands helper (list / get / run)
        conversations: Conversations helper (list / get / clear / register / rename)
        vault: Vault helper (get_credential / store_credential / get_api_key)
        events: Publish events on the tenant's event bus
        artifact_store: Artifact store with pre-bound isolation context
        observer_manager: Event observer manager (advanced)

    Command Composition:
        do(): Execute command and unwrap data or raise
        join(): Execute commands in parallel and unwrap all results or raise
        apply(): Apply command to multiple inputs and unwrap results
        maybe(): Execute command and return (data, error) tuple
        dispatch(): Dispatch commands without waiting (fire-and-forget)

    Streaming Helpers:
        ensure_stream(): Ensure stream exists with TTL (unified task stream by default)
        stream_event(): Stream events to unified task stream (default) or custom stream
        stream_token(): Stream LLM tokens (convenience)

    Event Bus Helpers:
        publish_event(): Publish event to EventBus (convenience wrapper)
        observe_events(): Observe events from EventBus during execution (context manager)

    Response Helpers:
        add_warning(): Attach a non-fatal warning to the decorator envelope
        last_metadata: CommandMetadata from the most recent do/join/apply/maybe
        last_join_metadata: each child's metadata from the most recent join (runtime only)
        spend_usd / add_spend: priced model spend under this command, written to its envelope (runtime only)
    """

    #: A resumable body's journal (set by the decorator for ``resumable=True``; None otherwise).
    _continuation_journal: Optional["ContinuationJournal"] = None

    def __init__(
        self,
        command_instance: Optional[DistributedCommand] = None,
        redis: Optional[Any] = None,
        worker_context: Optional[Dict[str, Any]] = None,
        # Fallback parameters for tests (production passes command_instance)
        task_id: str = "",
        conversation_id: str = "",
        command_id: str = "",
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        bundle_id: Optional[str] = None,
        namespace: Optional[str] = None,
    ):
        """
        Initialize MotetContext.
        
        In production, only command_instance should be provided. The context
        properties will delegate to the command instance's distributed_context.
        
        Tests may pass the fallback identifiers instead of a command instance.
        
        Args:
            command_instance: Reference to the command instance (provides all context)
            redis: Redis client; wrapped in a portal-aware facade so operations
                never block the worker event loop
            worker_context: Full worker context dict
            task_id: Fallback task identifier (for testing only)
            conversation_id: Fallback conversation identifier (for testing only)
            command_id: Fallback command identifier (for testing only)
            tenant_id: Fallback tenant identifier (for testing only)
            principal_id: Fallback principal identifier (for testing only)
            project_id: Fallback project identifier (for testing only)
            metadata: Fallback metadata (for testing only)
            bundle_id: The bundle that registered the command
            namespace: The namespace the command's name is under (None outside a bundle)
        """
        self._command = command_instance
        self._bundle_id = (bundle_id or "").strip() or None
        self._namespace = (namespace or "").strip() or None
        # Expose Redis as the portal-aware facade: every operation awaits the
        # shared async client when a command portal is open and delegates to
        # the injected sync client otherwise. Command authors write ordinary
        # redis-py calls without blocking the worker event loop.
        if redis is not None:
            from motet.core.distributed.redis_manager import (
                PortalRedisClient,
                get_portal_redis_client,
            )

            if not isinstance(redis, PortalRedisClient):
                redis = get_portal_redis_client(sync_client=redis)
        self.redis = redis
        self._worker_context = worker_context or {}
        
        # Fallbacks for testing (only used when command_instance is None)
        self._task_id_fallback = task_id
        self._conversation_id_fallback = conversation_id
        self._command_id_fallback = command_id
        self._tenant_id_fallback = tenant_id
        self._principal_id_fallback = principal_id
        self._project_id_fallback = project_id
        self._metadata_fallback = metadata or {}

        # Initialize token buffer state per-instance
        self._token_buffer_lock = WorkerLock()
        self._token_buffer_parts = []
        self._token_buffer_chars = 0
        self._token_last_flush_s = 0.0
        # TTLs ensure_stream chose, by stream key; event XADDs use the default otherwise.
        self._stream_ttls: Dict[str, int] = {}
        # When this context last set each stream's TTL (wall clock, the TTL set): events between refreshes skip the EXPIRE.
        self._stream_ttl_set: Dict[str, Tuple[float, int]] = {}
        self._tool_output_budget = ToolOutputBudget()  # motet.tool_output: one tool call's live output caps
        self._warnings: List[str] = []
        self._last_metadata: Optional[Any] = None
        self._last_join_metadata: List[Any] = []
        # Spend of a context that has no command instance (tests); a command keeps its own on the instance.
        self._spend_usd: Optional[float] = None
    
    # === Context Properties (delegate to command instance) ===
    
    @property
    def task_id(self) -> str:
        """Task identifier (delegates to command if available, else uses fallback)."""
        if self._command:
            return self._command.distributed_context.task_id
        return self._task_id_fallback
    
    @property
    def conversation_id(self) -> str:
        """Conversation identifier (delegates to command if available, else uses fallback)."""
        if self._command:
            return self._command.distributed_context.conversation_id
        return self._conversation_id_fallback
    
    @property
    def command_id(self) -> str:
        """Command identifier (delegates to command if available, else uses fallback)."""
        if self._command:
            return self._command.command_id
        return self._command_id_fallback
    
    @property
    def tenant_id(self) -> str:
        """Tenant identifier (delegates to command if available, else uses fallback)."""
        if self._command:
            return self._command.distributed_context.tenant_id
        return self._tenant_id_fallback
    
    @property
    def principal_id(self) -> str:
        """Principal/user identifier (delegates to command if available, else uses fallback)."""
        if self._command:
            return self._command.distributed_context.principal_id
        return self._principal_id_fallback
    
    @property
    def project_id(self) -> str:
        """project identifier (delegates to command if available, else uses fallback)."""
        if self._command:
            return self._command.distributed_context.project_id
        return self._project_id_fallback
    
    @property
    def bundle_id(self) -> Optional[str]:
        """The bundle that registered this command; None for a command outside a bundle."""
        return self._bundle_id

    @property
    def namespace(self) -> Optional[str]:
        """The namespace this command's name is under (its ``motet.state`` and events); None outside a bundle."""
        return self._namespace

    @property
    def metadata(self) -> Dict[str, Any]:
        """
        Metadata (delegates to command if available, else uses fallback).

        Always returns a live mutable dict. Do not use ``metadata or {}`` —
        an empty ``{}`` is falsy and would return a throwaway new dict, so
        callers stamping keys (e.g. model_provider for web_search) would
        silently lose updates.
        """
        if self._command:
            meta = self._command.distributed_context.metadata
            if meta is None:
                self._command.distributed_context.metadata = {}
                return self._command.distributed_context.metadata
            return meta
        return self._metadata_fallback

    @property
    def cancel_scopes(self) -> List[str]:
        """Cancel scopes this command lives under (ADR-0131). Empty when no command."""
        if self._command:
            return list(
                getattr(self._command.distributed_context, "cancel_scopes", None) or []
            )
        return []

    def push_cancel_scope(self, scope_id: str) -> None:
        """Mark this command as a cancellable subtree and inherit the scope downward."""
        if not self._command:
            return
        from motet.core.distributed.task_control import push_own_cancel_scope

        push_own_cancel_scope(self._command, scope_id)

    def _composition_cancel_kwargs(self) -> Dict[str, Any]:
        scopes = self.cancel_scopes
        return {"cancel_scopes": scopes} if scopes else {}

    def _remaining_timeout_seconds(self) -> Optional[int]:
        return remaining_command_timeout_seconds(self._command)

    def _with_composition_timeout(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Inherit remaining parent budget unless the caller set a timeout."""
        out = dict(kwargs)
        if out.get("timeout_seconds") is None:
            remaining = self._remaining_timeout_seconds()
            if remaining is not None:
                out["timeout_seconds"] = remaining
        return out
    
    @property
    def stream_key(self) -> str:
        """
        Redis stream key for this command (single source of truth for streaming).
        
        Returns the stream key from the command instance if available,
        otherwise defaults to unified task stream (ADR-0050).
        
        Stream key is set during command initialization with priority:
        1. data.stream_key (runtime, highest priority)
        2. @motet.command(stream_key=...) (decorator config)
        3. Unified task stream (default: {tenant}:task:{task_id}:response)
        
        Returns:
            Stream key (unified task stream by default)
            
        Example:
            # Access stream key (uses command's stream_key or unified task stream)
            stream_key = motet.stream_key
            
            # All stream methods use this automatically
            motet.stream_event("event")  # Uses motet.stream_key
        """
        if self._command and hasattr(self._command, 'stream_key') and self._command.stream_key:
            return self._command.stream_key
        # Default to unified task stream (ADR-0050 / issue #228)
        from motet.core.distributed.tenant_keys import task_response_stream

        return task_response_stream(self.tenant_id, self.task_id)
    
    @property
    def distributed_context(self) -> Any:
        """
        Full distributed context (advanced use only).
        
        Provides access to the complete DistributedCommandContext including
        routing, priority, retry settings, and tracing information.
        
        For most use cases, prefer the convenience properties like motet.task_id,
        motet.conversation_id, etc.
        
        Returns:
            DistributedCommandContext instance or None if no command
            
        Example:
            # Advanced: Access routing hints
            target_worker = motet.distributed_context.target_worker_id
            priority = motet.distributed_context.priority
            
            # Advanced: Access retry settings
            max_retries = motet.distributed_context.max_retries
            
            # Preferred: Use convenience properties
            task_id = motet.task_id  # Simpler than motet.distributed_context.task_id
        """
        return self._command.distributed_context if self._command else None
    
    # === Resource Access (strongly typed) ===
    
    @property
    def memory(self) -> Any:
        """
        The caller's facts (ADR-0084: store / recall / forget delegate to the memory commands when context exists).

        Returns:
            MotetMemoryHelper when memory_manager present, else None

        Example:
            motet.memory.store("You prefer short answers", kind="preference", subject="answer length")
            items = motet.memory.recall(query="how long should answers be?", limit=5)
        """
        if self._worker_context.get("memory_manager") is None:
            return None
        return MotetMemoryHelper(self)
    
    @property
    def state(self) -> MotetStateHelper:
        """
        The running bundle's key-value state.

        Values are JSON under a string key, in the scope named: ``bundle``
        (every Motet in the tenant), ``motet`` (the default), ``user`` or
        ``conversation``. The scope's ids come from this command's identity.

        Example:
            motet.state.set("last_run", {"at": "2026-09-29"})
            plan = motet.state.get("plan", scope="conversation")
            names = motet.state.keys(prefix="docs:", scope="namespace")
        """
        return MotetStateHelper(self)

    @property
    def stack(self) -> Any:
        """
        MotetStack instance for accessing core functionality.
        
        Returns:
            MotetStack instance from worker context
            
        Example:
            tool_registry = motet.stack.tool_registry
            memory_manager = motet.stack.memory_manager
        """
        return self._worker_context.get("stack")
    
    @property
    def tools(self) -> Any:
        """
        Tool registry for accessing available tools (ADR-0084: delegates execute to tool_execution when context exists).
        
        Returns:
            MotetToolsHelper wrapping the registry when registry is present, else None
            
        Example:
            weather_tool = motet.tools.get("weather")
            result = motet.tools.execute("core.weather", {"location": "San Francisco"})
        """
        reg = self._worker_context.get("tool_registry")
        if reg is None:
            return None
        return MotetToolsHelper(self, reg)

    @property
    def agents(self) -> "MotetAgentsHelper":
        """Agent facade (list/get/turn); turn delegates to agent_turn command."""
        return MotetAgentsHelper(self)

    @property
    def models(self) -> "MotetModelsHelper":
        """Model facade (list/get/infer/stream); infer/stream delegate to model commands."""
        return MotetModelsHelper(self)

    @property
    def workflows(self) -> "MotetWorkflowsHelper":
        """Workflow facade (list/get/run); run delegates to workflow_execution command."""
        return MotetWorkflowsHelper(self)

    @property
    def schedules(self) -> "MotetSchedulesHelper":
        """Schedule facade (create/list); create uses ScheduleCommand."""
        return MotetSchedulesHelper(self)

    @property
    def commands(self) -> "MotetCommandsHelper":
        """Command discovery and run-by-type (list/get/run) for dynamic dispatch."""
        return MotetCommandsHelper(self)

    @property
    def conversations(self) -> "MotetConversationsHelper":
        """Conversations helper (list/get/clear/register/rename/search); delegates to conversation commands when context exists."""
        return MotetConversationsHelper(self)

    @property
    def function_discovery_store(self) -> Optional[Any]:
        """
        Function discovery vector store for semantic search (ADR-0051).
        
        Returns:
            FunctionDiscoveryVectorStore instance from worker context, or None if not available
            
        Example:
            if motet.function_discovery_store:
                results = motet.function_discovery_store.search_functions("get weather")
        """
        return self._worker_context.get("function_discovery_store")
    
    @property
    def vault(self) -> Any:
        """
        Vault helper for secure credential access.

        Identity is this MotetContext. Do not pass tenant, principal, or
        a context object — ``get_credential("zoom_oauth")`` is enough.
        Platform credentials and tenant encryption keys raise
        PermissionError.

        Returns:
            MotetVaultHelper when a vault client is available, else None

        Example:
            creds = motet.vault.get_credential("zoom_oauth")
            api_key = motet.vault.get_api_key("weather")
        """
        client = runtime_vault_client(self)
        if client is None:
            return None
        return MotetVaultHelper(self, client)
    
    @property
    def lockbox(self) -> MotetLockboxHelper:
        """
        The Lockbox of the person this command runs as, for a tools bundle's code.

        ``use(entry)`` returns that person's entry when the bundle's
        manifest names it, its ``config/exec.yaml`` declares the hosts its
        code reaches and the person allowed the bundle in this project; it
        raises ``PermissionError`` or ``motet_sdk.LockboxEntryUnavailable``
        otherwise. Runtime code is refused: it reads an entry through
        ``motet.core.security.lockbox`` as its own consumer.

        Example:
            github = motet.lockbox.use("github")   # github.value, github.account
        """
        return MotetLockboxHelper(self, runtime_vault_client(self))

    @property
    def events(self) -> Optional[MotetEventsHelper]:
        """
        Event bus for publishing custom events.

        ``publish`` is ``publish_event``: it skips while a resumable body
        replays. Receive events with ``observe_events``.

        Returns:
            MotetEventsHelper when the worker has an event bus, else None

        Example:
            motet.events.publish({
                "kind": "payment_initiated",
                "source": "payment_service",
                "data": {"amount": 100, "currency": "USD"},
                "timestamp": datetime.utcnow().isoformat(),
                "priority": 5,
                "correlation_id": motet.command_id,
                "tags": ["payment", "audit"],
                "metadata": {}
            })
        """
        if self._worker_context.get("event_bus") is None:
            return None
        return MotetEventsHelper(self)

    @property
    def observer_manager(self) -> Any:
        """
        Event observer manager for registering custom observers.
        
        Advanced use - most commands should use motet.events for simple
        event publishing. Use this when you need to observe/react to events
        from other commands during execution.
        
        For common cases, prefer motet.observe_events() context manager.
        
        Returns:
            EventObserverManager instance from worker context
            
        Example:
            import structlog
            from motet.core.workers.observers import Observer, EventFilter
            
            logger = structlog.get_logger(__name__)
            
            class MyObserver(Observer):
                def get_event_filter(self):
                    return EventFilter(event_types={"payment_completed"})
                
                def on_event(self, event):
                    logger.info("payment_completed", data=event.data)
            
            observer = MyObserver("my_observer")
            motet.observer_manager.register_observer(observer)
            try:
                # Do work that triggers events
                result = process_payments(...)
            finally:
                motet.observer_manager.unregister_observer(observer)
        """
        return self._worker_context.get("observer_manager")
    
    @property
    def artifact_store(self) -> "ScopedArtifactStore | PermittedArtifactStore":
        """
        Artifact store with pre-bound isolation context.
        
        Provides convenient access to artifact storage with automatic tenant/principal/project
        scoping. All isolation parameters are pre-bound from the command's execution context,
        eliminating repetitive parameter passing.
        
        Returns:
            ScopedArtifactStore instance with pre-bound isolation context
            
        Example:
            # Get artifact metadata (no isolation params needed)
            meta = motet.artifact_store.get_metadata(artifact_id)
            
            # Store new artifact
            new_id = motet.artifact_store.put(
                payload=b"data",
                content_type="text/plain",
                kind=ArtifactKind.USER_UPLOAD
            )
            
            # Find derived artifact
            existing = motet.artifact_store.find_derived(
                source_id,
                ArtifactKind.DERIVED_IMAGE_BASE
            )
        """
        # Lazy initialization on first access
        if not hasattr(self, "_scoped_artifact_store"):
            self._scoped_artifact_store: "ScopedArtifactStore | PermittedArtifactStore"
            from motet.core.artifacts.scoped_store import ScopedArtifactStore
            from motet.core.artifacts import get_artifact_store
            
            self._scoped_artifact_store = ScopedArtifactStore(
                store=get_artifact_store(),
                tenant_id=self.tenant_id,
                principal_id=self.principal_id,
                project_id=self.project_id,
            )
            from motet.core.commands.context.state import running_bundle_id

            if running_bundle_id(self) not in (None, "core"):
                # A bundle reaches the store through its manifest's ``artifacts`` permission.
                from motet.core.artifacts.permitted_store import PermittedArtifactStore

                self._scoped_artifact_store = PermittedArtifactStore(self._scoped_artifact_store, self)

        return self._scoped_artifact_store
    
    def resolve_conversation_id(self, explicit_id: Optional[str] = None) -> str:
        """
        Resolve conversation ID with explicit override, context fallback, or empty string.
        
        This centralizes the common pattern of preferring an explicit conversation_id
        parameter while falling back to the command's execution context.
        
        Args:
            explicit_id: Explicit conversation ID (e.g., from command data)
            
        Returns:
            Resolved conversation ID (never None, empty string if not available)
            
        Example:
            # In command with optional conversation_id in data
            conversation_id = motet.resolve_conversation_id(data.conversation_id)
            
            # Store artifact with resolved conversation_id
            artifact_id = motet.artifact_store.put(
                payload=data.payload,
                metadata={"conversation_id": conversation_id}
            )
        """
        return explicit_id or self.conversation_id or ""
    
    def log_fields(self, **extra) -> Dict[str, Any]:
        """
        Get standard logging fields for distributed context.
        
        Provides consistent structured logging fields across all commands,
        reducing boilerplate in log statements.
        
        Args:
            **extra: Additional fields to merge into the result
            
        Returns:
            Dict with standard distributed context fields plus extras
            
        Example:
            import structlog
            logger = structlog.get_logger(__name__)
            
            # Standard pattern (old):
            logger.info(
                "create_artifact_started",
                artifact_id=artifact_id,
                bytes=len(payload),
                tenant_id=motet.tenant_id,
                principal_id=motet.principal_id,
                project_id=motet.project_id,
                task_id=motet.task_id,
                command_id=motet.command_id,
            )
            
            # With log_fields helper (new):
            logger.info(
                "create_artifact_started",
                **motet.log_fields(artifact_id=artifact_id, bytes=len(payload))
            )
        """
        return {
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "command_id": self.command_id,
            **extra
        }
    
    def observe_events(
        self,
        event_types: Set[str],
        callback: Callable[[Any], None],
        priority: Optional[int] = None,
        custom_filter: Optional[Callable[[Any], bool]] = None
    ) -> "TemporaryObserver":
        """
        Observe specific events during command execution (context manager).
        
        Automatically registers and unregisters observer for clean lifecycle.
        This is the recommended way to observe events - simpler than manually
        managing observer_manager registration/unregistration.
        
        Args:
            event_types: Set of event types to observe (e.g., {"payment_completed"})
            callback: Function to call when events match (receives Event object)
            priority: Minimum priority level (default: EventPriority.NORMAL)
            custom_filter: Optional additional filter function
            
        Returns:
            Context manager that handles observer lifecycle
            
        Example:
            import structlog
            logger = structlog.get_logger(__name__)
            # Observe payment events during order processing
            def handle_payment(event):
                logger.info("payment", amount=event.data.get('amount'))
            
            with motet.observe_events(
                event_types={"payment_completed", "payment_failed"},
                callback=handle_payment
            ):
                # Events are captured during this block
                result = process_payment_batch(...)
            # Observer automatically unregistered here
            
        Advanced example with custom filter:
            import structlog
            logger = structlog.get_logger(__name__)
            def handle_large_payment(event):
                logger.info("large_payment", data=event.data)
            
            with motet.observe_events(
                event_types={"payment_completed"},
                callback=handle_large_payment,
                custom_filter=lambda event: event.data.get("amount", 0) > 1000
            ):
                process_payments(...)
        """
        from motet.core.workers.observers import EventPriority

        custom_filter = self._observe_scope_filter(event_types, custom_filter)
        return TemporaryObserver(
            observer_manager=self.observer_manager,
            event_types=event_types,
            callback=callback,
            priority=priority if priority is not None else EventPriority.NORMAL,
            custom_filter=custom_filter,
            command_id=self.command_id
        )
    
    def _observe_scope_filter(
        self, event_types: Set[str], custom_filter: Optional[Callable[[Any], bool]],
    ) -> Optional[Callable[[Any], bool]]:
        """Refuse (or log) an observer the bundle's manifest does not declare; narrow it to the own scope.

        Runtime code observes every event. Bundle code needs ``events:
        observe`` covering each kind; unless it declares ``observe_scope:
        tenant`` its observer sees only events in its own scope
        (``motet_sdk.permissions.event_in_own_scope``).
        """
        from motet_sdk.permissions import SCOPE_TENANT, event_in_own_scope, observe_refusal

        from motet.core.bundles import permissions
        from motet.core.commands.context.state import running_bundle_id

        bundle = running_bundle_id(self)
        if not bundle or bundle == "core":
            return custom_filter
        declared = permissions.declared(bundle)
        namespace = permissions.namespace_of_bundle(bundle)
        reason = observe_refusal(bundle, event_types, permissions=declared)
        if reason:
            permissions.log_or_raise(bundle, "events", reason)
        if declared.events.observe_scope == SCOPE_TENANT:
            return custom_filter
        conversation_id, task_id = str(self.conversation_id or ""), str(self.task_id or "")
        inner = custom_filter

        def in_scope(event: Any) -> bool:
            mapping = event.to_dict() if hasattr(event, "to_dict") else event
            if not event_in_own_scope(namespace, mapping, conversation_id=conversation_id, task_id=task_id):
                return False
            return inner(event) if inner is not None else True

        return in_scope

    def _event_depth(self) -> int:
        """How many handlers deep this command runs: 0 unless an event handler started it."""
        try:
            return max(0, int(self.metadata.get("event_depth") or 0))
        except (TypeError, ValueError):
            return 0

    # === Event Publishing Helpers ===
    
    def publish_event(self, event: Dict[str, Any]) -> None:
        """
        Publish event to EventBus (convenience wrapper for motet.events.publish).
        
        This is a convenience method that wraps motet.events.publish() for consistency
        with other motet helper methods like stream_event() and ensure_stream().
        
        The event goes out as this command's tenant: one that names no
        ``tenant_id`` is given ``self.tenant_id`` (in ``data``, where the
        bus reads it), and one that names another tenant is refused with
        ``PermissionError`` (``motet_sdk.events``). Bundle code publishes
        only ``{namespace}.*`` kinds: a kind without a dot is put under the
        bundle's namespace, and another namespace is refused with
        ``PermissionError``. The event leaves with a fresh ``event_id`` and
        the runtime's ``provenance``. Runtime code that must publish on a
        given tenant's channel calls the event bus directly.

        Args:
            event: Event dictionary with fields like 'kind', 'data', 'timestamp', etc.

        Raises:
            PermissionError: the event names a tenant other than the command's,
                or bundle code named a kind outside its namespace.
            
        Example:
            # Publish a custom event
            motet.publish_event({
                "kind": "custom_event",
                "task_id": motet.task_id,
                "data": {"status": "processing"},
                "timestamp": datetime.utcnow().isoformat()
            })
            
            # Equivalent to:
            # motet.events.publish({...})
        """
        # Journal replay: this glue segment ran in an earlier slice and already
        # published this event — skip instead of duplicating (ADR-0150).
        if getattr(self, "replaying", False):
            return
        from motet.core.bundles.permissions import namespace_of_bundle, require
        from motet.core.commands.context.state import running_bundle_id

        from motet_sdk.events import event_for_tenant, namespaced_kind, stamp_provenance

        require(self, "events", level="publish")
        bundle = running_bundle_id(self)
        # A bundle's events are its namespace's: the kind's head and the publisher.
        publisher = namespace_of_bundle(bundle) if bundle and bundle != "core" else "core"
        event = dict(event or {})
        if publisher != "core":
            event["kind"] = namespaced_kind(publisher, event.get("kind"))
        event = event_for_tenant(event, self.tenant_id)
        event = stamp_provenance(
            event, publisher=publisher, command_id=self.command_id, principal_id=self.principal_id,
            tenant_id=self.tenant_id, project_id=self.project_id, depth=self._event_depth(),
        )
        bus = self._worker_context.get("event_bus")
        if bus is not None:
            bus.publish(event)
    
    # === Response Helpers (ADR-0029) ===

    def add_warning(self, message: str) -> None:
        """Attach a non-fatal warning; the decorator copies these onto the envelope.

        Command bodies should ``return data`` (or raise) and call this for
        warnings instead of ``return motet.create_response(..., warnings=...)``.
        """
        text = str(message).strip()
        if text:
            self._warnings.append(text)

    @property
    def last_metadata(self) -> Optional[Any]:
        """``CommandMetadata`` from the most recent ``do`` / ``join`` / ``apply`` / ``maybe``."""
        return self._last_metadata

    @property
    def last_join_metadata(self) -> List[Any]:
        """Each child's envelope ``metadata`` (a dict) from the most recent ``join``, in order. Runtime only.

        A join resumed after a suspended wait reports no time of its own; its
        children's metadata still say how long each ran.
        """
        return self._last_join_metadata

