"""
Motet - Rebuild every installed hosted bundle on this release's runtimes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A hosted bundle's worker image holds everything its bundle process
    imports: the SDK of the release that built it and its packages, for
    one runtime's interpreter. A release with a new interpreter, a new
    base or a new set of runtimes (``motet_sdk.bundle_runtimes``) leaves
    the installed versions on images built for the old one. This is the
    operator's rebuild: each installed hosted version's stored package is
    put through publish's own steps on this release (the publishable
    check, lint, the image build on its runtime's base with this release's
    SDK, the audit, describe), as its publisher, and every install of it
    is kept on the result.

    - A package that names no runtime rebuilds on the default runtime; one
      that names a runtime this release runs, on that runtime. Its content
      version stays: the new pin and descriptors are written into the
      catalog of every registry that holds the version.
    - A package that names a runtime this release does not run is reported
      as ``needs its publisher: names <runtime>`` and left as it is,
      unless the caller maps the runtime (``--runtime-map node24=node26``).
      A mapped package's ``config/exec.yaml`` is rewritten to the mapped
      runtime, so its content and its content version change: the changed
      package is published as a new version of the same publisher's
      bundle, with the old version's manifest version, source and
      ``available_to``, and each owner's install is moved to it with the
      targeting, follow, seat and schedule choices it had. The report and
      the new version's catalog say the package was changed.
    - A version whose recorded content key is the one this release would
      build now (same runtime, base and SDK) and whose pin is reachable is
      skipped, so a second run changes no record. Its packages disk is
      asked for again, so a second run makes an export the first could not.
    - A version that fails (lint, the build, the audit, describe) is
      reported with its error, and its installs and records stay as they
      were: nothing is written before the build and describe succeed.
    - ``dry_run`` builds and describes and writes nothing to a registry.

    After a version's records are written its packages disk is exported
    (Firecracker) and the version is propagated to its owners
    (``deploy._propagate_version``): its discovery source (written again
    from the rebuilt descriptors), its surfaces and declared schedules,
    and one converge round of their live workers.
    No seat is started, stopped or re-minted here: a seat takes the new
    pin at its next start.

Dependencies:
    - motet.core.bundles.base_check: the installed hosted packages, once each
    - motet.core.bundles.deploy: publish's steps (catalog, publishable,
      lint, ``_build_bundle_images``, the pinned catalog, the packages
      disk, propagate)
    - motet.core.bundles.bundle_image_build: the content key a publish
      would give now, and whether a pin is reachable
    - motet.core.bundles.bundle_registry: package records, installs, stored bytes
    - motet.core.distributed.tenant_valkey_sleep: sleeping owners held awake for the run
    - motet_sdk.bundle_runtimes: the runtimes this release runs

Usage:
    # In the platform service (it reaches Docker, the registry and the store):
    python -m motet.core.bundles.rebuild --dry-run
    python -m motet.core.bundles.rebuild --publisher acme --bundle sales
    python -m motet.core.bundles.rebuild --runtime-map node24=node26

    from motet.core.bundles.rebuild import rebuild_installed_bundles
    report = rebuild_installed_bundles(redis_client, runtime_map={"node24": "node26"}, dry_run=True)

Notes:
    - A version is rebuilt once however many owners run it: the key is the
      publisher, the bundle and its content version. Two publishers'
      bundles of one name are two versions, each rebuilt as its publisher.
    - A runtime map entry names a runtime this release does not run and
      one of the same language that it does; anything else is refused
      before a version is read.
    - A dry run still builds and pushes the image to the build registry
      (describe runs in it); it reads the publisher's image index and
      records nothing in it.
    - An owner whose install changed while its version was rebuilt
      (another version, another publisher) keeps what it has and is named
      in ``left`` on the version's result.
    - A sleeping owner's Valkey is held and woken for the run and put back
      to sleep after it (``woken`` in the report), as the base check does.
    - Each result says what the version recorded before the rebuild and
      what it was rebuilt on, as separate fields: ``from_runtime`` is the
      catalog's own ``exec.runtime`` (None when it records none, never the
      default it ran on), ``from_built_runtime`` the runtime its pinned
      image's build record names (None when none), ``runtime`` the one it
      was rebuilt on.
    - The command line prints one ``BUNDLE_REBUILD {json}`` line and exits
      0 when every version was rebuilt or skipped, 1 when one failed or
      needs its publisher, 2 when the rebuild could not run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

import structlog

logger = structlog.get_logger(__name__)

REPORT_MARKER = "BUNDLE_REBUILD"
HOLDER = "bundle-rebuild"
_HOLD_TTL_S = 4 * 3600
# The catalog key a rebuilt version carries: when, from what, and whether its package was changed.
REBUILT_KEY = "rebuilt"
REBUILT_BY = "rebuild-bundles"
NEEDS_PUBLISHER = "needs its publisher"
_ROW_KEYS = ("bundle_id", "bundle_version", "targeting", "extracted_at")


class RebuildRefused(RuntimeError):
    """A version the rebuild leaves as it is, with the reason."""


def parse_runtime_map(pairs: Iterable[str]) -> Dict[str, str]:
    """``["node24=node26"]`` as ``{"node24": "node26"}``; ValueError for an entry that is not such a rewrite.

    The left side is a runtime this release does not run, the right side
    one of the same language that it does.
    """
    from motet_sdk.bundle_runtimes import BUNDLE_RUNTIMES, runtime_language

    mapped: Dict[str, str] = {}
    for pair in pairs:
        old, sep, new = str(pair or "").partition("=")
        old, new = old.strip(), new.strip()
        if not sep or not old or not new:
            raise ValueError(f"runtime map entry {pair!r} is not OLD=NEW (node24=node26)")
        if new not in BUNDLE_RUNTIMES:
            raise ValueError(f"runtime map entry {pair!r}: {new} is not a runtime this release runs "
                             f"({', '.join(BUNDLE_RUNTIMES)})")
        if old in BUNDLE_RUNTIMES:
            raise ValueError(f"runtime map entry {pair!r}: this release runs {old}; nothing to map")
        if runtime_language(old) != runtime_language(new):
            raise ValueError(f"runtime map entry {pair!r}: {old} and {new} are not the same language")
        mapped[old] = new
    return mapped


def recorded_runtimes(catalog: Optional[Dict[str, Any]]) -> Dict[str, Optional[str]]:
    """What a version's catalog itself records: ``from_runtime`` (``exec.runtime``) and ``from_built_runtime``
    (``exec.worker_build.runtime``, what its pinned image was built for); each None when the catalog names none.

    Not the default a version that names none runs on: that is the
    release's, and it may have changed since the version was built.
    """
    from motet_sdk.bundle_runtimes import RUNTIME_KEY

    exec_meta = dict((catalog or {}).get("exec") or {})
    built = dict(exec_meta.get("worker_build") or {})
    return {"from_runtime": str(exec_meta.get(RUNTIME_KEY) or "").strip() or None,
            "from_built_runtime": str(built.get("runtime") or "").strip() or None}


def named_runtime(bundle_files: Dict[str, bytes]) -> str:
    """The runtime a package's ``config/exec.yaml`` names, as written; "" when it names none."""
    from motet_sdk.bundle_build import exec_config
    from motet_sdk.bundle_runtimes import RUNTIME_KEY

    return str(exec_config(bundle_files).get(RUNTIME_KEY) or "").strip()


def with_runtime(bundle_files: Dict[str, bytes], old: str, new: str) -> Dict[str, bytes]:
    """The package's files with ``runtime: old`` in its ``config/exec.yaml`` rewritten to ``new``.

    Only that line changes. Raises ``RebuildRefused`` when the file does
    not then name ``new`` (the runtime is written some way the rewrite
    does not read).
    """
    from motet_sdk.bundle_runtimes import RUNTIME_KEY
    from motet_sdk.bundle_types import EXEC_FILES

    line = re.compile(rf"^(\s*{RUNTIME_KEY}\s*:\s*)(['\"]?){re.escape(old)}\2(\s*(?:#.*)?)$", re.MULTILINE)
    changed = dict(bundle_files)
    for name in EXEC_FILES:
        raw = bundle_files.get(name)
        if raw is None:
            continue
        changed[name] = line.sub(lambda m: f"{m.group(1)}{m.group(2)}{new}{m.group(2)}{m.group(3)}",
                                 raw.decode("utf-8")).encode("utf-8")
        break
    if named_runtime(changed) != new:
        raise RebuildRefused(f"its config/exec.yaml could not be rewritten from {old} to {new}")
    return changed


class _ReadOnlyImageIndex:
    """The publisher's image index for a dry run: pins are found, none is recorded."""

    def __init__(self, redis_client: Any, publisher: str) -> None:
        self.redis_client = redis_client
        self.publisher = publisher

    def get(self, content_key: str) -> Optional[Dict[str, Any]]:
        from motet.core.bundles import bundle_registry as registry

        return registry.get_image(self.redis_client, self.publisher, content_key)

    def put(self, content_key: str, entry: Dict[str, Any]) -> None:
        logger.info("bundle_rebuild_dry_run_image_not_indexed", publisher=self.publisher, content_key=content_key)


# --- publish's steps, as the rebuild runs them (each one a seam a test replaces) ---


def _source_catalog(bundle_id: str, bundle_files: Dict[str, bytes], publisher: str) -> Dict[str, Any]:
    """The package's catalog from its files, held to what this stack can run (publish's check)."""
    from motet.core.bundles.deploy import _extract_bundle_catalog, _parse_and_validate_manifest, _require_publishable

    _manifest, declared = _parse_and_validate_manifest(bundle_files)
    if declared != bundle_id:
        raise RebuildRefused(f"its stored manifest names {declared!r}, not {bundle_id!r}")
    from motet.core.bundles.bundle_lint import publishing_as

    with publishing_as(publisher):
        catalog: Dict[str, Any] = _extract_bundle_catalog(bundle_id, bundle_files)
    _require_publishable(bundle_id, catalog, publisher, draft_ok=True)
    return catalog


def _lint(bundle_id: str, bundle_files: Dict[str, bytes], publisher: str = "") -> None:
    """Publish's lint gate, as ``publisher`` publishes; a fatal finding raises ``BundleDeployError`` with the
    findings."""
    from motet.core.bundles.deploy import _lint_gate

    _lint_gate(bundle_files, bundle_id, motet=None, publisher=publisher)


def _build(redis_client: Any, publisher: str, bundle_id: str, bundle_version: str, catalog: Dict[str, Any],
           artifact_bytes: bytes, *, dry_run: bool) -> Dict[str, Any]:
    """Publish's image stage: the exec and worker images built (or reused by content key), audited and pinned,
    and the bundle described in its worker image. Returns the pinned catalog."""
    from motet.core.bundles.deploy import _build_bundle_images, _enforce_publish_digest_pinning
    from motet.core.bundles.deploy_models import PublishBundleData

    data = PublishBundleData(bundle_id=bundle_id, bundle_version=bundle_version, bundle_ref="",
                             source_fingerprint="", artifact_b64="", targeting=None, manifest_version=None,
                             catalog=catalog, publisher=publisher)
    index = _ReadOnlyImageIndex(redis_client, publisher) if dry_run else None
    pinned = _build_bundle_images(redis_client, None, data, publisher, artifact_bytes, "", image_index=index)
    pinned = dict(pinned or {})
    _enforce_publish_digest_pinning(bundle_id, pinned.get("exec") or {})
    return pinned


def _current_key(bundle_id: str, bundle_files: Dict[str, bytes], exec_meta: Dict[str, Any]) -> str:
    from motet.core.bundles.bundle_image_build import current_worker_content_key

    return current_worker_content_key(bundle_id=bundle_id, bundle_files=bundle_files, exec_meta=exec_meta)


def _pin_reachable(image_ref: str) -> bool:
    from motet.core.bundles.bundle_image_build import default_backend

    return bool(default_backend().ensure_local(image_ref))


def _export_disk(bundle_id: str, exec_meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    from motet.core.bundles.deploy import _export_bundle_packages_disk

    return _export_bundle_packages_disk(bundle_id, exec_meta)


def _propagate(redis_client: Any, bundle_id: str, owners: List[str]) -> Dict[str, Any]:
    """The version's discovery, surfaces and schedules written for ``owners`` and their live workers converged.

    Each owner's discovery marker for the bundle is dropped first: a
    rebuilt version may keep its content version while its descriptors
    come from a new describe, and a marker that names the version would
    leave the old source in the catalog.
    """
    from motet.core.bundles import bundle_discovery
    from motet.core.bundles import registry_views as views
    from motet.core.bundles.bundle_converge import _status_of
    from motet.core.bundles.bundle_registry_ops import _set_install_status
    from motet.core.bundles.deploy import _propagate_version

    for owner in owners:
        redis_client.hdel(bundle_discovery.versions_key(bundle_discovery.scope_of_owner(owner)), bundle_id)
    entry = views.fleet_entry(redis_client, bundle_id, owners) or {}
    outcome: Dict[str, Any] = _propagate_version(None, redis_client, bundle_id, entry)
    acked, behind = list(outcome.get("acked") or []), [*(outcome.get("failed") or []), *(outcome.get("pending") or [])]
    if acked or behind:
        _set_install_status(redis_client, bundle_id, list(outcome.get("owners") or owners), _status_of(acked, behind))
    return {k: outcome.get(k) for k in ("acked", "failed", "pending", "discovery_failed", "surfaces_error")
            if outcome.get(k)}


def _running_seats(bundle_id: str, owners: List[str]) -> List[str]:
    from motet.core.bundles.deploy import _running_bundle_seat_tenants

    return _running_bundle_seat_tenants(bundle_id, owners)


class Steps:
    """What the rebuild calls for each version: publish's own steps by default, fakes in a test."""

    def __init__(self, **replaced: Callable[..., Any]) -> None:
        from motet.core.bundles.bundle_registry import fetch_package_bytes

        self.fetch: Callable[..., Optional[bytes]] = fetch_package_bytes
        self.source_catalog: Callable[..., Dict[str, Any]] = _source_catalog
        self.lint: Callable[..., None] = _lint
        self.build: Callable[..., Dict[str, Any]] = _build
        self.current_key: Callable[..., str] = _current_key
        self.pin_reachable: Callable[[str], bool] = _pin_reachable
        self.export_disk: Callable[..., Optional[Dict[str, Any]]] = _export_disk
        self.propagate: Callable[..., Dict[str, Any]] = _propagate
        self.running_seats: Callable[..., List[str]] = _running_seats
        for name, fn in replaced.items():
            if not hasattr(self, name):
                raise TypeError(f"no rebuild step named {name!r}")
            setattr(self, name, fn)


# --- one version ---


def _error_text(exc: BaseException) -> str:
    """The error as the report says it: its type and message, and a lint failure's first findings."""
    text = f"{type(exc).__name__}: {exc}"
    details = getattr(exc, "details", None) or {}
    findings = [f"{e.get('file') or e.get('path') or '?'}: {e.get('message') or e.get('code') or e}"
                for e in (details.get("lint_errors") or []) if isinstance(e, dict)]
    if findings:
        text += " (" + "; ".join(findings[:5]) + (f"; and {len(findings) - 5} more" if len(findings) > 5 else "") + ")"
    return text


def _already_current(steps: Steps, bundle_id: str, bundle_files: Dict[str, bytes], fresh: Dict[str, Any],
                     stored: Dict[str, Any], runtime: str) -> bool:
    """Whether the stored version's image is the one this release would build now, and reachable."""
    from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY
    from motet_sdk.bundle_runtimes import RUNTIME_KEY

    stored_exec = dict(stored.get("exec") or {})
    pin, recorded = str(stored_exec.get("worker_image_ref") or ""), str(stored_exec.get("worker_content_key") or "")
    if not pin or not recorded or str(stored_exec.get(RUNTIME_KEY) or "") != runtime:
        return False
    if not stored.get(HOSTED_DESCRIPTORS_KEY):
        return False
    try:
        key = steps.current_key(bundle_id, bundle_files, dict(fresh.get("exec") or {}))
    except Exception as exc:
        # Not a reason to skip: the build that follows reports what is wrong (no base, no lockfile).
        logger.warning("bundle_rebuild_content_key_unknown", bundle=bundle_id, error=str(exc),
                       error_type=type(exc).__name__)
        return False
    return key == recorded and steps.pin_reachable(pin)


def _stored_content(pinned: Dict[str, Any], stored: Dict[str, Any], rebuilt: Dict[str, Any]) -> Dict[str, Any]:
    """The catalog a rebuilt version stores: the pinned one, the dependency versions its publish recorded, and
    the rebuild's own record."""
    from motet.core.bundles.dependencies import DEPENDS_ON_VERSIONS

    content = {k: v for k, v in pinned.items() if k not in _ROW_KEYS}
    if DEPENDS_ON_VERSIONS in stored and DEPENDS_ON_VERSIONS not in content:
        content[DEPENDS_ON_VERSIONS] = stored[DEPENDS_ON_VERSIONS]
    content[REBUILT_KEY] = rebuilt
    return content


def _move_installs(redis_client: Any, package: Dict[str, Any], new_version: str, store: Any) -> Dict[str, List[str]]:
    """Move each owner's install of the old version to ``new_version``, keeping what the install chose.

    Returns ``moved`` and ``left`` (owners whose install is no longer the
    old version of this publisher's bundle: they keep what they have).
    """
    from motet.core.bundles import bundle_registry as registry

    name, publisher, old_version = package["name"], package["publisher"], package["bundle_version"]
    moved: List[str] = []
    left: List[str] = []
    shared = False
    for owner in package["owners"]:
        held = registry.get_install(redis_client, owner, name)
        if held is None or held.publisher != publisher or held.bundle_version != old_version:
            left.append(owner)
            continue
        registry.install_package(
            redis_client, tenant_id=owner, publisher=publisher, name=name, bundle_version=new_version,
            targeting=dict(held.targeting), shared=held.shared, installed_by=REBUILT_BY, store=store,
        )
        shared = shared or held.shared
        moved.append(owner)
    if shared:
        # Tenants the platform's shared install reaches later take the new version at their next seat start.
        registry.bump_shared_generation(redis_client)
    return {"moved": moved, "left": left}


def _rebuild_one(redis_client: Any, package: Dict[str, Any], *, runtime_map: Dict[str, str], dry_run: bool,
                 steps: Steps, store: Any) -> Dict[str, Any]:
    """Rebuild one installed version; its result (``outcome``: rebuilt, skipped or failed)."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.bundle_artifact import _artifact_to_bundle_files, _package_artifact
    from motet_sdk.bundle_runtimes import BUNDLE_RUNTIMES, DEFAULT_RUNTIME

    name, publisher, version = package["name"], package["publisher"], package["bundle_version"]
    out: Dict[str, Any] = {k: package[k] for k in ("publisher", "name", "bundle_version", "manifest_version", "owners")}
    # What the version recorded before the rebuild, never the default it ran on (``recorded_runtimes``).
    out.update(from_runtime=package.get("recorded_runtime") or None,
               from_built_runtime=package.get("built_runtime") or None, from_image=package.get("image_ref") or "")
    started = time.monotonic()
    stage, wrote = "read", False
    try:
        if package["record_missing"]:
            raise RebuildRefused("the install names a package version whose record is not there")
        # The publisher's own record when it still holds the version, else the reading owner's copy of it.
        record = (registry.get_package(redis_client, publisher, name, version)
                  or registry.get_package(redis_client, package["read_from"], name, version))
        data = steps.fetch(redis_client, package["read_from"], name, version)
        if record is None or data is None:
            raise RebuildRefused("the package's stored bytes are not there")
        files = _artifact_to_bundle_files(data)
        stored = dict(record.catalog or {})
        out.update(recorded_runtimes(stored))

        named = named_runtime(files)
        changed = False
        if named and named not in BUNDLE_RUNTIMES:
            if named not in runtime_map:
                out["needs_publisher"] = True
                raise RebuildRefused(f"{NEEDS_PUBLISHER}: names {named}")
            files = with_runtime(files, named, runtime_map[named])
            changed = True
        runtime = named_runtime(files) or DEFAULT_RUNTIME
        out["runtime"] = runtime

        stage = "catalog"
        fresh = steps.source_catalog(name, files, publisher)
        if not changed and _already_current(steps, name, files, fresh, stored, runtime):
            out.update(outcome="skipped", image_ref=out["from_image"],
                       reason="already built for this release's base and SDK")
            if not dry_run:
                # Its packages disk is asked for again: an export that failed on the first run is made by a second.
                out["packages_disk"] = _disk_answer(steps.export_disk(name, dict(stored.get("exec") or {})))
            return out
        stage = "lint"
        steps.lint(name, files, publisher)

        artifact = _package_artifact(files) if changed else data
        new_version = hashlib.sha256(artifact).hexdigest() if changed else version
        if changed and registry.is_withdrawn(redis_client, publisher, name, new_version):
            raise RebuildRefused(f"{publisher} withdrew the version the changed package would be")
        stage = "build"
        pinned = steps.build(redis_client, publisher, name, new_version, fresh, artifact, dry_run=dry_run)
        new_exec = dict(pinned.get("exec") or {})
        out.update(image_ref=str(new_exec.get("worker_image_ref") or ""), package_changed=changed,
                   sdk=((pinned.get("bundle_process") or {}).get("sdk") or {}).get("version"),
                   commands=len(pinned.get("commands") or []), tools=len(pinned.get("tools") or []))
        if changed:
            out.update(new_version=new_version, runtime_map={named: runtime},
                       note=f"the stored package was changed: config/exec.yaml runtime {named} -> {runtime}; "
                            f"published as a new version")
        if dry_run:
            out.update(outcome="rebuilt", dry_run=True)
            return out

        rebuilt = {"at": time.time(), "by": REBUILT_BY, "runtime": runtime, "from_runtime": out["from_runtime"],
                   "from_image": out["from_image"], "package_changed": changed,
                   **({"from_version": version, "runtime_map": {named: runtime}} if changed else {})}
        content = _stored_content(pinned, stored, rebuilt)
        stage, wrote = "store", True
        out["packages_disk"] = _disk_answer(steps.export_disk(name, new_exec))
        if changed:
            registry.publish_package(
                redis_client, owner=publisher, name=name, bundle_version=new_version, artifact_bytes=artifact,
                manifest_version=record.manifest_version, bundle_ref=record.bundle_ref,
                source_fingerprint=record.source_fingerprint, catalog=content, published_by=REBUILT_BY,
                available_to=list(record.available_to) or [registry.AVAILABLE_TO_ALL], store=store,
            )
            stage = "install"
            out.update(_move_installs(redis_client, package, new_version, store))
            owners = list(out["moved"])
        else:
            from motet.core.bundles.bundle_catalog import _store_catalog

            _store_catalog(redis_client, name, version, content, publisher=publisher)
            owners = list(package["owners"])
        out["outcome"] = "rebuilt"
        logger.info("bundle_rebuilt", bundle=name, publisher=publisher, bundle_version=version,
                    new_version=new_version if changed else None, runtime=runtime, from_runtime=out["from_runtime"],
                    worker_image_ref=out["image_ref"], from_image=out["from_image"], package_changed=changed,
                    owners=owners)
        _after_store(redis_client, steps, name, owners, out)
    except Exception as exc:
        out.update(outcome="failed", error=_error_text(exc), stage=stage,
                   stderr_tail=str((getattr(exc, "details", None) or {}).get("stderr_tail") or "")[-1500:])
        if wrote:
            out["partly_written"] = True
        fields = dict(bundle=name, publisher=publisher, bundle_version=version, owners=out["owners"],
                      stage=stage, partly_written=wrote, error=out["error"])
        if isinstance(exc, RebuildRefused):
            logger.warning("bundle_rebuild_failed", **fields)
        else:
            logger.error("bundle_rebuild_failed", exc_info=True, **fields)
    finally:
        out["seconds"] = round(time.monotonic() - started, 2)
    return out


def _disk_answer(answer: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the report keeps of a packages disk export: whether it worked, the file, the error."""
    if answer is None:
        return None
    return {k: answer.get(k) for k in ("success", "file", "error") if answer.get(k) is not None}


def _after_store(redis_client: Any, steps: Steps, name: str, owners: List[str], out: Dict[str, Any]) -> None:
    """Propagate a rebuilt version to its owners and name the seats still running the old image.

    The records are written by now, so a failure here is reported on the
    rebuilt version (``propagate_error``), not as a failed rebuild: the
    owners' workers converge on the records at their next sync, and
    ``core.propagate_bundle`` writes the discovery again.
    """
    try:
        out["propagated"] = steps.propagate(redis_client, name, owners) if owners else {}
    except Exception as exc:
        out["propagate_error"] = _error_text(exc)
        logger.error("bundle_rebuild_propagate_failed", bundle=name, owners=owners, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
    try:
        running = steps.running_seats(name, owners)
    except Exception as exc:
        logger.warning("bundle_rebuild_running_seats_unreadable", bundle=name, owners=owners, error=str(exc),
                       error_type=type(exc).__name__)
        return
    if running:
        # They hold the old image's packages until they next start.
        out["running_seats"] = running


# --- every installed version ---


def rebuild_installed_bundles(
    redis_client: Any,
    *,
    runtime_map: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
    publishers: Iterable[str] = (),
    bundles: Iterable[str] = (),
    steps: Optional[Steps] = None,
    store: Any = None,
) -> Dict[str, Any]:
    """Rebuild every installed hosted version on this release's runtimes; the report.

    ``publishers`` and ``bundles`` narrow the versions (empty is all).
    ``runtime_map`` rewrites a runtime this release does not run in a
    stored package (``parse_runtime_map``). The report holds ``checked``
    and the versions ``rebuilt``, ``skipped`` and ``failed`` (each with its
    name, publisher, owners; a failed one with its ``error`` and ``stage``),
    ``dry_run`` and the owners ``woken``.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.base_check import installed_hosted_packages
    from motet.core.bundles.bundle_image_build import ENV_BUNDLE_BASE_IMAGE
    from motet.core.distributed.tenant_valkey_sleep import held_awake

    steps = steps or Steps()
    mapped = dict(runtime_map or {})
    only_publishers = {registry.normalize_owner(p) for p in publishers if str(p or "").strip()}
    only_bundles = {str(b).strip().lower() for b in bundles if str(b or "").strip()}
    started = time.monotonic()
    with held_awake(registry.registry_owners(redis_client), holder=HOLDER, cause="bundle_rebuild",
                    ttl_seconds=_HOLD_TTL_S) as woken:
        if woken:
            logger.info("bundle_rebuild_woke_owners", owners=woken)
        packages = [p for p in installed_hosted_packages(redis_client)
                    if (not only_publishers or p["publisher"] in only_publishers)
                    and (not only_bundles or str(p["name"]).lower() in only_bundles)]
        # One at a time: a build holds the engine, and a version's writes are its own.
        results = [_rebuild_one(redis_client, p, runtime_map=mapped, dry_run=dry_run, steps=steps, store=store)
                   for p in sorted(packages, key=lambda p: (p["publisher"], p["name"], p["bundle_version"]))]
    by_outcome: Dict[str, List[Dict[str, Any]]] = {"rebuilt": [], "skipped": [], "failed": []}
    for result in results:
        by_outcome[result["outcome"]].append(result)
    report = {"base_image": os.environ.get(ENV_BUNDLE_BASE_IMAGE, ""), "dry_run": dry_run, "runtime_map": mapped,
              "checked": len(results), **by_outcome, "woken": woken, "seconds": round(time.monotonic() - started, 2)}
    logger.info("bundle_rebuild_done", dry_run=dry_run, checked=report["checked"], rebuilt=len(by_outcome["rebuilt"]),
                skipped=len(by_outcome["skipped"]), failed=len(by_outcome["failed"]), seconds=report["seconds"])
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="motet.core.bundles.rebuild",
        description="Rebuild every installed hosted bundle version on this release's runtimes.")
    parser.add_argument("--dry-run", action="store_true", help="build and describe; write nothing to a registry")
    parser.add_argument("--publisher", action="append", default=[], help="only this publisher's versions (repeatable)")
    parser.add_argument("--bundle", action="append", default=[], help="only this bundle's versions (repeatable)")
    parser.add_argument("--runtime-map", action="append", default=[], metavar="OLD=NEW",
                        help="rewrite a runtime this release does not run in a stored package's config/exec.yaml "
                             "(node24=node26); the changed package is published as a new version (repeatable)")
    args = parser.parse_args(argv)
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        report = rebuild_installed_bundles(
            get_sync_redis_client(), runtime_map=parse_runtime_map(args.runtime_map), dry_run=args.dry_run,
            publishers=args.publisher, bundles=args.bundle)
    except Exception as exc:
        logger.error("bundle_rebuild_could_not_run", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        print(f"{REPORT_MARKER} " + json.dumps({"dry_run": args.dry_run, "error": f"{type(exc).__name__}: {exc}"}))
        return 2
    print(f"{REPORT_MARKER} " + json.dumps(report, default=str))
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
