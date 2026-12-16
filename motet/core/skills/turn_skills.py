"""
Motet — the per-turn skill list

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    The skills one agent turn may use, built once per turn and read by every
    skill surface: the catalog the model sees, explicit activation from the
    user's message, ``core.activate_skill``, ``core.skill_shell``, the
    skill file tools (``core.skill_file_read`` / ``_write`` / ``_edit``),
    ``core.skill_process`` and the tool schemas the loop offers. An active
    skill brings its shell, its file tools and its process tool into the
    turn together (``SKILL_WORKSPACE_TOOLS``).

    A turn's list is the agent's selection (``skill_ids`` and ``skill_mode``)
    over the skills installed for the turn's tenant and project: bundle skills
    from the worker's ``SkillRegistry`` whose install targeting allows the
    tenant and project, plus filesystem skills where the server enables them.
    Building the list never changes the registry.

    The prompt lists the whole catalog for an allowlisted agent, and for a
    discovery-mode agent up to ``Config.skill_catalog_max_listed`` skills.
    ``build_turn_skills`` decides that once (``TurnSkills.catalog_listed``)
    and the turn stamps it under ``TURN_SKILL_CATALOG_LISTED_KEY``. Past the
    cut-off the model finds skills through ``core.tools_search``, which
    returns only skills in this list, and ``core.activate_skill``'s ``name``
    is not an enum.

    The turn stamps the list's skill ids into its command metadata under
    ``TURN_SKILL_IDS_KEY``. The loop copies ``TURN_SKILL_CONTEXT_KEYS`` onto
    each tool call it makes, so a skill
    tool on any worker rebuilds the same list from the ids and re-checks each
    skill against the tool call's own tenant and project.

Dependencies:
    - motet.core.skills.registry: bundle skills loaded on this worker
    - motet.core.skills.filesystem: server-configured ``.agents/skills`` roots
    - motet.core.bundles.registry_views.targeting_allows: the install scope check

Usage:
    from motet.core.skills.turn_skills import TURN_SKILL_IDS_KEY, build_turn_skills, turn_skills_for

    turn = build_turn_skills(agent.skill_ids, discovery_mode=True, tenant_id="acme", project_id="sales")
    motet.metadata[TURN_SKILL_IDS_KEY] = list(turn.ids)
    motet.metadata[TURN_SKILL_CATALOG_LISTED_KEY] = turn.catalog_listed

    # inside a skill tool
    rec = turn_skills_for(motet).resolve("pdf")  # raises SkillRefused with the cause
    if rec.skill_id in stamped_active_skill_ids(motet.metadata):
        ...  # already in context

Notes:
    - The list holds one skill per name. When two candidates share a name the
      source order project, configured, user, bundle picks the one listed.
    - A turn with no list (no metadata key, or an empty one) offers no
      skill tool, and each refuses every call. When that leaves a declared
      tool list empty (a sub-agent whose only tools were skill tools), the
      loop runs without tools; ``offered_skill_tools`` logs
      ``skill_tools_withheld_no_turn_skills`` at warning so it is not silent.
    - The conversation's active skills ride the same metadata under
      ``ACTIVE_SKILL_IDS_KEY``: the turn hook stamps the ids carried from the
      previous turn, and the loop adds each skill ``core.activate_skill``
      loads, so a repeat activation answers "already active". Finalize
      stores the ids on the turn's transcript assistant message under the
      same key (``active_skills_transcript_metadata``); the next turn's hook
      reads them from the root turn tail.
    - A suspended turn's checkpoint keeps these keys
      (``skill_checkpoint_fields``), and ``resume_turn`` stamps them back,
      because a resume re-enters the loop without the turn hooks.
    - Skill names are frontmatter slugs and never contain a dot, so a skill id
      ``{namespace}.{name}`` ends in its name.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence, Tuple, TypedDict

import structlog

from motet.core.config import Config, get_config
from motet.core.skills.filesystem import filesystem_skills
from motet.core.skills.registry import RegisteredSkill, get_skill_registry

logger = structlog.get_logger(__name__)

TURN_SKILL_IDS_KEY = "turn_skill_ids"
TURN_SKILL_CATALOG_LISTED_KEY = "turn_skill_catalog_listed"
ACTIVE_SKILL_IDS_KEY = "active_skill_ids"
# The command metadata keys the turn's own tool calls carry (the loop copies them onto each call).
TURN_SKILL_CONTEXT_KEYS = (TURN_SKILL_IDS_KEY, TURN_SKILL_CATALOG_LISTED_KEY, ACTIVE_SKILL_IDS_KEY)
ACTIVATE_SKILL_TOOL = "core.activate_skill"
SKILL_SHELL_TOOL = "core.skill_shell"
SKILL_FILE_TOOLS = ("core.skill_file_read", "core.skill_file_write", "core.skill_file_edit")
SKILL_PROCESS_TOOL = "core.skill_process"
# What an active skill brings into the turn: its shell, its file tools and its process tool.
SKILL_WORKSPACE_TOOLS = (SKILL_SHELL_TOOL, *SKILL_FILE_TOOLS, SKILL_PROCESS_TOOL)
SKILL_TOOLS = (ACTIVATE_SKILL_TOOL, *SKILL_WORKSPACE_TOOLS)

_SOURCE_PRIORITY = {"project": 0, "configured": 1, "user": 2, "bundle": 3}


class SkillRefused(LookupError):
    """A skill tool named a skill outside the turn's list; the message is the cause."""


def skill_name_of(skill_id: str) -> str:
    """The name a skill id ends in."""
    return str(skill_id).rsplit(".", 1)[-1]


def _source_priority(rec: RegisteredSkill) -> int:
    return _SOURCE_PRIORITY.get(str(rec.source or "").strip().lower(), 50)


def _installed_for(rec: RegisteredSkill, tenant_id: Optional[str], project_id: Optional[str]) -> bool:
    from motet.core.bundles.registry_views import targeting_allows

    return targeting_allows(rec.targeting, tenant_id=tenant_id, project_id=project_id)


def _matches(records: Iterable[RegisteredSkill], wanted: str) -> List[RegisteredSkill]:
    """Records whose id or name is ``wanted``, ids first (names compare case-insensitively)."""
    pool = list(records)
    exact = [rec for rec in pool if rec.skill_id == wanted]
    if exact:
        return exact
    lowered = wanted.lower()
    return [rec for rec in pool if rec.name.lower() == lowered or rec.skill_id.lower() == lowered]


def _one_per_name(candidates: Iterable[RegisteredSkill]) -> List[RegisteredSkill]:
    by_name: Dict[str, RegisteredSkill] = {}
    for rec in candidates:
        key = rec.name.strip().lower()
        held = by_name.get(key)
        if held is None or (_source_priority(rec), rec.skill_id) < (_source_priority(held), held.skill_id):
            by_name[key] = rec
    return sorted(by_name.values(), key=lambda r: (_source_priority(r), r.name, r.skill_id))


@dataclass(frozen=True)
class TurnSkills:
    """The skills one turn may use, and the tenant and project it was built for."""

    skills: Tuple[RegisteredSkill, ...] = ()
    tenant_id: Optional[str] = None
    project_id: Optional[str] = None
    # Whether the prompt lists the whole catalog (else one line points at core.tools_search).
    catalog_listed: bool = True

    @property
    def ids(self) -> Tuple[str, ...]:
        return tuple(rec.skill_id for rec in self.skills)

    @property
    def names(self) -> Tuple[str, ...]:
        return tuple(rec.name for rec in self.skills)

    def resolve(self, wanted: Optional[str]) -> RegisteredSkill:
        """The listed skill whose id or name is ``wanted``; raises ``SkillRefused`` with the cause."""
        wanted = str(wanted or "").strip()
        if not wanted:
            raise SkillRefused("a skill name is required")
        found = _matches(self.skills, wanted)
        if found:
            return found[0]
        raise SkillRefused(self._refusal(wanted))

    def _refusal(self, wanted: str) -> str:
        known = _matches(get_skill_registry().list_all(), wanted)
        if known and not any(_installed_for(rec, self.tenant_id, self.project_id) for rec in known):
            cause = f"skill '{wanted}' is not installed for this tenant or project"
        elif known:
            cause = f"skill '{wanted}' is not in this agent's skill catalog"
        else:
            cause = f"no skill '{wanted}' is installed"
        listed = ", ".join(self.names)
        return f"{cause}; this turn's skills: {listed}" if listed else f"{cause}; this turn has no skills"


def build_turn_skills(
    skill_ids: Optional[Sequence[str]],
    *,
    discovery_mode: bool = False,
    tenant_id: Optional[str],
    project_id: Optional[str],
    config: Optional[Config] = None,
) -> TurnSkills:
    """The turn's list: ``skill_ids`` (or, in discovery mode with none, every skill) installed for the scope.

    The catalog is listed for an allowlist, and for every installed skill up
    to ``Config.skill_catalog_max_listed`` of them.
    """
    allow = {str(s).strip() for s in (skill_ids or []) if str(s).strip()}
    if not allow and not discovery_mode:
        return TurnSkills(tenant_id=tenant_id, project_id=project_id)
    cfg = config or get_config()
    installed = [
        rec for rec in get_skill_registry().list_all() if _installed_for(rec, tenant_id, project_id)
    ]
    installed.extend(filesystem_skills(cfg))
    if allow:
        installed = [rec for rec in installed if rec.skill_id in allow]
    skills = tuple(_one_per_name(installed))
    return TurnSkills(skills=skills, tenant_id=tenant_id, project_id=project_id,
                      catalog_listed=bool(allow) or len(skills) <= cfg.skill_catalog_max_listed)


def _id_list(metadata: Optional[Mapping[str, Any]], key: str) -> List[str]:
    raw = metadata.get(key) if isinstance(metadata, Mapping) else None
    return [str(s) for s in raw] if isinstance(raw, list) else []


def stamped_skill_ids(metadata: Optional[Mapping[str, Any]]) -> List[str]:
    """The turn's skill ids stamped in command ``metadata`` (empty when there are none)."""
    return _id_list(metadata, TURN_SKILL_IDS_KEY)


def stamped_catalog_listed(metadata: Optional[Mapping[str, Any]]) -> bool:
    """Whether the turn stamped in command ``metadata`` lists its whole catalog (true when unstamped)."""
    raw = metadata.get(TURN_SKILL_CATALOG_LISTED_KEY) if isinstance(metadata, Mapping) else None
    return raw is not False


def stamped_active_skill_ids(metadata: Optional[Mapping[str, Any]]) -> List[str]:
    """The active skill ids in command or transcript assistant ``metadata``, in activation order."""
    return _id_list(metadata, ACTIVE_SKILL_IDS_KEY)


def active_skills_transcript_metadata(metadata: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The turn's active skill ids as the transcript's assistant metadata; empty when none."""
    active = stamped_active_skill_ids(metadata)
    return {ACTIVE_SKILL_IDS_KEY: active} if active else {}


def mark_skill_active(metadata: MutableMapping[str, Any], skill_id: str) -> None:
    """Add ``skill_id`` to the active skill ids in ``metadata`` (a later tool call sees it)."""
    active = stamped_active_skill_ids(metadata)
    if skill_id not in active:
        metadata[ACTIVE_SKILL_IDS_KEY] = [*active, skill_id]


class SkillCheckpointFields(TypedDict):
    """The skill keys of command metadata a suspended turn's checkpoint keeps."""

    turn_skill_ids: List[str]
    turn_skill_catalog_listed: bool
    active_skill_ids: List[str]


def skill_checkpoint_fields(metadata: Optional[Mapping[str, Any]]) -> SkillCheckpointFields:
    """The skill keys of command ``metadata`` a suspended turn's checkpoint keeps."""
    return SkillCheckpointFields(
        turn_skill_ids=stamped_skill_ids(metadata),
        turn_skill_catalog_listed=stamped_catalog_listed(metadata),
        active_skill_ids=stamped_active_skill_ids(metadata),
    )


def stamp_skill_checkpoint_fields(metadata: MutableMapping[str, Any], checkpoint: Any) -> None:
    """Put a checkpoint's skill keys back into command ``metadata`` (a resume skips the turn hooks)."""
    for key in (TURN_SKILL_IDS_KEY, ACTIVE_SKILL_IDS_KEY):
        metadata[key] = list(getattr(checkpoint, key, None) or [])
    metadata[TURN_SKILL_CATALOG_LISTED_KEY] = bool(getattr(checkpoint, TURN_SKILL_CATALOG_LISTED_KEY, True))


def turn_skills_from_metadata(
    metadata: Optional[Mapping[str, Any]],
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    config: Optional[Config] = None,
) -> TurnSkills:
    """The list a turn stamped into its command metadata, rebuilt for this worker and scope."""
    return build_turn_skills(stamped_skill_ids(metadata), tenant_id=tenant_id, project_id=project_id, config=config)


def turn_skills_for(motet: Any) -> TurnSkills:
    """The turn's list as a skill tool's command context sees it."""
    return turn_skills_from_metadata(motet.metadata, tenant_id=motet.tenant_id, project_id=motet.project_id)


def _with_name_enum(schema: Any, names: Sequence[str]) -> Any:
    """``schema`` (canonical object or dict) with its ``name`` property limited to ``names``."""
    as_dict = isinstance(schema, dict)
    json_schema = dict((schema.get("json_schema") if as_dict else schema.json_schema) or {})
    properties = dict(json_schema.get("properties") or {})
    properties["name"] = {**dict(properties.get("name") or {}), "type": "string", "enum": list(names)}
    json_schema["properties"] = properties
    if as_dict:
        return {**schema, "json_schema": json_schema}
    return schema.model_copy(update={"json_schema": json_schema})


def offered_skill_tools(schemas: Optional[List[Any]], metadata: Optional[Mapping[str, Any]]) -> Optional[List[Any]]:
    """``schemas`` with the skill tools held to the list stamped in the command ``metadata``.

    ``core.activate_skill``'s ``name`` becomes an enum of the listed names
    when the turn lists its catalog (past the cut-off the name is free text,
    and the tool refuses one outside the list). With no list, no skill tool
    is offered, and a list that held only skill tools comes back empty with
    a warning. ``None`` (unbounded) stays ``None``.
    """
    if not schemas:
        return schemas
    from motet.core.types import tool_schema_name

    ids = stamped_skill_ids(metadata)
    if not ids:
        offered = [s for s in schemas if tool_schema_name(s) not in SKILL_TOOLS]
        if not offered:
            logger.warning(
                "skill_tools_withheld_no_turn_skills",
                withheld=[tool_schema_name(s) for s in schemas],
                agent_id=(metadata or {}).get("agent_id"),
            )
        return offered
    if not stamped_catalog_listed(metadata):
        return schemas
    names = [skill_name_of(sid) for sid in ids]
    return [
        _with_name_enum(s, names) if tool_schema_name(s) == ACTIVATE_SKILL_TOOL else s
        for s in schemas
    ]


__all__ = [
    "ACTIVATE_SKILL_TOOL",
    "ACTIVE_SKILL_IDS_KEY",
    "active_skills_transcript_metadata",
    "SKILL_FILE_TOOLS",
    "SKILL_PROCESS_TOOL",
    "SKILL_TOOLS",
    "SKILL_WORKSPACE_TOOLS",
    "SkillRefused",
    "TURN_SKILL_CATALOG_LISTED_KEY",
    "TURN_SKILL_CONTEXT_KEYS",
    "TURN_SKILL_IDS_KEY",
    "TurnSkills",
    "SKILL_SHELL_TOOL",
    "build_turn_skills",
    "mark_skill_active",
    "offered_skill_tools",
    "skill_checkpoint_fields",
    "skill_name_of",
    "stamp_skill_checkpoint_fields",
    "stamped_active_skill_ids",
    "stamped_catalog_listed",
    "stamped_skill_ids",
    "turn_skills_for",
    "turn_skills_from_metadata",
]
