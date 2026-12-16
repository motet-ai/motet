"""
Motet - Vault Client

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    High-performance vault client for distributed workers in the Motet
    distributed framework. Provides local caching, automatic retry with
    exponential backoff, and integration with command context and principal
    system. Includes metrics collection and thread-safe operations.

Dependencies:
    - asyncio: Asynchronous vault operations
    - time: Timestamp and caching management
    - pydantic: Data validation and model definitions
    - structlog: Structured logging
    - typing: Type hints and annotations
    - Vault service and command context

Usage:
    from motet.core.security.vault_client import VaultClient, VaultClientConfig
    
    # Create client
    client = VaultClient(VaultClientConfig(cache_ttl_seconds=300))
    
    # Get a credential for the command's principal
    credentials = client.get_credential(
        credential_key="api_key",
        context=command_context,
        credential_type=CredentialType.API_KEY,
    )

Notes:
    - Provides high-performance vault client for distributed workers
    - Includes local caching for frequently accessed credentials, keyed by
      (principal, tenant, project, credential_key) so cross-tenant principals
      never hit another tenant's entry; eviction drops all tenant variants
    - Supports automatic retry with exponential backoff
    - Integrates with command context and principal system
    - Includes metrics collection and monitoring
    - Supports thread-safe operations and concurrent access
    - Integrates with distributed vault service and security system
    - A read is kept in memory only when this process hears the row's
      ``vault.credential_changed`` event (``hears_vault_changes``): the
      platform channel for platform rows, the tenant's channel for a
      tenant's. A process subscribed to the platform channel alone (the
      platform worker) reads tenant rows through Valkey every time.
    - The question is asked before the read, with the change counters of
      the row's home: a change published while the read runs is then heard,
      and a row evicted (or a tenant dropped) while the read ran is not kept. The API
      subscribes a tenant's channel when it first asks for one of that
      tenant's rows and keeps that tenant's rows once it is confirmed.
    - ``evict_credential`` drops every principal's entry for one key; the
      vault cache observer calls it on ``vault.credential_changed``.
      ``evict_tenant`` drops every entry read in one tenant's context (a
      tenant whose events may have been missed)
    - ``read_as_runtime`` is a read runtime code makes for itself (a
      provider key), not on a user's behalf; it answers why a read failed
      apart from a row that is absent, so a caller can refuse rather than
      fall back
    - A row that is there but does not decrypt raises ``RecordUnreadable``
      from every read (no retry, no ``None``)
    - ``get_credential`` (and ``get_api_key``, ``get_bearer_token``)
      answer None only for a row that is absent,
      denied or expired; a vault that stays unreachable through the retries
      raises ``VaultUnavailable``, so an outage never reads as "no
      credential"
"""


import os
import time
from typing import Dict, Any, Optional, List, Tuple
from pydantic import BaseModel
import structlog

# Local cache key: (principal_id, tenant_id, project_id, credential_key).
CacheKey = Tuple[str, str, str, str]

from .vault_service import (
    DistributedVaultService,
    CredentialAccessRequest,
    CredentialType,
    CredentialScope,
)
from motet.core.commands.base import CommandContext
from ..workers.concurrency_primitives import worker_sleep

from .record_errors import RecordUnreadable, VaultUnavailable
from .system_principals import SYSTEM_PRINCIPAL_VAULT_CLIENT

logger = structlog.get_logger(__name__)


def _row_home_tenant(credential_key: str, tenant_id: Optional[str]) -> Optional[str]:
    """The tenant whose channel carries this row's change event: None for a platform row.

    ``UNKNOWN_HOME`` when a caller without a tenant reads an id the locator
    may send to any tenant.
    """
    from .vault_cache_observer import UNKNOWN_HOME
    from .vault_record import PLATFORM_HOME, fixed_home

    home = fixed_home(credential_key, tenant_id)
    if home is None:
        return UNKNOWN_HOME
    return None if home == PLATFORM_HOME else home


class VaultClientConfig(BaseModel):
    """Configuration for the vault client."""
    cache_ttl_seconds: int = 300  # 5 minutes
    max_retries: int = 3
    retry_delay_seconds: float = 1.0
    enable_caching: bool = True
    enable_metrics: bool = True


class VaultClient:
    """
    High-performance vault client for distributed workers.
    
    Features:
    - Local caching for frequently accessed credentials
    - Automatic retry with exponential backoff
    - Integration with command context and principal system
    - Metrics collection for monitoring
    - Thread-safe operations
    """
    
    def __init__(self, config: Optional[VaultClientConfig] = None, vault_service: Optional[DistributedVaultService] = None):
        self.config = config or VaultClientConfig()
        self.vault_service = vault_service or DistributedVaultService()
        self._local_cache: Dict[CacheKey, Dict[str, Any]] = {}
        self._cache_timestamps: Dict[CacheKey, float] = {}
        self._access_metrics: Dict[str, int] = {}
        
    def _make_cache_key(
        self,
        principal_id: str,
        credential_key: str,
        *,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> "CacheKey":
        """Local cache key: (principal, tenant, project, credential_key).

        Scoped by tenant and project like the Redis-level vault cache, so a
        principal acting across tenants (platform admin, cross-tenant service
        account) can never be served another tenant's credential on a local
        cache hit. Eviction helpers remove all tenant/project variants because
        invalidators often lack tenant context (over-evict, never under-evict).
        """
        return (principal_id, tenant_id or "", project_id or "", credential_key)

    def _evict_credential_entries(
        self,
        credential_key: str,
        principal_ids: Optional[List[str]] = None,
    ) -> int:
        """Remove cached entries for ``credential_key`` across all tenants/projects.

        When ``principal_ids`` is given, only entries for those principals are
        removed; otherwise every principal's entry for the key is dropped.
        Returns the number of cache entries removed.
        """
        keys_to_remove = [
            key
            for key in list(self._local_cache.keys())
            if key[3] == credential_key
            and (principal_ids is None or key[0] in principal_ids)
        ]
        for key in keys_to_remove:
            self._local_cache.pop(key, None)
            self._cache_timestamps.pop(key, None)
        return len(keys_to_remove)

    def _is_cache_valid(self, cache_key: "CacheKey") -> bool:
        """Check if cached credential is still valid."""
        if not self.config.enable_caching:
            return False
        
        if cache_key not in self._cache_timestamps:
            return False
        
        cache_age = time.time() - self._cache_timestamps[cache_key]
        return cache_age < self.config.cache_ttl_seconds
    
    def _get_from_cache(self, cache_key: "CacheKey") -> Optional[Dict[str, Any]]:
        """Get credential from local cache if valid."""
        if self._is_cache_valid(cache_key):
            if self.config.enable_metrics:
                self._access_metrics["cache_hits"] = self._access_metrics.get("cache_hits", 0) + 1
            return self._local_cache.get(cache_key)
        
        # Remove expired cache entry
        if cache_key in self._local_cache:
            del self._local_cache[cache_key]
        if cache_key in self._cache_timestamps:
            del self._cache_timestamps[cache_key]
        
        return None
    
    def _store_in_cache(self, cache_key: "CacheKey", credential_data: Dict[str, Any]) -> None:
        """Store credential in local cache."""
        if self.config.enable_caching:
            self._local_cache[cache_key] = credential_data
            self._cache_timestamps[cache_key] = time.time()
    
    def get_credential(
        self,
        credential_key: str,
        context: CommandContext,
        credential_type: Optional[CredentialType] = None,
        required_scopes: Optional[List[CredentialScope]] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Get a credential for the current command context.
        
        Args:
            credential_key: Key identifying the credential to retrieve
            context: Command execution context with principal information
            credential_type: Optional credential type for validation
            required_scopes: Optional list of required scopes
            
        Returns:
            Credential data dictionary, or None when the row is absent,
            denied or expired

        Raises:
            RecordUnreadable: the row is there and does not decrypt
            VaultUnavailable: the vault could not be read through the retries
        """
        # Check local cache first (scoped by tenant/project from the context)
        cache_key = self._make_cache_key(
            context.principal_id,
            credential_key,
            tenant_id=context.tenant_id,
            project_id=getattr(context, "project_id", None),
        )
        cached_credential = self._get_from_cache(cache_key)

        if cached_credential:
            logger.debug("Credential retrieved from local cache",
                       credential_key=credential_key,
                       principal_id=context.principal_id)
            if self.config.enable_metrics:
                self._access_metrics["total_requests"] = self._access_metrics.get("total_requests", 0) + 1
            return cached_credential

        request = CredentialAccessRequest(
            principal_id=context.principal_id or "",  # no principal reads as "" (global rows), as delete does
            tenant_id=context.tenant_id,
            credential_key=credential_key,
            required_scopes=required_scopes or []
        )

        # Kept in memory only when this process already hears the row's
        # change event as the read starts; otherwise a write elsewhere
        # could not reach this copy.
        keep = self._hears_changes_of(credential_key, context.tenant_id)
        response, last_error = self._retrieve_with_retry(request, credential_key)
        if response is not None:
            if response.success and response.credential_data:
                self._keep(keep, cache_key, response.credential_data)

                if self.config.enable_metrics:
                    self._access_metrics["vault_hits"] = self._access_metrics.get("vault_hits", 0) + 1
                    self._access_metrics["total_requests"] = self._access_metrics.get("total_requests", 0) + 1

                logger.info("Credential retrieved successfully",
                           credential_key=credential_key,
                           principal_id=context.principal_id)

                return response.credential_data
            # Absent, denied or expired. Expected when callers fall back to
            # env/config keys (e.g. deepseek_api_key via MOTET_DEEPSEEK_API_KEY).
            logger.debug(
                "Credential access denied or not found",
                credential_key=credential_key,
                principal_id=context.principal_id,
                error=response.error_message,
            )
            return None

        logger.error("vault_read_failed_after_retries",
                   credential_key=credential_key,
                   principal_id=context.principal_id,
                   tenant_id=context.tenant_id,
                   error=last_error)
        if self.config.enable_metrics:
            self._access_metrics["vault_errors"] = self._access_metrics.get("vault_errors", 0) + 1
            self._access_metrics["total_requests"] = self._access_metrics.get("total_requests", 0) + 1
        # An outage, never "no credential": no caller signs the user in again
        # or writes a new value over a row it could not reach.
        raise VaultUnavailable(credential_key, context.tenant_id, last_error or "vault read failed")

    @staticmethod
    def _hears_changes_of(credential_key: str, tenant_id: Optional[str]) -> Optional[Tuple[Optional[str], Tuple[int, ...]]]:
        """The row's home and the change counters to keep it under, or None when this process does not hear its changes.

        Asked before the read (the counters first, then ``hears_vault_changes``):
        a change published while the read runs is heard, and an eviction
        for the row's home that begins meanwhile moves a counter, so the row
        is not kept.
        """
        from .vault_cache_observer import change_epoch, hears_vault_changes

        home = _row_home_tenant(credential_key, tenant_id)
        epoch = change_epoch(home)
        return (home, epoch) if hears_vault_changes(home) else None

    def _keep(self, noted: Optional[Tuple[Optional[str], Tuple[int, ...]]], cache_key: "CacheKey",
              credential_data: Dict[str, Any]) -> None:
        """Keep a read's row when this process heard its changes from before the read and nothing of its home was evicted since."""
        if noted is None:
            return
        from .vault_cache_observer import store_unless_changed

        home, epoch = noted
        store_unless_changed(home, epoch, lambda: self._store_in_cache(cache_key, credential_data))

    def _retrieve_with_retry(
        self, request: CredentialAccessRequest, credential_key: str
    ) -> Tuple[Optional[Any], str]:
        """(vault response, "") or (None, last error) after ``max_retries`` with exponential backoff.

        ``RecordUnreadable`` (the row is there and does not open) is raised at
        once: retrying will not change it.
        """
        last_error = ""
        for attempt in range(self.config.max_retries):
            try:
                return self.vault_service.retrieve_credential(request), ""
            except RecordUnreadable:
                raise
            except Exception as e:
                last_error = f"{type(e).__name__}: {e}"
                logger.warning("vault_read_retry", credential_key=credential_key,
                               attempt=attempt + 1, error=last_error)
                if attempt < self.config.max_retries - 1:
                    worker_sleep(self.config.retry_delay_seconds * (2 ** attempt))
        return None, last_error

    def read_as_runtime(
        self,
        credential_key: str,
        *,
        tenant_id: Optional[str],
        project_id: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        """(row data or None, why the read failed or "") for a read runtime code makes for itself.

        Reads as the vault client's system principal inside ``tenant_id``
        (a platform row when ``tenant_id`` is None). An absent or
        unauthorized row is (None, ""); an error after the retries is
        (None, reason).
        """
        cache_key = self._make_cache_key(SYSTEM_PRINCIPAL_VAULT_CLIENT, credential_key, tenant_id=tenant_id, project_id=project_id)
        cached = self._get_from_cache(cache_key)
        if cached:
            return cached, ""
        request = CredentialAccessRequest(
            principal_id=SYSTEM_PRINCIPAL_VAULT_CLIENT,
            tenant_id=tenant_id,
            credential_key=credential_key,
        )
        keep = self._hears_changes_of(credential_key, tenant_id)
        response, last_error = self._retrieve_with_retry(request, credential_key)
        if response is not None:
            if response.success and response.credential_data:
                self._keep(keep, cache_key, response.credential_data)
                return response.credential_data, ""
            return None, ""
        logger.error("vault_runtime_read_failed", credential_key=credential_key, error=last_error)
        return None, last_error or "vault read failed"

    def get_bearer_token(
        self,
        service_name: str,
        context: CommandContext
    ) -> Optional[str]:
        """
        Convenience method to get a bearer token for a specific service.
        
        Args:
            service_name: Name of the service (e.g., "google_workspace", "github")
            context: Command execution context
            
        Returns:
            Bearer token string or None if not found
        """
        credential_data = self.get_credential(
            credential_key=f"{service_name}_bearer_token",
            context=context,
            credential_type=CredentialType.BEARER_TOKEN
        )
        
        if credential_data:
            return credential_data.get("access_token") or credential_data.get("token")
        
        return None
    
    def get_api_key(
        self,
        service_name: str,
        context: CommandContext
    ) -> Optional[str]:
        """
        Convenience method to get an API key for a specific service.
        
        Args:
            service_name: Name of the service (e.g., "openai", "anthropic")
            context: Command execution context
            
        Returns:
            API key string or None if not found
        """
        credential_data =  self.get_credential(
            credential_key=f"{service_name}_api_key",
            context=context,
            credential_type=CredentialType.API_KEY
        )
        
        if credential_data:
            return credential_data.get("api_key")
        
        return None
    
    def store_credential(
        self,
        credential_key: str,
        credential_data: Dict[str, Any],
        context: CommandContext,
        credential_type: CredentialType = CredentialType.CUSTOM,
        scope: CredentialScope = CredentialScope.PRINCIPAL,
    ) -> bool:
        """
        Store a credential in the vault.
        
        Args:
            credential_key: Key identifying the credential
            credential_data: The credential data to store
            context: Command execution context
            credential_type: Type of credential
            scope: Access scope for the credential
            
        Returns:
            True if credential was stored successfully
        """
        try:
            success =  self.vault_service.store_credential(
                credential_id=credential_key,
                credential_data=credential_data,
                credential_type=credential_type,
                scope=scope,
                principal_id=context.principal_id,
                tenant_id=context.tenant_id
            )
            
            if success:
                # Clear local cache for this credential (all tenant/project variants)
                self._evict_credential_entries(
                    credential_key, principal_ids=[context.principal_id]
                )
                
                logger.info("Credential stored successfully",
                           credential_key=credential_key,
                           principal_id=context.principal_id)
            
            return success
            
        except Exception as e:
            logger.error("Failed to store credential",
                        credential_key=credential_key,
                        principal_id=context.principal_id,
                        error=str(e))
            return False
    
    def delete_credential(
        self,
        credential_key: str,
        context: CommandContext
    ) -> bool:
        """
        Delete a credential from the vault.
        
        Args:
            credential_key: Key identifying the credential
            context: Command execution context with principal/tenant info
            
        Returns:
            True if credential was deleted, False if not found or error
        """
        try:
            # For global credentials (empty principal_id), use empty string
            # which matches how they were stored
            principal_id = context.principal_id or ""
            
            # Delete from vault storage
            success = self.vault_service.delete_credential(
                credential_id=credential_key,
                principal_id=principal_id,
                tenant_id=context.tenant_id,
            )
            
            # Clear from local cache (both with and without principal, all
            # tenant/project variants)
            self._evict_credential_entries(
                credential_key, principal_ids=[principal_id, ""]
            )
            
            logger.info("Credential deleted",
                       credential_key=credential_key,
                       principal_id=principal_id or SYSTEM_PRINCIPAL_VAULT_CLIENT,
                       success=success)
            
            return success
            
        except Exception as e:
            logger.error("Failed to delete credential",
                        credential_key=credential_key,
                        principal_id=context.principal_id,
                        error=str(e))
            return False
    
    def clear_cache(self, principal_id: Optional[str] = None) -> None:
        """
        Clear the local cache.
        
        Args:
            principal_id: Optional principal ID to clear cache for specific principal only
        """
        if principal_id:
            # Clear cache for specific principal (all tenants/projects/keys)
            keys_to_remove = [
                key for key in list(self._local_cache.keys()) if key[0] == principal_id
            ]
            for key in keys_to_remove:
                self._local_cache.pop(key, None)
                self._cache_timestamps.pop(key, None)
        else:
            # Clear entire cache
            self._local_cache.clear()
            self._cache_timestamps.clear()
        
        logger.info("Cache cleared", principal_id=principal_id)

    def evict_credential(self, credential_key: str) -> int:
        """Drop every principal's cached entry for ``credential_key``; how many were held."""
        return self._evict_credential_entries(credential_key)

    def evict_tenant(self, tenant_id: str) -> int:
        """Drop every entry read in ``tenant_id``'s context (its rows' only cache keys); how many were held."""
        keys = [key for key in list(self._local_cache.keys()) if key[1] == tenant_id]
        for key in keys:
            self._local_cache.pop(key, None)
            self._cache_timestamps.pop(key, None)
        return len(keys)

    def clear_cached_credential(self, principal_id: str, credential_key: str) -> int:
        """
        Clear a specific cached credential entry (all tenant/project variants).

        This is safer than `clear_cache(principal_id)` when we only want to evict
        a single credential_key (e.g. oauth token keys) without wiping every
        cached credential for the principal. Returns the number of entries
        removed.

        Notes:
        - VaultClient caches by (principal, tenant, project, credential_key)
          (see _make_cache_key); eviction drops every tenant/project variant.
        - Passing credential_key into clear_cache() is a common bug; clear_cache()
          expects a principal_id, not a credential_key.
        """
        removed = self._evict_credential_entries(
            credential_key, principal_ids=[principal_id]
        )

        logger.info(
            "Cached credential cleared",
            principal_id=principal_id,
            credential_key=credential_key,
            removed=removed,
        )
        return removed
    
    def get_metrics(self) -> Dict[str, Any]:
        """Get client performance metrics."""
        if not self.config.enable_metrics:
            return {"metrics_disabled": True}
        
        total_requests = self._access_metrics.get("total_requests", 0)
        cache_hits = self._access_metrics.get("cache_hits", 0)
        vault_hits = self._access_metrics.get("vault_hits", 0)
        vault_errors = self._access_metrics.get("vault_errors", 0)
        
        cache_hit_rate = (cache_hits / total_requests * 100) if total_requests > 0 else 0
        error_rate = (vault_errors / total_requests * 100) if total_requests > 0 else 0
        
        return {
            "total_requests": total_requests,
            "cache_hits": cache_hits,
            "vault_hits": vault_hits,
            "vault_errors": vault_errors,
            "cache_hit_rate_percent": round(cache_hit_rate, 2),
            "error_rate_percent": round(error_rate, 2),
            "cache_size": len(self._local_cache),
            "cache_ttl_seconds": self.config.cache_ttl_seconds
        }


# Global vault client instance for easy access
_vault_client: Optional[VaultClient] = None


def get_vault_client(config: Optional[VaultClientConfig] = None) -> VaultClient:
    """
    Get the global vault client instance.

    When MOTET_VAULT_RESOLVE_URL is set (lease mode, a seat), returns an
    HttpVaultClient that resolves credentials via the cloud API with the
    seat's lease. This is the catch-all so every code path that calls
    get_vault_client() on a seat avoids instantiating DistributedVaultService
    (which needs the master encryption key).
    
    Args:
        config: Optional configuration for the client
        
    Returns:
        VaultClient instance (or HttpVaultClient in lease mode)
    """
    global _vault_client
    
    if _vault_client is None:
        if os.getenv("MOTET_VAULT_RESOLVE_URL", "").strip():
            from motet.core.security.seat_vault_client import HttpVaultClient
            _vault_client = HttpVaultClient()  # type: ignore[assignment]
        else:
            _vault_client = VaultClient(config)

    assert _vault_client is not None
    return _vault_client


def existing_vault_client() -> Optional[VaultClient]:
    """The process's vault client when one was made, else None (nothing is cached; none is built)."""
    return _vault_client


# Export main classes and functions
__all__ = [
    'VaultClient',
    'VaultClientConfig',
    'existing_vault_client',
    'get_vault_client',
]

