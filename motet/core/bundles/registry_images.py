"""
Motet - Removing the build registry's unused images

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Every publish and rebuild pushes an image to the stack's own registry
    (``MOTET_DEPLOYER_BUILD_REGISTRY``): hosted bundles' worker images,
    exec images and MCP servers' images. This module removes the ones
    nothing names any more, once they have gone unnamed for
    ``UNUSED_GRACE_SECONDS``, and has the registry free their layers.

    An image is in use while the bundle record mentions its digest
    anywhere (a package version of any owner, or an entry of a publisher's
    image index), a pinned image stack does, or an image in use lists it as
    one of its parts. The registry's own API lists tags only, and an image
    whose tag moved to a later build is still pinned by digest, so what the
    registry holds is read from its ``garbage-collect --dry-run``.

    The registry must take no push while it frees layers: it could free one
    a push just found there. ``guarded_push`` and the clean-up keep each
    other out through the platform Valkey.

Dependencies:
    - motet.core.bundles.bundle_record: every owner's package versions and image index entries, from Postgres
    - motet.core.bundles.bundle_image_build: the image name prefixes, and docker commands in the registry's container
    - motet.core.distributed.seats.stack_disks: the pinned image stacks
    - Platform Valkey: since when each image is unused, the pushes under way, the clean-up's lock
    - httpx: the registry's HTTP API (``MOTET_DEPLOYER_BUILD_REGISTRY_API``)

Usage:
    from motet.core.bundles.registry_images import guarded_push, remove_unused_images

    pin = guarded_push(lambda: push(ref), push_seconds=300)   # every push to the registry
    answer = remove_unused_images()                            # imf.bundles.registry_images, daily

Notes:
    - Only a registry that is part of the stack is cleaned: one with
      ``MOTET_DEPLOYER_BUILD_REGISTRY_API`` set, whose container this
      Docker engine runs. Any other is left to whoever runs it.
    - Only repositories Motet names (``motet-bundle-worker-*``,
      ``motet-mcp-*``, the exec images' prefix) are judged.
    - The registry must run with its layer cache off
      (``REGISTRY_STORAGE_CACHE_BLOBDESCRIPTOR`` empty, as both compose files
      set it): with it on, a push after a clean-up is told a freed layer is there.
    - A read that fails removes nothing. Marks lost with Valkey start the
      grace again.
    - An image is known by its digest. One that a stack or a bundle names in
      this registry by tag alone counts as unused: name it by digest.
    - A clean-up that was killed leaves its lock until it lapses
      (``CLEANING_SECONDS``): its command may still run in the registry's
      container for as long. A push waits ``CLEANING_WAIT_SECONDS`` for it,
      then fails and says so.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import structlog

from motet.core.distributed.redis_manager import DistributedLock, acquire_distributed_lock_sync, get_portal_redis_client
from motet.core.utils.redis_decode import redis_text
from motet.core.distributed.tenant_keys import product_key
from motet.core.workers.concurrency_primitives import worker_sleep

logger = structlog.get_logger(__name__)

ENV_REGISTRY_API = "MOTET_DEPLOYER_BUILD_REGISTRY_API"

# As long as the database backups reach back: a restored record names no image that is gone.
UNUSED_GRACE_SECONDS = 7 * 86400
# The most the registry's own command may take (dev-ovh's 30 images: 39 s, about 0.6 s an image).
COLLECT_SECONDS = 900
# How long a clean-up's lock lasts unless renewed, which it is before each step: longer than any one step takes.
CLEANING_SECONDS = COLLECT_SECONDS + 60
# How long a push waits for a clean-up before it fails.
CLEANING_WAIT_SECONDS = 600
# How long a clean-up waits for the pushes under way before it leaves the work to the next pass.
PUSHES_WAIT_SECONDS = 120

UNUSED_KEY = product_key("build_registry:unused")          # digest -> epoch it was first seen unused
PUSHES_KEY = product_key("build_registry:pushes")          # push -> epoch it has ended by, whatever became of it
CLEANING_KEY = product_key("build_registry:cleaning")      # the lock held while images and layers are removed
FREE_LAYERS_KEY = product_key("build_registry:free_layers")  # images were removed, their layers not yet

_COLLECT = ["registry", "garbage-collect", "/etc/docker/registry/config.yml"]
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_HELD = re.compile(r"^(\S+): marking manifest (sha256:[0-9a-f]{64})", re.MULTILINE)
_MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json",
))


class RegistryBusy(RuntimeError):
    """A push gave up waiting for a clean-up of the registry."""


def _client() -> Any:
    return get_portal_redis_client("build_registry")


def _api() -> str:
    return os.environ.get(ENV_REGISTRY_API, "").strip().rstrip("/")


def guarded_push(push: Callable[[], str], *, push_seconds: float) -> str:
    """Run ``push`` while no clean-up removes anything; what it pushed counts as in use from now.

    ``push`` returns the pin (``name@sha256:...``) and ends within
    ``push_seconds``. A clean-up under way is waited for, up to
    ``CLEANING_WAIT_SECONDS``.
    """
    if not _api():
        return push()
    client, me = _client(), uuid.uuid4().hex
    deadline = time.time() + CLEANING_WAIT_SECONDS
    while True:
        # Noted before the look: a clean-up sets its mark before it looks for pushes, so one of the two sees the other.
        client.zadd(PUSHES_KEY, {me: time.time() + push_seconds})
        if not client.exists(CLEANING_KEY):
            break
        client.zrem(PUSHES_KEY, me)
        if time.time() >= deadline:
            raise RegistryBusy(f"the image registry has been removing unused images for over {CLEANING_WAIT_SECONDS} s: "
                               "publish again in a few minutes")
        worker_sleep(1.0)
    try:
        pin = push()
        _unmark_pushed(client, pin)
        return pin
    finally:
        client.zrem(PUSHES_KEY, me)


def _unmark_pushed(client: Any, pin: str) -> None:
    """The image a push just put there, and each image it lists, starts its grace again if it is ever unused.

    A push of what the registry already holds changes nothing there, and no
    version names the image yet. When its parts cannot be read every mark
    goes: a later removal is late, never wrong.
    """
    name, _, digest = pin.rpartition("@")
    try:
        client.hdel(UNUSED_KEY, digest, *_parts(_api(), name.partition("/")[2], digest))
    except Exception as exc:
        logger.warning("build_registry_pushed_image_unread", image_ref=pin, error=str(exc), error_type=type(exc).__name__)
        client.delete(UNUSED_KEY)


def _begin_cleaning(client: Any) -> Optional[DistributedLock]:
    """Keep new pushes out and wait for the ones under way; None when they did not end in time."""
    lock = acquire_distributed_lock_sync("build_registry", CLEANING_KEY, uuid.uuid4().hex, ttl_seconds=CLEANING_SECONDS)
    if lock is None:
        return None
    deadline = time.time() + PUSHES_WAIT_SECONDS
    while client.zcount(PUSHES_KEY, time.time(), "+inf"):
        if time.time() >= deadline:
            lock.release_sync()
            return None
        worker_sleep(1.0)
    return lock


def _still_ours(lock: DistributedLock) -> None:
    """Renew the lock for the next step; raises when it lapsed, since a push may be under way now."""
    if not lock.renew_sync():
        raise RuntimeError("the clean-up's lock on the registry is gone: nothing more is removed in this pass")


def _http(method: str, api: str, repository: str, digest: str) -> Any:
    import httpx

    return httpx.request(method, f"{api}/v2/{repository}/manifests/{digest}", headers={"Accept": _MANIFEST_TYPES}, timeout=60.0)


def _parts(api: str, repository: str, digest: str) -> Set[str]:
    """The images an index lists; none for a plain image."""
    answer = _http("GET", api, repository, digest)
    answer.raise_for_status()
    return {str(m.get("digest")) for m in answer.json().get("manifests") or []}


class _Registry:
    """The stack's own registry: its HTTP API, and its command in its container."""

    def __init__(self, api: str, registry: str, backend: Any) -> None:
        self.api, self.backend = api, backend
        address, _, namespace = registry.partition("/")
        self.namespace = f"{namespace}/" if namespace else ""
        self.container = backend.container_on_port(address.rpartition(":")[2])

    def _collect(self, *flags: str) -> str:
        return str(self.backend.exec_in(self.container, [*_COLLECT[:2], *flags, _COLLECT[2]], timeout_s=COLLECT_SECONDS))

    def held(self) -> Dict[str, Set[str]]:
        """Every image of ours the registry holds, tagged or not: digest to the repositories it is in."""
        from motet.core.bundles.bundle_image_build import image_name_prefixes

        ours = tuple(f"{self.namespace}{prefix}-" for prefix in image_name_prefixes())
        out: Dict[str, Set[str]] = {}
        for repository, digest in _HELD.findall(self._collect("--dry-run")):
            if repository.startswith(ours):
                out.setdefault(digest, set()).add(repository)
        return out

    def parts(self, repository: str, digest: str) -> Set[str]:
        return _parts(self.api, repository, digest)

    def remove(self, repository: str, digest: str) -> None:
        answer = _http("DELETE", self.api, repository, digest)
        if answer.status_code != 404:
            answer.raise_for_status()

    def free_layers(self) -> None:
        self._collect()


def _named() -> Tuple[Set[str], int]:
    """Every digest the bundle record or a pinned stack mentions, and how many package versions were read."""
    from motet.core.bundles.bundle_record import get_bundle_record
    from motet.core.distributed.seats.stack_disks import pinned_stack_refs

    record = get_bundle_record()
    versions = record.all_packages()
    mentions: Iterable[Any] = (*versions, *record.all_images(), list(pinned_stack_refs()))
    return {digest for row in mentions for digest in _DIGEST.findall(json.dumps(row, default=str))}, len(versions)


def _unused(registry: _Registry, held: Dict[str, Set[str]]) -> Tuple[Set[str], int]:
    """The held images nothing in use needs, and how many package versions were read."""
    named, versions = _named()
    keep = named & set(held)
    look = set(keep)
    while look:
        digest = look.pop()
        parts = registry.parts(min(held[digest]), digest) & set(held)
        look |= parts - keep
        keep |= parts
    return set(held) - keep, versions


def _marks(client: Any) -> Dict[str, float]:
    return {redis_text(k): float(redis_text(v)) for k, v in (client.hgetall(UNUSED_KEY) or {}).items()}


def remove_unused_images(*, backend: Any = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Remove the images nothing has named for ``UNUSED_GRACE_SECONDS`` and free their layers."""
    from motet.core.bundles.bundle_image_build import _registry as build_registry, default_backend

    address, api = build_registry(), _api()
    if not address or not api:
        return {"status": "skipped", "reason": f"the registry is not this stack's ({ENV_REGISTRY_API} is not set)"}
    registry = _Registry(api, address, backend or default_backend())
    if not registry.container:
        return {"status": "skipped", "reason": "this Docker engine does not run the registry"}

    client, at = _client(), float(now if now is not None else time.time())
    held = registry.held()
    unused, versions = _unused(registry, held)
    if not versions:
        return {"status": "skipped", "reason": "the bundle record has no package version", "images": len(held)}
    marks = _marks(client)
    if unmark := [digest for digest in marks if digest not in unused]:
        client.hdel(UNUSED_KEY, *unmark)
    if new := {digest: at for digest in unused if digest not in marks}:
        client.hset(UNUSED_KEY, mapping=new)

    def due(candidates: Set[str]) -> List[str]:
        return sorted(d for d, since in _marks(client).items() if d in candidates and at - since >= UNUSED_GRACE_SECONDS)

    answer = {"status": "success", "images": len(held), "unused": len(unused), "removed": 0, "waiting": 0}
    waiting = due(unused)
    if not waiting and not client.exists(FREE_LAYERS_KEY):
        return answer
    lock = _begin_cleaning(client)
    if lock is None:
        logger.info("build_registry_cleaning_put_off", waiting=len(waiting))
        return {**answer, "waiting": len(waiting)}
    try:
        # Read again now that no push can land: one that ended meanwhile took its mark off, or a version names it.
        remove = due(_unused(registry, held)[0])
        client.set(FREE_LAYERS_KEY, "1")
        for digest in remove:
            for repository in sorted(held[digest]):
                _still_ours(lock)
                registry.remove(repository, digest)
        _still_ours(lock)
        registry.free_layers()
        client.delete(FREE_LAYERS_KEY)
        if remove:
            client.hdel(UNUSED_KEY, *remove)
    finally:
        lock.release_sync()
    logger.info("build_registry_images_removed", removed=len(remove), images=len(held), digests=remove[:50])
    return {**answer, "removed": len(remove)}


__all__ = ["ENV_REGISTRY_API", "RegistryBusy", "UNUSED_GRACE_SECONDS", "guarded_push", "remove_unused_images"]
