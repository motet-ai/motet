"""
Motet - Seat disks: find and mount a seat's volume and bundle disk by type and label

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    A seat's extra drives are found by what they are, never by device name:
    the drives a role's golden attaches decide which ``/dev/vdX`` each gets.
    The persistent volume (a workspace's ``/scratch``, a tenant Valkey's
    ``/data``) is ext4 labelled ``scratch`` (the host makes every volume
    from a template with that label); the bundle disk (a bundle exec image,
    a hosted bundle's packages, an mcp bundle version's server) is the
    guest's squashfs. Each mount reports ``mounted``, ``already``,
    ``absent`` or ``failed: …`` for the role's console line.

Dependencies:
    - subprocess / os (stdlib): ``blkid`` and ``mount``; nothing of the
      runtime, so every role's guest imports it cheaply

Usage:
    from motet.core.seat.disks import mount_bundle_disk, mount_volume
    mount_volume("/scratch", from_golden=True)   # "mounted"
    mount_bundle_disk("/opt/motet/bundle")       # "already"

Notes:
    - After a golden restore the volume under the device is another file
      than the template the golden probed, so ``mount_volume`` flushes the
      device's buffers first (``from_golden``).
"""

from __future__ import annotations

import os
import subprocess
from typing import Dict, List, Optional

VOLUME_LABEL = "scratch"


def blkid_rows() -> List[Dict[str, str]]:
    """Every block device blkid knows, as ``{"device", "LABEL", "TYPE", ...}``."""
    result = subprocess.run(["blkid", "-o", "export"], capture_output=True, text=True)
    rows: List[Dict[str, str]] = []
    for block in (result.stdout or "").split("\n\n"):
        row: Dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition("=")
            if key:
                row[key.strip()] = value.strip()
        if row.get("DEVNAME"):
            row["device"] = row["DEVNAME"]
            rows.append(row)
    return rows


def find_seat_devices(rows: Optional[List[Dict[str, str]]] = None) -> Dict[str, str]:
    """The volume (ext4 labelled ``scratch``) and the bundle disk (the guest's squashfs), by type and label."""
    rows = blkid_rows() if rows is None else rows
    found: Dict[str, str] = {}
    for row in rows:
        device, fstype, label = row.get("device", ""), row.get("TYPE", ""), row.get("LABEL", "")
        if fstype == "ext4" and label == VOLUME_LABEL:
            found["scratch"] = device
        elif fstype == "squashfs":
            found.setdefault("bundle", device)
    return found


def _mount(device: str, path: str, fstype: str, options: str) -> str:
    os.makedirs(path, exist_ok=True)
    result = subprocess.run(["mount", "-t", fstype, "-o", options, device, path], capture_output=True, text=True)
    return "mounted" if result.returncode == 0 else f"failed: {(result.stderr or '').strip()[:200]}"


def mount_volume(path: str, *, from_golden: bool, devices: Optional[Dict[str, str]] = None) -> str:
    """Mount the seat's volume read-write at ``path``; idempotent after a warm restore."""
    if os.path.ismount(path):
        return "already"
    device = (find_seat_devices() if devices is None else devices).get("scratch")
    if not device:
        return "absent"
    if from_golden:
        # The golden's kernel may have cached the template's first sectors
        # at probe time; the volume under the device is another file now.
        subprocess.run(["blockdev", "--flushbufs", device], capture_output=True)
    return _mount(device, path, "ext4", "rw,noatime")


def mount_bundle_disk(path: str, *, devices: Optional[Dict[str, str]] = None) -> str:
    """Mount the seat's bundle squashfs read-only at ``path``."""
    if os.path.ismount(path):
        return "already"
    device = (find_seat_devices() if devices is None else devices).get("bundle")
    if not device:
        return "absent"
    return _mount(device, path, "squashfs", "ro")


__all__ = ["VOLUME_LABEL", "blkid_rows", "find_seat_devices", "mount_bundle_disk", "mount_volume"]
