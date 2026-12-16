"""
Motet - Setup CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Local CLI setup. ``set`` and ``show`` manage the default API URL and other
    CLI settings (saved to ~/.motet/config.json), so you don't have to pass
    --api-url on every command. ``skill`` installs the ``motet`` agent skill
    that ships in this package (``motet_sdk/agent_skill/motet/``: SKILL.md and
    references/) into the folder a coding agent reads skills from:
    ``~/.claude/skills/motet/`` by default, or
    ``<DIR>/.claude/skills/motet/`` with ``--project DIR``.

Dependencies:
    - click, motet_sdk.cli._config: the CLI config file
    - motet_sdk.cli._output: --json and the failure contract
    - importlib.resources: the packaged skill, read from the installed package

Usage:
    motet setup set --api-url https://api.example.com
    motet setup show
    motet setup skill                       # ~/.claude/skills/motet/
    motet setup skill --project . --force   # ./.claude/skills/motet/, replacing it
    motet setup skill --json

Notes:
    - ``setup skill`` refuses to replace an existing folder (``kind: "input"``)
      unless ``--force`` is given. With ``--force`` the skill is written to a
      temporary sibling folder first and swapped in, so the old folder is only
      removed once the new copy is complete.
    - ``--json`` prints ``{"path", "files", "replaced"}``; ``files`` are the
      installed paths relative to ``path``.
"""

from __future__ import annotations

import shutil
import uuid
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import List, Optional

import click

from ._config import (
    get_config_path,
    get_cli_config,
    set_cli_config_value,
)
from ._output import CliError, emit_json, json_option

SKILL_NAME = "motet"


@click.group("setup")
def setup_group() -> None:
    """Configure the CLI (~/.motet/config.json) and install the motet agent skill."""
    pass


@setup_group.command("set")
@click.option("--api-url", required=True, help="Default API base URL (e.g. https://api.example.com)")
def set_cmd(api_url: str) -> None:
    """Set the default API URL. Saves to ~/.motet/config.json."""
    set_cli_config_value("api_url", api_url.rstrip("/"))
    click.echo(f"Saved. Default API URL: {api_url.rstrip('/')}")
    click.echo("Use 'motet setup show' to see current config.")


@setup_group.command("show")
@json_option()
def show_cmd(as_json: bool) -> None:
    """Show current CLI config (from ~/.motet/config.json and env)."""
    import os
    path = get_config_path()
    from ._config import get_default_api_url
    effective = get_default_api_url()
    from_env = os.getenv("MOTET_API_URL")
    if as_json:
        emit_json({"config_file": str(path), "api_url": effective,
                   "api_url_source": "MOTET_API_URL" if from_env else "config", "config": get_cli_config()})
        return
    click.echo(f"Config file: {path}")
    click.echo("")
    if from_env:
        click.echo(f"  Effective API URL: {effective}  (from MOTET_API_URL)")
    else:
        click.echo(f"  Effective API URL: {effective}")
    config = get_cli_config()
    if config:
        click.echo("  File contents:")
        for k, v in config.items():
            click.echo(f"    {k}: {v}")
    else:
        click.echo("  (no config file yet; use 'motet setup set --api-url <url>')")


def packaged_skill() -> Traversable:
    """The ``motet`` agent skill folder inside the installed motet-sdk package."""
    return files("motet_sdk").joinpath("agent_skill", SKILL_NAME)


def skill_target(project: Optional[Path]) -> Path:
    """``<project>/.claude/skills/motet`` with a project, else ``~/.claude/skills/motet``."""
    root = project if project is not None else Path.home()
    return root / ".claude" / "skills" / SKILL_NAME


def _copy_tree(source: Traversable, dest: Path, prefix: str = "") -> List[str]:
    """Copy every file under ``source`` into ``dest``; return the relative paths written."""
    written: List[str] = []
    dest.mkdir(parents=True, exist_ok=True)
    for entry in sorted(source.iterdir(), key=lambda e: e.name):
        if entry.name.startswith((".", "__")):
            continue
        rel = f"{prefix}{entry.name}"
        if entry.is_dir():
            written.extend(_copy_tree(entry, dest / entry.name, f"{rel}/"))
        elif entry.is_file():
            (dest / entry.name).write_bytes(entry.read_bytes())
            written.append(rel)
    return written


def install_skill(target: Path, *, force: bool = False) -> dict:
    """Install the packaged skill at ``target``; return ``{"path", "files", "replaced"}``."""
    source = packaged_skill()
    if not source.joinpath("SKILL.md").is_file():
        raise CliError("The motet agent skill is missing from the installed motet-sdk package",
                       hint='Reinstall it: pip install --force-reinstall "motet-sdk[cli]"')
    exists = target.exists() or target.is_symlink()
    if exists and not force:
        raise CliError(f"{target} already exists", kind="input", details={"path": str(target)},
                       hint="Pass --force to replace it with the skill from this motet-sdk.")
    if exists and not target.is_dir() and not target.is_symlink():
        raise CliError(f"{target} exists and is not a folder", kind="input", details={"path": str(target)},
                       hint="Move or remove it, then run the command again.")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{SKILL_NAME}.{uuid.uuid4().hex[:12]}"
    staging.mkdir()
    try:
        written = _copy_tree(source, staging)
        if exists:
            if target.is_symlink():
                target.unlink()
            else:
                shutil.rmtree(target)
        staging.rename(target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"path": str(target), "files": written, "replaced": exists}


@setup_group.command("skill")
@click.option("--project", type=click.Path(exists=True, file_okay=False, path_type=Path),
              help="Install into DIR/.claude/skills/motet instead of ~/.claude/skills/motet")
@click.option("--force", is_flag=True, help="Replace the folder if it already exists")
@json_option()
def skill_cmd(project: Optional[Path], force: bool, as_json: bool) -> None:
    """Install the agent skill for coding agents.

    Copies the motet skill to ~/.claude/skills/motet, or DIR/.claude/skills/motet with --project.
    """
    result = install_skill(skill_target(project), force=force)
    if as_json:
        emit_json(result)
        return
    verb = "Replaced" if result["replaced"] else "Installed"
    click.echo(f"{verb} the motet agent skill at {result['path']} ({len(result['files'])} files).")


__all__ = ["install_skill", "packaged_skill", "setup_group", "skill_target"]
