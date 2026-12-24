"""
Motet - Provider Adapter Registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-08-24

Description:
    Registry for provider adapter factories.

    This mirrors `motet.core.models.registry.ModelRegistry` but for adapters.
    Adapters are keyed by (provider, adapter_name) — e.g. ("openai", "responses").

Dependencies:
    - motet.core.types: BaseRegistry protocol
    - motet.core.models.adapters.base: LLMProviderAdapter
    - typing: Callable factories and mappings

Usage:
    from motet.core.models.adapters import adapter_registry
    adapter_registry.register("openai", "responses", factory=...)
    adapter = adapter_registry.build("openai", "responses", credentials={...})

Notes:
    - Registration should occur at startup/import time (like model registry).
    - Adapters are not cached; build() returns a new instance.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from ...types import BaseRegistry
from .base import LLMProviderAdapter


class AdapterRegistry(BaseRegistry[LLMProviderAdapter]):
    """Registry for adapter factories keyed by (provider, adapter_name)."""

    def __init__(self) -> None:
        self._factories: Dict[Tuple[str, str], Callable[..., LLMProviderAdapter]] = {}
        # A provider no adapter is registered for is a model endpoint; its protocol names the adapter.
        self._endpoint_factories: Dict[str, Callable[..., LLMProviderAdapter]] = {}

    def register_for_endpoints(self, adapter_name: str, factory: Callable[..., LLMProviderAdapter]) -> None:
        self._endpoint_factories[adapter_name] = factory

    def is_endpoint(self, provider: str) -> bool:
        """True when ``provider`` has no adapter of its own, so its calls go to a model endpoint."""
        return provider not in {registered for registered, _ in self._factories}

    def _factory(self, provider: str, adapter_name: str) -> Optional[Callable[..., LLMProviderAdapter]]:
        factory = self._factories.get((provider, adapter_name))
        if factory is None and self.is_endpoint(provider):
            return self._endpoint_factories.get(adapter_name)
        return factory

    def register(self, key1: str, key2: str, factory: Callable[..., LLMProviderAdapter], **metadata: Any) -> None:
        self._factories[(key1, key2)] = factory

    def build(self, key1: str, key2: str, **kwargs: Any) -> LLMProviderAdapter:
        factory = self._factory(key1, key2)
        if factory is None:
            raise KeyError(f"No adapter registered for provider={key1} adapter_name={key2}")
        return factory(provider=key1, adapter_name=key2, **kwargs)

    def get(self, key1: str, key2: str) -> Optional[Callable[..., LLMProviderAdapter]]:
        return self._factory(key1, key2)

    def list(self, key1_filter: Optional[str] = None) -> List[Tuple[str, str]]:
        if key1_filter is None:
            return sorted(self._factories.keys())
        return sorted([k for k in self._factories.keys() if k[0] == key1_filter])

    def supports(self, key1: str, key2: str) -> bool:
        return self._factory(key1, key2) is not None


adapter_registry = AdapterRegistry()

