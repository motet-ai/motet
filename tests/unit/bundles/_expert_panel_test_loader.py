"""
Motet - Shared loader for expert-panel bundle unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
Loads expert-panel bundle modules under their canonical package names
(``bundle.expert-panel.commands.<stem>`` / ``...tools.<stem>``) for unit
tests, mirroring what the
bundle loader (``motet/core/bundles/bundle_reload.py``) does at runtime so
relative imports inside bundle code resolve identically.

Dependencies:
- importlib.util: spec_from_file_location loading of bundle module files
- types / sys: namespace-style parent package registration in sys.modules
- pathlib: repo-root-relative path to the example bundle directory

Usage:
  from _expert_panel_test_loader import load_command_module, load_tool_module

  record = load_command_module("record_discussion")
  mod = load_tool_module("recall_discussion")
  result = mod.recall_discussion({"topic": "remote work"})

Notes:
- Mirrors _deep_research_test_loader; kept separate so each bundle registers
  only its own package paths.
- The tool imports the panel store with ``from ..commands._panels``, so both
  the commands and tools packages are registered.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
BUNDLE_ROOT = ROOT / "motet-sdk" / "examples" / "bundles" / "expert-panel-tools"
BUNDLE_COMMANDS = BUNDLE_ROOT / "commands"
BUNDLE_TOOLS = BUNDLE_ROOT / "tools"

_PACKAGES = (
    ("bundle", None),
    ("bundle.expert-panel", None),
    ("bundle.expert-panel.commands", str(BUNDLE_COMMANDS)),
    ("bundle.expert-panel.tools", str(BUNDLE_TOOLS)),
)


def ensure_bundle_package() -> None:
    """Register bundle / bundle.expert-panel / commands / tools packages."""
    for name, path in _PACKAGES:
        module = sys.modules.get(name)
        if module is None:
            module = types.ModuleType(name)
            sys.modules[name] = module
        if not hasattr(module, "__path__"):
            module.__path__ = []  # type: ignore[attr-defined]
        if path and path not in module.__path__:  # type: ignore[operator]
            module.__path__.append(path)  # type: ignore[attr-defined]


def _load(package: str, directory: Path, stem: str) -> Any:
    ensure_bundle_package()
    name = f"{package}.{stem}"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, directory / f"{stem}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_command_module(stem: str) -> Any:
    """Load an expert-panel command module under its canonical package name."""
    return _load("bundle.expert-panel.commands", BUNDLE_COMMANDS, stem)


def load_tool_module(stem: str) -> Any:
    """Load an expert-panel tool module under its canonical package name."""
    return _load("bundle.expert-panel.tools", BUNDLE_TOOLS, stem)
