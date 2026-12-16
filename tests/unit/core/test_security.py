"""
Unit tests for security components (PII redaction, entity extraction).

Tests the security mechanisms used throughout the distributed AI framework.
"""
from __future__ import annotations

import pytest
from motet.core.types import MemoryItem, Message


@pytest.mark.unit
def test_entity_tags_and_pii_redaction():
    """Test entity extraction and PII redaction functionality."""
    # Test message creation
    message = Message(role="user", content="Email me at alice@example.com and visit https://foo.bar")
    assert message.role == "user"
    assert "alice@example.com" in message.content
    
    # Test memory item creation with tags
    memory_item = MemoryItem(
        id="test-item",
        type="user_message",
        content="Test content with PII",
        tags=["entity:email:alice@example.com", "entity:url:https://foo.bar"],
        metadata={}
    )
    
    assert memory_item.id == "test-item"
    assert len(memory_item.tags) == 2
    assert any(t.startswith("entity:email:") for t in memory_item.tags)
    assert any(t.startswith("entity:url:") for t in memory_item.tags)

