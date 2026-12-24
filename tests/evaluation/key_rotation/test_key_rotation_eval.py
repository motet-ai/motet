"""
Motet - Key rotation evaluation as a gate in the Docker suite

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Runs the key rotation evaluation small (the file corpus with no
    distractors, 40 facts, 20 conversations, half of them shelved) and fails
    when any answer differs after a routine or an emergency rotation, a
    rotation fails, or a restored conversation is not found from Valkey.

Dependencies:
    - tests.evaluation.key_rotation.run: main

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/evaluation/key_rotation/test_key_rotation_eval.py -q

Notes:
    - Skips when the embedding server or the stack's Postgres is not there;
      ``MOTET_MEMORY_EVAL_REQUIRED=1`` turns the skip into a failure, as for
      the other evaluations.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.evaluation.key_rotation import run

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]


@pytest.mark.timeout(900)
def test_search_answers_the_same_after_routine_and_emergency_rotations(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    pg = os.environ.get("MOTET_POSTGRES_URL", "")
    if pg:
        monkeypatch.setenv("MOTET_AUDIT_DATABASE_URL", pg)
    code = run.main(["--facts", "40", "--exchanges", "20", "--distractors", "0", "--sample", "8",
                     "--report", str(tmp_path / "report.json")])
    if code == 2:
        if os.environ.get("MOTET_MEMORY_EVAL_REQUIRED") == "1":
            pytest.fail("the key rotation evaluation could not run (no embedding server or Postgres)")
        pytest.skip("no embedding server or Postgres")
    assert code == 0, (tmp_path / "report.json").read_text()
