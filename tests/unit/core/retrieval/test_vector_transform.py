"""
Motet - Tests: the keyed vector transform

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    The transform preserves cosine similarity exactly, scales every vector
    by its one scale, differs by key, project and surface, is pinned as
    stored format (golden values for a fixed key), and comes from the
    tenant's key through ``transform_for``.

Dependencies:
    - tests.fixtures.sealed_command_store.KeyService: a tenant key

Usage:
    pytest tests/unit/core/retrieval/test_vector_transform.py -q

Notes:
    - The golden values pin ``VECTOR_TRANSFORM_VERSION`` 1: a change to the
      layers, the stream, the salt or ``BETA`` must bump the version and
      ship a re-embed migration, and these values then change with it.
"""

from __future__ import annotations

import math
import random

import pytest

from motet.core.retrieval import vector_transform as vt
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

KEY = vt.transform_key(b"\x01" * 32, project_id="default", surface="memory")


def _cos(a, b) -> float:
    return sum(x * y for x, y in zip(a, b)) / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def _vectors(dim: int, n: int = 3, seed: int = 7):
    rng = random.Random(seed)
    return [[rng.gauss(0.0, 1.0) for _ in range(dim)] for _ in range(n)]


@pytest.mark.parametrize("dim", [768, 384, 1024, 6])
def test_cosine_is_preserved_and_the_norm_is_scaled_once(dim: int) -> None:
    t = vt.VectorTransform(KEY, dim)
    a, b, c = _vectors(dim)
    ta, tb, tc = t.apply(a), t.apply(b), t.apply(c)
    assert _cos(ta, tb) == pytest.approx(_cos(a, b), abs=1e-9)
    assert _cos(ta, tc) == pytest.approx(_cos(a, c), abs=1e-9)
    assert math.sqrt(sum(x * x for x in ta)) == pytest.approx(t.scale * math.sqrt(sum(x * x for x in a)), rel=1e-9)
    assert 1.0 <= t.scale < 1.5 and vt.BETA == 0.0


def test_the_stored_form_is_not_the_model_form_and_keys_differ() -> None:
    a, = _vectors(768, n=1)
    t = vt.VectorTransform(KEY, 768)
    assert abs(_cos(a, t.apply(a))) < 0.2
    other_project = vt.VectorTransform(vt.transform_key(b"\x01" * 32, project_id="other", surface="memory"), 768)
    other_surface = vt.VectorTransform(vt.transform_key(b"\x01" * 32, project_id="default", surface="chunk"), 768)
    other_tenant = vt.VectorTransform(vt.transform_key(b"\x02" * 32, project_id="default", surface="memory"), 768)
    for other in (other_project, other_surface, other_tenant):
        assert abs(_cos(t.apply(a), other.apply(a))) < 0.2
    assert t.apply(a) == vt.VectorTransform(KEY, 768).apply(a)


def test_the_format_is_pinned_by_golden_values() -> None:
    """Version 1 under a fixed key: a change here is a new version and a re-embed migration."""
    t = vt.VectorTransform(KEY, 8)
    out = t.apply([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    assert vt.VECTOR_TRANSFORM_VERSION == 1 and t.block == 8
    assert [round(v, 6) for v in out] == [round(v, 6) for v in _GOLDEN_8]
    assert round(t.scale, 9) == _GOLDEN_SCALE_8


def test_a_wrong_dimension_or_an_empty_key_is_refused() -> None:
    t = vt.VectorTransform(KEY, 4)
    with pytest.raises(ValueError, match="dimension"):
        t.apply([1.0, 2.0])
    with pytest.raises(ValueError, match="tenant key"):
        vt.transform_key(b"", project_id="default", surface="memory")
    with pytest.raises(ValueError, match="positive"):
        vt.VectorTransform(KEY, 0)


def test_transform_for_derives_from_the_tenant_key_and_caches() -> None:
    keys = KeyService()
    first = vt.transform_for(keys, "acme", project_id="default", surface="memory", dim=16)
    again = vt.transform_for(keys, "acme", project_id="default", surface="memory", dim=16)
    assert first is again
    other = vt.transform_for(keys, "acme", project_id="default", surface="chunk", dim=16)
    assert other is not first
    a, = _vectors(16, n=1)
    assert _cos(first.apply(a), other.apply(a)) != pytest.approx(1.0)


# Golden values for ``VectorTransform(KEY, 8).apply(e_1)`` at version 1 (set when the format was pinned).
_GOLDEN_8 = [-0.225125653, -0.225125653, -0.225125653, -0.67537696, 0.67537696, 0.225125653, 0.225125653,
             -0.67537696]
_GOLDEN_SCALE_8 = 1.273503008
