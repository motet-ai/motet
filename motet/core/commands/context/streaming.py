"""
Motet - MotetContext Streaming Mixin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-04

Description:
        Token buffer, Redis stream emit, and command-specific stream
    lifecycle methods mixed into MotetContext.

Dependencies:
    - Portal-aware redis on MotetContext for XADD / EXPIRE
    - encode_encrypted_message_data: command-stream encryption
    - WorkerLock: pool-agnostic token-buffer lock

Usage:
    from motet.core.commands.motet_context import MotetContext, get_motet_context
    from motet.core.commands.decorator import MotetContext, get_motet_context

Notes:
    - Must not import decorator at module level (avoids circular imports).
    - Builtin command imports stay lazy inside Motet*Helper methods.
    - Package split of the former single-file MotetContext runtime.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import structlog

from motet.core.commands.utils import require_context_field
from motet.core.security.encrypted_stream_codec import encode_encrypted_message_data
from motet.core.security.encryption_contexts import EncryptionContext

logger = structlog.get_logger(__name__)

def _resolve_stream_agent_id_plaintext(motet: "MotetContext") -> Optional[str]:
    """
    Qualified agent_id for task stream plaintext (ADR-0083); matches memory scope resolution.
    """
    from motet.core.agents import resolve_agent_id

    raw: Optional[str] = None
    for attr in ("agent_id", "configured_agent_id"):
        v = getattr(motet, attr, None)
        if v and str(v).strip():
            raw = str(v).strip()
            break
    if not raw:
        meta = motet.metadata if hasattr(motet, "metadata") else {}
        if isinstance(meta, dict):
            for key in ("agent_id", "configured_agent_id", "configured_agent_qualified_id"):
                v = meta.get(key)
                if v and str(v).strip():
                    raw = str(v).strip()
                    break
    if not raw:
        return None
    try:
        return resolve_agent_id(raw)
    except Exception:
        return raw


def _resolve_stream_parent_agent_id_plaintext(motet: "MotetContext") -> Optional[str]:
    """Immediate parent agent_id for nested loops, when metadata carries one."""
    from motet.core.agents import resolve_agent_id

    meta = motet.metadata if hasattr(motet, "metadata") else {}
    if not isinstance(meta, dict):
        return None
    raw = meta.get("parent_agent_id")
    if not raw or not str(raw).strip():
        return None
    parent = str(raw).strip()
    try:
        return resolve_agent_id(parent)
    except Exception:
        return parent


class MotetStreamingMixin:
    """Redis stream emit, token buffer, and command-specific stream lifecycle."""

    def _redis_expire(self, stream_key: str, ttl_seconds: int) -> Any:
        """EXPIRE stream key; ``self.redis`` is portal-aware."""
        return self.redis.expire(stream_key, ttl_seconds)

    def _redis_xadd(
        self, stream_key: str, fields: Dict[str, Any], *, maxlen: int = 10000
    ) -> Any:
        """XADD stream event; ``self.redis`` is portal-aware."""
        return self.redis.xadd(stream_key, fields, maxlen=maxlen)

    def ensure_stream(self, ttl_seconds: int = 3600, stream_key: Optional[str] = None) -> None:
        """
        Ensure stream exists with proper TTL (uses motet.stream_key by default).
        
        Sets TTL on the stream without deleting it. Safe to call multiple times.
        This is different from reset_stream() which deletes command-specific streams.
        
        Args:
            ttl_seconds: Time-to-live for stream in seconds (default: 1 hour)
            stream_key: Optional stream key. If None, uses motet.stream_key (single source of truth).
            
        Example:
            # At start of task execution (uses motet.stream_key)
            motet.ensure_stream(ttl_seconds=3600)
            
            # Custom stream (overrides motet.stream_key)
            motet.ensure_stream(ttl_seconds=3600, stream_key="custom:stream:key")
            
            # Stream events
            motet.stream_event("start", command_type="agent_turn")
        """
        if not self.redis:
            return
        
        # Use motet.stream_key as single source of truth if not explicitly provided
        if stream_key is None:
            stream_key = self.stream_key
        
        try:
            # Set TTL without deleting (stream may already exist with events)
            self._redis_expire(stream_key, ttl_seconds)
        except Exception as e:
            logger.warning("stream_ttl_failed",
                          stream_key=stream_key,
                          error=str(e))
    
    # === Token streaming buffer (perf) ===
    #
    # Problem: model_stream currently emits one Redis XADD (plus encryption) per token.
    # That becomes the bottleneck before the model in high-throughput scenarios.
    #
    # Approach: buffer token payloads and flush as chunked "token" events, either when:
    # - the buffer reaches a max size, or
    # - enough time has elapsed since the last flush (default ~50ms)
    #
    # Notes:
    # - This is intentionally "best-effort realtime": we flush opportunistically when tokens arrive,
    #   and always flush before emitting non-token events (e.g. end/stream_complete/error).
    # - Uses WorkerLock to remain pool-agnostic (ADR-0033).

    def _token_buffer_config(self) -> tuple[int, float]:
        """Return (max_chars, flush_interval_seconds)."""
        import os

        max_chars = int(os.getenv("MOTET_STREAM_TOKEN_MAX_CHARS", "1024") or "1024")
        flush_ms = float(os.getenv("MOTET_STREAM_TOKEN_FLUSH_MS", "50") or "50")
        flush_interval_s = max(0.0, flush_ms / 1000.0)
        # Safety caps (allow small values for testing/tuning; defaults are sane for prod)
        if max_chars < 1:
            max_chars = 1
        if max_chars > 32_768:
            max_chars = 32_768
        if flush_interval_s < 0.0:
            flush_interval_s = 0.0
        return max_chars, flush_interval_s

    def flush_token_buffer(self, stream_key: Optional[str] = None) -> None:
        """Force-flush any buffered tokens as a single `token` stream event."""
        if not self.redis:
            return
        if stream_key is None:
            stream_key = self.stream_key

        with self._token_buffer_lock:
            if not self._token_buffer_parts:
                return
            chunk = "".join(self._token_buffer_parts)
            self._token_buffer_parts = []
            self._token_buffer_chars = 0
            self._token_last_flush_s = 0.0

        # Use raw event emission to avoid recursively re-buffering.
        self._stream_event_raw("token", stream_key=stream_key, data=chunk)

    def _stream_event_raw(self, event_type: str, stream_key: Optional[str] = None, **fields) -> None:
        """
        Low-level stream event emission (no token buffering).

        This contains the original `stream_event` implementation body.
        """
        if not self.redis:
            return

        import time

        if stream_key is None:
            stream_key = self.stream_key

        # ADR-0056: Do not store sensitive stream bodies (tokens/content) in plaintext.
        # Keep minimal routing/ops metadata plaintext; encrypt event-specific fields into `_envelope`.
        try:
            tenant_id = require_context_field(
                self,
                field_name="tenant_id",
                operation="command stream encryption",
                error_template="{field} is required for {operation}",
            )
        except ValueError:
            logger.error(
                "stream_event_missing_tenant_id",
                task_id=self.task_id,
                command_id=self.command_id,
                event_type=event_type,
            )
            raise
        try:
            motet_id = require_context_field(
                self,
                field_name="motet_id",
                operation="command stream encryption",
                error_template="{field} is required for {operation}",
            )
        except ValueError:
            logger.error(
                "stream_event_missing_motet_id",
                task_id=self.task_id,
                command_id=self.command_id,
                event_type=event_type,
            )
            raise

        plaintext_fields: Dict[str, Any] = {
            "event": event_type,
            "timestamp": time.time(),
            "command_id": self.command_id,
            "task_id": self.task_id,
            # Include tenant_id and motet_id in plaintext for AAD reconstruction during decryption
            "tenant_id": tenant_id,
            "motet_id": motet_id,
        }
        stream_agent_id = _resolve_stream_agent_id_plaintext(self)
        if stream_agent_id:
            plaintext_fields["agent_id"] = stream_agent_id
        stream_parent_id = _resolve_stream_parent_agent_id_plaintext(self)
        if stream_parent_id:
            plaintext_fields["parent_agent_id"] = stream_parent_id
        payload: Dict[str, Any] = {k: v for k, v in fields.items() if v is not None}

        # AAD binding (ADR-0056 Phase 6): bind ciphertext to stream + ids to prevent cut-and-paste.
        from motet.core.security.aad_helpers import compute_command_stream_aad

        aad = compute_command_stream_aad(
            stream_key=stream_key,
            event=event_type,
            task_id=self.task_id,
            command_id=self.command_id,
            tenant_id=tenant_id,
            motet_id=motet_id,
        )

        try:
            encrypted_fields = encode_encrypted_message_data(
                message_data=payload,
                tenant_id=tenant_id,
                motet_id=motet_id,
                context=EncryptionContext.COMMAND_STREAM.value,
                include_plaintext=plaintext_fields,
                aad=aad,
            )
            self._redis_xadd(stream_key, encrypted_fields, maxlen=10000)
        except Exception as e:
            logger.warning(
                "stream_event_failed",
                task_id=self.task_id,
                event_type=event_type,
                stream_key=stream_key,
                error=str(e),
            )
    
    def stream_event(self, event_type: str, stream_key: Optional[str] = None, **fields) -> None:
        """
        Stream an event to Redis stream (uses motet.stream_key by default).
        
        Stream key resolution (when stream_key=None):
        - Uses motet.stream_key (single source of truth)
        - motet.stream_key is set during command initialization with priority:
          1. data.stream_key (runtime, highest priority)
          2. @motet.command(stream_key=...) (decorator config)
          3. Unified task stream (default: {tenant}:task:{task_id}:response)
        
        Args:
            event_type: Event type (e.g., "token", "reasoning_step", "turn")
            stream_key: Optional custom stream key. If None, uses motet.stream_key.
            **fields: Event-specific fields (e.g., data="...", state="PREPARING")
            
        Example:
            # Use motet.stream_key (default - respects data or decorator config)
            motet.stream_event("start", command_type="agent_turn")
            motet.stream_event("turn", state="PREPARING")
            
            # Override with explicit stream key
            motet.stream_event("debug", stream_key="debug:stream:key", info="...")
        """
        if not self.redis:
            return
        # Journal replay: this glue segment ran in an earlier slice and already
        # emitted this event — skip instead of duplicating (ADR-0150).
        if getattr(self, "replaying", False):
            return
        
        # Use motet.stream_key as single source of truth if not explicitly provided
        if stream_key is None:
            stream_key = self.stream_key
        
        # Route token events through the buffering path even if called via stream_event().
        if event_type == "token":
            token = fields.get("data")
            if token is not None:
                self.stream_token(str(token), stream_key=stream_key)
                return

        # Preserve ordering: flush any buffered tokens before emitting non-token events.
        self.flush_token_buffer(stream_key=stream_key)

        self._stream_event_raw(event_type, stream_key=stream_key, **fields)
    
    def stream_token(self, token: str, stream_key: Optional[str] = None) -> None:
        """
        Stream a token (convenience for LLM responses).
        
        Args:
            token: Token/text to stream
            
        Example:
            for token in llm_response:
                motet.stream_token(token)
        """
        if not self.redis:
            return
        # Journal replay: tokens for this segment streamed in an earlier slice.
        if getattr(self, "replaying", False):
            return
        if stream_key is None:
            stream_key = self.stream_key

        if not token:
            return

        import time

        max_chars, flush_interval_s = self._token_buffer_config()
        now = time.monotonic()

        # Warn if a single token is huge (potential full-text emission bug)
        if len(token) > 1000:
            logger.warning(
                "large_token_emitted",
                length=len(token),
                preview=token[:100],
                stream_key=stream_key
            )

        with self._token_buffer_lock:
            # self._token_buffer_parts is initialized in __init__
            self._token_buffer_parts.append(token)
            self._token_buffer_chars += len(token)

            should_flush = False
            if self._token_buffer_chars >= max_chars:
                should_flush = True
            elif flush_interval_s > 0.0 and (now - (self._token_last_flush_s or now)) >= flush_interval_s:
                should_flush = True

            if not should_flush:
                return

            chunk = "".join(self._token_buffer_parts)
            self._token_buffer_parts = []
            self._token_buffer_chars = 0
            self._token_last_flush_s = now
        
        # Emit outside the lock.
        self._stream_event_raw("token", stream_key=stream_key, data=chunk)
    
    def reset_stream(self) -> None:
        """
        Reset (delete) the Redis stream for this command (only if streaming enabled).
        
        WARNING: This deletes the stream and all existing events. Only use for
        command-specific streams, not unified task streams.
        
        Raises:
            ValueError: If called on a command configured with unified task stream.
        
        Call this at the start of streaming commands to clear any existing data.
        
        Example:
            motet.reset_stream()  # Deletes command-specific stream
        """
        if self._command and hasattr(self._command, '_stream_enabled') and self._command._stream_enabled:
            # Safety check: prevent deletion of unified task streams
            stream_key = self.stream_key
            from motet.core.distributed.tenant_keys import is_unified_task_response_stream

            if is_unified_task_response_stream(stream_key):
                raise ValueError(
                    f"Cannot reset unified task stream '{stream_key}'. "
                    f"This would delete events from other commands. "
                    f"Use ensure_stream() for TTL management instead."
                )
            
            if hasattr(self._command, '_reset_stream'):
                self._command._reset_stream(self.redis)
    
    def finalize_stream(self, ttl_seconds: int = 3600) -> None:
        """
        Finalize the Redis stream for this command (only if streaming enabled).
        
        NOTE: For unified task streams, use ensure_stream() instead, which is
        safe to call multiple times and doesn't interfere with other commands.
        
        Raises:
            ValueError: If called on a command configured with unified task stream.
        
        Args:
            ttl_seconds: Time-to-live for stream in seconds (default: 1 hour)
            
        Example:
            motet.finalize_stream(ttl_seconds=3600)  # 1 hour TTL (command-specific only)
        """
        if self._command and hasattr(self._command, '_stream_enabled') and self._command._stream_enabled:
            # Safety check: prevent finalization of unified task streams
            stream_key = self.stream_key
            from motet.core.distributed.tenant_keys import is_unified_task_response_stream

            if is_unified_task_response_stream(stream_key):
                raise ValueError(
                    f"Cannot finalize unified task stream '{stream_key}'. "
                    f"Use ensure_stream(ttl_seconds={ttl_seconds}) instead, "
                    f"which is safe for unified task streams."
                )
            
            if hasattr(self._command, '_finalize_stream'):
                self._command._finalize_stream(self.redis, ttl_seconds)
    
    def forward_stream_events(
        self, 
        source_stream_key: str, 
        event_mapping: Optional[Dict[str, str]] = None
    ) -> None:
        """
        Forward events from another stream to this command's stream (only if streaming enabled).
        
        Useful for composing commands that delegate to other streaming commands.
        This is a blocking operation that reads until the source stream ends.
        
        Args:
            source_stream_key: The stream key to read events from
            event_mapping: Optional mapping of source event types to target event types
                         Example: {"token": "sub_token", "end": None} (None = don't forward)
            
        Example:
            # Forward model stream events to turn stream
            model_stream_key = f"model_stream:{motet.task_id}:response"
            motet.forward_stream_events(model_stream_key, event_mapping={"end": None})
        """
        if self._command and hasattr(self._command, '_stream_enabled') and self._command._stream_enabled:
            if hasattr(self._command, '_forward_stream_events'):
                self._command._forward_stream_events(self.redis, source_stream_key, event_mapping)
