"""
Motet - Model Vision Image Fit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    Unit tests for last-mile vision image fitting. A tall screenshot must
    shrink to MODEL_VISION_MAX_SIDE before a provider request; a small
    image is left at its original dimensions.

Dependencies:
    - pytest
    - Pillow
    - motet.core.media.image_processing

Usage:
    pytest tests/unit/core/media/test_model_image_fit.py -q

Notes:
    - Fits at the model boundary only. The artifact store keeps the original.
"""

from __future__ import annotations

import io

from PIL import Image

from motet.core.media.image_processing import (
    MODEL_VISION_MAX_SIDE,
    detect_image_dimensions,
    normalize_model_image_bytes,
)


def _png_bytes(width: int, height: int) -> bytes:
    image = Image.new("RGB", (width, height), (20, 80, 160))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_normalize_fits_tall_screenshot() -> None:
    raw = _png_bytes(1920, 9000)
    fitted, mime = normalize_model_image_bytes(raw, "image/png")
    width, height = detect_image_dimensions(fitted)
    assert mime == "image/png"
    assert max(width, height) <= MODEL_VISION_MAX_SIDE
    assert width < 1920
    assert height == MODEL_VISION_MAX_SIDE


def test_normalize_leaves_small_image() -> None:
    raw = _png_bytes(640, 480)
    fitted, mime = normalize_model_image_bytes(raw, "image/png")
    assert mime == "image/png"
    assert detect_image_dimensions(fitted) == (640, 480)
