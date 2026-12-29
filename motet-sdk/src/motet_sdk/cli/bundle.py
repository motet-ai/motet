"""
Motet - Bundle CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Developer experience for bundles: init (scaffolds a bundle of one type;
    for tools: manifest with permissions,
    config/exec.yaml, an example command and tool, tests; for skills with
    ``--from``, imports Agent Skills folders unchanged from a git
    repository, a zip archive or a local folder, ``motet_sdk.skills_import``), lint (the platform's linter, locally, plus the
    SDK's contract checks: manifest schema and name, names imported from
    motet_sdk, @motet.tool with a description), check (lint, permissions,
    and for a tools bundle the image built as publish builds it, describe
    inside it, the content key), run (one
    call in the bundle's image against a local runtime stand-in:
    ``--in-process`` runs it in this interpreter), test (the bundle's pytest
    inside its image), and hot deploy for local Docker iteration; secrets
    sets, lists and clears the values an admin sets on an installed bundle.
    lint, check, run, test and secrets take ``--json`` and exit non-zero on
    failure, for CI. Use motet deploy dir-deploy or deploy git-deploy for
    deployment. Respects optional ``.bundleignore`` (host-only paths such as
    product ``cli/`` / ``deploy/``).

Dependencies:
    - click: CLI framework
    - motet_sdk.bundle_build: lint, check, run and test
    - motet_sdk.cli._scaffold: the files init writes
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet bundle init [PATH] [--type tools|skills|app|mcp] [--namespace NS]
                                    # Scaffold a bundle of one type (tools: command, tool, tests)
    motet bundle init PATH --type skills --from GIT_URL[#PATH] [--ref REF] [--network none|open|hosts:a,b]
                                    # Import skill folders unchanged, pinned to the commit (or --from x.zip[#PATH] / a folder)
    motet bundle lint [PATH] [--json]
                                    # The platform's linter and the SDK's contract checks
    motet bundle check [PATH] [--json]
                                    # Everything publish would refuse, with Docker and no platform
    motet bundle run NAME [PATH] [--data JSON] [--fresh] [--in-process | --no-container]
                                    # One call in the bundle's image against a local runtime stand-in
    motet bundle test [PATH] [PYTEST ARGS...] [--json]
                                    # The bundle's own tests inside its image (nobody, read-only, no network)
    motet bundle secrets list BUNDLE [--tenant T] [--json]
    motet bundle secrets set BUNDLE NAME [VALUE | --from-file F] [--tenant T]
    motet bundle secrets clear BUNDLE NAME [--tenant T]
                                    # The values an admin sets on an installed bundle (its manifest's
                                    # secrets:), over /api/v1/bundles/{bundle}/secrets; never printed
    motet bundle hot-deploy [PATH] [--no-watch]
                                    # Dev-only hot deploy (local stack: copied into the mounted /tmp/imf_dev; else Mutagen sync)
                                    #   --containers: cached auto-discovery (or live discovery)
                                    #   --remote-path: /tmp/imf_dev/<user>/<bundle_name>
                                    #   --disable-discovered-container-caching to ignore cache
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
from typing import Callable, Dict, List, Optional, Tuple

import click

from ._api import api_url_option
from ._config import (
    get_cli_config,
    set_cli_config_value,
)
from ._output import CliError, emit_json, json_option
from .deploy import INSTALL_FOR_HELP, say_installed_for


@click.group("bundle")
def bundle_group() -> None:
    """Bundle developer experience: init, lint, check, run, test, secrets, hot-deploy."""
    pass


@bundle_group.command("init")
@click.argument(
    "path",
    type=click.Path(exists=False, file_okay=False, dir_okay=True),
    default=".",
)
@click.option("--name", "-n", help="Bundle name (lowercase letters, digits, hyphens; an mcp bundle's: letters, digits, "
              "underscores); default from directory name")
@click.option("--type", "kind", type=click.Choice(["tools", "skills", "app", "mcp"]), default="tools",
              show_default=True,
              help="tools: commands, tools and event handlers; skills: a set of skills; app: agents, workflows, "
                   "surfaces; mcp: one MCP server")
@click.option("--namespace", default=None,
              help="The namespace every name in the bundle is under (default: the bundle's name)")
@click.option("--description", "-d", default="My bundle", help="Short description")
@click.option("--from", "source", default=None,
              help="skills only: import Agent Skills folders unchanged from a git URL, a .zip archive or a local "
                   "folder, each with #PATH for a folder in it; a folder with a SKILL.md is one skill, else every "
                   "skill below it")
@click.option("--ref", default=None, help="With --from GIT_URL: the branch or tag to clone (default: the repository's default)")
@click.option("--version", "bundle_version", default="1.0.0", show_default=True,
              help="With --from: the bundle's version")
@click.option("--network", default="none", show_default=True,
              help="With --from: what the skills' scripts may reach: none, open, or hosts:a.example.com,b.example.com")
@json_option(help="With --from: print the import's preview as JSON")
def init_cmd(path: str, name: Optional[str], kind: str, namespace: Optional[str], description: str,
             source: Optional[str], ref: Optional[str], bundle_version: str, network: str, as_json: bool) -> None:
    """Scaffold a bundle of one type: tools (manifest.yaml with permissions, config/exec.yaml,
    worker/requirements.txt, an example command and tool, and tests/), skills (one skill folder), app (one
    agent) or mcp (server.yaml: one MCP server; only the platform publishes these). A skills bundle with --from
    imports existing Agent Skills folders instead, unchanged, with where they came from in config/source.yaml."""
    from motet_sdk.bundle_types import TYPE_MCP, mcp_server_id_problem, name_problem, namespace_problem
    from motet_sdk.skills_import import slug as _slug

    from ._scaffold import scaffold_files

    root = Path(path).resolve()
    if root.exists() and any(root.iterdir()):
        raise CliError(f"Directory is not empty: {root}", kind="input",
                       hint="Pass a new or empty directory, e.g. motet bundle init my-bundle")
    if source is not None:
        if kind != "skills":
            raise CliError("--from imports skills: pass --type skills", kind="input")
        _import_skills_into(root, source, ref=ref, name=name, namespace=namespace,
                            description=description if description != "My bundle" else "",
                            version=bundle_version, network=network, as_json=as_json)
        return
    slug = name or (_slug(root.name).replace("-", "_") if kind == TYPE_MCP else _slug(root.name))
    problem = name_problem({"name": slug, "type": kind})
    if problem:
        raise CliError(problem, kind="input", hint="Pass --name, e.g. --name my-bundle")
    space = (namespace or slug).strip().lower()
    problem = namespace_problem(space) or (mcp_server_id_problem(space, slug) if kind == TYPE_MCP else "")
    if problem:
        raise CliError(problem, kind="input", hint="Pass --namespace, e.g. --namespace sales")
    for rel, text in scaffold_files(slug, description, kind=kind, namespace=space).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    click.echo(f"✅ Bundle scaffolded at {root}")
    click.echo(f"   name: {slug}  type: {kind}  namespace: {space}")
    click.echo("   Next:")
    click.echo(f"     motet bundle lint {path}")
    if kind == "tools":
        click.echo(f"     motet bundle run hello {path} --in-process")
        click.echo(f"     motet bundle test {path}")
    click.echo(f"     motet bundle check {path}")


def _git(args: List[str], cwd: Path) -> str:
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=300,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except FileNotFoundError as exc:
        raise CliError("git is not installed", kind="input") from exc
    except subprocess.TimeoutExpired as exc:
        raise CliError("git timed out (300s)", kind="input") from exc
    if done.returncode != 0:
        raise CliError(f"git {args[0]} failed: {(done.stderr or done.stdout).strip()[-500:]}", kind="input")
    return done.stdout.strip()


def _import_skills_into(root: Path, source: str, *, ref: Optional[str], name: Optional[str],
                        namespace: Optional[str], description: str, version: str, network: str,
                        as_json: bool) -> None:
    """``bundle init --type skills --from``: fetch the source on this machine, import, write the bundle."""
    import tempfile

    from motet_sdk.skills_import import ImportRefused, import_skills, parse_network, slug, zip_source

    try:
        choice = parse_network(network)
    except ImportRefused as exc:
        raise CliError(f"--{exc}", kind="input") from exc
    # A local folder or archive may name a path in it after '#', as a git URL does.
    local, sub = Path(source).expanduser(), ""
    if not local.exists() and "#" in source:
        head, _, sub = source.partition("#")
        local = Path(head).expanduser()
    with tempfile.TemporaryDirectory(prefix="motet-skills-import-") as tmp:
        work = Path(tmp)
        path = sub
        if local.is_dir():
            tree, origin = local.resolve(), {"kind": "folder", "path": str(local.resolve())}
        elif local.is_file():
            if not local.name.lower().endswith(".zip"):
                raise CliError(f"--from {source}: a file must be a .zip archive", kind="input")
            try:
                tree, origin, _ = zip_source(local.read_bytes(), work, filename=local.name, path=sub)
            except ImportRefused as exc:
                raise CliError(f"--from {source}: {exc}", kind="input") from exc
            path = ""  # the archive's folder is already the path in it
        else:
            url, _, sub = source.partition("#")
            path = sub
            clone = work / "clone"
            _git(["clone", "--depth=1", *(["--branch", ref] if ref else []), "--", url, str(clone)], work)
            commit = _git(["rev-parse", "HEAD"], clone)
            tree = clone
            origin = {"kind": "git", "url": url, "ref": ref or "", "commit": commit, "path": sub}
        bundle_name = name or slug(Path(sub).name if sub else (local.stem if local.exists() else
                                                               Path(source.partition("#")[0].rstrip("/")).stem))
        try:
            result = import_skills(tree, path=path, name=bundle_name, namespace=(namespace or "").strip().lower(),
                                   version=version, description=description, network=choice, source=origin)
        except ImportRefused as exc:
            raise CliError(str(exc), kind="input", hint="Pass --name and --namespace, or another #PATH") from exc
    for rel, data in result.files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if as_json:
        emit_json({"path": str(root), **result.preview})
        return
    preview = result.preview
    click.echo(f"✅ Skills imported into {root}")
    click.echo(f"   name: {preview['bundle']['name']}  namespace: {preview['bundle']['namespace']}  "
               f"version: {preview['bundle']['version']}  network: {network}")
    for skill in preview["skills"]:
        notes = []
        if skill["license"]:
            notes.append(f"license: {skill['license'][:60]}")
        if skill["requires_bins"]:
            notes.append(f"needs {', '.join(skill['requires_bins'])}")
        if skill["scripts"]:
            notes.append(f"{len(skill['scripts'])} script(s) with packages")
        if skill["broken_links"]:
            notes.append(f"{len(skill['broken_links'])} broken link(s)")
        click.echo(f"   - {skill['name']}" + (f" ({'; '.join(notes)})" if notes else ""))
    for skipped in preview["skipped"]:
        click.echo(f"   skipped {skipped['folder']}: {skipped['reason']}")
    click.echo("   Next:")
    click.echo(f"     motet bundle check {root}")
    click.echo(f"     motet deploy dir-deploy {root}")


def _load_bundleignore_prefixes(root: Path) -> List[str]:
    """Path prefixes from ``.bundleignore`` (gitignore-like, prefix match); see ``motet_sdk.bundle_build.check``."""
    from motet_sdk.bundle_build.check import bundleignore_prefixes

    return bundleignore_prefixes(root)


def _is_bundleignored(rel: str, prefixes: List[str]) -> bool:
    """Whether ``rel`` stays out of the bundle: a ``.bundleignore`` prefix, or ``.git``, ``__pycache__``,
    ``.motet`` (local run state) and ``.pytest_cache`` anywhere in the path."""
    from motet_sdk.bundle_build.check import is_ignored

    return is_ignored(rel, prefixes)


def _read_bundle_files_local(root: Path) -> dict:
    """Read bundle files from a local directory into {rel_path: bytes}, as publish ships them."""
    from motet_sdk.bundle_build.check import bundle_files

    return bundle_files(root)


def _collect_bundle_file_state(root: Path) -> Dict[str, Tuple[float, int]]:
    """Collect a lightweight fingerprint of bundle files for watch mode."""
    prefixes = _load_bundleignore_prefixes(root)
    state: Dict[str, Tuple[float, int]] = {}
    for fp in root.rglob("*"):
        if not fp.is_file():
            continue
        try:
            rel = str(fp.relative_to(root))
            if _is_bundleignored(rel, prefixes):
                continue
            stat = fp.stat()
            state[rel] = (stat.st_mtime, stat.st_size)
        except OSError:
            # File may be deleted/updated between glob and stat in active edits.
            continue
    return state


def _submit_hot_deploy(api_url: str, bundle_path: str, lint: bool, tenant_ids: Tuple[str, ...] = ()) -> dict:
    """Submit hot deploy request and return parsed JSON payload."""
    from ._api import api_request
    from ._auth import get_api_headers

    base = api_url.rstrip("/")
    payload = {
        "bundle_path": bundle_path,
        "lint": lint,
        **({"targeting": {"tenant_ids": list(tenant_ids)}} if tenant_ids else {}),
    }
    r = api_request(
        "POST",
        f"{base}/api/v1/deploy/hot",
        headers=get_api_headers(),
        json=payload,
        timeout=120,
    )
    return r.json()


def _run_hot_deploy_loop(
    *,
    root: Path,
    worker_path: str,
    lint: bool,
    watch: bool,
    interval: float,
    api_url: str,
    before_each: Optional[Callable[[], None]] = None,
    tenant_ids: Tuple[str, ...] = (),
) -> None:
    """Run one-shot or watch-loop hot deploy flow (``before_each`` places the files first)."""

    def _run_once() -> None:
        if before_each is not None:
            before_each()
        data = _submit_hot_deploy(api_url, worker_path, lint, tenant_ids)
        click.echo("✅ Hot deploy job accepted (202)")
        click.echo(f"   deploy_job_id: {data.get('deploy_job_id')}")
        click.echo(f"   bundle_id: {data.get('bundle_id')}")
        click.echo(f"   bundle_version: {data.get('bundle_version')}")
        click.echo(f"   status: {data.get('status')}")
        say_installed_for(data)

    _run_once()
    if not watch:
        return

    click.echo(f"👀 Watching {root} for changes (interval={interval:.1f}s). Ctrl+C to stop.")
    previous_state = _collect_bundle_file_state(root)
    while True:
        time.sleep(max(interval, 0.1))
        current_state = _collect_bundle_file_state(root)
        if current_state != previous_state:
            click.echo("🔁 Change detected, hot deploying...")
            _run_once()
            previous_state = current_state


# Where the local stack mounts bundles under hot deploy: the platform and the
# worker seat template bind a host folder here, and every seat inherits it.
HOT_DEPLOY_CONTAINER_ROOT = "/tmp/imf_dev"
HOT_DEPLOY_HOST_ROOT_ENV = "MOTET_HOT_DEPLOY_HOST_ROOT"
_LOCAL_API_HOSTS = ("localhost", "127.0.0.1", "::1")
# The lines of a failed describe's output that ``bundle check`` prints under the failure.
_DESCRIBE_TAIL_LINES = 12


def _local_hot_deploy_host_root(api_url: str) -> Optional[Path]:
    """The host folder the local stack mounts at ``/tmp/imf_dev``, when ``api_url`` is that stack; else None."""
    from urllib.parse import urlsplit

    from .local import find_compose_file

    if (urlsplit(api_url).hostname or "") not in _LOCAL_API_HOSTS:
        return None
    compose = find_compose_file()
    if compose is None:  # not in a clone: the stack, if any, is not this folder's
        return None
    try:
        if HOT_DEPLOY_CONTAINER_ROOT not in compose.read_text(encoding="utf-8"):
            return None
    except OSError:
        return None
    configured = (os.getenv(HOT_DEPLOY_HOST_ROOT_ENV) or "").strip()
    root = Path(configured).expanduser() if configured else Path(".motet") / "hot_deploy"
    return (root if root.is_absolute() else compose.parent / root).resolve()


def _mirror_bundle_tree(source: Path, dest: Path) -> int:
    """Make ``dest`` hold exactly ``source``'s bundle files (``.bundleignore`` honoured); the files written."""
    prefixes = _load_bundleignore_prefixes(source)
    wanted: Dict[str, Path] = {}
    for fp in source.rglob("*"):
        if fp.is_file():
            rel = fp.relative_to(source).as_posix()
            if not _is_bundleignored(rel, prefixes):
                wanted[rel] = fp
    dest.mkdir(parents=True, exist_ok=True)
    for fp in sorted(dest.rglob("*"), reverse=True):
        rel = fp.relative_to(dest).as_posix()
        if fp.is_file() and rel not in wanted:
            fp.unlink()
        elif fp.is_dir() and not any(fp.iterdir()):
            fp.rmdir()
    written = 0
    for rel, src in wanted.items():
        target = dest / rel
        try:
            same = target.is_file() and target.stat().st_size == src.stat().st_size and target.read_bytes() == src.read_bytes()
        except OSError:
            same = False
        if same:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        written += 1
    return written


def _mutagen_run(args: List[str]) -> subprocess.CompletedProcess[str]:
    """Run one mutagen command and capture output."""
    return subprocess.run(
        ["mutagen", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _mutagen_session_name(prefix: str, container: str, remote_path: str) -> str:
    """Build a stable, mutagen-safe session name."""
    # Mutagen session names reject underscores; keep only alnum and hyphen.
    safe_container = re.sub(r"[^a-zA-Z0-9-]+", "-", container).strip("-") or "container"
    suffix = hashlib.sha1(remote_path.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{safe_container}-{suffix}"


def _ensure_mutagen_available() -> None:
    """Ensure mutagen CLI is available."""
    try:
        probe = _mutagen_run(["version"])
    except FileNotFoundError as e:
        raise click.ClickException(
            "Mutagen CLI not found. Install Mutagen to use hot-deploy:\n\n"
            "  macOS / Linux (Homebrew):\n"
            "    brew install mutagen-io/mutagen/mutagen\n\n"
            "  Or download from: https://github.com/mutagen-io/mutagen/releases\n\n"
            "Then run: motet bundle hot-deploy ."
        ) from e
    if probe.returncode != 0:
        details = (probe.stderr or probe.stdout or "unknown error").strip()
        raise click.ClickException(f"Mutagen CLI is unavailable: {details}")


def _ensure_mutagen_sessions(
    *,
    local_path: Path,
    remote_path: str,
    containers: List[str],
    session_prefix: str,
) -> None:
    """Create or reuse mutagen sync sessions for all target containers."""
    for container in containers:
        session_name = _mutagen_session_name(session_prefix, container, remote_path)
        target = f"docker://{container}{remote_path}"
        create = _mutagen_run(["sync", "create", "--name", session_name, str(local_path), target])
        if create.returncode == 0:
            click.echo(f"🔄 Mutagen session created: {session_name} -> {target}")
            continue
        combined = f"{create.stdout}\n{create.stderr}".lower()
        if "already exists" in combined:
            click.echo(f"ℹ️ Reusing existing Mutagen session: {session_name}")
            continue
        details = (create.stderr or create.stdout or "unknown error").strip()
        raise click.ClickException(
            f"Failed to create Mutagen session '{session_name}' for container '{container}': {details}"
        )


def _ensure_remote_paths_exist(containers: List[str], remote_path: str) -> None:
    """Ensure remote sync path exists inside each target container."""
    for container in containers:
        cmd = [
            "docker",
            "exec",
            container,
            "sh",
            "-lc",
            f"mkdir -p {shlex.quote(remote_path)}",
        ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            details = (result.stderr or result.stdout or "unknown error").strip()
            raise click.ClickException(
                f"Failed to create remote path '{remote_path}' in container '{container}': {details}"
            )


def _derive_bundle_name(root: Path) -> str:
    """Best-effort bundle name from manifest.yaml, falling back to folder name."""
    manifest = root / "manifest.yaml"
    try:
        raw = manifest.read_text(encoding="utf-8")
    except Exception:
        return root.name

    match = re.search(r'^\s*name:\s*["\']?([A-Za-z0-9._-]+)["\']?\s*$', raw, flags=re.MULTILINE)
    if match:
        return match.group(1).strip()
    return root.name


def _default_remote_path(root: Path) -> str:
    """Construct a sensible default remote sync path."""
    username = (os.getenv("USER") or os.getenv("USERNAME") or "dev").strip() or "dev"
    bundle_name = _derive_bundle_name(root).strip() or root.name
    return f"/tmp/imf_dev/{username}/{bundle_name}"


def _discover_default_containers(api_url: str) -> List[str]:
    """Discover default target containers from worker health API."""
    from ._api import api_request, normalize_base_url
    from ._auth import get_api_headers

    base = normalize_base_url(api_url)
    response = api_request(
        "GET",
        f"{base}/api/v1/workers/health",
        headers=get_api_headers(),
        timeout=30,
    )
    payload = response.json()
    worker_health = payload.get("worker_health", {}) if isinstance(payload, dict) else {}
    if not isinstance(worker_health, dict) or not worker_health:
        raise click.ClickException(
            "Could not discover worker containers from /api/v1/workers/health. "
            "Provide --containers explicitly."
        )

    healthy = [wid for wid, meta in worker_health.items() if isinstance(meta, dict) and meta.get("healthy") is True]
    candidates = healthy or list(worker_health.keys())
    containers = [str(w).strip() for w in candidates if str(w).strip()]
    if not containers:
        raise click.ClickException("No worker containers discovered. Provide --containers explicitly.")
    return containers


def _get_cached_discovered_containers() -> List[str]:
    """Load cached discovered containers from CLI config."""
    cfg = get_cli_config()
    raw = cfg.get("hot_deploy_discovered_containers")
    if not isinstance(raw, list):
        return []
    return [str(c).strip() for c in raw if str(c).strip()]


def _cache_discovered_containers(containers: List[str]) -> None:
    """Persist discovered containers in CLI config."""
    set_cli_config_value("hot_deploy_discovered_containers", containers)


def _extract_imf_worker_id_from_env(env_items: List[str]) -> Optional[str]:
    """Extract MOTET_WORKER_ID from docker inspect env list."""
    for item in env_items:
        if item.startswith("MOTET_WORKER_ID="):
            value = item.split("=", 1)[1].strip()
            return value or None
    return None


def _list_running_docker_container_names() -> List[str]:
    """Return currently running Docker container names."""
    try:
        ps = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return []
    except Exception:
        return []

    if ps.returncode != 0:
        return []
    return [line.strip() for line in ps.stdout.splitlines() if line.strip()]


def _has_unresolved_container_names(original: List[str], resolved: List[str]) -> bool:
    """Return true when names that looked like containers were not found in Docker."""
    running = set(_list_running_docker_container_names())
    if not running:
        return False
    for original_name, resolved_name in zip(original, resolved):
        if original_name != resolved_name:
            continue
        if original_name in running:
            continue
        if original_name.startswith(("core_", "worker", "platform_", "lifecycle_management")):
            continue
        return True
    return False


def _resolve_worker_ids_to_container_names(worker_ids_or_containers: List[str]) -> List[str]:
    """
    Resolve worker IDs (e.g. core_worker1) to Docker container names.

    Uses `docker ps` + `docker inspect` to map MOTET_WORKER_ID values to the
    corresponding running container name. Any unresolved entries are returned
    unchanged so explicit container names continue to work.
    """
    container_names = _list_running_docker_container_names()
    if not container_names:
        return worker_ids_or_containers

    worker_to_containers: Dict[str, List[str]] = {}
    for container in container_names:
        inspect = subprocess.run(
            ["docker", "inspect", container, "--format", "{{json .Config.Env}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if inspect.returncode != 0 or not inspect.stdout.strip():
            continue
        try:
            env_items = json.loads(inspect.stdout.strip())
        except Exception:
            continue
        if not isinstance(env_items, list):
            continue
        imf_worker_id = _extract_imf_worker_id_from_env([str(x) for x in env_items])
        if not imf_worker_id:
            continue
        # get_worker_id() prefixes MOTET_WORKER_ID with core_
        worker_to_containers.setdefault(f"core_{imf_worker_id}", []).append(container)
        worker_to_containers.setdefault(imf_worker_id, []).append(container)

    def _pick_best_container(candidates: List[str]) -> str:
        """
        Pick the best container when multiple map to the same worker ID.

        Prefer the local dev compose stack over test stacks when both are running.
        """
        if not candidates:
            return ""
        preferred_prefixes = ("motet_dev-", "imf_dev-", "imf-", "imf-test-")

        def _score(name: str) -> tuple[int, str]:
            prefix_rank = next((idx for idx, p in enumerate(preferred_prefixes) if name.startswith(p)), len(preferred_prefixes))
            return (prefix_rank, name)

        return sorted(candidates, key=_score)[0]

    resolved: List[str] = []
    for item in worker_ids_or_containers:
        if item in container_names:
            resolved.append(item)
        else:
            candidates = worker_to_containers.get(item, [])
            resolved.append(_pick_best_container(candidates) if candidates else item)
    return resolved


def _echo_lint(step: dict) -> None:
    for e in step.get("errors") or []:
        prefix = "❌" if e.get("severity") == "error" else "⚠️"
        click.echo(f"  {prefix} {e.get('file')}:{e.get('line')} — {e.get('message')}")


@bundle_group.command("lint")
@click.argument(
    "path",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    default=".",
)
@click.option("--image", "lint_image", default=None,
              help="Run the linter in this image (default: in-process when the Motet runtime is installed, "
                   "else the release's worker-base image)")
@json_option(help="Print the findings as JSON")
def lint_cmd(path: str, lint_image: Optional[str], as_json: bool) -> None:
    """Run the platform's bundle linter locally (the checks deploy validate makes) and the SDK's contract
    checks: the manifest schema and name, names imported from motet_sdk, @motet.tool with a description."""
    from motet_sdk.bundle_build.check import lint

    root = Path(path).resolve()
    if not (root / "manifest.yaml").exists():
        raise CliError(f"No manifest.yaml in {root}", kind="input",
                       hint="Run it on a bundle directory; motet bundle init scaffolds one.")
    step = lint(_read_bundle_files_local(root), image=lint_image)
    if as_json:
        emit_json(step)
        raise SystemExit(0 if step["ok"] else 1)
    _echo_lint(step)
    if not step["ok"]:
        raise SystemExit(1)
    click.echo(f"✅ Lint passed ({step['where']})")


def _schema_fields(schema: dict) -> str:
    """``name: type`` for a schema's own fields (the ones every command input inherits are left out)."""
    from motet_sdk.models import BaseCommandData

    inherited = set(BaseCommandData.model_fields)
    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    parts = [f"{name}{'' if name in required else '?'}: {(spec or {}).get('type', 'any')}"
             for name, spec in props.items() if name not in inherited]
    return ", ".join(parts) or "no input"


def _echo_check(report: dict) -> None:
    bundle = report["bundle"]
    click.echo(f"bundle {bundle['id']} {bundle['version']} (SDK {report['sdk']})")
    for step in report["steps"]:
        mark = "✅" if step.get("ok") else "❌"
        name = step["name"]
        if name == "lint":
            click.echo(f"{mark} lint ({step.get('where')} + SDK contract)")
            _echo_lint(step)
        elif name == "permissions":
            declared = {k: v for k, v in (step.get("declared") or {}).items() if v not in ([], "none")}
            what = ", ".join(f"{k}: {v}" for k, v in declared.items()) or "nothing beyond its own parts"
            click.echo(f"{mark} permissions: {what}" + (f"; depends_on: {step['depends_on']}" if step.get("depends_on") else ""))
            if not step.get("block_present"):
                click.echo("   ⚠️ no permissions block: the bundle's code reaches only its own parts")
            for problem in step.get("problems") or []:
                click.echo(f"   ❌ {problem}")
        elif name == "handlers":
            click.echo(f"{mark} handlers: {', '.join(step.get('handlers') or []) or 'none'}")
            for problem in step.get("problems") or []:
                click.echo(f"   ❌ {problem}")
        elif name == "build":
            if step.get("ok"):
                node = str(step.get("runtime") or "").startswith("node")
                audited = "npm audit at publish" if node else f"{len(step.get('findings') or [])} audit findings"
                click.echo(f"{mark} build {step['image']} on {step['base_image']} ({step['seconds']} s, "
                           f"{len(step.get('packages') or [])} packages, {audited})")
                for finding in step.get("findings") or []:
                    click.echo(f"   ⚠️ {finding}")
            else:
                click.echo(f"{mark} build: {step.get('error')}")
        elif name == "describe":
            where = f" in {step['where']}" if step.get("where") else ""
            if step.get("ok"):
                proto = step.get("protocol") or {}
                click.echo(f"{mark} describe{where}: {len(step['commands'])} commands, {len(step['tools'])} tools "
                           f"({proto.get('name')}, interface {proto.get('interface')})")
                for warning in step.get("warnings") or []:
                    click.echo(f"   ⚠️ {warning['message']}")
            else:
                click.echo(f"{mark} describe{where}: {step.get('error')}")
                # What the bundle's process wrote before it stopped: the traceback names the file and line.
                tail = str((step.get("details") or {}).get("stderr_tail") or "").splitlines()
                for line in [text for text in tail if text.strip()][-_DESCRIBE_TAIL_LINES:]:
                    click.echo(f"   {line}")
        elif name == "typecheck":
            if step.get("ok"):
                click.echo(f"{mark} typecheck: tsc --noEmit ({step.get('seconds')} s)")
            else:
                click.echo(f"{mark} typecheck: {step.get('error')}")
                for line in step.get("findings") or []:
                    click.echo(f"   {line}")
        elif name == "strip":
            if step.get("ok"):
                click.echo(f"{mark} strip: {len(step.get('stripped') or [])} TypeScript file(s) to JavaScript")
            else:
                click.echo(f"{mark} strip: {step.get('error')}")
        elif name == "hosted":
            click.echo(f"{mark} hosted: {step.get('error')}")
            click.echo(f"   fix: {step.get('fix')}")
        else:
            click.echo(f"{mark} {name}: {step.get('error', '')}")
    for item in report.get("commands") or []:
        click.echo(f"   command {item.get('name')}({_schema_fields(item.get('schema') or {})})")
    for item in report.get("tools") or []:
        click.echo(f"   tool    {item.get('name')}({_schema_fields(item.get('schema') or {})})")
    if report.get("content_key"):
        click.echo(f"content key {report['content_key']}")
    for item in report.get("not_checked") or []:
        click.echo(f"not checked: {item}")
    click.echo("✅ check passed" if report["ok"] else "❌ check failed")


@bundle_group.command("check")
@click.argument(
    "path",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    default=".",
)
@click.option("--base", "base_image", default=None,
              help="The bundle-base ref the runtime's base image is found beside (default: MOTET_BUNDLE_BASE_IMAGE, "
                   "else the release's)")
@click.option("--lint-image", default=None, help="Run the linter in this image (see `bundle lint --image`)")
@click.option("--platform", default="", help="Build for this platform, e.g. linux/amd64 (the platform's hosts)")
@click.option("--no-build", is_flag=True, help="Lint and permissions only")
@json_option(help="Print the report as JSON")
def check_cmd(path: str, base_image: Optional[str], lint_image: Optional[str], platform: str, no_build: bool,
              as_json: bool) -> None:
    """Check a bundle the way publish will: lint and the SDK contract, permissions, and for a tools bundle
    the image built as publish builds it, describe inside it, and the content key. Needs Docker; no platform.
    """
    from motet_sdk.bundle_build.check import run_check

    root = Path(path).resolve()
    log = (lambda _m: None) if as_json else (lambda m: click.echo(f"… {m}", err=True))
    report = run_check(root, _read_bundle_files_local(root), base_image=base_image, lint_image=lint_image,
                       platform=platform, build=not no_build, log=log)
    if as_json:
        emit_json(report)
    else:
        _echo_check(report)
    if not report["ok"]:
        raise SystemExit(1)


def _parse_stubs(stubs: Tuple[str, ...]) -> dict:
    """``NAME=FILE.json`` (or ``NAME=<inline JSON>``) pairs as ``{name: answer}``."""
    answers: dict = {}
    for item in stubs:
        name, sep, value = item.partition("=")
        if not sep or not name.strip():
            raise click.BadParameter(f"--stub takes NAME=FILE.json, not {item!r}")
        candidate = Path(value)
        text = candidate.read_text(encoding="utf-8") if candidate.is_file() else value
        try:
            answers[name.strip()] = json.loads(text)
        except json.JSONDecodeError as e:
            raise click.BadParameter(f"--stub {name}: not JSON ({e})")
    return answers


def _echo_run(report: dict) -> None:
    if report.get("error"):
        click.echo(f"❌ {report['error']}", err=True)
        if report.get("hint"):
            click.echo(f"   {report['hint']}", err=True)
        for line in (report.get("standin_log") or "").splitlines()[-20:]:
            click.echo(f"   {line}", err=True)
        return
    result = report.get("result") or {}
    image = report.get("image") or {}
    click.echo(f"bundle {report.get('bundle_id')} · {report.get('launcher')}"
               + (f" · {image.get('image')} ({image.get('source')})" if image else "") + f" · models: {report.get('models')}")
    if result.get("ok"):
        click.echo(f"✅ {result.get('kind')} {result.get('name')} ({result.get('seconds')} s)")
        emit_json(result.get("data"))
    else:
        error = result.get("error") or {}
        click.echo(f"❌ {result.get('kind')} {result.get('name')}: {error.get('name')}: {error.get('message')}")
        # A ToolInputError names the fields that failed; its traceback adds nothing.
        if error.get("traceback") and (error.get("details") or {}).get("exception") != "ToolInputError":
            click.echo(error["traceback"].rstrip())
    counts: dict = {}
    for upcall in report.get("upcalls") or []:
        key = (upcall["method"], upcall["outcome"])
        counts[key] = counts.get(key, 0) + 1
    if counts:
        click.echo("upcalls: " + ", ".join(f"{m} ×{n}" + ("" if o == "ok" else f" ({o})") for (m, o), n in sorted(counts.items())))
    memory = report.get("memory") or {}
    if memory:
        peak = memory.get("peak_mib")
        click.echo(f"memory: {'—' if peak is None else f'{peak} MiB'} at peak of {memory.get('limit_mib')} MiB "
                   f"(class {memory.get('size_class')})")
    for warning in report.get("warnings") or []:
        click.echo(f"⚠️  {warning}")
    for refusal in report.get("refusals") or []:
        click.echo(f"🚫 {refusal['method']}: {refusal['detail']}")
    for upcall in report.get("upcalls") or []:
        if upcall["outcome"] == "failed":
            click.echo(f"⚠️ {upcall['method']}: {upcall['detail']}")
    for warning in report.get("warnings") or []:
        click.echo(f"⚠️ {warning}")
    for entry in report.get("logs") or []:
        if entry.get("source") == "egress" and entry.get("event") != "bundle_egress":
            click.echo(f"🌐 {entry.get('event')} {entry.get('host')}:{entry.get('port')} {entry.get('reason', entry.get('error', ''))}")
    if report.get("tokens"):
        click.echo(f"streamed: {report['tokens'][:400]}")
    for piece in report.get("tool_output") or []:
        click.echo("tool output: (truncated)" if piece.get("truncated")
                   else f"tool output [{piece.get('stream')}]: {str(piece.get('text') or '').rstrip()[:400]}")
    for problem in report.get("violations") or []:
        click.echo(f"❌ interface: {problem}")
    for note in report.get("notes") or []:
        click.echo(f"note: {note}")


@bundle_group.command("run")
@click.argument("name")
@click.argument(
    "path",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    default=".",
)
@click.option("--data", "data_json", default=None, help="The call's input as JSON")
@click.option("--data-file", type=click.Path(exists=True, dir_okay=False), default=None, help="The call's input from a JSON file")
@click.option("--tool", "as_tool", is_flag=True, help="NAME is a tool (default: a command, else a tool)")
@click.option("--fresh", is_flag=True, help="Start with empty state and leave .motet/state.json as it was")
@click.option("--models", type=click.Choice(["stub", "key"]), default="stub", show_default=True,
              help="stub: a deterministic answer; key: your provider key from ANTHROPIC_API_KEY / OPENAI_API_KEY")
@click.option("--allow-ci-models", is_flag=True, help="Allow --models=key when CI is set")
@click.option("--stub", "stubs", multiple=True, metavar="NAME=FILE.json",
              help="Answer another command, tool, agent or workflow with this JSON (repeatable)")
@click.option("--in-process", "in_process", is_flag=True, help="Run in this interpreter: fast, no image, no sandbox")
@click.option("--no-container", is_flag=True, help="Run the bundle process on this interpreter, no image or sandbox")
@click.option("--image", default=None, help="Run this image instead of building the bundle's")
@click.option("--base", "base_image", default=None, help="The bundle-base ref the runtime's base image is found beside")
@click.option("--platform", default="", help="Build for this platform, e.g. linux/amd64")
@click.option("--timeout", type=float, default=120.0, show_default=True, help="Seconds the call may run")
@json_option(help="Print the report as JSON")
def run_cmd(name: str, path: str, data_json: Optional[str], data_file: Optional[str], as_tool: bool, fresh: bool,
            models: str, allow_ci_models: bool, stubs: Tuple[str, ...], in_process: bool, no_container: bool,
            image: Optional[str], base_image: Optional[str], platform: str, timeout: float, as_json: bool) -> None:
    """Run one command or tool of the bundle at PATH against a local runtime stand-in.

    By default the bundle process runs in its image the way a Docker seat
    runs it (no network but the egress proxy, nobody, read-only, limits),
    beside a stand-in that answers every upcall from local fakes and
    applies the manifest's permissions. State persists in .motet/state.json.
    """
    root = Path(path).resolve()
    try:
        data = json.loads(Path(data_file).read_text()) if data_file else (json.loads(data_json) if data_json else {})
    except json.JSONDecodeError as exc:
        raise CliError(f"invalid JSON for {'--data-file' if data_file else '--data'}: {exc}", kind="input",
                       hint="Pass a JSON object, e.g. --data '{\"name\": \"Ada\"}'.") from exc
    answers = _parse_stubs(stubs)
    kind = "tool" if as_tool else ""
    log = (lambda _m: None) if as_json else (lambda m: click.echo(f"… {m}", err=True))
    if in_process or no_container:
        from motet_sdk.local_runtime import LocalRuntime, LocalRuntimeError

        try:
            with LocalRuntime(root, launcher="in-process" if in_process else "plain", fresh=fresh,
                              state_path=None if fresh else root / ".motet" / "state.json", models=models,
                              allow_ci_models=allow_ci_models, stubs=answers,
                              log=(lambda _m: None) if as_json else (lambda m: click.echo(m, err=True))) as rt:
                run = rt.call(name, data, kind=kind, timeout=timeout)
                report = rt.report()
        except LocalRuntimeError as e:
            report = {"error": str(e)}
        except Exception as e:  # the bundle's modules did not import (a call's own failure is in its result)
            report = {"error": f"the bundle did not load: {type(e).__name__}: {e}",
                      "hint": f"motet bundle lint {path} names what the SDK and the platform refuse"}
        else:
            report["result"] = {"name": run.name, "kind": run.kind, "ok": run.ok, "data": run.data, "error": run.error,
                                "seconds": run.seconds}
    else:
        from motet_sdk.bundle_build import BuildError
        from motet_sdk.bundle_build.run import run_in_containers

        try:
            report = run_in_containers(root, name=name, data=data, kind=kind, image=image, base_image=base_image,
                                       platform=platform, fresh=fresh, models=models, allow_ci_models=allow_ci_models,
                                       stubs=answers, timeout=timeout, log=log)
        except BuildError as e:
            report = {"error": str(e), "details": getattr(e, "details", {})}
    if as_json:
        emit_json(report)
    else:
        _echo_run(report)
    ok = not report.get("error") and (report.get("result") or {}).get("ok") and not report.get("violations")
    if not ok:
        raise SystemExit(1)


@bundle_group.command("test", context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
@click.argument(
    "path",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    default=".",
)
@click.argument("pytest_args", nargs=-1, type=click.UNPROCESSED)
@click.option("--image", default=None, help="Test in this image instead of building the bundle's")
@click.option("--base", "base_image", default=None, help="The bundle-base ref the runtime's base image is found beside")
@click.option("--platform", default="", help="Build for this platform, e.g. linux/amd64")
@click.option("--network", is_flag=True, help="Give the tests a network (default: none, as a seat's bundle process)")
@json_option(help="Print a summary as JSON instead of pytest's output")
def test_cmd(path: str, pytest_args: Tuple[str, ...], image: Optional[str], base_image: Optional[str], platform: str,
             network: bool, as_json: bool) -> None:
    """Run the bundle's own tests (pytest) inside its image, as nobody, read-only, with no network.

    Arguments after PATH go to pytest, e.g. `motet bundle test . -k probe -x`.
    The tests import exactly what a seat gives the bundle, plus the SDK's
    test doubles (MockMotetContext, LocalRuntime).
    """
    from motet_sdk.bundle_build import BuildError
    from motet_sdk.bundle_build.testrun import run_tests

    log = (lambda _m: None) if as_json else (lambda m: click.echo(f"… {m}", err=True))
    try:
        report = run_tests(Path(path), pytest_args=list(pytest_args), image=image, base_image=base_image,
                           platform=platform, network=network, log=log)
    except BuildError as e:
        report = {"ok": False, "exit_code": 2, "error": str(e), "details": getattr(e, "details", {})}
    if as_json:
        emit_json({k: v for k, v in report.items() if k != "output"})
    else:
        if report.get("error"):
            click.echo(f"❌ {report['error']}", err=True)
            tail = str((report.get("details") or {}).get("output_tail") or "")
            if tail:
                click.echo(tail, err=True)
        else:
            click.echo(report.get("output") or "")
    raise SystemExit(int(report.get("exit_code") or 0))


@bundle_group.command("hot-deploy")
@click.argument(
    "path",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    default=".",
)
@click.option(
    "--sync",
    "sync_mode",
    type=click.Choice(["auto", "bind", "mutagen"]),
    default="auto",
    show_default=True,
    help="bind: copy into the folder the local stack mounts at /tmp/imf_dev (every seat sees it); "
         "mutagen: sync into each discovered container. auto: bind on the local stack, else mutagen.",
)
@click.option(
    "--containers",
    default=None,
    help="Comma-separated target container names for Mutagen sync (default: cached discovery, then auto-discover).",
)
@click.option(
    "--remote-path",
    default=None,
    help="Container path where the bundle is synced (default: /tmp/imf_dev/<user>/<bundle_name>).",
)
@click.option(
    "--session-prefix",
    default="imf-sync",
    show_default=True,
    help="Prefix used for generated Mutagen session names.",
)
@click.option(
    "--disable-discovered-container-caching",
    is_flag=True,
    default=False,
    help="Disable reading/writing cached auto-discovered containers; always discover when --containers is omitted.",
)
@click.option(
    "--lint/--no-lint",
    default=False,
    help="Run lint before hot reload (default: --no-lint for speed).",
)
@click.option(
    "--watch/--no-watch",
    default=True,
    help="Watch local files and hot deploy on change (default: --watch).",
)
@click.option(
    "--interval",
    default=1.0,
    type=float,
    show_default=True,
    help="Watch polling interval in seconds.",
)
@click.option("--tenant-id", "tenant_ids", multiple=True, help=INSTALL_FOR_HELP)
@api_url_option()
def hot_deploy_cmd(
    path: str,
    sync_mode: str,
    containers: Optional[str],
    remote_path: Optional[str],
    session_prefix: str,
    disable_discovered_container_caching: bool,
    lint: bool,
    watch: bool,
    interval: float,
    tenant_ids: Tuple[str, ...],
    api_url: str,
) -> None:
    """
    Dev-only hot deploy: place the bundle where the workers read it, then hot deploy it.

    On the local stack the bundle is copied into the host folder the platform
    and every seat mount at /tmp/imf_dev, before each deploy. Elsewhere one
    Mutagen sync session per target container keeps the worker path current.
    """
    root = Path(path).resolve()
    manifest = root / "manifest.yaml"
    if not manifest.exists():
        click.echo(f"❌ No manifest.yaml in {root}", err=True)
        raise SystemExit(1)

    host_root = None if sync_mode == "mutagen" or containers else _local_hot_deploy_host_root(api_url)
    if sync_mode == "bind" and host_root is None:
        raise click.UsageError(
            "--sync bind needs the local stack: an API on localhost and a docker-compose.distributed.yml "
            f"that mounts {HOT_DEPLOY_CONTAINER_ROOT}."
        )
    if host_root is not None:
        effective_remote_path = remote_path or _default_remote_path(root)
        if not effective_remote_path.startswith(HOT_DEPLOY_CONTAINER_ROOT + "/"):
            raise click.UsageError(f"--remote-path must be under {HOT_DEPLOY_CONTAINER_ROOT}/ on the local stack.")
        dest = host_root / effective_remote_path[len(HOT_DEPLOY_CONTAINER_ROOT) + 1:]

        def _place() -> None:
            written = _mirror_bundle_tree(root, dest)
            if written:
                click.echo(f"📁 Copied {written} file(s) to {dest}")

        click.echo(f"ℹ️ Local stack: the platform and every seat read {effective_remote_path} ({dest})")
        try:
            _run_hot_deploy_loop(root=root, worker_path=effective_remote_path, lint=lint, watch=watch,
                                 interval=interval, api_url=api_url, before_each=_place, tenant_ids=tenant_ids)
        except KeyboardInterrupt:
            click.echo("\nStopped watch mode.")
        return

    if containers:
        parsed_containers = [c.strip() for c in containers.split(",") if c.strip()]
    else:
        parsed_containers = []
        cached_containers_were_stale = False
        if not disable_discovered_container_caching:
            parsed_containers = _get_cached_discovered_containers()
            if parsed_containers:
                click.echo(f"ℹ️ Using cached discovered containers: {', '.join(parsed_containers)}")
                resolved_cached_containers = _resolve_worker_ids_to_container_names(parsed_containers)
                if _has_unresolved_container_names(parsed_containers, resolved_cached_containers):
                    cached_containers_were_stale = True
                    click.echo(
                        "ℹ️ Cached discovered containers are no longer running; refreshing discovery."
                    )
                    parsed_containers = []
                else:
                    parsed_containers = resolved_cached_containers
        if not parsed_containers:
            parsed_containers = _discover_default_containers(api_url)
            click.echo(f"ℹ️ Auto-discovered containers: {', '.join(parsed_containers)}")
            if not disable_discovered_container_caching:
                _cache_discovered_containers(parsed_containers)
                if cached_containers_were_stale:
                    click.echo("ℹ️ Refreshed cached discovered containers for future hot-deploy runs.")
                else:
                    click.echo("ℹ️ Cached discovered containers for future hot-deploy runs.")

    resolved_containers = _resolve_worker_ids_to_container_names(parsed_containers)
    if resolved_containers != parsed_containers:
        click.echo(f"ℹ️ Resolved Docker containers: {', '.join(resolved_containers)}")
    parsed_containers = resolved_containers

    if not parsed_containers:
        raise click.UsageError("--containers must include at least one container name.")

    effective_remote_path = remote_path or _default_remote_path(root)
    if remote_path is None:
        click.echo(f"ℹ️ Using default remote path: {effective_remote_path}")

    if not effective_remote_path.startswith("/"):
        raise click.UsageError("--remote-path must be an absolute container path starting with '/'.")

    try:
        _ensure_mutagen_available()
        _ensure_remote_paths_exist(parsed_containers, effective_remote_path)
        _ensure_mutagen_sessions(
            local_path=root,
            remote_path=effective_remote_path,
            containers=parsed_containers,
            session_prefix=session_prefix,
        )
        click.echo(f"ℹ️ Using synced worker path: {effective_remote_path}")
        _run_hot_deploy_loop(
            root=root,
            worker_path=effective_remote_path,
            lint=lint,
            watch=watch,
            interval=interval,
            api_url=api_url,
            tenant_ids=tenant_ids,
        )
    except KeyboardInterrupt:
        click.echo("\nStopped watch mode.")


# --- secrets: the values an admin sets on an installed bundle ---

_SECRETS_TIMEOUT = 30


def _secrets_url(api_url: str, bundle_id: str, name: str = "", tenant: Optional[str] = None) -> str:
    from urllib.parse import quote, urlencode

    from ._api import normalize_base_url

    url = f"{normalize_base_url(api_url)}/api/v1/bundles/{quote(bundle_id, safe='')}/secrets"
    if name:
        url += f"/{quote(name, safe='')}"
    return f"{url}?{urlencode({'tenant_id': tenant})}" if tenant else url


def _echo_secrets(status: dict, as_json: bool) -> None:
    if as_json:
        emit_json(status)
        return
    head = f"{status.get('bundle_id')} in {status.get('tenant_id')}"
    click.echo(f"{head}: needs setup (missing {', '.join(status.get('missing') or [])})"
               if status.get("needs_setup") else f"{head}: ready")
    for secret in status.get("secrets") or []:
        kind = "required" if secret.get("required") else "optional"
        if secret.get("set"):
            hint = f" …{secret['last_four']}" if secret.get("last_four") else ""
            state = f"set{hint} {secret.get('set_at') or ''} by {secret.get('set_by') or '?'}"
        else:
            state = "not set"
        description = f"  {secret['description']}" if secret.get("description") else ""
        click.echo(f"  {secret.get('name')}  [{kind}]  {state}{description}")
    if not status.get("secrets"):
        click.echo("  (the bundle declares no secrets)")


@bundle_group.group("secrets")
def secrets_group() -> None:
    """The values an admin sets on an installed bundle (its manifest's secrets:)."""


@secrets_group.command("list")
@click.argument("bundle_id")
@click.option("--tenant", "tenant", default=None, help="The tenant (a platform admin may name any; default: yours)")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def secrets_list_cmd(bundle_id: str, tenant: Optional[str], as_json: bool, api_url: str) -> None:
    """Each declared secret: required or not, set or not, when, by whom, its last four characters (never the value)."""
    from ._api import api_request
    from ._auth import get_api_headers

    r = api_request("GET", _secrets_url(api_url, bundle_id, tenant=tenant), headers=get_api_headers(),
                    timeout=_SECRETS_TIMEOUT)
    _echo_secrets(r.json(), as_json)


@secrets_group.command("set")
@click.argument("bundle_id")
@click.argument("name")
@click.argument("value", required=False)
@click.option("--from-file", "from_file", type=click.Path(exists=True, dir_okay=False),
              help="Read the value from a file (its trailing newline dropped)")
@click.option("--tenant", "tenant", default=None, help="The tenant (a platform admin may name any; default: yours)")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def secrets_set_cmd(bundle_id: str, name: str, value: Optional[str], from_file: Optional[str], tenant: Optional[str],
                    as_json: bool, api_url: str) -> None:
    """Set or replace one declared secret. Without VALUE or --from-file it is prompted for, unechoed."""
    from ._api import api_request
    from ._auth import get_api_headers

    if value is not None and from_file:
        raise click.UsageError("Give VALUE or --from-file, not both")
    if from_file:
        value = Path(from_file).read_text(encoding="utf-8").rstrip("\n")
    if value is None:
        value = click.prompt(name, hide_input=True)
    if not value:
        raise click.UsageError("The value is empty; use 'motet bundle secrets clear' to clear a secret")
    r = api_request("PUT", _secrets_url(api_url, bundle_id, name, tenant), headers=get_api_headers(),
                    json={"value": value}, timeout=_SECRETS_TIMEOUT)
    _echo_secrets(r.json(), as_json)


@secrets_group.command("delete-credential")
@click.argument("bundle_id")
@click.argument("credential_id")
@click.option("--tenant", "tenant", default=None, help="The tenant (a platform admin may name any; default: yours)")
@click.option("--yes", is_flag=True, help="Do not ask")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def secrets_delete_credential_cmd(bundle_id: str, credential_id: str, tenant: Optional[str], yes: bool, as_json: bool,
                                  api_url: str) -> None:
    """Remove one credential the bundle stored in its own vault space (DELETE /bundles/{id}/credentials/{cid})."""
    from urllib.parse import quote

    from ._api import api_request, normalize_base_url
    from ._auth import get_api_headers

    if not yes:
        click.confirm(f"Remove credential {credential_id!r} from bundle {bundle_id!r}?", abort=True)
    url = (f"{normalize_base_url(api_url)}/api/v1/bundles/{quote(bundle_id, safe='')}/credentials/"
           f"{quote(credential_id, safe='')}")
    r = api_request("DELETE", url, headers=get_api_headers(), params={"tenant_id": tenant} if tenant else None,
                    timeout=_SECRETS_TIMEOUT)
    payload = r.json()
    if as_json:
        emit_json(payload)
        return
    state = "removed" if payload.get("removed") else "was not there"
    click.echo(f"{bundle_id}: credential {credential_id} {state}")


@secrets_group.command("clear")
@click.argument("bundle_id")
@click.argument("name")
@click.option("--tenant", "tenant", default=None, help="The tenant (a platform admin may name any; default: yours)")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def secrets_clear_cmd(bundle_id: str, name: str, tenant: Optional[str], as_json: bool, api_url: str) -> None:
    """Clear one declared secret; a required one leaves the bundle needing setup."""
    from ._api import api_request
    from ._auth import get_api_headers

    r = api_request("DELETE", _secrets_url(api_url, bundle_id, name, tenant), headers=get_api_headers(),
                    timeout=_SECRETS_TIMEOUT)
    _echo_secrets(r.json(), as_json)
