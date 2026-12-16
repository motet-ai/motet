"""
Motet - AAD Format Pin Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Pins the bytes of every AAD in motet.core.security.aad_helpers to a
    golden SHA-256 for fixed inputs. An AAD is part of the stored format:
    ciphertext sealed under one AAD opens only under the same bytes, so
    renaming a label in the AAD JSON (a field name, the context string) or
    reordering it makes everything already sealed unreadable. The
    encrypted payload store seals data at rest (artifacts, artifact chunks,
    memory items, bundle state, checkpoints, journal entries); the shelf key AAD binds the wrapped key every warm
    snapshot in the bucket is sealed under; the command and stream AADs seal data with a lifetime of
    minutes. When one of these tests fails, the change needs a reseal of
    stored data or a wipe in the same change, and new golden values.

Dependencies:
    - pytest: test runner
    - motet.core.security.aad_helpers: the AAD builders under test

Usage:
    pytest tests/unit/core/security/test_aad_format_pinned.py -q
"""

from __future__ import annotations

from motet.core.security import aad_helpers


def test_encrypted_payload_store_aad_is_pinned() -> None:
    """The at-rest AAD (artifacts, memory, bundle state): a change here strands every sealed record."""
    kw = dict(key="artifacts/tenant/acme/a1.json", payload_context="tool_artifact", tenant_id="acme",
              principal_id="service:acme")
    assert aad_helpers.compute_encrypted_payload_store_aad(project_id="default", **kw).hex() == (
        "5b5008a7f048063357a9a2a9831984980e5e61297990dc646f14cc688f5553dc"
    )
    assert aad_helpers.compute_encrypted_payload_store_aad(**kw).hex() == (
        "97558f15ae7da9f1c0e756b6bd4c053f6fb0ca22948ae259d32326cc09d781ad"
    )
    # An artifact chunk's content (context artifact_chunk), bound to the chunk's logical key and its labels.
    assert aad_helpers.compute_encrypted_payload_store_aad(
        key="artifact_chunk:acme:art_01:text_default:0", payload_context="artifact_chunk", tenant_id="acme",
        project_id="default", principal_id="user:ada",
    ).hex() == "26fd3a24479c76a089613efcc087cabc4a59cf8f2f79043eeb583a8c60c78309"
    # A turn checkpoint, a workflow checkpoint and a continuation journal entry (contexts turn_checkpoint,
    # workflow_checkpoint, cmd_journal), bound to their logical keys and labels.
    assert aad_helpers.compute_encrypted_payload_store_aad(
        key="turn_checkpoint:acme:default:suspend-1", payload_context="turn_checkpoint", tenant_id="acme",
        project_id="default", principal_id="user:ada",
    ).hex() == "d506103ee2c72d02fb024384d42a6607c2cf9557c0515dded1f7b404adbe72fd"
    assert aad_helpers.compute_encrypted_payload_store_aad(
        key="workflow_checkpoint:acme:default:wfrun-1", payload_context="workflow_checkpoint", tenant_id="acme",
        project_id="default", principal_id="user:ada",
    ).hex() == "8d4e9e3b9b7c2081f7ba671b236c8e22431af80893d976ac70b6d985093bb131"
    assert aad_helpers.compute_encrypted_payload_store_aad(
        key="cmd:journal:cmd-1:0", payload_context="cmd_journal", tenant_id="acme", project_id="default",
    ).hex() == "3ddd2d4d34cddb9fd70bf337cf64c1d05c37e3a2b81edd1fc29643c800d5ac65"


def test_command_aads_are_pinned() -> None:
    c = dict(command_id="c1", tenant_id="acme", project_id="default")
    assert aad_helpers.compute_command_data_aad(**c).hex() == (
        "e55baf234c13a52589ff27f0dfd459eb7b7f665d3d88a51735e8574ff238a0a4"
    )
    assert aad_helpers.compute_command_result_aad(**c).hex() == (
        "e965a290c7a386ced9b9c9c97359981700460244b0f6ca3d299d4380aa810061"
    )
    assert aad_helpers.compute_cmd_meta_aad(**c).hex() == (
        "6f55864ee4a29af88ea04c329a86788c16c18e88e68a99a55d17d64488e767d0"
    )


def test_stream_aads_are_pinned() -> None:
    assert aad_helpers.compute_command_stream_aad(
        stream_key="s1", event="e", task_id="t1", command_id="c1", tenant_id="acme", project_id="default",
    ).hex() == "2d322d73b23eef065385e7c1f3989da90686fa22267180d094a0a1fcfe36082f"
    assert aad_helpers.compute_mcp_stream_aad(
        stream_key="s1", message_type="m", request_id="r1", tenant_id="acme", project_id="default",
        service_id="svc",
    ).hex() == "538ce74a85721ada2ffda3301e5fdf9ce1dc5de0ce68da0bf62a36222e308b08"


def test_shelf_key_aad_is_pinned() -> None:
    """A seat's wrapped shelf key: a change here strands every sealed warm snapshot in the bucket."""
    assert aad_helpers.compute_shelf_key_aad(tenant_id="acme", alias="worker|acme", key_id="0123456789abcdef").hex() == (
        "ef4f88b673306c76261bf1837ecc930df94bbd9f64183c2618cf4d60fe8e7183"
    )
