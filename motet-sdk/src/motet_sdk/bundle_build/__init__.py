"""
Motet SDK - The hosted bundle image build

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    The recipes for a hosted bundle's image, shipped with the SDK so the
    platform (at publish) and ``motet bundle check`` (on a laptop or in
    CI) build it the same way, with ``--provenance=false``.

    A Python runtime's bundle (``runtime: python3.14``, the default):
    ``bundle.Dockerfile`` (target ``bundle``) on the runtime's
    interpreter-only base, over a scratch context holding the bundle's
    requirements (``requirements.in``), this release's SDK as a wheel
    (``sdk/``, packed from the running SDK by ``sdk_wheel``, never fetched
    from a package index), the locked build tools (``bundle-build.txt``),
    the build step (``build_bundle_env.py``) and the bytecode step
    (``python_bytecode.py``). The image's ``/opt/bundle`` holds the SDK,
    its dependencies and the bundle's own requirements, everything the
    bundle process imports, each with unchecked-hash bytecode compiled by
    the base's interpreter, so the process compiles none of it at start.

    Its content key names what decides the image's content: the
    requirement set (``requirement_set``: the file's requirement lines,
    comments and order aside), the SDK wheel's hash, the base's identity
    (interpreter and machine, ``identity.py`` run inside the base) and the
    build tooling (the four files here). The key names no bundle and
    neither does the image, so two bundles with the same requirement set
    share one image: every bundle that needs only the SDK runs on the same
    one. Two builds with one key make the same image, so a publish whose
    key already has a pin reuses it; a requirements file that does not pin
    its packages keeps the resolution its first build made until its
    requirement set changes.

    A Node runtime's bundle (``runtime: node26``) has a second recipe beside it:
    ``bundle-node.Dockerfile`` on ``bundle-base-node`` over a context of
    the bundle's ``package.json``, its lockfile (``worker_lockfile_path``)
    and ``build_bundle_node_env.mjs`` (``write_node_context``), which
    installs the lockfile and freezes the release's ``@motet/sdk`` in. Its
    content key names the bundle and hashes the two files together
    (``node_dependencies_bytes``) and the Node recipe (``NODE_TOOLING_FILES``).

    Each runtime has its own base, found beside the ``bundle-base`` ref
    (``runtime_base_for``: ``bundle-base:py3.14-<tag>`` for ``python3.14``,
    ``bundle-base-node:26-<tag>`` for ``node26``) unless the runtime's
    variable names it (``runtime_base_env``: ``MOTET_BUNDLE_BASE_IMAGE_NODE26``).

    Who is hosted: a bundle that ships command or tool modules
    (``code_files``: ``commands/*`` or ``tools/*`` in Python, TypeScript or
    JavaScript, not named ``_*``),
    whoever publishes it, or one whose ``config/exec.yaml`` names
    ``worker_requirements_path`` (``is_hosted``). A hosted bundle with no
    requirements file builds on an empty one (``requirements_of``). Only a ``tools``
    bundle has code; every other type has no worker image.

    A skills bundle's exec image context (``write_exec_context``) holds its
    requirements, the build tools, ``build_inline_env.py`` and
    ``inline.json`` (``inline_index``: each skill script's path,
    ``# /// script`` block and lockfile, never its code), from which the
    build resolves the scripts' inline dependencies. It carries no SDK.

Dependencies:
    - The Docker CLI with BuildKit (build, run) where a build runs
    - motet_sdk._version: the default base image's tag
    - motet_sdk.bundle_types: where a bundle's exec config lives (``EXEC_FILES``)
    - motet_sdk.bundle_build.sdk_wheel: this release's SDK, packed for the build

Usage:
    from motet_sdk import bundle_build

    requirements = bundle_build.requirement_set(bundle_build.requirements_of(files))
    bundle_build.write_context(ctx_dir, requirements)
    base = bundle_build.base_image_for("python3.14")
    argv = bundle_build.build_argv(context_dir=ctx_dir, image_ref="local/x:1",
                                   build_args={"BUNDLE_BASE_IMAGE": base, "BUNDLE_RUNTIME": "python3.14"})
    identity = bundle_build.read_base_identity(base)["identity"]
    key = bundle_build.content_key(requirements=requirements, base_identity=identity,
                                   sdk_sha256=bundle_build.sdk_wheel().sha256)

    bundle_build.is_hosted(files)        # code, or a declared worker_requirements_path
    bundle_build.requirements_of(files)  # the requirements bytes (b"" when none is declared)

Notes:
    - ``MOTET_BUNDLE_BASE_IMAGE`` names the release's ``bundle-base`` ref,
      the registry and tag every runtime's base is found beside; without it
      the default is ``<MOTET_IMAGE_REGISTRY or ghcr.io/motet-ai>/bundle-base:v<SDK version>``.
    - The key includes the base's machine architecture: an arm64 build on a
      laptop and the platform's amd64 build have different keys.
    - The base's identity is read by running ``identity.py``'s source on
      the base's own ``python3`` (standard library only), so a base needs
      no SDK to be identified.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from motet_sdk._version import get_version
from motet_sdk.bundle_types import EXEC_FILES
from motet_sdk.bundle_build.sdk_wheel import sdk_wheel
from motet_sdk.bundle_runtimes import (
    DEFAULT_RUNTIME,
    LANGUAGE_NODE,
    LOCKFILE_KEY,
    PACKAGE_JSON,
    PACKAGES_PATH,
    RUNTIME_KEY,
    base_repository,
    base_tag,
    runtime_language,
)

BUILD_DIR = Path(__file__).resolve().parent
BUNDLE_DOCKERFILE = BUILD_DIR / "bundle.Dockerfile"
BUILD_ENV_SCRIPT = BUILD_DIR / "build_bundle_env.py"
TOOLS_LOCK = BUILD_DIR / "bundle-build.txt"
# Compiles a prefix's packages to unchecked-hash bytecode on the image's own
# interpreter and checks it (run as a file; Motet's runtime images use it too).
BYTECODE_SCRIPT = BUILD_DIR / "python_bytecode.py"
# Copied next to requirements.in in every bundle image build context (the
# platform's exec image build uses the same files).
CONTEXT_FILES = (TOOLS_LOCK, BUILD_ENV_SCRIPT, BYTECODE_SCRIPT)
# A skills bundle's exec image also builds its scripts' inline (PEP 723) dependencies.
INLINE_ENV_SCRIPT = BUILD_DIR / "build_inline_env.py"
INLINE_INDEX_NAME = "inline.json"
EXEC_CONTEXT_FILES = (*CONTEXT_FILES, INLINE_ENV_SCRIPT)
TOOLING_FILES = (BUNDLE_DOCKERFILE, BUILD_ENV_SCRIPT, TOOLS_LOCK, BYTECODE_SCRIPT)
# A Node runtime's recipe (bundle-node.Dockerfile on bundle-base-node), over a
# context of the bundle's package.json, its lockfile and the build step.
NODE_DOCKERFILE = BUILD_DIR / "bundle-node.Dockerfile"
NODE_BUILD_SCRIPT = BUILD_DIR / "build_bundle_node_env.mjs"
NODE_CONTEXT_FILES = (NODE_BUILD_SCRIPT,)
NODE_TOOLING_FILES = (NODE_DOCKERFILE, NODE_BUILD_SCRIPT)
NODE_LOCKFILE_NAME = "package-lock.json"
# The release's packed @motet/sdk in bundle-base-node: the build installs it as
# the bundle's node_modules/@motet/sdk, and publish strips with its dist/strip.js.
NODE_SDK_PATH = "/opt/motet/sdk-typescript"
# The TypeScript host a Node bundle runs, inside its packages (the packed SDK's ./host export).
NODE_HOST_ENTRY = "node_modules/@motet/sdk/dist/host.js"
# The image label a bundle image names its runtime with (the Docker seat reads it).
RUNTIME_LABEL = "dev.motet.bundle.runtime"
# `motet bundle test` adds these to the bundle's image (never part of a pin).
TEST_DOCKERFILE = BUILD_DIR / "test.Dockerfile"
TEST_LOCK = BUILD_DIR / "bundle-test.txt"
# A Node runtime's: its lockfile installed again with dev dependencies, for its tests and its tsc.
NODE_TEST_DOCKERFILE = BUILD_DIR / "test-node.Dockerfile"
NODE_DEV_SCRIPT = BUILD_DIR / "install_bundle_node_dev.mjs"
BUNDLE_TARGET = "bundle"
REQUIREMENTS_NAME = "requirements.in"
# Where a Python bundle image's build context carries this release's SDK wheel.
SDK_CONTEXT_DIR = "sdk"
IDENTITY_SCRIPT = BUILD_DIR / "identity.py"
SUMMARY_PATH = "/opt/bundle.meta/summary.json"
SBOM_PATH = "/opt/bundle.meta/sbom.cdx.json"

ENV_BASE_IMAGE = "MOTET_BUNDLE_BASE_IMAGE"
ENV_IMAGE_REGISTRY = "MOTET_IMAGE_REGISTRY"
DEFAULT_IMAGE_REGISTRY = "ghcr.io/motet-ai"
# Bumped when what the key covers changes, so old index entries stop matching.
KEY_VERSION = 2


class BuildError(RuntimeError):
    """A bundle image step failed; ``details`` carries the tool's output tail."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.details = dict(details or {})


WORKER_REQUIREMENTS_KEY = "worker_requirements_path"


# A command or tool module: Python, or TypeScript / JavaScript for a Node runtime's bundle.
CODE_SUFFIXES = (".py", ".ts", ".mts", ".js", ".mjs")


def code_files(files: Dict[str, Any]) -> List[str]:
    """The bundle's command and tool modules: what makes it hosted, and what describe must import."""
    return sorted(
        k for k in files
        if (k.startswith("commands/") or k.startswith("tools/")) and k.endswith(CODE_SUFFIXES)
        and not k.endswith(".d.ts") and "/node_modules/" not in f"/{k}" and not Path(k).name.startswith("_")
        and ".test." not in Path(k).name
    )


def exec_config(files: Dict[str, Any]) -> Dict[str, Any]:
    """``config/exec.yaml`` read as a mapping; {} when the bundle has none or it does not parse."""
    import yaml

    for name in EXEC_FILES:
        raw = files.get(name)
        if raw is None:
            continue
        try:
            loaded = yaml.safe_load(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw) or {}
        except yaml.YAMLError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def worker_requirements_path(files: Dict[str, Any]) -> Optional[str]:
    """``worker_requirements_path`` from ``config/exec.yaml``, or None when it names none."""
    path = str(exec_config(files).get(WORKER_REQUIREMENTS_KEY) or "").strip()
    return path or None


def worker_lockfile_path(files: Dict[str, Any]) -> Optional[str]:
    """``worker_lockfile_path`` from ``config/exec.yaml`` (a Node runtime's npm lockfile), or None."""
    path = str(exec_config(files).get(LOCKFILE_KEY) or "").strip()
    return path or None


def runtime_of(files: Dict[str, Any]) -> str:
    """The runtime ``config/exec.yaml`` names, as written; ``DEFAULT_RUNTIME`` when it names none."""
    raw = exec_config(files).get(RUNTIME_KEY)
    return raw.strip() if isinstance(raw, str) and raw.strip() else DEFAULT_RUNTIME


def is_node(files: Dict[str, Any]) -> bool:
    """Whether the bundle's process runs on a Node runtime (``runtime: node26``)."""
    return runtime_language(runtime_of(files)) == LANGUAGE_NODE


def is_hosted(files: Dict[str, Any]) -> bool:
    """Whether the bundle runs in its own bundle process: it ships code, or declares worker dependencies."""
    return (bool(code_files(files)) or worker_requirements_path(files) is not None
            or worker_lockfile_path(files) is not None)


def _as_bytes(raw: Any) -> bytes:
    return raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")


def node_dependencies_of(files: Dict[str, Any]) -> Tuple[bytes, bytes]:
    """A Node runtime's ``(package.json, lockfile)`` bytes: ``package.json`` beside the declared lockfile.

    Raises ``KeyError`` naming the file the bundle does not ship (or the
    missing ``worker_lockfile_path``).
    """
    lockfile = worker_lockfile_path(files)
    if lockfile is None:
        raise KeyError(LOCKFILE_KEY)
    package_json = str(Path(lockfile).parent / PACKAGE_JSON) if "/" in lockfile else PACKAGE_JSON
    return _as_bytes(files[package_json]), _as_bytes(files[lockfile])


def node_dependencies_bytes(package_json: bytes, lockfile: bytes) -> bytes:
    """One byte string for a Node bundle's dependencies (what its content key and build record hash)."""
    return b"package.json\0" + package_json + b"\0package-lock.json\0" + lockfile


def requirements_of(files: Dict[str, Any]) -> bytes:
    """A hosted bundle's requirements: the declared file's bytes, or none (``b""``) when it declares none.

    Raises ``KeyError`` when ``config/exec.yaml`` names a file the bundle does not ship.
    """
    path = worker_requirements_path(files)
    if path is None:
        return b""
    raw = files[path]
    return raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")


def release_tag() -> str:
    """The image tag of the release this SDK belongs to (``v<version>``)."""
    return f"v{get_version()}"


def default_base_image() -> str:
    """``MOTET_BUNDLE_BASE_IMAGE``, else the bundle-base of this SDK's release."""
    explicit = os.environ.get(ENV_BASE_IMAGE, "").strip()
    if explicit:
        return explicit
    registry = (os.environ.get(ENV_IMAGE_REGISTRY, "").strip() or DEFAULT_IMAGE_REGISTRY).rstrip("/")
    return f"{registry}/bundle-base:{release_tag()}"


def runtime_base_for(base_image: str, runtime: str) -> str:
    """A runtime's base image beside a bundle-base ref: the runtime's repository, its tag prefix and the same tag.

    ``.../bundle-base:v1`` gives ``.../bundle-base-node:26-v1`` for ``node26`` and
    ``.../bundle-base:py3.14-v1`` for ``python3.14``. A ref with no tag
    means ``latest`` (``.../bundle-base-node:26-latest``).
    "" for a ref by digest or of another repository, which names no
    neighbour.
    """
    ref = str(base_image or "").strip()
    repository, prefix = base_repository(runtime), base_tag(runtime)
    if "@" in ref:
        return ""
    head, slash, last = ref.rpartition("/")
    repo, _, tag = last.partition(":")
    if repo != "bundle-base":
        return ""
    return f"{head}{slash}{repository}:{prefix}-{tag or 'latest'}"


def runtime_base_env(runtime: str) -> str:
    """The variable that names one runtime's base image outright: ``MOTET_BUNDLE_BASE_IMAGE_NODE26``,
    ``MOTET_BUNDLE_BASE_IMAGE_PYTHON3_14``."""
    return f"{ENV_BASE_IMAGE}_" + re.sub(r"[^A-Z0-9]", "_", str(runtime).upper())


def default_runtime_base_image(runtime: str, base_image: str = "") -> str:
    """A runtime's base image: the runtime's own variable (``runtime_base_env``), else its base beside the
    bundle-base (``runtime_base_for``)."""
    base = base_image or default_base_image()
    explicit = os.environ.get(runtime_base_env(runtime), "").strip()
    return explicit or runtime_base_for(base, runtime)


def base_image_for(runtime: str, base_image: str = "") -> str:
    """The base a runtime's bundle image builds on: the runtime's own base beside the bundle-base ref."""
    return default_runtime_base_image(runtime, base_image)


def write_node_context(context_dir: Path, package_json: bytes, lockfile: bytes) -> None:
    """Fill a Node bundle's scratch build context: its package.json and lockfile and the build step, nothing else."""
    context_dir.mkdir(parents=True, exist_ok=True)
    (context_dir / PACKAGE_JSON).write_bytes(package_json)
    (context_dir / NODE_LOCKFILE_NAME).write_bytes(lockfile)
    for src in NODE_CONTEXT_FILES:
        shutil.copy2(src, context_dir / src.name)


def requirement_set(requirements: bytes) -> bytes:
    """A requirements file as the set of its requirement lines: no comments or blank lines, sorted, one per line.

    What a Python bundle's image is built from and keyed on, so two files
    that ask for the same packages (a scaffold's comment-only file and no
    file at all) give the same image.
    """
    lines = {line.split("#", 1)[0].strip() for line in requirements.decode("utf-8").splitlines()}
    return "".join(f"{line}\n" for line in sorted(lines - {""})).encode("utf-8")


def _write_tools_context(context_dir: Path, requirements: bytes) -> None:
    context_dir.mkdir(parents=True, exist_ok=True)
    (context_dir / REQUIREMENTS_NAME).write_bytes(requirements)
    for src in CONTEXT_FILES:
        shutil.copy2(src, context_dir / src.name)


def write_context(context_dir: Path, requirements: bytes) -> None:
    """Fill a Python bundle's scratch build context: ``requirements.in``, this release's SDK wheel under
    ``sdk/`` and the build's own inputs, nothing else."""
    _write_tools_context(context_dir, requirements)
    wheel = sdk_wheel()
    (context_dir / SDK_CONTEXT_DIR).mkdir(exist_ok=True)
    (context_dir / SDK_CONTEXT_DIR / wheel.filename).write_bytes(wheel.content)


def inline_index(files: Dict[str, Any]) -> bytes:
    """``inline.json`` for the exec build: each skill script's path, block and lockfile text, in path order.

    Only the blocks enter the build, never a line of a script's code.
    """
    from motet_sdk.inline_script import inline_scripts

    as_bytes = {p: _as_bytes(v) for p, v in files.items()}
    scripts = [{"path": s.path, "block": s.block,
                "lock": as_bytes[s.lockfile].decode("utf-8") if s.lockfile else ""}
               for s in inline_scripts(as_bytes)]
    return json.dumps({"scripts": scripts}, indent=2, sort_keys=True).encode("utf-8")


#: ``inline.json`` for a bundle whose skill scripts carry no inline dependencies: the inline step records nothing.
EMPTY_INLINE_INDEX = json.dumps({"scripts": []}, indent=2, sort_keys=True).encode("utf-8")


def write_exec_context(context_dir: Path, requirements: bytes, index: Optional[bytes] = None) -> None:
    """An exec image's build context: its requirements, the build tools, the inline build step and ``inline.json``.

    The exec Dockerfile's ``resolve`` stage always copies the inline step and ``inline.json``. With ``index`` (a
    bundle whose skill scripts carry inline dependencies) ``inline.json`` is that index; without, it lists no
    scripts and the inline step is a no-op."""
    _write_tools_context(context_dir, requirements)
    shutil.copy2(INLINE_ENV_SCRIPT, context_dir / INLINE_ENV_SCRIPT.name)
    (context_dir / INLINE_INDEX_NAME).write_bytes(index if index is not None else EMPTY_INLINE_INDEX)


def build_argv(
    *,
    context_dir: Path,
    image_ref: str,
    build_args: Dict[str, str],
    dockerfile: Path = BUNDLE_DOCKERFILE,
    target: Optional[str] = BUNDLE_TARGET,
    platform: str = "",
) -> List[str]:
    """The ``docker build`` command line for a bundle image.

    ``--provenance=false``: a provenance attestation records build-time
    detail, so it would give two builds of the same content two digests.
    """
    argv = ["docker", "build", "--provenance=false", "-f", str(dockerfile), "-t", image_ref]
    if platform:
        argv += ["--platform", platform]
    if target:
        argv += ["--target", target]
    for key, value in build_args.items():
        argv += ["--build-arg", f"{key}={value}"]
    argv.append(str(context_dir))
    return argv


def build_failure_reason(output: str) -> Optional[str]:
    """The reason ``build_bundle_env.py`` gave (``BUNDLE_BUILD_FAILED ...``), from BuildKit output, or None."""
    lines = output.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(#\d+) [\d.]+ BUNDLE_BUILD_FAILED (.*)$", line) or re.match(r"^()BUNDLE_BUILD_FAILED (.*)$", line)
        if not m:
            continue
        step, reason = m.group(1), [m.group(2).strip()]
        if step:
            for more in lines[i + 1:]:
                cont = re.match(rf"^{re.escape(step)} [\d.]+ ?(.*)$", more)
                if not cont:
                    break
                if cont.group(1).strip():
                    reason.append(cont.group(1).rstrip())
        return "\n".join(reason)[:4000]
    return None


def tooling_sha256(files: Tuple[Path, ...] = TOOLING_FILES) -> str:
    """Hash of a build recipe: the Dockerfile, the build step and (Python) the locked tools."""
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def content_key(*, requirements: bytes, base_identity: str, tooling: Optional[str] = None, bundle_id: str = "",
                sdk_sha256: str = "") -> str:
    """The content key of a hosted bundle's image (64 hex characters).

    A Python runtime's names its SDK wheel (``sdk_sha256``) and no bundle:
    bundles with one requirement set share an image. A Node runtime's
    names the bundle (``bundle_id``); its SDK is part of its base's identity.
    """
    material = {
        "key_version": KEY_VERSION,
        "requirements_sha256": hashlib.sha256(requirements).hexdigest(),
        "base_identity": str(base_identity),
        "tooling_sha256": tooling or tooling_sha256(),
    }
    if bundle_id:
        material["bundle_id"] = str(bundle_id)
    if sdk_sha256:
        material["sdk_sha256"] = str(sdk_sha256)
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def _docker(args: List[str], *, timeout: float, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False, input=stdin)
    except subprocess.TimeoutExpired as exc:
        raise BuildError(f"{' '.join(args[:3])} timed out after {timeout:.0f}s") from exc
    except FileNotFoundError as exc:
        raise BuildError("the docker CLI is not on PATH") from exc


def last_json_line(text: str) -> str:
    """The last line of ``text`` that starts a JSON object (what our ``python -c`` / ``-m`` helpers print), or ``""``."""
    return next((line for line in reversed((text or "").splitlines()) if line.strip().startswith("{")), "")


def read_base_identity(base_image: str, *, timeout: float = 120) -> Dict[str, Any]:
    """The base's identity, computed inside it: ``identity.py``'s source run on the base's ``python3``, no network.

    The script is standard library only and is given on stdin, so a base
    that carries no SDK (a Python runtime's interpreter-only base) is read
    the same way as one that does.
    """
    ran = _docker(["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "python3", base_image, "-I", "-"],
                  timeout=timeout, stdin=IDENTITY_SCRIPT.read_text(encoding="utf-8"))
    if ran.returncode != 0:
        raise BuildError(f"could not read the identity of {base_image}",
                         details={"stderr_tail": (ran.stderr or "")[-2000:], "exit_code": ran.returncode})
    line = last_json_line(ran.stdout)
    if line:
        return json.loads(line)
    raise BuildError(f"{base_image} printed no identity", details={"stdout_tail": (ran.stdout or "")[-1000:]})


def read_image_file(image_ref: str, path: str, *, timeout: float = 60) -> bytes:
    """One file out of a local image (``docker create`` + ``docker cp``)."""
    import tempfile

    created = _docker(["docker", "create", image_ref], timeout=timeout)
    if created.returncode != 0:
        raise BuildError(f"docker create {image_ref!r} failed", details={"stderr_tail": (created.stderr or "")[-2000:]})
    container = (created.stdout or "").strip()
    try:
        with tempfile.TemporaryDirectory(prefix="motet-image-file-") as tmp:
            dest = Path(tmp) / "file"
            copied = _docker(["docker", "cp", f"{container}:{path}", str(dest)], timeout=timeout)
            if copied.returncode != 0 or not dest.is_file():
                raise BuildError(f"{path} not found in {image_ref}", details={"stderr_tail": (copied.stderr or "")[-2000:]})
            return dest.read_bytes()
    finally:
        _docker(["docker", "rm", "-f", container], timeout=timeout)


__all__ = [
    "BUILD_ENV_SCRIPT",
    "BYTECODE_SCRIPT",
    "CODE_SUFFIXES",
    "NODE_CONTEXT_FILES",
    "NODE_DOCKERFILE",
    "NODE_HOST_ENTRY",
    "NODE_SDK_PATH",
    "NODE_TOOLING_FILES",
    "RUNTIME_LABEL",
    "base_image_for",
    "code_files",
    "exec_config",
    "is_hosted",
    "is_node",
    "default_runtime_base_image",
    "runtime_base_env",
    "runtime_base_for",
    "node_dependencies_bytes",
    "node_dependencies_of",
    "runtime_of",
    "worker_lockfile_path",
    "write_node_context",
    "BUNDLE_DOCKERFILE",
    "BUNDLE_TARGET",
    "BuildError",
    "CONTEXT_FILES",
    "ENV_BASE_IMAGE",
    "KEY_VERSION",
    "SBOM_PATH",
    "SUMMARY_PATH",
    "TOOLS_LOCK",
    "build_argv",
    "build_failure_reason",
    "content_key",
    "default_base_image",
    "last_json_line",
    "PACKAGES_PATH",
    "SDK_CONTEXT_DIR",
    "read_base_identity",
    "read_image_file",
    "requirement_set",
    "sdk_wheel",
    "release_tag",
    "tooling_sha256",
    "write_context",
]
