"""
Motet SDK - Run one call of a bundle the way a Docker seat runs it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    What ``motet bundle run`` does by default: the bundle's image (for a
    hosted bundle, built exactly as publish builds it, cached; otherwise
    the image of a Python bundle with no requirements, which holds the SDK
    alone), and two containers sharing a volume, as a Docker bundle seat
    pairs its runtime and bundle containers:

    - the stand-in container runs ``motet_sdk.local_runtime serve``
      (``LocalRuntime`` with the ``attach`` launcher) from the SDK in the
      image: the session and egress sockets on the volume, the local
      fakes, the permission policy, message validation;
    - the bundle container runs the bundle process exactly as a seat's
      does: ``--network none`` (HTTP(S) only through the egress proxy),
      user ``nobody``, every capability dropped, ``no-new-privileges``,
      read-only root, tmpfs ``/tmp`` and ``/home``, the memory the
      platform's seat gives the process with no install setting (the
      type's default class raised to the bundle's minimum,
      ``seat_resources.default_size``) and the process limits, the bundle's files read-only at ``/bundle/<id>``, the
      SDK's init as PID 1. A Python bundle's process is the host of the
      SDK in its image's packages on the image's interpreter, isolated to
      those packages (``bundle_runtimes.python_argv``). A ``node26`` bundle's process is the TypeScript
      host of the SDK frozen into its image (``/opt/bundle``) on the
      image's Node, with ``NODE_USE_ENV_PROXY=1``; Node strips the
      bundle's ``.ts`` as it imports them.

    Both containers see the files publish would ship (``.motet/`` and caches
    left out). State comes from ``.motet/state.json`` (unless ``fresh``) and
    the new state is written back after the run (unless ``fresh``); the
    vault from ``.motet/vault.json``. Containers and the volume are removed
    afterwards.

Dependencies:
    - The Docker CLI
    - motet_sdk.bundle_build / check: the image build and the bundle's files
    - motet_sdk.local_runtime: the stand-in (in its container)
    - motet_sdk.seat_resources: the size class and the process memory a seat of it gives

Usage:
    from motet_sdk.bundle_build.run import run_in_containers
    report = run_in_containers(Path("my-bundle"), name="greet", data={"name": "Ada"})
    report["result"]["data"], report["refusals"], report["violations"]
    report["memory"]    # {"size_class", "limit_mib", "peak_mib", "oom_kills"}; report["warnings"] near or past it

Notes:
    - The stand-in, not the host, holds the session socket: on Docker
      Desktop a Unix socket on a host directory does not reach a container.
    - ``BUNDLE_MEMORY_MIB`` and ``BUNDLE_PIDS_MAX`` are a seat's defaults
      (``MOTET_BUNDLE_PROCESS_MEMORY_MIB`` / ``MOTET_BUNDLE_PROCESS_PIDS_MAX``).
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

from motet_sdk import bundle_build as sdk_build
from motet_sdk.bundle_build import check
from motet_sdk.bundle_runtimes import (
    DEFAULT_RUNTIME, LANGUAGE_NODE, NODE_BASE_PYTHON_PACKAGES, NODE_BASE_PYTHON_RUNTIME, PYTHON_HOST_MODULE,
    container_init_argv, node_binary_path, node_flags, python_argv, runtime_language,
)
from motet_sdk.bundle_types import declared_type
from motet_sdk.seat_resources import (
    CLASS_MEMORY_MIB, MIN_SIZE_KEY, bundle_process_memory_mib, declared_resources, default_size,
)

BUNDLE_SOCKET_DIR = "/run/motet/bundle"
BUNDLE_CODE_DIR = "/bundle"
BUNDLE_PROCESS_USER = "65534:65534"
BUNDLE_MEMORY_MIB = 512
BUNDLE_PIDS_MAX = 256
EGRESS_PORT = 18080
REPORT_PREFIX = "LOCAL_RUNTIME_REPORT "
LOCAL_DIR = ".motet"


def bundle_host_argv(runtime: str, *, bundle_id: str, memory_mib: int = BUNDLE_MEMORY_MIB) -> List[str]:
    """The bundle process's serve command inside its image: the Python host, or a Node runtime's own TypeScript host."""
    serve = ["serve", "--socket", f"{BUNDLE_SOCKET_DIR}/session.sock", "--bundle", f"{BUNDLE_CODE_DIR}/{bundle_id}",
             "--bundle-id", bundle_id, "--slots", "8"]
    if runtime_language(runtime) == LANGUAGE_NODE:
        return [node_binary_path(runtime), *node_flags(memory_mib), f"{sdk_build.PACKAGES_PATH}/{sdk_build.NODE_HOST_ENTRY}",
                *serve, "--packages", sdk_build.PACKAGES_PATH]
    return [*python_argv(runtime, PYTHON_HOST_MODULE), *serve]


def standin_argv(runtime: str) -> List[str]:
    """The stand-in's command inside the bundle's image: the SDK's ``local_runtime`` from the image's packages
    (a Node runtime's image has the base's Python SDK for it, at ``NODE_BASE_PYTHON_PACKAGES``)."""
    serve = ["serve", "--config", "/config/run.json"]
    if runtime_language(runtime) == LANGUAGE_NODE:
        return [*python_argv(NODE_BASE_PYTHON_RUNTIME, "motet_sdk.local_runtime", packages=NODE_BASE_PYTHON_PACKAGES),
                *serve]
    return [*python_argv(runtime, "motet_sdk.local_runtime"), *serve]


def bundle_container_args(name: str, *, volume: str, files_dir: str, bundle_id: str, image: str, run_label: str,
                          memory_mib: int = BUNDLE_MEMORY_MIB, pids_max: int = BUNDLE_PIDS_MAX,
                          runtime: str = DEFAULT_RUNTIME) -> List[str]:
    """``docker run`` for the bundle container: the flags a Docker seat's bundle container runs with."""
    proxy = f"http://127.0.0.1:{EGRESS_PORT}"
    egress = {
        "MOTET_BUNDLE_EGRESS_SOCKET": f"{BUNDLE_SOCKET_DIR}/egress.sock", "MOTET_BUNDLE_EGRESS_PORT": str(EGRESS_PORT),
        "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
        "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
    }
    args = [
        "docker", "run", "-d", "--name", name, "--label", f"dev.motet.run={run_label}",
        "--user", BUNDLE_PROCESS_USER, "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,size=256m", "--tmpfs", "/home:rw,nosuid,size=64m",
        "--memory", f"{memory_mib}m", "--memory-swap", f"{memory_mib}m", "--pids-limit", str(pids_max),
        "-v", f"{volume}:{BUNDLE_SOCKET_DIR}", "-v", f"{files_dir}:{BUNDLE_CODE_DIR}/{bundle_id}:ro",
        "-e", f"MOTET_WORKER_BUNDLE_ID={bundle_id}", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "PYTHONUNBUFFERED=1", "--network", "none",
    ]
    if runtime_language(runtime) == LANGUAGE_NODE:
        egress["NODE_USE_ENV_PROXY"] = "1"
    for key, value in egress.items():
        args += ["-e", f"{key}={value}"]
    args.append(image)
    args += container_init_argv(runtime, bundle_host_argv(runtime, bundle_id=bundle_id, memory_mib=memory_mib))
    return args


def _run_class(manifest: Any, files: Dict[str, Any]) -> str:
    """The class the platform runs the bundle in with no install setting: its type's default raised to its minimum
    (``resources.min_size``, else ``x-seat.size_class``); medium for a manifest that names no runtime type."""
    minimum = str(declared_resources(manifest, files).get(MIN_SIZE_KEY) or "")
    size = default_size(declared_type(manifest), minimum)
    return size if size in CLASS_MEMORY_MIB else "medium"


def _process_memory(container: str, size_class: str, limit_mib: int) -> Dict[str, Any]:
    """What the bundle container's process used: its cgroup's peak and out-of-memory kills (None when not readable)."""
    out: Dict[str, Any] = {"size_class": size_class, "limit_mib": limit_mib, "peak_mib": None, "oom_kills": 0}
    peak = sdk_build._docker(["docker", "exec", container, "cat", "/sys/fs/cgroup/memory.peak"], timeout=30)
    if peak.returncode == 0 and (peak.stdout or "").strip().isdigit():
        out["peak_mib"] = round(int(peak.stdout.strip()) / (1 << 20))
    events = sdk_build._docker(["docker", "exec", container, "cat", "/sys/fs/cgroup/memory.events"], timeout=30)
    for line in (events.stdout or "").splitlines() if events.returncode == 0 else []:
        key, _, value = line.partition(" ")
        if key == "oom_kill" and value.strip().isdigit():
            out["oom_kills"] = int(value.strip())
    if events.returncode != 0:
        # The container may have stopped (its process died): Docker says whether the kernel killed it for memory.
        inspected = sdk_build._docker(["docker", "inspect", "-f", "{{.State.OOMKilled}}", container], timeout=30)
        if (inspected.stdout or "").strip() == "true":
            out["oom_kills"] = max(out["oom_kills"], 1)
    return out


def memory_warnings(memory: Dict[str, Any]) -> List[str]:
    """What a run says of the process's memory: killed for it, or within 10% of its class's limit."""
    limit, peak, size = int(memory.get("limit_mib") or 0), memory.get("peak_mib"), memory.get("size_class") or "medium"
    if memory.get("oom_kills"):
        return [f"the bundle process ran out of its {limit} MiB (class {size}): declare a larger resources.min_size"]
    if peak is not None and limit and peak >= 0.9 * limit:
        return [f"the bundle process used {peak} of its {limit} MiB at peak (class {size}): "
                "consider a larger resources.min_size"]
    return []


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise sdk_build.BuildError(f"{path} is not JSON: {exc}") from exc
    return loaded if isinstance(loaded, dict) else {}


def resolve_image(root: Path, files: Dict[str, bytes], bundle_id: str, *, image: Optional[str], base_image: str,
                  platform: str, log: Callable[[str], None]) -> Dict[str, Any]:
    """The image to run: given, or the bundle's image built as publish builds it.

    ``base_image`` names the bundle-base ref; each runtime's base is found
    beside it. A bundle that is not hosted has no image of its own and runs
    on a Python bundle's with no requirements (the SDK alone).
    """
    if image:
        return {"image": image, "source": "given"}
    hosted = sdk_build.is_hosted(files)
    runtime = sdk_build.runtime_of(files) if hosted else DEFAULT_RUNTIME
    base = sdk_build.base_image_for(runtime, base_image)
    if hosted and sdk_build.is_node(files):
        built = check.build_node_image(bundle_id, files, base_image=base, runtime=runtime, platform=platform, log=log)
    else:
        requirements_path = check.hosted_requirements(files)
        if requirements_path is not None and requirements_path not in files:
            raise sdk_build.BuildError(f"worker_requirements_path {requirements_path!r} is not in the bundle")
        built = check.build_image(bundle_id, sdk_build.requirements_of(files), base_image=base, platform=platform,
                                  runtime=runtime, log=log)
    if not built.get("ok"):
        raise sdk_build.BuildError(str(built.get("error") or "the image did not build"), details=built)
    source = "built as publish builds it" if hosted else "the SDK alone (no commands or tools: nothing to host)"
    return {"image": built["image"], "source": source, "content_key": built["content_key"], "runtime": runtime}


def run_in_containers(
    root: Path,
    *,
    name: str,
    data: Optional[Dict[str, Any]] = None,
    kind: str = "",
    image: Optional[str] = None,
    base_image: Optional[str] = None,
    platform: str = "",
    fresh: bool = False,
    models: str = "stub",
    allow_ci_models: bool = False,
    stubs: Optional[Dict[str, Any]] = None,
    timeout: float = 120.0,
    log: Callable[[str], None] = lambda _m: None,
) -> Dict[str, Any]:
    """Run one call in the container pair; the stand-in's report, with the image and the bundle container's log."""
    root = root.resolve()
    files = check.bundle_files(root)
    manifest = yaml.safe_load(files.get("manifest.yaml", b"") or b"") or {}
    bundle_id = str(manifest.get("name") or root.name).strip().lower()
    chosen = resolve_image(root, files, bundle_id, image=image, base_image=base_image or sdk_build.default_base_image(),
                           platform=platform, log=log)
    runtime = sdk_build.runtime_of(files) if sdk_build.is_hosted(files) else DEFAULT_RUNTIME
    local = root / LOCAL_DIR
    run_id = uuid.uuid4().hex[:10]
    volume = f"motet-run-{run_id}"
    runtime_name, bundle_name = f"motet-run-{run_id}-runtime", f"motet-run-{run_id}-bundle"
    report: Dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="motet-run-") as tmp:
        files_dir = Path(tmp) / "bundle"
        for rel, content in files.items():
            dest = files_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        config_dir = Path(tmp) / "config"
        config_dir.mkdir()
        config = {
            "bundle_dir": f"{BUNDLE_CODE_DIR}/{bundle_id}", "bundle_id": bundle_id, "socket_dir": BUNDLE_SOCKET_DIR,
            "state": {} if fresh else _read_json(local / "state.json"), "fresh": fresh,
            "vault": _read_json(local / "vault.json"), "models": models, "allow_ci_models": allow_ci_models,
            "stubs": dict(stubs or {}), "name": name, "data": dict(data or {}), "kind": kind, "timeout": timeout,
        }
        (config_dir / "run.json").write_text(json.dumps(config))
        for path in (files_dir, config_dir):
            os.chmod(path, 0o755)
        passthrough: List[str] = []
        for key in (["ANTHROPIC_API_KEY", "OPENAI_API_KEY"] if models == "key" else []) + ["CI"]:
            if os.environ.get(key):
                passthrough += ["-e", key]
        try:
            created = sdk_build._docker(["docker", "volume", "create", "--label", f"dev.motet.run={run_id}", volume], timeout=60)
            if created.returncode != 0:
                raise sdk_build.BuildError(f"docker volume create failed: {created.stderr.strip()}")
            log(f"starting the stand-in and the bundle container on {chosen['image']}")
            standin = standin_argv(runtime)
            started = sdk_build._docker([
                "docker", "run", "-d", "--name", runtime_name, "--label", f"dev.motet.run={run_id}",
                "-v", f"{volume}:{BUNDLE_SOCKET_DIR}", "-v", f"{files_dir}:{BUNDLE_CODE_DIR}/{bundle_id}:ro",
                "-v", f"{config_dir}:/config:ro", *passthrough, "--entrypoint", standin[0], chosen["image"],
                *standin[1:],
            ], timeout=120)
            if started.returncode != 0:
                raise sdk_build.BuildError(f"the stand-in did not start: {started.stderr.strip()}")
            size_class = _run_class(manifest, files)
            limit_mib = bundle_process_memory_mib(size_class)
            started = sdk_build._docker(bundle_container_args(bundle_name, volume=volume, files_dir=str(files_dir),
                                                              bundle_id=bundle_id, image=chosen["image"], run_label=run_id,
                                                              runtime=runtime, memory_mib=limit_mib),
                                        timeout=120)
            if started.returncode != 0:
                raise sdk_build.BuildError(f"the bundle container did not start: {started.stderr.strip()}")
            waited = sdk_build._docker(["docker", "wait", runtime_name], timeout=timeout + 90)
            logs = sdk_build._docker(["docker", "logs", runtime_name], timeout=60)
            bundle_logs = sdk_build._docker(["docker", "logs", bundle_name], timeout=60)
            line = next((ln for ln in reversed((logs.stdout or "").splitlines()) if ln.startswith(REPORT_PREFIX)), "")
            report = json.loads(line[len(REPORT_PREFIX):]) if line else {
                "error": f"the stand-in exited ({(waited.stdout or '').strip()}) without a report",
                "standin_log": ((logs.stdout or "") + (logs.stderr or ""))[-4000:]}
            report["process_log"] = ((bundle_logs.stdout or "") + (bundle_logs.stderr or "")).splitlines()[-200:]
            report["memory"] = _process_memory(bundle_name, size_class, limit_mib)
            report.setdefault("warnings", []).extend(memory_warnings(report["memory"]))
        finally:
            sdk_build._docker(["docker", "rm", "-f", runtime_name, bundle_name], timeout=60)
            sdk_build._docker(["docker", "volume", "rm", "-f", volume], timeout=60)
    report["image"] = chosen
    report["launcher"] = "container pair"
    if not fresh and isinstance(report.get("state"), dict) and "error" not in report:
        local.mkdir(exist_ok=True)
        (local / "state.json").write_text(json.dumps(report["state"], indent=2, sort_keys=True))
    return report


__all__ = ["BUNDLE_MEMORY_MIB", "BUNDLE_PIDS_MAX", "bundle_container_args", "bundle_host_argv", "memory_warnings",
           "resolve_image",
           "run_in_containers"]
