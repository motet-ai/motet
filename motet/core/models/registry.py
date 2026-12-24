"""
Motet - Model Registry

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Model registry for managing model specifications and providing access to
    capabilities metadata: the built-in catalog, and the models of the
    endpoints a tenant may use. Execution is handled by adapters; this
    registry is spec-only and does not build provider objects.

Dependencies:
    - typing: Type hints and collections
    - specs: Model specifications and the built-in catalog
    - endpoint_store: a tenant's endpoints and the operator's

Usage:
    from motet.core.models.registry import model_registry, get_model_spec
    
    # Check capabilities/specs
    spec = get_model_spec("openai", "gpt-4o-mini")
    if model_registry.supports("openai", "gpt-4o-mini", "stream"):
        print("Model supports streaming")
    
    # List all models
    models = model_registry.list()

Notes:
    - Spec-only registry; adapters are used for execution
    - Thread-safe for reads, registration should happen at startup
    - A provider the catalog does not name is a model endpoint, looked up for
      ``tenant_id``, or for the running command's tenant when none is passed.
      A lookup outside a command passes it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, List, Optional

import structlog

from .specs import ModelSpec, MODEL_REGISTRY

if TYPE_CHECKING:
    from motet.core.models.endpoint_store import FoundEndpoint

logger = structlog.get_logger(__name__)


def command_tenant() -> Optional[str]:
    """The running command's tenant, or None outside a command."""
    from motet.core.commands.context.core import get_motet_context

    try:
        return get_motet_context().tenant_id
    except RuntimeError:
        return None


def _endpoints(tenant_id: Optional[str]) -> List["FoundEndpoint"]:
    """The model endpoints ``tenant_id`` may use; empty when they cannot be read."""
    from motet.core.models.endpoint_store import visible_endpoints

    try:
        return visible_endpoints(tenant_id or command_tenant())
    except Exception as exc:
        # A listing or capability lookup answers without them; a call to one is
        # resolved on its own and says why it cannot be made.
        logger.warning("model_endpoints_unavailable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        return []


class ModelRegistry:
    """
    Registry for model specifications.
    
    Manages spec lookup and capability checks.
    """
    
    def list(self, provider: Optional[str] = None, tenant_id: Optional[str] = None) -> List[ModelSpec]:
        """
        List available models.
        
        Args:
            provider: Optional provider filter
            
        Returns:
            List of model specifications
        """
        return list_models(provider, tenant_id=tenant_id)

    def get_spec(self, provider: str, name: str, tenant_id: Optional[str] = None) -> Optional[ModelSpec]:
        """
        Get model specification.
        
        Args:
            provider: Model provider name
            name: Model identifier
            
        Returns:
            Model specification or None if not found
        """
        return get_model_spec(provider, name, tenant_id=tenant_id)

    def supports(self, provider: str, name: str, capability: str) -> bool:
        """
        Check if model supports a capability.
        
        Args:
            provider: Model provider name
            name: Model identifier
            capability: Capability to check (e.g., "stream", "vision")
            
        Returns:
            True if model supports capability, False otherwise
        """
        spec = self.get_spec(provider, name)
        return bool(spec and capability in spec.capabilities)


# Global model registry instance
model_registry = ModelRegistry()


def list_models(provider: Optional[str] = None, tenant_id: Optional[str] = None) -> List[ModelSpec]:
    """
    List available models.
    
    Args:
        provider: Optional provider filter
        tenant_id: Whose endpoints to include; the running command's when None
        
    Returns:
        List of model specifications
    """
    return [spec for _provider, _key, spec in list_models_with_keys(provider, tenant_id=tenant_id)]


def list_models_with_keys(
    provider: Optional[str] = None, tenant_id: Optional[str] = None,
) -> List[tuple[str, str, ModelSpec]]:
    """
    List available models with (provider, registry_key, spec).
    Registry key is the unique selection key (may differ from spec.name for aliases).
    
    Args:
        provider: Optional provider filter
        tenant_id: Whose endpoints to include; the running command's when None
        
    Returns:
        List of (provider, registry_key, spec)
    """
    out: List[tuple[str, str, ModelSpec]] = []
    for prov_name, prov_models in MODEL_REGISTRY.items():
        if provider and prov_name != provider:
            continue
        for key, spec in prov_models.items():
            out.append((prov_name, key, spec))
    if provider and provider in MODEL_REGISTRY:
        return out
    for found in _endpoints(tenant_id):
        endpoint = found.endpoint
        if provider and endpoint.name != provider:
            continue
        out += [(endpoint.name, model.name, endpoint.spec_for(model.name)) for model in endpoint.models]
    return out


def get_model_spec(provider: str, name: str, tenant_id: Optional[str] = None) -> Optional[ModelSpec]:
    """
    Get model specification.
    
    Args:
        provider: Model provider name, or a model endpoint's
        name: Model identifier
        tenant_id: Whose endpoints to look in; the running command's when None
        
    Returns:
        Model specification or None if not found
    """
    if provider in MODEL_REGISTRY:
        return MODEL_REGISTRY[provider].get(name)
    if not provider:
        return None
    for found in _endpoints(tenant_id):
        if found.endpoint.name == provider:
            return found.endpoint.spec_for(name)
    return None


def model_supports(provider: str, name: str, capability: str, tenant_id: Optional[str] = None) -> bool:
    """
    Check if model supports a capability.
    
    Args:
        provider: Model provider name
        name: Model identifier
        capability: Capability to check
        tenant_id: Whose endpoints to look in; the running command's when None
        
    Returns:
        True if model supports capability, False otherwise
    """
    spec = get_model_spec(provider, name, tenant_id=tenant_id)
    return bool(spec and (capability in spec.capabilities))


__all__ = [
    "ModelRegistry",
    "model_registry",
    "list_models",
    "list_models_with_keys",
    "get_model_spec",
    "model_supports",
]
