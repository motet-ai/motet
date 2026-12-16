"""
Motet — in-process skill registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    Tracks bundle-loaded skills on the current worker: metadata, filesystem path
    to SKILL.md, and the install's targeting (tenants and projects) that the
    per-turn skill list checks against the turn's scope.

    A skill can be registered before its files are on this worker: a
    standard worker registers a skills bundle's skills from the bundle's
    catalog and fetches the package the first time a skill's files are
    read (``fetch_files``). Code that reads a skill's files calls
    ``files_ready()``; the per-turn list needs only the name and
    description.

Dependencies:
    - dataclasses, threading, typing

Usage:
    from motet.core.skills.registry import get_skill_registry

    reg = get_skill_registry()
    reg.register(registered_skill)
    skill_md = reg.get("sales.report").files_ready()   # fetches the bundle's files if they are not here

Notes:
    - ``fetch_files`` is set by the bundle sync (``bundle_reload``) and
      raises when the package cannot be fetched or verified.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


@dataclass
class RegisteredSkill:
    """Runtime record for one loaded skill."""

    skill_id: str
    bundle_id: str
    name: str
    description: str
    skill_md_path: Path
    source: str = "bundle"
    bundle_version: Optional[str] = None
    targeting: Optional[Dict[str, Any]] = None
    # Puts the bundle's files on this worker when they are not (a skill registered from its catalog).
    fetch_files: Optional[Callable[[], None]] = None

    def files_ready(self) -> Path:
        """``skill_md_path``, after fetching the bundle's files when they are not on this worker yet."""
        if self.fetch_files is not None and not self.skill_md_path.is_file():
            self.fetch_files()
        return self.skill_md_path


class SkillRegistry:
    """Thread-safe registry keyed by canonical ``skill_id`` (``<namespace>.<name>``), each with its bundle."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._by_id: Dict[str, RegisteredSkill] = {}

    def register(self, rec: RegisteredSkill) -> None:
        with self._lock:
            self._by_id[rec.skill_id] = rec

    def unregister_bundle(self, bundle_id: str) -> None:
        """Remove every skill the bundle ``bundle_id`` registered."""
        with self._lock:
            for key, rec in list(self._by_id.items()):
                if rec.bundle_id == bundle_id:
                    del self._by_id[key]

    def unregister_skill(self, skill_id: str) -> None:
        with self._lock:
            self._by_id.pop(skill_id, None)

    def get(self, skill_id: str) -> Optional[RegisteredSkill]:
        with self._lock:
            return self._by_id.get(skill_id)

    def list_all(self) -> List[RegisteredSkill]:
        with self._lock:
            return list(self._by_id.values())


_registry: Optional[SkillRegistry] = None
_registry_lock = threading.Lock()


def get_skill_registry() -> SkillRegistry:
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = SkillRegistry()
        return _registry
