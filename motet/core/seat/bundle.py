"""
Motet - Bundle seat wake (guest side)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    What a hosted bundle's Firecracker seat does with each wake payload. The
    golden is one per host and names no bundle and no tenant; the wake
    payload carries ``bundle_id`` and ``assigned_tenant_id``, and the host
    binds the bundle's packages disk (the bundle worker image's
    ``/opt/bundle`` in squashfs) over the golden's placeholder drive. Before
    the seat reconnects and registers it:

    1. sets ``MOTET_WORKER_BUNDLE_ID`` (the ``bundle:<id>`` component the
       seat serves, the bundle load filter) and ``MOTET_BUNDLE_PACKAGES_DISK`` (the payload's
       ``bundle_disk``: a version pinned to another disk is refused at
       load, so a deploy never counts this seat for it);
    2. adopts the tenant (``worker_assignment.adopt_seat_assignment``);
    3. mounts the packages disk read-only at ``/opt/motet/bundle``, for the
       bundle process alone: the runtime never imports from it, and any
       ``sys.path`` entry under the mount is removed (a warm snapshot taken
       before that rule may carry one);
    4. recomputes the cached worker context's components
       (``refresh_cached_components``), so registration advertises that it
       serves ``bundle:<id>``;
    5. names the bundle process launcher (bubblewrap, the packages disk as
       the process's packages, the session socket under ``/run/motet/bundle``).

    Idempotent: a warm restore finds the disk mounted.

Dependencies:
    - motet.core.seat.workspace: squashfs device discovery (blkid, /proc/mounts)
    - motet.core.workers.worker_assignment: adopt_seat_assignment
    - motet.core.bundles.hosting: the bundle env vars
    - motet.core.workers.tasks: refresh_cached_components

Usage:
    from motet.core.seat.bundle import apply_bundle_wake
    apply_bundle_wake(resume_payload)   # from entry._apply_seat

Notes:
    - A payload without ``bundle_id`` (every other seat) is a no-op.
    - A missing packages disk is logged and the seat still serves: a bundle
      whose requirements the base already satisfies has an empty
      ``/opt/bundle``.
"""

from __future__ import annotations

import importlib
import os
import sys
from typing import Any, Dict, List

from motet_sdk.bundle_build import PACKAGES_PATH as BUNDLE_PACKAGES_PATH

BUNDLE_MOUNT = "/opt/motet/bundle"
PACKAGES_PATH = f"{BUNDLE_MOUNT}/rootfs{BUNDLE_PACKAGES_PATH}"


def _log(message: str) -> None:
    from motet.core.seat.entry import _log as entry_log

    entry_log(message)


def mount_packages_disk() -> str:
    """Mount the bundle packages squashfs at ``BUNDLE_MOUNT``: ``mounted``, ``already``, ``absent`` or ``failed: …``."""
    from motet.core.seat.disks import mount_bundle_disk

    return mount_bundle_disk(BUNDLE_MOUNT)


def drop_bundle_paths() -> List[str]:
    """Remove every ``sys.path`` entry under ``BUNDLE_MOUNT``; the entries removed.

    The bundle's packages are the author's choice and belong to the bundle
    process. Were they on the runtime's path, a module the runtime imports
    and does not have installed would be loaded from them, running the
    author's code beside the seat's lease and keys.
    """
    mount = BUNDLE_MOUNT.rstrip("/")
    dropped = [entry for entry in sys.path if entry == mount or entry.startswith(mount + "/")]
    if dropped:
        sys.path[:] = [entry for entry in sys.path if entry not in dropped]
        importlib.invalidate_caches()
    return dropped


def apply_bundle_wake(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Apply a bundle seat's wake payload; a payload without ``bundle_id`` is a no-op."""
    from motet.core.bundles.hosting import (
        ENV_PACKAGES_DISK,
        ENV_WORKER_BUNDLE,
        is_hostable_bundle_id,
    )

    bundle_id = str(payload.get("bundle_id") or "").strip().lower()
    if not bundle_id:
        return {}
    if not is_hostable_bundle_id(bundle_id):
        raise RuntimeError(f"bundle seat wake names an invalid bundle id {bundle_id!r}")
    tenant_id = str(payload.get("assigned_tenant_id") or "").strip()
    if not tenant_id:
        raise RuntimeError(f"bundle seat wake for {bundle_id!r} names no tenant")
    os.environ[ENV_WORKER_BUNDLE] = bundle_id
    # The packages disk this life binds: a version pinned to another is refused at load.
    packages_disk = str(payload.get("bundle_disk") or "").strip()
    if packages_disk:
        os.environ[ENV_PACKAGES_DISK] = packages_disk
    else:
        os.environ.pop(ENV_PACKAGES_DISK, None)
    from motet.core.workers.worker_assignment import adopt_seat_assignment

    adopt_seat_assignment(tenant_id)
    disk = mount_packages_disk()
    dropped = drop_bundle_paths()
    from motet.core.workers.tasks import refresh_cached_components

    refresh_cached_components()
    _set_process_launcher()
    report = {"bundle_id": bundle_id, "tenant_id": tenant_id, "disk": disk, "paths_dropped": dropped}
    _log(f"BUNDLE_SEAT_WAKE bundle={bundle_id} tenant={tenant_id} disk={disk} paths_dropped={len(dropped)}")
    return report


def _set_process_launcher() -> None:
    """The bundle process runs under bubblewrap in the guest, with the packages disk as its packages."""
    from motet.core.bundles.process.launcher import (
        ENV_LAUNCHER,
        ENV_PACKAGES,
        ENV_SOCKET_DIR,
        GUEST_SOCKET_DIR,
        LAUNCHER_BWRAP,
    )

    os.environ.setdefault(ENV_LAUNCHER, LAUNCHER_BWRAP)
    os.environ.setdefault(ENV_SOCKET_DIR, GUEST_SOCKET_DIR)
    if os.path.isdir(PACKAGES_PATH):
        os.environ[ENV_PACKAGES] = PACKAGES_PATH


__all__ = ["BUNDLE_MOUNT", "PACKAGES_PATH", "apply_bundle_wake", "drop_bundle_paths", "mount_packages_disk"]
