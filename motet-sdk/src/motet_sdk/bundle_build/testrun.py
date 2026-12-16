"""
Motet SDK - Run a bundle's own tests inside its image

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    What ``motet bundle test`` does: the bundle's image (a hosted
    bundle's built as publish builds it, cached; otherwise the SDK alone),
    plus the locked test runner (``test.Dockerfile``: pytest from
    ``bundle-test.txt`` and the bundle's ``tests/requirements.txt``, after
    the bundle's own packages on the path), then
    ``python3 -m pytest`` in a container shaped like a seat's bundle
    container: user ``nobody``, every capability dropped, read-only root,
    tmpfs ``/tmp``, no network unless asked, the files publish ships
    read-only at ``/bundle/<id>`` (the working directory, and
    ``MOTET_BUNDLE_DIR``). So the tests import exactly the packages a seat
    gives the bundle, with the SDK's doubles (``MockMotetContext``,
    ``LocalRuntime``) at hand. The result is pytest's exit code and a
    summary from its JUnit XML.

    A ``node26`` bundle's tests run ``npm test`` in the same sandbox, on
    its image plus its lockfile installed again with dev dependencies
    (``test-node.Dockerfile``: ``/bundle/node_modules``, with the SDK
    frozen into the image), ``NODE_ENV=test``. Arguments after the path go
    to the test script (``npm test -- ARGS``). A ``node --test`` script
    also writes JUnit XML (the reporter flags in ``NODE_OPTIONS``), so the
    summary is the same; another runner's tests give the exit code alone.
    ``build_node_dev_image`` is also the image ``bundle check``'s tsc step
    runs in.

Dependencies:
    - The Docker CLI
    - motet_sdk.bundle_build / check / run: the image and the bundle's files

Usage:
    from motet_sdk.bundle_build.testrun import run_tests
    report = run_tests(Path("my-bundle"), pytest_args=["-k", "probe"])
    report["exit_code"], report["summary"]
    run_tests(Path("my-ts-bundle"), pytest_args=["--test-name-pattern", "table"])   # npm test -- ARGS
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

from motet_sdk import bundle_build as sdk_build
from motet_sdk.bundle_build import check
from motet_sdk.bundle_build.run import BUNDLE_CODE_DIR, BUNDLE_PROCESS_USER, resolve_image

TEST_DOCKERFILE = sdk_build.TEST_DOCKERFILE
TEST_LOCK = sdk_build.TEST_LOCK
TEST_IMAGE_REPO = "motet-bundle-test"
TEST_REQUIREMENTS = "tests/requirements.txt"
NODE_TEST_DOCKERFILE = sdk_build.NODE_TEST_DOCKERFILE
NODE_DEV_SCRIPT = sdk_build.NODE_DEV_SCRIPT
# A node --test script writes Node's own output and JUnit XML for the summary; other runners ignore the flags.
NODE_JUNIT_OPTIONS = ("--test-reporter=spec --test-reporter-destination=stdout "
                      "--test-reporter=junit --test-reporter-destination=/out/junit.xml")


def summarize_junit(xml_text: str) -> Dict[str, Any]:
    """Counts and the failed tests from JUnit XML: pytest's (counts on each testsuite) or Node's (testcases alone)."""
    root = ElementTree.fromstring(xml_text)
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    summary: Dict[str, Any] = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "seconds": 0.0, "failed": []}
    if not any(suite.get("tests") is not None for suite in suites):
        # Node's reporter: testcases (some inside a testsuite per describe) and no counts.
        for case in root.iter("testcase"):
            summary["tests"] += 1
            summary["seconds"] += float(case.get("time") or 0)
            if case.find("skipped") is not None:
                summary["skipped"] += 1
            problem = case.find("failure") if case.find("failure") is not None else case.find("error")
            if problem is not None:
                summary["failures"] += 1
                summary["failed"].append({"test": f"{case.get('classname')}::{case.get('name')}",
                                          "message": (problem.get("message") or "")[:500]})
        summary["seconds"] = round(summary["seconds"], 3)
        return summary
    for suite in suites:
        for key in ("tests", "failures", "errors", "skipped"):
            summary[key] += int(suite.get(key) or 0)
        summary["seconds"] += float(suite.get("time") or 0)
        for case in suite.iter("testcase"):
            problem = case.find("failure") if case.find("failure") is not None else case.find("error")
            if problem is not None:
                summary["failed"].append({"test": f"{case.get('classname')}::{case.get('name')}",
                                          "message": (problem.get("message") or "")[:500]})
    summary["seconds"] = round(summary["seconds"], 3)
    return summary


def build_test_image(bundle_image: str, test_requirements: bytes, *, platform: str = "",
               log: Callable[[str], None] = lambda _m: None) -> str:
    """The bundle image with the test runner on it (built once per image and test requirements)."""
    image_id = sdk_build._docker(["docker", "image", "inspect", "--format", "{{.Id}}", bundle_image], timeout=30)
    identity = (image_id.stdout or "").strip() or bundle_image
    tag = hashlib.sha256(identity.encode() + b"\0" + TEST_LOCK.read_bytes() + b"\0" + TEST_DOCKERFILE.read_bytes()
                         + b"\0" + test_requirements).hexdigest()[:12]
    name = bundle_image.split("/")[-1].split(":")[0].split("@")[0]
    ref = f"{TEST_IMAGE_REPO}/{name}:{tag}"
    with tempfile.TemporaryDirectory(prefix="motet-test-build-") as tmp:
        ctx = Path(tmp)
        shutil.copy2(TEST_LOCK, ctx / TEST_LOCK.name)
        (ctx / "test-requirements.txt").write_bytes(test_requirements)
        argv = sdk_build.build_argv(context_dir=ctx, image_ref=ref, dockerfile=TEST_DOCKERFILE, target=None,
                                    platform=platform, build_args={"BUNDLE_IMAGE": bundle_image})
        log(f"building {ref}")
        built = sdk_build._docker(argv, timeout=600)
    if built.returncode != 0:
        raise sdk_build.BuildError("the test image did not build",
                                   details={"output_tail": ((built.stdout or "") + (built.stderr or ""))[-4000:]})
    return ref


def build_node_dev_image(bundle_image: str, files: Dict[str, bytes], *, platform: str = "",
                         log: Callable[[str], None] = lambda _m: None) -> str:
    """A Node bundle's image with its dev dependencies at /bundle/node_modules (built once per image and lockfile)."""
    package_json, lockfile = sdk_build.node_dependencies_of(files)
    image_id = sdk_build._docker(["docker", "image", "inspect", "--format", "{{.Id}}", bundle_image], timeout=30)
    identity = (image_id.stdout or "").strip() or bundle_image
    digest = hashlib.sha256(identity.encode())
    for part in (NODE_TEST_DOCKERFILE.read_bytes(), NODE_DEV_SCRIPT.read_bytes(), package_json, lockfile):
        digest.update(b"\0" + part)
    name = bundle_image.split("/")[-1].split(":")[0].split("@")[0]
    ref = f"{TEST_IMAGE_REPO}/{name}:{digest.hexdigest()[:12]}"
    if sdk_build._docker(["docker", "image", "inspect", ref], timeout=30).returncode == 0:
        return ref
    with tempfile.TemporaryDirectory(prefix="motet-test-build-") as tmp:
        ctx = Path(tmp)
        (ctx / "package.json").write_bytes(package_json)
        (ctx / "package-lock.json").write_bytes(lockfile)
        shutil.copy2(NODE_DEV_SCRIPT, ctx / NODE_DEV_SCRIPT.name)
        argv = sdk_build.build_argv(context_dir=ctx, image_ref=ref, dockerfile=NODE_TEST_DOCKERFILE, target=None,
                                    platform=platform, build_args={"BUNDLE_IMAGE": bundle_image})
        log(f"building {ref} (dev dependencies)")
        built = sdk_build._docker(argv, timeout=900)
    if built.returncode != 0:
        output = (built.stdout or "") + (built.stderr or "")
        raise sdk_build.BuildError(sdk_build.build_failure_reason(output) or "the test image did not build",
                                   details={"output_tail": output[-4000:]})
    return ref


def sandbox_argv(files_dir: Path, workdir: str, bundle_id: str, *, network: bool,
                 out_dir: Optional[Path] = None) -> List[str]:
    """``docker run`` shaped like a seat's bundle container, the bundle's files read-only at ``workdir``."""
    argv = ["docker", "run", "--rm", "--user", BUNDLE_PROCESS_USER, "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:rw,nosuid,size=512m",
            "-v", f"{files_dir}:{workdir}:ro", "-w", workdir,
            "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", f"MOTET_BUNDLE_DIR={workdir}",
            "-e", f"MOTET_WORKER_BUNDLE_ID={bundle_id}"]
    if out_dir is not None:
        argv += ["-v", f"{out_dir}:/out"]
    if not network:
        argv += ["--network", "none"]
    return argv


def write_files(files: Dict[str, bytes], files_dir: Path) -> None:
    """The files publish would ship, under ``files_dir`` (readable by nobody)."""
    for rel, content in files.items():
        dest = files_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
    os.chmod(files_dir, 0o755)


def run_tests(root: Path, *, pytest_args: Optional[List[str]] = None, image: Optional[str] = None,
              base_image: Optional[str] = None, platform: str = "", network: bool = False, timeout: float = 1800,
              log: Callable[[str], None] = lambda _m: None) -> Dict[str, Any]:
    """Run the bundle's tests inside its image (pytest, or a Node runtime's ``npm test``); ``exit_code`` is theirs."""
    root = root.resolve()
    files = check.bundle_files(root)
    manifest = yaml.safe_load(files.get("manifest.yaml", b"") or b"") or {}
    bundle_id = str(manifest.get("name") or root.name).strip().lower()
    chosen = resolve_image(root, files, bundle_id, image=image, base_image=base_image or sdk_build.default_base_image(),
                           platform=platform, log=log)
    node = sdk_build.is_node(files)
    if node:
        scripts = (json.loads(files.get("package.json", b"{}") or b"{}") or {}).get("scripts") or {}
        if not scripts.get("test"):
            raise sdk_build.BuildError('package.json has no "test" script: add one, e.g. "test": "node --test '
                                       '\\"tests/**/*.test.ts\\""')
        ref = build_node_dev_image(chosen["image"], files, platform=platform, log=log)
    else:
        ref = build_test_image(chosen["image"], files.get(TEST_REQUIREMENTS, b""), platform=platform, log=log)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="motet-test-") as tmp:
        files_dir, out_dir = Path(tmp) / "bundle", Path(tmp) / "out"
        write_files(files, files_dir)
        out_dir.mkdir()
        os.chmod(out_dir, 0o777)
        workdir = f"{BUNDLE_CODE_DIR}/{bundle_id}"
        argv = sandbox_argv(files_dir, workdir, bundle_id, network=network, out_dir=out_dir)
        if node:
            argv += ["-e", f"NODE_OPTIONS={NODE_JUNIT_OPTIONS}", ref, "npm", "test", "--silent",
                     *(["--", *pytest_args] if pytest_args else [])]
        else:
            argv += [ref, "python3", "-m", "pytest", "-p", "no:cacheprovider", "--junitxml=/out/junit.xml",
                     *(pytest_args or [])]
        log("running the bundle's tests in its image")
        ran = sdk_build._docker(argv, timeout=timeout)
        junit = out_dir / "junit.xml"
        summary = summarize_junit(junit.read_text()) if junit.is_file() else None
    return {"bundle": {"id": bundle_id, "path": str(root)}, "image": {**chosen, "test_image": ref},
            "exit_code": ran.returncode, "ok": ran.returncode == 0, "summary": summary,
            "seconds": round(time.monotonic() - started, 1),
            "output": ((ran.stdout or "") + (ran.stderr or ""))[-20000:], "network": network,
            "runner": "npm test" if node else "pytest"}


__all__ = ["build_node_dev_image", "build_test_image", "run_tests", "sandbox_argv", "summarize_junit", "write_files"]
