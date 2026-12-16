"""
Motet - DistributedCommandSerializationMixin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Serialization / Redis transport mixin for DistributedCommand (issue #158).
    Extracted mechanically from distributed.py with no behavior change.

Usage:
    class DistributedCommand(DistributedCommandSerializationMixin, Command):
        ...

Notes:
    - A command type this process has not registered raises
      ``UnknownCommandTypeError`` (a ``ValueError``). Its message starts
      "Unknown command type: <type>" and says how many command types this
      process holds, its boot id and which command modules failed to
      import; the full report is logged as ``command_type_unknown``. When
      the type is a bundle's command and this worker's load of that bundle
      failed, ``BundleLoadFailedError`` carries the load's reason instead.
    - A transport whose ``_redis_data_key`` names command data that is
      stored but does not decrypt, or whose stored user grant is malformed,
      raises ``RecordUnreadable`` (the worker
      answers the command with that error type); data that is not stored
      raises ``ValueError`` ("Command payload not available").
    - Every command's data asks whether it goes to Valkey apart from its
      transport (``MOTET_REDIS_COMMAND_SIZE_THRESHOLD_BYTES``, 0 = always),
      read from the process's shared settings (``get_config``). A result is
      never stored apart: the task layer keeps it in the command's outcome.
"""

from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, Optional, Type, cast

import structlog
from pydantic import BaseModel

from motet.core.commands.base import Command, CommandStatus
from motet.core.commands.distributed_types import (
    DistributedCommandContext,
)

if TYPE_CHECKING:
    from motet.core.commands.distributed import DistributedCommand

logger = structlog.get_logger(__name__)

class UnknownCommandTypeError(ValueError):
    """This process has no registration for the command type it was asked to run."""

    def __init__(self, command_type: str, report: Dict[str, Any]) -> None:
        self.command_type = command_type
        self.report = report
        detail = (
            f"Unknown command type: {command_type}. This worker has {report.get('registry_size')} "
            f"command types registered (boot {report.get('boot_id')})"
        )
        failures = sorted(report.get("import_failures") or {})
        if failures:
            detail += f"; command modules failed to import: {', '.join(failures)}"
        super().__init__(detail)


def _unknown_command_type(command_type: str) -> UnknownCommandTypeError:
    """The error for an unregistered type, logged with this process's registry report."""
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.workers.platform_commands import registry_report

    report = registry_report(command_type)
    logger.error(
        "command_type_unknown",
        command_type=command_type,
        available_types=command_type_registry.get_command_types(),
        **report,
    )
    return UnknownCommandTypeError(command_type, report)


def _revealed_grant(context: Any) -> Optional[str]:
    """The compact user grant for the encrypted payload, or None."""
    grant = getattr(context, "user_grant", None)
    return grant.reveal() if grant is not None else None


class DistributedCommandSerializationMixin:
    """Mixin extracted from DistributedCommand (issue #158)."""

    # Host state initialized by DistributedCommand.__init__ / Command (for type checkers)
    command_id: str
    data: Any
    status: CommandStatus
    distributed_context: DistributedCommandContext
    retry_count: int
    queue_time_ms: Optional[float]
    execution_time_ms: Optional[float]
    network_time_ms: Optional[float]

    if TYPE_CHECKING:
        def get_command_type(self) -> str: ...

        def __init__(
            self,
            task_id: str,
            data: Any,
            command_id: Optional[str] = None,
            **distributed_kwargs: Any,
        ) -> None: ...

        @classmethod
        def _ensure_commands_registered(cls) -> None: ...

        @classmethod
        def _get_data_class(cls) -> Type[BaseModel]: ...


    def serialize_for_transport(self, target_worker_id: Optional[str] = None) -> str:
        """
        Serialize command for transport via Taskiq (synchronous version).

        Args:
            target_worker_id: The worker this copy is sent to, when known: a
                user grant is re-bound for it first (narrowed and bound into
                a bundle seat; re-bound out of one).

        Returns:
            JSON string representation of the command
        """
        # Option A transport format: envelope + payload.
        # The envelope contains execution context (routing/identity/tracing) and MUST be authoritative.
        # The payload contains only the command's Pydantic data model.
        envelope: Dict[str, Any] = {
            "command_id": self.command_id,
            "command_type": self.get_command_type(),
            "task_id": self.distributed_context.task_id,
            "conversation_id": getattr(self.distributed_context, "conversation_id", "") or "",
            "tenant_id": getattr(self.distributed_context, "tenant_id", "") or "",
            "principal_id": getattr(self.distributed_context, "principal_id", "") or "",
            # ADR-0056/stream encryption requires a non-empty project_id; default to "default"
            "project_id": getattr(self.distributed_context, "project_id", "") or "default",
            "parent_command_id": getattr(self.distributed_context, "parent_command_id", None),
            "parent_worker_id": getattr(self.distributed_context, "parent_worker_id", None),
            "cancel_scopes": list(getattr(self.distributed_context, "cancel_scopes", None) or []),
            "own_cancel_scope": getattr(self.distributed_context, "own_cancel_scope", None),
            "metadata": getattr(self.distributed_context, "metadata", {}) or {},
            "trace_id": getattr(self.distributed_context, "trace_id", None),
            "timeout_seconds": getattr(self.distributed_context, "timeout_seconds", None),
            "priority": getattr(self.distributed_context, "priority", None),
            "max_retries": getattr(self.distributed_context, "max_retries", None),
            "tenant_isolation_required": getattr(self.distributed_context, "tenant_isolation_required", None),
            "worker_security_level": getattr(self.distributed_context, "worker_security_level", None),
            "target_worker_id": getattr(self.distributed_context, "target_worker_id", None),
            "preferred_worker_ids": getattr(self.distributed_context, "preferred_worker_ids", []) or [],
            "worker_affinity": getattr(self.distributed_context, "worker_affinity", None),
            "avoid_worker_ids": getattr(self.distributed_context, "avoid_worker_ids", []) or [],
            "schedule_name": getattr(self.distributed_context, "schedule_name", None),
            "resumable": bool(getattr(self.distributed_context, "resumable", False)),
            "resume_epoch": int(getattr(self.distributed_context, "resume_epoch", 0) or 0),
            "continuation_parent_id": getattr(self.distributed_context, "continuation_parent_id", None),
            "created_at": getattr(self.distributed_context, "created_at", None),
            "status": self.status.value if hasattr(self.status, "value") else str(self.status),
        }
        transport: Dict[str, Any] = {"envelope": envelope}
        
        # NOTE: No debug logging here; transport serialization happens for every command and is noisy.
        
        
        # Get command-specific data and determine if it should be stored in Redis
        command_specific_data = self._get_command_specific_data()
        
        
        # A user grant rides only inside the encrypted payload (ADR-0158): a
        # command carrying one always stores it, whatever its size. A grant
        # about to expire is re-minted first.
        from motet.core.security.user_grant_dispatch import bind_for_target, refresh_if_due

        bind_for_target(self, target_worker_id)
        refresh_if_due(self)
        carries_grant = getattr(self.distributed_context, "user_grant", None) is not None

        # Check if data is large enough to warrant Redis storage
        if carries_grant or self._should_use_redis_storage(command_specific_data):
            # Store large data in Redis and include reference in transport payload
            redis_key = self._store_command_data_in_redis(command_specific_data)
            envelope["_redis_data_key"] = redis_key
            envelope["_data_size"] = self._estimate_data_size(command_specific_data)
        else:
            # Include data directly in transport payload for small data
            transport["payload"] = command_specific_data
        
        return json.dumps(transport, default=self._json_serializer)


    def _get_command_specific_data(self) -> Dict[str, Any]:
        """
        Serialize command data using Pydantic (ADR-0017 Phase 3 - Simplified).
        
        All command data classes are now Pydantic models, so we use
        model_dump(mode='json') for automatic, correct serialization.
        
        Returns:
            Dict[str, Any]: Command-specific data to include in serialization
        """
        # Use Pydantic's JSON mode for proper serialization of complex types
        dumped: Dict[str, Any] = self.data.model_dump(mode='json')
        return dumped


    def _should_use_redis_storage(self, data: Dict[str, Any]) -> bool:
        """
        Determine if data should be stored in Redis based on size and complexity.
        
        Args:
            data: Command-specific data to evaluate
            
        Returns:
            bool: True if data should be stored in Redis
        """
        from motet.core.config import get_config

        threshold = get_config().redis_command_size_threshold_bytes

        # If threshold is 0, always use Redis (when enabled)
        if threshold == 0:
            return True

        # Use Redis storage if data is larger than threshold or contains complex objects
        estimated_size = self._estimate_data_size(data)
        return estimated_size > threshold or self._contains_complex_objects(data)


    def _estimate_data_size(self, data: Dict[str, Any]) -> int:
        """
        Estimate the serialized size of data in bytes.
        
        Args:
            data: Data to estimate size for
            
        Returns:
            int: Estimated size in bytes
        """
        import json
        try:
            serialized = json.dumps(data, default=self._json_serializer)
            return len(serialized.encode('utf-8'))
        except (TypeError, ValueError):
            # Fallback estimation for non-serializable data
            return len(str(data).encode('utf-8'))


    def _contains_complex_objects(self, data: Dict[str, Any]) -> bool:
        """
        Check if data contains complex objects that benefit from MsgPack serialization.
        
        Args:
            data: Data to check
            
        Returns:
            bool: True if data contains complex objects
        """
        from motet.core.config import get_config

        complex_threshold = get_config().redis_command_complex_object_threshold

        for value in data.values():
            if isinstance(value, (list, dict)) and len(str(value)) > complex_threshold:
                return True
            elif hasattr(value, '__dict__') and not isinstance(value, (str, int, float, bool)):
                return True
        return False


    def _store_command_data_in_redis(self, data: Dict[str, Any]) -> str:
        """
        Store command data in Redis using RedisCommandDataManager (synchronous version).
        
        Args:
            data: Command-specific data to store
            
        Returns:
            str: Redis key where data was stored
        """
        from motet.core.distributed.redis_command_data_manager import get_redis_command_data_manager
        
        # Get Redis command data manager
        redis_manager = get_redis_command_data_manager()
        
        # Create a CommandData instance for this command type
        command_data: Any = self._create_command_data_instance(data)
        
        # Convert to dict for storage
        # Handle both BaseCommandData instances and dicts
        if hasattr(command_data, 'to_dict'):
            data_to_store = command_data.to_dict()
        elif hasattr(command_data, 'model_dump'):
            data_to_store = command_data.model_dump()
        elif isinstance(command_data, dict):
            data_to_store = command_data
        else:
            raise TypeError(f"Unexpected command_data type: {type(command_data)}")
        
        # Store in Redis with TTL based on command timeout (sync version)
        # Pass tenant_id for encryption at rest (ADR-0056 Phase 1B)
        grant = _revealed_grant(self.distributed_context)
        redis_key = redis_manager.store_command_data(
            command_id=self.command_id,
            data=data_to_store,
            command_timeout_seconds=self.distributed_context.timeout_seconds,
            command_type=self.get_command_type(),
            tenant_id=self.distributed_context.tenant_id if self.distributed_context.tenant_id else None,
            project_id=self.distributed_context.project_id if self.distributed_context.project_id else None,
            **({"user_grant": grant} if grant else {}),
        )
        
        return redis_key


    def _create_command_data_instance(self, data: Dict[str, Any]):
        """
        Create a CommandData instance from serialized data.
        
        Args:
            data: Serialized command data (dict or BaseCommandData instance)
            
        Returns:
            BaseCommandData: CommandData instance
        """
        from motet.core.commands.command_data_classes import get_command_data_class
        from motet.core.commands.base_command_data import BaseCommandData
        
        # If data is already a BaseCommandData instance, return it directly
        if isinstance(data, BaseCommandData):
            return data
        
        # Get the appropriate CommandData class for this command type
        command_type = self.get_command_type()
        data_class = get_command_data_class(command_type)
        
        if data_class:
            # IMPORTANT:
            # This method is used when *storing* command data in Redis, where `data` was produced by
            # `self.data.model_dump(...)`. Filtering out "DistributedCommandContext-like" keys is unsafe
            # because command payload schemas can legitimately include fields with the same names
            # (e.g., CreateArtifactData includes `conversation_id` and uses `metadata` for artifact metadata).
            #
            # Safer approach: keep only fields that are defined on the CommandData model.
            # A data class that accepts any field (a proxy for a command whose
            # code runs on another worker) keeps them all: the worker that runs
            # the command validates the payload with the real class.
            if (getattr(data_class, "model_config", None) or {}).get("extra") == "allow":
                filtered_data = dict(data)
            else:
                allowed_fields = set(getattr(data_class, "model_fields", {}).keys())
                filtered_data = {k: v for k, v in data.items() if k in allowed_fields}
            
            # NOTE: Removed noisy prints for model_inference deserialization.
            
            # Use Pydantic validation for command data creation
            pydantic_class = cast(Type[BaseCommandData], data_class)
            command_data = pydantic_class.model_validate(filtered_data)
            return command_data
        else:
            # No registered data class found (e.g. hot-loaded bundle commands whose data class
            # is only available on workers, not in the API process).  Returning the raw dict
            # preserves ALL fields (including bundle-specific ones like `name`, `shout`, etc.)
            # so that Redis storage and subsequent worker deserialization receive the full payload.
            return data


    def _json_serializer(self, obj):
        """
        Custom JSON serializer for types not handled by standard JSON (ADR-0017 Phase 3).
        
        Simplified for Pydantic-first architecture. Pydantic's mode='json' handles
        most serialization, so this only handles edge cases.
        
        Args:
            obj: Object to serialize
            
        Returns:
            Serializable representation of the object
            
        Raises:
            TypeError: If object is not JSON serializable
        """
        # Pydantic models - use JSON mode for proper serialization
        if hasattr(obj, 'model_dump'):
            return obj.model_dump(mode='json')
        
        # Datetime objects
        if isinstance(obj, datetime):
            return obj.isoformat()
        
        # Enum objects
        if isinstance(obj, Enum):
            return obj.value
        
        # Sets (convert to lists for JSON)
        if isinstance(obj, set):
            return list(obj)
        
        # Bytes - base64 encode for JSON transport (binary data)
        if isinstance(obj, bytes):
            import base64
            return base64.b64encode(obj).decode('utf-8')
        
        # Let JSON encoder handle everything else or raise error
        # This provides clearer error messages than silent fallbacks
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


    def to_dict(self) -> Dict[str, Any]:
        """
        Override base to_dict() to include command-specific data (ADR-0017 Phase 3).
        
        Returns:
            Dictionary with all command fields including data
        """
        # Get base command fields (Command.to_dict; mixins are not subclasses of Command)
        base_dict = Command.to_dict(cast(Command, self))
        
        # Add command-specific data using Pydantic serialization
        if hasattr(self, 'data') and self.data is not None:
            command_data = self._get_command_specific_data()
            base_dict.update(command_data)
        
        return base_dict


    def to_serializable_dict(self) -> Dict[str, Any]:
        """
        Convert command to a dictionary that can be serialized for network transport.
        
        Returns:
            Dictionary representation for transport
        """
        # Option A transport format: envelope + payload.
        # Keep execution state fields at top-level for retry/status tracking.
        base_dict: Dict[str, Any] = {
            "command_id": self.command_id,
            "command_type": self.get_command_type(),
            "task_id": self.distributed_context.task_id,
            "status": self.status.value if hasattr(self.status, "value") else str(self.status),
            "created_at": getattr(self.distributed_context, "created_at", None),
            "envelope": {
                "command_id": self.command_id,
                "command_type": self.get_command_type(),
                "task_id": self.distributed_context.task_id,
                "conversation_id": getattr(self.distributed_context, "conversation_id", "") or "",
                "tenant_id": getattr(self.distributed_context, "tenant_id", "") or "",
                "principal_id": getattr(self.distributed_context, "principal_id", "") or "",
                "project_id": getattr(self.distributed_context, "project_id", "") or "default",
                "parent_command_id": getattr(self.distributed_context, "parent_command_id", None),
                "parent_worker_id": getattr(self.distributed_context, "parent_worker_id", None),
                "cancel_scopes": list(getattr(self.distributed_context, "cancel_scopes", None) or []),
                "own_cancel_scope": getattr(self.distributed_context, "own_cancel_scope", None),
                "metadata": getattr(self.distributed_context, "metadata", {}) or {},
                "trace_id": getattr(self.distributed_context, "trace_id", None),
                "timeout_seconds": getattr(self.distributed_context, "timeout_seconds", None),
                "priority": getattr(self.distributed_context, "priority", None),
                "max_retries": getattr(self.distributed_context, "max_retries", None),
                "target_worker_id": getattr(self.distributed_context, "target_worker_id", None),
                "preferred_worker_ids": getattr(self.distributed_context, "preferred_worker_ids", []) or [],
                "worker_affinity": getattr(self.distributed_context, "worker_affinity", None),
                "avoid_worker_ids": getattr(self.distributed_context, "avoid_worker_ids", []) or [],
                "schedule_name": getattr(self.distributed_context, "schedule_name", None),
                "resumable": bool(getattr(self.distributed_context, "resumable", False)),
                "resume_epoch": int(getattr(self.distributed_context, "resume_epoch", 0) or 0),
                "continuation_parent_id": getattr(self.distributed_context, "continuation_parent_id", None),
                "created_at": getattr(self.distributed_context, "created_at", None),
                "status": self.status.value if hasattr(self.status, "value") else str(self.status),
            },
            "payload": self._get_command_specific_data() if hasattr(self, "data") and self.data is not None else {},
        }
        
        # Add distributed-specific fields
        base_dict.update({
            "distributed_context": {
                "timeout_seconds": self.distributed_context.timeout_seconds,
                "preferred_worker_ids": self.distributed_context.preferred_worker_ids,
                "priority": self.distributed_context.priority,
                "target_worker_id": self.distributed_context.target_worker_id,
                "max_retries": self.distributed_context.max_retries,
                "trace_id": self.distributed_context.trace_id,
                "tenant_isolation_required": self.distributed_context.tenant_isolation_required,
                "worker_security_level": self.distributed_context.worker_security_level,
            },
            "queue_time_ms": self.queue_time_ms,
            "execution_time_ms": self.execution_time_ms,
            "network_time_ms": self.network_time_ms,
        })
        
        return base_dict


    @classmethod
    def _retrieve_command_data_from_redis(
        cls, redis_key: str, *, tenant_id: Optional[str], project_id: Optional[str]
    ):
        """
        Retrieve command data from Redis using RedisCommandDataManager.
        
        Args:
            redis_key: Redis key where command data is stored
            tenant_id: The command's tenant from the transport envelope (bound into the AAD)
            project_id: The command's project from the transport envelope (bound into the AAD)
            
        Returns:
            (command data, user grant), or (None, None) when nothing is stored
            at the key. Data that is stored but does not open raises
            ``RecordUnreadable``; an outage raises as itself. With encryption
            on, an envelope without a tenant or project raises ``ValueError``.
        """
        from motet.core.distributed.redis_command_data_manager import (
            CommandDataMissing,
            get_redis_command_data_manager,
        )

        try:
            return get_redis_command_data_manager().retrieve_command_data_and_grant(
                redis_key, tenant_id=tenant_id, project_id=project_id
            )
        except CommandDataMissing:
            return None, None


    @classmethod
    def _deserialize_command_data(cls, data: Dict[str, Any]):
        """
        Generic deserialization for command data using Pydantic (ADR-0017 Phase 3).
        
        This method leverages the data class registry and Pydantic's model_validate()
        to automatically deserialize command-specific data without custom logic.
        
        Override _prepare_data_for_deserialization() for custom preprocessing needs.
        
        Args:
            data: Dictionary containing command data
            
        Returns:
            BaseCommandData: Deserialized command data instance
        """
        data_class = cls._get_data_class()
        prepared_data = cls._prepare_data_for_deserialization(data)

        # Warning-mode visibility for silently dropped payload keys: pydantic ignores
        # unknown fields, so a misnamed key (e.g. `message` instead of `messages`)
        # validates as an empty one and fails far from the source. Schedule creation
        # hard-rejects via validate_command_data(); every other entry point at least
        # logs here. Precursor to a strict extra="forbid" migration.
        from motet.core.commands.base_command_data import unknown_command_data_keys
        dropped_keys = unknown_command_data_keys(data_class, prepared_data)
        if dropped_keys:
            logger.warning(
                "command_data_unknown_fields_dropped",
                data_class=data_class.__name__,
                command_class=cls.__name__,
                dropped_keys=dropped_keys,
            )

        return data_class.model_validate(prepared_data)


    @classmethod
    def _prepare_data_for_deserialization(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Prepare data dict for Pydantic validation (ADR-0017 Phase 3).
        
        Override in subclasses for custom preprocessing.
        Default: pass through unchanged - Pydantic validators handle Message conversion.
        
        Args:
            data: Raw dictionary data
            
        Returns:
            Prepared dictionary ready for Pydantic validation
        """
        return data


    @classmethod
    def _extract_distributed_kwargs(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Extract common distributed command parameters from data dict (ADR-0017 Phase 3).
        
        This centralizes the extraction of standard distributed parameters,
        eliminating duplication across command implementations.
        
        Args:
            data: Dictionary containing serialized command data
            
        Returns:
            Dictionary of distributed kwargs for command constructor
        """
        # Under Option A transport, this method is passed the transport envelope dict.
        return {
            "conversation_id": data.get("conversation_id", "") or "",
            "tenant_id": data.get("tenant_id", "") or "",
            "principal_id": data.get("principal_id", "") or "",
            # ADR-0056/stream encryption requires a non-empty project_id; default to "default"
            "project_id": data.get("project_id", "default") or "default",
            "metadata": data.get("metadata", {}) or {},
            "trace_id": data.get("trace_id"),
            "parent_command_id": data.get("parent_command_id"),
            "parent_worker_id": data.get("parent_worker_id"),
            "cancel_scopes": data.get("cancel_scopes") or [],
            "own_cancel_scope": data.get("own_cancel_scope"),
            "timeout_seconds": data.get("timeout_seconds", 60),
            "priority": data.get("priority", 5),  # EventPriority.NORMAL
            "max_retries": data.get("max_retries", 3),
            "tenant_isolation_required": data.get("tenant_isolation_required", True),
            "worker_security_level": data.get("worker_security_level", "standard"),
            # Worker targeting fields (ADR-0025)
            "target_worker_id": data.get("target_worker_id"),
            "preferred_worker_ids": data.get("preferred_worker_ids", []) or [],
            "worker_affinity": data.get("worker_affinity"),
            "avoid_worker_ids": data.get("avoid_worker_ids", []) or [],
            "schedule_name": data.get("schedule_name"),
            "resumable": bool(data.get("resumable", False)),
            "resume_epoch": int(data.get("resume_epoch", 0) or 0),
            "continuation_parent_id": data.get("continuation_parent_id"),
        }


    @classmethod
    def _deserialize_from_data(cls, data: Dict[str, Any]) -> DistributedCommand:
        """
        Deserialize command from dictionary data (ADR-0017 Phase 3 - Simplified).
        
        Standard implementation that works for most commands. Commands only need
        to override this if they have truly unique deserialization needs.
        
        For most commands, simply implementing _get_data_class() is sufficient.
        
        Args:
            data: Dictionary containing command data
            
        Returns:
            DistributedCommand: Deserialized command instance
        """
        envelope = data.get("envelope")
        payload = data.get("payload")
        if not isinstance(envelope, dict):
            raise ValueError("Option A transport requires 'envelope' dict for deserialization")
        if payload is None:
            raise ValueError("Option A transport requires 'payload' for deserialization")
        if not isinstance(payload, dict):
            raise ValueError("Option A transport requires 'payload' to be a dict")

        # NOTE: No debug logging here; command deserialization is high-volume and noisy.

        # Deserialize command-specific payload using Pydantic (auto-handles Message conversion)
        command_data = cls._deserialize_command_data(payload)

        # Extract standard distributed kwargs from envelope
        distributed_kwargs = cls._extract_distributed_kwargs(envelope)

        # NOTE: No debug logging here.

        # Create command instance
        command = cls(
            task_id=envelope.get("task_id", ""),
            data=command_data,
            command_id=envelope.get("command_id"),
            **distributed_kwargs,
        )
        return cast("DistributedCommand", command)


    @classmethod
    def deserialize_from_transport(cls, transport_data: str) -> DistributedCommand:
        """
        Deserialize a command from transport JSON with Redis-based data retrieval.
        
        Args:
            transport_data: JSON string from transport layer
            
        Returns:
            Deserialized DistributedCommand instance
        """
        import json
        
        transport_obj = json.loads(transport_data)
        envelope = transport_obj.get("envelope")
        if not isinstance(envelope, dict):
            raise ValueError("Option A transport requires top-level 'envelope' dict")

        command_type = envelope.get("command_type")
        if not command_type:
            raise ValueError("Option A transport requires envelope.command_type")

        payload: Dict[str, Any]
        user_grant: Optional[str] = None
        redis_data_key = envelope.get("_redis_data_key")
        if redis_data_key:
            tenant_id = envelope.get("tenant_id")
            project_id = envelope.get("project_id")
            payload_data, user_grant = cls._retrieve_command_data_from_redis(redis_data_key, tenant_id=tenant_id, project_id=project_id)
            if not isinstance(payload_data, dict):
                logger.error(
                    "Failed to retrieve command payload from Redis (sync) - cannot proceed without command data",
                    redis_key=redis_data_key,
                    command_id=envelope.get("command_id"),
                    command_type=command_type,
                )
                raise ValueError(
                    f"Command payload not available for {command_type} command {envelope.get('command_id', 'unknown')}. "
                    f"Redis key: {redis_data_key}"
                )
            payload = payload_data
        else:
            payload_obj = transport_obj.get("payload")
            if not isinstance(payload_obj, dict):
                raise ValueError("Option A transport requires top-level 'payload' dict when no redis payload ref present")
            payload = payload_obj

        structured = {"envelope": envelope, "payload": payload}
        
        # Ensure all command types are registered
        cls._ensure_commands_registered()
        
        # Look up the command class in the new CommandTypeRegistry
        from motet.core.commands.command_type_registry import command_type_registry
        registration = command_type_registry.get(command_type)
        if not registration:
            from motet.core.bundles.bundle_reload import load_failure_error

            # A bundle this worker failed to load: the caller gets the load's reason.
            failed = load_failure_error(command_type)
            if failed is not None:
                logger.error("command_bundle_load_failed", command_type=command_type, bundle_id=failed.bundle_id,
                             bundle_version=failed.bundle_version, worker_id=failed.worker_id, reason=failed.reason)
                raise failed
            raise _unknown_command_type(command_type)
        
        # Get the command class from the registration and use its deserialization method
        # This works for both class-based and decorator-based commands since DecoratedCommand
        # inherits from DistributedCommand and has the same deserialization interface
        impl: Any = registration.implementation
        command: DistributedCommand = impl._deserialize_from_data(structured)
        if user_grant:
            from motet.core.security.record_errors import unreadable_record
            from motet.core.security.user_grant_token import UserGrantError, UserGrantToken

            try:
                command.distributed_context.user_grant = UserGrantToken(user_grant)
            except UserGrantError as exc:
                # The sealed payload opened but its grant is malformed: the
                # command must not run as if no user had been named.
                raise unreadable_record(
                    "command_data", str(redis_data_key), envelope.get("tenant_id"), exc,
                ) from exc
        return command
