"""
Motet - Agent Skill Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The ``motet`` agent skill (``motet_sdk/agent_skill/motet``) teaches a
    coding agent to drive Motet through the CLI, so every command it names
    must be one the CLI accepts. Parses each ``motet ...`` line in the
    skill's code blocks and inline code and walks it through the root Click
    group: each subcommand must exist and each option must be one that
    command declares. Also checks the Agent Skills frontmatter, that the
    reference links resolve, that the commands the skill says take no
    ``--json`` really take none, and that the skill names the command
    ``motet`` only.

Dependencies:
    - click: the command tree the skill's lines are checked against
    - PyYAML: the SKILL.md frontmatter
    - importlib.resources: the skill as the installed package ships it

Usage:
    pytest tests/unit/cli/test_agent_skill.py -q

Notes:
    - Placeholder tokens (``<group>``, ``<sub>``) end the walk at a group;
      option values and positional arguments are not type-checked.
    - A command with ``ignore_unknown_options`` (``bundle test``) passes
      unknown options through to its runner.
"""

from __future__ import annotations

import re
import shlex
from importlib.resources import files
from pathlib import Path
from typing import Iterator, List, Tuple

import click
import pytest
import yaml

from motet_sdk.cli import main_group

pytestmark = pytest.mark.unit

SKILL_DIR = Path(str(files("motet_sdk").joinpath("agent_skill", "motet")))
SKILL_FILES = sorted(SKILL_DIR.rglob("*.md"))

NO_JSON = [
    ["auth", "login"],
    ["auth", "token"],
    ["local", "up"],
    ["local", "down"],
    ["local", "status"],
    ["local", "doctor"],
    ["local", "logs"],
    ["tasks", "watch"],
]

_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.S)
_SPAN = re.compile(r"`([^`\n]+)`")
_START = re.compile(r"(?:^|(?<=[\s(]))motet\s")


def _frontmatter(text: str) -> dict:
    assert text.startswith("---\n"), "SKILL.md starts with YAML frontmatter"
    head, _, _ = text[4:].partition("\n---\n")
    return yaml.safe_load(head)


def _snippets(text: str) -> Iterator[str]:
    """Every ``motet ...`` invocation in fenced code and inline code."""
    pieces: List[str] = []
    for block in _FENCE.findall(text):
        pieces.extend(block.splitlines())
    pieces.extend(_SPAN.findall(_FENCE.sub("", text)))
    for piece in pieces:
        for match in _START.finditer(piece):
            rest = piece[match.start():]
            if piece[:match.start()].endswith("$("):
                rest = rest.split(")", 1)[0]
            yield rest.split(" | ", 1)[0].strip()


def _find_option(command: click.Command, name: str) -> click.Parameter | None:
    for param in command.params:
        if isinstance(param, click.Option) and name in (*param.opts, *param.secondary_opts):
            return param
    return None


def _walk(line: str) -> Tuple[click.Command, List[str]]:
    """Resolve LINE against the command tree; return the command reached and the problems found."""
    tokens = shlex.split(line, comments=True)
    assert tokens and tokens[0] == "motet", line
    command: click.Command = main_group
    problems: List[str] = []
    passthrough = False
    index = 1
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token == "--":
            break
        if token.startswith("-") and token != "-":
            if passthrough:
                continue
            name = token.split("=", 1)[0]
            option = _find_option(command, name)
            if option is None:
                if name == "--help":
                    continue
                if command.context_settings.get("ignore_unknown_options"):
                    continue
                problems.append(f"{command.name}: no option {name}")
                continue
            takes_value = not (option.is_flag or option.count) and "=" not in token
            if takes_value:
                index += max(option.nargs, 1)
            continue
        if isinstance(command, click.Group):
            if token.startswith("<"):
                break
            sub = command.commands.get(token)
            if sub is None:
                problems.append(f"{command.name}: no subcommand {token}")
                break
            command = sub
            continue
        if command.context_settings.get("ignore_unknown_options"):
            passthrough = True
    return command, problems


def test_skill_ships_with_the_package() -> None:
    assert (SKILL_DIR / "SKILL.md").is_file()
    assert SKILL_FILES


def test_frontmatter_follows_agent_skills_format() -> None:
    meta = _frontmatter((SKILL_DIR / "SKILL.md").read_text(encoding="utf-8"))
    assert meta["name"] == SKILL_DIR.name == "motet"
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", meta["name"])
    assert 0 < len(meta["description"]) <= 1024
    assert len(meta.get("compatibility", "")) <= 500


def test_reference_links_resolve() -> None:
    for path in SKILL_FILES:
        for target in re.findall(r"\]\(([^)#\s]+\.md)\)", path.read_text(encoding="utf-8")):
            assert (path.parent / target).is_file(), f"{path.name} links to missing {target}"


def test_skill_names_the_command_motet_only() -> None:
    for path in SKILL_FILES:
        assert "motet-cli" not in path.read_text(encoding="utf-8"), path.name


def test_every_command_in_the_skill_exists() -> None:
    lines = sorted({line for path in SKILL_FILES for line in _snippets(path.read_text(encoding="utf-8"))})
    assert len(lines) > 40, "the parser found the skill's commands"
    problems = [f"{line!r}: {problem}" for line in lines for problem in _walk(line)[1]]
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("path", NO_JSON, ids=" ".join)
def test_commands_the_skill_calls_text_only_take_no_json(path: List[str]) -> None:
    command, problems = _walk("motet " + " ".join(path))
    assert not problems
    assert _find_option(command, "--json") is None


def test_walk_reports_unknown_commands_and_options() -> None:
    assert _walk("motet bundle lnt .")[1] == ["bundle: no subcommand lnt"]
    assert _walk("motet bundle lint . --jsn")[1] == ["lint: no option --jsn"]
    assert _walk("motet bundle test . -k probe -x --json")[1] == []
    assert _walk("motet --org acme tools list --json")[1] == []
