"""
Motet — skill turn assembly

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Builds the skill catalog message from the turn's skill list (the whole
    list, or past the cut-off a one-line pointer to ``core.tools_search``),
    loads the
    turn's active skills (carried from earlier turns, plus the ones the user
    names with ``/name`` or ``$name``) as protected system messages, and
    builds the activation text and payload ``core.activate_skill`` returns.

Dependencies:
    - hashlib, re, structlog, typing
    - motet.core.types.Message, SkillRef
    - motet.core.skills.parser, motet.core.skills.registry
    - motet.core.skills.turn_skills: the per-turn skill list every function here reads

Usage:
    from motet.core.skills.assembly import active_skills_for_turn, build_skill_catalog_for_turn

    messages, refs = build_skill_catalog_for_turn(turn_skills)
    skill_messages, skill_refs = active_skills_for_turn(user_text, turn_skills, carried_ids=["acme.pdf"])

Notes:
    - Only ``/name`` and ``$name`` activate a skill from the user's message; a
      skill named in prose is left to the model, which has the catalog.
    - Activation text carries the SKILL.md body, the frontmatter
      ``compatibility`` when present, and the skill's resource listing.
      ``allowed-tools`` is not shown to the model.
    - Activation messages and payloads carry ``content_kind: agent_skill``.
    - The catalog reads names and descriptions only; activation and the
      bundle's ``config/exec.yaml`` read the skill's files through
      ``RegisteredSkill.files_ready()``, which fetches a skills bundle's
      files the first time on a worker that registered it from its catalog.
    - A discovery-mode agent with more than ``Config.skill_catalog_max_listed``
      skills gets the one-line note instead of the catalog
      (``TurnSkills.catalog_listed``); ``core.tools_search``, which every turn
      offers, ranks the turn's skills, and ``/name`` and ``$name`` still load a
      skill directly.
"""

from __future__ import annotations

import hashlib
import re
from html import escape
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import structlog

from motet.core.skills.parser import ParsedSkillDoc, parse_skill_markdown
from motet.core.skills.registry import RegisteredSkill
from motet.core.skills.turn_skills import ACTIVATE_SKILL_TOOL as _ACTIVATE_SKILL_TOOL
from motet.core.skills.turn_skills import SKILL_SHELL_TOOL as _SKILL_SHELL_TOOL
from motet.core.skills.turn_skills import TurnSkills
from motet.core.types import AGENT_SKILL_CATALOG_CONTENT_KIND, AGENT_SKILL_CONTENT_KIND, Message, SkillRef

logger = structlog.get_logger(__name__)

_FAIL_FAST_SHELL_PRELUDE = "set -euo pipefail"


def _skill_ref_for_record(rec: RegisteredSkill) -> SkillRef:
    return SkillRef(
        skill_id=rec.skill_id,
        name=rec.name,
        bundle_id=rec.bundle_id,
        bundle_version=rec.bundle_version,
        source=rec.source,
    )


_TOOLS_SEARCH_TOOL = "core.tools_search"


def build_skill_catalog_for_turn(turn: TurnSkills) -> Tuple[List[Message], List[SkillRef]]:
    """Build a compact Agent Skills catalog of the turn's list without loading full SKILL.md bodies.

    Past the cut-off (``TurnSkills.catalog_listed`` false) the catalog is one
    line pointing at ``core.tools_search`` and lists no skills.
    """
    visible = list(turn.skills)
    if not visible:
        return [], []
    if not turn.catalog_listed:
        note = (
            f"{len(visible)} Agent Skills are available: find one for a task with `{_TOOLS_SEARCH_TOOL}` "
            f"(skills come back with type `skill`), then load it with `{_ACTIVATE_SKILL_TOOL}` before proceeding."
        )
        return [
            Message(
                role="system",
                content=note,
                metadata={
                    "content_kind": AGENT_SKILL_CATALOG_CONTENT_KIND,
                    "skill_ids": [],
                    "activation_tool": _ACTIVATE_SKILL_TOOL,
                },
            )
        ], []

    lines = [
        "# Available Agent Skills",
        "",
        "The following skills provide specialized instructions for matching tasks.",
        f"When a task matches a skill description, call `{_ACTIVATE_SKILL_TOOL}` with the skill's `name` before proceeding.",
        "Do not assume the full workflow until the skill has been activated.",
        "",
        "<available_skills>",
    ]
    for rec in visible:
        lines.extend(
            [
                "  <skill>",
                f"    <name>{rec.name}</name>",
                f"    <skill_id>{rec.skill_id}</skill_id>",
                f"    <description>{rec.description}</description>",
                f"    <source>{rec.source}</source>",
                "  </skill>",
            ]
        )
    lines.append("</available_skills>")
    refs = [_skill_ref_for_record(rec) for rec in visible]
    return [
        Message(
            role="system",
            content="\n".join(lines),
            metadata={
                "content_kind": AGENT_SKILL_CATALOG_CONTENT_KIND,
                "skill_ids": [rec.skill_id for rec in visible],
                "activation_tool": _ACTIVATE_SKILL_TOOL,
            },
        )
    ], refs


def skill_workspace_folder(name: str) -> str:
    """Where a skill's files sit in its workspace, and where ``core.skill_shell`` commands start."""
    return f"/scratch/skills/{name}"


def is_hidden_runtime_resource(path: str) -> bool:
    """A Python cache file under a skill folder: never listed, never placed in a workspace."""
    parts = path.split("/")
    return "__pycache__" in parts or path.endswith((".pyc", ".pyo"))


def _safe_resource_paths(skill_dir: Path, *, limit: int = 50) -> List[str]:
    resources: List[str] = []
    try:
        for path in sorted(skill_dir.rglob("*")):
            if not path.is_file() or path.name == "SKILL.md":
                continue
            try:
                rel = path.relative_to(skill_dir).as_posix()
            except ValueError:
                continue
            if is_hidden_runtime_resource(rel):
                continue
            resources.append(rel)
            if len(resources) >= limit:
                break
    except OSError as e:
        logger.warning("skill_resource_listing_failed", skill_dir=str(skill_dir), error=str(e))
    return resources


def _categorized_resource_paths(resources: Sequence[str]) -> Dict[str, List[str]]:
    """Group Agent Skill resources by the public directory conventions."""
    groups: Dict[str, List[str]] = {
        "scripts": [],
        "references": [],
        "assets": [],
        "other": [],
    }
    for path in resources:
        top = path.split("/", 1)[0]
        if top in {"scripts", "references", "assets"}:
            groups[top].append(path)
        else:
            groups["other"].append(path)
    return groups


def _resource_groups_block(resource_groups: Dict[str, List[str]]) -> str:
    lines: List[str] = []
    for group_name in ("scripts", "references", "assets", "other"):
        paths = resource_groups.get(group_name) or []
        if not paths:
            continue
        lines.append(f"  <{group_name}>")
        lines.extend(f"    <file>{escape(path)}</file>" for path in paths)
        lines.append(f"  </{group_name}>")
    if not lines:
        return ""
    return "\n<skill_resource_groups>\n" + "\n".join(lines) + "\n</skill_resource_groups>"


def skill_bundle_root(rec: RegisteredSkill) -> Optional[Path]:
    """The bundle folder holding a bundle skill's ``skills/<name>/`` (its files fetched first); None for any other skill."""
    skills_dir = rec.files_ready().parent.parent
    if rec.source != "bundle" or skills_dir.name != "skills":
        return None
    return skills_dir.parent


def bundle_exec_config(rec: RegisteredSkill) -> Dict[str, Any]:
    """The skill's bundle ``config/exec.yaml``; empty for a non-bundle skill, a bundle without one, or a bad file."""
    bundle_root = skill_bundle_root(rec)
    if bundle_root is None:
        return {}
    for filename in ("exec.yaml", "exec.yml"):
        path = bundle_root / "config" / filename
        if not path.is_file():
            continue
        try:
            import yaml  # type: ignore[import]

            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception as e:
            logger.warning("skill_exec_config_unreadable", skill_id=rec.skill_id, path=str(path), error=str(e))
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def runtime_capabilities_from_config(exec_config: Dict[str, object]) -> List[str]:
    raw = exec_config.get("runtime_capabilities")
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append(item.strip().lower().replace("_", "-"))
    return out


def linked_skill_folders(skill_dir: Path) -> List[Path]:
    """The sibling skill folders this skill links to by relative path, transitively (at most 16).

    Read from the skill's own text files and each sibling's
    (``motet_sdk.skill_links``): a ``../<sibling>/...`` link to a folder
    beside this one that holds a ``SKILL.md``. The workspace places them
    beside the skill, so a published set's relative paths work as written.
    """
    from motet_sdk.skill_links import MAX_LINKED, TEXT_SUFFIXES, skill_links

    root = skill_dir.parent

    def _direct(folder: Path) -> List[str]:
        files: Dict[str, bytes] = {}
        for path in folder.rglob("*"):
            if path.is_file() and not path.is_symlink() and path.name.lower().endswith(TEXT_SUFFIXES):
                try:
                    files[f"skills/{folder.name}/{path.relative_to(folder).as_posix()}"] = path.read_bytes()
                except OSError:
                    continue
        names, _broken = skill_links(_SiblingView(root, files), f"skills/{folder.name}")
        return [str(name) for name in names]

    out: List[Path] = []
    queue = _direct(skill_dir)
    while queue and len(out) < MAX_LINKED:
        name = queue.pop(0)
        sibling = root / name
        if sibling == skill_dir or sibling in out or not (sibling / "SKILL.md").is_file():
            continue
        out.append(sibling)
        queue.extend(_direct(sibling))
    return out


class _SiblingView(dict):  # type: ignore[type-arg]
    """A skill's text files, answering ``skills/<name>/SKILL.md in view`` for any sibling on disk."""

    def __init__(self, root: Path, files: Dict[str, bytes]) -> None:
        super().__init__(files)
        self._root = root

    def __contains__(self, key: object) -> bool:
        if super().__contains__(key):
            return True
        parts = str(key).split("/")
        return len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md" and (self._root / parts[1] / "SKILL.md").is_file()


def uv_run_scripts(skill_dir: Path) -> List[str]:
    """The skill's scripts that declare packages in a ``# /// script`` block (PEP 723), relative to its folder.

    Publish resolved their packages into the exec image; ``uv run`` installs
    them from there, so these are the scripts to run with ``uv run``.
    """
    from motet_sdk.inline_script import is_script, read_block

    out: List[str] = []
    for path in sorted(p for p in skill_dir.rglob("*") if p.is_file() and not p.is_symlink()):
        rel = path.relative_to(skill_dir).as_posix()
        if is_hidden_runtime_resource(rel):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if is_script(rel, data) and read_block(rel, data.decode("utf-8", errors="replace")) is not None:
            out.append(rel)
    return out


def _activation_text(
    rec: RegisteredSkill,
    doc: ParsedSkillDoc,
    *,
    resources: Sequence[str],
    resource_groups: Dict[str, List[str]],
    runtime_capabilities: Sequence[str],
    uv_scripts: Sequence[str] = (),
    linked: Sequence[str] = (),
) -> str:
    """The ``<skill_content>`` block the model reads for one activated skill."""
    material = doc.body.strip() or doc.description
    resource_lines = "\n".join(f"  <file>{path}</file>" for path in resources)
    resources_block = f"\n<skill_resources>\n{resource_lines}\n</skill_resources>" if resources else ""
    resource_groups_block = _resource_groups_block(resource_groups)
    compatibility_block = (
        f"\n<compatibility>{escape(doc.compatibility)}</compatibility>" if doc.compatibility else ""
    )
    runtime_block = (
        "\n  <runtime_capabilities>"
        + "".join(f"<capability>{escape(cap)}</capability>" for cap in runtime_capabilities)
        + "</runtime_capabilities>"
        if runtime_capabilities
        else ""
    )
    uv_block = (
        "\n  <uv_run_scripts>"
        + "".join(f"<script>{escape(s)}</script>" for s in uv_scripts)
        + "</uv_run_scripts>\n"
        f"  <uv_run_note>Run these with `uv run <script>` (for example `uv run {escape(uv_scripts[0])}`): each "
        "declares its packages in a '# /// script' block, and uv installs them from the skill's image with no "
        "download. Plain python3 does not see them.</uv_run_note>"
        if uv_scripts
        else ""
    )
    linked_block = (
        "\n  <linked_skills>"
        + "".join(f"<skill>{escape(name)}</skill>" for name in linked)
        + "</linked_skills>\n"
        "  <linked_skills_note>This skill reads these sibling skills by relative path (../<name>/...); their "
        "folders are placed beside it in the workspace. Their instructions are not loaded: read a sibling's "
        "SKILL.md when this skill says to.</linked_skills_note>"
        if linked
        else ""
    )
    execution_block = (
        "\n<skill_execution>\n"
        f"  <tool>{_SKILL_SHELL_TOOL}</tool>\n"
        f"  <skill_id>{rec.skill_id}</skill_id>\n"
        f"  <working_directory>{skill_workspace_folder(rec.name)}</working_directory>\n"
        f"  <skill_directory>{skill_workspace_folder(rec.name)}</skill_directory>\n"
        f"{runtime_block}{uv_block}{linked_block}\n"
        f"  <notes>Run the commands this skill documents with {_SKILL_SHELL_TOOL} and skill_id {rec.skill_id}. "
        "Commands start in the skill's folder, so its relative paths (scripts/..., references/...) work as written. "
        "Your own code that is not this skill's goes in core.code_shell. "
        "To read, write or edit one file in this skill's workspace, use core.skill_file_read, core.skill_file_write "
        f"or core.skill_file_edit with skill_id {rec.skill_id}; relative paths start in the skill's folder. "
        "core.skill_file_read on a PNG, JPEG, GIF or WebP shows you the image, so you can check what you rendered. "
        "Materialize user files with input_artifacts. Write the files the user should get into /scratch/outputs: "
        "each file a call writes there is kept and goes to the user with your reply. output_paths keeps other "
        "files without sending them. "
        "When a document attachment has both an extracted-text artifact and a source_artifact_id, "
        "pass the source_artifact_id to input_artifacts for binary file operations. "
        "After each call, inspect process_status and returncode; "
        "if process_status is failed, use stdout/stderr to correct the command or script arguments. "
        f"When running more than one shell step, begin with `{_FAIL_FAST_SHELL_PRELUDE}` so earlier failures "
        "are reflected in process_status.</notes>\n"
        "</skill_execution>"
    )
    return (
        f"<skill_content name=\"{doc.name}\" skill_id=\"{rec.skill_id}\">\n"
        f"# Skill: {doc.name}\n\n"
        f"{doc.description}\n"
        f"{compatibility_block}\n"
        f"{material}\n\n"
        f"Skill directory: {skill_workspace_folder(rec.name)}\n"
        f"Relative paths in this skill are relative to the skill directory, where {_SKILL_SHELL_TOOL} commands start."
        f"{resources_block}\n"
        f"{resource_groups_block}\n"
        f"{execution_block}\n"
        "</skill_content>"
    )


def activate_skill_record(rec: RegisteredSkill) -> Tuple[Message, SkillRef, Dict[str, object]]:
    """Load one full skill body and wrap it for model context or tool results."""
    skill_md = rec.files_ready()
    doc = parse_skill_markdown(skill_md)
    skill_dir = str(skill_md.parent)
    resources = _safe_resource_paths(skill_md.parent)
    resource_groups = _categorized_resource_paths(resources)
    exec_config = bundle_exec_config(rec)
    runtime_capabilities = runtime_capabilities_from_config(exec_config)
    uv_scripts = uv_run_scripts(skill_md.parent)
    linked = [folder.name for folder in linked_skill_folders(skill_md.parent)]
    full_text = _activation_text(
        rec,
        doc,
        resources=resources,
        resource_groups=resource_groups,
        runtime_capabilities=runtime_capabilities,
        uv_scripts=uv_scripts,
        linked=linked,
    )
    fp = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
    ref = _skill_ref_for_record(rec)
    ref.content_fingerprint = fp
    message = Message(
        role="system",
        content=full_text,
        metadata={
            "skill_id": rec.skill_id,
            "source": rec.source,
            "content_kind": AGENT_SKILL_CONTENT_KIND,
            "skill_directory": skill_dir,
        },
    )
    execution_payload: Dict[str, object] = {
        "tool": _SKILL_SHELL_TOOL,
        "skill_id": rec.skill_id,
        "workspace": "skill",
        "working_directory": skill_workspace_folder(rec.name),
        "skill_directory": skill_workspace_folder(rec.name),
        "input_artifacts_param": "input_artifacts",
        "output_paths_param": "output_paths",
        "outputs_dir": "/scratch/outputs",
        "result_contract": {
            "process_status": "succeeded | failed | timed_out",
            "returncode": "process exit code; 0 means the command succeeded",
            "output_artifacts": (
                "files kept as artifacts: those under /scratch/outputs (sent to the user with your reply) and the "
                "declared output_paths, with previews for text-like files"
            ),
            "unkept_files": "files the command wrote elsewhere, which the user cannot open",
        },
        "fail_fast_shell_prelude": _FAIL_FAST_SHELL_PRELUDE,
        "guidance": (
            f"Pass skill_id {rec.skill_id} on every {_SKILL_SHELL_TOOL} and skill file tool call. "
            "Commands start in skill_directory, so run scripts by their relative path (for example "
            "python3 scripts/name.py), materialize user files with input_artifacts, "
            "and write the files the user should get into /scratch/outputs. For multi-step commands, start with "
            f"`{_FAIL_FAST_SHELL_PRELUDE}` so setup or validation failures make process_status fail. "
            "If a script invocation fails, "
            "use stdout/stderr to adjust arguments and retry. The skill's image has its packages: "
            "do not pip-install them; a script that declares inline dependencies runs with uv run, "
            "which installs them from the image with no download."
        ),
    }
    if uv_scripts:
        execution_payload["uv_run_scripts"] = list(uv_scripts)
    if linked:
        execution_payload["linked_skills"] = list(linked)
    if runtime_capabilities:
        execution_payload["runtime_capabilities"] = runtime_capabilities
    base_image_stack = exec_config.get("base_image_stack")
    if isinstance(base_image_stack, str) and base_image_stack.strip():
        execution_payload["base_image_stack"] = base_image_stack.strip()

    payload: Dict[str, object] = {
        "content_kind": AGENT_SKILL_CONTENT_KIND,
        "skill_id": rec.skill_id,
        "name": rec.name,
        "description": rec.description,
        "source": rec.source,
        "skill_directory": skill_dir,
        "execution": execution_payload,
        "content": full_text,
        "resources": resources,
        "resource_groups": resource_groups,
        "content_fingerprint": fp,
    }
    if doc.compatibility:
        payload["compatibility"] = doc.compatibility
    return message, ref, payload


def detect_explicit_skill_activations(
    user_text: str,
    candidates: Sequence[RegisteredSkill],
    *,
    max_skills: int = 3,
) -> List[RegisteredSkill]:
    """The skills the user names with ``/name`` or ``$name`` (a skill's name or id), at most ``max_skills``."""
    lower = (user_text or "").lower()
    if not lower.strip():
        return []

    matched: List[RegisteredSkill] = []
    for rec in candidates:
        for name in {rec.name.lower(), rec.skill_id.lower()}:
            if re.search(rf"(?<!\w)[/$]{re.escape(name)}(?![\w-])", lower):
                matched.append(rec)
                break
    return matched[: max(1, int(max_skills or 1))]


def active_skills_for_turn(
    user_message: str,
    turn: TurnSkills,
    *,
    carried_ids: Sequence[str] = (),
    max_skills: int = 3,
) -> Tuple[List[Message], List[SkillRef]]:
    """The turn's active skills as ``agent_skill`` system messages, one per skill.

    Active means carried from earlier turns (``carried_ids`` still in the
    turn's list, in activation order), then the skills the user names this
    turn that are not already active. A skill whose SKILL.md no longer loads
    is logged and left out. The refs' ids are the conversation's active
    skills after this turn's start.
    """
    by_id = {rec.skill_id: rec for rec in turn.skills}
    selected = [by_id[sid] for sid in dict.fromkeys(carried_ids) if sid in by_id]
    for rec in detect_explicit_skill_activations(user_message, turn.skills, max_skills=max_skills):
        if rec not in selected:
            selected.append(rec)
    messages: List[Message] = []
    refs: List[SkillRef] = []
    for rec in selected:
        try:
            message, ref, _payload = activate_skill_record(rec)
        except Exception as e:
            logger.warning(
                "activate_turn_skill_failed",
                skill_id=rec.skill_id,
                path=str(rec.skill_md_path),
                error=str(e),
            )
            continue
        messages.append(message)
        refs.append(ref)
    return messages, refs
