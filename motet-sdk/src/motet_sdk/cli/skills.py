"""
Motet - Skills CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI commands for listing installed Agent Skills via /api/v1/skills.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: api_request, api_url_option
    - motet_sdk.cli._auth: get_api_headers
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet skills list
    motet skills list --bundle-id skills-vendor-demo --json

Notes:
    - This command reports installed bundle-backed skills from API catalog data.
      Runtime activation still happens through model turns and core.activate_skill.
"""

from __future__ import annotations

from typing import Any, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option


@click.group("skills")
def skills_group() -> None:
    """Inspect installed Agent Skills."""
    pass


@skills_group.command("list")
@click.option("--bundle-id", default=None, help="Optional bundle_id filter")
@click.option("--tenant-id", default=None, help="Optional tenant_id visibility filter")
@click.option("--project-id", default=None, help="Optional project_id visibility filter")
@json_option()
@api_url_option()
def list_skills(
    bundle_id: Optional[str],
    tenant_id: Optional[str],
    project_id: Optional[str],
    as_json: bool,
    api_url: str,
) -> None:
    """List installed Agent Skills (GET /api/v1/skills)."""
    base = normalize_base_url(api_url)
    params = {}
    if bundle_id:
        params["bundle_id"] = bundle_id
    if tenant_id:
        params["tenant_id"] = tenant_id
    if project_id:
        params["project_id"] = project_id
    response = api_request(
        "GET",
        f"{base}/api/v1/skills",
        headers=get_api_headers(),
        params=params or None,
        timeout=30,
    )
    data: dict[str, Any] = response.json()
    if as_json:
        emit_json(data)
        return

    skills = data.get("skills", [])
    if not skills:
        click.echo("No skills found")
        return

    click.echo(f"Found {len(skills)} skill(s):\n")
    for skill in skills:
        skill_id = skill.get("skill_id") or "N/A"
        description = (skill.get("description") or "").strip()
        bundle = skill.get("bundle_id") or "N/A"
        capabilities = skill.get("runtime_capabilities") or []
        stack = skill.get("base_image_stack") or "platform default"

        click.echo(f"  - {skill_id}")
        click.echo(f"    Bundle: {bundle}")
        click.echo(f"    Runtime: {stack}")
        if capabilities:
            click.echo(f"    Capabilities: {', '.join(capabilities)}")
        if description:
            click.echo(f"    Description: {description}")
        click.echo()


__all__ = ["skills_group"]
