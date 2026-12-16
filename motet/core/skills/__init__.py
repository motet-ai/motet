"""
Motet — Agent Skills

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Bundle-resident and filesystem SKILL.md discovery, the worker registry,
    the per-turn skill list, catalog disclosure, and the turn's active
    skills (carried from earlier turns or named with ``/name``). Canonical SkillRef rows ride LLMRequest for observability
    (adapters ignore).

Dependencies:
    - motet.core.skills.parser: Frontmatter + body parsing
    - motet.core.skills.registry: In-process registration per loaded bundle
    - motet.core.skills.turn_skills: The per-turn skill list (scope, selection, refusals)
    - motet.core.skills.assembly: Catalog and activation message construction

Usage:
    from motet.core.skills import build_turn_skills, build_skill_catalog_for_turn

    turn = build_turn_skills(["sales.pdf"], tenant_id="acme", project_id="sales")
    messages, refs = build_skill_catalog_for_turn(turn)

Notes:
    - Skill ids are ``{namespace}.{name}`` where ``name`` is the SKILL.md frontmatter slug.
    - Agent skill selection via AgentConfig.skill_mode + skill_ids, over the
      skills installed for the turn's tenant and project.
"""

from motet.core.skills.assembly import (
    active_skills_for_turn,
    activate_skill_record,
    build_skill_catalog_for_turn,
)
from motet.core.skills.parser import ParsedSkillDoc, parse_skill_markdown
from motet.core.skills.filesystem import filesystem_skills
from motet.core.skills.registry import RegisteredSkill, SkillRegistry, get_skill_registry
from motet.core.skills.turn_skills import (
    SkillRefused,
    TurnSkills,
    build_turn_skills,
    turn_skills_from_metadata,
)

__all__ = [
    "active_skills_for_turn",
    "activate_skill_record",
    "build_skill_catalog_for_turn",
    "build_turn_skills",
    "filesystem_skills",
    "SkillRefused",
    "TurnSkills",
    "turn_skills_from_metadata",
    "get_skill_registry",
    "parse_skill_markdown",
    "ParsedSkillDoc",
    "RegisteredSkill",
    "SkillRegistry",
]
