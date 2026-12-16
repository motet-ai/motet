"""
Motet - UTC Timestamp Helper Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    Unit tests for motet.core.utils.timestamps.utcnow_iso: whole seconds, an
    explicit UTC offset, and a value that round-trips through
    datetime.fromisoformat.

Dependencies:
    - pytest

Usage:
    pytest tests/unit/core/test_utils_timestamps.py -q
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from motet.core.utils.timestamps import utcnow_iso


def test_utcnow_iso_is_whole_seconds_with_utc_offset() -> None:
    value = utcnow_iso()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", value)


def test_utcnow_iso_round_trips_to_now() -> None:
    parsed = datetime.fromisoformat(utcnow_iso())
    assert parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)
    assert abs(datetime.now(timezone.utc) - parsed) < timedelta(seconds=5)
