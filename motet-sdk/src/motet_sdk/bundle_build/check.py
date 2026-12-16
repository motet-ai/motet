"""
Motet SDK - Check a bundle the way publish will

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    What ``motet bundle check`` runs: everything publish would refuse,
    found on a laptop or in CI with Docker and the SDK, no platform.

    1. Lint: the platform's linter, in this interpreter when the Motet
       runtime is installed, otherwise inside the release's ``worker-base``
       image (no network, the files mounted read-only); plus the SDK's
       contract checks (``motet_sdk.bundle_build.contract``: the manifest
       schema and name, names imported from ``motet_sdk``, ``@motet.tool``
       with a description), which run here in every case.
    2. Permissions: the manifest's ``permissions`` block parsed with the
       policy the seat applies (``motet_sdk.permissions``).
       Handlers: the ``@motet.on`` event handlers read without importing
       (``motet_sdk.handler_scan``) and checked as the platform checks them
       before it subscribes (``motet_sdk.event_matching.handler_problems``).
    3. Build (a hosted bundle: it ships commands or tools, or names
       ``config/exec.yaml`` ``worker_requirements_path``): the image exactly
       as publish builds it (``motet_sdk.bundle_build``: the same recipe,
       base, context and ``--provenance=false``, on no requirements when it
       declares none), its audit and SBOM record read back, and the content
       key publish uses. A Python runtime's image is built on the runtime's
       interpreter-only base (found beside ``--base``) and holds this SDK,
       its dependencies and the bundle's requirements.
    4. Describe: the bundle process in describe mode inside that image
       (``motet_sdk.bundle_build.describe``), run from the image's own
       packages: its commands, tools and schemas, and the protocol it speaks.

    A ``runtime: node26`` bundle builds with the Node recipe on its
    runtime's bundle-base-node (``--base`` names bundle-base; the Node base
    is found beside it, or named by ``MOTET_BUNDLE_BASE_IMAGE_NODE26``), has its
    TypeScript stripped as publish strips it
    (``motet_sdk.bundle_build.strip``), and is described from the stripped
    files. The npm audit is the platform's at publish; the report says so.
    When it has a ``tsconfig.json``, a ``typecheck`` step runs its own
    TypeScript (``tsc --noEmit -p .``, from its dev dependencies) over its
    sources, in its image plus its dev dependencies
    (``testrun.build_node_dev_image``) with no network, so its types are
    checked against the SDK it will run on. A finding there fails the check:
    publish strips types without checking them. ``control_error_warnings``
    flags a ``catch`` in a resumable command that does not rethrow, and the
    describe step's ``warnings`` name each camelCase input field
    (``node_rules.schema_name_warnings``); neither fails the check.

    A bundle that is not hosted (a ``skills`` or ``app`` bundle: no
    commands or tools) has nothing to build or describe. The report says
    which steps ran and which did not.

Dependencies:
    - motet_sdk.bundle_build: the recipe, content key and base identity
    - motet_sdk.bundle_build.describe: describe inside the image
    - motet_sdk.bundle_build.contract: the SDK's contract checks
    - motet_sdk.bundle_build.node_rules: the camelCase input field warnings
    - motet_sdk.permissions: the permission policy
    - yaml: the manifest and config/exec.yaml

Usage:
    from motet_sdk.bundle_build.check import bundle_files, run_check
    report = run_check(Path("my-bundle"), bundle_files(Path("my-bundle")))
    report["ok"], report["content_key"], report["commands"]

Notes:
    - The SDK never imports the Motet runtime: the platform's linter always
      runs as its own process (``python -c`` here, or ``docker run``).
    - ``MOTET_BUNDLE_LINT_IMAGE`` names the lint image; the default is
      ``<registry>/worker-base:v<SDK version>``.
    - The built image is tagged ``motet-bundle-check/<bundle>:<key prefix>``
      on the local engine and never pushed.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from motet_sdk import bundle_build as sdk_build
from motet_sdk import permissions as policy
from motet_sdk.bundle_build import node_rules
from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME
from motet_sdk.bundle_types import declared_namespace

ENV_LINT_IMAGE = "MOTET_BUNDLE_LINT_IMAGE"
# The bundle's own TypeScript, from its dev dependencies (test-node.Dockerfile installs them at /bundle).
TSC = "/bundle/node_modules/typescript/bin/tsc"
CHECK_IMAGE_REPO = "motet-bundle-check"
# Always out of a bundle's files, whatever .bundleignore says.
# node_modules: a Node bundle's packages come from its lockfile, installed in its image.
ALWAYS_IGNORED_DIRS = (".git", "__pycache__", ".motet", ".pytest_cache", "node_modules")

# Runs in the platform's interpreter (the worker-base image, or a local one with the runtime), never in the SDK's process.
_LINT_SCRIPT = r"""
import json, pathlib, sys
from motet.core.bundles.bundle_lint import _lint_bundle
root = pathlib.Path(sys.argv[1])
files = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
passed, errors = _lint_bundle(files)
print(json.dumps({"passed": passed, "errors": [e.model_dump() for e in errors]}))
"""


def default_lint_image() -> str:
    """``MOTET_BUNDLE_LINT_IMAGE``, else the worker-base of this SDK's release."""
    explicit = os.environ.get(ENV_LINT_IMAGE, "").strip()
    if explicit:
        return explicit
    registry = (os.environ.get(sdk_build.ENV_IMAGE_REGISTRY, "").strip() or sdk_build.DEFAULT_IMAGE_REGISTRY).rstrip("/")
    return f"{registry}/worker-base:{sdk_build.release_tag()}"


def is_ignored(rel: str, prefixes: Optional[List[str]] = None) -> bool:
    """Whether a bundle-relative path stays out of the bundle (``.bundleignore`` prefixes plus the always-ignored)."""
    path = rel.replace("\\", "/")
    if any(part in ALWAYS_IGNORED_DIRS for part in path.split("/")[:-1]) or path.endswith((".pyc", ".pyo")):
        return True
    for prefix in prefixes or []:
        if prefix.endswith("/"):
            if path == prefix[:-1] or path.startswith(prefix):
                return True
        elif path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def bundleignore_prefixes(root: Path) -> List[str]:
    """Prefixes from ``.bundleignore`` (one per line, ``#`` comments; a directory gets a trailing ``/``)."""
    prefixes: List[str] = []
    ignore_file = root / ".bundleignore"
    if not ignore_file.is_file():
        return prefixes
    for raw in ignore_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        norm = line.replace("\\", "/").lstrip("./")
        if not norm:
            continue
        if not norm.endswith("/") and (root / norm).is_dir():
            norm = f"{norm}/"
        prefixes.append(norm)
    return prefixes


def bundle_files(root: Path) -> Dict[str, bytes]:
    """The files publish would ship from ``root``: ``{relative path: bytes}``."""
    prefixes = bundleignore_prefixes(root)
    files: Dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if not is_ignored(rel, prefixes):
            files[rel] = path.read_bytes()
    return files


def _yaml(files: Dict[str, bytes], *names: str) -> Dict[str, Any]:
    for name in names:
        if name in files:
            loaded = yaml.safe_load(files[name].decode("utf-8", errors="replace")) or {}
            return loaded if isinstance(loaded, dict) else {}
    return {}


# --- steps ---


def lint(files: Dict[str, bytes], *, image: Optional[str] = None) -> Dict[str, Any]:
    """The platform's lint (in this interpreter when the runtime is here and no image is named, else in
    ``image``) plus the SDK's contract checks."""
    from motet_sdk.bundle_build.contract import contract_errors

    step = _platform_lint(files, image=image)
    # The platform's linter runs some contract checks itself; each finding is reported once.
    seen = {(e.get("file"), e.get("line"), e.get("message")) for e in step["errors"]}
    step["errors"] = list(step["errors"]) + [e for e in contract_errors(files)
                                             if (e["file"], e["line"], e["message"]) not in seen]
    step["ok"] = step["ok"] and not any(e.get("severity") == "error" for e in step["errors"])
    return step


def _runtime_interpreter_has_linter() -> bool:
    """Whether this interpreter has the Motet runtime installed (the platform's linter can run here)."""
    import importlib.util

    try:
        return importlib.util.find_spec("motet") is not None
    except (ImportError, ValueError):
        return False


def _lint_result(ran: Any, where: str) -> Dict[str, Any]:
    line = sdk_build.last_json_line(ran.stdout)
    if ran.returncode != 0 or not line:
        return {"name": "lint", "ok": False, "where": where,
                "errors": [{"file": "", "line": 0, "severity": "error",
                            "message": f"the platform's linter did not run ({where}): "
                                       f"{(ran.stderr or ran.stdout or '').strip()[-800:]}"}]}
    result = json.loads(line)
    return {"name": "lint", "ok": bool(result.get("passed")), "where": where,
            "errors": list(result.get("errors") or [])}


def _platform_lint(files: Dict[str, bytes], *, image: Optional[str] = None) -> Dict[str, Any]:
    """The platform's linter as its own process: this interpreter when it has the runtime, else ``image``."""
    import subprocess
    import sys

    with tempfile.TemporaryDirectory(prefix="motet-lint-") as tmp:
        for rel, content in files.items():
            dest = Path(tmp) / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        os.chmod(tmp, 0o755)
        if image is None and _runtime_interpreter_has_linter():
            ran = subprocess.run([sys.executable, "-c", _LINT_SCRIPT, tmp], capture_output=True, text=True,
                                 timeout=300)
            return _lint_result(ran, "this interpreter")
        image = image or default_lint_image()
        ran = sdk_build._docker(["docker", "run", "--rm", "--network", "none", "-v", f"{tmp}:/bundle:ro",
                                 "-w", "/app", "--entrypoint", "python", image, "-c", _LINT_SCRIPT, "/bundle"],
                                timeout=300)
    return _lint_result(ran, f"image {image}")


def permissions(files: Dict[str, bytes]) -> Dict[str, Any]:
    """The manifest's block, parsed with the seat's policy."""
    manifest = _yaml(files, "manifest.yaml", "manifest.yml")
    declared, problems = policy.parse_permissions(manifest)
    return {"name": "permissions", "ok": not problems, "declared": declared.to_dict(),
            "depends_on": list(declared.depends_on), "problems": problems,
            "block_present": isinstance(manifest.get(policy.MANIFEST_KEY), dict)}


def handlers(files: Dict[str, bytes]) -> Dict[str, Any]:
    """The bundle's ``@motet.on`` handlers and what the platform would refuse about them."""
    from motet_sdk.event_matching import handler_problems
    from motet_sdk.handler_scan import scan_handlers

    manifest = _yaml(files, "manifest.yaml", "manifest.yml")
    namespace = declared_namespace(manifest)
    found, problems = scan_handlers(namespace, files)
    declared, _ = policy.parse_permissions(manifest)
    raw_run_as = manifest.get("run_as")
    run_as = [str(e) for e in (raw_run_as if isinstance(raw_run_as, list) else [raw_run_as] if raw_run_as else [])]
    for handler in found:
        problems.extend(handler_problems(namespace, handler, permissions=declared, run_as=run_as))
    return {"name": "handlers", "ok": not problems, "handlers": [h["name"] for h in found], "problems": problems}


def hosted_requirements(files: Dict[str, bytes]) -> Optional[str]:
    """``worker_requirements_path`` from ``config/exec.yaml``, or None when it names none."""
    return sdk_build.worker_requirements_path(files)


def build_image(
    bundle_id: str, requirements: bytes, *, base_image: str, platform: str = "", runtime: str = DEFAULT_RUNTIME,
    log: Callable[[str], None] = lambda _m: None,
) -> Dict[str, Any]:
    """Build a Python runtime's image as publish does (``bundle.Dockerfile`` on the runtime's interpreter-only
    base, with this SDK as its wheel); the build step's report with the content key."""
    step: Dict[str, Any] = {"name": "build", "ok": False, "base_image": base_image, "runtime": runtime}
    started = time.monotonic()
    requirements = sdk_build.requirement_set(requirements)
    wheel = sdk_build.sdk_wheel()
    log(f"reading the identity of {base_image}")
    identity = sdk_build.read_base_identity(base_image)
    key = sdk_build.content_key(requirements=requirements, base_identity=identity["identity"], sdk_sha256=wheel.sha256)
    step.update({"content_key": key, "base_identity": identity["identity"], "python": identity.get("python"),
                 "machine": identity.get("machine"), "sdk": wheel.version})
    image = f"{CHECK_IMAGE_REPO}/{bundle_id}:{key[:12]}"
    with tempfile.TemporaryDirectory(prefix="motet-check-build-") as tmp:
        ctx = Path(tmp)
        sdk_build.write_context(ctx, requirements)
        argv = sdk_build.build_argv(context_dir=ctx, image_ref=image, platform=platform,
                                    build_args={"BUNDLE_BASE_IMAGE": base_image, "BUNDLE_RUNTIME": runtime})
        log("building " + image)
        ran = sdk_build._docker(argv, timeout=float(os.environ.get("MOTET_DEPLOYER_BUILD_TIMEOUT_SECONDS") or 600))
    output = (ran.stdout or "") + (ran.stderr or "")
    if ran.returncode != 0:
        reason = sdk_build.build_failure_reason(output)
        step["error"] = f"docker build failed with exit code {ran.returncode}" + (f": {reason}" if reason else "")
        step["output_tail"] = output[-4000:]
        return step
    summary = json.loads(sdk_build.read_image_file(image, sdk_build.SUMMARY_PATH).decode("utf-8"))
    if summary.get("requirements_sha256") != hashlib.sha256(requirements).hexdigest():
        step["error"] = "the image's build record is for other requirements"
        return step
    step.update({
        "ok": True, "image": image, "seconds": round(time.monotonic() - started, 1),
        "packages": list(summary.get("packages") or []), "findings": list(summary.get("findings") or []),
        "sbom_sha256": summary.get("sbom_sha256"),
    })
    return step


def build_node_image(
    bundle_id: str, files: Dict[str, bytes], *, base_image: str, runtime: str, platform: str = "",
    log: Callable[[str], None] = lambda _m: None,
) -> Dict[str, Any]:
    """Build a Node runtime's image as publish does (``bundle-node.Dockerfile`` on bundle-base-node)."""
    step: Dict[str, Any] = {"name": "build", "ok": False, "base_image": base_image, "runtime": runtime}
    started = time.monotonic()
    try:
        package_json, lockfile = sdk_build.node_dependencies_of(files)
    except KeyError as exc:
        step["error"] = f"a {runtime} bundle needs worker_lockfile_path and its package.json; {exc.args[0]!r} is missing"
        return step
    dependencies = sdk_build.node_dependencies_bytes(package_json, lockfile)
    log(f"reading the identity of {base_image}")
    identity = sdk_build.read_base_identity(base_image)
    key = sdk_build.content_key(bundle_id=bundle_id, requirements=dependencies, base_identity=identity["identity"],
                                tooling=sdk_build.tooling_sha256(sdk_build.NODE_TOOLING_FILES))
    step.update({"content_key": key, "base_identity": identity["identity"], "node": identity.get("node"),
                 "machine": identity.get("machine"), "sdk": (identity.get("sdk_typescript") or {}).get("version")})
    image = f"{CHECK_IMAGE_REPO}/{bundle_id}:{key[:12]}"
    with tempfile.TemporaryDirectory(prefix="motet-check-build-") as tmp:
        sdk_build.write_node_context(Path(tmp), package_json, lockfile)
        argv = sdk_build.build_argv(context_dir=Path(tmp), image_ref=image, platform=platform,
                                    dockerfile=sdk_build.NODE_DOCKERFILE,
                                    build_args={"BUNDLE_BASE_IMAGE": base_image, "BUNDLE_ID": bundle_id,
                                                "BUNDLE_RUNTIME": runtime})
        log("building " + image)
        ran = sdk_build._docker(argv, timeout=float(os.environ.get("MOTET_DEPLOYER_BUILD_TIMEOUT_SECONDS") or 600))
    output = (ran.stdout or "") + (ran.stderr or "")
    if ran.returncode != 0:
        reason = sdk_build.build_failure_reason(output)
        step["error"] = f"docker build failed with exit code {ran.returncode}" + (f": {reason}" if reason else "")
        step["output_tail"] = output[-4000:]
        return step
    summary = json.loads(sdk_build.read_image_file(image, sdk_build.SUMMARY_PATH).decode("utf-8"))
    if summary.get("dependencies_sha256") != hashlib.sha256(dependencies).hexdigest():
        step["error"] = "the image's build record is for other dependencies"
        return step
    step.update({"ok": True, "image": image, "seconds": round(time.monotonic() - started, 1),
                 "packages": list(summary.get("packages") or []), "sdk_frozen": summary.get("sdk"),
                 "findings": list(summary.get("findings") or []), "sbom_sha256": summary.get("sbom_sha256")})
    return step


def strip(base_image: str, files: Dict[str, bytes]) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    """Strip a Node bundle's TypeScript as publish does: the step, and the files publish would store."""
    from motet_sdk.bundle_build.strip import StripError, sources, strip_in_image

    todo = sources(files)
    try:
        stripped = strip_in_image(base_image, files)
    except StripError as exc:
        return {"name": "strip", "ok": False, "error": str(exc), "details": exc.details}, files
    return {"name": "strip", "ok": True, "stripped": todo}, stripped


TSCONFIG = "tsconfig.json"


def typecheck(image: str, bundle_id: str, files: Dict[str, bytes], *, platform: str = "",
              log: Callable[[str], None] = lambda _m: None) -> Dict[str, Any]:
    """``tsc --noEmit -p .`` with the bundle's own TypeScript, in its image plus its dev dependencies, no network."""
    from motet_sdk.bundle_build.run import BUNDLE_CODE_DIR
    from motet_sdk.bundle_build.testrun import build_node_dev_image, sandbox_argv, write_files

    started = time.monotonic()
    try:
        ref = build_node_dev_image(image, files, platform=platform, log=log)
    except sdk_build.BuildError as exc:
        return {"name": "typecheck", "ok": False, "error": str(exc), "details": exc.details}
    log("tsc --noEmit")
    with tempfile.TemporaryDirectory(prefix="motet-tsc-") as tmp:
        files_dir = Path(tmp) / "bundle"
        write_files(files, files_dir)
        workdir = f"{BUNDLE_CODE_DIR}/{bundle_id}"
        argv = sandbox_argv(files_dir, workdir, bundle_id, network=False)
        argv += [ref, "sh", "-c", f"test -f {TSC} || exit 127; exec node {TSC} --noEmit --pretty false -p ."]
        ran = sdk_build._docker(argv, timeout=600)
    output = ((ran.stdout or "") + (ran.stderr or "")).strip()
    step: Dict[str, Any] = {"name": "typecheck", "ok": ran.returncode == 0, "seconds": round(time.monotonic() - started, 1)}
    if ran.returncode == 127:
        step["error"] = ("the bundle has a tsconfig.json but no TypeScript among its dev dependencies: "
                         "npm install --save-dev typescript")
    elif ran.returncode != 0:
        step["error"] = f"tsc found {sum(1 for ln in output.splitlines() if ': error TS' in ln)} type error(s)"
        step["findings"] = output.splitlines()[-60:]
    return step


def describe(image: str, bundle_id: str, files: Dict[str, bytes]) -> Dict[str, Any]:
    """Describe inside the built image: commands, tools and their schemas, and the protocol."""
    from motet_sdk.bundle_build.describe import DescribeError, describe_in_image

    try:
        described = describe_in_image(image, bundle_id, files)
    except DescribeError as exc:
        return {"name": "describe", "ok": False, "error": str(exc), "details": exc.details}
    return {"name": "describe", "ok": True, "protocol": described.get("protocol"),
            "sdk": described.get("sdk"), "commands": described.get("commands") or [],
            "tools": described.get("tools") or [], "hooks": described.get("hooks") or {}}


def run_check(
    root: Path, files: Dict[str, bytes], *, base_image: Optional[str] = None, lint_image: Optional[str] = None,
    platform: str = "", build: bool = True,
    log: Callable[[str], None] = lambda _m: None,
) -> Dict[str, Any]:
    """Every check publish would make, as one report (``ok`` is the verdict)."""
    manifest = _yaml(files, "manifest.yaml", "manifest.yml")
    bundle_id = str(manifest.get("name") or root.name).strip()
    report: Dict[str, Any] = {
        "bundle": {"id": bundle_id, "version": str(manifest.get("version") or ""), "path": str(root)},
        "sdk": sdk_build.release_tag(), "steps": [], "not_checked": [], "commands": [], "tools": [],
        "content_key": None,
    }
    steps: List[Dict[str, Any]] = report["steps"]
    if not manifest:
        steps.append({"name": "manifest", "ok": False, "error": "no manifest.yaml"})
        report["ok"] = False
        return report
    log("lint")
    steps.append(lint(files, image=lint_image))
    steps.append(permissions(files))
    steps.append(handlers(files))
    requirements_path = hosted_requirements(files)
    if not sdk_build.is_hosted(files):
        report["hosted"] = False
        kind = str(manifest.get("type") or "")
        report["not_checked"].append(f"build: a {kind or 'bundle'} type bundle has no code, so no worker image "
                                     f"to build")
    elif not build:
        report["hosted"] = True
        report["not_checked"].append("build and describe: --no-build")
    elif requirements_path is not None and requirements_path not in files:
        report["hosted"] = True
        steps.append({"name": "build", "ok": False, "error": f"worker_requirements_path {requirements_path!r} is not in the bundle"})
    else:
        report["hosted"] = True
        runtime = sdk_build.runtime_of(files)
        node = sdk_build.is_node(files)
        base = sdk_build.base_image_for(runtime, base_image or "")
        try:
            if node:
                built = build_node_image(bundle_id, files, base_image=base, runtime=runtime, platform=platform,
                                         log=log)
            else:
                built = build_image(bundle_id, sdk_build.requirements_of(files), base_image=base, platform=platform,
                                    runtime=runtime, log=log)
        except sdk_build.BuildError as exc:
            built = {"name": "build", "ok": False, "error": str(exc), "details": exc.details}
        steps.append(built)
        report["content_key"] = built.get("content_key")
        if node:
            report["not_checked"].append("the npm audit: publish audits the image's packages with OSV")
        if built.get("ok") and node:
            if TSCONFIG in files:
                steps.append(typecheck(built["image"], bundle_id, files, platform=platform, log=log))
            else:
                report["not_checked"].append("types: no tsconfig.json, so tsc did not run (publish strips types "
                                             "without checking them)")
            log("strip")
            stripped_step, files = strip(base, files)
            steps.append(stripped_step)
            if not stripped_step["ok"]:
                built = {"ok": False}
        if built.get("ok"):
            log("describe")
            described = describe(built["image"], bundle_id, files)
            steps.append(described)
            if node and described.get("ok"):
                described["warnings"] = node_rules.schema_name_warnings(
                    list(described.get("commands") or []) + list(described.get("tools") or []))
            report["commands"] = described.get("commands", [])
            report["tools"] = described.get("tools", [])
    if "config/exec.yaml" in files and _yaml(files, "config/exec.yaml").get("requirements_path"):
        report["not_checked"].append("the exec image (config/exec.yaml requirements_path): publish builds it on the image stack")
    report["ok"] = all(step.get("ok") for step in steps)
    return report


__all__ = [
    "ALWAYS_IGNORED_DIRS",
    "ENV_LINT_IMAGE",
    "build_image",
    "bundle_files",
    "bundleignore_prefixes",
    "default_lint_image",
    "describe",
    "hosted_requirements",
    "is_ignored",
    "lint",
    "permissions",
    "run_check",
    "typecheck",
]
