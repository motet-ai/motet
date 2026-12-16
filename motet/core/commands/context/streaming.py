"""
Motet - MotetContext Streaming Mixin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-12

Description:
        Token buffer, Redis stream emit, and command-specific stream
    lifecycle methods mixed into MotetContext.

Dependencies:
    - Portal-aware redis on MotetContext for XADD, with its EXPIRE in the
      same pipeline when the stream's TTL is due
    - encode_encrypted_message_data: command-stream encryption
    - WorkerLock: pool-agnostic token-buffer lock

Usage:
    from motet.core.commands.context import MotetContext, get_motet_context
    from motet.core.commands.decorator import MotetContext, get_motet_context

Notes:
    - Must not import decorator at module level (avoids circular imports).
    - Builtin command imports stay lazy inside Motet*Helper methods.
    - No event leaves a stream without a TTL. A context's first event on
      a stream, and one more than ``_ttl_refresh_seconds`` after it last
      set that stream's TTL, is an XADD with an EXPIRE in the same round
      trip: the TTL ``ensure_stream`` recorded for that key, else
      ``TASK_RESPONSE_STREAM_TTL_SECONDS``. Events in between are one
      ``XADD NOMKSTREAM``, which never creates a stream; when it finds the
      stream gone (expired or deleted) the event is written again with its
      EXPIRE. A stream expires its TTL after its last event, less at most
      the refresh interval (a minute for the default hour).
    - A stream named by the caller is put under the command's tenant
      (``_stream_key_for``), so a seat's write passes the Valkey gateway.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

from motet_sdk.streams import TOOL_OUTPUT_STREAMS, ToolOutputBudget

import structlog

from motet.core.commands.utils import require_context_field
from motet.core.distributed.tenant_keys import TASK_RESPONSE_STREAM_TTL_SECONDS
from motet.core.security.encrypted_stream_codec import encode_encrypted_message_data
from motet.core.security.encryption_contexts import EncryptionContext
from motet.core.utils.env import env_float, env_int
from motet.log_safety import content_shape

if TYPE_CHECKING:
    from motet.core.commands.decorator import MotetContext

logger = structlog.get_logger(__name__)

# The longest a context's events go without refreshing their stream's TTL.
TTL_REFRESH_MAX_SECONDS = 60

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
    """Immediate parent agent_id for nested loops, when metadata carries one.

    A spawned sub-agent's ``parent_agent_id`` comes first; otherwise the agent
    whose command started this turn (``calling_agent_id``, set by a nested
    ``agent_turn``).
    """
    from motet.core.agents import resolve_agent_id

    meta = motet.metadata if hasattr(motet, "metadata") else {}
    if not isinstance(meta, dict):
        return None
    raw = meta.get("parent_agent_id") or meta.get("calling_agent_id")
    if not raw or not str(raw).strip():
        return None
    parent = str(raw).strip()
    try:
        return resolve_agent_id(parent)
    except Exception:
        return parent


def _ttl_refresh_seconds(ttl_seconds: int) -> int:
    """How long after a context set a stream's TTL its events go without an EXPIRE: a quarter of the TTL, a minute at most."""
    return min(TTL_REFRESH_MAX_SECONDS, int(ttl_seconds) // 4)


class MotetStreamingMixin:
    """Redis stream emit, token buffer, and command-specific stream lifecycle."""

    _tool_output_budget: ToolOutputBudget  # set by MotetContext.__init__: motet.tool_output's caps for this command
    _stream_ttls: Dict[str, int]  # set by MotetContext.__init__: TTLs ensure_stream chose, by stream key
    _stream_ttl_set: Dict[str, Tuple[float, int]]  # set by MotetContext.__init__: when this context last set each TTL

    def _stream_key_for(self, stream_key: Optional[str]) -> str:
        """The stream a write goes to: the command's own (``motet.stream_key``), or a named one under the tenant.

        A seat writes only its tenant's keys through the Valkey gateway, so a
        caller's key (a bundle's per-event ``stream_key`` included) is put
        under the tenant (``task_stream_key``; one already under it is kept).
        """
        if stream_key is None:
            return self.stream_key
        from motet.core.distributed.tenant_keys import task_stream_key

        return task_stream_key(self.tenant_id, stream_key)

    def _redis_expire(self, stream_key: str, ttl_seconds: int) -> Any:
        """EXPIRE stream key; ``self.redis`` is portal-aware."""
        return self.redis.expire(stream_key, ttl_seconds)

    def _redis_xadd(
        self, stream_key: str, fields: Dict[str, Any], *, maxlen: int = 10000
    ) -> Any:
        """XADD a stream event; the stream always has a TTL afterwards.

        An EXPIRE alone misses a key that does not exist yet, and an XADD
        creates a key with no TTL, so a write that may create the stream, or
        whose TTL is due for a refresh, carries both in one round trip.
        Between refreshes the event is one ``XADD NOMKSTREAM``: it adds to a
        stream that exists (which has a TTL, since nothing creates one
        without) and returns nothing when the stream is gone, in which case
        the event is written again with its EXPIRE.
        ``self.redis`` is portal-aware; its pipeline is one round trip.
        """
        ttl_seconds = self._stream_ttls.get(stream_key, TASK_RESPONSE_STREAM_TTL_SECONDS)
        last_set = self._stream_ttl_set.get(stream_key)
        if last_set is not None and last_set[1] == ttl_seconds:
            age = time.time() - last_set[0]
            if 0 <= age < _ttl_refresh_seconds(ttl_seconds):
                entry_id = self.redis.xadd(stream_key, fields, maxlen=maxlen, nomkstream=True)
                if entry_id is not None:
                    return entry_id
        pipe = self.redis.pipeline()
        pipe.xadd(stream_key, fields, maxlen=maxlen)
        pipe.expire(stream_key, ttl_seconds)
        entry_id = pipe.execute()[0]
        self._stream_ttl_set[stream_key] = (time.time(), ttl_seconds)
        return entry_id

    def ensure_stream(
        self, ttl_seconds: int = TASK_RESPONSE_STREAM_TTL_SECONDS, stream_key: Optional[str] = None
    ) -> None:
        """
        Set the stream's TTL (uses motet.stream_key by default).
        
        Records ``ttl_seconds`` for the key, so every later event XADD from
        this context sets that TTL, and sets it now on the stream if it
        exists. Events set the default TTL without this call; call it to
        choose another TTL. Safe to call multiple times.
        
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
        stream_key = self._stream_key_for(stream_key)
        self._stream_ttls[stream_key] = int(ttl_seconds)
        
        try:
            # Set TTL without deleting (stream may already exist with events)
            if self._redis_expire(stream_key, ttl_seconds):
                self._stream_ttl_set[stream_key] = (time.time(), int(ttl_seconds))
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
        max_chars = env_int("MOTET_STREAM_TOKEN_MAX_CHARS", 1024)
        flush_ms = env_float("MOTET_STREAM_TOKEN_FLUSH_MS", 50.0)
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
        stream_key = self._stream_key_for(stream_key)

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


        stream_key = self._stream_key_for(stream_key)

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
            project_id = require_context_field(
                self,
                field_name="project_id",
                operation="command stream encryption",
                error_template="{field} is required for {operation}",
            )
        except ValueError:
            logger.error(
                "stream_event_missing_project_id",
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
            # Include tenant_id and project_id in plaintext for AAD reconstruction during decryption
            "tenant_id": tenant_id,
            "project_id": project_id,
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
            project_id=project_id,
        )

        try:
            encrypted_fields = encode_encrypted_message_data(
                message_data=payload,
                tenant_id=tenant_id,
                project_id=project_id,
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
        stream_key = self._stream_key_for(stream_key)
        
        # Route token events through the buffering path even if called via stream_event().
        if event_type == "token":
            token = fields.get("data")
            if token is not None:
                self.stream_token(str(token), stream_key=stream_key)
                return

        # Preserve ordering: flush any buffered tokens before emitting non-token events.
        self.flush_token_buffer(stream_key=stream_key)

        self._stream_event_raw(event_type, stream_key=stream_key, **fields)
    
    def tool_output(self, text: str, stream: str = "stdout") -> None:
        """A running tool's live output on its call's card (``tool_output`` frames); nowhere outside a tool call."""
        from motet.core.tools.tool_output import send_live_output

        if stream not in TOOL_OUTPUT_STREAMS:
            raise ValueError(f"stream must be one of {', '.join(TOOL_OUTPUT_STREAMS)}, not {stream!r}")
        send_live_output(self._tool_output_budget, stream, str(text))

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
        stream_key = self._stream_key_for(stream_key)

        if not token:
            return


        max_chars, flush_interval_s = self._token_buffer_config()
        now = time.monotonic()

        # Warn if a single token is huge (potential full-text emission bug)
        if len(token) > 1000:
            logger.warning(
                "large_token_emitted",
                length=len(token),
                token=content_shape(token),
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
