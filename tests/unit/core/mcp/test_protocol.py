"""
Motet - MCP Protocol Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Pins the MCP protocol definitions: stream-type, visibility, and lifecycle
    enums; the Pydantic message models for requests, responses, logs
    and events; instance-key generation and parsing per visibility and
    lifecycle; physical stream naming ({tenant}:mcp:{manager}:mcp-... with
    GLOBAL unprefixed) and its parse / logical-bus / scan-pattern helpers;
    visibility and lifecycle resolution; and instance-spec validation.
    Stream names carry the tenant ACL glob and the encryption AAD, so their
    shape is a contract.

Dependencies:
    - motet.core.mcp.protocol: enums, message models, key and stream helpers
    - motet.core.security.aad_helpers.compute_mcp_stream_aad: the AAD binds
      the logical bus name, not the tenant-prefixed physical key

Usage:
    pytest tests/unit/core/mcp/test_protocol.py -q

Notes:
    - No Redis: every test is pure construction and parsing.
    - Every generated instance key infers back to its visibility and lifecycle.
    - parse_stream_name accepts a bare logical body (mcp-{service}-{visibility}-...),
      mcp:{manager}:mcp-..., and {tenant}:mcp:{manager}:mcp-...; a
      {manager}:mcp-... key without the mcp: family segment is rejected.
"""

import pytest
import json

from motet.core.mcp.protocol import (
    infer_scope_from_instance_key,
    StreamType, Visibility, LifecycleDuration, StateModel, CredentialScope,
    MCPRequestMessage, 
    MCPResponseMessage, MCPEventMessage,
    generate_stream_name, parse_stream_name, generate_instance_key,
    logical_mcp_bus_name, logical_mcp_stream_name, routing_prefix_from_stream_name,
    mcp_io_stream_scan_patterns,
    parse_instance_key, resolve_visibility_and_lifecycle, validate_instance_spec
)


class TestStreamTypes:
    """Test stream type enumeration."""
    
    def test_stream_type_values(self):
        """Validate stream type enum values match ADR specification."""
        assert StreamType.REQUESTS == "requests"
        assert StreamType.RESPONSES == "responses"
        assert StreamType.NOTIFICATIONS == "notifications"
        assert StreamType.EVENTS == "events"


class TestVisibilityAndLifecycle:
    """Test visibility and lifecycle duration enumerations (ADR-0058)."""
    
    def test_visibility_values(self):
        """Validate visibility enum values."""
        assert Visibility.PROJECT == "project"
        assert Visibility.GLOBAL == "global"
        assert Visibility.TENANT == "tenant"
        assert Visibility.USER == "user"
    
    def test_lifecycle_duration_values(self):
        """Validate lifecycle duration enum values."""
        assert LifecycleDuration.PERMANENT == "permanent"
        assert LifecycleDuration.SESSION == "session"
        assert LifecycleDuration.CONVERSATION == "conversation"
        assert LifecycleDuration.TASK == "task"
        assert LifecycleDuration.IDLE_TIMEOUT == "idle_timeout"


class TestMessageFormats:
    """Test message format validation and serialization (ADR-0058)."""
    
    def test_mcp_request_message_creation(self):
        """Test MCPRequestMessage creation and validation."""
        instance_key = "playwright:default:production:user-123:conversation:conv-abc123"
        request_msg = MCPRequestMessage(
            service_id="playwright",
            instance_key=instance_key,
            worker_id="worker-abc",
            timeout_ms=30000,
            jsonrpc_request={
                "jsonrpc": "2.0",
                "id": "req-123",
                "method": "tools/call",
                "params": {
                    "name": "screenshot",
                    "arguments": {"url": "https://example.com"}
                }
            }
        )
        
        assert request_msg.service_id == "playwright"
        assert request_msg.instance_key == instance_key
        assert request_msg.worker_id == "worker-abc"
        assert request_msg.timeout_ms == 30000
        assert request_msg.stream_type == StreamType.REQUESTS
        assert request_msg.jsonrpc_request["method"] == "tools/call"
        assert request_msg.id is not None
        assert request_msg.timestamp > 0
    
    def test_mcp_response_message_creation(self):
        """Test MCPResponseMessage creation and validation."""
        instance_key = "playwright:default:production:user-123:conversation:conv-abc123"
        response_msg = MCPResponseMessage(
            service_id="playwright",
            instance_key=instance_key,
            request_id="req-123",
            processing_time_ms=1250,
            jsonrpc_response={
                "jsonrpc": "2.0",
                "id": "req-123",
                "result": {
                    "content": [{"type": "text", "text": "Screenshot saved"}]
                }
            }
        )
        
        assert response_msg.service_id == "playwright"
        assert response_msg.request_id == "req-123"
        assert response_msg.processing_time_ms == 1250
        assert response_msg.stream_type == StreamType.RESPONSES
        assert "result" in response_msg.jsonrpc_response
    
    def test_mcp_event_message_creation(self):
        """Test MCPEventMessage creation and validation."""
        instance_key = "playwright:default:production:user-123:conversation:conv-abc123"
        event_msg = MCPEventMessage(
            service_id="playwright",
            instance_key=instance_key,
            event_type="started",
            event_data={"process_pid": 12345}
        )
        
        assert event_msg.service_id == "playwright"
        assert event_msg.event_type == "started"
        assert event_msg.event_data["process_pid"] == 12345
        assert event_msg.stream_type == StreamType.EVENTS
    
    def test_message_serialization(self):
        """Test message JSON serialization and deserialization."""
        instance_key = "playwright:default:production:user-123:conversation:conv-abc123"
        request_msg = MCPRequestMessage(
            service_id="playwright",
            instance_key=instance_key,
            jsonrpc_request={"jsonrpc": "2.0", "id": "req-123", "method": "tools/call"}
        )
        
        # Serialize to JSON
        json_str = request_msg.model_dump_json()
        assert isinstance(json_str, str)
        
        # Parse JSON
        json_data = json.loads(json_str)
        assert json_data["service_id"] == "playwright"
        assert json_data["instance_key"] == instance_key
        assert json_data["stream_type"] == "requests"
        
        # Deserialize back to object
        reconstructed = MCPRequestMessage(**json_data)
        assert reconstructed.service_id == request_msg.service_id
        assert reconstructed.instance_key == request_msg.instance_key


class TestInstanceKeyGeneration:
    """Test instance key generation (ADR-0058)."""
    
    def test_global_visibility_instance_key(self):
        """Test instance key generation for GLOBAL visibility."""
        key = generate_instance_key(
            service_id="weather",
            visibility=Visibility.GLOBAL,
            lifecycle_duration=LifecycleDuration.PERMANENT,
            project_id="default"
        )
        assert key == "weather:global"
    
    def test_tenant_visibility_instance_key(self):
        """Test instance key generation for TENANT visibility."""
        key = generate_instance_key(
            service_id="weather",
            visibility=Visibility.TENANT,
            lifecycle_duration=LifecycleDuration.PERMANENT,
            project_id="default",
            tenant_id="acme-corp"
        )
        assert key == "weather:acme-corp"
    
    def test_project_visibility_instance_key(self):
        """Test instance key generation for PROJECT visibility."""
        key = generate_instance_key(
            service_id="weather",
            visibility=Visibility.PROJECT,
            lifecycle_duration=LifecycleDuration.PERMANENT,
            project_id="production",
            tenant_id="acme-corp"
        )
        assert key == "weather:acme-corp:production"
    
    def test_user_visibility_instance_key(self):
        """Test instance key generation for USER visibility."""
        key = generate_instance_key(
            service_id="google_workspace",
            visibility=Visibility.USER,
            lifecycle_duration=LifecycleDuration.PERMANENT,
            project_id="production",
            tenant_id="acme-corp",
            principal_id="user-123"
        )
        assert key == "google_workspace:acme-corp:production:user-123"
    
    def test_conversation_lifecycle_instance_key(self):
        """Test instance key generation with CONVERSATION lifecycle."""
        key = generate_instance_key(
            service_id="playwright",
            visibility=Visibility.USER,
            lifecycle_duration=LifecycleDuration.CONVERSATION,
            project_id="production",
            tenant_id="acme-corp",
            principal_id="user-123",
            conversation_id="conv-abc123"
        )
        assert key == "playwright:acme-corp:production:user-123:conversation:conv-abc123"
    
    def test_task_lifecycle_instance_key(self):
        """Test instance key generation with TASK lifecycle."""
        key = generate_instance_key(
            service_id="playwright",
            visibility=Visibility.USER,
            lifecycle_duration=LifecycleDuration.TASK,
            project_id="production",
            tenant_id="acme-corp",
            principal_id="user-123",
            task_id="task-xyz789"
        )
        assert key == "playwright:acme-corp:production:user-123:task:task-xyz789"
    
    def test_session_lifecycle_instance_key(self):
        """Test instance key generation with SESSION lifecycle."""
        key = generate_instance_key(
            service_id="playwright",
            visibility=Visibility.USER,
            lifecycle_duration=LifecycleDuration.SESSION,
            project_id="production",
            tenant_id="acme-corp",
            principal_id="user-123",
            session_id="session-456"
        )
        assert key == "playwright:acme-corp:production:user-123:session:session-456"
    
    def test_instance_key_validation_errors(self):
        """Test instance key generation raises errors for invalid inputs."""
        # Missing tenant_id for PROJECT visibility
        with pytest.raises(ValueError, match="requires tenant_id"):
            generate_instance_key(
                service_id="weather",
                visibility=Visibility.PROJECT,
                lifecycle_duration=LifecycleDuration.PERMANENT,
                project_id="production"
            )
        
        # Missing tenant_id and principal_id for USER visibility
        with pytest.raises(ValueError, match="requires tenant_id and principal_id"):
            generate_instance_key(
                service_id="google_workspace",
                visibility=Visibility.USER,
                lifecycle_duration=LifecycleDuration.PERMANENT,
                project_id="production"
            )
        
        # Missing conversation_id for CONVERSATION lifecycle
        with pytest.raises(ValueError, match="requires conversation_id"):
            generate_instance_key(
                service_id="playwright",
                visibility=Visibility.USER,
                lifecycle_duration=LifecycleDuration.CONVERSATION,
                project_id="production",
                tenant_id="acme-corp",
                principal_id="user-123"
            )


class TestInstanceKeyParsing:
    """Test instance key parsing (ADR-0058). API: parse_instance_key(service_id, visibility, instance_key)."""
    
    def test_parse_global_instance_key(self):
        """Test parsing GLOBAL visibility instance key."""
        parsed = parse_instance_key("weather", Visibility.GLOBAL, "weather:global")
        assert parsed["tenant_id"] is None
        assert parsed["project_id"] is None
        assert parsed["principal_id"] is None
    
    def test_parse_tenant_instance_key(self):
        """Test parsing TENANT visibility instance key."""
        parsed = parse_instance_key("weather", Visibility.TENANT, "weather:acme-corp")
        assert parsed["tenant_id"] == "acme-corp"
        assert parsed["project_id"] is None
        assert parsed["principal_id"] is None
    
    def test_parse_project_instance_key(self):
        """Test parsing PROJECT visibility instance key."""
        parsed = parse_instance_key("weather", Visibility.PROJECT, "weather:acme-corp:production")
        assert parsed["tenant_id"] == "acme-corp"
        assert parsed["project_id"] == "production"
        assert parsed["principal_id"] is None
    
    def test_parse_user_instance_key(self):
        """Test parsing USER visibility instance key."""
        parsed = parse_instance_key("google_workspace", Visibility.USER, "google_workspace:acme-corp:production:user-123")
        assert parsed["tenant_id"] == "acme-corp"
        assert parsed["project_id"] == "production"
        assert parsed["principal_id"] == "user-123"
    
    def test_parse_conversation_lifecycle_key(self):
        """Test parsing instance key with CONVERSATION lifecycle suffix."""
        parsed = parse_instance_key("playwright", Visibility.USER, "playwright:acme-corp:production:user-123:conversation:conv-abc123")
        assert parsed["tenant_id"] == "acme-corp"
        assert parsed["project_id"] == "production"
        assert parsed["principal_id"] == "user-123"
        assert parsed["conversation_id"] == "conv-abc123"


class TestStreamNaming:
    """Test stream naming conventions (ADR-0058 / issue #235)."""
    
    def test_generate_stream_name_global(self):
        """GLOBAL takes the tenant of the bus it runs on."""
        instance_key = "weather:global"
        stream_name = generate_stream_name(
            "weather", Visibility.GLOBAL, instance_key, StreamType.REQUESTS, bus_tenant_id="acme"
        )
        assert stream_name == "acme:mcp:mcp-weather-global-global-requests"

    def test_generate_stream_name_global_with_manager(self, monkeypatch):
        """GLOBAL + routing prefix: this process's bus tenant, then the prefix."""
        monkeypatch.setattr("motet.core.mcp.server_config.mcp_bus_tenant", lambda: "acme")
        stream_name = generate_stream_name(
            "weather",
            Visibility.GLOBAL,
            "weather:global",
            StreamType.REQUESTS,
            routing_prefix="mcp-local-default",
        )
        assert stream_name == "acme:mcp:mcp-local-default:mcp-weather-global-global-requests"

    def test_a_discovery_stream_is_on_the_bus_tenant_under_discovery(self):
        """The discovery identity stays in the instance key; the key's tenant is the bus's."""
        stream_name = generate_stream_name(
            "weather", Visibility.TENANT, "weather:discovery-tenant", StreamType.REQUESTS,
            routing_prefix="mcp-local-acme", bus_tenant_id="acme",
        )
        assert stream_name == "acme:discovery:mcp:mcp-local-acme:mcp-weather-tenant-discovery-tenant-requests"
        parsed = parse_stream_name(stream_name)
        assert parsed["tenant_id"] == "acme" and parsed["routing_prefix"] == "mcp-local-acme"
        assert logical_mcp_bus_name(stream_name) == "mcp-local-acme:mcp-weather-tenant-discovery-tenant-requests"
    
    def test_generate_stream_name_tenant(self):
        """TENANT streams get a leading tenant segment."""
        instance_key = "weather:acme-corp"
        stream_name = generate_stream_name(
            "weather", Visibility.TENANT, instance_key, StreamType.RESPONSES
        )
        assert stream_name == "acme-corp:mcp:mcp-weather-tenant-acme-corp-responses"
    
    def test_generate_stream_name_project(self):
        """PROJECT streams are tenant-prefixed."""
        instance_key = "weather:acme-corp:production"
        stream_name = generate_stream_name(
            "weather", Visibility.PROJECT, instance_key, StreamType.REQUESTS
        )
        assert stream_name == "acme-corp:mcp:mcp-weather-project-acme-corp:production-requests"
    
    def test_generate_stream_name_user(self):
        """USER streams are tenant-prefixed."""
        instance_key = "google_workspace:acme-corp:production:user-123"
        stream_name = generate_stream_name(
            "google_workspace", Visibility.USER, instance_key, StreamType.REQUESTS
        )
        assert stream_name == (
            "acme-corp:mcp:mcp-google_workspace-user-acme-corp:production:user-123-requests"
        )
    
    def test_generate_stream_name_with_lifecycle(self):
        """Lifecycle suffix stays in the logical body."""
        instance_key = "playwright:acme-corp:production:user-123:conversation:conv-abc123"
        stream_name = generate_stream_name(
            "playwright", Visibility.USER, instance_key, StreamType.RESPONSES
        )
        assert stream_name == (
            "acme-corp:mcp:mcp-playwright-user-acme-corp:production:user-123"
            ":conversation:conv-abc123-responses"
        )
    
    def test_generate_stream_name_with_routing_prefix(self):
        """Physical key is {tid}:mcp:{manager}:mcp-… — family then manager."""
        instance_key = "weather:acme-corp:production"
        stream_name = generate_stream_name(
            "weather",
            Visibility.PROJECT,
            instance_key,
            StreamType.REQUESTS,
            routing_prefix="mcp-local-default",
        )
        assert stream_name == (
            "acme-corp:mcp:mcp-local-default:mcp-weather-project-acme-corp:production-requests"
        )
        assert logical_mcp_stream_name(
            "weather", Visibility.PROJECT, instance_key, StreamType.REQUESTS
        ) == "mcp-weather-project-acme-corp:production-requests"
    
    def test_parse_stream_name_simple(self):
        """Test parsing simple stream names."""
        parsed = parse_stream_name("mcp-weather-global-global-requests")
        
        assert parsed["service_id"] == "weather"
        assert parsed["visibility"] == Visibility.GLOBAL
        assert parsed["stream_type"] == StreamType.REQUESTS
        assert "instance_key" in parsed
        assert "tenant_id" not in parsed
        assert "routing_prefix" not in parsed
    
    def test_parse_stream_name_tenant_and_manager(self):
        """Parse {tid}:mcp:{manager}:mcp-… without treating manager as tenant."""
        parsed = parse_stream_name(
            "acme-corp:mcp:mcp-local-default:mcp-playwright-user-"
            "acme-corp:production:user-123-responses"
        )
        
        assert parsed["service_id"] == "playwright"
        assert parsed["visibility"] == Visibility.USER
        assert parsed["stream_type"] == StreamType.RESPONSES
        assert parsed["tenant_id"] == "acme-corp"
        assert parsed["routing_prefix"] == "mcp-local-default"
        assert parsed["instance_key"] == "playwright:acme-corp:production:user-123"
        assert routing_prefix_from_stream_name(
            "acme-corp:mcp:mcp-local-default:mcp-playwright-user-"
            "acme-corp:production:user-123-responses"
        ) == "mcp-local-default"

    def test_parse_stream_name_does_not_treat_routing_prefix_as_logical_body(self):
        """mcp-local-default starts with mcp- but is the routing prefix, not the stream body."""
        parsed = parse_stream_name(
            "acme:mcp:mcp-local-default:mcp-weather-global-global-requests"
        )
        assert parsed["routing_prefix"] == "mcp-local-default"
        assert parsed["service_id"] == "weather"
        assert parsed["visibility"] == Visibility.GLOBAL
        assert parsed["tenant_id"] == "acme"

    def test_logical_mcp_bus_name_strips_tenant_keeps_manager(self):
        physical = (
            "acme-corp:mcp:mcp-local-default:mcp-weather-project-acme-corp:production-requests"
        )
        assert logical_mcp_bus_name(physical) == (
            "mcp-local-default:mcp-weather-project-acme-corp:production-requests"
        )

    def test_mcp_io_stream_scan_patterns_stay_in_the_tenant(self):
        patterns = mcp_io_stream_scan_patterns(
            "acme", "mcp-local-default", stream_type="requests"
        )
        assert patterns == ("acme:mcp:mcp-local-default:mcp-*-requests",
                            "acme:discovery:mcp:mcp-local-default:mcp-*-requests")
        with pytest.raises(ValueError, match="need a tenant"):
            mcp_io_stream_scan_patterns("", "mcp-local-default")
    
    def test_parse_stream_name_invalid_format(self):
        """Test parsing invalid stream names raises ValueError."""
        with pytest.raises(ValueError, match="Invalid stream name format"):
            parse_stream_name("invalid-stream-name")
        
        with pytest.raises(ValueError, match="Invalid stream name format"):
            parse_stream_name("not-mcp-playwright-shared-default-requests")

        # Legacy ADR-0020/0057 stream format is no longer supported.
        with pytest.raises(ValueError, match="Invalid stream name format"):
            parse_stream_name("mcp-playwright-shared-default-requests")

        # Pre-#235 physical keys ({manager}:mcp-…) are not accepted.
        with pytest.raises(ValueError, match="Invalid stream name format"):
            parse_stream_name(
                "mcp-local-default:mcp-weather-project-acme-corp:production-requests"
            )

    def test_tenant_acl_glob_matches_only_same_tenant_stream(self):
        from fnmatch import fnmatch

        acme = generate_stream_name(
            "weather",
            Visibility.PROJECT,
            "weather:acme-corp:production",
            StreamType.REQUESTS,
            routing_prefix="mcp-local-default",
        )
        other = generate_stream_name(
            "weather",
            Visibility.PROJECT,
            "weather:other:production",
            StreamType.REQUESTS,
            routing_prefix="mcp-local-default",
        )
        assert fnmatch(acme, "acme-corp:*")
        assert not fnmatch(other, "acme-corp:*")

    def test_aad_stream_key_is_bus_name_not_physical_tenant_key(self):
        from motet.core.security.aad_helpers import compute_mcp_stream_aad

        physical = (
            "acme-corp:mcp:mcp-local-default:mcp-weather-project-acme-corp:production-requests"
        )
        bus = logical_mcp_bus_name(physical)
        assert bus == "mcp-local-default:mcp-weather-project-acme-corp:production-requests"
        kwargs = {
            "message_type": "requests",
            "request_id": "req-1",
            "tenant_id": "acme-corp",
            "project_id": "production",
            "service_id": "weather",
        }
        assert compute_mcp_stream_aad(stream_key=physical, **kwargs) != (
            compute_mcp_stream_aad(stream_key=bus, **kwargs)
        )


class TestVisibilityAndLifecycleResolution:
    """Test visibility and lifecycle resolution heuristics."""
    
    def test_resolve_user_visibility(self):
        """Test resolution to USER visibility when principal_id present."""
        visibility, lifecycle = resolve_visibility_and_lifecycle(
            tenant_id="acme-corp",
            project_id="production",
            principal_id="user-123"
        )
        assert visibility == Visibility.USER
        assert lifecycle == LifecycleDuration.PERMANENT
    
    def test_resolve_project_visibility(self):
        """Test resolution to PROJECT visibility when tenant_id and project_id present."""
        visibility, lifecycle = resolve_visibility_and_lifecycle(
            tenant_id="acme-corp",
            project_id="production"
        )
        assert visibility == Visibility.PROJECT
        assert lifecycle == LifecycleDuration.PERMANENT
    
    def test_resolve_tenant_visibility(self):
        """Test resolution to TENANT visibility when only tenant_id present."""
        visibility, lifecycle = resolve_visibility_and_lifecycle(
            tenant_id="acme-corp"
        )
        assert visibility == Visibility.TENANT
        assert lifecycle == LifecycleDuration.PERMANENT
    
    def test_resolve_global_visibility(self):
        """Test resolution to GLOBAL visibility when no IDs present."""
        visibility, lifecycle = resolve_visibility_and_lifecycle()
        assert visibility == Visibility.GLOBAL
        assert lifecycle == LifecycleDuration.PERMANENT
    
    def test_resolve_conversation_lifecycle(self):
        """Test resolution to CONVERSATION lifecycle when conversation_id present."""
        visibility, lifecycle = resolve_visibility_and_lifecycle(
            tenant_id="acme-corp",
            project_id="production",
            principal_id="user-123",
            conversation_id="conv-abc123"
        )
        assert visibility == Visibility.USER
        assert lifecycle == LifecycleDuration.CONVERSATION
    
    def test_resolve_task_lifecycle(self):
        """Test resolution to TASK lifecycle when task_id present."""
        visibility, lifecycle = resolve_visibility_and_lifecycle(
            tenant_id="acme-corp",
            project_id="production",
            principal_id="user-123",
            task_id="task-xyz789"
        )
        assert visibility == Visibility.USER
        assert lifecycle == LifecycleDuration.TASK
    
    def test_resolve_session_lifecycle(self):
        """Test resolution to SESSION lifecycle when session_id present."""
        visibility, lifecycle = resolve_visibility_and_lifecycle(
            tenant_id="acme-corp",
            project_id="production",
            principal_id="user-123",
            session_id="session-456"
        )
        assert visibility == Visibility.USER
        assert lifecycle == LifecycleDuration.SESSION


class TestInstanceSpecValidation:
    """Test instance specification validation (ADR-0058)."""
    
    def test_valid_stateless_shared(self):
        """Test valid stateless shared instance spec."""
        validate_instance_spec(
            state_model=StateModel.STATELESS,
            credential_scope=CredentialScope.PROJECT,
            visibility=Visibility.PROJECT,
            lifecycle_duration=LifecycleDuration.PERMANENT,
            shared_state_allowed=False
        )
        # Should not raise
    
    def test_valid_stateful_user(self):
        """Test valid stateful user instance spec."""
        validate_instance_spec(
            state_model=StateModel.STATEFUL,
            credential_scope=CredentialScope.USER,
            visibility=Visibility.USER,
            lifecycle_duration=LifecycleDuration.CONVERSATION,
            shared_state_allowed=False
        )
        # Should not raise
    
    def test_invalid_stateful_non_user_visibility(self):
        """Test invalid stateful instance with non-USER visibility."""
        with pytest.raises(ValueError, match="Stateful services with PROJECT/TENANT/GLOBAL visibility require shared_state_allowed=True"):
            validate_instance_spec(
                state_model=StateModel.STATEFUL,
                credential_scope=CredentialScope.PROJECT,
                visibility=Visibility.PROJECT,
                lifecycle_duration=LifecycleDuration.PERMANENT,
                shared_state_allowed=False
            )
    
    def test_invalid_credential_scope_mismatch(self):
        """Test invalid credential scope vs visibility mismatch."""
        with pytest.raises(ValueError, match="User credential scope requires USER visibility"):
            validate_instance_spec(
                state_model=StateModel.STATELESS,
                credential_scope=CredentialScope.USER,
                visibility=Visibility.PROJECT,
                lifecycle_duration=LifecycleDuration.PERMANENT,
                shared_state_allowed=False
            )
    
    def test_invalid_global_credential_with_user_visibility(self):
        """Test invalid GLOBAL credential scope with USER visibility."""
        with pytest.raises(ValueError, match="Global credential scope is invalid with USER visibility"):
            validate_instance_spec(
                state_model=StateModel.STATELESS,
                credential_scope=CredentialScope.GLOBAL,
                visibility=Visibility.USER,
                lifecycle_duration=LifecycleDuration.PERMANENT,
                shared_state_allowed=False
            )


class TestMessageValidation:
    """Test message validation and error handling."""
    
    def test_request_message_missing_fields(self):
        """Test MCPRequestMessage validation with missing required fields."""
        with pytest.raises(ValueError):
            MCPRequestMessage()  # Missing required fields
    
    def test_response_message_without_request_id(self):
        """Test MCPResponseMessage validation."""
        with pytest.raises(ValueError):
            MCPResponseMessage(
                service_id="test",
                instance_key="test:global",
                # Missing request_id
                jsonrpc_response={"jsonrpc": "2.0", "id": "test", "result": {}}
            )
    

class TestEdgeCases:
    """Test edge cases and boundary conditions."""
    
    def test_empty_service_id(self):
        """Test handling of empty service_id."""
        msg = MCPRequestMessage(
            service_id="",
            instance_key=":global",
            jsonrpc_request={"jsonrpc": "2.0", "id": "test", "method": "test"}
        )
        assert msg.service_id == ""
    
    def test_very_long_instance_key(self):
        """Test handling of very long instance_key."""
        long_key = "service:" + ":".join(["part"] * 100)
        stream_name = generate_stream_name(
            "service", Visibility.GLOBAL, long_key, StreamType.REQUESTS
        )
        
        parsed = parse_stream_name(stream_name)
        assert "instance_key" in parsed
    
    def test_special_characters_in_instance_key(self):
        """Test handling of special characters in instance_key."""
        instance_key = "service:tenant@example.com:motet_prod:user-123"
        stream_name = generate_stream_name(
            "service", Visibility.USER, instance_key, StreamType.REQUESTS
        )
        
        parsed = parse_stream_name(stream_name)
        assert "instance_key" in parsed
    

if __name__ == "__main__":
    pytest.main([__file__])


@pytest.mark.parametrize("visibility", list(Visibility))
@pytest.mark.parametrize("lifecycle,ids", [
    (LifecycleDuration.PERMANENT, {}),
    (LifecycleDuration.SESSION, {"session_id": "s1"}),
    (LifecycleDuration.CONVERSATION, {"conversation_id": "c1"}),
    (LifecycleDuration.TASK, {"task_id": "t1"}),
])
def test_every_generated_instance_key_infers_back_to_its_scope(visibility, lifecycle, ids) -> None:
    key = generate_instance_key("svc", visibility, lifecycle, project_id="p1", tenant_id="acme", principal_id="u1", **ids)
    assert infer_scope_from_instance_key("svc", key) == (visibility, lifecycle)


@pytest.mark.parametrize("bad", ["other:acme", "svc:", "svc:a:b:c:d", "svc:acme::u1"])
def test_a_key_without_a_visibility_shape_is_refused(bad) -> None:
    with pytest.raises(ValueError):
        infer_scope_from_instance_key("svc", bad)
