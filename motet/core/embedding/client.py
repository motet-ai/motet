"""
Motet - Embedding HTTP Client

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-22

Description:
    HTTP client backend for the sibling embedding server. It preserves
    the same synchronous text embedding API as the in-process backend while
    sending requests to the server-local FastAPI process. Production requests
    use portal_request so a command portal awaits httpx.AsyncClient instead
    of blocking the Taskiq loop.

Dependencies:
    - motet.core.tools.portal_http: portal_request (httpx.AsyncClient on a portal)
    - httpx for the timeout exception a batch request raises
    - motet.core.resilience.retry for exponential retry backoff
    - time for fallback retry sleeps outside worker images
    - structlog for request failure logging
    - typing for API annotations

Usage:
    from motet.core.embedding.client import HttpEmbeddingServiceClient

    client = HttpEmbeddingServiceClient(endpoint="http://127.0.0.1:8091")
    vector = client.embed("hello")

Notes:
    - The client fails loudly on transport and server errors. Callers that need
      degraded retrieval behavior should catch errors at the command/service
      boundary where fallback semantics are explicit.
    - ``_client`` is a test injection. Production uses portal_request.
    - A batch request has its own, longer timeout (``batch_timeout_seconds``):
      the server encodes one batch at a time, so a batch can wait behind
      others. A batch timeout raises ``EmbeddingServerBusyError`` without a
      resend and without opening the circuit; single-text requests keep the
      short timeout, retries and circuit breaker.
    - ``get_embedding_dimension`` answers from ``KNOWN_MODEL_DIMENSIONS`` or a
      per-client cache; only unknown models hit ``/model_info``.
"""

from __future__ import annotations

from time import monotonic, sleep
from typing import Any, List, Optional

import httpx
import structlog

from motet.core.resilience.retry import exponential_backoff

from .backends import DEFAULT_EMBEDDING_MODEL, KNOWN_MODEL_DIMENSIONS, EmbedKind

logger = structlog.get_logger(__name__)

DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 0.25
DEFAULT_CIRCUIT_BREAKER_FAILURE_THRESHOLD = 3
DEFAULT_CIRCUIT_BREAKER_RECOVERY_TIMEOUT_SECONDS = 30.0
# Texts per /embed/text/batch request. Eight 2,000-character chunks take about 1.5 s on an x86 seat host and about
# 6 s on Docker Desktop on Apple silicon (the int8 engine there is slower), inside the request timeout everywhere;
# a whole document in one request outlived the timeout, was retried while the server still worked on it, and the
# stacked requests took the server down.
DEFAULT_MAX_BATCH_SIZE = 8
# Timeout for one /embed/text/batch request. A batch waits behind the server's other batches (it encodes one at a
# time), so on a busy host it outlives the single-text timeout while the server is working, not failing.
DEFAULT_BATCH_TIMEOUT_SECONDS = 60.0


def _embedding_client_sleep(seconds: float) -> None:
    """Sleep between retries without importing worker-only dependencies eagerly."""

    try:
        from motet.core.workers.concurrency_primitives import worker_sleep

        worker_sleep(seconds)
    except ImportError:
        sleep(seconds)


class EmbeddingServerCircuitOpenError(RuntimeError):
    """Raised when the embedding server circuit breaker is open."""


class EmbeddingServerBusyError(RuntimeError):
    """Raised when a batch request times out while the server works through other requests."""


class HttpEmbeddingServiceClient:
    """HTTP client for the ADR-0107 sibling embedding server."""

    def __init__(
        self,
        *,
        endpoint: str,
        default_model: str = DEFAULT_EMBEDDING_MODEL,
        timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
        circuit_breaker_failure_threshold: int = DEFAULT_CIRCUIT_BREAKER_FAILURE_THRESHOLD,
        circuit_breaker_recovery_timeout_seconds: float = DEFAULT_CIRCUIT_BREAKER_RECOVERY_TIMEOUT_SECONDS,
        max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
        batch_timeout_seconds: float = DEFAULT_BATCH_TIMEOUT_SECONDS,
    ) -> None:
        """
        Initialize the HTTP embedding client.

        Args:
            endpoint: Base URL for the embedding server.
            default_model: Default embedding model to request.
            timeout_seconds: Timeout for a single-text request (a question being embedded).
            max_attempts: Maximum attempts for retryable request failures.
            retry_backoff_seconds: Base retry backoff in seconds.
            circuit_breaker_failure_threshold: Consecutive failed operations before opening the circuit.
            circuit_breaker_recovery_timeout_seconds: Seconds before an open circuit allows one probe request.
            max_batch_size: Texts per batch request; larger batches go as several requests.
            batch_timeout_seconds: Timeout for one batch request, which may wait behind other batches.
        """
        if not endpoint or not endpoint.strip():
            raise ValueError("Embedding endpoint is required for sibling topology")
        self.endpoint = endpoint.rstrip("/")
        self.default_model = default_model
        self.timeout_seconds = float(timeout_seconds)
        self.max_attempts = max(1, int(max_attempts))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self.circuit_breaker_failure_threshold = max(1, int(circuit_breaker_failure_threshold))
        self.circuit_breaker_recovery_timeout_seconds = max(0.0, float(circuit_breaker_recovery_timeout_seconds))
        self.max_batch_size = max(1, int(max_batch_size))
        self.batch_timeout_seconds = float(batch_timeout_seconds)
        self._circuit_state = "closed"
        self._failure_count = 0
        self._opened_at: Optional[float] = None
        self._client = None
        self._dimension_cache: dict[str, int] = {}
        logger.info(
            "HttpEmbeddingServiceClient initialized",
            endpoint=self.endpoint,
            default_model=default_model,
            timeout_seconds=self.timeout_seconds,
            max_attempts=self.max_attempts,
            retry_backoff_seconds=self.retry_backoff_seconds,
            circuit_breaker_failure_threshold=self.circuit_breaker_failure_threshold,
            circuit_breaker_recovery_timeout_seconds=self.circuit_breaker_recovery_timeout_seconds,
            max_batch_size=self.max_batch_size,
            batch_timeout_seconds=self.batch_timeout_seconds,
        )

    def _http_json(
        self,
        method: str,
        path: str,
        *,
        json: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        timeout_seconds: Optional[float] = None,
    ) -> dict[str, Any]:
        """GET/POST JSON. Injected ``_client`` is for tests; else portal_request."""

        if self._client is not None:
            request_kwargs: dict[str, Any] = {"params": params}
            if json is not None:
                request_kwargs["json"] = json
            response = getattr(self._client, method)(path, **request_kwargs)
            response.raise_for_status()
            return response.json()

        from motet.core.tools.portal_http import portal_request

        http_kwargs: dict[str, Any] = {}
        if json is not None:
            http_kwargs["json"] = json
        if params is not None:
            http_kwargs["params"] = params
        response = portal_request(
            method.upper(),
            f"{self.endpoint}{path}",
            timeout=timeout_seconds if timeout_seconds is not None else self.timeout_seconds,
            **http_kwargs,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError(f"Embedding server {path} returned non-object JSON")
        return data

    def embed(self, text: str, model: Optional[str] = None, kind: EmbedKind = "document") -> List[float]:
        """Generate embedding for one text through the sibling server, as a query or a document."""

        payload = {"text": text, "model": model or self.default_model, "kind": kind}
        data = self._request_json(
            "post",
            "/embed/text",
            operation="embed_text",
            json=payload,
            log_context={"model": payload["model"], "text_length": len(text)},
        )
        return [float(value) for value in data["embedding"]]

    def embed_batch(self, texts: List[str], model: Optional[str] = None,
                    kind: EmbedKind = "document") -> List[List[float]]:
        """Generate embeddings for multiple texts through the sibling server, all as queries or all as documents.

        The texts go in requests of at most ``max_batch_size``, one after another, so a large document never
        lands on the server as one request. Each request has ``batch_timeout_seconds``. A batch that times out
        is not retried here (the server is still encoding it, and a resend would queue the same work twice)
        and does not count toward the circuit breaker (a busy server is not a failed one); the caller decides
        when to try again.
        """

        if not texts:
            return []
        resolved_model = model or self.default_model
        embeddings: List[List[float]] = []
        for start in range(0, len(texts), self.max_batch_size):
            batch = texts[start:start + self.max_batch_size]
            data = self._request_json(
                "post",
                "/embed/text/batch",
                operation="embed_text_batch",
                json={"texts": batch, "model": resolved_model, "kind": kind},
                log_context={"model": resolved_model, "batch_size": len(batch), "batch_start": start,
                             "total_texts": len(texts)},
                timeout_seconds=self.batch_timeout_seconds,
                timeout_means_busy=True,
            )
            got = data["embeddings"]
            if len(got) != len(batch):
                raise RuntimeError(f"Embedding server returned {len(got)} embeddings for {len(batch)} texts")
            embeddings.extend([float(value) for value in embedding] for embedding in got)
        return embeddings

    def get_embedding_dimension(self, model: Optional[str] = None) -> int:
        """
        Return the embedding dimension for a model.

        Known models answer from ``KNOWN_MODEL_DIMENSIONS`` and previously
        resolved models from the per-client cache — no HTTP round trip.
        Only an unknown model asks the sibling server ``/model_info``, and
        the answer is memoized.
        """

        model_name = model or self.default_model
        cached = self._dimension_cache.get(model_name)
        if cached:
            return cached
        known = KNOWN_MODEL_DIMENSIONS.get(model_name)
        if known:
            self._dimension_cache[model_name] = known
            return known
        data = self._request_json(
            "get",
            "/model_info",
            operation="model_info",
            params={"model": model_name},
            log_context={"model": model_name},
        )
        dimension = int(data["dimension"])
        self._dimension_cache[model_name] = dimension
        return dimension

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        json: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        log_context: Optional[dict[str, Any]] = None,
        timeout_seconds: Optional[float] = None,
        timeout_means_busy: bool = False,
    ) -> dict[str, Any]:
        """Execute a JSON request with retries and circuit-breaker accounting.

        With ``timeout_means_busy`` a timeout fails the request at once and leaves the circuit as it was:
        the server answered nothing in time because it is working through other requests.
        """

        self._ensure_circuit_allows_request(operation=operation)
        context = log_context or {}
        last_error: Optional[Exception] = None

        for attempt in range(1, self.max_attempts + 1):
            try:
                data = self._http_json(method, path, json=json, params=params, timeout_seconds=timeout_seconds)
                self._record_success(operation=operation)
                return data
            except Exception as e:
                last_error = e
                if timeout_means_busy and isinstance(e, httpx.TimeoutException):
                    logger.warning(
                        "Embedding server busy: request timed out",
                        endpoint=self.endpoint,
                        operation=operation,
                        path=path,
                        attempt=attempt,
                        timeout_seconds=timeout_seconds,
                        circuit_state=self._circuit_state,
                        error_type=type(e).__name__,
                        **context,
                    )
                    raise EmbeddingServerBusyError(
                        f"Embedding server {operation} request timed out after {timeout_seconds}s"
                    ) from e
                retryable = self._is_retryable_error(e)
                if not retryable or attempt >= self.max_attempts:
                    self._record_failure(operation=operation, error=e)
                    logger.error(
                        "Embedding server request failed",
                        endpoint=self.endpoint,
                        operation=operation,
                        path=path,
                        attempt=attempt,
                        max_attempts=self.max_attempts,
                        retryable=retryable,
                        circuit_state=self._circuit_state,
                        failure_count=self._failure_count,
                        error=str(e),
                        error_type=type(e).__name__,
                        exc_info=True,
                        **context,
                    )
                    raise RuntimeError(f"Embedding server {operation} request failed: {e}") from e

                delay = exponential_backoff(attempt, base=self.retry_backoff_seconds, cap=2.0, jitter=0.05)
                logger.warning(
                    "Embedding server request failed, retrying",
                    endpoint=self.endpoint,
                    operation=operation,
                    path=path,
                    attempt=attempt,
                    max_attempts=self.max_attempts,
                    retry_delay_seconds=delay,
                    error=str(e),
                    error_type=type(e).__name__,
                    **context,
                )
                _embedding_client_sleep(delay)

        raise RuntimeError(f"Embedding server {operation} request failed: {last_error}") from last_error

    def _ensure_circuit_allows_request(self, *, operation: str) -> None:
        """Raise if the local circuit breaker should block the request."""

        if self._circuit_state != "open":
            return

        elapsed = monotonic() - (self._opened_at or 0.0)
        if elapsed >= self.circuit_breaker_recovery_timeout_seconds:
            self._circuit_state = "half_open"
            logger.warning(
                "Embedding server circuit entering half-open state",
                endpoint=self.endpoint,
                operation=operation,
                recovery_timeout_seconds=self.circuit_breaker_recovery_timeout_seconds,
            )
            return

        raise EmbeddingServerCircuitOpenError(
            "Embedding server circuit is open "
            f"(endpoint={self.endpoint}, retry_after_seconds="
            f"{self.circuit_breaker_recovery_timeout_seconds - elapsed:.2f})"
        )

    def _record_success(self, *, operation: str) -> None:
        """Close the circuit and clear failure counters after a successful request."""

        previous_state = self._circuit_state
        self._circuit_state = "closed"
        self._failure_count = 0
        self._opened_at = None
        if previous_state != "closed":
            logger.info(
                "Embedding server circuit closed",
                endpoint=self.endpoint,
                operation=operation,
                previous_state=previous_state,
            )

    def _record_failure(self, *, operation: str, error: Exception) -> None:
        """Record a failed operation and open the circuit when the threshold is reached."""

        self._failure_count += 1
        if self._failure_count < self.circuit_breaker_failure_threshold:
            return

        previous_state = self._circuit_state
        self._circuit_state = "open"
        self._opened_at = monotonic()
        logger.error(
            "Embedding server circuit opened",
            endpoint=self.endpoint,
            operation=operation,
            previous_state=previous_state,
            failure_count=self._failure_count,
            failure_threshold=self.circuit_breaker_failure_threshold,
            error=str(error),
            error_type=type(error).__name__,
        )

    def _is_retryable_error(self, error: Exception) -> bool:
        """Return whether a request error should be retried."""

        response = getattr(error, "response", None)
        status_code = getattr(response, "status_code", None)
        if status_code is None:
            return True
        if status_code == 429:
            return True
        return not (400 <= int(status_code) < 500)
