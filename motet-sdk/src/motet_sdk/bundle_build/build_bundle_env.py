#!/usr/bin/env python3
"""
Motet SDK - Bundle Image Environment Build

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    The one supply-chain step every bundle image build runs, on the platform
    at publish and in ``motet bundle check`` on a laptop or in CI. It runs
    in a resolve stage on the base image's own interpreter and turns a
    bundle's requirements into an audited package prefix:

    - Hosted bundle worker image (``--sdk``): the ``bundle-resolve`` stage
      of ``motet_sdk/bundle_build/bundle.Dockerfile``, on the runtime's
      interpreter-only base. The prefix holds everything the bundle
      process imports: this release's SDK (the wheel beside the
      requirements, never a package index's), the SDK's dependencies and
      the bundle's own requirements.
    - Bundle exec image: the ``resolve`` stage of
      docker/images/bundle-exec-from-requirements/Dockerfile, on the bundle's
      image stack, whose own packages win.

    Steps:

    1. Resolve ``requirements.in`` with ``uv pip compile`` for this
       interpreter, hash-pinned and wheels only (``--only-binary :all:``), so
       no package build code runs. With ``--sdk`` the SDK wheel is resolved
       with it, so a pin that conflicts with what the SDK needs fails here
       with the resolver's message; a ``motet-sdk`` line in the requirements
       is a range this release's SDK must satisfy, and names no extras.
       Without it the resolution is constrained to the packages the base
       image already has.
    2. Install into the prefix (``/opt/bundle``) with ``pip install
       --require-hashes --no-deps --target``: everything resolved with
       ``--sdk``, else what the base lacks. Then ``pip check``: with
       ``--sdk`` of the prefix alone, else of the base with the prefix.
    3. Audit the prefix with pip-audit (OSV). A finding with a fixed version
       whose OSV severity is HIGH or CRITICAL fails the build; every other
       finding is recorded. The SDK itself is installed after the audit.
    4. Write a CycloneDX SBOM of the installed bundle packages.

    The build record lands in the meta directory: the input, the hash-pinned
    install list, the audit report, the SBOM and ``summary.json`` (with
    ``--sdk`` also the SDK's name, version, the range asked for and the
    wheel's hash as ``sdk``, and the interpreter's version as ``python``).

Dependencies:
    - uv, pip, pip-audit, cyclonedx-py and packaging from the tools venv
      (``bundle-build.txt`` beside this file)
    - Without ``--sdk``, the base interpreter's pip for the install and ``pip check``
    - api.osv.dev for vulnerability severities

Usage:
    python build_bundle_env.py --tools /opt/bundle-tools/bin --work /work \\
        --prefix /opt/bundle --meta /opt/bundle.meta [--sdk /work/motet_sdk-0.5.0-py3-none-any.whl]

Notes:
    - stdlib only: it runs on the base interpreter before anything is installed,
      copied into the build context (it is not imported from the package).
    - The base must be a CPython with venv that ``bundle-build.txt`` locks
      wheels for; with ``--sdk`` it needs no pip and no packages of its own.
    - The deployer reads ``summary.json`` out of the built image;
      ``requirements_sha256`` is the hash of the input bytes.
    - The final image stage copies only the prefix and the meta directory;
      the tools stay in the resolve stage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BLOCKING_SEVERITIES = {"HIGH", "CRITICAL"}
SDK_NAME = "motet-sdk"
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{id}"
_REQ_LINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,\s-]+\])?\s*([<>=!~][^;#]*)?(;[^#]*)?$")


class BuildFailed(Exception):
    """The bundle's requirements cannot become an image."""


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _run(argv: List[str], *, env: Optional[Dict[str, str]] = None, ok=(0,)) -> subprocess.CompletedProcess:
    proc = subprocess.run(argv, capture_output=True, text=True, env=env)
    if proc.returncode not in ok:
        raise BuildFailed(f"{' '.join(argv[:3])} failed ({proc.returncode}):\n{proc.stderr[-6000:] or proc.stdout[-6000:]}")
    return proc


def check_requirement_lines(text: str) -> None:
    """Only plain PEP 508 requirements: no options, URLs, paths or editables."""
    bad = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and not _REQ_LINE.match(line):
            bad.append(raw.strip())
    if bad:
        raise BuildFailed("bundle requirements must be plain package requirements; rejected: " + "; ".join(bad))


def base_constraints(work: Path) -> Dict[str, str]:
    """``{normalized name: version}`` installed in the base interpreter, written as constraints."""
    out = _run([sys.executable, "-m", "pip", "list", "--format=json", "--disable-pip-version-check"]).stdout
    installed = {_norm(d["name"]): d["version"] for d in json.loads(out)}
    (work / "base-constraints.txt").write_text("".join(f"{n}=={v}\n" for n, v in sorted(installed.items())))
    return installed


def _line_name(line: str) -> str:
    return _norm(re.split(r"[=<>!~\[ ;\\@]", line.strip(), maxsplit=1)[0])


def sdk_of(wheel: Path) -> Dict[str, str]:
    """The SDK wheel's version and hash."""
    with zipfile.ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        fields = dict(line.split(": ", 1) for line in archive.read(name).decode().splitlines() if ": " in line
                      and line.split(": ", 1)[0] in ("Name", "Version"))
    return {"name": fields["Name"], "version": fields["Version"],
            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}


def take_sdk_lines(text: str, sdk: Dict[str, str], tools: Path) -> Tuple[str, str]:
    """``(requirements without their motet-sdk lines, the range they asked for)``.

    The bundle's SDK is this release's wheel. A ``motet-sdk`` line is a
    range that wheel's version must satisfy, checked with the tools'
    ``packaging``; one it does not, or one that names extras, fails.
    """
    kept, asked = [], []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and _line_name(line) == SDK_NAME:
            asked.append(line)
        else:
            kept.append(raw)
    for line in asked:
        probe = _run([str(tools / "python"), "-c", (
            "import sys; from packaging.requirements import Requirement; r = Requirement(sys.argv[1]); "
            "ok = (not r.marker or r.marker.evaluate()); "
            "print('extras' if r.extras else 'ok' if not ok or r.specifier.contains(sys.argv[2], prereleases=True) "
            "else 'unsatisfied')"), line, sdk["version"]]).stdout.strip()
        if probe == "extras":
            raise BuildFailed(f"the bundle's requirements ask for {line!r}: name {SDK_NAME} without extras "
                              "(a bundle process needs none; declare the packages you import)")
        if probe != "ok":
            raise BuildFailed(f"the bundle's requirements ask for {line!r}; this release's SDK is "
                              f"{SDK_NAME} {sdk['version']}. Ask for a range that includes it, or drop the line")
    return "".join(k + "\n" for k in kept), "; ".join(asked)


def resolve(tools: Path, work: Path, *, sdk_wheel: Optional[Path] = None) -> str:
    argv = [str(tools / "uv"), "pip", "compile", str(work / "requirements.in")]
    if sdk_wheel is None:
        argv += ["--constraint", str(work / "base-constraints.txt")]
        against = "against the base image's packages"
    else:
        # A direct reference: the SDK is this file, whatever a package index holds under its name.
        (work / "sdk.in").write_text(f"{SDK_NAME} @ {sdk_wheel.resolve().as_uri()}\n")
        argv += [str(work / "sdk.in")]
        against = f"with this release's {SDK_NAME}"
    proc = _run([
        *argv, "--python", sys.executable, "--generate-hashes", "--only-binary", ":all:",
        "--no-header", "--no-annotate", "--quiet", "--output-file", str(work / "resolved.txt"),
    ], ok=(0, 1, 2))
    if proc.returncode != 0:
        raise BuildFailed(f"the bundle's requirements do not resolve {against}:\n"
                          + (proc.stderr[-6000:] or proc.stdout[-6000:]))
    return (work / "resolved.txt").read_text()


def split_entries(resolved: str) -> List[str]:
    """Requirement entries, each with its continuation (hash) lines."""
    entries: List[str] = []
    for line in resolved.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith((" ", "\t")) and entries:
            entries[-1] += "\n" + line
        else:
            entries.append(line)
    return entries


def bundle_only(entries: List[str], base: Dict[str, str]) -> List[str]:
    keep = []
    for entry in entries:
        if _line_name(entry) not in base:
            keep.append(entry)
    return keep


def _osv_severities(vuln_id: str, aliases: List[str]) -> List[str]:
    found: List[str] = []
    for vid in [vuln_id, *aliases]:
        try:
            with urllib.request.urlopen(OSV_VULN_URL.format(id=vid), timeout=15) as resp:
                record = json.loads(resp.read().decode())
        except Exception:
            continue
        sev = str((record.get("database_specific") or {}).get("severity") or "").upper()
        if sev:
            found.append(sev)
    return found


def audit(tools: Path, prefix: Path, work: Path) -> Dict[str, object]:
    report_path = work / "audit.json"
    proc = _run([
        str(tools / "pip-audit"), "--path", str(prefix), "--format", "json", "--output", str(report_path),
        "--vulnerability-service", "osv", "--progress-spinner", "off",
    ], ok=(0, 1))
    report = json.loads(report_path.read_text() or "{}")
    findings, blocking, seen = [], [], set()
    for dep in report.get("dependencies", []):
        for vuln in dep.get("vulns", []) or []:
            key = (_norm(str(dep.get("name"))), dep.get("version"), vuln.get("id"))
            if key in seen:
                continue
            seen.add(key)
            severities = _osv_severities(vuln.get("id", ""), list(vuln.get("aliases") or []))
            item = {
                "package": dep.get("name"), "version": dep.get("version"), "id": vuln.get("id"),
                "fix_versions": vuln.get("fix_versions") or [], "severity": sorted(set(severities)) or ["UNKNOWN"],
            }
            findings.append(item)
            if item["fix_versions"] and BLOCKING_SEVERITIES & set(severities):
                blocking.append(item)
    if proc.returncode not in (0, 1):
        raise BuildFailed("pip-audit did not run")
    return {"findings": findings, "blocking": blocking}


def sbom(tools: Path, work: Path) -> Path:
    out = work / "sbom.cdx.json"
    _run([str(tools / "cyclonedx-py"), "requirements", "--output-format", "JSON", "--output-file", str(out),
          str(work / "bundle.txt")])
    return out


def check_prefix(tools: Path, work: Path, prefix: Path) -> None:
    """``pip check`` of the prefix alone: an environment of this interpreter whose only packages are the prefix's."""
    env_dir = work / "check-env"
    _run([sys.executable, "-m", "venv", "--without-pip", str(env_dir)])
    python = env_dir / "bin" / "python"
    purelib = _run([str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"]).stdout.strip()
    Path(purelib, "bundle.pth").write_text(f"{prefix}\n")
    _run([str(tools / "python"), "-m", "pip", "--python", str(python), "check", "--disable-pip-version-check"])


def build(tools: Path, work: Path, prefix: Path, meta: Path, sdk_wheel: Optional[Path] = None) -> Dict[str, object]:
    requested_bytes = (work / "requirements.in").read_bytes()
    check_requirement_lines(requested_bytes.decode("utf-8"))
    sdk: Optional[Dict[str, str]] = None
    if sdk_wheel is None:
        base = base_constraints(work)
        pip = [sys.executable, "-m", "pip"]
    else:
        # The base brings the interpreter only: every package is the bundle's, installed by the tools' pip.
        base, pip = {SDK_NAME: ""}, [str(tools / "python"), "-m", "pip"]
        sdk = sdk_of(sdk_wheel)
        own, asked = take_sdk_lines(requested_bytes.decode("utf-8"), sdk, tools)
        (work / "requirements.in").write_text(own)
        sdk["asked"] = asked
    entries = bundle_only(split_entries(resolve(tools, work, sdk_wheel=sdk_wheel)), base)
    (work / "requirements.in").write_bytes(requested_bytes)
    (work / "bundle.txt").write_text("".join(e + "\n" for e in entries))
    prefix.mkdir(parents=True, exist_ok=True)
    install = [*pip, "install", "--no-cache-dir", "--disable-pip-version-check", "--no-deps", "--only-binary", ":all:",
               "--target", str(prefix)]
    if entries:
        _run([*install, "--require-hashes", "-r", str(work / "bundle.txt")])
    result = audit(tools, prefix, work) if entries else {"findings": [], "blocking": []}
    if sdk_wheel is None:
        (work / "zz-motet-bundle.pth").write_text(f"{prefix}\n")
        _run([*pip, "check", "--disable-pip-version-check"], env={**os.environ, "PYTHONPATH": str(prefix)})
    else:
        # After the audit, which reads the prefix: the SDK is this release's own file, not a package index's.
        _run([*install, str(sdk_wheel)])
        check_prefix(tools, work, prefix)
    sbom_path = sbom(tools, work)

    meta.mkdir(parents=True, exist_ok=True)
    for name in ("requirements.in", "bundle.txt", "sbom.cdx.json"):
        shutil.copy2(work / name, meta / name)
    if (work / "audit.json").exists():
        shutil.copy2(work / "audit.json", meta / "audit.json")
    summary: Dict[str, object] = {
        "packages": [re.split(r"[ ;\\]", e.strip(), maxsplit=1)[0] for e in entries],
        "findings": result["findings"],
        "blocking": result["blocking"],
        "sbom_sha256": hashlib.sha256(sbom_path.read_bytes()).hexdigest(),
        "requirements_sha256": hashlib.sha256(requested_bytes).hexdigest(),
    }
    if sdk is not None:
        summary["packages"] = sorted([*summary["packages"], f"{sdk['name']}=={sdk['version']}"])  # type: ignore[misc]
        summary["sdk"] = sdk
        summary["python"] = sys.version.split()[0]
    (meta / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True))
    print("BUNDLE_BUILD_SUMMARY " + json.dumps({k: summary[k] for k in ("packages", "blocking")}), flush=True)
    if result["blocking"]:
        raise BuildFailed("pip-audit: fixable HIGH/CRITICAL vulnerabilities: " + ", ".join(
            f"{b['package']}=={b['version']} {b['id']} (fixed in {', '.join(b['fix_versions'])})"
            for b in result["blocking"]))
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve, install, audit and record a bundle image's requirements")
    parser.add_argument("--tools", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--prefix", type=Path, required=True)
    parser.add_argument("--meta", type=Path, required=True)
    parser.add_argument("--sdk", type=Path, default=None,
                        help="this release's SDK wheel: the prefix then holds it and everything the bundle imports")
    args = parser.parse_args()
    try:
        build(args.tools, args.work, args.prefix, args.meta, args.sdk)
    except BuildFailed as e:
        print(f"BUNDLE_BUILD_FAILED {e}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
