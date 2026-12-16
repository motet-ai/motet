"""
Motet - DistributedCommandStreamingMixin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Task/command stream helper mixin for DistributedCommand (issue #158).
    ``_apply_stream_config`` is the one rule for the stream a command
    declared ``streaming_enabled`` writes to: the runtime decorator's
    commands and a bundle command's stand-ins (``hosted_proxies``) both
    apply it. A stream it names that is not a task response stream is
    ``{tenant}:stream:…`` (``tenant_keys.task_stream_key``).

Usage:
    Mixed into DistributedCommand; not used standalone.

"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import structlog

from motet.core.commands.distributed_types import DistributedCommandContext

logger = structlog.get_logger(__name__)


class DistributedCommandStreamingMixin:
    """Mixin extracted from DistributedCommand (issue #158)."""

    # Host state initialized by DistributedCommand.__init__ / Command (for type checkers)
    command_id: str
    distributed_context: DistributedCommandContext
    stream_key: Optional[str]
    _stream_enabled: bool
    _stream_event_counter: int
    _stream_ttl: int

    if TYPE_CHECKING:
        def get_command_type(self) -> str: ...

    def _get_stream_key(self) -> str:
        """
        Get the Redis stream key for this command.
        
        Commands can override this to customize the stream key pattern.
        Default pattern: {tenant}:stream:{command_type}_stream:{task_id}:events
        
        Returns:
            str: Redis stream key
        """
        if self.stream_key:
            return self.stream_key

        from motet.core.distributed.tenant_keys import task_stream_key

        command_type = self.get_command_type()
        return task_stream_key(self.distributed_context.tenant_id,
                               f"{command_type}_stream:{self.distributed_context.task_id}:events")


    def _apply_stream_config(self, *, streaming_enabled: bool, stream_key: Optional[str]) -> None:
        """Turn on streaming for a command declared ``streaming_enabled``, on the stream it names.

        In priority order: ``data.stream_key``, then the declared
        ``stream_key`` (``"auto"`` is the command's own stream; a
        ``{task_id}`` placeholder is filled in), then the task's unified
        stream. Every one is under the command's tenant, a named one under
        ``{tenant}:stream:`` (``task_stream_key``). A command not declared streaming is left as
        it is.
        """
        if not streaming_enabled:
            return
        from motet.core.distributed.tenant_keys import task_stream_key

        tenant_id = self.distributed_context.tenant_id
        data = getattr(self, "data", None)
        from_data = data.get("stream_key") if isinstance(data, dict) else getattr(data, "stream_key", None)
        if from_data:
            self._enable_streaming(stream_key=task_stream_key(tenant_id, from_data))
        elif stream_key == "auto":
            self._enable_streaming()  # {tenant}:stream:{command_type}_stream:{task_id}:events
        elif stream_key:
            task_id = self.distributed_context.task_id
            declared = stream_key.replace("{task_id}", task_id) if task_id else stream_key
            self._enable_streaming(stream_key=task_stream_key(tenant_id, declared))
        else:
            from motet.core.distributed.tenant_keys import task_response_stream

            self._enable_streaming(stream_key=task_response_stream(self.distributed_context.tenant_id,
                                                                   self.distributed_context.task_id))

    def _enable_streaming(self, stream_key: Optional[str] = None, ttl_seconds: int = 3600):
        """
        Enable streaming for this command.
        
        Args:
            stream_key: Optional custom stream key (uses default pattern if not provided)
            ttl_seconds: Time-to-live for stream in seconds (default: 1 hour) (ADR-0029)
        """
        self._stream_enabled = True
        self._stream_ttl = ttl_seconds  # Store for metadata (ADR-0029)
        if stream_key:
            self.stream_key = stream_key
        else:
            self.stream_key = self._get_stream_key()
        
        logger.debug(
            "command_streaming_enabled",
            command_id=self.command_id,
            command_type=self.get_command_type(),
            stream_key=self.stream_key,
        )


    def _get_stream_event_count(self) -> int:
        """
        Get the number of events written to the stream.
        
        Returns:
            int: Number of events written during command execution
        """
        return self._stream_event_counter


