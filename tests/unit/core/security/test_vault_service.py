"""
Tests for the Distributed Vault Service

Comprehensive test suite covering all vault functionality including encryption,
credential storage/retrieval, access control, and MCP integration.
"""

import pytest
import json
import os
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from motet.core.security.vault_service import (
    VaultEncryption,
    CredentialType,
    CredentialScope,
    CredentialAccessRequest,
    CredentialAccessResponse,
    row_binding,
)
from motet.core.security.vault_client import VaultClient
from motet.core.security.vault_mcp_integration import VaultMCPIntegration
from motet.core.commands.base import CommandContext


class TestVaultEncryption:
    """Test the VaultEncryption class."""
    
    def test_encryption_initialization(self):
        """Test encryption initialization with master key."""
        encryption = VaultEncryption("test-master-key")
        assert encryption.master_key == "test-master-key"
        assert len(encryption.key_id) == 8 and encryption.key_id != VaultEncryption("another").key_id
    
    def test_encryption_without_master_key(self):
        """Test encryption initialization without master key (generates one when allowed)."""
        with patch.dict(os.environ, {"MOTET_ALLOW_EPHEMERAL_MASTER_KEY": "true"}, clear=False):
            encryption = VaultEncryption()
            assert encryption.master_key is not None
            assert len(encryption.master_key) > 0
    
    def test_encryption_with_env_key(self):
        """Test encryption initialization with environment variable."""
        test_key = "test-env-key"
        with patch.dict(os.environ, {"MOTET_VAULT_MASTER_KEY": test_key}):
            encryption = VaultEncryption()
            assert encryption.master_key == test_key
    
    def test_encrypt_decrypt_credential(self):
        """Test credential encryption and decryption."""
        encryption = VaultEncryption("test-master-key")
        
        test_data = {
            "api_key": "test-api-key-123",
            "secret": "test-secret-456",
            "metadata": {"created_at": "2024-12-19"}
        }
        
        # Encrypt
        encrypted = encryption.encrypt_credential(test_data, "row-a")
        assert encrypted is not None
        assert encrypted != json.dumps(test_data)  # Should be encrypted
        
        # Decrypt
        decrypted = encryption.decrypt_credential(encrypted, "row-a")
        assert decrypted == test_data
    
    def test_encrypt_decrypt_different_data(self):
        """Test encryption/decryption with different data types."""
        encryption = VaultEncryption("test-master-key")
        
        test_cases = [
            {"simple": "value"},
            {"nested": {"key": "value"}},
            {"list": [1, 2, 3]},
            {"mixed": {"str": "test", "int": 42, "bool": True, "list": [1, 2, 3]}}
        ]
        
        for test_data in test_cases:
            encrypted = encryption.encrypt_credential(test_data, "row-a")
            decrypted = encryption.decrypt_credential(encrypted, "row-a")
            assert decrypted == test_data
    
    def test_encryption_tamper_detection(self):
        """Test that tampered encrypted data is detected."""
        encryption = VaultEncryption("test-master-key")
        
        test_data = {"api_key": "test-key"}
        encrypted = encryption.encrypt_credential(test_data, "row-a")
        
        # Tamper with the encrypted data
        body = encrypted.rsplit(".", 1)[1]
        tampered = encrypted[: -len(body)] + ("A" if body[0] != "A" else "B") + body[1:]
        
        with pytest.raises(RuntimeError, match="Credential decryption failed"):
            encryption.decrypt_credential(tampered, "row-a")
    
    def test_different_keys_produce_different_encryption(self):
        """Test that different master keys produce different encryption."""
        encryption1 = VaultEncryption("key1")
        encryption2 = VaultEncryption("key2")
        
        test_data = {"api_key": "test-key"}
        
        encrypted1 = encryption1.encrypt_credential(test_data, "row-a")
        encrypted2 = encryption2.encrypt_credential(test_data, "row-a")
        
        assert encrypted1 != encrypted2
        
        # Each should only decrypt with its own key
        assert encryption1.decrypt_credential(encrypted1, "row-a") == test_data
        assert encryption2.decrypt_credential(encrypted2, "row-a") == test_data
        
        # Cross-decryption should fail
        with pytest.raises(RuntimeError):
            encryption1.decrypt_credential(encrypted2, "row-a")
        with pytest.raises(RuntimeError):
            encryption2.decrypt_credential(encrypted1, "row-a")

    def test_a_sealed_text_opens_only_with_its_binding(self):
        """The same key with another binding, another header or a bare old-style text opens nothing."""
        encryption = VaultEncryption("test-master-key")
        sealed = encryption.encrypt_credential({"api_key": "k"}, "row-a")
        assert encryption.decrypt_credential(sealed, "row-a") == {"api_key": "k"}
        with pytest.raises(RuntimeError, match="another row, owner or scope"):
            encryption.decrypt_credential(sealed, "row-b")
        with pytest.raises(RuntimeError, match="sealed under another key"):
            VaultEncryption("another").decrypt_credential(sealed, "row-a")
        with pytest.raises(RuntimeError, match="not a sealed credential"):
            encryption.decrypt_credential("Z0FBQUFB", "row-a")
        with pytest.raises(ValueError, match="needs a binding"):
            encryption.encrypt_credential({"api_key": "k"}, "")


class TestDistributedVaultService:
    """The DistributedVaultService on an in-memory Valkey and the per-test in-memory record."""
    
    @pytest.fixture
    def vault_service(self, monkeypatch):
        """A vault service whose Valkey is a MemoryRedis (its record is the unit conftest's)."""
        from tests.fixtures.memory_vault import memory_vault

        service, redis = memory_vault(monkeypatch)
        service.test_redis = redis
        return service
    
    @pytest.fixture
    def sample_credential_data(self):
        """Sample credential data for testing."""
        return {
            "api_key": "test-api-key-123",
            "secret": "test-secret-456",
            "metadata": {"created_at": "2024-12-19"}
        }

    def _store(self, vault_service, credential_id="test_credential", data=None, **overrides):
        kwargs = dict(
            credential_id=credential_id,
            credential_data=data or {"api_key": "test-key"},
            credential_type=CredentialType.API_KEY,
            scope=CredentialScope.PRINCIPAL,
            principal_id="test_principal",
            tenant_id="test_tenant",
            project_id="test_motet",
        )
        kwargs.update(overrides)
        return vault_service.store_credential(**kwargs)
    
    def test_store_credential_success(self, vault_service, sample_credential_data, _memory_vault_record):
        """A store writes the record (ciphertext and metadata) and leaves no Valkey copy behind."""
        assert self._store(vault_service, data=sample_credential_data) is True

        row = _memory_vault_record.rows[("test_tenant", "test_credential")]
        binding = row_binding(row.home, row.credential_id, row.metadata)
        assert vault_service.encryption.decrypt_credential(row.encrypted_data, binding) == sample_credential_data
        assert row.metadata["principal_id"] == "test_principal"
        assert row.metadata["scope"] == "principal"
        assert "security_level" not in row.metadata  # no row stores a classification, whatever a caller sends
        redis = vault_service.test_redis
        assert not redis.exists("test_tenant:vault:metadata:test_credential")
        assert not redis.exists("test_tenant:vault:credential:test_credential")
        assert redis.get("test_tenant:vault:gen:test_credential") == "1"
    
    def test_a_stored_level_is_ignored_on_read(self, vault_service, _memory_vault_record):
        """A row stored with a ``security_level`` field keeps it until entered again and still reads and lists."""
        assert self._store(vault_service) is True
        row = _memory_vault_record.rows[("test_tenant", "test_credential")]
        row.metadata["security_level"] = "secret"
        listed = vault_service.list_credentials(principal_id="test_principal", tenant_id="test_tenant")
        assert [c.credential_id for c in listed] == ["test_credential"]
        assert vault_service.retrieve_credential(CredentialAccessRequest(
            principal_id="test_principal", tenant_id="test_tenant", credential_key="test_credential")).success

    def test_retrieve_credential_success(self, vault_service):
        """Test successful credential retrieval."""
        self._store(vault_service)
        request = CredentialAccessRequest(
            principal_id="test_principal",
            tenant_id="test_tenant",
            project_id="test_motet",
            credential_key="test_credential"
        )
        
        response = vault_service.retrieve_credential(request)
        
        assert response.success is True
        assert response.credential_data == {"api_key": "test-key"}
        assert response.access_granted_at is not None
    
    def test_retrieve_credential_not_found(self, vault_service):
        """Test credential retrieval when credential doesn't exist."""
        request = CredentialAccessRequest(
            principal_id="test_principal",
            credential_key="nonexistent_credential"
        )
        
        response = vault_service.retrieve_credential(request)
        
        assert response.success is False
        assert "not found" in (response.error_message or "").lower()

    def test_retrieve_credential_unauthorized(self, vault_service):
        """Test credential retrieval when principal is unauthorized."""
        self._store(vault_service, principal_id="different_principal", tenant_id=None, project_id=None)
        request = CredentialAccessRequest(
            principal_id="unauthorized_principal",
            credential_key="test_credential"
        )
        
        response = vault_service.retrieve_credential(request)
        
        assert response.success is False
        assert "access denied" in (response.error_message or getattr(response, "error", "") or "").lower()
    
    def test_retrieve_credential_expired(self, vault_service):
        """A row whose expiry has passed is gone: the record serves live rows only."""
        self._store(vault_service, credential_id="expired_credential", tenant_id=None,
                    expires_at=datetime.utcnow() - timedelta(days=1))
        request = CredentialAccessRequest(
            principal_id="test_principal",
            credential_key="expired_credential"
        )
        
        response = vault_service.retrieve_credential(request)
        
        assert response.success is False
        assert "not found" in (response.error_message or "").lower()

    def test_a_cached_row_past_its_expiry_answers_expired(self, vault_service):
        """A Valkey copy still there after its expiry answers "expired", not the secret."""
        self._store(vault_service, credential_id="soon", tenant_id=None,
                    expires_at=datetime.utcnow() + timedelta(seconds=60))
        request = CredentialAccessRequest(principal_id="test_principal", credential_key="soon")
        assert vault_service.retrieve_credential(request).success is True  # filled into Valkey
        vault_service.test_redis.hset("motet:vault:metadata:soon", "expires_at",
                                      (datetime.utcnow() - timedelta(seconds=1)).isoformat())

        response = vault_service.retrieve_credential(request)

        assert response.success is False
        assert "expired" in (response.error_message or "").lower()
    
    def test_authorization_global_scope(self, vault_service):
        """Test authorization for global scope credentials."""
        request = CredentialAccessRequest(
            principal_id="any_principal",
            credential_key="global_credential"
        )
        
        metadata = {
            "scope": "global",
            "principal_id": "creator_principal"
        }
        
        result = vault_service._check_authorization(request, metadata)
        assert result is True
    
    def test_authorization_principal_scope(self, vault_service):
        """Test authorization for principal scope credentials."""
        # Authorized access
        request = CredentialAccessRequest(
            principal_id="test_principal",
            credential_key="principal_credential"
        )
        
        metadata = {
            "scope": "principal",
            "principal_id": "test_principal"
        }
        
        result = vault_service._check_authorization(request, metadata)
        assert result is True
        
        # Unauthorized access
        request.principal_id = "different_principal"
        result = vault_service._check_authorization(request, metadata)
        assert result is False
    
    def test_authorization_tenant_scope(self, vault_service):
        """Test authorization for tenant scope credentials."""
        # Authorized access
        request = CredentialAccessRequest(
            principal_id="test_principal",
            tenant_id="test_tenant",
            credential_key="tenant_credential"
        )
        
        metadata = {
            "scope": "tenant",
            "tenant_id": "test_tenant"
        }
        
        result = vault_service._check_authorization(request, metadata)
        assert result is True
        
        # Unauthorized access
        request.tenant_id = "different_tenant"
        result = vault_service._check_authorization(request, metadata)
        assert result is False
    
    def test_authorization_project_scope(self, vault_service):
        """Test authorization for project scope credentials."""
        # Authorized access
        request = CredentialAccessRequest(
            principal_id="test_principal",
            project_id="test_motet",
            credential_key="motet_credential"
        )
        
        metadata = {
            "scope": "project",
            "project_id": "test_motet"
        }
        
        result = vault_service._check_authorization(request, metadata)
        assert result is True
        
        # Unauthorized access
        request.project_id = "different_project"
        result = vault_service._check_authorization(request, metadata)
        assert result is False
    
    def test_list_credentials(self, vault_service, _memory_vault_record):
        """List takes the tenant's and the platform's rows from the record, read through Valkey; no read is counted."""
        self._store(vault_service, credential_id="cred1")
        self._store(vault_service, credential_id="cred2", credential_type=CredentialType.BEARER_TOKEN,
                    scope=CredentialScope.TENANT)
        self._store(vault_service, credential_id="other_tenants", tenant_id="other_tenant")
        vault_service.retrieve_credential(CredentialAccessRequest(
            principal_id="test_principal", tenant_id="test_tenant", credential_key="cred1",
        ))
        
        credentials = vault_service.list_credentials(
            principal_id="test_principal",
            tenant_id="test_tenant"
        )
        
        assert {c.credential_id for c in credentials} == {"cred1", "cred2"}
        by_id = {c.credential_id: c for c in credentials}
        assert not hasattr(by_id["cred1"], "access_count")
        assert not [key for key in vault_service.test_redis.scan_iter(match="*vault:access*")]
        assert _memory_vault_record.calls["list"] == 1

    def test_delete_credential_success(self, vault_service, _memory_vault_record):
        """A delete removes the record's row, then the Valkey copy and the locator."""
        self._store(vault_service)
        request = CredentialAccessRequest(principal_id="test_principal", tenant_id="test_tenant",
                                          credential_key="test_credential")
        assert vault_service.retrieve_credential(request).success  # Valkey now holds a copy
        redis = vault_service.test_redis
        redis.set("motet:vault:locate:test_credential", "test_tenant")
        assert redis.exists("test_tenant:vault:metadata:test_credential")

        result = vault_service.delete_credential(
            credential_id="test_credential",
            principal_id="test_principal",
            tenant_id="test_tenant",
        )

        assert result is True
        assert ("test_tenant", "test_credential") not in _memory_vault_record.rows
        for key in ("test_tenant:vault:metadata:test_credential", "test_tenant:vault:credential:test_credential",
                    "motet:vault:locate:test_credential"):
            assert not redis.exists(key), key
        assert vault_service.retrieve_credential(request).success is False

    def test_delete_of_a_platform_row_removes_it(self, vault_service, _memory_vault_record):
        """A hash tenant of "None" is no tenant: the ``motet`` row is the one deleted."""
        self._store(vault_service, credential_id="langfuse", principal_id="", tenant_id=None,
                    scope=CredentialScope.GLOBAL)
        assert ("motet", "langfuse") in _memory_vault_record.rows

        assert vault_service.delete_credential(credential_id="langfuse", principal_id="op") is True

        assert ("motet", "langfuse") not in _memory_vault_record.rows
        assert not any(key[0] == "None" for key in _memory_vault_record.rows)

    def test_delete_credential_unauthorized(self, vault_service, _memory_vault_record):
        """Test credential deletion when principal is unauthorized."""
        self._store(vault_service, principal_id="different_principal", tenant_id=None)
        
        result = vault_service.delete_credential(
            credential_id="test_credential",
            principal_id="test_principal"
        )
        
        assert result is False
        assert ("motet", "test_credential") in _memory_vault_record.rows

    def test_a_tenant_caller_resolves_one_home_without_the_locator(self, vault_service):
        redis = vault_service.test_redis
        redis.scan = Mock(side_effect=AssertionError("vault resolve must not SCAN"))
        redis.get = Mock(side_effect=AssertionError("a tenant caller never reads the locator"))
        assert vault_service._candidate_homes("oauth_tokens:google_workspace", tenant_id="motet-global") == [
            "motet-global"
        ]

    def test_a_tenantless_caller_follows_the_locator(self, vault_service):
        redis = vault_service.test_redis
        redis.set("motet:vault:locate:oauth_tokens:google_workspace", "acme")
        redis.scan = Mock(side_effect=AssertionError("vault resolve must not SCAN"))
        assert vault_service._candidate_homes("oauth_tokens:google_workspace") == ["acme", "motet"]

    def test_a_none_tenant_writes_to_the_platform_home(self, vault_service):
        assert vault_service._home_for("encryption:tenant:default", "None") == "motet"
        assert vault_service._home_for("encryption:tenant:default", "default") == "default"


class TestVaultClient:
    """Test the VaultClient class."""
    
    @pytest.fixture
    def vault_client(self, monkeypatch):
        """A vault client in a process that hears every vault change event (so it keeps reads)."""
        monkeypatch.setattr("motet.core.security.vault_cache_observer.hears_vault_changes", lambda tenant_id: True)
        with patch('motet.core.security.vault_client.DistributedVaultService') as mock_service:
            mock_svc = Mock()
            mock_svc.retrieve_credential = Mock(return_value=CredentialAccessResponse(
                success=True, credential_data={"api_key": "test-key"}, access_granted_at=datetime.utcnow()
            ))
            mock_service.return_value = mock_svc
            client = VaultClient()
            yield client
    
    @pytest.fixture
    def command_context(self):
        """Create a command context for testing."""
        return CommandContext(
            task_id="test_task",
            principal_id="test_principal",
            tenant_id="test_tenant",
            project_id="test_motet",
            conversation_id="test_conversation"
        )
    
    def test_get_credential_success(self, vault_client, command_context):
        """Test successful credential retrieval."""
        credential_data = {"api_key": "test-key"}
        
        with patch.object(vault_client.vault_service, 'retrieve_credential') as mock_retrieve:
            mock_retrieve.return_value = CredentialAccessResponse(
                success=True,
                credential_data=credential_data,
                access_granted_at=datetime.utcnow()
            )
            
            result = vault_client.get_credential(
                credential_key="test_credential",
                context=command_context
            )
            
            assert result == credential_data
            assert mock_retrieve.called
    
    def test_get_credential_cache_hit(self, vault_client, command_context):
        """Test credential retrieval from cache."""
        credential_data = {"api_key": "test-key"}
        
        # Store in cache first (key is scoped by tenant/project from the context)
        cache_key = vault_client._make_cache_key(
            command_context.principal_id,
            "test_credential",
            tenant_id=command_context.tenant_id,
            project_id=command_context.project_id,
        )
        vault_client._store_in_cache(cache_key, credential_data)
        
        result = vault_client.get_credential(
            credential_key="test_credential",
            context=command_context
        )
        
        assert result == credential_data
        # Should not call vault service
        assert not vault_client.vault_service.retrieve_credential.called
    
    def test_local_cache_does_not_leak_across_tenants(self, vault_client):
        """Same principal in two tenants must not share local cache entries."""
        ctx_a = CommandContext(task_id="t1", principal_id="admin", tenant_id="tenant_a")
        ctx_b = CommandContext(task_id="t2", principal_id="admin", tenant_id="tenant_b")

        vault_client.vault_service.retrieve_credential = Mock(
            return_value=CredentialAccessResponse(
                success=True, credential_data={"api_key": "TENANT-A-KEY"}
            )
        )
        got_a = vault_client.get_credential("openai_api_key", ctx_a)
        assert got_a == {"api_key": "TENANT-A-KEY"}

        # Tenant B within TTL: must go to the vault service, not the local cache
        vault_client.vault_service.retrieve_credential = Mock(
            return_value=CredentialAccessResponse(
                success=True, credential_data={"api_key": "TENANT-B-KEY"}
            )
        )
        got_b = vault_client.get_credential("openai_api_key", ctx_b)
        assert got_b == {"api_key": "TENANT-B-KEY"}
        assert vault_client.vault_service.retrieve_credential.called

        # Same tenant again is a local cache hit
        vault_client.vault_service.retrieve_credential = Mock(
            side_effect=AssertionError("should be served from local cache")
        )
        assert vault_client.get_credential("openai_api_key", ctx_a) == {
            "api_key": "TENANT-A-KEY"
        }

        # Eviction drops every tenant variant for the principal + key
        removed = vault_client.clear_cached_credential("admin", "openai_api_key")
        assert removed == 2

    def test_get_credential_retry_logic(self, vault_client, command_context):
        """Test retry logic for credential retrieval."""
        with patch.object(vault_client.vault_service, 'retrieve_credential') as mock_retrieve:
            with patch('motet.core.security.vault_client.worker_sleep') as mock_sleep:
                # First call fails, second succeeds
                mock_retrieve.side_effect = [
                    Exception("Network error"),
                    CredentialAccessResponse(
                        success=True,
                        credential_data={"api_key": "test-key"},
                        access_granted_at=datetime.utcnow()
                    )
                ]
                
                result = vault_client.get_credential(
                    credential_key="test_credential",
                    context=command_context
                )
                
                assert result == {"api_key": "test-key"}
                assert mock_retrieve.call_count == 2
                assert mock_sleep.called
    
    def test_get_bearer_token(self, vault_client, command_context):
        """Test bearer token retrieval."""
        credential_data = {"access_token": "test-bearer-token"}
        
        with patch.object(vault_client, 'get_credential') as mock_get:
            mock_get.return_value = credential_data
            
            result = vault_client.get_bearer_token("google_workspace", command_context)
            
            assert result == "test-bearer-token"
            mock_get.assert_called_with(
                credential_key="google_workspace_bearer_token",
                context=command_context,
                credential_type=CredentialType.BEARER_TOKEN
            )
    
    def test_get_api_key(self, vault_client, command_context):
        """Test API key retrieval."""
        credential_data = {"api_key": "test-api-key"}
        
        with patch.object(vault_client, 'get_credential') as mock_get:
            mock_get.return_value = credential_data
            
            result = vault_client.get_api_key("openai", command_context)
            
            assert result == "test-api-key"
            mock_get.assert_called_with(
                credential_key="openai_api_key",
                context=command_context,
                credential_type=CredentialType.API_KEY
            )
    
    def test_store_credential(self, vault_client, command_context):
        """Test credential storage."""
        credential_data = {"api_key": "test-key"}

        with patch.object(vault_client.vault_service, 'store_credential') as mock_store:
            mock_store.return_value = True

            result = vault_client.store_credential(
                credential_key="test_credential",
                credential_data=credential_data,
                context=command_context
            )

            assert result is True
            mock_store.assert_called()
    
    def test_clear_cache(self, vault_client):
        """Test cache clearing."""
        # Add some test data to cache (keys are (principal, tenant, project, credential_key))
        key1 = ("principal1", "tenant_a", "default", "cred1")
        key2 = ("principal2", "tenant_a", "default", "cred2")
        vault_client._local_cache[key1] = {"data": "test1"}
        vault_client._local_cache[key2] = {"data": "test2"}
        vault_client._cache_timestamps[key1] = 1234567890
        vault_client._cache_timestamps[key2] = 1234567890
        
        # Clear cache for specific principal
        vault_client.clear_cache("principal1")
        
        assert key1 not in vault_client._local_cache
        assert key2 in vault_client._local_cache
        
        # Clear entire cache
        vault_client.clear_cache()
        
        assert len(vault_client._local_cache) == 0
        assert len(vault_client._cache_timestamps) == 0
    
    def test_get_metrics(self, vault_client):
        """Test metrics collection."""
        # Add some test metrics
        vault_client._access_metrics = {
            "total_requests": 100,
            "cache_hits": 20,
            "vault_hits": 80,
            "vault_errors": 5
        }
        
        metrics = vault_client.get_metrics()
        
        assert metrics["total_requests"] == 100
        assert metrics["cache_hits"] == 20
        assert metrics["vault_hits"] == 80
        assert metrics["vault_errors"] == 5
        assert metrics["cache_hit_rate_percent"] == 20.0
        assert metrics["error_rate_percent"] == 5.0


class TestVaultMCPIntegration:
    """Test the VaultMCPIntegration class."""
    
    @pytest.fixture(autouse=True)
    def _servers(self, monkeypatch):
        """The platform's published servers: an OAuth one, an API-key one, and one with no ``auth``."""
        servers = {
            "google_workspace": {"auth": {"type": "oauth2", "vault_credential_key": "oauth:tokens:google_workspace",
                                          "env_var": "GOOGLE_BEARER_TOKEN"}},
            "github": {"auth": {"type": "api_key", "vault_credential_key": "github_personal_token",
                                "env_var": "GITHUB_PERSONAL_ACCESS_TOKEN"}},
            "gitlab": {"auth": {"type": "api_key", "credential_keys": ["gitlab_platform_token", "gitlab_oauth_token"]}},
            "weather": {},
        }
        monkeypatch.setattr("motet.core.bundles.mcp_installs.server_definitions",
                            lambda: {sid: {**server, "service_id": sid} for sid, server in servers.items()})

    @pytest.fixture
    def vault_mcp_integration(self):
        """Create a vault MCP integration instance for testing."""
        with patch('motet.core.security.vault_mcp_integration.get_vault_client') as mock_client:
            mock_vc = Mock()
            mock_vc.store_credential = Mock(return_value=True)
            mock_vc.get_credential = Mock(return_value={})
            mock_vc.clear_cache = Mock(return_value=None)
            mock_client.return_value = mock_vc
            integration = VaultMCPIntegration()
            yield integration
    
    @pytest.fixture
    def command_context(self):
        """Create a command context for testing."""
        return CommandContext(
            task_id="test_task",
            principal_id="test_principal",
            tenant_id="test_tenant",
            project_id="test_motet",
            conversation_id="test_conversation"
        )
    
    def test_a_servers_vault_keys_follow_from_its_auth(self, vault_mcp_integration):
        """OAuth: the user's tokens and the platform's client; an API key: the key it names; no auth: nothing."""
        google = vault_mcp_integration.credential_mapping("google_workspace")
        assert google.credential_keys == ["oauth:tokens:google_workspace", "oauth:client_credentials:google_workspace"]
        assert vault_mcp_integration.credential_mapping("github").credential_keys == ["github_personal_token"]
        # auth.credential_keys names them, in order
        assert vault_mcp_integration.credential_mapping("gitlab").credential_keys == [
            "gitlab_platform_token", "gitlab_oauth_token"]
        assert vault_mcp_integration.credential_mapping("weather") is None
        # No MCP server is handed a model provider key.
        assert vault_mcp_integration.credential_mapping("openai") is None
    
    def test_an_oauth_token_reaches_the_env_var_its_auth_names(self, vault_mcp_integration, command_context):
        """The user's tokens give auth.env_var from auth.token_field; the OAuth client gives the client id/secret."""
        def read(credential_key, **_kw):
            if credential_key.startswith("oauth:client_credentials:"):
                return {"client_id": "cid", "client_secret": "csecret"}
            return {"access_token": "test-access-token", "refresh_token": "test-refresh-token"}

        with patch.object(vault_mcp_integration.vault_client, 'get_credential', side_effect=read):
            env_vars = vault_mcp_integration.get_mcp_environment_variables("google_workspace", command_context)

        assert env_vars["GOOGLE_BEARER_TOKEN"] == "test-access-token"
        assert env_vars["GOOGLE_WORKSPACE_OAUTH_CLIENT_ID"] == "cid"
        assert env_vars["GOOGLE_WORKSPACE_OAUTH_CLIENT_SECRET"] == "csecret"
        assert "test-refresh-token" not in env_vars.values()

    def test_an_oauth_value_without_its_token_field_gives_no_env(self, vault_mcp_integration, command_context):
        """google_workspace reads ``access_token`` from the user's tokens: another field is not read."""
        with patch.object(vault_mcp_integration.vault_client, 'get_credential', return_value={"api_key": "x"}):
            env_vars = vault_mcp_integration.get_mcp_environment_variables("google_workspace", command_context)
        assert "GOOGLE_BEARER_TOKEN" not in env_vars
    
    def test_get_mcp_environment_variables_unknown_server(self, vault_mcp_integration, command_context):
        """Test MCP environment variable retrieval for unknown server."""
        env_vars = vault_mcp_integration.get_mcp_environment_variables(
            "unknown_server", command_context
        )
        
        assert env_vars == {}
    
    def test_store_mcp_credential(self, vault_mcp_integration, command_context):
        """Test storing MCP credential."""
        credential_data = {"api_key": "test-key"}
        
        with patch.object(vault_mcp_integration.vault_client, 'store_credential') as mock_store:
            mock_store.return_value = True
            
            result = vault_mcp_integration.store_mcp_credential(
                mcp_server_id="openai",
                credential_key="openai_api_key",
                credential_data=credential_data,
                context=command_context
            )
            
            assert result is True
            mock_store.assert_called()
    
    def test_get_supported_mcp_servers(self, vault_mcp_integration):
        """Test getting list of supported MCP servers."""
        servers = vault_mcp_integration.get_supported_mcp_servers()
        
        assert servers == ["github", "gitlab", "google_workspace"]  # weather names no credential
    
if __name__ == "__main__":
    pytest.main([__file__])
