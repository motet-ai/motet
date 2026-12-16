"""
Motet - OAuth sign-in keys are platform Valkey keys

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    The connect popup's one-time ticket and a pending sign-in's state are
    read by requests that carry no tenant yet (the popup, the provider's
    callback), so both live on the platform Valkey. These tests hold each
    key to a family of the key inventory on the platform plane: a key no
    family covers is refused by the plane router, which failed the
    connect card's Authorize button with a 500.

Dependencies:
    - motet.core.valkey_gateway.planes: plane_of
    - motet.interfaces.api.v1.oauth / motet.core.security.oauth_manager: the key builders

Usage:
    pytest tests/unit/core/mcp/test_oauth_platform_keys.py -q
"""

from __future__ import annotations

import pytest

from motet.core.security.oauth_manager import PENDING_STATE_KEY_PREFIX
from motet.core.valkey_gateway.planes import PLATFORM_PLANE, plane_of
from motet.interfaces.api.v1 import oauth as oauth_api

pytestmark = pytest.mark.unit


def test_the_popup_ticket_is_a_platform_key() -> None:
    assert plane_of(oauth_api._popup_ticket_key("k3Zc9xw1")) == PLATFORM_PLANE


def test_a_pending_sign_in_state_is_a_platform_key() -> None:
    assert plane_of(f"{PENDING_STATE_KEY_PREFIX}st4te") == PLATFORM_PLANE
