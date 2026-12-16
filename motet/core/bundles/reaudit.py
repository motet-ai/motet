"""
Motet - Scheduled re-audit of pinned bundle dependency sets

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A hosted bundle's image, a bundle's exec image (the one its skill
    scripts run in) and an organization's MCP server built from a PyPI or
    npm package are audited when they are built; a publish whose content
    key already has a pin reuses that image and does not build, so its
    dependencies are not audited again then. This module audits every
    pinned dependency set again against fresh vulnerability data, on a
    schedule (``imf.bundles.reaudit``, daily by default).

    For each publisher's image index entry (``catalog.bundle_images``, the
    bundle record) it asks OSV (``api.osv.dev`` querybatch) about the image's installed
    packages (``worker_build``'s, PyPI; ``mcp_build``'s, in its registry's
    ecosystem; ``exec_build``'s, PyPI: the requirements' packages and every
    skill script's, each finding naming what installs it in ``used_by``),
    reads each finding's severity and fixed versions, and
    records the audit on the entry (``audit``: when, the findings, the
    fixable HIGH or CRITICAL ones), where the package listing (and so the
    Manage install screen) reads it for every version built from that key.
    When a fixable HIGH or CRITICAL finding is new since the last audit, the
    publisher is told: a ``bundle_audit_findings`` event on its channel and
    a warning log naming the versions and the image (``worker``, ``exec``
    or ``mcp``). Nothing is withdrawn: that stays the
    publisher's or the platform's call (``core.withdraw_bundle``). An entry
    that no package version of its publisher names any more is dropped.

    It reads each publisher's package versions and image index from the
    bundle record (Postgres), not from the publisher's Valkey, and writes
    the audit through the record. So it wakes no one: a publisher whose
    Valkey sleeps is audited like any other, and its Valkey takes the
    recorded audit when the catalog pass projects it after its next wake.
    One image can serve several of a publisher's bundles (the content key
    names no bundle): its audit is recorded once, the listing shows it on
    every version built from that key, and the notice names every bundle
    that uses it (``bundle_ids``).

Dependencies:
    - motet.core.bundles.bundle_record: each publisher's package versions and image index (the record)
    - motet.core.bundles.bundle_registry: the image owners, the audit write and the dropped entries
    - motet_sdk.bundle_build.build_bundle_env: the severities the build judges by (one rule)
    - urllib: OSV's API
    - motet.core.workers.events.safe_publish: the publisher's notice

Usage:
    from motet.core.bundles.reaudit import reaudit_images
    summary = reaudit_images(redis_client)   # {"images": n, "findings": n, "notified": [...]}

Notes:
    - ``MOTET_BUNDLE_REAUDIT_HOURS`` (default 24) is the schedule's interval.
      The job keeps a minimum gap of that interval less 5 minutes since its
      last run, so a scheduler's start (each deploy) does not run it early.
      Only the schedule runs it: a publish, an install or the installed-bundles
      rebuild audits the images it builds itself and starts no re-audit.
    - An OSV failure leaves the entry's last audit in place and is counted
      in ``errors``; the next run tries again.
"""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional

import structlog

from motet.core.utils.env import env_float

logger = structlog.get_logger(__name__)

ENV_HOURS = "MOTET_BUNDLE_REAUDIT_HOURS"
DEFAULT_HOURS = 24.0
OSV_QUERYBATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{id}"
AUDIT_FINDINGS_EVENT = "bundle_audit_findings"
# An MCP server built from a package records its registry; a hosted bundle's packages are PyPI's.
MCP_ECOSYSTEMS = {"pypi": "PyPI", "npm": "npm"}
_BATCH = 500


def interval_hours() -> float:
    """``MOTET_BUNDLE_REAUDIT_HOURS``, at least one hour."""
    return max(1.0, env_float(ENV_HOURS, DEFAULT_HOURS))


def _norm(name: str) -> str:
    return str(name or "").strip().lower().replace("_", "-").replace(".", "-")


def _split(pinned: str) -> Optional[tuple]:
    name, sep, version = str(pinned or "").partition("==")
    return (name.strip(), version.strip()) if sep and name.strip() and version.strip() else None


def _post_json(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as resp:
        return json.loads(resp.read().decode())


def _get_json(url: str) -> Dict[str, Any]:
    with urllib.request.urlopen(url, timeout=15) as resp:
        return json.loads(resp.read().decode())


def osv_audit(packages: List[str], *, ecosystem: str = "PyPI",
              post: Callable[[str, Dict[str, Any]], Dict[str, Any]] = _post_json,
              get: Callable[[str], Dict[str, Any]] = _get_json) -> List[Dict[str, Any]]:
    """Findings for pinned ``name==version`` packages of one OSV ecosystem (``PyPI``, ``npm``), in the build
    record's shape.

    Each finding: ``package``, ``version``, ``id``, ``aliases``,
    ``fix_versions`` (the OSV ranges' ``fixed`` events for that package)
    and ``severity`` (the OSV records' ``database_specific.severity`` of the
    id and its aliases, ``UNKNOWN`` when none says).
    """
    pairs = [p for p in (_split(entry) for entry in packages) if p]
    findings: List[Dict[str, Any]] = []
    records: Dict[str, Dict[str, Any]] = {}

    def record(vid: str) -> Dict[str, Any]:
        if vid not in records:
            try:
                records[vid] = get(OSV_VULN_URL.format(id=vid))
            except Exception as exc:  # one record's failure costs its severity, not the audit
                logger.warning("bundle_reaudit_osv_record_failed", vuln_id=vid, error=str(exc))
                records[vid] = {}
        return records[vid]

    for start in range(0, len(pairs), _BATCH):
        chunk = pairs[start:start + _BATCH]
        answer = post(OSV_QUERYBATCH_URL, {"queries": [
            {"package": {"name": name, "ecosystem": ecosystem}, "version": version} for name, version in chunk]})
        for (name, version), result in zip(chunk, answer.get("results") or []):
            for vuln in (result or {}).get("vulns") or []:
                vid = str(vuln.get("id") or "")
                if not vid:
                    continue
                full = record(vid)
                aliases = [str(a) for a in full.get("aliases") or []]
                severities = set()
                for one in [vid, *aliases]:
                    sev = str(((record(one) if one != vid else full).get("database_specific") or {}).get("severity") or "")
                    if sev:
                        severities.add(sev.upper())
                fixed = sorted({
                    str(event["fixed"])
                    for affected in full.get("affected") or []
                    if _norm((affected.get("package") or {}).get("name", "")) == _norm(name)
                    for rng in affected.get("ranges") or []
                    for event in rng.get("events") or []
                    if event.get("fixed")
                })
                findings.append({"package": name, "version": version, "id": vid, "aliases": aliases,
                                 "fix_versions": fixed, "severity": sorted(severities) or ["UNKNOWN"]})
    return findings


def fixable_high(findings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The findings that would fail a build: a fixed version, and HIGH or CRITICAL."""
    from motet_sdk.bundle_build.build_bundle_env import BLOCKING_SEVERITIES

    return [f for f in findings if f.get("fix_versions") and BLOCKING_SEVERITIES & set(f.get("severity") or [])]


def _versions_by_key(packages: Dict[tuple, tuple]) -> Dict[str, List[Dict[str, str]]]:
    """Every content key the publisher's package versions name, with the versions that name it.

    ``packages`` is the record's ``(name, version) -> (record, published_at)``.
    A Python worker image belongs to its content, not to one bundle: several
    of a publisher's bundles may name one key, and each entry carries its
    ``bundle_id``. Versions are in publish order.
    """
    out: Dict[str, List[Dict[str, str]]] = {}
    for (name, version), (record, _at) in sorted(packages.items(), key=lambda item: (item[0][0], item[1][1])):
        catalog = dict((record or {}).get("catalog") or {})
        exec_meta = catalog.get("exec") or {}
        server_build = catalog.get("server_build") or {}
        for key in {exec_meta.get("worker_content_key"), exec_meta.get("exec_content_key"),
                    server_build.get("content_key")} - {None, ""}:
            out.setdefault(str(key), []).append({"bundle_id": str(name), "bundle_version": str(version),
                                                 "manifest_version": str((record or {}).get("manifest_version") or "")})
    return out


def _bundle_ids(versions: List[Dict[str, str]]) -> List[str]:
    """The bundles the versions belong to, once each, sorted."""
    return sorted({str(v["bundle_id"]) for v in versions})


EXEC_REQUIREMENTS = "requirements"


def exec_packages(exec_build: Dict[str, Any]) -> Dict[str, List[str]]:
    """An exec image's installed packages (``name==version``), each with what installs it.

    ``requirements`` for the bundle's ``requirements_path``, else the skill
    script's path; a package two of them install names both.
    """
    used: Dict[str, List[str]] = {}
    for package in exec_build.get("packages") or []:
        used.setdefault(str(package), []).append(EXEC_REQUIREMENTS)
    for script in exec_build.get("inline") or []:
        for package in script.get("packages") or []:
            users = used.setdefault(str(package), [])
            if script.get("path") and script["path"] not in users:
                users.append(str(script["path"]))
    return used


def _image_packages(entry: Dict[str, Any]) -> tuple:
    """``(packages, ecosystem, used_by)`` of an index entry; ``used_by`` is None but for an exec image."""
    if entry.get("exec_build"):
        used = exec_packages(dict(entry["exec_build"]))
        return sorted(used), "PyPI", used
    build = entry.get("worker_build") or entry.get("mcp_build") or {}
    # The release's own SDK, frozen into a worker image, is no package index's: a namesake there is not it.
    sdk = build.get("sdk") if isinstance(build.get("sdk"), dict) else {}
    own_sdk = f"{sdk.get('name')}=={sdk.get('version')}" if sdk else ""
    packages = [p for p in build.get("packages") or [] if p != own_sdk]
    return packages, MCP_ECOSYSTEMS.get(str(build.get("registry") or ""), "PyPI"), None


def _notify_publisher(publisher: str, bundle_id: str, content_key: str, versions: List[Dict[str, str]],
                      findings: List[Dict[str, Any]], *, image: str) -> None:
    """Tell the publisher of new fixable findings on one image: a warning log and an event naming every bundle on it.

    ``bundle_id`` is the bundle the image was built for while a version of
    it still names the image; ``bundle_ids`` every bundle with a version on
    it (one image serves several bundles of a publisher with one set of
    requirements).
    """
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.workers.events import safe_publish

    bundle_ids = _bundle_ids(versions) or [bundle_id]
    logger.warning("bundle_reaudit_fixable_findings", publisher=publisher, bundle_id=bundle_id, bundle_ids=bundle_ids,
                   content_key=content_key, image=image,
                   versions=[f"{v['bundle_id']}@{v['bundle_version']}" for v in versions],
                   findings=[f"{f['package']}=={f['version']} {f['id']}" for f in findings])
    safe_publish({
        "kind": AUDIT_FINDINGS_EVENT,
        "source": "bundle_reaudit",
        "data": {"tenant_id": None if publisher == PLATFORM_TENANT_ID else publisher, "publisher": publisher,
                 "bundle_id": bundle_id, "bundle_ids": bundle_ids, "content_key": content_key, "image": image,
                 "versions": versions, "findings": findings},
    })


def _image_kind(entry: Dict[str, Any]) -> str:
    """``exec``, ``mcp`` or ``worker``: which image an index entry pins, for the publisher's notice."""
    return "exec" if entry.get("exec_build") else ("mcp" if entry.get("mcp_build") else "worker")


def reaudit_images(redis_client: Any, *, audit: Callable[..., List[Dict[str, Any]]] = osv_audit,
                   now: Optional[float] = None) -> Dict[str, Any]:
    """Audit every publisher's pinned dependency sets again; record each audit and tell publishers of new fixable findings.

    Each publisher is read from the bundle record, so a publisher whose own
    Valkey sleeps is audited without waking it: the audit is a security
    check, never skipped because the publisher is quiet, and never a reason
    to wake one. A publisher whose images cannot be read or audited is
    counted in ``errors`` and logged; the others are still audited.
    """
    from motet.core.bundles import bundle_registry as registry

    at = time.time() if now is None else now
    summary: Dict[str, Any] = {"images": 0, "findings": 0, "fixable": 0, "notified": [], "errors": 0, "dropped": 0}
    for publisher in registry.image_owners(redis_client):
        try:
            _reaudit_publisher(redis_client, publisher, audit=audit, at=at, summary=summary)
        except Exception as exc:
            summary["errors"] += 1
            logger.error("bundle_reaudit_publisher_failed", publisher=publisher, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
    logger.info("bundle_reaudit_complete", **{k: v for k, v in summary.items() if k != "notified"},
                notified=len(summary["notified"]))
    return summary


def _reaudit_publisher(redis_client: Any, publisher: str, *, audit: Callable[..., List[Dict[str, Any]]], at: float,
                       summary: Dict[str, Any]) -> None:
    """Audit one publisher's pinned images again, adding to ``summary``.

    Its package versions and image index are read from the bundle record,
    which answers whether or not the publisher's Valkey sleeps; the audit
    and a dropped entry are written through it (``record_image_audit``,
    ``drop_image``), whose projection leaves a sleeping Valkey for the
    catalog pass after its wake.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.bundle_record import get_bundle_record

    _revision, state = get_bundle_record().snapshot(registry.normalize_owner(publisher))
    named = _versions_by_key(state.packages)
    for content_key in sorted(state.images):
        entry = dict(state.images.get(content_key) or {})
        if not entry:
            registry.drop_image(redis_client, publisher, content_key)
            continue
        versions = named.get(content_key) or []
        # The bundle the notice names: the one the image was built for while it still names it, else one that does.
        built_for = str(entry.get("bundle_id") or "")
        bundle_id = built_for if any(v["bundle_id"] == built_for for v in versions) else \
            (versions[0]["bundle_id"] if versions else built_for)
        if not versions:
            # No version of the publisher's names it any more (withdrawn, collected): nothing to audit.
            registry.drop_image(redis_client, publisher, content_key)
            summary["dropped"] += 1
            continue
        packages, ecosystem, used_by = _image_packages(entry)
        try:
            findings = audit(packages, ecosystem=ecosystem) if packages else []
        except Exception as exc:
            summary["errors"] += 1
            logger.error("bundle_reaudit_failed", publisher=publisher, content_key=content_key,
                         bundle_id=entry.get("bundle_id"), error=str(exc), error_type=type(exc).__name__)
            continue
        if used_by is not None:
            findings = [{**f, "used_by": used_by.get(f"{f.get('package')}=={f.get('version')}", [])}
                        for f in findings]
        blocking = fixable_high(findings)
        previous = {(f.get("package"), f.get("id")) for f in ((entry.get("audit") or {}).get("fixable") or [])}
        registry.record_image_audit(redis_client, publisher, content_key, {
            "at": at, "source": "osv", "findings": findings, "fixable": blocking})
        summary["images"] += 1
        summary["findings"] += len(findings)
        summary["fixable"] += len(blocking)
        new = [f for f in blocking if (f.get("package"), f.get("id")) not in previous]
        if new:
            _notify_publisher(publisher, bundle_id, content_key, versions, new, image=_image_kind(entry))
            summary["notified"].append({"publisher": publisher, "bundle_id": bundle_id,
                                        "bundle_ids": _bundle_ids(versions), "content_key": content_key,
                                        "new": len(new)})


__all__ = ["AUDIT_FINDINGS_EVENT", "ENV_HOURS", "exec_packages", "MCP_ECOSYSTEMS", "fixable_high", "interval_hours", "osv_audit", "reaudit_images"]
