"""
Motet SDK - Import Agent Skills folders as a skills bundle

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Skills live in git repositories and zip archives as standard Agent
    Skills folders (a ``SKILL.md`` and its files). This module turns such a
    tree into a ``skills`` bundle with the folders unchanged, plus what the
    format lacks: a manifest (name, namespace, version), ``config/exec.yaml``
    (the image stack and the network the scripts may reach) and
    ``config/source.yaml`` (where the folders came from).

    ``import_skills`` takes a directory (a clone, or an unpacked archive) and
    an optional path in it: the path itself when it holds a ``SKILL.md``,
    else every folder below it that holds one (dot folders skipped, a skill
    inside a skill not taken twice). Each folder goes to
    ``skills/<its SKILL.md name>/`` byte for byte. The frontmatter is read as
    the platform reads it (``motet_sdk.skill_frontmatter``: a byte-order
    mark, ``\\r\\n`` line ends and unquoted values holding ``: `` are
    accepted). A folder is skipped, with
    the reason, when its ``SKILL.md`` has no readable frontmatter, no valid
    ``name`` or no ``description``, has a name longer than the format's 64
    characters, when another folder already took its
    name (a folder named as its skill comes first), or when it holds a
    symbolic link or passes the size caps; the rest import. The answer holds the bundle's files and a preview: the skills,
    the skipped folders and why, each skill's license and license files, its
    scripts' ``# /// script`` packages, the programs it needs, the skills it
    links to and the links that break, and the network and stack it gets.

    ``unpack_zip`` unpacks an archive for it: no entry may leave the target
    or be a link, within ``MAX_FILES`` entries and ``MAX_BYTES`` in all.
    ``zip_source`` makes an archive an import's source (its one top folder,
    a path in it, and the source record with the archive's sha256), and
    ``parse_network`` and ``slug`` read the ``network`` and default name
    the CLI and the platform's import take, so both import alike.

    The platform's lint still runs at publish; this module only refuses what
    would make the bundle unbuildable.

Dependencies:
    - pyyaml: the SKILL.md frontmatter and the files it writes
    - motet_sdk.bundle_types: the name and namespace rules
    - motet_sdk.skill_frontmatter: the SKILL.md frontmatter and the skill name rule
    - motet_sdk.inline_script, motet_sdk.skill_links: what the preview reports

Usage:
    from motet_sdk.skills_import import import_skills, parse_network, zip_source

    result = import_skills(Path("/tmp/clone"), path="skills/pdf", name="pdf-tools",
                           source={"kind": "git", "url": url, "ref": "main", "commit": sha, "path": "skills/pdf"})
    result.files        # {"manifest.yaml": ..., "skills/pdf/SKILL.md": ..., ...}
    result.preview      # what the publish will hold, for a person to review

    folder, source, digest = zip_source(archive_bytes, Path(tmp), filename="skills.zip", path="skills")
    parse_network("hosts:api.example.com")   # {"hosts": ["api.example.com"]}

Notes:
    - Stdlib and pyyaml only, so the CLI imports on an author's machine and
      the platform imports on its deployer with the same code.
    - ``network`` is ``none`` unless the caller names ``open`` or hosts:
      imported scripts are someone else's code.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import stat
import zipfile
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from motet_sdk.bundle_types import name_problem, namespace_problem
from motet_sdk.skill_frontmatter import SKILL_NAME_MAX, SKILL_NAME_RE, read_frontmatter

MAX_FILES = 10_000
MAX_BYTES = 100 * 1024 * 1024
SKILL_FILE = "SKILL.md"
DEFAULT_VERSION = "1.0.0"
DEFAULT_STACK = "code"
SOURCE_FILE = "config/source.yaml"
# The Agent Skills format's name limit: a name is an id and a folder name, so a longer one is skipped.
# A description or compatibility past its length imports (lint warns; the catalog caps the description).
MAX_NAME = SKILL_NAME_MAX
_LICENSE_NAMES = ("license", "licence", "copying", "notice")


class ImportRefused(ValueError):
    """The import cannot make a bundle: the reason says why."""


@dataclass
class SkillsImport:
    """A skills bundle made from imported folders: its files and what a person reviews before publishing it."""

    files: Dict[str, bytes]
    preview: Dict[str, Any] = field(default_factory=dict)


def _skill_dirs(base: Path) -> List[Path]:
    if (base / SKILL_FILE).is_file():
        return [base]
    found: List[Path] = []
    for skill_md in sorted(base.rglob(SKILL_FILE)):
        folder = skill_md.parent
        rel = folder.relative_to(base).parts
        if any(part.startswith(".") for part in rel):
            continue
        if any(folder != f and f in folder.parents for f in found):
            continue  # a skill inside a skill is that skill's file
        found.append(folder)
    return found


def _read_folder(folder: Path) -> Tuple[Dict[str, bytes], str]:
    """The folder's files by relative path, or the reason it cannot be imported."""
    files: Dict[str, bytes] = {}
    total = 0
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder).as_posix()
        if ".git" in path.relative_to(folder).parts:
            continue
        if path.is_symlink():
            return {}, f"it holds a symbolic link ({rel})"
        if not path.is_file():
            continue
        total += path.stat().st_size
        if total > MAX_BYTES or len(files) >= MAX_FILES:
            return {}, f"it is larger than {MAX_BYTES // (1024 * 1024)} MB or {MAX_FILES} files"
        files[rel] = path.read_bytes()
    return files, ""


def _exec_yaml(network: Any, stack: str) -> bytes:
    config: Dict[str, Any] = {"base_image_stack": stack}
    if network in ("none", "open"):
        config["network"] = network
    elif isinstance(network, dict) and isinstance(network.get("hosts"), list):
        config["network"] = {"hosts": [str(h) for h in network["hosts"]]}
    else:
        raise ImportRefused(f"network must be none, open or {{hosts: [...]}}, not {network!r}")
    return yaml.safe_dump(config, sort_keys=False).encode("utf-8")


def parse_network(text: str) -> Any:
    """``none``, ``open`` or ``hosts:a.example.com,b.example.com`` as ``config/exec.yaml``'s ``network``.

    An empty text is ``none``; anything else raises ``ImportRefused``.
    """
    value = (text or "none").strip()
    if value in ("none", "open"):
        return value
    if value.startswith("hosts:") and value[len("hosts:"):].strip():
        return {"hosts": [h.strip() for h in value[len("hosts:"):].split(",") if h.strip()]}
    raise ImportRefused(f"network must be none, open or hosts:a.example.com,b.example.com, not {text!r}")


def slug(text: str) -> str:
    """A bundle name from a folder, archive or repository name: lower case, runs of other characters as one ``-``."""
    return re.sub(r"[^a-z0-9-]+", "-", text.strip().lower()).strip("-")


def path_in(root: Path, path: str) -> Path:
    """``root``/``path`` resolved, ``root`` for an empty path; ``ImportRefused`` when it leaves ``root``."""
    root = root.resolve()
    rel = posixpath.normpath((path or ".").strip("/")) if path else "."
    if rel.startswith("..") or posixpath.isabs(rel):
        raise ImportRefused(f"path {path!r} leaves the source")
    base = (root / rel).resolve()
    if base != root and root not in base.parents:
        raise ImportRefused(f"path {path!r} leaves the source")
    return base


def import_skills(
    root: Path,
    *,
    path: str = "",
    name: str,
    namespace: str = "",
    version: str = DEFAULT_VERSION,
    description: str = "",
    network: Any = "none",
    stack: str = DEFAULT_STACK,
    source: Optional[Dict[str, Any]] = None,
) -> SkillsImport:
    """A skills bundle from the Agent Skills folders at ``root``/``path``; raises ``ImportRefused`` with the reason."""
    from motet_sdk.inline_script import inline_scripts
    from motet_sdk.skill_links import required_programs, skill_links

    namespace = namespace or name
    for problem in (name_problem({"name": name, "type": "skills"}), namespace_problem(namespace)):
        if problem:
            raise ImportRefused(problem)
    root = root.resolve()
    base = path_in(root, path)
    if not base.is_dir():
        raise ImportRefused(f"path {path!r} is not a folder in the source")

    files: Dict[str, bytes] = {}
    skills: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    candidates = []
    for folder in _skill_dirs(base):
        content, why = _read_folder(folder)
        meta = read_frontmatter(content.get(SKILL_FILE, b"").decode("utf-8", errors="replace")) if not why else {}
        candidates.append((folder, content, why, meta, str(meta.get("name") or "").strip() if meta else ""))
    # A folder named as its skill takes the name before a copy elsewhere does.
    candidates.sort(key=lambda c: (c[0].name != c[4], c[0].relative_to(root).as_posix()))
    for folder, content, why, meta, skill_name in candidates:
        where = folder.relative_to(root).as_posix() or "."
        if not why and not meta:
            why = "its SKILL.md has no frontmatter that reads as YAML"
        elif not why and not SKILL_NAME_RE.match(skill_name):
            why = f"its SKILL.md name {skill_name!r} is not lowercase letters, digits and single hyphens"
        elif not why and not str(meta.get("description") or "").strip():
            why = "its SKILL.md has no description"
        elif not why and len(skill_name) > MAX_NAME:
            why = f"its SKILL.md name is longer than {MAX_NAME} characters (the Agent Skills limit)"
        elif not why and any(s["name"] == skill_name for s in skills):
            why = f"another folder already imports the name {skill_name!r}"
        if why:
            skipped.append({"folder": where, "reason": why})
            continue
        for rel_path, data in content.items():
            files[f"skills/{skill_name}/{rel_path}"] = data
        skills.append({
            # The folder the source names (``.``) has no name of its own here: it is not a rename.
            "name": skill_name, "folder": where, "renamed": where != "." and folder.name != skill_name,
            "description": str(meta.get("description")).strip(),
            "license": str(meta.get("license") or "").strip(),
            "license_files": [p for p in content if Path(p).name.lower().startswith(_LICENSE_NAMES)],
            "requires_bins": required_programs(meta),
        })
    if not skills:
        raise ImportRefused("no skill to import: " + ("; ".join(f"{s['folder']}: {s['reason']}" for s in skipped)
                                                      or f"no folder under {path or 'the source'} holds a SKILL.md"))

    summary = description or f"Skills imported from {(source or {}).get('url') or 'an archive'}"
    manifest = {"format_version": "1", "type": "skills", "namespace": namespace, "name": name,
                "version": str(version), "description": summary, "permissions": {}}
    files["manifest.yaml"] = yaml.safe_dump(manifest, sort_keys=False).encode("utf-8")
    files["config/exec.yaml"] = _exec_yaml(network, stack)
    if source:
        files[SOURCE_FILE] = yaml.safe_dump(dict(source), sort_keys=False).encode("utf-8")

    scripts = inline_scripts(files)
    for skill in skills:
        prefix = f"skills/{skill['name']}/"
        links, broken = skill_links(files, prefix.rstrip("/"))
        skill["links"] = links
        skill["broken_links"] = [{"file": f[len(prefix):], "target": t} for f, t in broken]
        skill["scripts"] = [{"path": s.path[len(prefix):], "dependencies": list(s.dependencies),
                             "requires_python": s.requires_python, "problems": list(s.problems)}
                            for s in scripts if s.path.startswith(prefix)]
    preview = {
        "bundle": {"name": name, "namespace": namespace, "version": str(version)},
        "skills": skills, "skipped": skipped, "source": dict(source or {}),
        "network": network, "stack": stack, "skill_count": len(skills),
        "bytes": sum(len(v) for v in files.values()),
    }
    return SkillsImport(files=files, preview=preview)


def unpack_zip(data: bytes, target: Path) -> None:
    """Unpack an archive into ``target``: no entry leaves it or is a link; within the entry and size caps."""
    target = target.resolve()
    try:
        archive = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ImportRefused(f"the archive is not a zip file ({exc})") from exc
    entries = archive.infolist()
    if len(entries) > MAX_FILES:
        raise ImportRefused(f"the archive holds more than {MAX_FILES} entries")
    if sum(e.file_size for e in entries) > MAX_BYTES:
        raise ImportRefused(f"the archive unpacks to more than {MAX_BYTES // (1024 * 1024)} MB")
    for entry in entries:
        mode = entry.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ImportRefused(f"the archive holds a link ({entry.filename})")
        dest = (target / entry.filename).resolve()
        if dest != target and target not in dest.parents:
            raise ImportRefused(f"the archive entry {entry.filename!r} leaves its folder")
        if entry.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(entry) as src:
            payload = src.read(MAX_BYTES + 1)
        if len(payload) != entry.file_size:
            raise ImportRefused(f"the archive entry {entry.filename!r} is not the size it declares")
        dest.write_bytes(payload)


def single_top_folder(root: Path) -> Path:
    """An archive's one top-level folder when it has exactly one and no files beside it (GitHub's zips do)."""
    children = [c for c in root.iterdir() if not c.name.startswith(".") and c.name != "__MACOSX"]
    return children[0] if len(children) == 1 and children[0].is_dir() else root


def zip_source(data: bytes, work: Path, *, filename: str, path: str = "") -> Tuple[Path, Dict[str, Any], str]:
    """An archive as an import's source: (the folder to import, its ``config/source.yaml`` record, its digest).

    The archive is unpacked under ``work`` (``unpack_zip``); the folder is
    its one top folder (``single_top_folder``), then ``path`` in it. The
    digest is the archive's sha256, which the record also carries with the
    file's name and the path. Raises ``ImportRefused`` with the reason.
    """
    unpack_zip(data, work / "archive")
    sub = path.strip("/")
    folder = path_in(single_top_folder(work / "archive"), sub)
    digest = hashlib.sha256(data).hexdigest()
    return folder, {"kind": "zip", "filename": filename, "archive_sha256": digest, "path": sub}, digest
