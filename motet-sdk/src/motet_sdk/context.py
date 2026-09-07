"""
Motet SDK - MotetContext protocol (type stubs for IDE and type checking).

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Bundle authors type-hint the second parameter of commands as MotetContext.
At runtime the actual implementation is injected by the Motet runtime.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable


@runtime_checkable
class MemoryHelper(Protocol):
    """Memory helper. store / recall / tag / forget.

    Writes and recall raise CommandExecutionError on transport or
    infrastructure failure. An empty recall list means no matching
    memories, never that the store was unreachable.
    """

    def store(
        self,
        content: str,
        type: str = "note",
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]: ...

    def recall(
        self,
        query: str = "",
        limit: int = 10,
        tags: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]: ...

    def tag(
        self,
        tags: Optional[List[str]] = None,
        op: str = "add",
        memory_ids: Optional[List[str]] = None,
        conversation_id: Optional[str] = None,
        filter_tag: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]: ...

    def forget(
        self,
        memory_ids: Optional[List[str]] = None,
        conversation_id: Optional[str] = None,
        filter_tag: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]: ...


@runtime_checkable
class ToolsHelper(Protocol):
    """Tools helper. get / list / execute. Use canonical tool names.

    execute() returns a tool observation dict. Tool-level failure is
    ``{"status": "error", "error": ...}``. Transport and other
    infrastructure errors raise.
    """

    def get(self, name: str) -> Any: ...

    def list(self) -> Dict[str, Any]: ...

    def execute(
        self,
        name: str,
        params: Dict[str, Any],
        *,
        allow: Optional[set] = None,
        deny: Optional[set] = None,
        timeout: Optional[float] = None,
        role: Optional[str] = None,
        persist_observation: bool = True,
    ) -> Dict[str, Any]: ...


@runtime_checkable
class AgentsHelper(Protocol):
    """Agents helper. list / get / turn.

    get() returns None only when the agent is absent. list() may fall
    back to local discovery after a command-transport failure.
    """

    def list(self, principal_roles: Optional[List[str]] = None) -> List[Dict[str, Any]]: ...

    def get(self, agent_id: str) -> Optional[Any]: ...

    def turn(self, agent_id: str, messages: List[Any], **kwargs: Any) -> Any: ...


@runtime_checkable
class ModelsHelper(Protocol):
    """Models helper. list / get / infer / stream.

    list() raises on infrastructure failure; an empty list means none
    exist. get() returns None only when the spec is absent.
    """

    def list(self, provider: Optional[str] = None) -> List[Any]: ...

    def get(self, provider: str, name: str) -> Optional[Any]: ...

    def infer(self, provider: str, model_name: str, messages: List[Any], **kwargs: Any) -> Any: ...

    def stream(self, provider: str, model_name: str, messages: List[Any], **kwargs: Any) -> Any: ...


@runtime_checkable
class WorkflowsHelper(Protocol):
    """Workflows helper. list / get / run.

    list() raises on infrastructure failure; an empty list means none
    exist. get() returns None only when the workflow is absent.
    """

    def list(self) -> List[Any]: ...

    def get(self, workflow_id: str) -> Optional[Any]: ...

    def run(self, workflow_id: str, context: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any: ...


@runtime_checkable
class SchedulesHelper(Protocol):
    """Schedules helper. create / list. create raises on failure."""

    def create(
        self,
        target_command_type: str,
        target_command_data: Dict[str, Any],
        schedule_type: str,
        **kwargs: Any,
    ) -> Any: ...

    def list(self) -> List[Any]: ...


@runtime_checkable
class CommandsHelper(Protocol):
    """Commands helper. list / get / run for discovery and run-by-type."""

    def list(self, bundle_id: Optional[str] = None) -> List[str]: ...

    def get(self, command_type: str) -> Optional[Any]: ...

    def run(self, command_type: str, data: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class ConversationsHelper(Protocol):
    """Conversations helper. list / get / clear / register / rename."""

    def list(
        self,
        limit: int = 100,
        agent_id: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]: ...

    def get(self, conversation_id: str) -> Dict[str, Any]: ...

    def clear(self, conversation_id: str) -> Dict[str, Any]: ...

    def register(
        self,
        conversation_id: str,
        title: Optional[str] = None,
        agent_id: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def rename(self, conversation_id: str, title: str) -> Dict[str, Any]: ...


@runtime_checkable
class VaultHelper(Protocol):
    """Vault helper. Identity is the current MotetContext.

    Do not pass tenant, principal, or a context object. None from
    get_credential / get_api_key means the secret is absent.
    """

    def get_credential(
        self, credential_key: str, **kwargs: Any
    ) -> Optional[Dict[str, Any]]: ...

    def store_credential(
        self,
        credential_key: str,
        credential_data: Dict[str, Any],
        **kwargs: Any,
    ) -> bool: ...

    def get_api_key(self, service_name: str, **kwargs: Any) -> Optional[str]: ...


class RedisLike(Protocol):
    """Portal-aware Redis client. Ordinary single-op redis-py calls plus
    a buffered pipeline(); pubsub, scan_iter, and WATCH/MULTI are not
    exposed.
    """

    def get(self, name: str) -> Any: ...

    def set(self, name: str, value: Any, **kwargs: Any) -> Any: ...

    def delete(self, *names: str) -> Any: ...

    def exists(self, *names: str) -> Any: ...

    def expire(self, name: str, time: Any) -> Any: ...

    def incr(self, name: str, amount: int = 1) -> Any: ...

    def hgetall(self, name: str) -> Any: ...

    def hset(self, name: str, key: Any = None, value: Any = None, mapping: Any = None) -> Any: ...

    def sadd(self, name: str, *values: Any) -> Any: ...

    def smembers(self, name: str) -> Any: ...

    def lrange(self, name: str, start: int, end: int) -> Any: ...

    def xadd(self, name: str, fields: Any, **kwargs: Any) -> Any: ...

    def zadd(self, name: str, mapping: Any, **kwargs: Any) -> Any: ...

    def pipeline(self, transaction: bool = True) -> Any: ...


class MotetContext(Protocol):
    """
    Protocol for the context injected into distributed commands.

    Use this type for the second parameter of your command function so that
    IDEs and type checkers understand motet.*. The real implementation
    is provided by the Motet runtime.

    Resource helpers raise on infrastructure failure. Absence is data:
    an empty list or None means the item does not exist. tools.execute
    is the exception — tool-level failure is returned as an observation
    dict. Soft error handling uses motet.maybe(...).
    """

    # --- Context identifiers ---
    @property
    def task_id(self) -> str:
        """Current task identifier."""
        ...

    @property
    def conversation_id(self) -> str:
        """Current conversation identifier."""
        ...

    @property
    def command_id(self) -> str:
        """Current command identifier."""
        ...

    @property
    def tenant_id(self) -> str:
        """Tenant context."""
        ...

    @property
    def principal_id(self) -> str:
        """User/principal context."""
        ...

    @property
    def motet_id(self) -> str:
        """Motet/environment identifier."""
        ...

    @property
    def metadata(self) -> Dict[str, Any]:
        """Command metadata (e.g. model_provider, model_name)."""
        ...

    @property
    def stream_key(self) -> str:
        """Redis stream key for this command (streaming)."""
        ...

    @property
    def redis(self) -> RedisLike:
        """Portal-aware Redis client (redis-py-shaped; safe on the worker loop).

        Ordinary redis-py calls work directly; pubsub, scan_iter iterators,
        and WATCH/MULTI transactions are not exposed.
        """
        ...

    # --- Resource access ---
    @property
    def memory(self) -> MemoryHelper:
        """Memory helper. store()/recall()/tag()/forget()."""
        ...

    @property
    def tools(self) -> ToolsHelper:
        """Tools helper. execute()/get()/list(); use canonical tool names."""
        ...

    @property
    def agents(self) -> AgentsHelper:
        """Agents helper. list()/get()/turn()."""
        ...

    @property
    def models(self) -> ModelsHelper:
        """Models helper. list()/get()/infer()/stream()."""
        ...

    @property
    def workflows(self) -> WorkflowsHelper:
        """Workflows helper. list()/get()/run()."""
        ...

    @property
    def schedules(self) -> SchedulesHelper:
        """Schedules helper. create()/list()."""
        ...

    @property
    def commands(self) -> CommandsHelper:
        """Commands helper. list()/get()/run() for discovery and run-by-type."""
        ...

    @property
    def conversations(self) -> ConversationsHelper:
        """Conversations helper. list()/get()/clear()/register()/rename()."""
        ...

    @property
    def vault(self) -> VaultHelper:
        """Vault helper. get_credential / store_credential / get_api_key."""
        ...

    @property
    def event_bus(self) -> Any:
        """Event bus for publishing custom events (unstable surface)."""
        ...

    @property
    def artifact_store(self) -> Any:
        """Artifact store with pre-bound isolation context (unstable surface)."""
        ...

    @property
    def replaying(self) -> bool:
        """True while a resumable body is fast-forwarding its journal on re-entry.

        The runtime already skips ``stream_event`` / ``publish_event`` during
        replay; check this before any other side effect that must not repeat
        (external writes not routed through commands). Always False in
        non-resumable commands and on the first slice.
        """
        ...

    # --- Helpers ---
    def resolve_conversation_id(self, explicit_id: Optional[str] = None) -> str:
        """Resolve conversation ID (explicit override or context fallback)."""
        ...

    def log_fields(self, **extra: Any) -> Dict[str, Any]:
        """Standard logging fields for distributed context."""
        ...

    # --- Event observation ---
    def observe_events(
        self,
        event_types: Any,  # Set[str] at runtime
        callback: Any,     # Callable[[Any], None] at runtime
        priority: Optional[int] = None,
        custom_filter: Optional[Any] = None,
    ) -> Any:
        """Observe specific events during command execution (context manager)."""
        ...

    # --- Streaming ---
    def ensure_stream(self, ttl_seconds: int = 3600, stream_key: Optional[str] = None) -> None:
        """Ensure stream exists with TTL."""
        ...

    def stream_event(self, event_type: str, stream_key: Optional[str] = None, **fields: Any) -> None:
        """Emit an event to the command stream."""
        ...

    def stream_token(self, token: str, stream_key: Optional[str] = None) -> None:
        """Stream an LLM token to the command stream."""
        ...

    def publish_event(self, event: Dict[str, Any]) -> None:
        """Publish event to the event bus."""
        ...

    # --- Response helpers ---
    def add_warning(self, message: str) -> None:
        """Attach a non-fatal warning copied onto the command envelope."""
        ...

    @property
    def last_metadata(self) -> Optional[Any]:
        """Metadata from the most recent do / join / apply / maybe."""
        ...

    def dispatch(
        self,
        commands: List[Any],
        max_parallel: Optional[int] = None,
        **distributed_kwargs: Any,
    ) -> List[str]:
        """Dispatch commands without waiting (fire-and-forget). Returns command IDs."""
        ...

    # --- Command composition ---
    def do(
        self,
        command: Any,
        data: Any,
        *,
        suspend: bool = False,
        command_template: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Execute command and return unwrapped data, or raise on error.

        ``suspend=True`` (commands declared ``resumable=True`` only) releases
        the worker slot while the child runs; the body re-enters when the
        child completes, with this call returning the recorded result.
        """
        ...

    def join(
        self,
        command_data_pairs: List[Tuple[Any, Any]],
        *,
        raise_on_first_error: bool = True,
        suspend: bool = False,
    ) -> List[Any]:
        """Execute multiple commands in parallel; return list of unwrapped results.

        ``suspend=True`` (resumable commands only) releases the worker slot
        for the whole barrier and re-enters once every child has completed.
        """
        ...

    def apply(
        self,
        command: Any,
        inputs: List[Any],
        *,
        command_template: Optional[Dict[str, Any]] = None,
        batch_size: Optional[int] = None,
        suspend: bool = False,
    ) -> List[Any]:
        """Apply the same command to multiple inputs in parallel; returns unwrapped list.

        ``suspend=True`` (resumable commands only) releases the worker slot
        while the batch runs; ``batch_size`` is not applied on that path.
        """
        ...

    def maybe(
        self,
        command: Any,
        data: Any,
        *,
        suspend: bool = False,
        command_template: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
        """Execute command; return (data, error) tuple. No exception on failure.

        ``suspend=True`` (resumable commands only) releases the worker slot
        for the wait, exactly as it does for ``do``.
        """
        ...
