"""
Tests for the Encryption Service (ADR-0056 Phase 1B)

Comprehensive test suite covering encryption/decryption, tenant isolation,
key management, and integration with RedisCommandDataManager.
"""

import pytest
import base64
from unittest.mock import Mock, patch
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from motet.core.security.encryption_service import (
    EncryptionService,
    EncryptionError,
    get_encryption_service
)
from motet.core.security.vault_service import (
    DistributedVaultService,
    CredentialType,
    CredentialScope,
    CredentialAccessRequest,
    CredentialAccessResponse
)


class DummyEncryptionService:
    def __init__(self):
        self.last_payload = None

    def encrypt(self, data, tenant_id=None):
        self.last_payload = data
        return {
            "encrypted_data": base64.b64encode(b"fake").decode("utf-8"),
            "iv": base64.b64encode(b"iv123").decode("utf-8"),
            "tenant_id": tenant_id,
            "encryption_version": "aes-256-gcm-v1"
        }

    def decrypt(self, encrypted_blob):
        return self.last_payload

    def wrap_key(self, dek, tenant_id: str):
        return {
            "wrapped_key": base64.b64encode(dek).decode("utf-8"),
            "iv": base64.b64encode(b"wrapiv123456").decode("utf-8"),
            "tenant_id": tenant_id,
            "encryption_version": "aes-256-gcm-v1"
        }

    def unwrap_key(self, wrapped_blob):
        wrapped_key = wrapped_blob.get("wrapped_key")
        if not wrapped_key:
            raise EncryptionError("Missing wrapped_key")
        return base64.b64decode(wrapped_key)

    def get_tenant_key(self, tenant_id: str) -> bytes:
        """A stable tenant key (what a term index key derives from)."""
        import hashlib

        return hashlib.sha256(f"kek:{tenant_id}".encode("utf-8")).digest()

class TestEncryptionService:
    """Test cases for EncryptionService."""
    
    @pytest.fixture
    def mock_vault_service(self):
        """Create a mock Vault service."""
        vault = Mock(spec=DistributedVaultService)
        vault.retrieve_credential = Mock()
        vault.store_credential = Mock(return_value=True)
        vault.credential_exists = Mock(return_value=False)
        return vault
    
    @pytest.fixture
    def encryption_service(self, mock_vault_service):
        """Create an EncryptionService instance with mock vault."""
        return EncryptionService(vault_service=mock_vault_service)
    
    def test_encryption_service_initialization(self, mock_vault_service):
        """Test encryption service initialization."""
        service = EncryptionService(vault_service=mock_vault_service)
        assert service.vault == mock_vault_service
        assert service._key_cache == {}
        assert service._system_principal_id == "system"
    
    def test_encryption_service_initialization_without_vault(self):
        """Test encryption service creates vault if not provided."""
        with patch('motet.core.security.encryption_service.DistributedVaultService') as mock_vault_class:
            mock_vault = Mock()
            mock_vault_class.return_value = mock_vault
            
            service = EncryptionService()
            assert service.vault == mock_vault
            mock_vault_class.assert_called_once()
    
    def test_get_tenant_key_new_tenant(self, encryption_service, mock_vault_service):
        """Test getting encryption key for a new tenant (generates new key)."""
        tenant_id = "tenant-123"
        
        # Mock vault to return no existing credential (new tenant)
        mock_vault_service.retrieve_credential.return_value = CredentialAccessResponse(
            success=False,
            error_message="Credential not found"
        )
        
        # Mock key generation
        with patch('motet.core.security.encryption_service.AESGCM.generate_key') as mock_generate:
            mock_key = b'\x01' * 32  # 32 bytes for AES-256
            mock_generate.return_value = mock_key
            
            key = encryption_service.get_tenant_key(tenant_id)
            
            # Verify key is correct length
            assert len(key) == 32
            assert key == mock_key
            
            # Verify vault was called to store the new key
            mock_vault_service.store_credential.assert_called_once()
            call_args = mock_vault_service.store_credential.call_args
            assert call_args[1]['credential_id'] == f"encryption:tenant:{tenant_id}"
            assert call_args[1]['credential_type'] == CredentialType.CUSTOM
            assert call_args[1]['scope'] == CredentialScope.GLOBAL
            assert 'security_level' not in call_args[1]
            assert call_args[1]['principal_id'] == "system"
            assert call_args[1]['tenant_id'] == tenant_id
            
            # Verify key is cached
            assert tenant_id in encryption_service._key_cache
            assert encryption_service._key_cache[tenant_id][0].key == key
    
    def test_get_tenant_key_existing_tenant(self, encryption_service, mock_vault_service):
        """Test getting encryption key for existing tenant (retrieves from vault)."""
        tenant_id = "tenant-456"
        key_b64 = base64.b64encode(b'\x02' * 32).decode('utf-8')
        
        # Mock vault to return existing credential
        mock_vault_service.retrieve_credential.return_value = CredentialAccessResponse(
            success=True,
            credential_data={"key": key_b64}
        )
        
        key = encryption_service.get_tenant_key(tenant_id)
        
        # Verify key is correct
        assert len(key) == 32
        assert key == b'\x02' * 32
        
        # Verify vault was called to retrieve the key
        mock_vault_service.retrieve_credential.assert_called_once()
        call_args = mock_vault_service.retrieve_credential.call_args
        assert isinstance(call_args[0][0], CredentialAccessRequest)
        assert call_args[0][0].credential_key == f"encryption:tenant:{tenant_id}"
        assert call_args[0][0].tenant_id == tenant_id
        
        # Verify key is cached
        assert tenant_id in encryption_service._key_cache
        
        # Verify vault.store_credential was NOT called (key already exists)
        mock_vault_service.store_credential.assert_not_called()

    def test_get_tenant_key_refuses_generate_when_its_row_exists(self):
        """Retrieve miss plus an existing KEK row must not mint a second KEK."""
        tenant_id = "acme"
        vault = Mock()
        vault.retrieve_credential.return_value = CredentialAccessResponse(
            success=False,
            error_message="Credential not found",
        )
        vault.store_credential.return_value = True
        vault.sync_redis_client.exists.side_effect = (
            lambda key: 1 if key == "acme:vault:metadata:encryption:tenant:acme" else 0
        )
        service = EncryptionService(vault_service=vault)

        with pytest.raises(EncryptionError, match="could not be retrieved"):
            service.get_tenant_key(tenant_id)

        vault.store_credential.assert_not_called()
        assert tenant_id not in service._key_cache

    def test_unwrap_key_opens_a_dek_wrapped_under_a_kept_version(self):
        """After a rotation, unwrap opens a DEK wrapped under the version the current row keeps, by fingerprint."""
        from motet.core.security.tenant_key_versions import KeyRow, fingerprint

        tenant_id = "tenant-rotated"
        old_kek = AESGCM.generate_key(bit_length=256)
        new_kek = AESGCM.generate_key(bit_length=256)
        dek = AESGCM.generate_key(bit_length=256)

        old_vault = Mock()
        old_vault.retrieve_credential.return_value = CredentialAccessResponse(
            success=True,
            credential_data={"key": base64.b64encode(old_kek).decode("utf-8")},
        )
        wrapped = EncryptionService(vault_service=old_vault).wrap_key(dek, tenant_id)
        assert wrapped["kek_id"] == f"encryption:tenant:{tenant_id}"

        current = KeyRow(key=new_kek, version=2, derivation_version=1, versions={1: fingerprint(old_kek)})
        asked = []

        def retrieve(request):
            asked.append(request.credential_key)
            if request.credential_key == f"encryption:tenant:{tenant_id}:v1":
                return CredentialAccessResponse(
                    success=True, credential_data={"key": base64.b64encode(old_kek).decode("utf-8"), "version": 1})
            return CredentialAccessResponse(success=True, credential_data=current.to_data())

        new_vault = Mock()
        new_vault.retrieve_credential.side_effect = retrieve
        service = EncryptionService(vault_service=new_vault)
        assert service.unwrap_key(wrapped) == dek
        # The fingerprint named version 1: the current key was never tried, version 1 read once.
        assert asked == [f"encryption:tenant:{tenant_id}", f"encryption:tenant:{tenant_id}:v1"]
        assert service.unwrap_key(service.wrap_key(dek, tenant_id)) == dek  # new wraps are under version 2

    def test_a_kept_version_whose_key_is_not_the_recorded_one_is_refused(self):
        from motet.core.security.tenant_key_versions import KeyRow, fingerprint

        tenant_id = "tenant-swapped"
        recorded, swapped = AESGCM.generate_key(bit_length=256), AESGCM.generate_key(bit_length=256)
        current = KeyRow(key=AESGCM.generate_key(bit_length=256), version=2, versions={1: fingerprint(recorded)})

        def retrieve(request):
            if request.credential_key.endswith(":v1"):
                return CredentialAccessResponse(
                    success=True, credential_data={"key": base64.b64encode(swapped).decode("utf-8")})
            return CredentialAccessResponse(success=True, credential_data=current.to_data())

        vault = Mock()
        vault.retrieve_credential.side_effect = retrieve
        with pytest.raises(EncryptionError, match="does not hold the key"):
            EncryptionService(vault_service=vault).version_key(tenant_id, 1)

    def test_a_row_is_read_again_past_the_cache_bound(self, monkeypatch):
        """A process sees another process's rotation within the bound (MOTET_TENANT_KEY_CACHE_SECONDS)."""
        from motet.core.security import encryption_service as es

        clock = [1000.0]
        monkeypatch.setattr(es.time, "monotonic", lambda: clock[0])
        monkeypatch.setenv("MOTET_TENANT_KEY_CACHE_SECONDS", "60")
        keys = [b"\x01" * 32, b"\x02" * 32]
        vault = Mock()
        vault.retrieve_credential.side_effect = lambda request: CredentialAccessResponse(
            success=True, credential_data={"key": base64.b64encode(keys[0]).decode("utf-8")})
        service = EncryptionService(vault_service=vault)
        assert service.get_tenant_key("acme") == keys[0]
        keys.pop(0)
        clock[0] += 59
        assert service.get_tenant_key("acme") == b"\x01" * 32  # inside the bound: cached
        clock[0] += 2
        assert service.get_tenant_key("acme") == keys[0]  # past it: read again
        assert vault.retrieve_credential.call_count == 2

    def test_the_derivation_key_is_the_derivation_versions(self):
        from motet.core.security.tenant_key_versions import KeyRow, fingerprint

        old, new = AESGCM.generate_key(bit_length=256), AESGCM.generate_key(bit_length=256)
        routine = KeyRow(key=new, version=2, derivation_version=1, versions={1: fingerprint(old)})
        rows = {"encryption:tenant:acme": routine.to_data(),
                "encryption:tenant:acme:v1": {"key": base64.b64encode(old).decode("utf-8"), "version": 1}}
        vault = Mock()
        vault.retrieve_credential.side_effect = lambda request: CredentialAccessResponse(
            success=True, credential_data=rows[request.credential_key])
        service = EncryptionService(vault_service=vault)
        assert service.derivation_key("acme") == (1, old)  # a routine rotation leaves search where it was
        rows["encryption:tenant:acme"] = KeyRow(key=new, version=2, derivation_version=2,
                                                versions={1: fingerprint(old)}, rekey_from=1).to_data()
        service.clear_key_cache("acme")
        assert service.derivation_key("acme") == (2, new)  # an emergency one moves it

    def test_get_tenant_key_caching(self, encryption_service, mock_vault_service):
        """Test that tenant keys are cached after first retrieval."""
        tenant_id = "tenant-789"
        key_b64 = base64.b64encode(b'\x03' * 32).decode('utf-8')
        
        # Mock vault to return existing credential
        mock_vault_service.retrieve_credential.return_value = CredentialAccessResponse(
            success=True,
            credential_data={"key": key_b64}
        )
        
        # First call - should hit vault
        key1 = encryption_service.get_tenant_key(tenant_id)
        assert mock_vault_service.retrieve_credential.call_count == 1
        
        # Second call - should use cache
        key2 = encryption_service.get_tenant_key(tenant_id)
        assert mock_vault_service.retrieve_credential.call_count == 1  # No additional call
        assert key1 == key2
    
    def test_get_tenant_key_invalid_key_length(self, encryption_service, mock_vault_service):
        """Test error handling for invalid key length from vault."""
        tenant_id = "tenant-invalid"
        key_b64 = base64.b64encode(b'\x04' * 16).decode('utf-8')  # Wrong length (16 bytes)
        
        # Mock vault to return invalid key length
        mock_vault_service.retrieve_credential.return_value = CredentialAccessResponse(
            success=True,
            credential_data={"key": key_b64}
        )
        
        with pytest.raises(EncryptionError, match="holds 16 bytes"):
            encryption_service.get_tenant_key(tenant_id)
    
    def test_get_tenant_key_missing_key_field(self, encryption_service, mock_vault_service):
        """Test error handling for missing 'key' field in vault response."""
        tenant_id = "tenant-missing-key"
        
        # Mock vault to return credential without 'key' field
        mock_vault_service.retrieve_credential.return_value = CredentialAccessResponse(
            success=True,
            credential_data={"other_field": "value"}  # Missing 'key'
        )
        
        with pytest.raises(EncryptionError, match="has no 'key' field"):
            encryption_service.get_tenant_key(tenant_id)
    
    def test_clear_key_cache(self, encryption_service, mock_vault_service):
        """Test clearing key cache."""
        tenant_id = "tenant-cache"
        key_b64 = base64.b64encode(b'\x05' * 32).decode('utf-8')
        
        # Mock vault
        mock_vault_service.retrieve_credential.return_value = CredentialAccessResponse(
            success=True,
            credential_data={"key": key_b64}
        )
        
        # Get key (populates cache)
        encryption_service.get_tenant_key(tenant_id)
        assert tenant_id in encryption_service._key_cache
        
        # Clear cache for specific tenant
        encryption_service.clear_key_cache(tenant_id)
        assert tenant_id not in encryption_service._key_cache
        
        # Clear all caches
        encryption_service.get_tenant_key(tenant_id)  # Repopulate
        encryption_service.clear_key_cache()
        assert len(encryption_service._key_cache) == 0
    
    def test_get_encryption_service_singleton(self, mock_vault_service):
        """Test that get_encryption_service returns singleton instance."""
        with patch('motet.core.security.encryption_service._encryption_service', None):
            service1 = get_encryption_service(mock_vault_service)
            service2 = get_encryption_service()
            
            # Should return same instance
            assert service1 is service2


class TestEncryptionServiceIntegration:
    """Integration tests for EncryptionService with RedisCommandDataManager."""
    
    @pytest.fixture
    def mock_vault_service(self):
        """Create a mock Vault service."""
        vault = Mock(spec=DistributedVaultService)
        vault.retrieve_credential = Mock()
        vault.store_credential = Mock(return_value=True)
        return vault
    
    @pytest.fixture
    def mock_redis(self):
        """Create a mock Redis client."""
        redis_mock = Mock()
        redis_mock.setex = Mock()
        redis_mock.get = Mock()
        return redis_mock
    
    def test_redis_command_data_manager_with_encryption(self, mock_redis, mock_vault_service):
        """Test RedisCommandDataManager with encryption enabled."""
        from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager
        
        # Create manager with encryption enabled
        manager = RedisCommandDataManager(
            redis_client=mock_redis,
            ttl_seconds=3600,
            enable_encryption=True
        )
        
        # Mock encryption service
        with patch('motet.core.security.encryption_service.get_encryption_service') as mock_get_service:
            encryption_service = DummyEncryptionService()
            mock_get_service.return_value = encryption_service
            manager._encryption_service = encryption_service
            
            # Test data
            command_id = "test-command-encrypted"
            tenant_id = "tenant-integration"
            test_data = {
                "messages": [{"role": "user", "content": "Hello"}],
                "api_key": "sk-secret-123"
            }
            
            import msgpack
            redis_key = manager.store_command_data(
                command_id=command_id,
                data=test_data,
                tenant_id=tenant_id,
                project_id="test-project"
            )
            # Verify Redis was called
            assert mock_redis.setex.called
            
            # Get stored data from Redis mock (setex(key, ttl, value))
            # Call args: (key, ttl, value) or kwargs
            call_args_list = mock_redis.setex.call_args
            if call_args_list[0]:  # Positional args
                stored_data = call_args_list[0][2]  # Third argument is the value
            else:  # Keyword args
                stored_data = call_args_list[1]['value']
            
            # Deserialize to check structure
            storage_data = msgpack.unpackb(stored_data, raw=False)
            
            # Verify data is encrypted
            assert storage_data.get("encrypted") is True
            assert "encryption" in storage_data
            assert "dek" in storage_data
            assert "metadata" in storage_data
            
            # Mock Redis get to return stored data
            mock_redis.get.return_value = stored_data
            
            # Retrieve and decrypt
            retrieved_data = manager.retrieve_command_data(redis_key, tenant_id=tenant_id, project_id="test-project")
            
            # Verify decrypted data matches original
            assert retrieved_data == test_data
    
    def test_redis_command_data_manager_backward_compatibility(self, mock_redis):
        """Test RedisCommandDataManager handles plaintext data (backward compatibility)."""
        from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager
        
        # Create manager
        manager = RedisCommandDataManager(
            redis_client=mock_redis,
            ttl_seconds=3600,
            enable_encryption=False  # Encryption disabled
        )
        
        # Test data
        command_id = "test-command-plaintext"
        test_data = {"test": "data"}
        
        # Store plaintext data
        redis_key = manager.store_command_data(
            command_id=command_id,
            data=test_data
        )
        
        # Get stored data (setex(key, ttl, value))
        call_args_list = mock_redis.setex.call_args
        if call_args_list[0]:  # Positional args
            stored_data = call_args_list[0][2]  # Third argument is the value
        else:  # Keyword args
            stored_data = call_args_list[1]['value']
        import msgpack
        storage_data = msgpack.unpackb(stored_data, raw=False)
        
        # Verify data is plaintext
        assert storage_data.get("encrypted") is False
        assert "data" in storage_data
        
        # Mock Redis get to return stored data
        mock_redis.get.return_value = stored_data
        
        # Retrieve plaintext data
        # Encryption off: no AAD, so no tenant or project is bound.
        retrieved_data = manager.retrieve_command_data(redis_key, tenant_id=None, project_id=None)
        
        # Verify data matches
        assert retrieved_data == test_data


class TestEncryptionServiceWithDistributedCommand:
    """Integration tests for EncryptionService with DistributedCommand."""
    
    @pytest.fixture
    def mock_vault_service(self):
        """Create a mock Vault service."""
        vault = Mock(spec=DistributedVaultService)
        vault.retrieve_credential = Mock()
        vault.store_credential = Mock(return_value=True)
        return vault
    
    @pytest.fixture
    def mock_redis(self):
        """Create a mock Redis client."""
        redis_mock = Mock()
        redis_mock.setex = Mock()
        redis_mock.get = Mock()
        return redis_mock
    
    def test_distributed_command_passes_tenant_id(self, mock_redis, mock_vault_service):
        """Test that DistributedCommand passes tenant_id to RedisCommandDataManager."""
        from motet.core.commands.distributed import (
            DistributedCommand, DistributedCommandContext
        )
        from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager
        
        # Create manager with encryption enabled
        manager = RedisCommandDataManager(
            redis_client=mock_redis,
            ttl_seconds=3600,
            enable_encryption=True
        )
        
        # Mock encryption service
        with patch('motet.core.security.encryption_service.get_encryption_service') as mock_get_service:
            encryption_service = DummyEncryptionService()
            mock_get_service.return_value = encryption_service
            manager._encryption_service = encryption_service
            
            # Mock get_redis_command_data_manager to return our manager
            with patch('motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager') as mock_get_manager:
                mock_get_manager.return_value = manager

                # Create a test command with tenant_id
                class TestCommand(DistributedCommand):
                    def _get_default_timeout(self):
                        return 60
                    
                    def _setup_command_specifics(self):
                        pass
                    
                    @classmethod
                    def _get_data_class(cls):
                        return None
                    
                    def get_command_type(self):
                        return "test"
                    
                    async def _do_execute(self, worker_context):
                        return {"result": "success"}
                    
                # Create command with tenant_id in context
                context = DistributedCommandContext(
                    task_id="test-task",
                    conversation_id="test-conv",
                    tenant_id="test-tenant-123"
                )
                
                command = TestCommand("test-task", {"test": "data"})
                command.distributed_context = context
                command.command_id = "test-command-id"
                
                # Store command data (should pass tenant_id)
                command._store_command_data_in_redis({"test": "data"})
                
                # Verify store_command_data was called with tenant_id
                assert mock_redis.setex.called
                
                # Verify the stored data is encrypted (check structure)
                # setex(key, ttl, value) - value is third positional arg
                call_args_list = mock_redis.setex.call_args
                if call_args_list[0]:  # Positional args
                    stored_data = call_args_list[0][2]  # Third argument is the value
                else:  # Keyword args
                    stored_data = call_args_list[1]['value']
                import msgpack
                storage_data = msgpack.unpackb(stored_data, raw=False)
                
                # Should be encrypted since tenant_id was provided
                assert storage_data.get("encrypted") is True
                assert "encryption" in storage_data
                assert "dek" in storage_data

