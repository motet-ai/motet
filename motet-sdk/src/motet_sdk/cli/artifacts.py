"""
Motet - Artifacts CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI commands for managing artifacts (uploads, downloads, listing) and
    preparation-aware indexing operations exposed by the Artifacts HTTP API.
    Supports user uploads, tool artifacts, metadata/tag updates, bulk delete,
    indexing status, reindex, durable per-artifact indexing policy, and
    project files (list yours and the project's, share an upload or a file
    from a chat or stop sharing, delete every file your chats made).
    For admins: every upload in the project by name and owner, and opening
    or deleting another person's file inside a case or with a reason
    (recorded). ``ls``, ``rm`` and ``rm-all`` act on your own artifacts.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API requests and their errors
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet artifacts ls --source-artifact-id <video-id> --kind derived_video_poster
    motet artifacts put ./file.txt
    motet artifacts get <id> --out ./file.txt
    motet artifacts metadata <id> --set key=value --tag jersey
    motet artifacts rm-all                 # prompts; or pass --yes
    motet artifacts rm-chat-files          # every file your chats made; prompts
    motet artifacts rm-files               # every file in your Files panel (uploads and chat files); prompts
    motet artifacts indexing-status <id> [<id> ...]
    motet artifacts reindex <id>
    motet artifacts reindex-task <task_id>
    motet artifacts strategies
    motet artifacts plan ./file.json
    motet artifacts indexing-policy <id> --disabled
    motet artifacts files                  # yours and the project's shared files
    motet artifacts share <id> [--stop]    # share with the project, or stop
    motet artifacts people [--q contract]  # admins: every upload by name and owner
    motet artifacts open <id> [--reason "..."]       # admins: inside a case, or with a reason
    motet artifacts admin-rm <id> [--reason "..."]   # admins: delete another person's file
"""

import json
import os
from datetime import datetime

import click

from ._api import api_request, api_url_option
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option


@click.group("artifacts")
def artifacts_group() -> None:
    """Artifact storage management."""
    pass


def _scope_params(tenant_id: str | None = None, project_id: str | None = None) -> dict[str, str]:
    """Build optional admin scope override params for artifact management endpoints."""

    params: dict[str, str] = {}
    if tenant_id:
        params["tenant_id"] = tenant_id
    if project_id:
        params["project_id"] = project_id
    return params


@artifacts_group.command("ls")
@click.option("--kind", help="Filter by artifact kind (user_upload, tool_artifact, etc)")
@click.option("--conversation-id", help="Filter by conversation ID")
@click.option(
    "--source-artifact-id",
    help="Filter to derived artifacts for a given source artifact ID",
)
@click.option("--limit", type=int, default=20, help="Max items to return")
@click.option("--offset", type=int, default=0, help="Pagination offset")
@json_option()
@api_url_option()
def list_artifacts(kind, conversation_id, source_artifact_id, limit, offset, as_json: bool, api_url):
    """List your own artifacts (metadata only)."""
    headers = get_api_headers()
    params = {"limit": limit, "offset": offset}
    if kind:
        params["kind"] = kind
    if conversation_id:
        params["conversation_id"] = conversation_id
    if source_artifact_id:
        params["source_artifact_id"] = source_artifact_id
    resp = api_request("GET", f"{api_url.rstrip('/')}/api/v1/artifacts", headers=headers, params=params)
    data = resp.json()
    if as_json:
        emit_json(data)
        return
    items = data.get("items", [])
    if not items:
        click.echo("No artifacts found.")
        return
    click.echo(f"{'ID':<38} {'Kind':<15} {'Type':<20} {'Size':<10} {'Created'}")
    click.echo("-" * 100)
    for item in items:
        dt = datetime.fromtimestamp(item.get("created_at", 0)).strftime("%Y-%m-%d %H:%M:%S")
        click.echo(f"{item['id']:<38} {item.get('kind', 'unknown'):<15} {item['content_type'][:20]:<20} {item['bytes']:<10} {dt}")


@artifacts_group.command("search")
@click.argument("q")
@click.option("--top-k", type=int, default=20, show_default=True, help="Chunks to retrieve before grouping (1-50)")
@click.option("--conversation-id", default=None, help="Required when scope is conversation")
@click.option("--tag", "tags", multiple=True, help="Only artifacts with this tag (repeatable)")
@click.option("--scope", type=click.Choice(["conversation", "principal", "project"]), default=None,
              help="Retrieval scope; default from --conversation-id, else the project")
@click.option("--tenant-id", default=None, help="Admin-only tenant scope override")
@click.option("--project-id", default=None, help="Admin-only project scope override")
@json_option()
@api_url_option()
def search_artifacts(q: str, top_k: int, conversation_id, tags, scope, tenant_id, project_id, as_json: bool, api_url):
    """Search indexed artifact chunks; prints the source artifacts ranked by score."""
    params: dict = {"q": q, "top_k": top_k}
    if conversation_id:
        params["conversation_id"] = conversation_id
    if tags:
        params["artifact_tags"] = list(tags)
    if scope:
        params["scope"] = scope
    if tenant_id:
        params["tenant_id"] = tenant_id
    if project_id:
        params["project_id"] = project_id
    resp = api_request("GET", f"{api_url.rstrip('/')}/api/v1/artifacts/search", headers=get_api_headers(),
                       params=params)
    payload = resp.json()
    if as_json:
        emit_json(payload)
        return
    items = payload.get("items") or []
    if not items:
        click.echo(f"No indexed artifacts match {q!r} in scope {payload.get('scope', '?')}.")
        return
    for hit in items:
        name = hit.get("filename") or ""
        click.echo(f"{hit.get('artifact_id')}  score={hit.get('score', 0):.3f}  "
                   f"chunks={hit.get('chunk_count', 0)}  {name}")
        if hit.get("snippet"):
            click.echo(f"    {hit['snippet']}")
    click.echo(f"{len(items)} artifact(s), scope {payload.get('scope', '?')}")


@artifacts_group.command("put")
@click.argument("file_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--kind", default="user_upload", help="Artifact kind (default: user_upload)")
@click.option("--prep-strategy", default=None, help="Preparation strategy override")
@click.option("--prep-hint", multiple=True, help="Preparation hint as key=value (repeatable)")
@api_url_option()
def upload_artifact(file_path, kind, prep_strategy, prep_hint, api_url):
    """Upload a file as an artifact."""
    headers = get_api_headers()
    if "Content-Type" in headers:
        del headers["Content-Type"]
    with open(file_path, "rb") as f:
        files = {"file": (os.path.basename(file_path), f)}
        params = {"kind": kind}
        hints: dict[str, object] = {}
        if prep_strategy:
            hints["prep_strategy_id"] = prep_strategy
        extra: dict[str, str] = {}
        for item in prep_hint:
            if "=" not in item:
                raise click.UsageError("--prep-hint values must be key=value")
            key, value = item.split("=", 1)
            extra[key] = value
        if extra:
            hints["extra"] = extra
        data = {"prep_hints": json.dumps(hints)} if hints else None
        resp = api_request(
            "POST",
            f"{api_url.rstrip('/')}/api/v1/artifacts",
            headers=headers,
            files=files,
            params=params,
            data=data,
        )
        result = resp.json()
        click.echo("Artifact uploaded successfully:")
        emit_json(result)


@artifacts_group.command("get")
@click.argument("artifact_id")
@click.option("--out", type=click.Path(writable=True), help="Output file path (default: use artifact filename)")
@click.option("--tenant-id", default=None, help="Admin-only tenant scope override")
@click.option("--project-id", default=None, help="Admin-only project scope override")
@api_url_option()
def download_artifact(artifact_id, out, tenant_id, project_id, api_url):
    """Download artifact payload."""
    headers = get_api_headers()
    base = api_url.rstrip("/")
    params = _scope_params(tenant_id=tenant_id, project_id=project_id)
    if not out:
        meta_resp = api_request(
            "GET",
            f"{base}/api/v1/artifacts/{artifact_id}/metadata",
            headers=headers,
            params=params,
        )
        meta = meta_resp.json()
        out = meta.get("metadata", {}).get("filename") or f"{artifact_id}.dat"
    r = api_request(
        "GET",
        f"{base}/api/v1/artifacts/{artifact_id}/download",
        headers=headers,
        params=params,
        stream=True,
    )
    with open(out, "wb") as f:
        for chunk in r.iter_content(chunk_size=8192):
            f.write(chunk)
    click.echo(f"Downloaded artifact {artifact_id} to {out}")


@artifacts_group.command("rm")
@click.argument("artifact_id")
@api_url_option()
def delete_artifact(artifact_id, api_url):
    """Delete one of your own artifacts."""
    headers = get_api_headers()
    api_request(
        "DELETE",
        f"{api_url.rstrip('/')}/api/v1/artifacts/{artifact_id}",
        headers=headers,
    )
    click.echo(f"Artifact {artifact_id} deleted.")


@artifacts_group.command("files")
@json_option()
@api_url_option()
def list_files(as_json, api_url):
    """List your files and the files shared with your project."""
    headers = get_api_headers()
    data = api_request("GET", f"{api_url.rstrip('/')}/api/v1/artifacts/files", headers=headers).json()
    if as_json:
        emit_json(data)
        return
    rule = {"admins": " (only admins can share)", "off": " (sharing is off)"}.get(data.get("file_sharing"), "")
    click.echo(f"Files in this project{rule}:")
    if not data.get("files"):
        click.echo("  none")
    for f in data.get("files", []):
        mark = "shared" if f.get("shared") else "private"
        owner = "yours" if f.get("owned") else "project file"
        click.echo(f"  {f['artifact_id']}  {f['file']}  ({f['kind']}, {owner}, {mark})")


@artifacts_group.command("people")
@click.option("--q", "query", default=None, help="Part of a file's name")
@click.option("--owner", "owner_id", default=None, help="Only this person's uploads")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@click.option("--project-id", default=None, help="Project; default your own")
@json_option()
@api_url_option()
def list_people_files(query, owner_id, tenant_id, project_id, as_json: bool, api_url):
    """Admins: every upload in the project by name and owner (totals only when admin data access is off)."""
    params = _scope_params(tenant_id=tenant_id, project_id=project_id)
    if query:
        params["q"] = query
    if owner_id:
        params["owner_id"] = owner_id
    data = api_request("GET", f"{api_url.rstrip('/')}/api/v1/artifacts/people-files", headers=get_api_headers(),
                       params=params).json()
    if as_json:
        emit_json(data)
        return
    if data.get("mode") == "totals":
        click.echo("Admin data access is off: per-person totals only.")
        for t in data.get("totals", []):
            click.echo(f"  {t['owner_id']}  {t['files']} files, {t['bytes']} bytes, {t['shared']} shared")
        return
    for f in data.get("files", []):
        mark = "shared" if f.get("shared") else "private"
        click.echo(f"  {f['artifact_id']}  {f['file']}  ({f['kind']}, {f['owner_id']}, {mark})")


def _admin_action_body(reason):
    return {"reason": reason} if reason else {}


@artifacts_group.command("open")
@click.argument("artifact_id")
@click.option("--reason", default=None, help="Why (5-500 characters); not needed inside a case covering the owner")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@click.option("--project-id", default=None, help="Project; default your own")
@json_option()
@api_url_option()
def open_file(artifact_id, reason, tenant_id, project_id, as_json: bool, api_url):
    """Open a file: another person's needs a case or a reason, and is recorded. Prints its content link."""
    data = api_request("POST", f"{api_url.rstrip('/')}/api/v1/artifacts/{artifact_id}/open",
                       headers=get_api_headers(), params=_scope_params(tenant_id=tenant_id, project_id=project_id),
                       json=_admin_action_body(reason)).json()
    if as_json:
        emit_json(data)
        return
    meta = data.get("metadata") or {}
    click.echo(f"{artifact_id}  {(meta.get('metadata') or {}).get('filename', '')}  (opened on {data.get('basis')})")
    click.echo(f"Content for {data.get('expires_in')} s: {api_url.rstrip('/')}{data.get('content_url')}")


@artifacts_group.command("admin-rm")
@click.argument("artifact_id")
@click.option("--reason", default=None, help="Why (5-500 characters); not needed inside a case covering the owner")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@click.option("--project-id", default=None, help="Project; default your own")
@click.confirmation_option(prompt="Delete this person's file? It is recorded and cannot be undone")
@api_url_option()
def admin_delete_file(artifact_id, reason, tenant_id, project_id, api_url):
    """Admins: delete another person's file (a case or a reason, recorded)."""
    api_request("POST", f"{api_url.rstrip('/')}/api/v1/artifacts/{artifact_id}/admin-delete",
                headers=get_api_headers(), params=_scope_params(tenant_id=tenant_id, project_id=project_id),
                json=_admin_action_body(reason))
    click.echo(f"Artifact {artifact_id} deleted.")


@artifacts_group.command("share")
@click.argument("artifact_id")
@click.option("--stop", is_flag=True, default=False, help="Stop sharing the file instead")
@click.option("--tenant-id", default=None, help="Admin-only tenant scope override")
@click.option("--project-id", default=None, help="Admin-only project scope override")
@json_flag()
@api_url_option()
def share_file(artifact_id, stop, tenant_id, project_id, api_url):
    """Share one of your files with your project (everyone in it can then search and read it), or --stop."""
    headers = get_api_headers()
    resp = api_request(
        "POST",
        f"{api_url.rstrip('/')}/api/v1/artifacts/{artifact_id}/share",
        headers=headers,
        json={"shared": not stop},
        params=_scope_params(tenant_id=tenant_id, project_id=project_id),
    )
    emit_json(resp.json())


@artifacts_group.command("info")
@click.argument("artifact_id")
@click.option("--tenant-id", default=None, help="Admin-only tenant scope override")
@click.option("--project-id", default=None, help="Admin-only project scope override")
@json_flag()
@api_url_option()
def get_metadata(artifact_id, tenant_id, project_id, api_url):
    """Get artifact metadata."""
    headers = get_api_headers()
    resp = api_request(
        "GET",
        f"{api_url.rstrip('/')}/api/v1/artifacts/{artifact_id}/metadata",
        headers=headers,
        params=_scope_params(tenant_id=tenant_id, project_id=project_id),
    )
    emit_json(resp.json())


@artifacts_group.command("metadata")
@click.argument("artifact_id")
@click.option(
    "--set",
    "set_fields",
    multiple=True,
    help="Metadata field as key=value (repeatable; values are stored as strings)",
)
@click.option(
    "--set-json",
    "set_json",
    default=None,
    help='JSON object of metadata fields to merge (e.g. \'{"source":"memo"}\')',
)
@click.option("--tag", "artifact_tags", multiple=True, help="Artifact tag to set/merge (repeatable)")
@click.option(
    "--replace-tags/--merge-tags",
    default=False,
    help="With --tag: replace existing artifact_tags instead of merging (default: merge)",
)
@click.option("--tenant-id", default=None, help="Admin-only tenant scope override")
@click.option("--project-id", default=None, help="Admin-only project scope override")
@json_flag()
@api_url_option()
def patch_metadata(
    artifact_id,
    set_fields,
    set_json,
    artifact_tags,
    replace_tags,
    tenant_id,
    project_id,
    api_url,
):
    """Merge artifact metadata and tags (PATCH /api/v1/artifacts/{id}/metadata)."""
    metadata: dict = {}
    if set_json:
        try:
            parsed = json.loads(set_json)
        except json.JSONDecodeError as e:
            raise click.UsageError(f"--set-json must be valid JSON: {e}") from e
        if not isinstance(parsed, dict):
            raise click.UsageError("--set-json must be a JSON object")
        metadata.update(parsed)
    for item in set_fields:
        if "=" not in item:
            raise click.UsageError("--set values must be key=value")
        key, value = item.split("=", 1)
        if not key:
            raise click.UsageError("--set key cannot be empty")
        metadata[key] = value
    if not metadata and not artifact_tags:
        raise click.UsageError("Provide at least one of --set, --set-json, or --tag")

    body: dict = {"metadata": metadata}
    if artifact_tags:
        body["artifact_tags"] = list(artifact_tags)
        body["merge_artifact_tags"] = not replace_tags

    headers = get_api_headers()
    headers.setdefault("Content-Type", "application/json")
    resp = api_request(
        "PATCH",
        f"{api_url.rstrip('/')}/api/v1/artifacts/{artifact_id}/metadata",
        headers=headers,
        params=_scope_params(tenant_id=tenant_id, project_id=project_id),
        json=body,
    )
    emit_json(resp.json())


@artifacts_group.command("rm-all")
@click.confirmation_option(prompt="Delete ALL of your artifacts in this project?")
@api_url_option()
def delete_all_artifacts(api_url):
    """Delete all of your own artifacts in this project (DELETE /api/v1/artifacts)."""
    headers = get_api_headers()
    resp = api_request(
        "DELETE",
        f"{api_url.rstrip('/')}/api/v1/artifacts",
        headers=headers,
        timeout=120,
    )
    emit_json(resp.json())


@artifacts_group.command("rm-chat-files")
@click.confirmation_option(prompt="Delete every file your chats made in this project (uploads stay)?")
@api_url_option()
def delete_chat_files(api_url):
    """Delete every file your chats made in this project: screenshots, generated images, files tools wrote
    (DELETE /api/v1/artifacts/from-chats). Uploads and the chats stay; a shared one is removed for everyone."""
    headers = get_api_headers()
    resp = api_request(
        "DELETE",
        f"{api_url.rstrip('/')}/api/v1/artifacts/from-chats",
        headers=headers,
        timeout=120,
    )
    emit_json(resp.json())


@artifacts_group.command("rm-files")
@click.confirmation_option(prompt="Delete every file in your Files panel in this project (uploads and chat files)?")
@api_url_option()
def delete_person_files(api_url):
    """Delete every file in your Files panel in this project: uploads and the files your chats made
    (DELETE /api/v1/artifacts/files). The chats stay; a shared file is removed for everyone."""
    headers = get_api_headers()
    resp = api_request(
        "DELETE",
        f"{api_url.rstrip('/')}/api/v1/artifacts/files",
        headers=headers,
        timeout=120,
    )
    emit_json(resp.json())


@artifacts_group.command("indexing-status")
@click.argument("artifact_ids", nargs=-1, required=True)
@click.option("--tenant-id", default=None, help="Admin-only tenant scope override")
@click.option("--project-id", default=None, help="Admin-only project scope override")
@json_flag()
@api_url_option()
def indexing_status(artifact_ids, tenant_id, project_id, api_url):
    """Get derived-text chunk indexing status for one or more artifacts."""
    headers = get_api_headers()
    params: list[tuple[str, str]] = [("artifact_id", artifact_id) for artifact_id in artifact_ids]
    scoped = _scope_params(tenant_id=tenant_id, project_id=project_id)
    params.extend(scoped.items())
    resp = api_request(
        "GET",
        f"{api_url.rstrip('/')}/api/v1/artifacts/indexing-status",
        headers=headers,
        params=params,
    )
    emit_json(resp.json())


@artifacts_group.command("reindex")
@click.argument("artifact_id")
@click.option("--wait", is_flag=True, default=False, help="Block until the reindex command completes")
@click.option("--strategy", "strategy_id", default=None, help="Preparation strategy override")
@click.option("--tenant-id", default=None, help="Admin-only tenant scope override")
@click.option("--project-id", default=None, help="Admin-only project scope override")
@api_url_option()
def reindex_artifact(artifact_id, wait, strategy_id, tenant_id, project_id, api_url):
    """Queue preparation/indexing for an artifact."""
    headers = get_api_headers()
    params = _scope_params(tenant_id=tenant_id, project_id=project_id)
    if wait:
        params["wait"] = "true"
    if strategy_id:
        params["strategy_id"] = strategy_id
    resp = api_request(
        "POST",
        f"{api_url.rstrip('/')}/api/v1/artifacts/{artifact_id}/reindex",
        headers=headers,
        params=params,
        timeout=300 if wait else 30,
    )
    emit_json(resp.json())


@artifacts_group.command("reindex-task")
@click.argument("task_id")
@api_url_option()
def reindex_task(task_id, api_url):
    """Get reindex task status."""
    headers = get_api_headers()
    resp = api_request(
        "GET",
        f"{api_url.rstrip('/')}/api/v1/artifacts/reindex-tasks/{task_id}",
        headers=headers,
    )
    emit_json(resp.json())


@artifacts_group.command("indexing-policy")
@click.argument("artifact_id")
@click.option("--enabled/--disabled", "enabled", default=None, help="Enable or disable artifact text indexing")
@click.option("--disable-strategy", multiple=True, help="Preparation strategy ID to disable (repeatable)")
@click.option("--tenant-id", default=None, help="Admin-only tenant scope override")
@click.option("--project-id", default=None, help="Admin-only project scope override")
@json_flag()
@api_url_option()
def indexing_policy(artifact_id, enabled, disable_strategy, tenant_id, project_id, api_url):
    """Update durable indexing eligibility for an artifact."""
    if enabled is None:
        raise click.UsageError("Pass either --enabled or --disabled")

    headers = get_api_headers()
    headers.setdefault("Content-Type", "application/json")
    resp = api_request(
        "PATCH",
        f"{api_url.rstrip('/')}/api/v1/artifacts/{artifact_id}/indexing-policy",
        headers=headers,
        params=_scope_params(tenant_id=tenant_id, project_id=project_id),
        json={
            "indexing_enabled": bool(enabled),
            **({"disable_strategies": list(disable_strategy)} if disable_strategy else {}),
        },
    )
    emit_json(resp.json())


@artifacts_group.command("strategies")
@json_flag()
@api_url_option()
def preparation_strategies(api_url):
    """List registered artifact preparation strategies."""
    headers = get_api_headers()
    resp = api_request(
        "GET",
        f"{api_url.rstrip('/')}/api/v1/artifacts/preparation/strategies",
        headers=headers,
    )
    emit_json(resp.json())


@artifacts_group.command("plan")
@click.argument("file_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--content-type", default=None, help="Override detected content type")
@click.option("--kind", default="user_upload", help="Artifact kind for planning")
@click.option("--prep-strategy", default=None, help="Preparation strategy override")
@json_flag()
@api_url_option()
def preparation_plan(file_path, content_type, kind, prep_strategy, api_url):
    """Dry-run preparation strategy selection for a local file."""
    import mimetypes

    headers = get_api_headers()
    headers.setdefault("Content-Type", "application/json")
    detected_type = content_type or mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    prep_hints = {"prep_strategy_id": prep_strategy} if prep_strategy else {}
    body = {
        "content_type": detected_type,
        "extension": os.path.splitext(file_path)[1],
        "filename": os.path.basename(file_path),
        "kind": kind,
        "bytes": os.path.getsize(file_path),
        "prep_hints": prep_hints,
    }
    resp = api_request(
        "POST",
        f"{api_url.rstrip('/')}/api/v1/artifacts/preparation/plan",
        headers=headers,
        json=body,
    )
    emit_json(resp.json())


