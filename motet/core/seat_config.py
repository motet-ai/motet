"""
Motet - Seat Config

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The non-secret Config fields a worker or bundle seat runs with that its
    golden does not know: what the control plane sends with every start
    (``seat_config``) and which names a guest accepts (a bundle seat's
    start adds ``bundle_process_memory_mib``, its class's memory less the
    runtime's reserve, which the guest sets in its environment)
    (``is_seat_config_field``). A Firecracker golden is cut with none of
    them, so each wake applies the platform's current values.

    Two families go, and one flag:
    - every ``artifact_rag_*`` setting, so a seat indexes and retrieves
      tenant chunks exactly when the platform does;
    - with ``seat_artifact_role_arn`` set on an S3 artifact store, the
      platform's ``artifact_store_*`` settings except its keys, and
      ``artifact_store_s3_credential_source=seat_lease``: the seat reads and
      writes its tenant's artifacts with credentials the API issues for its
      vault lease (``motet.core.artifacts.seat_credentials``);
    - ``stack_kind`` and ``debug_mode``, the platform's stack kind and its
      debug mode (``motet.core.utils.env``; environment values, not Config
      fields), so a seat is a developer or production seat as its platform
      is, and in debug mode only on a developer stack;
    - every ``MOTET_IMAGE_STACK_*`` setting the platform holds (as
      ``image_stack_*``), so a seat resolves an image stack to the image
      its platform pinned, and names the same workspace disk.

Dependencies:
    - motet.core.config: the field names and the platform's values

Usage:
    from motet.core.seat_config import seat_config, is_seat_config_field

    payload["seat_config"] = seat_config()      # control plane, per start
    if is_seat_config_field(name): ...          # guest, per wake

Notes:
    - Imported by both sides: the control plane (``seats.backends_firecracker``)
      and the guest (``motet.core.seat.entry``), which may not import the
      control plane's ``seats`` package.
    - Access keys and session tokens never ride a start or a wake; the guest
      refuses those names even when sent.
    - Without the seat role, artifact store settings are not sent: a seat
      keeps what its own environment holds (Docker seats, the Lima lab).
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from motet.core.config import Config, get_config

# Prefixes of the Config fields a seat takes from the control plane.
SEAT_CONFIG_PREFIXES = ("artifact_rag_", "artifact_store_")
# Environment flags a seat takes that are not Config fields (set as MOTET_{NAME}).
SEAT_ENV_FIELDS = frozenset({"debug_mode", "stack_kind",
                             # A bundle seat's: its bundle process's memory, from the seat's size class.
                             "bundle_process_memory_mib"})
# ...and environment families: the image stack pins (MOTET_IMAGE_STACK_*).
# The platform sends every one it holds, so a seat drops any it was not sent.
SEAT_ENV_PREFIXES = ("image_stack_",)
SEAT_ENV_FAMILIES = tuple(f"MOTET_{prefix.upper()}" for prefix in SEAT_ENV_PREFIXES)
# Never sent, never applied: the platform's own object-store keys.
SEAT_CONFIG_SECRET_FIELDS = frozenset({
    "artifact_store_s3_access_key_id",
    "artifact_store_s3_secret_access_key",
    "artifact_store_s3_session_token",
})
SEAT_LEASE_CREDENTIALS = "seat_lease"


def is_seat_env_field(name: str) -> bool:
    """True for a name a seat sets only in its environment (``MOTET_{NAME}``), never on its Config."""
    return name in SEAT_ENV_FIELDS or name.startswith(SEAT_ENV_PREFIXES)


def is_seat_config_field(name: str) -> bool:
    """True for a Config field (or an environment field) a seat's wake may set."""
    if is_seat_env_field(name):
        return True
    return (
        name.startswith(SEAT_CONFIG_PREFIXES)
        and name not in SEAT_CONFIG_SECRET_FIELDS
        and name in Config.model_fields
    )


def seat_artifacts_by_lease(config: Optional[Config] = None) -> bool:
    """True when this platform gives seats tenant-scoped artifact credentials (S3 store and a seat role)."""
    config = config or get_config()
    return bool(config.seat_artifact_role_arn) and str(config.artifact_store_backend or "").lower() == "s3"


def seat_config(config: Optional[Config] = None) -> Dict[str, Any]:
    """What a worker or bundle seat's start carries: the platform's values for the seat's Config fields."""
    config = config or get_config()
    from motet.core.utils.env import debug_mode, stack_kind

    out: Dict[str, Any] = {
        name: getattr(config, name) for name in type(config).model_fields if name.startswith("artifact_rag_")
    }
    out["stack_kind"] = stack_kind()
    out["debug_mode"] = debug_mode()
    out.update({key[len("MOTET_"):].lower(): value for key, value in os.environ.items() if key.startswith(SEAT_ENV_FAMILIES)})
    if seat_artifacts_by_lease(config):
        out.update({
            name: getattr(config, name)
            for name in type(config).model_fields
            if name.startswith("artifact_store_") and is_seat_config_field(name)
        })
        out["artifact_store_s3_credential_source"] = SEAT_LEASE_CREDENTIALS
    return out


__all__ = [
    "SEAT_CONFIG_PREFIXES", "SEAT_CONFIG_SECRET_FIELDS", "SEAT_ENV_FAMILIES", "SEAT_LEASE_CREDENTIALS",
    "is_seat_config_field", "is_seat_env_field", "seat_artifacts_by_lease", "seat_config",
]
