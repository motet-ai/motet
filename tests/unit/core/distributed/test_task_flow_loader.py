"""
Motet - Task Flow Loader Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-05

Description:
    Unit tests for task-flow metadata helpers. resume_epoch rides cmd:meta
    (encrypted envelope) and must survive load for Manage suspended nodes.
"""

from motet.core.distributed.task_flow_loader import resume_epoch_from_metadata


def test_resume_epoch_from_metadata_parses_int() -> None:
    assert resume_epoch_from_metadata({"resume_epoch": 2}) == 2
    assert resume_epoch_from_metadata({"resume_epoch": "3"}) == 3
    assert resume_epoch_from_metadata({"resume_epoch": 0}) == 0


def test_resume_epoch_from_metadata_absent_or_invalid() -> None:
    assert resume_epoch_from_metadata({}) is None
    assert resume_epoch_from_metadata({"resume_epoch": ""}) is None
    assert resume_epoch_from_metadata({"resume_epoch": None}) is None
    assert resume_epoch_from_metadata({"resume_epoch": "nope"}) is None
    assert resume_epoch_from_metadata({"resume_epoch": -1}) is None
