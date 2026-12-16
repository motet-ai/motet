"""
Motet — filesystem Agent Skills discovery

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Scans the server's `.agents/skills` folders for agentskills-compatible
    SKILL.md files and returns them as skill records for the per-turn skill
    list. Nothing is registered: each turn's list reads the scan afresh.

    The roots come from server configuration only:
    - project: ``MOTET_PROJECT_ROOT`` (else the process's working directory)
      plus ``/.agents/skills``
    - user: the server user's ``~/.agents/skills``
    - configured: each path in ``MOTET_SKILL_PATHS``

    Discovery is off unless ``MOTET_ENABLE_FILESYSTEM_SKILLS`` is true. The
    local development stack turns it on; hosted stacks and seats leave it off
    and receive skills as bundles.

Dependencies:
    - os, pathlib, typing
    - motet.core.config.Config for the switch and the roots
    - motet.core.skills.parser and registry for SKILL.md loading and the record type

Usage:
    from motet.core.skills.filesystem import filesystem_skills

    records = filesystem_skills(Config(enable_filesystem_skills=True, project_root="/srv/project"))

Notes:
    - Filesystem skill IDs use stable synthetic namespaces: project.*, user.*,
      and configuredN.*. Bundle skills keep their bundle_id.name IDs.
    - Loading is lenient: frontmatter issues (``ParsedSkillDoc.issues``) and a
      name that differs from its folder are logged at warning and the skill
      loads. A skill the parser refuses (no description, unparseable YAML) is
      skipped with a warning, so one bad local skill does not break a turn.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

import structlog

from motet.core.config import Config, get_config
from motet.core.skills.parser import catalog_description, parse_skill_markdown
from motet.core.skills.registry import RegisteredSkill

logger = structlog.get_logger(__name__)


def _split_configured_paths(raw: Optional[str]) -> List[Path]:
    if not raw:
        return []
    paths: List[Path] = []
    for chunk in raw.replace(os.pathsep, ",").split(","):
        value = chunk.strip()
        if value:
            paths.append(Path(value).expanduser())
    return paths


def _candidate_skill_dirs(root: Path) -> Iterable[Path]:
    if not root.exists():
        return []
    if (root / "SKILL.md").is_file():
        return [root]
    if not root.is_dir():
        return []
    return [child for child in sorted(root.iterdir()) if child.is_dir() and (child / "SKILL.md").is_file()]


def _skill_record(skill_dir: Path, *, source: str, namespace: str) -> Optional[RegisteredSkill]:
    md_path = skill_dir / "SKILL.md"
    try:
        doc = parse_skill_markdown(md_path)
    except Exception as e:
        logger.warning(
            "filesystem_skill_parse_failed",
            source=source,
            path=str(md_path),
            error=str(e),
        )
        return None

    for issue in doc.issues:
        logger.warning("filesystem_skill_frontmatter_issue", source=source, path=str(md_path), issue=issue)
    if doc.name != skill_dir.name:
        logger.warning(
            "filesystem_skill_name_dir_mismatch",
            source=source,
            path=str(md_path),
            dir_name=skill_dir.name,
            name=doc.name,
        )

    return RegisteredSkill(
        skill_id=f"{namespace}.{doc.name}",
        bundle_id=namespace,
        name=doc.name,
        description=catalog_description(doc.description),
        skill_md_path=md_path,
        source=source,
    )


def _roots(cfg: Config) -> List[Tuple[str, str, Path]]:
    project = Path(cfg.project_root).expanduser() if cfg.project_root else Path.cwd()
    roots = [
        ("project", "project", project / ".agents" / "skills"),
        ("user", "user", Path.home() / ".agents" / "skills"),
    ]
    for idx, path in enumerate(_split_configured_paths(cfg.skill_paths)):
        roots.append(("configured", f"configured{idx + 1}", path))
    return roots


def filesystem_skills(config: Optional[Config] = None) -> List[RegisteredSkill]:
    """The skills in the server's `.agents/skills` roots; empty while discovery is off."""
    cfg = config or get_config()
    if not cfg.enable_filesystem_skills:
        return []

    found: List[RegisteredSkill] = []
    seen_dirs = set()
    for source, namespace, root_path in _roots(cfg):
        for skill_dir in _candidate_skill_dirs(root_path):
            resolved = skill_dir.resolve()
            if resolved in seen_dirs:
                continue
            seen_dirs.add(resolved)
            rec = _skill_record(skill_dir, source=source, namespace=namespace)
            if rec:
                found.append(rec)
    return found


__all__ = ["filesystem_skills"]
