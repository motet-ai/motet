"""
Motet - Workspace file tools: read, write and edit one file beside each shell

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Six tools, one implementation, split by place the way the shells are:

    * ``core.code_file_read``, ``core.code_file_write``,
      ``core.code_file_edit`` act on this conversation's workspace, the one
      ``core.code_shell`` runs in; relative paths start at ``/scratch``.
    * ``core.skill_file_read``, ``core.skill_file_write``,
      ``core.skill_file_edit`` act on an activated skill's workspace, the
      one ``core.skill_shell`` runs in. Each needs a ``skill_id`` from the
      turn's skill list; relative paths start at the skill's folder
      ``/scratch/skills/<name>``, and the skill's files are placed there
      first where none is yet, so a new skill workspace can be read before
      anything runs.

    Read returns a window of numbered lines (``offset``, ``limit``), sized
    to fit one observation, with a footer naming the next ``offset``. An
    image (PNG, JPEG, GIF, WebP, up to 5 MiB) is shown instead: it is kept
    as the caller's artifact and staged for the model's next step
    (``staged_media``, a ``MediaPart``), the way ``core.artifact_view``
    shows one.
    Write replaces or creates a file. Edit replaces an exact string that
    must occur once (or every time, with ``replace_all``) and refuses a
    file changed since its read. Searching stays in the shell (``rg``,
    ``find``).

Dependencies:
    - motet.core.execution.workspace_exec: the kept workspace, and its file functions over the seat link
    - motet.core.tools.builtin.skill_shell: the skill's workspace (``skill_workspace``)
    - motet.core.skills.turn_skills: the turn's skill list, which the skill tools are held to
    - motet.core.tools.windowing: the observation budget a read window fits
    - motet.core.execution.output_artifacts: ``capture_outputs`` keeps an image a read shows

Usage:
    read({"path": "app.py", "offset": 1, "limit": 200})                  # core.code_file_read
    edit({"path": "app.py", "old_string": "DEBUG = True", "new_string": "DEBUG = False"})
    read({"path": "references/forms.md", "skill_id": "acme.pdf"})        # core.skill_file_read
    read({"path": "/scratch/out/slide-1.jpg", "skill_id": "acme.pptx"})  # the image, on the next step

Notes:
    - The workspace key is always derived from the call (its conversation,
      and the skill for the skill tools); the model never names one. A
      call with no conversation is refused with the cause: a fresh
      workspace ends with its call, so there is nothing to open.
    - The skill's own folder is placed again from the skill before every
      ``core.skill_shell`` call, so a change there lasts until the next one;
      files elsewhere under ``/scratch`` stay.
    - ``motet_sdk.permissions.TOOL_AREAS`` lists no area for them: they
      reach the workspace, and an image read stores its image through the
      call's artifact store, which applies a bundle's ``artifacts``
      permission to the put.
"""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Sequence, Tuple, Type

from pydantic import BaseModel, Field

from motet.core.commands.context import get_motet_context_optional
from motet.core.execution.image_stacks import CODE_STACK, pinned_image_ref
from motet.core.execution.models import ExecutionInputFile
from motet.core.execution.output_artifacts import SCRATCH_PREFIX, capture_outputs, normalize_scratch_path
from motet.core.execution.workspace_exec import (
    CONVERSATION,
    SKILL,
    Workspace,
    WorkspaceRefused,
    edit_file,
    read_file,
    read_file_lines,
    resolve_workspace,
    mark_acts_as_person,
    write_file,
)
from motet.core.execution.workspace_seat_client import LineWindow, WorkspaceFileError
from motet.core.skills.assembly import skill_workspace_folder
from motet.core.skills.turn_skills import SKILL_SHELL_TOOL, SkillRefused, turn_skills_for
from motet.core.tools.observation_media import media_part_dict
from motet.core.tools.protocol import err, ok
from motet.core.tools.windowing import WINDOW_MAX_CHARS, windowed_presentation

from ..registry import ToolRegistry
from .code_shell import CODE_SHELL_TOOL
from .shell_common import skill_files_with_links

# Images a read shows the model rather than reads as text: the formats vision models take, up to the size they take.
VIEWABLE_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
MAX_VIEW_IMAGE_BYTES = 5 << 20
DEFAULT_READ_LINES = 1000
MAX_READ_LINES = 2000
_NUMBER_WIDTH = 6  # cat -n: the line number right-aligned in six columns, then a tab


# --- parameters ---


class _Read(BaseModel):
    offset: int = Field(default=1, ge=1, description="Line to start at; 1 is the first line. The footer of a window that "
                                                     "stops before the end names the next offset.")
    limit: int = Field(default=DEFAULT_READ_LINES, ge=1, le=MAX_READ_LINES,
                       description=f"Most lines to return: 1 to {MAX_READ_LINES} (default {DEFAULT_READ_LINES}). "
                                   "A window also stops at the observation budget.")


class _Write(BaseModel):
    content: str = Field(..., description="The file's whole new text (UTF-8). Parent folders are made.")


class _Edit(BaseModel):
    old_string: str = Field(..., min_length=1, description=(
        "Exact text to replace, as the file has it, without the line numbers the read tool shows. It must occur "
        "once unless replace_all is true; include surrounding lines to make it unique."))
    new_string: str = Field(..., description="Text to put in its place (may be empty to delete it).")
    replace_all: bool = Field(default=False, description="Replace every occurrence of old_string instead of exactly one.")


def _path_field(base: str) -> Any:
    return Field(..., description=f"File path: relative to {base}, or absolute under /scratch.")


_SKILL_ID = Field(..., description="Id of the activated skill whose workspace holds the file, e.g. 'acme.pdf'.")


class CodeFileReadParams(_Read):
    """Which file in this conversation's workspace to read, and which lines."""

    path: str = _path_field("/scratch")


class CodeFileWriteParams(_Write):
    """A file to write in this conversation's workspace."""

    path: str = _path_field("/scratch")


class CodeFileEditParams(_Edit):
    """An exact text replacement in a file in this conversation's workspace."""

    path: str = _path_field("/scratch")


class SkillFileReadParams(_Read):
    """Which file in a skill's workspace to read, and which lines."""

    path: str = _path_field("the skill's folder, /scratch/skills/<name>")
    skill_id: str = _SKILL_ID


class SkillFileWriteParams(_Write):
    """A file to write in a skill's workspace."""

    path: str = _path_field("the skill's folder, /scratch/skills/<name>")
    skill_id: str = _SKILL_ID


class SkillFileEditParams(_Edit):
    """An exact text replacement in a file in a skill's workspace."""

    path: str = _path_field("the skill's folder, /scratch/skills/<name>")
    skill_id: str = _SKILL_ID


# --- places ---


@dataclass(frozen=True)
class Target:
    """Where one file call lands: the kept workspace, the folder relative paths start at, files to place first."""

    workspace: Workspace
    base: str
    files: Sequence[ExecutionInputFile] = ()


def code_target(motet: Any, params: Dict[str, Any]) -> Target:
    """This conversation's workspace, relative paths from ``/scratch``."""
    workspace = resolve_workspace(
        CONVERSATION, kept=CONVERSATION, tenant_id=getattr(motet, "tenant_id", None),
        conversation_id=getattr(motet, "conversation_id", None), command_id=getattr(motet, "command_id", None),
        image_stack=CODE_STACK, oci_image_ref=pinned_image_ref(CODE_STACK),
        principal_id=getattr(motet, "principal_id", None),
    )
    return Target(workspace, SCRATCH_PREFIX)


def skill_target(motet: Any, params: Dict[str, Any], *, refresh: bool = False) -> Target:
    """The workspace of the activated skill ``params["skill_id"]``, relative paths from its folder.

    Its files are placed where the workspace has none yet, so a new
    workspace reads as ``core.skill_shell`` would make it; ``refresh``
    places them over what is there, as ``core.skill_shell`` does before a
    command.
    """
    from .skill_shell import skill_workspace

    skill_id = str(params.get("skill_id") or "").strip()
    if not skill_id:
        raise SkillRefused("pass skill_id, the id of the activated skill whose workspace this call works in")
    rec = turn_skills_for(motet).resolve(skill_id)
    workspace, _resolution = skill_workspace(motet, rec, SKILL)
    files = skill_files_with_links(rec.files_ready().parent, rec.name)
    if not refresh:
        files = [f.model_copy(update={"if_absent": True}) for f in files]
    return Target(workspace, skill_workspace_folder(rec.name), files)


@dataclass(frozen=True)
class Place:
    """One family of file tools: its shell, the workspace in words, and how a call finds its target."""

    family: str
    shell: str
    where: str
    target: Callable[[Any, Dict[str, Any]], Target]
    params: Tuple[Type[BaseModel], Type[BaseModel], Type[BaseModel]]
    activity: Tuple[str, str, str]  # each tool's row in a client's activity rail, in OPS order

    def tool(self, op: str) -> str:
        return f"core.{self.family}_file_{op}"


CODE = Place("code", CODE_SHELL_TOOL, "this conversation's workspace", code_target,
             (CodeFileReadParams, CodeFileWriteParams, CodeFileEditParams),
             ("Reading a file in the workspace", "Writing a file in the workspace", "Editing a file in the workspace"))
SKILL_PLACE = Place("skill", SKILL_SHELL_TOOL, "an activated skill's workspace", skill_target,
                    (SkillFileReadParams, SkillFileWriteParams, SkillFileEditParams),
                    ("Reading a skill file", "Writing a skill file", "Editing a skill file"))


# --- the one implementation ---


def _numbered(window: LineWindow, text: str) -> Tuple[str, int]:
    """The window as ``cat -n`` lines, held to the observation budget; returns the text and the lines kept.

    Lines are split on newlines only, as the seat counts them.
    """
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    out: List[str] = []
    used = 0
    for i, line in enumerate(lines):
        row = f"{window.offset + i:>{_NUMBER_WIDTH}}\t{line}\n"
        if out and used + len(row) > WINDOW_MAX_CHARS:
            break
        out.append(row)
        used += len(row)
    return "".join(out), len(out)


def _decoded(window: LineWindow, path: str) -> str:
    """The window's text; a line cut mid-character loses that character only (the bytes end mid-sequence), and binary is refused."""
    try:
        text = window.content.decode("utf-8")
    except UnicodeDecodeError as exc:
        if not (window.cut and exc.reason == "unexpected end of data"):
            raise WorkspaceFileError(f"{path} is not UTF-8 text ({window.size} bytes)") from exc
        text = window.content[:exc.start].decode("utf-8")
    if "\x00" in text:
        raise WorkspaceFileError(f"{path} is binary ({window.size} bytes)")
    return text


def _view_image(place: Place, target: Target, path: str, content_type: str) -> Dict[str, Any]:
    """Keep an image as the caller's artifact and stage it for the model's next step; ``staged_media`` is lifted out."""
    motet = get_motet_context_optional()
    store = getattr(motet, "artifact_store", None)
    if store is None:
        raise WorkspaceFileError(f"showing {path} keeps it as an artifact, and this call has no artifact store")
    content = read_file(target.workspace, path, files=target.files)
    if len(content) > MAX_VIEW_IMAGE_BYTES:
        raise WorkspaceFileError(
            f"{path} is {len(content)} bytes, over the {MAX_VIEW_IMAGE_BYTES} an image can be shown at; write a smaller "
            f"copy with {place.shell} (pdftoppm -r 80, or a resize) and read that"
        )
    saved, errors = capture_outputs(store, [(path, content, None)], tool_name=place.tool("read"),
                                    conversation_id=getattr(motet, "conversation_id", None),
                                    command_id=getattr(motet, "command_id", None))
    if errors:
        raise WorkspaceFileError(f"{path} could not be kept to show it: {errors[0]['error']}")
    artifact_id = saved[0]["artifact_id"]
    return {
        "path": path, "bytes": len(content), "content_type": content_type, "artifact_id": artifact_id,
        "text": f"[{path}: {content_type}, {len(content)} bytes; the image arrives on your next step]",
        "staged_media": [media_part_dict(artifact_id, content_type)],
    }


def _read(place: Place, target: Target, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
    content_type = mimetypes.guess_type(path)[0] or ""
    if content_type in VIEWABLE_IMAGE_TYPES:
        return _view_image(place, target, path, content_type)
    p = _Read(**params)
    window = read_file_lines(target.workspace, path, offset=p.offset, limit=p.limit, max_bytes=WINDOW_MAX_CHARS,
                             files=target.files)
    text, kept = _numbered(window, _decoded(window, path))
    last = window.offset + kept - 1
    following = window.offset + kept if kept < window.lines else window.next_offset
    result: Dict[str, Any] = {
        "path": path, "offset": window.offset, "lines": kept, "total_lines": window.total_lines, "bytes": window.size,
        "next_offset": following, "truncated": following is not None,
    }
    if window.total_lines == 0:
        text = f"[{path} is empty]"
    elif kept == 0:
        text = f"[{path} has {window.total_lines} lines; offset {window.offset} is past the end]"
    elif following is not None:
        text += (f"\n[{place.tool('read')}: lines {window.offset}-{last} of {window.total_lines}; "
                 f"continue with offset={following}]")
    if window.cut:
        result["line_cut"] = True
        text += (f"\n[line {window.offset} is longer than one window and was cut; read it with "
                 f"{place.shell} (cut -c, head -c) instead]")
    result["text"] = text
    return result


def _write(place: Place, target: Target, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
    p = _Write(**params)
    content = p.content.encode("utf-8")
    write_file(target.workspace, path, content, files=target.files)
    return {"path": path, "bytes_written": len(content)}


def _edit(place: Place, target: Target, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
    p = _Edit(**params)
    found = edit_file(target.workspace, path, p.old_string, p.new_string, replace_all=p.replace_all,
                      files=target.files)
    return {"path": path, "replacements": found}


_OPS = {"read": _read, "write": _write, "edit": _edit}
OPS = tuple(_OPS)


def run_file_tool(place: Place, op: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """One file call: the kept workspace derived from the call, the path under /scratch, the op over the seat link."""
    motet = get_motet_context_optional()
    tool = place.tool(op)
    if not getattr(motet, "conversation_id", None):
        return err(f"{tool} works in {place.where}, and this call has no conversation; run {place.shell} with "
                   "workspace: fresh and output_paths instead")
    try:
        target = place.target(motet, params)
        path = normalize_scratch_path(params.get("path"), field_name="path", base=target.base)
        payload = _OPS[op](place, target, path, params)
        if op == "read":
            mark_acts_as_person(payload, target.workspace)  # the file may be one the code fetched as the person
        return ok(payload, staged_media=payload.pop("staged_media", None))
    except SkillRefused as refused:
        return err(f"Skill not available: {refused}")
    except (WorkspaceRefused, WorkspaceFileError, ValueError) as exc:
        return err(str(exc))


# --- registration ---


def _descriptions(place: Place) -> Dict[str, str]:
    where, shell = place.where, place.shell
    skill_note = (" Pass the skill_id of the activated skill; relative paths start at its folder."
                  if place is SKILL_PLACE else " Relative paths start at /scratch.")
    return {
        "read": (
            f"Read a text file in {where}, a window of numbered lines at a time, or look at an image there. Use it "
            f"to read a file before you change it, a long file the shell would cut, or to see an image you made "
            f"(a rendered page or slide, a chart). Do not use it to search: run rg or grep with {shell} instead."
            f"{skill_note} Returns up to {MAX_READ_LINES} lines as 'number<TAB>text' and, when the file goes on, a "
            "footer naming the next offset; a PNG, JPEG, GIF or WebP up to 5 MiB arrives as an image on your next "
            "step instead."
        ),
        "write": (
            f"Write a whole text file in {where}, replacing it or creating it with its folders. Use it to create a "
            f"file or rewrite one completely; to change part of a file, use {place.tool('edit')} instead."
            f"{skill_note} Returns the path and the bytes written."
        ),
        "edit": (
            f"Replace exact text in a file in {where}. Use it for a targeted change: old_string must occur exactly "
            "once (add surrounding lines until it does) unless replace_all is true, and a file changed since it was "
            f"read is refused. Do not use it for a whole new file: use {place.tool('write')} instead.{skill_note} "
            "Returns the path and the replacements made."
        ),
    }


def _tool_func(place: Place, op: str) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    def run(params: Dict[str, Any]) -> Dict[str, Any]:
        return run_file_tool(place, op, params)

    run.__name__ = f"{place.family}_file_{op}"
    return run


def register(registry: ToolRegistry) -> None:
    for place in (CODE, SKILL_PLACE):
        descriptions = _descriptions(place)
        for index, op in enumerate(OPS):
            registry.register(
                name=place.tool(op),
                description=descriptions[op],
                func=_tool_func(place, op),
                tool_schema=place.params[index],
                category="filesystem",
                keywords=["file", op, "workspace", place.family],
                presentation={
                    **(windowed_presentation() if op == "read" else {}),
                    "activity": place.activity[index],
                },
            )


__all__ = ["CODE", "OPS", "SKILL_PLACE", "Place", "Target", "code_target", "register", "run_file_tool", "skill_target"]
