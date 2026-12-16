"""
Motet - Check every installed hosted bundle on its runtime's new base

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    A Firecracker bundle seat runs the bundle process on its golden's
    interpreter for the bundle's runtime (``/opt/python/<minor>``,
    ``/opt/node/<major>``), with the bundle's own packages (its pinned
    image's ``/opt/bundle``, which hold its SDK). A deploy that patches an
    interpreter, or changes the interface versions the runtime serves,
    therefore changes what every installed bundle runs on at its next seat
    start. This check runs each installed hosted package's describe the
    way such a seat would: the package's stored files and its image's own
    packages, on the new build's base for its runtime, found beside the
    ``bundle-base`` ref (``bundle-base:py3.14-<tag>`` for ``python3.14``,
    ``bundle-base-node:26-<tag>`` for ``node26``; a runtime's own variable,
    ``runtime_base_env``, names its base outright). A package whose describe fails (an import error on the
    new interpreter, a protocol or interface version the runtime no longer
    serves) is reported with the error.

    A deploy runs it before it cuts a host's new goldens and stops when a
    package fails; an operator can run it alone at any time.

    A version recorded on a runtime this release does not run fails
    without a describe, and a version that fails on an image built for
    another runtime or another base is marked too (``needs_rebuild``): the
    installed-bundles rebuild (``motet.core.bundles.rebuild``) builds such
    a version on this release.

Dependencies:
    - motet.core.bundles.bundle_registry: the owners, their installs, the
      package rows and their stored bytes
    - motet.core.bundles.bundle_artifact: the package's files from its bytes
    - motet_sdk.bundle_build.describe: the describe run (Docker)
    - motet.core.workers.concurrency_primitives: describes side by side
    - motet.core.distributed.tenant_valkey_sleep: the owners whose Valkey
      sleeps, their wake before the check and their sleep after it
    - motet.core.distributed.seats.registry: the hold that keeps them awake meanwhile
    - motet.core.bundles.bundle_record: the installs and packages as the record holds them (no tenant Valkey)
    - motet.core.distributed.tenant_valkeys: the platform Valkey that holds the last passed key

Usage:
    # In the platform service (it reaches Docker, the registry and the store):
    python -m motet.core.bundles.base_check                  # MOTET_BUNDLE_BASE_IMAGE
    python -m motet.core.bundles.base_check --base <bundle-base ref>
    python -m motet.core.bundles.base_check --use-record      # skip when the inputs match the last pass
    python -m motet.core.bundles.base_check --use-record --force   # run in full, record a pass

    from motet.core.bundles.base_check import check_installed_bundles
    report = check_installed_bundles(redis_client, base_image)   # wakes sleeping owners for its span

Notes:
    - A package is checked once however many owners run it: the key is the
      publisher, the bundle and its content version.
    - Every package is described with its image's packages: a bundle of
      any runtime carries its SDK there. Packages on one image (bundles
      with the same requirement set) are each described, since each has
      its own code.
    - An install whose package record or stored bytes are not there fails
      the check: no seat could load it either. A version without code is
      not hosted and is not checked.
    - A failed result carries ``needs_rebuild`` when its version is
      recorded on a runtime this release does not run, or its pinned image
      was built for another runtime or on another base than the one it was
      described on.
    - Every owner's installs are read, a sleeping tenant's too: its next
      wake starts seats on the goldens the check guards. An owner whose
      Valkey sleeps (``asleep_now``) is held from the idle sweep
      (``bundle-base-check``) and woken before the read (``wake_asleep``,
      which raises when one does not wake: the check could not run), and
      put back to sleep after it (``sleep_now``; one that stays up is the
      idle sweep's). The report names them (``woken``).
    - The outcome of a describe is decided by: each runtime's base image
      (its image id, found beside the base ref), each installed hosted
      version (owner, publisher, name, content version, package bytes and
      the catalog's runtime and pinned image, with that image's id) and the
      protocol and interface this platform serves. ``check_inputs`` reads all
      of it from the record (Postgres) and docker, never from a tenant's
      Valkey, so it wakes no one, and digests it to one key. A pass stores
      the key in the platform Valkey (``PASSED_KEY``, no expiry; a lost or
      unreadable record is a run). With ``--use-record`` a matching key
      skips the describes and the wakes (``skipped`` in the report);
      ``--force`` runs regardless. A failed run, or one that could not run,
      records nothing. The key is read before the describes, so a change
      during the run (checked again afterwards) is not recorded as checked.
      An image docker does not have has no id: the inputs are unreadable,
      the check runs in full and records nothing. The describes
      (``docker create``) use the local image and pull only a missing one,
      so the id in the key is the id of the image they ran on.
    - The command line prints one ``BUNDLE_BASE_CHECK {json}`` line and
      exits 0 when every package describes, 1 when one does not and 2 when
      the check could not run. ``MOTET_BUNDLE_BASE_CHECK_PARALLEL`` (4)
      bounds the describes at once.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional

import structlog

from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

ENV_PARALLEL = "MOTET_BUNDLE_BASE_CHECK_PARALLEL"
REPORT_MARKER = "BUNDLE_BASE_CHECK"
#: The platform Valkey key that holds the key of the last passed check (JSON: key, base_image, at).
PASSED_KEY = "motet:deploy:bundle_check_passed"


def installed_hosted_packages(redis_client: Any) -> List[Dict[str, Any]]:
    """Every hosted package some owner runs, once each: its identity, its pinned image and who runs it."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.hosting import catalog_is_hosted, version_runtime

    found: Dict[tuple, Dict[str, Any]] = {}
    for owner in registry.registry_owners(redis_client):
        for install in registry.list_installs(redis_client, owner):
            key = (install.publisher, install.name, install.bundle_version)
            if key in found:
                found[key]["owners"].append(owner)
                continue
            record = registry.get_package(redis_client, owner, install.name, install.bundle_version)
            if record is not None and not catalog_is_hosted(record.catalog):
                continue  # no code: nothing runs in a bundle process
            exec_meta = dict((record.catalog or {}).get("exec") or {}) if record is not None else {}
            built = dict(exec_meta.get("worker_build") or {})
            found[key] = {
                "publisher": install.publisher, "name": install.name, "bundle_version": install.bundle_version,
                "manifest_version": install.manifest_version, "owners": [owner], "read_from": owner,
                "record_missing": record is None,
                "image_ref": str(exec_meta.get("worker_image_ref") or ""),
                "runtime": version_runtime(record.catalog if record is not None else None) or "",
                # What the catalog itself records ("" when it names none: ``runtime`` is then the default).
                "recorded_runtime": str(exec_meta.get("runtime") or ""),
                # What the pinned image was built for: the rebuild's hint when it is not this release's.
                "built_runtime": str(built.get("runtime") or ""), "built_base": str(built.get("base_image") or ""),
            }
    return list(found.values())


class RuntimeNotRun(RuntimeError):
    """An installed version is recorded on a runtime this release does not run."""


def _built_for_another(package: Dict[str, Any], runtime: str, runtime_base: str) -> bool:
    """Whether the version's pinned image was built for another runtime or on another base than this release's."""
    built_runtime, built_base = package.get("built_runtime") or "", package.get("built_base") or ""
    return bool((built_runtime and built_runtime != runtime)
                or (built_base and runtime_base and built_base != runtime_base))


def _check_one(redis_client: Any, base_image: str, package: Dict[str, Any], describe: Callable[..., Dict[str, Any]],
               fetch: Callable[..., Optional[bytes]]) -> Dict[str, Any]:
    """One package's describe on its runtime's base beside ``base_image`` (or the one the runtime's own variable
    names), with its image's own packages: ``ok`` and what it described, or the error."""
    from motet.core.bundles.bundle_artifact import _artifact_to_bundle_files
    from motet_sdk.bundle_build import default_runtime_base_image
    from motet_sdk.bundle_runtimes import BUNDLE_RUNTIMES, DEFAULT_RUNTIME

    out = {k: package[k] for k in ("publisher", "name", "bundle_version", "manifest_version", "owners")}
    runtime = package.get("runtime") or DEFAULT_RUNTIME
    runtime_base = default_runtime_base_image(runtime, base_image)
    out["runtime"], out["base_image"] = runtime, runtime_base
    started = time.monotonic()
    try:
        if package["record_missing"]:
            raise RuntimeError("the install names a package version whose record is not there")
        if runtime not in BUNDLE_RUNTIMES:
            # No base of this release holds its interpreter: nothing to describe it on.
            raise RuntimeNotRun(f"the version runs on {runtime}, which this release does not run "
                                f"({', '.join(BUNDLE_RUNTIMES)}); rebuild it on this release")
        data = fetch(redis_client, package["read_from"], package["name"], package["bundle_version"])
        if data is None:
            raise RuntimeError("the package's stored bytes are not there")
        if not runtime_base:
            raise RuntimeError(f"the package runs on {runtime}, and no base image for it was named")
        if not package["image_ref"]:
            raise RuntimeError("the package has no pinned image to take its packages from")
        described = describe(runtime_base, package["name"], _artifact_to_bundle_files(data),
                             packages_from=package["image_ref"])
    except Exception as exc:
        details = getattr(exc, "details", None) or {}
        out.update(ok=False, error=f"{type(exc).__name__}: {exc}",
                   stderr_tail=str(details.get("stderr_tail") or "")[-1500:])
        if isinstance(exc, RuntimeNotRun) or _built_for_another(package, runtime, runtime_base):
            out["needs_rebuild"] = True
    else:
        out.update(ok=True, commands=len(described.get("commands") or []), tools=len(described.get("tools") or []),
                   sdk=(described.get("sdk") or {}).get("version"))
    out["seconds"] = round(time.monotonic() - started, 2)
    return out


HOLDER = "bundle-base-check"
# The hold outlives any check (describes run a few at a time); it is released when the check ends.
_HOLD_TTL_S = 3600


@contextmanager
def owners_awake(redis_client: Any) -> Iterator[List[str]]:
    """The registry's owners whose Valkey sleeps, held and woken for the block, then put back to sleep.

    Yields the owners it woke. Raises when one does not wake (the block
    does not run): a check that skipped a sleeping owner's installs would
    pass goldens that owner's next seat cannot load.
    """
    from motet.core.bundles.bundle_registry import registry_owners
    from motet.core.distributed.tenant_valkey_sleep import held_awake

    with held_awake(registry_owners(redis_client), holder=HOLDER, cause="base_check", ttl_seconds=_HOLD_TTL_S) as woken:
        if woken:
            logger.info("bundle_base_check_woke_owners", owners=woken)
        yield woken


def check_installed_bundles(
    redis_client: Any,
    base_image: str,
    *,
    describe: Optional[Callable[..., Dict[str, Any]]] = None,
    fetch: Optional[Callable[..., Optional[bytes]]] = None,
    parallel: Optional[int] = None,
) -> Dict[str, Any]:
    """Describe every installed hosted package on its runtime's base beside ``base_image`` (the bundle-base ref);
    the report (``failed`` empty when all describe)."""
    from motet.core.bundles.bundle_registry import fetch_package_bytes
    from motet.core.workers.concurrency_primitives import WorkerExecutor
    from motet_sdk.bundle_build.describe import describe_in_image

    if not str(base_image or "").strip():
        raise ValueError("checking installed bundles needs the bundle-base ref the runtimes' bases are found beside")
    describe = describe or describe_in_image
    fetch = fetch or fetch_package_bytes
    started = time.monotonic()
    with owners_awake(redis_client) as woken:
        packages = installed_hosted_packages(redis_client)
        workers = max(1, int(parallel or env_int(ENV_PARALLEL, 4)))
        with WorkerExecutor(max_workers=min(workers, max(1, len(packages)))) as pool:
            futures = [pool.submit(_check_one, redis_client, base_image, p, describe, fetch) for p in packages]
            results = [f.result() for f in futures]
    failed = [r for r in results if not r["ok"]]
    report = {"base_image": base_image, "checked": len(results), "passed": len(results) - len(failed),
              "failed": failed, "results": results, "woken": woken, "seconds": round(time.monotonic() - started, 2)}
    for result in failed:
        logger.error("bundle_base_check_failed", base_image=base_image, bundle=result["name"],
                     bundle_version=result["bundle_version"], publisher=result["publisher"],
                     owners=result["owners"], error=result["error"])
    logger.info("bundle_base_check_done", base_image=base_image, checked=report["checked"],
                failed=len(failed), seconds=report["seconds"])
    return report


# --- the check's inputs, as one key ---

ImageId = Callable[[str], str]


class ImageIdMissing(RuntimeError):
    """An image the key needs is not in the local docker, so the inputs cannot be keyed."""


def docker_image_id(ref: str) -> str:
    """The local image id (its content digest) of ``ref``; "" when docker does not have it."""
    try:
        done = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", ref],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("bundle_base_check_image_inspect_failed", image=ref, error=str(exc))
        return ""
    return (done.stdout or "").strip() if done.returncode == 0 else ""


def read_install_rows(pool: Any = None) -> List[Dict[str, Any]]:
    """Every owner's install of a hosted package as the record (Postgres) holds it, with its package row's fields.

    Reads no tenant Valkey, so it wakes no tenant: the record is what a
    Valkey projects, and what the describes' reads see once awake.
    """
    from motet.core.bundles.bundle_record import PostgresBundleRecord, _loaded, get_bundle_record
    from motet.core.bundles.hosting import catalog_is_hosted, version_runtime

    if pool is None:
        record_store = get_bundle_record()
        if not isinstance(record_store, PostgresBundleRecord):
            raise RuntimeError("the installed bundle versions are read from the Postgres bundle record; "
                               f"this stack's record is {type(record_store).__name__}")
        pool = record_store.pool

    def _txn(cur: Any) -> Any:
        cur.execute("SELECT owner, name, record FROM catalog.bundle_installs")
        installs = [(str(o), str(n), _loaded(r)) for o, n, r in cur.fetchall()]
        cur.execute("SELECT owner, name, bundle_version, record FROM catalog.bundle_packages")
        packages = {(str(o), str(n), str(v)): _loaded(r) for o, n, v, r in cur.fetchall()}
        return installs, packages

    installs, packages = pool.run("bundle_base_check_inputs", _txn)
    rows: List[Dict[str, Any]] = []
    for owner, name, install in installs:
        version = str(install.get("bundle_version") or "")
        record = packages.get((owner, name, version))
        catalog = (record or {}).get("catalog") or {}
        if record is not None and not catalog_is_hosted(catalog):
            continue  # no code: nothing runs in a bundle process, as in ``installed_hosted_packages``
        exec_meta = dict(catalog.get("exec") or {})
        built = dict(exec_meta.get("worker_build") or {})
        rows.append({
            "owner": owner, "publisher": str(install.get("publisher") or ""), "name": name, "bundle_version": version,
            "record_missing": record is None,
            "artifact_id": str((record or {}).get("artifact_id") or ""),
            "artifact_sha256": str((record or {}).get("artifact_sha256") or ""),
            "runtime": (version_runtime(catalog) or "") if record is not None else "",
            "image_ref": str(exec_meta.get("worker_image_ref") or ""),
            "built_runtime": str(built.get("runtime") or ""), "built_base": str(built.get("base_image") or ""),
        })
    return sorted(rows, key=lambda r: (r["owner"], r["name"], r["bundle_version"]))


def check_inputs(base_image: str, *, rows: Optional[List[Dict[str, Any]]] = None,
                 image_id: Optional[ImageId] = None) -> Dict[str, Any]:
    """What decides the check's outcome, and ``key``, their digest.

    ``bases``: each runtime's base ref and image id; ``installs``: the
    installed hosted versions (``read_install_rows``); ``pinned``: the image
    id of each pinned image the installs take their packages from;
    ``served``: the protocol and interface this platform checks a describe
    against. Wakes no tenant.
    """
    from motet_sdk.bundle_build import default_runtime_base_image
    from motet_sdk.bundle_runtimes import BUNDLE_RUNTIMES
    from motet_sdk.process import wire
    from motet_sdk.process.interface import interface

    if not str(base_image or "").strip():
        raise ValueError("the check's inputs need the bundle-base ref the runtimes' bases are found beside")
    image_id = image_id or docker_image_id
    rows = read_install_rows() if rows is None else rows
    bases = {}
    for runtime in BUNDLE_RUNTIMES:
        ref = default_runtime_base_image(runtime, base_image)
        bases[runtime] = {"ref": ref, "id": image_id(ref) if ref else ""}
    pinned = {ref: image_id(ref) for ref in sorted({r["image_ref"] for r in rows if r["image_ref"]})}
    missing = sorted([b["ref"] for b in bases.values() if b["ref"] and not b["id"]]
                     + [ref for ref, found in pinned.items() if not found])
    if missing:
        # An image docker does not have has no identity to key on: the describes would pull whatever the ref
        # names now, so two such deploys must not look alike.
        logger.warning("bundle_base_check_image_id_missing", images=missing)
        raise ImageIdMissing(f"no local image id for {', '.join(missing)}")
    served = {"protocol": wire.PROTOCOL_NAME, "version": wire.PROTOCOL_VERSION, "interface": interface().version}
    parts = {"bases": bases, "installs": rows, "pinned": pinned, "served": served}
    digest = hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return {**parts, "key": digest}


def read_passed(client: Any) -> Optional[str]:
    """The key of the last passed check, or None when none is recorded or the record is unreadable (logged)."""
    try:
        raw = client.get(PASSED_KEY)
        if raw is None:
            return None
        body = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        key = body.get("key") if isinstance(body, dict) else None
        return str(key) if key else None
    except Exception as exc:
        logger.warning("bundle_base_check_record_unreadable", key=PASSED_KEY, error=str(exc), exc_info=True)
        return None


def record_passed(client: Any, key: str, base_image: str) -> None:
    """Record ``key`` as the last passed check; a record that cannot be written is logged and the next run is full."""
    try:
        client.set(PASSED_KEY, json.dumps({"key": key, "base_image": base_image, "at": time.time()}))
    except Exception as exc:
        logger.warning("bundle_base_check_record_failed", key=PASSED_KEY, error=str(exc), exc_info=True)


def check_with_record(
    redis_client: Any,
    platform_client: Any,
    base_image: str,
    *,
    use_record: bool,
    force: bool = False,
    inputs: Optional[Callable[[str], Dict[str, Any]]] = None,
    **check_kwargs: Any,
) -> Dict[str, Any]:
    """``check_installed_bundles``, skipped when its inputs match the last passed check (``use_record``, not ``force``).

    A skipped report has ``skipped`` true, ``key``, ``checked`` 0 and nothing
    woken. Inputs that cannot be read run the check in full. A run records
    its key only when no package failed.
    """
    key = ""
    try:
        key = (inputs or check_inputs)(base_image)["key"]
    except Exception as exc:
        logger.warning("bundle_base_check_inputs_unreadable", base_image=base_image, error=str(exc), exc_info=True)
    if use_record and not force and key and read_passed(platform_client) == key:
        logger.info("bundle_base_check_skipped", base_image=base_image, key=key)
        return {"base_image": base_image, "checked": 0, "passed": 0, "failed": [], "woken": [], "seconds": 0.0,
                "skipped": True, "key": key}
    report = check_installed_bundles(redis_client, base_image, **check_kwargs)
    report["key"] = key
    report["skipped"] = False
    if key and not report["failed"]:
        # The describes run on the local images (``docker create`` pulls only an image that is missing, and every
        # one is present or there is no key), so the key names what ran, unless an input moved during the run.
        try:
            after = (inputs or check_inputs)(base_image)["key"]
        except Exception as exc:
            logger.warning("bundle_base_check_inputs_unreadable_after", base_image=base_image, error=str(exc),
                           exc_info=True)
            after = ""
        if after == key:
            record_passed(platform_client, key, base_image)
        else:
            logger.warning("bundle_base_check_inputs_moved_during_check", base_image=base_image,
                           before=key, after=after)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="motet.core.bundles.base_check",
                                     description="Describe every installed hosted bundle on its runtime's base.")
    parser.add_argument("--base", default=os.environ.get("MOTET_BUNDLE_BASE_IMAGE", ""),
                        help="the bundle-base ref each runtime's base is found beside (default: MOTET_BUNDLE_BASE_IMAGE)")
    parser.add_argument("--use-record", action="store_true",
                        help="skip the describes when the inputs match the last passed check")
    parser.add_argument("--force", action="store_true", help="run in full even with --use-record")
    args = parser.parse_args(argv)
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client
        from motet.core.distributed.tenant_valkeys import _platform

        report = check_with_record(get_sync_redis_client(), _platform(), args.base,
                                   use_record=args.use_record, force=args.force)
    except Exception as exc:
        logger.error("bundle_base_check_could_not_run", base_image=args.base, error=str(exc), exc_info=True)
        print(f"{REPORT_MARKER} " + json.dumps({"base_image": args.base, "error": f"{type(exc).__name__}: {exc}"}))
        return 2
    print(f"{REPORT_MARKER} " + json.dumps({k: v for k, v in report.items() if k != "results"}, default=str))
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
