"""
Motet - Bundle scaffold

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The files ``motet bundle init`` writes for each bundle type, a
    bundle a tenant can publish as it stands. The manifest names the
    ``type`` and ``namespace``.

    - ``tools``: a manifest with a ``permissions`` block,
      ``config/exec.yaml`` naming the runtime (``python3.14``) and
      ``worker/requirements.txt``, one command
      (``hello``), one tool with a ``schema=`` model (``shout``), and tests
      that run them with ``LocalRuntime``. It passes ``bundle lint``,
      ``bundle run``, ``bundle test`` and ``bundle check`` unchanged.
    - ``skills``: a manifest and one skill folder (``skills/hello/SKILL.md``).
    - ``app``: a manifest and one agent (``agents/agents.yaml``).
    - ``mcp``: a manifest and ``server.yaml`` (one stdio MCP server run
      from the image it names). Only the platform publishes ``mcp``
      bundles; a tenant's publish is refused.

Dependencies:
    - none (string templates)

Usage:
    from motet_sdk.cli._scaffold import scaffold_files
    for rel, text in scaffold_files("my-bundle", "My bundle", kind="tools", namespace="my-bundle").items():
        (root / rel).write_text(text)

Notes:
    - ``{name}``, ``{namespace}``, ``{type}`` and ``{description}`` are the
      only substitutions; ``str.replace`` fills them, so braces in the
      templates are literal.
"""

from __future__ import annotations

from typing import Dict

MANIFEST = '''format_version: "1"
# tools: commands, tools and event handlers; skills: a set of skills; app: agents, workflows, surfaces;
# mcp: one MCP server (server.yaml).
type: {type}
# Every name in the bundle is under its namespace ({namespace}.hello); the first publish claims it.
namespace: "{namespace}"
name: "{name}"
version: "0.1.0"
description: "{description}"
# What the bundle's code may reach through MotetContext; what is not named here is refused.
# Its own commands, tools and state need no entry. Areas: tools, commands, agents, workflows,
# credentials (lists of names); memory (none | read | read_write); artifacts and conversations
# (none | own | read | read_write); models (none | infer); events (none | publish);
# schedules (none | manage). For example:
#   models: infer
#   tools: ["core.web_search"]
permissions: {}
'''

EXEC = '''# The runtime the bundle process runs on.
runtime: python3.14
# The bundle process runs in its own image: the runtime's interpreter, the SDK and these packages.
worker_requirements_path: worker/requirements.txt
'''

REQUIREMENTS = '''# The bundle's own Python packages, pinned (name==version), one per line.
# The runtime supplies only the interpreter. The SDK comes with the bundle: publish puts it and
# its dependencies (pydantic, PyYAML, typing-extensions) in the image. List here only what your
# code imports beyond that.
'''

COMMAND = '''"""{name} commands: ``hello`` greets someone (an example to replace)."""
from __future__ import annotations

from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class HelloData(BaseCommandData):
    """Who to greet."""

    name: str = Field(default="world", description="The name to greet")


@motet.command(timeout_seconds=30)
def hello(data: HelloData, motet: MotetContext) -> Dict[str, Any]:
    """Greet someone by name. It reaches nothing outside the bundle, so it needs no permissions."""
    return {"greeting": f"Hello, {data.name}!"}
'''

TOOL = '''"""{name} tools: ``shout`` upper-cases text (an example to replace)."""
from __future__ import annotations

from typing import Any, Dict

from pydantic import BaseModel, Field

from motet_sdk import motet


class ShoutParams(BaseModel):
    """The text to upper-case."""

    text: str = Field(..., description="The text to upper-case")


@motet.tool(
    description=(
        "Upper-case a piece of text. Use it when the user asks for text in capitals; "
        "it does not translate or reformat anything else."
    ),
    schema=ShoutParams,
)
def shout(params: Dict[str, Any]) -> Dict[str, Any]:
    """Return the text in upper case (the schema has checked that ``text`` is there)."""
    return {"status": "success", "text": params["text"].upper()}
'''

TESTS = '''"""{name}'s own tests: ``motet bundle test .`` runs them in the bundle's image; ``pytest`` runs them here."""
from __future__ import annotations

import os
from pathlib import Path

from motet_sdk.testing import LocalRuntime

BUNDLE = Path(os.environ.get("MOTET_BUNDLE_DIR") or Path(__file__).resolve().parents[1])


def test_hello_greets() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        run = rt.call("hello", {"name": "Ada"})
    assert run.ok, run.error
    assert run.data == {"greeting": "Hello, Ada!"}


def test_shout_checks_its_input() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        shouted = rt.call("shout", {"text": "hi"}, kind="tool")
        missing = rt.call("shout", {}, kind="tool")
    assert shouted.ok, shouted.error
    assert shouted.data["text"] == "HI"
    assert not missing.ok and "text" in missing.error["message"]
'''

GITIGNORE = '''# Local run state (motet bundle run); never part of the bundle.
.motet/
__pycache__/
'''

SKILL = '''---
name: hello
description: Greets someone by name. Use when the user asks to be greeted; returns one line of text.
---

# Hello

Answer with one line: "Hello, <name>!".
'''

AGENTS = '''agents:
  - agent_id: "assistant"
    display_name: "{name} assistant"
    description: "{description}"
    allowed_roles: ["*"]
    system_prompt: "You are a helpful assistant. Keep answers short."
    tool_filter:
      mode: "discovery"
'''

MCP_MANIFEST = '''format_version: "1"
# One MCP server. Its name is the server id: the namespace, or the namespace and "_" and more.
# Its tools are mcp.{name}.<tool>.
type: mcp
namespace: "{namespace}"
name: "{name}"
version: "0.1.0"
description: "{description}"
'''

SERVER = '''# The server as its seat runs it (no service_id: the bundle's name is the id).
transport: stdio
# The image the server runs from; publish pins it by digest.
exec_image: "ghcr.io/example/{name}-mcp:1.0.0"
command: "{name}-mcp"
args: []
env: {}
# stateless | stateful; who an instance serves: project | user | tenant.
state_model: stateless
visibility: project
'''

TOOLS_TEMPLATES: Dict[str, str] = {
    "manifest.yaml": MANIFEST,
    "config/exec.yaml": EXEC,
    "worker/requirements.txt": REQUIREMENTS,
    "commands/hello.py": COMMAND,
    "tools/shout.py": TOOL,
    "tests/test_hello.py": TESTS,
    ".gitignore": GITIGNORE,
}
TEMPLATES: Dict[str, Dict[str, str]] = {
    "tools": TOOLS_TEMPLATES,
    "skills": {"manifest.yaml": MANIFEST, "skills/hello/SKILL.md": SKILL, ".gitignore": GITIGNORE},
    "app": {"manifest.yaml": MANIFEST, "agents/agents.yaml": AGENTS, "workflows/.gitkeep": "", ".gitignore": GITIGNORE},
    "mcp": {"manifest.yaml": MCP_MANIFEST, "server.yaml": SERVER, ".gitignore": GITIGNORE},
}
# Types init scaffolds.
SCAFFOLD_TYPES = tuple(TEMPLATES)


def scaffold_files(name: str, description: str, *, kind: str = "tools", namespace: str = "") -> Dict[str, str]:
    """``{relative path: text}`` for a new bundle named ``name`` of type ``kind`` under ``namespace``."""
    safe_description = description.replace("\\", "\\\\").replace('"', "'")
    values = {"{name}": name, "{namespace}": namespace or name, "{type}": kind, "{description}": safe_description}
    out: Dict[str, str] = {}
    for rel, text in TEMPLATES[kind].items():
        for key, value in values.items():
            text = text.replace(key, value)
        out[rel] = text
    return out


__all__ = ["SCAFFOLD_TYPES", "TEMPLATES", "scaffold_files"]
