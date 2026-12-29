"""
Motet - core.skill_shell: an activated skill's commands in its workspace

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The model-facing shell for activated Agent Skills. The tool runs
    ``bash -c <command>`` from the skill's folder ``/scratch/skills/<name>``
    in a workspace on the skill's bundle stack, with the skill's files
    placed there first. ``workspace: skill`` is the skill's own workspace
    for this conversation (one per conversation and skill, ``/scratch``
    kept for the conversation); ``workspace: fresh`` is a clean one made
    for this call and discarded after it. A call that names neither runs in
    the skill workspace when it has a conversation and in a fresh one when
    it has none. Input artifacts are placed under ``/scratch`` and declared
    outputs saved back as artifacts.

Dependencies:
    - motet.core.skills.turn_skills for the turn's skill list and refusals
    - motet.core.skills.assembly.bundle_exec_config for the bundle's config/exec.yaml
    - motet.core.execution.workspace_exec: the workspace a call resolves to, and the one exec route
    - motet.core.bundles.exec_approval: the skill's network policy
    - motet.core.tools.builtin.shell_common: the input, the run and the result both shells share

Usage:
    The model receives this tool only after skill activation and calls it with
    a shell command documented by the skill's SKILL.md:
    run({"command": "python3 scripts/fill.py in.pdf", "skill_id": "skills-vendor-demo.pdf",
         "input_artifacts": [{"artifact_id": "art_1", "filename": "in.pdf"}], "output_paths": ["/scratch/out.pdf"]})

Notes:
    - The model never sees host paths. Skill files and input artifacts are
      copied into validated ``/scratch`` paths; relative paths in SKILL.md
      resolve from the skill's folder.
    - ``skill_id`` must name a skill in the turn's list (rebuilt from the
      command metadata for this call's tenant and project); any other is
      refused with the cause. Without ``skill_id`` the call runs the turn's
      only skill, and refuses when the list holds none or several.
    - ``workspace: skill`` with no conversation is refused with the cause.
    - The stack is the bundle's ``base_image_stack``, else the stack its
      ``runtime_capabilities`` match, else ``MOTET_WORKSPACE_DEFAULT_IMAGE_STACK``.
      The workspace runs the bundle's pinned exec image (``exec.oci_image_ref``
      in the catalog of the version the tenant runs), else the stack's own
      pinned image.
    - Nothing is installed at run time: a skill's packages come from its
      bundle's exec image (``requirements_path``, built at publish), and a
      script with inline dependencies runs with ``uv run``.
    - The skill workspace carries its skill's network policy (its bundle
      install's, ``exec_approval.skill_network``), so the skill's calls,
      file tools and managed processes run behind it; a result names the
      hosts it refused (``network_refused``). It carries the skill's
      approved credentials too (``exec_approval.skill_credentials``, no
      value): each command and process start reads their values for that
      request. A script reaches one of the bundle's own secrets at
      ``$MOTET_UPSTREAM_<NAME>``. One that names a person's Lockbox entry
      is added by the workspace's proxy to requests for its service's
      hosts, as the call's person and at the level they allow the bundle;
      the result's ``accounts`` lines say what acts as them.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from motet.core.bundles.exec_approval import skill_credentials, skill_network
from motet.core.commands.context import get_motet_context_optional
from motet.core.execution.image_stacks import (
    default_skill_image_stack,
    pinned_image_ref,
    resolve_image_stack_for_capabilities,
)
from motet.core.execution.workspace_exec import SKILL, Workspace, WorkspaceRefused, resolve_workspace
from motet.core.skills.assembly import (
    bundle_exec_config,
    runtime_capabilities_from_config,
    skill_workspace_folder,
)
from motet.core.skills.registry import RegisteredSkill
from motet.core.skills.turn_skills import SKILL_SHELL_TOOL as _TOOL_NAME
from motet.core.skills.turn_skills import SkillRefused, turn_skills_for
from motet.core.tools.protocol import err

from ..presentation import TAIL_PRESENTATION
from ..registry import ToolRegistry
from .shell_common import (
    RESET_DESCRIPTION,
    ArtifactInput,
    parse_shell_call,
    run_argv,
    shell_argv,
    shell_observation,
    skill_files_with_links,
)


class Params(BaseModel):
    command: str = Field(
        ...,
        description=(
            "Shell command from the skill's instructions, run with bash -c from the skill's folder. "
            "No shell startup file is read: set the variables a command needs in the command."
        ),
    )
    skill_id: Optional[str] = Field(
        default=None,
        description=(
            "Id of the activated skill, e.g. 'skills-vendor-demo.pdf': the skill_id core.activate_skill returned. "
            "Pass it on every call; it may be left out only when the turn has one skill."
        ),
    )
    workspace: Optional[Literal["skill", "fresh"]] = Field(
        default=None,
        description=(
            "skill: the skill's workspace for this conversation, whose /scratch files stay for later calls. "
            "fresh: a clean workspace for this call only. Omit for skill (fresh when there is no conversation)."
        ),
    )
    input_artifacts: List[ArtifactInput] = Field(
        default_factory=list,
        description=(
            "Artifacts to place under /scratch before the command runs. Each item "
            "may provide path explicitly, or filename to default to /scratch/<filename>."
        ),
    )
    output_paths: List[str] = Field(
        default_factory=list,
        description=(
            "Files under /scratch to persist back as artifacts after successful execution. "
            "Files for the user go in /scratch/outputs instead, which keeps them and sends them with your reply."
        ),
    )
    reset: bool = Field(default=False, description=RESET_DESCRIPTION)
    timeout_seconds: Optional[int] = Field(
        default=None,
        description="Command timeout in seconds.",
    )


def _resolve_skill(params: Dict[str, Any], motet: Any) -> RegisteredSkill:
    """The turn's skill the call names, or its only skill; raises ``SkillRefused`` with the cause."""
    turn = turn_skills_for(motet)
    skill_id = str(params.get("skill_id") or "").strip()
    if skill_id:
        return turn.resolve(skill_id)
    if len(turn.skills) == 1:
        return turn.skills[0]
    raise SkillRefused(
        "pass skill_id; this turn has no skills"
        if not turn.skills
        else f"pass skill_id; this turn's skills: {', '.join(turn.ids)}"
    )


def _resolve_skill_image_stack(exec_config: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any], Optional[str]]:
    """The skill's stack from its bundle's ``config/exec.yaml``: (stack, how it was chosen, refusal)."""
    configured_stack = exec_config.get("base_image_stack")
    required = tuple(dict.fromkeys(runtime_capabilities_from_config(exec_config)))
    if isinstance(configured_stack, str) and configured_stack.strip():
        stack = configured_stack.strip()
        return stack, {"source": "config/exec.yaml:base_image_stack", "image_stack": stack,
                       "runtime_capabilities": list(required)}, None
    if required:
        resolution = resolve_image_stack_for_capabilities(required)
        payload: Dict[str, Any] = {
            "source": "config/exec.yaml:runtime_capabilities",
            "runtime_capabilities": list(required),
            "matched": resolution.matched,
            "missing_capabilities": list(resolution.missing_capabilities),
        }
        if resolution.stack is not None:
            payload["image_stack"] = resolution.stack.name
            payload["oci_image_ref"] = resolution.stack.oci_image_ref
        if not resolution.matched or resolution.stack is None:
            return None, payload, (
                "No pinned image stack satisfies runtime_capabilities "
                f"{list(required)}. Configure MOTET_IMAGE_STACK_<NAME> and "
                "MOTET_IMAGE_STACK_<NAME>_CAPABILITIES, or set base_image_stack."
            )
        return resolution.stack.name, payload, None
    stack = default_skill_image_stack()
    return stack, {"source": "default", "image_stack": stack, "runtime_capabilities": []}, None


def bundle_exec_image(tenant_id: Optional[str], bundle_id: Optional[str]) -> str:
    """The bundle's pinned exec image (``exec.oci_image_ref`` of the version ``tenant_id`` runs); "" when it has none.

    Publish pins it: the image the bundle declares, or the one built from its
    ``requirements_path``. Its packages are what the skill's scripts import.
    """
    if not tenant_id or not bundle_id:
        return ""
    from motet.core.bundles.installed_commands import installed_bundle_catalog

    exec_meta = (installed_bundle_catalog(None, tenant_id, bundle_id) or {}).get("exec")
    ref = exec_meta.get("oci_image_ref") if isinstance(exec_meta, dict) else None
    return ref.strip() if isinstance(ref, str) else ""


def skill_workspace(
    motet: Any, rec: RegisteredSkill, choice: Optional[str], exec_config: Optional[Dict[str, Any]] = None,
) -> Tuple[Workspace, Dict[str, Any]]:
    """The workspace a call for ``rec`` runs in (``choice``: skill or fresh), and how its stack was chosen.

    Raises ``WorkspaceRefused`` with the cause: no pinned stack for the
    bundle, or a kind the call cannot have.
    """
    config = bundle_exec_config(rec) if exec_config is None else exec_config
    image_stack, runtime_resolution, runtime_error = _resolve_skill_image_stack(config)
    if image_stack is None:
        raise WorkspaceRefused(str(runtime_error))
    bundle_image = bundle_exec_image(motet.tenant_id, rec.bundle_id)
    if bundle_image:
        runtime_resolution = {**runtime_resolution, "oci_image_ref": bundle_image, "image": "bundle"}
    workspace = resolve_workspace(
        choice, kept=SKILL, tenant_id=motet.tenant_id, conversation_id=motet.conversation_id,
        command_id=motet.command_id, image_stack=image_stack,
        oci_image_ref=bundle_image or pinned_image_ref(image_stack), bundle_id=rec.bundle_id or "",
        skill_name=rec.name, network=skill_network(motet.tenant_id, rec).as_dict(),
        credentials=skill_credentials(motet.tenant_id, rec), bundle_version=rec.bundle_version or "",
    )
    return workspace, runtime_resolution


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    motet = get_motet_context_optional()
    if motet is None:
        return err("core.skill_shell needs a Motet command context")
    try:
        command, call = parse_shell_call(params)
    except ValueError as exc:
        return err(str(exc))
    try:
        rec = _resolve_skill(params, motet)
    except SkillRefused as refused:
        return err(f"Skill not available: {refused}")

    exec_config = bundle_exec_config(rec)
    try:
        workspace, runtime_resolution = skill_workspace(motet, rec, params.get("workspace"), exec_config)
    except WorkspaceRefused as exc:
        return err(str(exc))

    out = run_argv(
        motet, workspace, shell_argv(command), call, tool_name=_TOOL_NAME, cwd=skill_workspace_folder(rec.name),
        files=skill_files_with_links(rec.files_ready().parent, rec.name), artifact_metadata={"skill_id": rec.skill_id, "bundle_id": rec.bundle_id},
    )
    if isinstance(out.get("result"), dict):  # ahead of the shell's fields: its result is clipped from the head
        out["result"] = {"skill_id": rec.skill_id, "runtime_resolution": runtime_resolution, **out["result"]}
    return out


def register(registry: ToolRegistry) -> None:
    registry.register(
        name=_TOOL_NAME,
        description=(
            "Run a command from an activated skill's instructions in that skill's workspace: bash -c from the "
            "skill's folder, /scratch/skills/<name>, with the skill's files in place. Use it after core.activate_skill "
            "loads the skill, and pass that skill's skill_id. Do not use it for your own code: use core.code_shell "
            "instead. /scratch stays for the "
            "conversation; workspace: \"fresh\" gives a clean one for one call, and reset: true empties the skill's "
            "workspace first. Bring the user's files in with input_artifacts. Write files for the user into "
            "/scratch/outputs: each file a call writes there is kept and goes to the user with your reply; "
            "output_paths keeps other files without sending them. To read, write or edit one file there, or to look "
            "at an image the command made, use core.skill_file_read, core.skill_file_write or core.skill_file_edit "
            "instead. A process this call leaves running ends with the call: start a server the skill keeps running "
            "with core.skill_process instead, and a command that may take over 5 minutes, since a call is stopped then. "
            "Only while other agents use this skill too (your task says so, or a sub-agent you started has not "
            "finished), start any command that may take over 30 seconds with core.skill_process: the workspace runs "
            "one shell command at a time, so theirs would wait for yours. "
            "Returns process_status, returncode, stdout/stderr, any output artifacts, and unkept_files: "
            "files the command wrote elsewhere, which the user cannot open. Check process_status and returncode "
            "after each call."
        ),
        func=run,
        tool_schema=Params,
        category="shell",
        presentation={**TAIL_PRESENTATION, "activity": "Running a skill command"},  # the verdict comes last
        keywords=["skill", "workspace", "shell", "bash", "artifact"],
        observation_formatter=shell_observation("skill_shell"),
    )


__all__ = ["register", "run", "skill_workspace"]
