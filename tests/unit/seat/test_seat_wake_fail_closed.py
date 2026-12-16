"""
Motet - Seat Wake Fail-Closed Tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The guest side of a wake refuses what it cannot apply safely. The
    quiesce scrub clears a wake secret from the warm stack config even when
    assignment validation refuses None, and raises (naming the field, never
    the value) when the secret is still held, so no snapshot is cut with
    it. An identity or resume that names no ``seat_id`` fails the seat
    before anything is applied; a ``worker_id`` is not a seat id.

Dependencies:
    - motet.core.seat.entry: _scrub_wake_secrets, _apply_seat, _apply_identity
    - pydantic: a config model with validate_assignment, as Config is

Usage:
    pytest tests/unit/seat/test_seat_wake_fail_closed.py -q

Notes:
    - The warm stack is a stand-in whose ``config`` holds the secret field;
      ``Config`` itself has no such field today.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import List

import pytest
from pydantic import BaseModel, ConfigDict

from motet.core.seat import entry

SECRET = "ghp-secret-value-that-must-not-be-logged"


class _StrictConfig(BaseModel):
    """A config whose secret field refuses None on assignment (``validate_assignment``)."""

    model_config = ConfigDict(validate_assignment=True)
    github_personal_access_token: str = ""


class _StuckConfig:
    """A config whose secret field cannot be cleared at all."""

    @property
    def github_personal_access_token(self) -> str:
        return SECRET


@pytest.fixture()
def lines(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    out: List[str] = []
    monkeypatch.setattr(entry, "_log", out.append)
    return out


def test_the_scrub_clears_a_field_that_refuses_none(monkeypatch: pytest.MonkeyPatch, lines: List[str]) -> None:
    config = _StrictConfig(github_personal_access_token=SECRET)
    monkeypatch.setattr(entry, "_warm_stack", SimpleNamespace(config=config))
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", SECRET)
    entry._scrub_wake_secrets()
    assert config.github_personal_access_token is None
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" not in os.environ
    assert any(line.startswith("WAKE_SECRET_SCRUB_RETRY key=github_personal_access_token error_type=ValidationError") for line in lines)
    assert any(line.startswith("WAKE_SECRETS_SCRUBBED") for line in lines)
    assert not [line for line in lines if SECRET in line]


def test_a_secret_the_scrub_cannot_clear_fails_it_without_naming_the_value(
    monkeypatch: pytest.MonkeyPatch, lines: List[str],
) -> None:
    monkeypatch.setattr(entry, "_warm_stack", SimpleNamespace(config=_StuckConfig()))
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    with pytest.raises(entry.WakeSecretsNotScrubbed) as caught:
        entry._scrub_wake_secrets()
    assert "config.github_personal_access_token" in str(caught.value) and SECRET not in str(caught.value)
    assert "MOTET_VAULT_AUTH_TOKEN" not in os.environ  # everything else is still dropped
    assert any(line.startswith("WAKE_SECRETS_SCRUB_FAILED kept=config.github_personal_access_token") for line in lines)
    assert not [line for line in lines if line.startswith("WAKE_SECRETS_SCRUBBED")]
    assert not [line for line in lines if SECRET in line]


def test_the_scrub_with_no_warm_stack_is_unchanged(monkeypatch: pytest.MonkeyPatch, lines: List[str]) -> None:
    monkeypatch.setattr(entry, "_warm_stack", None)
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", "k")
    entry._scrub_wake_secrets()
    assert "MOTET_VAULT_MASTER_KEY" not in os.environ
    assert lines[-1].startswith("WAKE_SECRETS_SCRUBBED cleared=")


def test_a_resume_without_a_seat_id_applies_nothing(monkeypatch: pytest.MonkeyPatch, lines: List[str]) -> None:
    """A restored clone would otherwise keep the seat id its snapshot was cut under."""
    monkeypatch.setenv("MOTET_SEAT_ID", "core_snapshot_owner")
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="names no seat_id"):
        entry._apply_seat({"worker_id": "core_new", "vault_auth_token": "sl_lease", "vault_resolve_url": "http://api/resolve"})
    assert os.environ["MOTET_SEAT_ID"] == "core_snapshot_owner"
    assert "MOTET_VAULT_AUTH_TOKEN" not in os.environ


def test_an_identity_without_a_seat_id_fails_the_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_SEAT_ID", raising=False)
    with pytest.raises(RuntimeError, match="names no seat_id"):
        entry._apply_identity({"worker_id": "fc_blank_1", "redis_url": "redis://valkey:6379/1", "unix_time": 1.0})
    assert "MOTET_SEAT_ID" not in os.environ


def test_a_resume_with_a_seat_id_stamps_it(monkeypatch: pytest.MonkeyPatch, lines: List[str]) -> None:
    monkeypatch.setattr(entry, "_apply_wake_secrets", lambda payload: None)
    monkeypatch.setattr(entry, "_apply_wake_network", lambda payload: None)
    entry._apply_seat({"seat_id": "core_new", "worker_id": "core_new"})
    assert os.environ["MOTET_SEAT_ID"] == "core_new" and os.environ["MOTET_WORKER_ID"] == "core_new"
