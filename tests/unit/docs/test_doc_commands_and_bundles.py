"""
Motet - Documentation Commands And Bundle Samples

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Checks on the onboarding pages a reader copies from, for the kinds of
    mistake a run of every page as written found and the other doc tests
    did not:

    - Every ``motet`` command in a shell sample names commands and options
      the CLI has (``motet_sdk.cli.main_group``), on every page, not only
      the CLI reference.
    - A ``--command-type`` that names a core command names a registered
      one; on ``schedules create`` one a schedule may run.
    - Every shell variable a sample reads (``$TOKEN``) is set by a sample
      on some page, is a ``MOTET_`` setting (checked by the settings test)
      or is the shell's own.
    - A bundle sample imports only what a bundle image has: the standard
      library, the SDK and its dependencies, the bundle's own modules, and
      packages a ``worker/requirements.txt`` sample on the same page names.
    - Every tool or command sample on any page passes the per-file checks
      of ``motet bundle lint`` (a docstring on each command, tool and data
      model among them), as the tutorials' samples do. A definition marked
      as the way not to do it (``❌``, ``WRONG``) is not held to them.
    - The deploy guide's local steps run on ``motet bundle init``'s
      scaffold as written: its in-process calls answer and its test passes.
    - The testing page's tests pass against the first-command tutorial's
      command, as the page says they do.

Dependencies:
    - click (the CLI's command tree), motet_sdk.cli
    - motet.core.commands: the command registry and the schedule rule
    - motet.core.bundles.bundle_lint, motet_sdk.bundle_build.contract
    - test_onboarding_doc_samples and test_tutorial_samples_run: block
      reading, the scaffold and the in-process CLI runner

Usage:
    pytest tests/unit/docs/test_doc_commands_and_bundles.py -q

Notes:
    - A fence opted out with ``<!-- docs-validate: skip -->`` on the line
      before it is not read.
    - Placeholders (``<task_id>``, ``...``) stand for any value; a command
      word that is a placeholder ends the command check there.
"""

from __future__ import annotations

import ast
import functools
import pathlib
import re
import shlex
import sys
from typing import Iterator, List, Optional, Set, Tuple

import click
import pytest

from tests.unit.docs.test_onboarding_doc_samples import (
    DOCS_DIR,
    SKIP_MARKER,
    _blocks_by_doc,
    _is_counterexample,
    _strip_elisions,
    doc_paths,
    parse_sample,
)
from tests.unit.docs.test_tutorial_samples_run import (
    _cli,
    _commands,
    _declare_permissions,
    _run_bundle_pytest,
    _sample,
    _scaffold,
)

pytestmark = pytest.mark.unit

SHELL_LANGUAGES = frozenset({"bash", "sh", "shell", "console", "zsh"})
_FENCE_RE = re.compile(r"^[ \t]*```(\w*)[^\n]*\n(.*?)^[ \t]*```", re.S | re.M)
DOC_NAMES = [p.name for p in doc_paths()]


# --- shell samples ------------------------------------------------------------------------------


def _shell_fences(path: pathlib.Path) -> Iterator[Tuple[int, str]]:
    """(line, body) of each shell fence on the page that is not opted out."""
    text = path.read_text(encoding="utf-8")
    for match in _FENCE_RE.finditer(text):
        if match.group(1).lower() not in SHELL_LANGUAGES:
            continue
        preceding = text[: match.start()].rstrip().rsplit("\n", 1)[-1]
        if SKIP_MARKER in preceding:
            continue
        yield text[: match.start()].count("\n") + 2, match.group(2)


def _logical_lines(body: str) -> Iterator[Tuple[int, str]]:
    """(offset, line) with continuations joined, prompts and comments dropped."""
    joined = re.sub(r"\\\n[ \t]*", " ", body)
    for offset, line in enumerate(joined.splitlines()):
        line = line.strip()
        if line.startswith("$ "):
            line = line[2:]
        if not line or line.startswith("#"):
            continue
        yield offset, line


def _tokens(line: str) -> List[str]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        return list(lexer)
    except ValueError:  # an unclosed quote in a sample that shows part of a line
        return line.split()


def _segments(tokens: List[str]) -> Iterator[List[str]]:
    """The simple commands of a line: split at ;, &&, ||, | and parentheses."""
    current: List[str] = []
    for token in tokens:
        if token and set(token) <= set(";&|()<>"):
            if current:
                yield current
            current = []
            continue
        current.append(token)
    if current:
        yield current


def _motet_calls(line: str) -> Iterator[List[str]]:
    """Every ``motet ...`` command on the line, those in ``$( ... )`` included."""
    for segment in _segments(_tokens(line)):
        words = [w for w in segment if not re.match(r"^[A-Z_][A-Z0-9_]*=", w)] if segment else []
        while words and words[0] in {"sudo", "env", "time", "exec", "$", "then", "do"}:
            words = words[1:]
        if words and words[0] in {"motet", "motet-cli"}:
            yield words


_PLACEHOLDER_RE = re.compile(r"^(<.*>|\.\.\.|\[.*\]|\{.*\})$")


def _options(command: click.Command) -> Set[str]:
    names = {"--help", "-h"}
    for param in command.params:
        if isinstance(param, click.Option):
            names.update(param.opts)
            names.update(param.secondary_opts)
    return names


def _check_motet_call(words: List[str]) -> Optional[str]:
    """Why ``words`` (``motet ...``) is not a command the CLI has, or None."""
    from motet_sdk.cli import main_group

    command: click.Command = main_group
    path = ["motet"]
    allowed = _options(main_group)
    rest = words[1:]
    while rest and isinstance(command, click.Group):
        word = rest[0]
        if word.startswith("-"):
            break
        if _PLACEHOLDER_RE.match(word):
            return None
        sub = command.commands.get(word)
        if sub is None:
            return f"`{' '.join(path)}` has no command `{word}`"
        command, path, rest = sub, path + [word], rest[1:]
        allowed |= _options(command)
    passes_on = bool(command.context_settings.get("ignore_unknown_options"))
    for word in rest:
        if word == "--":
            break
        if not word.startswith("-") or word == "-" or re.match(r"^-\d", word):
            if passes_on:
                break  # what follows its argument goes to the program it runs (`bundle test . -k hello`)
            continue
        name = word.split("=", 1)[0]
        if name.startswith("--") or len(name) == 2:
            if name not in allowed:
                return f"`{' '.join(path)}` has no option `{name}`"
    return None


@functools.lru_cache(maxsize=1)
def _all_motet_calls() -> List[Tuple[str, List[str]]]:
    calls = []
    for path in doc_paths():
        for line, body in _shell_fences(path):
            for offset, text in _logical_lines(body):
                for words in _motet_calls(text):
                    calls.append((f"{path.name}:{line + offset}", words))
                for inner in re.findall(r"\$\((motet[^)]*)\)", text):
                    for words in _motet_calls(inner):
                        calls.append((f"{path.name}:{line + offset}", words))
    return calls


def test_the_shell_reader_finds_motet_commands() -> None:
    calls = _all_motet_calls()
    assert len(calls) > 200, len(calls)
    assert any(words[:3] == ["motet", "bundle", "init"] for _, words in calls)
    assert _check_motet_call(["motet", "cost", "summary", "--days", "7"]) == "`motet cost summary` has no option `--days`"
    assert _check_motet_call(["motet", "nosuch"]) == "`motet` has no command `nosuch`"
    assert _check_motet_call(["motet", "audit", "task", "<task_id>"]) is None
    assert _check_motet_call(["motet", "bundle", "test", ".", "-k", "hello", "-x"]) is None
    assert _check_motet_call(["motet", "bundle", "test", "--nosuch", "."]) == "`motet bundle test` has no option `--nosuch`"


def test_every_motet_command_in_the_docs_exists_with_its_options() -> None:
    failures = [f"{where}: {why}" for where, words in _all_motet_calls() if (why := _check_motet_call(words))]
    assert not failures, "documented motet commands the CLI refuses:\n  " + "\n  ".join(failures)


@functools.lru_cache(maxsize=1)
def _registered_command_types() -> Set[str]:
    from motet.core.commands.command_data_classes import get_command_types
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()
    return set(get_command_types())


def test_documented_command_types_are_commands_and_schedules_name_schedulable_ones() -> None:
    from motet.core.commands.api_exposure import schedule_target_refusal

    registered = _registered_command_types()
    failures = []
    for where, words in _all_motet_calls():
        for i, word in enumerate(words):
            value = None
            if word == "--command-type" and i + 1 < len(words):
                value = words[i + 1]
            elif word.startswith("--command-type="):
                value = word.split("=", 1)[1]
            if not value or not value.startswith("core.") or _PLACEHOLDER_RE.match(value):
                continue
            if value not in registered:
                failures.append(f"{where}: `{value}` is not a command (a tool's name is not a command type)")
            elif words[1:3] == ["schedules", "create"] and schedule_target_refusal(value):
                failures.append(f"{where}: a schedule may not run `{value}`")
    assert not failures, "documented command types:\n  " + "\n  ".join(failures)


# Variables the shell sets, and the reader's own environment.
_SHELL_OWN = frozenset({"HOME", "PATH", "PWD", "OLDPWD", "USER", "SHELL", "TMPDIR", "HOSTNAME", "RANDOM", "LANG",
                        "EDITOR", "CI", "GITHUB_SHA", "GITHUB_REF_NAME", "GITHUB_WORKSPACE"})
_VAR_READ_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
_VAR_SET_RE = re.compile(r"(?:^|[\s;&|(])(?:export\s+|local\s+|readonly\s+)?([A-Za-z_][A-Za-z0-9_]*)=")
_VAR_LOOP_RE = re.compile(r"\b(?:for|read(?:\s+-\w+)*)\s+([A-Za-z_][A-Za-z0-9_]*)")


def _unquoted(text: str) -> str:
    """The line without its single-quoted parts, which the shell does not expand."""
    return re.sub(r"'[^']*'", "''", text)


@functools.lru_cache(maxsize=1)
def _variables_set_by_the_docs() -> Set[str]:
    names: Set[str] = set()
    for path in doc_paths():
        text = path.read_text(encoding="utf-8")
        names.update(re.findall(r"`(?:export )?([A-Za-z_][A-Za-z0-9_]*)=", text))  # prose: set `NAME=...`
        for _, body in _shell_fences(path):
            for _, line in _logical_lines(body):
                names.update(_VAR_SET_RE.findall(_unquoted(line)))
                names.update(_VAR_LOOP_RE.findall(line))
    return names


def test_every_shell_variable_a_sample_reads_is_set_somewhere() -> None:
    known = _variables_set_by_the_docs() | _SHELL_OWN
    failures = []
    for path in doc_paths():
        for line, body in _shell_fences(path):
            for offset, text in _logical_lines(body):
                for name in _VAR_READ_RE.findall(_unquoted(text)):
                    if name in known or name.startswith("MOTET_"):
                        continue
                    failures.append(f"{path.name}:{line + offset}: `${name}` is set by no page")
    assert not failures, (
        "shell samples read variables no page sets (set them in a sample, or use one the docs define):\n  "
        + "\n  ".join(sorted(set(failures)))
    )


# --- bundle samples ----------------------------------------------------------------------------

# What a bundle image installs besides the bundle's own requirements: the SDK and its dependencies.
_IMAGE_PACKAGES = frozenset({"motet_sdk", "pydantic", "pydantic_core", "typing_extensions", "annotated_types",
                             "typing_inspection", "yaml"})
# The bundle's own top-level packages.
_BUNDLE_PACKAGES = frozenset({"commands", "tools", "workflows", "agents", "skills", "lib", "worker"})
_REQUIREMENT_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:[=<>~!]=|$)", re.M)
# Distribution names whose import name differs.
_IMPORT_NAMES = {"pyyaml": "yaml", "beautifulsoup4": "bs4", "python-dateutil": "dateutil", "pillow": "PIL"}


def _is_bundle_code(source: str) -> bool:
    return "motet_sdk" in source or "@motet." in source


def _is_test(source: str) -> bool:
    return "import pytest" in source or re.search(r"^def test_", source, re.M) is not None


def _page_requirements(doc: str) -> Set[str]:
    """Import names of the packages a requirements sample on the page lists."""
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    names: Set[str] = set()
    for match in _FENCE_RE.finditer(text):
        body = match.group(2)
        before = text[: match.start()].rstrip().rsplit("\n", 2)
        if "requirements" not in body.split("\n", 1)[0] and "requirements" not in " ".join(before[-2:]):
            continue
        for name in _REQUIREMENT_RE.findall(body):
            name = name.lower()
            names.add(_IMPORT_NAMES.get(name, name.replace("-", "_")))
    return names


def _imported_roots(tree: ast.Module) -> Iterator[Tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.lineno, node.module.split(".")[0]


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_bundle_samples_import_only_what_the_bundle_image_has(doc: str) -> None:
    """A bundle's code runs in its image: the SDK, its dependencies and the bundle's own requirements."""
    allowed = set(sys.stdlib_module_names) | _IMAGE_PACKAGES | _BUNDLE_PACKAGES | _page_requirements(doc)
    failures = []
    for block in _blocks_by_doc().get(doc, []):
        if block.is_runtime_code() or not _is_bundle_code(block.source) or _is_test(block.source):
            continue
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue  # reported by test_python_samples_parse
        for line, root in _imported_roots(tree):
            if root not in allowed:
                failures.append(f"{doc}:{block.line + line}: imports `{root}`, which a bundle image does not have")
    assert not failures, (
        "bundle samples import packages the image lacks (use the standard library, or show the "
        "`worker/requirements.txt` line that adds it):\n  " + "\n  ".join(failures)
    )


_DECORATED_RE = re.compile(r"^@motet\.(tool|command)\b", re.M)


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_tool_and_command_samples_pass_bundle_lint(doc: str) -> None:
    """A ``@motet.tool`` or ``@motet.command`` sample passes the per-file checks of ``motet bundle lint``."""
    from motet.core.bundles.bundle_lint import _lint_python_file
    from motet_sdk.bundle_build.contract import python_errors

    failures = []
    for block in _blocks_by_doc().get(doc, []):
        if block.is_runtime_code() or not _DECORATED_RE.search(block.source):
            continue
        source = _strip_elisions(block.source)
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue  # a fragment, reported by test_python_samples_parse when it is not one
        lines = source.splitlines()
        wrong: Set[int] = set()  # lines of a definition marked as the way not to do it
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and _is_counterexample(lines, node):
                wrong.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        for error in _lint_python_file(block.where(), source):
            if error.severity == "error" and error.line not in wrong:
                failures.append(f"{doc}:{block.line + error.line}: {error.message}")
        for error in python_errors(block.where(), source.encode("utf-8")):
            if error["line"] not in wrong:
                failures.append(f"{doc}:{block.line + error['line']}: {error['message']}")
    assert not failures, "samples fail bundle lint as written:\n  " + "\n  ".join(failures)


# --- pages run as written ----------------------------------------------------------------------

DEPLOY_GUIDE = "from-your-machine-to-production.md"
TESTING_PAGE = "testing-strategies.md"
FIRST_COMMAND = "building-your-first-command.md"


def test_the_deploy_guides_local_steps_run_on_the_scaffold(tmp_path: pathlib.Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """``bundle init``, the in-process call and the page's test, on the scaffold the page creates."""
    inits = [c for c in _commands(DEPLOY_GUIDE, "motet bundle init")]
    assert len(inits) == 1, f"{DEPLOY_GUIDE}: expected one `motet bundle init`"
    name = inits[0][3]
    bundle = _scaffold(name, tmp_path, monkeypatch)
    in_process = [c for c in _commands(DEPLOY_GUIDE, "motet bundle run") if "--in-process" in c]
    assert in_process, f"{DEPLOY_GUIDE}: no in-process `motet bundle run` to follow"
    for command in in_process:
        _cli(command[1:], bundle, monkeypatch)
    test = _sample(DEPLOY_GUIDE, "python", "def test_")
    (bundle / "tests" / "test_from_the_guide.py").write_text(test, encoding="utf-8")
    _run_bundle_pytest(bundle, ["tests/test_from_the_guide.py"])


def test_the_testing_pages_tests_pass(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The testing page's complete tests, against the first-command tutorial's command and its own fan-out."""
    bundle = _scaffold("text-tools", tmp_path, monkeypatch)
    (bundle / "commands" / "text_analysis.py").write_text(
        _sample(FIRST_COMMAND, "python", '"""\nText Analysis Command'), encoding="utf-8")
    _declare_permissions(bundle, _sample(FIRST_COMMAND, "yaml", "permissions:"))
    (bundle / "commands" / "analyze_batch.py").write_text(
        _sample(TESTING_PAGE, "python", "def analyze_batch("), encoding="utf-8")
    tests = {
        "test_text_analysis.py": "def test_text_analysis_basic",
        "test_headlines.py": "def test_headlines_are_empty_when_the_child_fails",
        "test_fan_out.py": "def test_fan_out",
    }
    for name, marker in tests.items():
        (bundle / "tests" / name).write_text(_sample(TESTING_PAGE, "python", marker), encoding="utf-8")
    _run_bundle_pytest(bundle, [f"tests/{name}" for name in tests])
