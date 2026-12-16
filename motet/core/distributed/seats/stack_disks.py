"""
Motet - Workspace stack disks: the platform has the host export each pinned image stack's disk

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A Firecracker workspace seat runs in one image's root, bound as a
    squashfs disk named by the image ref (``bundle_disk_name``). A bundle
    publish exports its exec image's disk; a workspace no bundle image
    covers runs its image stack's own pinned image, and this module makes
    that stack's disk exist. It asks the lifecycle backend to export it
    (``build_bundle_disk``, the host agent's ``POST /bundles/build``): the
    host builds the disk from the image unless it already has it, and pushes
    it to the runtime S3 prefix when one is set, from which other hosts pull
    it at a start.

    Two callers:
    - every platform member at boot, on a background thread, for every
      pinned stack in the platform's registry (``list_image_stacks``). A
      deploy that re-pins a stack restarts the platform, so the new ref's
      disk is built before workspaces ask for it.
    - ``ensure_workspace_seat`` before a start whose image is a pinned
      stack's, so a stack the boot pass missed (a failed build, a host that
      joined later) is built on first use.

    A ref this process has seen built is not asked for again. A bundle exec
    image is never built here: its publish exports it. Every ask holds a
    Redis lock per disk (``lock:platform:stack_disk:<disk>``), so platform members
    booting together, and a start racing the boot pass, wait for one export
    and then find the disk up to date: two exports of one disk at once on a
    host leave a disk with empty files.

Dependencies:
    - motet.core.execution.image_stacks: the platform's pinned stacks
    - motet.core.distributed.seats.backends: ``Capability.BUNDLE_DISK`` (Firecracker and fleet backends)
    - motet.core.distributed.seats.lifecycle: the platform's backend
    - motet.core.distributed.redis_manager: the per-disk lock across platform members
    - motet.core.workers.concurrency_primitives: the memo lock, the boot thread and the lock poll

Usage:
    from motet.core.distributed.seats.stack_disks import ensure_stack_disk, start_stack_disk_prebuild

    start_stack_disk_prebuild()                    # platform member boot
    answer = ensure_stack_disk(backend, oci_image_ref)  # before a workspace start; None when nothing to do

Notes:
    - The lock's TTL outlasts the host call's own timeout, so a live export
      never loses it; a member that dies holding it frees it at the TTL. A
      caller that cannot take it in that time gets a failed answer.
    - A first export of a large stack takes minutes. A workspace start that
      lands during it waits on the host and may time out; the next call
      finds the disk.
    - A failed build is logged and not remembered; the workspace start goes
      on and reports the host's own refusal with the build's error.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

import time

import structlog

from motet.core.distributed.tenant_keys import scoped_lock_key
from motet.core.workers.concurrency_primitives import WorkerLock, WorkerThread, worker_sleep

logger = structlog.get_logger(__name__)

_built: Set[str] = set()
_built_lock = WorkerLock()

LOCK_CLIENT_ID = "stack_disk"
#: Longer than ``build_bundle_disk``'s 1800 s host call, so a live export keeps the lock.
_LOCK_TTL_S = 1900
_LOCK_WAIT_S = 1900.0
_LOCK_POLL_S = 2.0


def pinned_stack_refs(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Each pinned stack's image ref → its stack name, from the platform's registry (first name wins)."""
    from motet.core.execution.image_stacks import list_image_stacks

    refs: Dict[str, str] = {}
    for stack in list_image_stacks(env):
        ref = stack.oci_image_ref.strip()
        if stack.is_pinned and ref not in refs:
            refs[ref] = stack.name
    return refs


def _exports_disks(backend: Any) -> bool:
    from motet.core.distributed.seats.backends import Capability

    return Capability.BUNDLE_DISK in getattr(backend, "capabilities", ())


def ensure_stack_disk(backend: Any, oci_image_ref: str, *, env: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    """Have the host export a pinned stack image's disk; None when there is nothing to do.

    Nothing to do: the backend exports no disks (Docker), the ref is not a
    pinned stack's (a bundle exec image, exported at its publish), or this
    process has seen the disk built. Otherwise the host's answer
    (``success``, ``file``, ``changed``, ``pushed`` or ``error``).
    """
    ref = (oci_image_ref or "").strip()
    if not ref or not _exports_disks(backend):
        return None
    stack = pinned_stack_refs(env).get(ref)
    if stack is None:
        return None
    with _built_lock:
        if ref in _built:
            return None
    try:
        lock = _wait_for_disk_lock(ref)
        if lock is None:
            answer: Dict[str, Any] = {"success": False, "image": ref,
                                      "error": f"another export of this disk held its lock past {_LOCK_WAIT_S:.0f}s"}
        else:
            try:
                answer = backend.build_bundle_disk(ref)
            finally:
                lock.release_sync()
    except Exception as exc:
        logger.warning("stack_disk_build_failed", image_stack=stack, image_ref=ref, error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc), "image": ref}
    if answer.get("success"):
        with _built_lock:
            _built.add(ref)
        logger.info("stack_disk_ready", image_stack=stack, image_ref=ref, file=answer.get("file"),
                    changed=answer.get("changed"), pushed=bool(answer.get("pushed")))
    else:
        logger.warning("stack_disk_build_failed", image_stack=stack, image_ref=ref, error=answer.get("error"))
    return answer


def stack_disk_lock_key(oci_image_ref: str) -> str:
    """The Redis lock one stack disk's export holds across platform members."""
    from motet.core.distributed.seats.tenant import bundle_disk_name

    return scoped_lock_key(None, f"stack_disk:{bundle_disk_name(oci_image_ref)}")


def _acquire_disk_lock(ref: str) -> Any:
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    return acquire_distributed_lock_sync(LOCK_CLIENT_ID, stack_disk_lock_key(ref), ttl_seconds=_LOCK_TTL_S)


def _wait_for_disk_lock(ref: str) -> Any:
    """Take the disk's lock, waiting for another member's export; None past ``_LOCK_WAIT_S``."""
    deadline = time.monotonic() + _LOCK_WAIT_S
    while True:
        lock = _acquire_disk_lock(ref)
        if lock is not None or time.monotonic() >= deadline:
            return lock
        worker_sleep(_LOCK_POLL_S)


def prebuild_stack_disks(backend: Any = None, *, env: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Export the disk of every pinned stack the platform knows; one answer per ref asked for."""
    if backend is None:
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service

        backend = get_lifecycle_service()._backend
    if not _exports_disks(backend):
        return []
    answers: List[Dict[str, Any]] = []
    for ref, stack in pinned_stack_refs(env).items():
        answer = ensure_stack_disk(backend, ref, env=env)
        if answer is not None:
            answers.append({"image_stack": stack, **answer})
    logger.info("stack_disks_prebuilt", asked=len(answers), built=sum(1 for a in answers if a.get("success")))
    return answers


def _prebuild_quietly() -> None:
    try:
        prebuild_stack_disks()
    except Exception as exc:
        logger.error("stack_disks_prebuild_failed", error=str(exc), exc_info=True)


def start_stack_disk_prebuild() -> WorkerThread:
    """Run ``prebuild_stack_disks`` on a daemon thread (a platform member's boot; exports take minutes)."""
    thread = WorkerThread(target=_prebuild_quietly, daemon=True)
    thread.start()
    return thread


def forget_built() -> None:
    """Drop the memo (tests)."""
    with _built_lock:
        _built.clear()
