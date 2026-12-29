"""
Motet - Deploy CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    CLI for bundle deployment — one-to-one with /api/v1/deploy.
    git-deploy (repo/branch/path), dir-deploy (zip local bundle), list, status,
    validate, propagate, rollback, undeploy, history, packages, install,
    withdraw. A publish may name the registry it goes into (``--publisher``,
    a platform admin) and who may install it (``--available-to``, a tenant
    id per flag, or ``*`` for every tenant). Every publisher publishes every
    bundle type; the platform answers a publish the stack cannot run (a
    ``tools`` bundle where bundles are not hosted, a tenant's ``app`` or
    ``skills`` bundle where standard workers serve several tenants) with
    its refusal.
    git-deploy and dir-deploy exit non-zero, ``--json`` included, whenever
    the publish produced no bundle (a refusal or failure the API answers
    4xx/5xx, or an answer that names no bundle) or its status is failed.
    They name each organization's missing dependencies from the answer
    (a publish installs without the check), and ``deploy install`` and
    ``deploy undeploy`` refuse a missing dependency or an installed
    dependent unless ``--with-deps`` / ``--with-dependents``.
    ``deploy list`` and ``deploy packages`` show a hosted version's
    runtime with the SDK version and bundle interface version its bundle
    process speaks (``-`` where the platform recorded none); ``--json``
    carries them as ``runtime``, ``sdk_version`` and ``interface_version``.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API requests and their errors
    - motet_sdk.cli._output: --json and the failure contract
    - motet_sdk.seat_resources: the size classes ``--size`` names

Usage:
    motet deploy git-deploy --repo-url URL --branch BRANCH --path PATH [--available-to globex]
    motet deploy dir-deploy [PATH]   # zip local bundle, POST /api/v1/deploy/upload
    motet deploy list
    motet deploy status <bundle_id> --job-id <id>
    motet deploy validate --repo-url URL --branch BRANCH --path PATH
    motet deploy validate .          # zip a local bundle, POST /api/v1/deploy/validate-upload
    motet deploy propagate <bundle_id>
    motet deploy schedules <bundle_id> [--project prod] [--pause NAME] [--cron NAME="0 8 * * MON"] [--reset NAME]
    motet deploy seats <bundle_id> [--size large] [--seats 2] [--platform-choice]
    motet deploy rollback <bundle_id> --version <bundle_version>
    motet deploy undeploy <bundle_id>
    motet deploy history <bundle_id> [--tenant-id acme]
    motet deploy packages [--tenant-id acme]
    motet deploy namespaces [--tenant-id acme] [--json]
    motet deploy install <bundle_id> [--version <content version>] [--tenant-id acme] [--publisher vendor] [--json]
    motet deploy withdraw <bundle_id> --version <content version> [--publisher vendor] [--reason "..."]
"""

from __future__ import annotations

import json
import zipfile
from io import BytesIO
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Optional

import click

from motet_sdk.seat_resources import PACKAGE_SIZE_CLASSES

from ._api import api_request, api_url_option, tenant_params
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_option, name_value_pairs

UPLOAD_MAX_BYTES = 100 * 1024 * 1024  # 100MB, matches API limit


# Who a publish installs the bundle for (git-deploy, dir-deploy and bundle hot-deploy).
INSTALL_FOR_HELP = ("The organization to install it for (repeatable), or '*' for every one. A platform admin names it; "
                    "anyone else publishes for their own")


def say_installed_for(result: dict) -> None:
    """Name the organizations a publish installed the bundle for, as the platform answered."""
    tenants = [str(t) for t in result.get("installed_for") or []]
    if tenants:
        click.echo(f"   installed for: {'every organization' if tenants == ['*'] else ', '.join(tenants)}")


def runtime_text(row: dict) -> str:
    """A hosted version's runtime, SDK and interface version as one phrase; "" for a version without a runtime."""
    runtime = row.get("runtime")
    if not runtime:
        return ""

    def shown(value: Any) -> str:
        return "-" if value is None or value == "" else str(value)

    return f"{runtime}  sdk {shown(row.get('sdk_version'))}  interface {shown(row.get('interface_version'))}"


@click.group("deploy")
def deploy_group() -> None:
    """Bundle deployment (POST/GET /api/v1/deploy)."""
    pass


@deploy_group.command("git-deploy")
@click.option("--repo-url", required=True, help="Git repository URL")
@click.option("--branch", required=True, help="Branch, tag, or commit SHA to deploy")
@click.option("--path", required=True, help="Path within repo (bundle root)")
@click.option("--interactive", is_flag=True, help="Create deployment conversation for persona/narration")
@click.option("--publisher", help="The registry to publish into (a platform admin; a tenant's admin publishes into its own)")
@click.option("--tenant-id", "tenant_ids", multiple=True, help=INSTALL_FOR_HELP)
@click.option("--available-to", "available_to", multiple=True,
              help="A tenant that may install the version (repeatable), or '*' for every tenant")
@api_url_option()
def git_deploy_cmd(
    repo_url: str,
    branch: str,
    path: str,
    interactive: bool,
    publisher: Optional[str],
    tenant_ids: tuple,
    available_to: tuple,
    api_url: str,
) -> None:
    """POST /api/v1/deploy — deploy from git (clone on server)."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy"
    payload = {"repo_url": repo_url, "branch": branch, "path": path, "interactive": interactive,
               "available_to": list(available_to), **({"publisher": publisher} if publisher else {}),
               **({"targeting": {"tenant_ids": list(tenant_ids)}} if tenant_ids else {})}
    headers = get_api_headers()
    response = api_request("POST", url, headers=headers, json=payload, timeout=120)
    result = response.json()
    _require_published(result, getattr(response, "status_code", None))
    failed = str(result.get("status") or "") in ("failed", "error")
    click.echo("❌ Deploy failed" if failed else "✅ Deploy job accepted (202)")
    click.echo(f"   deploy_job_id: {result.get('deploy_job_id', '')}")
    click.echo(f"   bundle_id: {result.get('bundle_id', '')}")
    click.echo(f"   status: {result.get('status', '')}")
    click.echo(f"   status_url: {result.get('status_url', '')}")
    say_installed_for(result)
    _say_missing_dependencies(result)
    if failed:
        raise SystemExit(1)


def _require_published(result: object, status_code: Optional[int]) -> None:
    """Raise unless the answer names the bundle it published: a publish that produced none is a failure.

    The API answers a refused or failed publish with 4xx/5xx (``api_request``
    raises); this holds the line for an answer that is 2xx yet names no
    bundle, so a pipeline never goes on to install nothing.
    """
    body = result if isinstance(result, dict) else {}
    if str(body.get("bundle_id") or "").strip():
        return
    raise CliError(
        f"Publish produced no bundle (status {body.get('status') or 'unknown'}, "
        f"job {body.get('deploy_job_id') or 'unknown'})",
        kind="api", status=status_code, details=body or None,
        hint="Check 'motet deploy status' for the job, or the platform worker's log for the refusal.",
    )


# Entries carry no time or permissions of the machine that zipped them (the zip format's earliest date).
_ZIP_ENTRY_TIME = (1980, 1, 1, 0, 0, 0)
_ZIP_ENTRY_MODE = 0o644


def _zip_bundle_root(root: Path) -> bytes:
    """Zip bundle directory with manifest at root; honor ``.bundleignore``.

    The same files always zip to the same bytes: entries in path order, each
    with a fixed time and mode, so a checkout's file times never reach the
    upload. (The platform repacks the files it reads, and names the version
    by those files alone.)
    """
    from .bundle import _is_bundleignored, _load_bundleignore_prefixes

    prefixes = _load_bundleignore_prefixes(root)
    entries = []
    for file_path in root.rglob("*"):
        if not file_path.is_file():
            continue
        arcname = file_path.relative_to(root).as_posix()
        if _is_bundleignored(arcname, prefixes):
            continue
        entries.append((arcname, file_path))
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, file_path in sorted(entries):
            info = zipfile.ZipInfo(arcname, date_time=_ZIP_ENTRY_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = _ZIP_ENTRY_MODE << 16
            zf.writestr(info, file_path.read_bytes())
    return buf.getvalue()


@deploy_group.command("dir-deploy")
@click.argument(
    "path",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    default=".",
)
@click.option("--publisher", help="The registry to publish into (a platform admin; a tenant's admin publishes into its own)")
@click.option("--tenant-id", "tenant_ids", multiple=True, help=INSTALL_FOR_HELP)
@click.option("--available-to", "available_to", multiple=True,
              help="A tenant that may install the version (repeatable), or '*' for every tenant")
@json_option(help="Print the publish result as JSON (bundle_version for a later install)")
@api_url_option()
def dir_deploy_cmd(path: str, publisher: Optional[str], tenant_ids: tuple, available_to: tuple, as_json: bool,
                   api_url: str) -> None:
    """Zip local bundle and POST /api/v1/deploy/upload (no git on server).

    The answer names the content version published (``bundle_version``);
    ``deploy install --version`` installs that version for each tenant. A
    failed publish exits non-zero, with the platform's refusal.
    """
    root = Path(path).resolve()
    manifest = root / "manifest.yaml"
    if not manifest.exists():
        click.echo(f"❌ No manifest.yaml in {root}", err=True)
        raise click.Abort()
    zip_bytes = _zip_bundle_root(root)
    if len(zip_bytes) > UPLOAD_MAX_BYTES:
        click.echo(
            f"❌ Bundle zip exceeds 100MB ({len(zip_bytes) // (1024 * 1024)} MB)",
            err=True,
        )
        raise click.Abort()
    url = f"{api_url.rstrip('/')}/api/v1/deploy/upload"
    headers = get_api_headers()
    files = {"bundle": ("bundle.zip", zip_bytes, "application/zip")}
    form = {**({"publisher": publisher} if publisher else {}),
            **({"targeting": json.dumps({"tenant_ids": list(tenant_ids)})} if tenant_ids else {}),
            **({"available_to": ",".join(available_to)} if available_to else {})}
    response = api_request("POST", url, headers=headers, files=files, data=form or None, timeout=600)
    result = response.json()
    _require_published(result, getattr(response, "status_code", None))
    failed = str(result.get("status") or "") in ("failed", "error")
    if as_json:
        emit_json(result)
    else:
        click.echo("❌ Publish failed" if failed else "✅ Deploy job accepted (202)")
        click.echo(f"   deploy_job_id: {result.get('deploy_job_id', '')}")
        click.echo(f"   bundle_id: {result.get('bundle_id', '')}")
        click.echo(f"   bundle_version: {result.get('bundle_version', '')}")
        click.echo(f"   status: {result.get('status', '')}")
        click.echo(f"   status_url: {result.get('status_url', '')}")
        say_installed_for(result)
        _say_missing_dependencies(result)
    if failed:
        raise SystemExit(1)


def _say_missing_dependencies(result: dict) -> None:
    """A publish installs without its dependency check: name each organization's missing dependencies."""
    for tenant, names in sorted((result.get("missing_dependencies") or {}).items()):
        click.echo(f"⚠️  {tenant} does not run {', '.join(names)}, which {result.get('bundle_id', 'it')} depends on: "
                   f"install {'them' if len(names) > 1 else 'it'} there (deploy install --with-deps)")


@deploy_group.command("list")
@click.option("--project-id", help="Filter by project_id")
@click.option("--tenant-id", help="Filter by tenant_id")
@click.option("--worker-id", help="Filter by worker_id in targeting")
@click.option("--verbose", "-v", is_flag=True, help="Show full catalog (commands, tools) and per-worker state")
@json_option()
@api_url_option()
def list_cmd(
    project_id: Optional[str],
    tenant_id: Optional[str],
    worker_id: Optional[str],
    verbose: bool,
    as_json: bool, api_url: str,
) -> None:
    """GET /api/v1/deploy — list deployed bundles with catalog and worker state summary."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy"
    params = {}
    if project_id:
        params["project_id"] = project_id
    if tenant_id:
        params["tenant_id"] = tenant_id
    if worker_id:
        params["worker_id"] = worker_id
    headers = get_api_headers()
    response = api_request("GET", url, headers=headers, params=params, timeout=30)
    data = response.json()
    if as_json:
        emit_json(data)
        return
    bundles = data.get("bundles", [])
    if not bundles:
        click.echo("No deployed bundles.")
        return
    click.echo(f"Bundles ({len(bundles)}):\n")
    for b in bundles:
        bid = b.get("bundle_id", "N/A")
        ver = b.get("bundle_version", "N/A")[:12] if b.get("bundle_version") else "N/A"
        status = b.get("status", "N/A")
        ref = b.get("bundle_ref", "")[:12] if b.get("bundle_ref") else ""
        catalog = b.get("catalog") or {}
        commands = catalog.get("commands", [])
        tools = catalog.get("tools", [])
        workflows = catalog.get("workflows", [])
        worker_state = b.get("worker_state") or {}
        workers_loaded = list(worker_state.keys())
        click.echo(f"  • {bid}" + (f"  ({b['tenant_id']})" if b.get("tenant_id") else ""))
        click.echo(f"    version={ver}  status={status}" + (f"  ref={ref}" if ref else ""))
        click.echo(f"    catalog: {len(commands)} commands, {len(tools)} tools, {len(workflows)} workflows")
        if runtime_text(catalog):
            click.echo(f"    runtime: {runtime_text(catalog)}")
        state = b.get("state")
        if state:
            reason = b.get("state_error") or ""
            click.echo(f"    state: {state}" + (f" ({reason})" if reason else ""))
        if workers_loaded:  # a platform admin's view: the workers that hold it
            click.echo(f"    loaded on {len(workers_loaded)} worker(s): {', '.join(workers_loaded)}")
        if verbose:
            if commands:
                click.echo(f"    commands: {', '.join(commands)}")
            if tools:
                click.echo(f"    tools: {', '.join(tools)}")
            if workflows:
                click.echo(f"    workflows: {', '.join(workflows)}")
            for wid, wst in worker_state.items():
                w_commands = wst.get("commands", [])
                w_tools = wst.get("tools", [])
                loaded_at = wst.get("loaded_at", "N/A")
                click.echo(f"    worker {wid}: {len(w_commands)} commands, {len(w_tools)} tools  (loaded_at={loaded_at})")


@deploy_group.command("status")
@click.argument("bundle_id")
@click.option("--job-id", required=True, help="Deploy job ID (command_id) to poll")
@click.option("--tenant-id", help="The tenant whose install to read (the caller's when omitted)")
@json_option()
@api_url_option()
def status_cmd(bundle_id: str, job_id: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """GET /api/v1/deploy/{bundle_id}/status?job_id= — a tenant's install of the bundle and its deploy status."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}/status"
    headers = get_api_headers()
    params = {"job_id": job_id, **tenant_params(tenant_id)}
    response = api_request("GET", url, headers=headers, params=params, timeout=30)
    result = response.json()
    if as_json:
        emit_json(result)
        return
    click.echo(f"status: {result.get('status', 'N/A')}")
    click.echo(f"bundle_id: {result.get('bundle_id', '')}")
    click.echo(f"tenant_id: {result.get('tenant_id', '')}")
    click.echo(f"manifest_version: {result.get('manifest_version', '')}")
    click.echo(f"bundle_version: {result.get('bundle_version', '')}")
    for key in ("acked_workers", "failed_workers", "pending_workers", "skipped_workers"):
        val = result.get(key, [])
        if val:
            click.echo(f"{key}: {val}")


def _stream_lint(response: Any, as_json: bool) -> None:
    """Print a lint SSE stream and exit 1 when lint failed."""
    if not as_json:
        click.echo("Lint stream (SSE):")
    event = ""
    errors: list = []
    passed: Optional[bool] = None
    for line in response.iter_lines(decode_unicode=True):
        if not line:
            continue
        if line.startswith("event:"):
            event = line[len("event:"):].strip()
            continue
        if not line.startswith("data:"):
            continue
        if not as_json:
            click.echo(f"  {line.strip()}")
        try:
            body = json.loads(line[len("data:"):].strip())
        except json.JSONDecodeError:
            continue
        if event == "lint_error" and isinstance(body, dict):
            errors.append(body)
        elif event == "lint_complete" and isinstance(body, dict):
            passed = bool(body.get("passed"))
            errors = list(body.get("errors") or errors)
    if as_json:
        emit_json({"passed": passed, "errors": errors})
    elif passed is None:
        click.echo("⚠️ Validate stream ended without a lint result")
    else:
        click.echo("✅ Lint passed" if passed else f"❌ Lint failed ({len(errors)} error(s))")
    if not passed:
        raise SystemExit(1)


@deploy_group.command("validate")
@click.argument("path", required=False, type=click.Path(exists=True, file_okay=False))
@click.option("--repo-url", default=None, help="Git repository URL (with --branch and --path)")
@click.option("--branch", default=None, help="Branch, tag, or commit SHA")
@click.option("--path", "repo_path", default=None, help="Path within repo (bundle root)")
@json_option()
@api_url_option()
def validate_cmd(path: Optional[str], repo_url: Optional[str], branch: Optional[str], repo_path: Optional[str],
                 as_json: bool, api_url: str) -> None:
    """Validate a bundle (lint only, SSE stream): a directory, or --repo-url/--branch/--path. Exits 1 on failure."""
    headers = get_api_headers()
    if path:
        if repo_url or branch or repo_path:
            raise click.UsageError("pass a directory or --repo-url/--branch/--path, not both")
        zip_bytes = _zip_bundle_root(Path(path).resolve())
        if len(zip_bytes) > UPLOAD_MAX_BYTES:
            raise CliError(f"Bundle zip exceeds 100MB ({len(zip_bytes) // (1024 * 1024)} MB)", kind="input")
        url = f"{api_url.rstrip('/')}/api/v1/deploy/validate-upload"
        files = {"bundle": ("bundle.zip", zip_bytes, "application/zip")}
        response = api_request("POST", url, headers=headers, files=files, timeout=120, stream=True)
    else:
        if not (repo_url and branch and repo_path):
            raise click.UsageError("pass a directory, or all of --repo-url, --branch and --path")
        url = f"{api_url.rstrip('/')}/api/v1/deploy/validate"
        payload = {"repo_url": repo_url, "branch": branch, "path": repo_path}
        response = api_request("POST", url, headers=headers, json=payload, timeout=120, stream=True)
    _stream_lint(response, as_json)


@deploy_group.command("propagate")
@click.argument("bundle_id")
@click.option("--tenant-id", help="Act on this tenant's install; a tenant's admin acts on its own")
@api_url_option()
def propagate_cmd(bundle_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """POST /api/v1/deploy/{bundle_id}/propagate — retry reload on failed/skipped workers."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}/propagate"
    headers = get_api_headers()
    response = api_request("POST", url, headers=headers, json={}, params=tenant_params(tenant_id), timeout=60)
    result = response.json()
    click.echo("✅ Propagate job accepted (202)")
    click.echo(f"   deploy_job_id: {result.get('deploy_job_id', '')}")


@deploy_group.command("schedules")
@click.argument("bundle_id")
@click.option("--project", default=None, help="The project the package's declared schedules run in")
@click.option("--pause", "pause", multiple=True, help="Pause this declared schedule (repeatable)")
@click.option("--resume", "resume", multiple=True, help="Resume this declared schedule (repeatable)")
@click.option("--cron", "crons", multiple=True, help="NAME=EXPR: run this schedule on a cron of your own")
@click.option("--interval", "intervals", multiple=True, help="NAME=SECONDS: run this schedule every SECONDS")
@click.option("--timezone", "zones", multiple=True, help="NAME=ZONE: the IANA zone its cron is read in")
@click.option("--reset", multiple=True, help="Drop your changes to this schedule: the package's own timing, running")
@click.option("--tenant-id", help="Act on this tenant's install; a tenant's admin acts on its own")
@json_option(help="Print the raw response")
@api_url_option()
def schedules_cmd(bundle_id: str, project: Optional[str], pause: tuple, resume: tuple, crons: tuple,
                  intervals: tuple, zones: tuple, reset: tuple, tenant_id: Optional[str], as_json: bool,
                  api_url: str) -> None:
    """An installed app package's declared schedules: list them, or change the project they run in, pause or
    resume one, or give one a timing of your own (GET/PUT /api/v1/deploy/{bundle_id}/schedules)."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}/schedules"
    headers = get_api_headers()
    found = api_request("GET", url, headers=headers, params=tenant_params(tenant_id), timeout=60).json()
    changing = project is not None or any((pause, resume, crons, intervals, zones, reset))
    if changing:
        overrides = {s["name"]: dict(s.get("override") or {}) for s in found.get("schedules") or []}
        for name in reset:
            overrides[name] = {}
        for name in pause:
            overrides.setdefault(name, {})["paused"] = True
        for name in resume:
            overrides.setdefault(name, {}).pop("paused", None)
        for name, expr in name_value_pairs(crons, "--cron", allow_empty=False).items():
            overrides.setdefault(name, {}).update(cron=expr)
            overrides[name].pop("interval_seconds", None)
        for name, seconds in name_value_pairs(intervals, "--interval", allow_empty=False).items():
            if not seconds.isdigit():
                raise CliError(f"--interval {name}={seconds!r}: a whole number of seconds", kind="input")
            overrides.setdefault(name, {}).update(interval_seconds=int(seconds))
            overrides[name].pop("cron", None)
        for name, zone in name_value_pairs(zones, "--timezone", allow_empty=False).items():
            overrides.setdefault(name, {})["timezone"] = zone
        body = {"overrides": {k: v for k, v in overrides.items() if v}}
        if project is not None:
            body["project"] = project
        found = api_request("PUT", url, headers=headers, params=tenant_params(tenant_id), json=body,
                            timeout=120).json()
    if as_json:
        emit_json(found)
        return
    click.echo(f"{bundle_id}: runs in project {found.get('project')}")
    for s in found.get("schedules") or []:
        when = s.get("cron") or f"every {s.get('interval_seconds')} s"
        mine = s.get("override") or {}
        if mine.get("cron") or mine.get("interval_seconds"):
            when = f"{mine.get('cron') or 'every ' + str(mine.get('interval_seconds')) + ' s'} (yours; package: {when})"
        zone = mine.get("timezone") or s.get("timezone")
        click.echo(f"  {s['name']:<28} {s.get('status', ''):<8} {when}{' ' + zone if zone else ''}  "
                   f"next {s.get('next_run') or '-'}  {s.get('target')}")


@deploy_group.command("seats")
@click.argument("bundle_id")
@click.option("--size", "size_class", default=None,
              help=f"The size class its seats run in ({', '.join(PACKAGE_SIZE_CLASSES)}), at or above its minimum")
@click.option("--seats", "count", type=int, default=None, help="A tools package's seats, up to its max_seats")
@click.option("--platform-choice", is_flag=True, help="Drop your choice: the platform's class and one seat")
@click.option("--tenant-id", help="Act on this tenant's install; a tenant's admin acts on its own")
@json_option(help="Print the raw response")
@api_url_option()
def seats_cmd(bundle_id: str, size_class: Optional[str], count: Optional[int], platform_choice: bool,
              tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """The size class and seat count an installed package runs on: show them, or change them without a publish
    (GET/PUT /api/v1/deploy/{bundle_id}/seats). An MCP server's running instances start over on a new class."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}/seats"
    headers = get_api_headers()
    found = api_request("GET", url, headers=headers, params=tenant_params(tenant_id), timeout=60).json()
    if platform_choice or size_class is not None or count is not None:
        body: dict = {"size_class": "", "count": None}
        if not platform_choice:
            body = {"size_class": found.get("chosen_size_class") or "", "count": found.get("chosen_count")}
            if size_class is not None:
                body["size_class"] = size_class
            if count is not None:
                body["count"] = count
        found = api_request("PUT", url, headers=headers, params=tenant_params(tenant_id), json=body,
                            timeout=120).json()
    if as_json:
        emit_json(found)
        return
    chosen = found.get("chosen_size_class") or "the platform's choice"
    click.echo(f"{bundle_id}: runs in {found.get('size_class')} ({chosen}; at least "
               f"{found.get('min_size') or 'its type default'}, your plan allows up to {found.get('plan_max_size_class')})")
    if "count" in found:
        click.echo(f"  seats: {found.get('count')} (up to {found.get('max_seats')})")
    if found.get("instances_restarted"):
        click.echo("  its running instances start over on the new class")


@deploy_group.command("rollback")
@click.argument("bundle_id")
@click.option("--version", "bundle_version", required=True, help="The content version to restore")
@click.option("--tenant-id", help="Act on this tenant's install; a tenant's admin acts on its own")
@click.confirmation_option(prompt="Rollback this bundle to the specified version?")
@api_url_option()
def rollback_cmd(bundle_id: str, bundle_version: str, tenant_id: Optional[str], api_url: str) -> None:
    """POST /api/v1/deploy/{bundle_id}/rollback — rollback to a prior version."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}/rollback"
    payload = {"bundle_version": bundle_version}
    headers = get_api_headers()
    response = api_request("POST", url, headers=headers, json=payload, params=tenant_params(tenant_id), timeout=60)
    result = response.json()
    click.echo("✅ Rollback job accepted (202)")
    click.echo(f"   bundle_id: {result.get('bundle_id')}")
    click.echo(f"   bundle_version: {result.get('bundle_version')}")
    click.echo(f"   deploy_job_id: {result.get('deploy_job_id')}")


@deploy_group.command("undeploy")
@click.argument("bundle_id")
@click.option("--tenant-id", help="Uninstall for this tenant only; omitted uninstalls for every owner (a tenant's admin: its own)")
@click.option("--with-dependents", is_flag=True,
              help="Also uninstall the installed packages that depend on it (a split product's other half)")
@click.confirmation_option(prompt="Undeploy this bundle?")
@api_url_option()
def undeploy_cmd(bundle_id: str, tenant_id: Optional[str], with_dependents: bool, api_url: str) -> None:
    """DELETE /api/v1/deploy/{bundle_id} — uninstall a bundle for one tenant, or for every owner.

    An installed package that depends on it refuses the uninstall, naming
    it; ``--with-dependents`` uninstalls those packages too.
    """
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}"
    headers = get_api_headers()
    params = {**tenant_params(tenant_id), **({"with_dependents": "true"} if with_dependents else {})}
    try:
        response = api_request("DELETE", url, headers=headers, params=params, timeout=60)
    except CliError as e:
        if e.status == 422 and "depend on it" in str(e.message) and not e.hint:
            e.hint = "Run it again with --with-dependents to uninstall them too."
        raise
    result = response.json()
    click.echo("✅ Undeploy job accepted (202)")
    click.echo(f"   deploy_job_id: {result.get('deploy_job_id')}")
    click.echo(f"   status: {result.get('status')}")
    for removed in result.get("removed_with") or []:
        click.echo(f"   also uninstalled: {removed.get('bundle_id')} for {', '.join(removed.get('uninstalled_for') or [])}")


@deploy_group.command("packages")
@click.option("--tenant-id", help="The tenant to list for (a tenant's admin lists its own)")
@json_option()
@api_url_option()
def packages_cmd(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """GET /api/v1/deploy/packages — the package versions a tenant may install, and what it runs."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/packages"
    headers = get_api_headers()
    response = api_request("GET", url, headers=headers, params=tenant_params(tenant_id), timeout=30)
    result = response.json()
    if as_json:
        emit_json(result)
        return
    packages = result.get("packages", [])
    if not packages:
        click.echo("No packages.")
        return
    click.echo(f"Packages{' for ' + result['tenant_id'] if result.get('tenant_id') else ''} ({len(packages)}):\n")
    for package in packages:
        installed = package.get("installed") or {}
        if installed:
            status = f", {installed['status']}" if installed.get("status") == "withdrawn" else ""
            running = (f"  running {installed.get('manifest_version') or installed.get('bundle_version', '')[:12]}"
                       f" ({installed.get('follow')}{status})")
            if installed.get("missing_dependencies"):
                running += f"  needs {', '.join(installed['missing_dependencies'])} (not installed)"
        elif package.get("blocked_by"):
            running = f"  not installed: runs {package.get('bundle_id')} from {package['blocked_by']}"
        else:
            running = "  not installed"
        kind = f"  {package['type']}" if package.get("type") else ""
        space = f"  namespace {package['namespace']}" if package.get("namespace") else ""
        click.echo(f"  • {package.get('bundle_id')}{kind}{space}  publisher {package.get('publisher')}{running}")
        for version in package.get("versions", []):
            hosted = "  hosted" if version.get("hosted") else ""
            if runtime_text(version):
                hosted += f"  {runtime_text(version)}"
            available = version.get("available_to") or []
            who = f"  for {', '.join(available)}" if available else "  for every tenant"
            click.echo(f"      {version.get('manifest_version') or '-':<10} {version.get('bundle_version', '')[:12]}{who}{hosted}")
        for gone in package.get("withdrawn") or []:
            reason = f": {gone['reason']}" if gone.get("reason") else ""
            click.echo(f"      {gone.get('manifest_version') or '-':<10} {gone.get('bundle_version', '')[:12]}"
                       f"  withdrawn{reason}")


@deploy_group.command("namespaces")
@click.option("--tenant-id", help="The tenant to list for (a tenant's admin lists its own)")
@json_option()
@api_url_option()
def namespaces_cmd(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """GET /api/v1/deploy/namespaces — the namespaces a tenant's installed bundles use, and their bundles."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/namespaces"
    response = api_request("GET", url, headers=get_api_headers(), params=tenant_params(tenant_id), timeout=30)
    result = response.json()
    if as_json:
        emit_json(result)
        return
    namespaces = result.get("namespaces", [])
    if not namespaces:
        click.echo("No namespaces.")
        return
    click.echo(f"Namespaces for {result.get('tenant_id')} ({len(namespaces)}):\n")
    for row in namespaces:
        click.echo(f"  • {row.get('namespace')}  publisher {', '.join(row.get('publishers') or [])}")
        for bundle in row.get("bundles") or []:
            click.echo(f"      {bundle.get('bundle_id'):<28} {bundle.get('type') or '-':<7} "
                       f"{str(bundle.get('bundle_version') or '')[:12]}")


@deploy_group.command("install")
@click.argument("bundle_id")
@click.option("--version", "bundle_version", default="", help="The content version to install (the newest offered to the tenant when omitted)")
@click.option("--tenant-id", help="The tenant to install for (a tenant's admin installs for its own)")
@click.option("--publisher", default="", help="The publisher whose package to install (needed when two offer the name)")
@click.option("--size", "size_class", default=None,
              help=f"The size class its seats run in ({', '.join(PACKAGE_SIZE_CLASSES)}), at or above its minimum")
@click.option("--seats", "seat_count", type=int, default=None, help="A tools package's seats, up to its max_seats")
@click.option("--with-deps", "with_dependencies", is_flag=True,
              help="Also install the packages it depends on that the tenant does not run (a split product's other half)")
@json_option(help="Print the install result as JSON")
@api_url_option()
def install_cmd(bundle_id: str, bundle_version: str, tenant_id: Optional[str], publisher: str,
                size_class: Optional[str], seat_count: Optional[int], with_dependencies: bool, as_json: bool,
                api_url: str) -> None:
    """POST /api/v1/deploy/{bundle_id}/install — install a published package version for a tenant.

    A refused install (no such version, one not offered to the tenant,
    another publisher's package under the name, a package it depends on
    that the tenant does not run) or a failed one (its workers did not
    load the version) exits non-zero with the reason. ``--with-deps``
    installs the missing dependencies first.
    """
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}/install"
    headers = get_api_headers()
    body: dict = {"bundle_version": bundle_version, "publisher": publisher}
    if size_class is not None:
        body["size_class"] = size_class
    if seat_count is not None:
        body["seat_count"] = seat_count
    if with_dependencies:
        body["with_dependencies"] = True
    try:
        response = api_request("POST", url, headers=headers, json=body, params=tenant_params(tenant_id), timeout=300)
    except CliError as e:
        if e.status == 422 and "(with_dependencies)" in str(e.message) and not e.hint:
            e.hint = "Run it again with --with-deps to install them too."
        raise
    result = response.json()
    failed = str(result.get("status") or "") in ("failed", "error")
    if as_json:
        emit_json(result)
    else:
        click.echo("❌ Install failed" if failed else "✅ Install job accepted (202)")
        click.echo(f"   bundle_id: {result.get('bundle_id')}  tenant_id: {result.get('tenant_id')}"
                   f"  publisher: {result.get('publisher') or ''}")
        click.echo(f"   version: {result.get('manifest_version') or ''} {result.get('bundle_version') or ''}")
        click.echo(f"   status: {result.get('status')}")
        click.echo(f"   deploy_job_id: {result.get('deploy_job_id')}")
        for dep in result.get("dependencies_installed") or []:
            click.echo(f"   also installed: {dep.get('bundle_id')} {dep.get('manifest_version') or ''} "
                       f"from {dep.get('publisher')}")
        for key in ("acked_workers", "failed_workers", "pending_workers"):
            if result.get(key):
                click.echo(f"   {key}: {result[key]}")
    if failed:
        raise SystemExit(1)


@deploy_group.command("withdraw")
@click.argument("bundle_id")
@click.option("--version", "bundle_version", required=True, help="The content version to withdraw")
@click.option("--publisher", default="", help="The publisher whose registry holds it (the platform's when omitted)")
@click.option("--reason", default="", help="Why it is withdrawn; recorded on each running install")
@click.confirmation_option(prompt="Withdraw this package version? Tenants that run it keep running until they change it.")
@api_url_option()
def withdraw_cmd(bundle_id: str, bundle_version: str, publisher: str, reason: str, api_url: str) -> None:
    """POST /api/v1/deploy/{bundle_id}/withdraw — the platform withdraws a package version."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}/withdraw"
    headers = get_api_headers()
    response = api_request("POST", url, headers=headers,
                           json={"bundle_version": bundle_version, "publisher": publisher, "reason": reason},
                           timeout=120)
    result = response.json()
    click.echo("✅ Withdrawn (202)")
    click.echo(f"   bundle_id: {result.get('bundle_id')}  publisher: {result.get('publisher')}")
    click.echo(f"   version: {result.get('manifest_version') or ''} {result.get('bundle_version') or ''}")
    running = result.get("running") or []
    click.echo(f"   still running it: {', '.join(running) if running else 'no tenant'}")
    if result.get("copies_removed"):
        click.echo(f"   copies removed from: {', '.join(result['copies_removed'])}")
    if result.get("copies_kept"):
        click.echo(f"   unused copies kept (their data store did not wake; the version still cannot be installed): "
                   f"{', '.join(result['copies_kept'])}")


@deploy_group.command("history")
@click.argument("bundle_id")
@click.option("--tenant-id", help="The tenant whose registry to read (the caller's when omitted)")
@json_option()
@api_url_option()
def history_cmd(bundle_id: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """GET /api/v1/deploy/{bundle_id}/history — what happened to a bundle in a tenant's registry."""
    url = f"{api_url.rstrip('/')}/api/v1/deploy/{bundle_id}/history"
    headers = get_api_headers()
    response = api_request("GET", url, headers=headers, params=tenant_params(tenant_id), timeout=30)
    result = response.json()
    if as_json:
        emit_json(result)
        return
    history = result.get("history", [])
    click.echo(f"History of '{bundle_id}' ({len(history)} entries):\n")
    for entry in history:
        when = entry.get("at")
        stamp = datetime.fromtimestamp(float(when), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if when else ""
        version = str(entry.get("bundle_version") or "")[:12]
        click.echo(f"  • {stamp}  {entry.get('event', '?'):<10} {entry.get('manifest_version') or ''} {version}"
                   f"  tenant={entry.get('owner', '')}  by={entry.get('by', '')}")
