"""
Motet - Metrics Collection

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Metrics collection system for the Motet distributed framework.
    Provides Prometheus histograms and counters for tool and model calls.

Dependencies:
    - prometheus_client: Metrics collection and export
    - typing: Type hints and annotations
    - Optional dependencies with graceful fallbacks

Usage:
    from motet.core.observability.metrics import increment_tool_requests, observe_tool_latency

    increment_tool_requests("core.http_get")
    observe_tool_latency("core.http_get", 0.42)

Notes:
    - Supports Prometheus metrics with optional dependencies
    - Includes graceful fallbacks when prometheus_client is unavailable
    - Provides thread-safe metric collection
    - Each process records into its own registry. ``/metrics`` serves the
      API process's registry only; what a seat or a worker records here stays
      in that process. The fleet's model and tool call totals on ``/metrics``
      come from the command audit record (``motet/core/audit/totals.py``)
"""

from __future__ import annotations

from typing import Any, Dict, Optional, cast

_PROMETHEUS_AVAILABLE = False
try:
    from prometheus_client import CollectorRegistry, Histogram, Counter

    _PROMETHEUS_AVAILABLE = True
except Exception:  # pragma: no cover
    CollectorRegistry = object  # type: ignore[misc, assignment]
    Histogram = object  # type: ignore[misc, assignment]
    Counter = object  # type: ignore[misc, assignment]

_registry: Optional[Any] = None
_histograms_by_registry: Dict[int, Dict[str, Any]] = {}
_counters_by_registry: Dict[int, Dict[str, Any]] = {}
_gauges_by_registry: Dict[int, Dict[str, Any]] = {}


def set_registry(registry: Any) -> None:
    global _registry
    _registry = registry


def get_registry() -> Optional[Any]:
    return _registry


def _get_hist(name: str, documentation: str, labelnames: list[str]) -> Optional[Any]:
    if _registry is None or not _PROMETHEUS_AVAILABLE:
        return None
    reg_id = id(_registry)
    cache = _histograms_by_registry.setdefault(reg_id, {})
    if name in cache:
        return cache[name]
    hist = cast(Any, Histogram)(name, documentation, labelnames, registry=_registry)
    cache[name] = hist
    return hist


def _get_counter(name: str, documentation: str, labelnames: list[str]) -> Optional[Any]:
    if _registry is None or not _PROMETHEUS_AVAILABLE:
        return None
    reg_id = id(_registry)
    cache = _counters_by_registry.setdefault(reg_id, {})
    if name in cache:
        return cache[name]
    ctr = cast(Any, Counter)(name, documentation, labelnames, registry=_registry)
    cache[name] = ctr
    return ctr


def observe_tool_latency(tool_name: str, seconds: float) -> None:
    hist = _get_hist("motet_tool_latency_seconds", "Tool execution latency", ["tool"])
    if hist is not None:
        hist.labels(tool=tool_name).observe(seconds)


def increment_tool_requests(tool_name: str) -> None:
    ctr = _get_counter("motet_tool_requests_total", "Tool requests by tool", ["tool"])
    if ctr is not None:
        ctr.labels(tool=tool_name).inc()


def increment_tool_errors(tool_name: str, reason: str) -> None:
    ctr = _get_counter("motet_tool_errors_total", "Tool errors by reason", ["tool", "reason"])
    if ctr is None:
        return
    ctr.labels(tool=tool_name, reason=reason).inc()


def observe_model_latency(provider: str, model: str, seconds: float) -> None:
    hist = _get_hist("motet_model_latency_seconds", "Model completion latency", ["provider", "model"])
    if hist is not None:
        hist.labels(provider=provider, model=model).observe(seconds)


def increment_model_errors(provider: str, model: str, reason: str) -> None:
    ctr = _get_counter("motet_model_errors_total", "Model errors by reason", ["provider", "model", "reason"])
    if ctr is None:
        return
    ctr.labels(provider=provider, model=model, reason=reason).inc()


__all__ = [
    "get_registry",
    "set_registry",
    "observe_tool_latency",
    "increment_tool_requests",
    "increment_tool_errors",
    "observe_model_latency",
    "increment_model_errors",
]


