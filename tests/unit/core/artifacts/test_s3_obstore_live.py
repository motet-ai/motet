"""
Motet - Live Obstore S3 Driver Checks

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-07

Description:
    Optional live checks against a real S3 bucket (qa-motet by default).
    Skipped unless MOTET_OBSTORE_POC_LIVE=1. Writes only under
    artifacts/_obstore_poc/ and deletes those keys on the way out.

Dependencies:
    - pytest: skip unless the live flag is set
    - obstore: product object I/O
    - boto3: HeadObject / cross-read in the live helper only
    - motet.core.artifacts.s3_transport / s3_artifact_store

Usage:
    MOTET_OBSTORE_POC_LIVE=1 AWS_PROFILE=default \\
      pytest tests/unit/core/artifacts/test_s3_obstore_live.py -q
"""

from __future__ import annotations

import os
import uuid

import pytest

from tests.unit.core.artifacts.obstore_poc import run_qa_obstore_poc


pytestmark = pytest.mark.skipif(
    os.environ.get("MOTET_OBSTORE_POC_LIVE") != "1",
    reason="Set MOTET_OBSTORE_POC_LIVE=1 to run the qa-motet obstore POC",
)


def test_obstore_sse_kms_and_store_roundtrip_on_qa_bucket() -> None:
    report = run_qa_obstore_poc(run_id=f"pytest-{uuid.uuid4().hex[:8]}")
    assert report["sse_algorithm"] == "aws:kms"
    assert report["range_ok"] is True
    assert report["cross_read_ok"] is True
    assert report["store_roundtrip_ok"] is True
    assert report["cleaned"] is True
