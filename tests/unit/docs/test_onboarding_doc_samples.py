"""
Motet - Onboarding Documentation Sample Validation

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Static validation of the Python samples in docs/developer_onboarding/ against
    the runtime they document.

    This exists because the docs cannot be kept honest by review alone. Command
    data models are declared with ``extra="ignore"``, so a sample that passes a
    keyword the model does not define raises nothing at all — the argument is
    silently dropped and the command runs on defaults. A reader who copies that
    sample gets plausible wrong behavior instead of a traceback, and a reviewer
    reading carefully cannot tell the difference. Only a mechanical check can.

    Every check is static. Nothing in a doc sample is executed, so a snippet
    that would delete data or call a provider is safe to validate. Server code
    is read with ``ast``, apart from two pure builders the stream check calls
    (the public error body and the usage frame).

    Checks:
      1. Every ``python`` block parses.
      2. Every ``motet`` / ``motet_sdk`` import in a sample resolves.
      3. Every ``XData(...)`` keyword exists on the real Pydantic model.
      4. Every ``motet.<helper>.<method>()`` exists on the real helper class.
      5. Every ``MOTET_*`` env var is a settings field or appears in runtime source.
      6. Every decorated command takes an annotated data model as its first
         parameter — ``def cmd(motet, data)`` reads naturally but never runs.
      7. Every keyword passed to a ``motet.<helper>.<method>()`` is one the
         helper declares or actually reads, rather than one that raises
         TypeError or that it drops on the floor.
      8. Every method called on an instance of a documented class exists on it.
      9. Every sample is bundle code unless the paragraph above it says it is
         runtime code, and bundle code passes the bundle-contract lint: no
         import of the runtime package, no ``motet.redis``.
     10. Every key in the data dict a sample passes to a ``core.*`` command by
         name is a field of that command's data model.
     11. Every bundle sample in the first-command and first-bundle tutorials
         (15, 15a) passes ``motet bundle lint``'s per-file checks: the
         platform's rules and the SDK's contract.
     12. The chat stream reference in 13 has a field table for exactly the
         events the chat route sends, and each table names exactly the
         fields the route and the event's producers put on that frame. Every
         frame the route sends has a producer, and none can carry an
         internal id or raw error field.
     13. Every curl, Python, TypeScript or JavaScript sample that calls a
         protected ``/api`` route sends ``Authorization``; open routes are
         read off the handlers, not listed.
     14. No sample sends ``X-API-Key`` (a service account token is a bearer
         token), and no curl names a path outside ``/api`` the app does not
         serve.
     15. Top-level keys of a curl JSON body are fields of the route's request
         model.
     16. No sample names the local stack's address (``localhost:8000``):
         samples call ``$MOTET_API_URL``, which the quick start sets once.
     17. The bundle the first-agent tutorial has the reader write (its yaml
         samples, each named by a first-line ``# path`` comment) passes
         ``motet bundle lint``.
     18. Every ``ts`` sample (TypeScript bundle code) type-checks against the
         TypeScript SDK with the tsconfig a scaffolded bundle has. A sample
         whose first line is a ``// path.ts`` comment is written at that path,
         so a doc's samples form one bundle and import each other; the rest
         are each a file of their own. ``typescript`` fences (client code)
         are not checked. It skips without Node 22.18 and the SDK's dev
         dependencies.

    Text checks (env vars, endpoints, curl, headers) run on every doc, also
    one with no python sample. Samples that only a run can check are run by
    test_tutorial_samples_run.py (no stack) and tests/docs_live/ (opt-in,
    against a stack).

    Docs legitimately use idioms that are not valid Python — ``...`` meaning "and
    so on" inside an argument list, and dict entries shown without their enclosing
    braces. Those are normalized before parsing rather than being reported. A
    sample that is deliberately invalid (illustrating a mistake, or pseudocode)
    opts out with an HTML comment on the line before the fence:

        <!-- docs-validate: skip -->

    A sample for someone working on the runtime itself may import the runtime.
    The paragraph directly above its fence says so in words the reader sees,
    with the phrase "runtime code":

        Runtime code reads the exported schemas from the registry:

Dependencies:
    - pytest: parametrized cases so each doc reports independently
    - motet.core.commands.command_data_classes: the models samples instantiate
    - motet.core.commands.context: the helper classes samples call
    - motet.core.config: the settings backing MOTET_* environment variables
    - motet.core.bundles.bundle_lint: the bundle-contract rule and per-file checks bundle lint applies
    - motet_sdk.bundle_build.contract: the SDK's contract checks bundle lint adds
    - motet.core.commands.command_type_registry: the data model of each core command
    - motet/interfaces/api/shared/client_frames.py, motet/core/orchestration/stream_entries.py: the
      chat SSE route and the stream reader the stream reference is checked against
    - motet.core.commands.public_errors, motet.core.reasoning.react.loop_results: the
      error frame body and the usage frame body
    - tests.fixtures.typescript_sdk: Node, the SDK's TypeScript and the linked @motet/sdk (check 16)

Usage:
    pytest tests/unit/docs/test_onboarding_doc_samples.py -q

Notes:
    - The bundle-contract check calls the lint rule itself, so a sample passes
      here exactly when the same code passes ``motet bundle lint``.
    - Data passed to a command by name is a dict, so the keyword check on
      ``XData(...)`` does not see it; check 10 covers that form.
    - Import resolution only covers first-party modules. Third-party imports in
      samples are ignored, since the docs may reference optional extras.
    - The env var check accepts any name appearing literally in runtime source,
      because plenty are read through os.environ rather than the settings class.
      Pydantic's ``env_prefix="MOTET_"`` means a settings-backed variable never
      appears literally anywhere, so both sources are needed.
    - Stream fields come from each ``stream_event(name, ...)`` call's keywords,
      or from the dict it passes (``**fields`` or ``data=json.dumps(...)``) at
      its last literal assignment before the call. A body built elsewhere
      (``conversation_analyzed``) is skipped and says so.
"""

from __future__ import annotations

import ast
import functools
import importlib
import inspect
import pathlib
import re
import textwrap
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple
from urllib.parse import urlsplit

import pytest
from pydantic import BaseModel

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
DOCS_DIR = REPO_ROOT / "docs" / "developer_onboarding"

FENCE_RE = re.compile(r"^```(\w+)?[^\n]*\n(.*?)^```", re.S | re.M)
SKIP_MARKER = "<!-- docs-validate: skip -->"

# The words that introduce a sample written for work on the runtime itself.
RUNTIME_LABEL_RE = re.compile(r"\bruntime code\b", re.IGNORECASE)

# Docs write `...` to mean "and so on". That is not valid Python inside a call or
# a literal, so remove those elisions before parsing.
_ELISIONS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r",\s*\.\.\.\s*(?=[)\]}])"), ""),
    (re.compile(r"(?<=[(\[{])\s*\.\.\.\s*,\s*"), ""),
    (re.compile(r"(?<=[(\[{])\s*\.\.\.\s*(?=[)\]}])"), ""),
]

_LONE_ELLIPSIS_RE = re.compile(r"^[ \t]*\.\.\.[ \t]*,?[ \t]*(?:#[^\n]*)?$")
_OPENERS, _CLOSERS = "([{", ")]}"


def _drop_bracketed_ellipsis_lines(source: str) -> str:
    """Remove `...` continuation lines that sit inside an open bracket.

    A lone `...` is only a documentation elision when it stands in for more
    arguments or entries. At statement level it is a real function body
    (``def f(): ...``), so depth has to be tracked rather than pattern-matched.
    """
    kept, depth = [], 0
    for line in source.splitlines():
        if depth > 0 and _LONE_ELLIPSIS_RE.match(line):
            continue
        kept.append(line)
        for char in line.split("#", 1)[0]:
            if char in _OPENERS:
                depth += 1
            elif char in _CLOSERS:
                depth = max(0, depth - 1)
    return "\n".join(kept)


# motet.<attr> -> helper class name in motet.core.commands.context
_HELPER_CLASSES: Dict[str, str] = {
    "tools": "MotetToolsHelper",
    "memory": "MotetMemoryHelper",
    "agents": "MotetAgentsHelper",
    "models": "MotetModelsHelper",
    "workflows": "MotetWorkflowsHelper",
    "schedules": "MotetSchedulesHelper",
    "commands": "MotetCommandsHelper",
    "conversations": "MotetConversationsHelper",
    "vault": "MotetVaultHelper",
    "state": "MotetStateHelper",
}


class Block(NamedTuple):
    """A fenced python sample lifted out of a markdown doc."""

    doc: str
    line: int
    source: str
    intro: str = ""

    def where(self) -> str:
        return f"{self.doc}:{self.line}"

    def is_runtime_code(self) -> bool:
        """True when the paragraph above the fence says the sample is runtime code."""
        return bool(RUNTIME_LABEL_RE.search(self.intro))


def _strip_elisions(source: str) -> str:
    source = _drop_bracketed_ellipsis_lines(source)
    previous = None
    while previous != source:
        previous = source
        for pattern, replacement in _ELISIONS:
            source = pattern.sub(replacement, source)
    return source


def parse_sample(source: str) -> ast.Module:
    """Parse a doc sample, tolerating documentation-only idioms.

    Raises SyntaxError if the sample is not salvageable, which is a real finding.
    """
    normalized = _strip_elisions(source)
    try:
        return ast.parse(normalized)
    except SyntaxError:
        # Dict entries are often shown without their enclosing braces.
        return ast.parse("{" + normalized + "}")


def doc_paths() -> List[pathlib.Path]:
    """Every onboarding page: the folder's Markdown files but its index, README.md."""
    return sorted(p for p in DOCS_DIR.glob("*.md") if p.name != "README.md")


def iter_blocks() -> Iterator[Block]:
    for path in doc_paths():
        text = path.read_text(encoding="utf-8")
        for match in FENCE_RE.finditer(text):
            if (match.group(1) or "").lower() != "python":
                continue
            before = text[: match.start()].rstrip()
            preceding = before.rsplit("\n", 1)[-1]
            if SKIP_MARKER in preceding:
                continue
            line = text[: match.start()].count("\n") + 1
            intro = re.split(r"\n[ \t]*\n", before)[-1]
            yield Block(path.name, line, match.group(2), intro)


ALL_BLOCKS: List[Block] = list(iter_blocks())


@functools.lru_cache(maxsize=1)
def _blocks_by_doc() -> Dict[str, List[Block]]:
    grouped: Dict[str, List[Block]] = {}
    for block in ALL_BLOCKS:
        grouped.setdefault(block.doc, []).append(block)
    return grouped


DOC_NAMES = sorted(_blocks_by_doc())

# Every doc, for checks that read prose, tables and shell blocks rather than
# python samples (some docs have no python sample at all).
ALL_DOC_NAMES = [p.name for p in doc_paths()]


def test_documentation_directory_is_present() -> None:
    """Guard against the suite silently passing because the glob found nothing."""
    assert DOCS_DIR.is_dir(), f"missing docs directory: {DOCS_DIR}"
    assert len(ALL_BLOCKS) > 100, f"expected many python samples, found {len(ALL_BLOCKS)}"


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_python_samples_parse(doc: str) -> None:
    """Every python sample is syntactically valid Python."""
    failures = []
    for block in _blocks_by_doc()[doc]:
        try:
            parse_sample(block.source)
        except SyntaxError as exc:
            failures.append(f"{block.where()}: {exc.msg}")
    assert not failures, "unparseable python samples:\n  " + "\n  ".join(failures)


# Modules the tutorials instruct the reader to create. They are absent from the
# repo on purpose, so an import of one is correct documentation rather than drift.
_TUTORIAL_MODULES: Set[str] = {
    "motet.core.commands.builtin.text_analysis",
}


def _first_party(module: str) -> bool:
    return module.split(".", 1)[0] in {"motet", "motet_sdk"}


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_first_party_imports_resolve(doc: str) -> None:
    """Every motet / motet_sdk import in a sample points at something real."""
    failures = []
    for block in _blocks_by_doc()[doc]:
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue  # reported by test_python_samples_parse
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if node.level or not _first_party(node.module):
                continue
            if node.module in _TUTORIAL_MODULES:
                continue
            try:
                module = importlib.import_module(node.module)
            except Exception as exc:  # noqa: BLE001 - any failure is a doc bug
                failures.append(f"{block.where()}: cannot import {node.module} ({type(exc).__name__})")
                continue
            for alias in node.names:
                if alias.name != "*" and not hasattr(module, alias.name):
                    failures.append(f"{block.where()}: {node.module} has no {alias.name!r}")
    assert not failures, "unresolvable first-party imports:\n  " + "\n  ".join(failures)


@functools.lru_cache(maxsize=1)
def _command_data_models() -> Dict[str, type]:
    module = importlib.import_module("motet.core.commands.command_data_classes")
    models = {}
    for name in dir(module):
        obj = getattr(module, name)
        if isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not BaseModel:
            models[name] = obj
    return models


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_command_data_keywords_exist(doc: str) -> None:
    """Keywords passed to XData(...) exist on the model.

    This is the check that matters most: extra="ignore" means a wrong keyword is
    dropped in silence rather than raising, so nothing else catches it.
    """
    models = _command_data_models()
    failures = []
    for block in _blocks_by_doc()[doc]:
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            model = models.get(node.func.id)
            if model is None:
                continue
            allowed = set(model.model_fields) | {
                alias for f in model.model_fields.values() if (alias := f.alias)
            }
            for keyword in node.keywords:
                if keyword.arg and keyword.arg not in allowed:
                    failures.append(
                        f"{block.where()}: {node.func.id}({keyword.arg}=...) "
                        f"is not a field (silently ignored at runtime)"
                    )
    assert not failures, "unknown command-data keywords:\n  " + "\n  ".join(failures)


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_context_helper_methods_exist(doc: str) -> None:
    """motet.<helper>.<method>() names a method that exists on the helper."""
    context = importlib.import_module("motet.core.commands.context")
    failures = []
    for block in _blocks_by_doc()[doc]:
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Attribute):
                continue
            inner = node.value
            if not isinstance(inner.value, ast.Name) or inner.value.id != "motet":
                continue
            helper_cls_name = _HELPER_CLASSES.get(inner.attr)
            if helper_cls_name is None:
                continue
            helper_cls = getattr(context, helper_cls_name, None)
            if helper_cls is None:
                continue
            if node.attr.startswith("_") or hasattr(helper_cls, node.attr):
                continue
            failures.append(
                f"{block.where()}: motet.{inner.attr}.{node.attr} does not exist "
                f"on {helper_cls_name}"
            )
    assert not failures, "unknown context helper methods:\n  " + "\n  ".join(failures)


def _is_command_decorator(node: ast.expr) -> bool:
    """True for @motet.command(...) and the bare @motet.command form."""
    target = node.func if isinstance(node, ast.Call) else node
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "command"
        and isinstance(target.value, ast.Name)
    )


@functools.lru_cache(maxsize=None)
def _helper_accepted_kwargs(helper_cls_name: str, method: str) -> Optional[frozenset]:
    """Keyword names a helper method accepts, or None when that cannot be told.

    A method without ``**kwargs`` accepts its declared parameters and raises
    TypeError for anything else, which a reader copying the sample hits only
    at run time. A method with ``**kwargs`` that pulls named extras out of it
    (``kwargs.get("mode")``) drops every other name on the floor — no
    TypeError, no validation error — so the flag silently does nothing.
    """
    context = importlib.import_module("motet.core.commands.context")
    helper_cls = getattr(context, helper_cls_name, None)
    func = getattr(helper_cls, method, None)
    if func is None:
        return None
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    except (OSError, TypeError, SyntaxError):
        return None

    fn = tree.body[0]
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    params = {a.arg for a in fn.args.args + fn.args.kwonlyargs} - {"self"}
    if fn.args.kwarg is None:
        return frozenset(params)

    kwarg_name = fn.args.kwarg.arg

    named: Set[str] = set()
    splat_targets: List[Optional[str]] = []
    for node in ast.walk(fn):
        # kwargs.get("name") / kwargs.pop("name")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = node.func.value
            if (
                isinstance(owner, ast.Name)
                and owner.id == kwarg_name
                and node.func.attr in {"get", "pop"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                named.add(node.args[0].value)
        # kwargs["name"]
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            if node.value.id == kwarg_name and isinstance(node.slice, ast.Constant):
                named.add(node.slice.value)
        # for k in ("a", "b"): ... kwargs[k]
        elif (
            isinstance(node, ast.For)
            and isinstance(node.target, ast.Name)
            and isinstance(node.iter, (ast.Tuple, ast.List))
        ):
            reads_loop_name = any(
                isinstance(inner, ast.Subscript)
                and isinstance(inner.value, ast.Name)
                and inner.value.id == kwarg_name
                and isinstance(inner.slice, ast.Name)
                and inner.slice.id == node.target.id
                for inner in ast.walk(node)
            )
            if reads_loop_name:
                named.update(
                    item.value for item in node.iter.elts if isinstance(item, ast.Constant)
                )
        # f(**kwargs)
        if isinstance(node, ast.Call) and any(
            k.arg is None and isinstance(k.value, ast.Name) and k.value.id == kwarg_name
            for k in node.keywords
        ):
            target = node.func
            splat_targets.append(
                target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
            )

    # Reading specific names is the deliberate contract: the helper picks what it
    # forwards to the command and drops the rest. Trust that over any splat,
    # which in these helpers is the local fallback path rather than the delegated
    # one a reader will actually hit in a worker.
    if named:
        return frozenset(params | named)

    # Otherwise the bag goes somewhere wholesale. Union the model's fields when
    # that target is a data model; stay quiet when it cannot be resolved.
    models = _command_data_models()
    accepted = set(params)
    for name in splat_targets:
        model = models.get(name) if name else None
        if model is None:
            return None
        accepted |= set(model.model_fields)
    return frozenset(accepted)


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_context_helper_kwargs_are_read(doc: str) -> None:
    """Keywords passed to motet.<helper>.<method>() are names the helper declares or reads."""
    failures = []
    for block in _blocks_by_doc()[doc]:
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            inner = node.func.value
            if not isinstance(inner, ast.Attribute) or not isinstance(inner.value, ast.Name):
                continue
            if inner.value.id != "motet":
                continue
            helper_cls_name = _HELPER_CLASSES.get(inner.attr)
            if helper_cls_name is None:
                continue
            accepted = _helper_accepted_kwargs(helper_cls_name, node.func.attr)
            if accepted is None:
                continue
            for kw in node.keywords:
                if kw.arg is None or kw.arg in accepted:
                    continue
                failures.append(
                    f"{block.where()}: motet.{inner.attr}.{node.func.attr}({kw.arg}=...) "
                    f"is not a keyword the helper takes or reads"
                )
    assert not failures, "unknown or ignored helper keywords:\n  " + "\n  ".join(failures)


# Pages teach by contrast, so a deliberately broken signature sits under a
# "wrong" marker. Flagging those would punish the docs for making the point.
_COUNTEREXAMPLE_RE = re.compile(r"❌|\bWRONG\b|\bDon't\b|\bDo not\b", re.IGNORECASE)


def _is_counterexample(lines: List[str], node: ast.AST) -> bool:
    """True when a marker just above the definition labels it as the bad way."""
    first = min(
        [node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])]
    )
    start = max(0, first - 4)
    return any(_COUNTEREXAMPLE_RE.search(line) for line in lines[start:first])


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_command_signatures_are_valid(doc: str) -> None:
    """A decorated command's first parameter is the data model, and is annotated.

    The decorator binds params[0] as the data parameter and raises
    ValueError("Data parameter '<name>' must have a type hint") without an
    annotation, so `def cmd(motet, data)` fails at import even though it reads
    naturally. Samples written that way look correct and never run.
    """
    failures = []
    for block in _blocks_by_doc()[doc]:
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue
        lines = block.source.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(_is_command_decorator(d) for d in node.decorator_list):
                continue
            if _is_counterexample(lines, node):
                continue
            params = node.args.args
            if not params:
                failures.append(f"{block.where()}: {node.name}() takes no data parameter")
                continue
            first = params[0]
            if first.arg == "motet":
                failures.append(
                    f"{block.where()}: {node.name}(motet, ...) has the parameters "
                    f"reversed; the data model must come first"
                )
            elif first.annotation is None:
                failures.append(
                    f"{block.where()}: {node.name}() data parameter "
                    f"'{first.arg}' needs a type hint"
                )
    assert not failures, "invalid command signatures:\n  " + "\n  ".join(failures)


def _imported_symbols(tree: ast.AST) -> Dict[str, Any]:
    """Map local name -> first-party object, for `from motet... import X` in a block."""
    found: Dict[str, Any] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not _first_party(node.module):
            continue
        try:
            module = importlib.import_module(node.module)
        except Exception:
            continue
        for alias in node.names:
            obj = getattr(module, alias.name, None)
            if obj is not None:
                found[alias.asname or alias.name] = obj
    return found


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_methods_on_documented_classes_exist(doc: str) -> None:
    """`m = SomeClass()` then `m.method()` names a method the class really has.

    Catches the case where the class is real and imported correctly but the
    method was invented — which reads as authoritative precisely because the
    surrounding code checks out.
    """
    failures = []
    for block in _blocks_by_doc()[doc]:
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue
        symbols = _imported_symbols(tree)
        if not symbols:
            continue

        # Locals bound directly to a constructor call of an imported class.
        instances: Dict[str, Any] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            func = node.value.func
            if not isinstance(func, ast.Name) or func.id not in symbols:
                continue
            cls = symbols[func.id]
            if not inspect.isclass(cls):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    instances[target.id] = cls

        lines = block.source.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            owner = node.func.value
            if not isinstance(owner, ast.Name) or owner.id not in instances:
                continue
            cls = instances[owner.id]
            method = node.func.attr
            if method.startswith("_") or hasattr(cls, method):
                continue
            if _is_counterexample(lines, node):
                continue
            failures.append(
                f"{block.where()}: {owner.id}.{method}() does not exist on "
                f"{cls.__name__}"
            )
    assert not failures, "unknown methods:\n  " + "\n  ".join(failures)


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_bundle_samples_keep_the_bundle_contract(doc: str) -> None:
    """A sample is bundle code unless it is introduced as runtime code.

    Bundle lint refuses an import of the runtime package and ``motet.redis``
    in bundle code, so a sample that teaches either cannot be deployed by the
    reader who copies it. The rule applied is the lint's own.
    """
    from motet.core.bundles.bundle_lint import _lint_bundle_contract

    failures = []
    for block in _blocks_by_doc()[doc]:
        if block.is_runtime_code():
            continue
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue  # reported by test_python_samples_parse
        for error in _lint_bundle_contract(block.where(), tree):
            failures.append(f"{block.doc}:{block.line + error.line}: {error.message}")
    assert not failures, (
        "bundle samples break the bundle contract (rewrite them to motet_sdk, or say "
        "'runtime code' in the paragraph above a sample meant for the runtime):\n  "
        + "\n  ".join(failures)
    )


# The tutorials a first-time author copies from. Their bundle samples pass every
# per-file check `motet bundle lint` makes, not only the bundle contract.
TUTORIAL_DOCS = ("building-your-first-command.md", "your-first-bundle.md")


# The tutorial an agent builder starts from. Its bundle is written as files: each
# yaml sample whose first line is a ``# path`` comment is that file.
AGENT_TUTORIAL = "build-your-first-agent.md"
_YAML_FILE_RE = re.compile(r"^```yaml\n# ([\w./-]+)\n(.*?)^```", re.S | re.M)


def test_first_agent_tutorial_bundle_passes_lint() -> None:
    """The bundle the first-agent tutorial has the reader write passes ``motet bundle lint``."""
    from motet_sdk.bundle_build import check

    text = (DOCS_DIR / AGENT_TUTORIAL).read_text(encoding="utf-8")
    files = {path: body.encode("utf-8") for path, body in _YAML_FILE_RE.findall(text)}
    assert set(files) == {"manifest.yaml", "agents/agents.yaml"}, sorted(files)
    step = check.lint(files)
    assert step["ok"], step["errors"]


@pytest.mark.parametrize("doc", TUTORIAL_DOCS)
def test_tutorial_samples_pass_bundle_lint(doc: str) -> None:
    """A tutorial sample copied into a bundle passes ``motet bundle lint``.

    The platform's per-file rules (docstrings on commands, tools and data
    models, safety) and the SDK's contract (names imported from motet_sdk,
    ``@motet.tool`` with a description) both apply.
    """
    from motet.core.bundles.bundle_lint import _lint_python_file
    from motet_sdk.bundle_build.contract import python_errors

    failures = []
    for block in _blocks_by_doc()[doc]:
        if block.is_runtime_code():
            continue
        source = _strip_elisions(block.source)
        for error in _lint_python_file(block.where(), source):
            if error.severity == "error":
                failures.append(f"{block.doc}:{block.line + error.line}: {error.message}")
        for error in python_errors(block.where(), source.encode("utf-8")):
            failures.append(f"{block.doc}:{block.line + error['line']}: {error['message']}")
    assert not failures, "tutorial samples fail bundle lint as written:\n  " + "\n  ".join(failures)


def test_runtime_label_is_read_from_the_paragraph_above_the_fence() -> None:
    """The label is the paragraph directly above the fence, and nothing further up."""
    labelled = Block("doc.md", 1, "", "Runtime code builds the step in Python:")
    inline = Block("doc.md", 1, "", "**Creating accounts** (runtime code, for an operator script):")
    unlabelled = Block("doc.md", 1, "", "Run the workflow by its id:")
    assert labelled.is_runtime_code()
    assert inline.is_runtime_code()
    assert not unlabelled.is_runtime_code()


@functools.lru_cache(maxsize=None)
def _core_command_fields(command_type: str) -> Optional[frozenset]:
    """Field names of a ``core.*`` command's data model; None when it cannot be resolved."""
    if not command_type.startswith("core."):
        return None
    registry = importlib.import_module("motet.core.commands.command_type_registry")
    distributed = importlib.import_module("motet.core.commands.distributed")
    distributed.DistributedCommand._ensure_commands_registered()
    registration = registry.command_type_registry.get(command_type)
    model = getattr(registration, "data_class", None)
    fields = getattr(model, "model_fields", None)
    if not fields:
        return None
    return frozenset(fields) | frozenset(f.alias for f in fields.values() if f.alias)


def _is_context_helper_call(node: ast.AST, helper: str, method: str) -> bool:
    """True for a ``motet.<helper>.<method>(...)`` call."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    owner = node.func.value
    return (
        node.func.attr == method
        and isinstance(owner, ast.Attribute)
        and owner.attr == helper
        and isinstance(owner.value, ast.Name)
        and owner.value.id == "motet"
    )


def _constant_string(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _named_command_payloads(tree: ast.AST) -> Iterator[Tuple[str, ast.Dict]]:
    """Yield (command name, data dict) for each way a sample passes data by name.

    Covers ``motet.commands.run(name, {...})``, ``motet.schedules.create(name,
    {...}, ...)``, and a handle from ``motet.commands.get(name)`` passed to
    do / maybe / apply or paired with its data in a join / dispatch tuple.
    """
    handles: Dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_context_helper_call(node.value, "commands", "get"):
            name = _constant_string(node.value.args[0]) if node.value.args else None
            if name:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        handles[target.id] = name

    for node in ast.walk(tree):
        if isinstance(node, ast.Tuple) and len(node.elts) == 2:
            first, second = node.elts
            if isinstance(first, ast.Name) and first.id in handles and isinstance(second, ast.Dict):
                yield handles[first.id], second
            continue
        if not isinstance(node, ast.Call):
            continue
        keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        first = node.args[0] if node.args else None
        second = node.args[1] if len(node.args) > 1 else None

        if _is_context_helper_call(node, "commands", "run"):
            name, data = _constant_string(first), second or keywords.get("data")
        elif _is_context_helper_call(node, "schedules", "create"):
            name = _constant_string(first or keywords.get("target_command_type"))
            data = second or keywords.get("target_command_data")
        elif (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in {"do", "maybe", "apply"}
            and isinstance(first, ast.Name)
            and first.id in handles
        ):
            name = handles[first.id]
            data = second or keywords.get("data") or keywords.get("inputs")
        else:
            continue

        if not name:
            continue
        if isinstance(data, ast.Dict):
            yield name, data
        elif isinstance(data, ast.List):
            for item in data.elts:
                if isinstance(item, ast.Dict):
                    yield name, item


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_named_command_data_keys_exist(doc: str) -> None:
    """Keys in the data dict passed to a ``core.*`` command by name are model fields.

    Bundle code passes a dict where runtime code builds ``XData(...)``. The
    data model still ignores what it does not define, so a wrong key in the
    dict is dropped in silence exactly as a wrong keyword is.
    """
    failures = []
    for block in _blocks_by_doc()[doc]:
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue
        for name, data in _named_command_payloads(tree):
            allowed = _core_command_fields(name)
            if allowed is None:
                continue
            for key in data.keys:
                value = _constant_string(key)
                if value is not None and value not in allowed:
                    failures.append(
                        f"{block.where()}: {name} data has no field {value!r} "
                        f"(silently ignored at runtime)"
                    )
    assert not failures, "unknown command-data keys:\n  " + "\n  ".join(failures)


_ENV_RE = re.compile(r"\bMOTET_[A-Z0-9_]+\b")

# `$MOTET_API` in a curl sample is a shell variable the reader exports for
# convenience, not a setting the runtime reads.
_SHELL_ENV_RE = re.compile(r"\$\{?MOTET_[A-Z0-9_]+")

# Families whose full names are assembled at runtime from a user-chosen suffix,
# so no complete literal ever appears in source (e.g. MOTET_IMAGE_STACK_<NAME>).
_DYNAMIC_ENV_PREFIXES = ("MOTET_IMAGE_STACK_",)

_ENV_SOURCE_DIRS = ("motet", "motet-sdk", "tests", "scripts", "hosting")
_ENV_SOURCE_FILES = ("docker-compose.distributed.yml", "docker-compose.test.yml")


@functools.lru_cache(maxsize=1)
def _known_env_vars() -> Set[str]:
    """Names settable as MOTET_*, from settings fields plus literals in source.

    Both sources are required. Pydantic's ``env_prefix="MOTET_"`` means a
    settings-backed variable never appears literally anywhere in the tree, while
    plenty of others are read straight from os.environ and have no field.
    """
    known: Set[str] = set()

    config = importlib.import_module("motet.core.config")
    for attr in dir(config):
        obj = getattr(config, attr)
        fields = getattr(obj, "model_fields", None)
        if isinstance(obj, type) and fields:
            known |= {f"MOTET_{name.upper()}" for name in fields}

    for directory in _ENV_SOURCE_DIRS:
        root = REPO_ROOT / directory
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            known |= set(_ENV_RE.findall(path.read_text(encoding="utf-8", errors="ignore")))
    for name in _ENV_SOURCE_FILES:
        candidate = REPO_ROOT / name
        if candidate.exists():
            known |= set(_ENV_RE.findall(candidate.read_text(encoding="utf-8", errors="ignore")))
    return known


@pytest.mark.parametrize("doc", ALL_DOC_NAMES)
def test_env_vars_are_real(doc: str) -> None:
    """Every MOTET_* variable named in a doc is settable somewhere in the runtime."""
    known = _known_env_vars()
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    shell_vars = {m.lstrip("${") for m in _SHELL_ENV_RE.findall(text)}

    unknown = sorted(
        {
            name
            for name in _ENV_RE.findall(text)
            if name not in known
            and name not in shell_vars
            and not name.startswith(_DYNAMIC_ENV_PREFIXES)
        }
    )
    assert not unknown, (
        f"{doc} documents MOTET_* variables that no runtime code reads:\n  "
        + "\n  ".join(unknown)
    )


_BUILTIN_TOOL_DIR = REPO_ROOT / "motet" / "core" / "tools" / "builtin"
_TOOL_SCHEMA_RE = re.compile(
    r"class \w*(?:Params|Schema)\w*\(BaseModel\):\n(.*?)(?=\n(?:class |def |@))", re.S
)
_TOOL_FIELD_RE = re.compile(r"^\s{4}(\w+)\s*:", re.M)


@functools.lru_cache(maxsize=None)
def _builtin_tool_params(tool: str) -> Optional[frozenset]:
    """Parameter names on a builtin tool's Pydantic schema, or None if it has none."""
    path = _BUILTIN_TOOL_DIR / f"{tool}.py"
    if not path.exists():
        return None
    match = _TOOL_SCHEMA_RE.search(path.read_text(encoding="utf-8"))
    if not match:
        return None
    return frozenset(_TOOL_FIELD_RE.findall(match.group(1)))


@pytest.mark.parametrize("doc", DOC_NAMES)
def test_builtin_tool_parameters_exist(doc: str) -> None:
    """Parameters passed to a `core.*` builtin tool are real fields on its schema.

    A wrong key here fails at call time rather than import time, so nothing else
    in this suite would notice it. Only the top-level keys of the parameter dict
    are checked — a nested dict belongs to the target tool, as with the inner
    ``parameters`` of a ``core.tool_call``. A name passed to
    ``motet.commands.run`` or ``motet.schedules.create`` is a command, which
    test_named_command_data_keys_exist checks against the command's data model.
    """
    problems: List[str] = []

    for block in _blocks_by_doc()[doc]:
        try:
            tree = parse_sample(block.source)
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and len(node.args) >= 2):
                continue
            if _is_context_helper_call(node, "commands", "run") or _is_context_helper_call(
                node, "schedules", "create"
            ):
                continue
            target, params = node.args[0], node.args[1]
            if not (isinstance(target, ast.Constant) and isinstance(target.value, str)):
                continue
            if not target.value.startswith("core."):
                continue
            if not isinstance(params, ast.Dict):
                continue

            accepted = _builtin_tool_params(target.value.removeprefix("core."))
            if not accepted:
                continue
            for key in params.keys:
                if isinstance(key, ast.Constant) and key.value not in accepted:
                    problems.append(
                        f"{block.where()}: {target.value}({key.value}=...) "
                        f"— accepts {sorted(accepted)}"
                    )

    assert not problems, (
        f"{doc} passes parameters no builtin tool schema declares:\n  "
        + "\n  ".join(sorted(set(problems)))
    )


_ROUTE_ROW_RE = re.compile(r"\|\s*`?(GET|POST|PUT|PATCH|DELETE)`?\s*\|\s*`([^`]+)`")
_PATH_PARAM_RE = re.compile(r"\{[^}]+\}")


@functools.lru_cache(maxsize=1)
def _declared_routes() -> Set[Tuple[str, str]]:
    """Every (method, path) declared by an @router.<verb> decorator under interfaces/api."""
    routes: Set[Tuple[str, str]] = set()
    api_dir = REPO_ROOT / "motet" / "interfaces" / "api"
    for path in api_dir.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue

        prefix = ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "APIRouter":
                for kw in node.keywords:
                    if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                        prefix = str(kw.value.value)

        for node in ast.walk(tree):
            for dec in getattr(node, "decorator_list", []):
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                method = dec.func.attr.upper()
                if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                    continue
                if dec.args and isinstance(dec.args[0], ast.Constant):
                    routes.add((method, prefix + str(dec.args[0].value)))
    return routes


def _normalize_route(path: str) -> str:
    """Collapse path parameter names so {id} and {schedule_id} compare equal."""
    return _PATH_PARAM_RE.sub("{}", path.rstrip("/"))


@pytest.mark.parametrize("doc", ALL_DOC_NAMES)
def test_documented_endpoints_exist(doc: str) -> None:
    """Every `| METHOD | /api/... |` table row corresponds to a declared route.

    Endpoint tables are the part of the docs a reader is most likely to copy
    verbatim into a client, so a path that drifted is an integration failure
    rather than a cosmetic error.
    """
    declared = {(m, _normalize_route(p)) for m, p in _declared_routes()}
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")

    missing = sorted(
        f"{method} {path}"
        for method, path in _ROUTE_ROW_RE.findall(text)
        if path.startswith("/api/") and (method, _normalize_route(path)) not in declared
    )
    assert not missing, (
        f"{doc} documents endpoints with no matching route under "
        f"motet/interfaces/api:\n  " + "\n  ".join(missing)
    )


_BASH_BLOCK_RE = re.compile(r"```(?:bash|shell|sh)\n(.*?)^```", re.S | re.M)
_CONTINUATION_RE = re.compile(r"\\\n\s*")
# A URL, or a path on the API URL samples read from the environment.
_URL_RE = re.compile(r"(?:https?://|\$\{?MOTET_API_URL\}?)[^\s'\"\\]*")
_API_URL_VAR_RE = re.compile(r"^\$\{?MOTET_API_URL\}?")


def _url_path(url: str) -> str:
    """The path of a sample URL; ``$MOTET_API_URL`` stands for the API's origin."""
    return urlsplit(_API_URL_VAR_RE.sub("http://api", url)).path
_METHOD_FLAG_RE = re.compile(r"-X\s+(GET|POST|PUT|PATCH|DELETE)")
_BODY_FLAG_RE = re.compile(
    r"(?:^|\s)(?:-d|--data(?:-raw|-binary)?|-F|--form)\s"
)


def _route_matchers() -> List[Tuple[str, "re.Pattern[str]"]]:
    """Declared routes as regexes, {param} widened to match any value."""
    matchers = []
    for method, path in _declared_routes():
        parts = [
            re.escape(p) for p in _PATH_PARAM_RE.split(path.rstrip("/"))
        ]
        pattern = "^" + "[^/]+".join(parts) + "/?$"
        matchers.append((method, re.compile(pattern)))
    return matchers


@pytest.mark.parametrize("doc", ALL_DOC_NAMES)
def test_curl_endpoints_exist(doc: str) -> None:
    """Every curl against /api/... in a shell block hits a declared route.

    The endpoint tables were already checked, but the copy-paste examples were
    not, and those are the ones a reader actually runs. This is the check that
    catches a path invented for the prose rather than read off the router.
    """
    matchers = _route_matchers()
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")

    missing = []
    for block in _BASH_BLOCK_RE.findall(text):
        for line in _CONTINUATION_RE.sub(" ", block).splitlines():
            if "curl" not in line:
                continue
            url = _URL_RE.search(line)
            if not url:
                continue
            path = _url_path(url.group(0)).rstrip("/")
            if not path.startswith("/api/"):
                continue
            method_flag = _METHOD_FLAG_RE.search(line)
            if method_flag:
                method = method_flag.group(1)
            elif _BODY_FLAG_RE.search(line):
                method = "POST"  # curl's default once it is given a body
            else:
                # No method to infer. Illustrative examples (TLS, auth
                # headers) omit it, so only check the path exists.
                method = None

            matched = any(
                (method is None or m == method) and p.match(path)
                for m, p in matchers
            )
            if not matched:
                missing.append(f"{method or 'ANY'} {path}")

    assert not missing, (
        f"{doc} has curl examples with no matching route under "
        f"motet/interfaces/api:\n  " + "\n  ".join(sorted(set(missing)))
    )


# Any fence, indented ones (inside a list) included.
_ANY_FENCE_RE = re.compile(r"^[ \t]*```(\w*)[^\n]*\n(.*?)^[ \t]*```", re.S | re.M)
_LOCAL_API_RE = re.compile(r"\b(?:localhost|127\.0\.0\.1):8000\b")
_SETS_API_URL_RE = re.compile(r"\bMOTET_API_URL=")
# A reverse proxy's upstream is the API's own address on its host, not a URL a
# client calls.
_UPSTREAM_FENCES = frozenset({"nginx"})


@pytest.mark.parametrize("doc", ALL_DOC_NAMES)
def test_samples_read_the_api_url(doc: str) -> None:
    """No sample hard-codes the local stack's address.

    Samples call the API at ``$MOTET_API_URL`` (``os.environ["MOTET_API_URL"]``,
    ``process.env.MOTET_API_URL``), which the quick start sets once for the
    local stack or a hosted one. A sample copied from a public page that names
    ``localhost:8000`` calls a port the reader does not have. The one line that
    may name it is the one that sets ``MOTET_API_URL``.
    """
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    hard_coded = []
    for match in _ANY_FENCE_RE.finditer(text):
        if match.group(1).lower() in _UPSTREAM_FENCES:
            continue
        start = text[: match.start(2)].count("\n") + 1
        for offset, line in enumerate(match.group(2).splitlines()):
            if _LOCAL_API_RE.search(line) and not _SETS_API_URL_RE.search(line):
                hard_coded.append(f"{doc}:{start + offset}: {line.strip()}")
    assert not hard_coded, (
        "Samples name the local stack's address; use $MOTET_API_URL "
        "(quick-start-guide.md, The API URL):\n  " + "\n  ".join(hard_coded)
    )


# ---------------------------------------------------------------------------
# The chat stream reference in 13 against the server that sends it.
#
# The reference is one heading and one field table per event. Event names come
# from the chat route's SSE generator; fields come from the code that builds
# each event: the route itself (token, thinking, turn), the public error
# contract (error), the usage builder, and every ``stream_event(...)`` producer
# and ``{"event": ...}`` literal the orchestrator yields. All of it is read
# with ``ast`` except two pure builders, which are called.
# ---------------------------------------------------------------------------

STREAM_DOC = "chat-stream-reference.md"
_CHAT_ROUTE = REPO_ROOT / "motet" / "interfaces" / "api" / "v1" / "chat.py"
# The one frame builder chat and the task stream route share.
_FRAME_BUILDER = REPO_ROOT / "motet" / "interfaces" / "api" / "shared" / "client_frames.py"
# The reader's record-to-event mapping, shared by chat and the task stream route.
_ORCHESTRATOR = REPO_ROOT / "motet" / "core" / "orchestration" / "stream_entries.py"
_STREAMING_CONTEXT = REPO_ROOT / "motet" / "core" / "commands" / "context" / "streaming.py"

_EVENT_HEADING_RE = re.compile(r"^### `(\w+)`\s*$", re.M)
_TABLE_FIELD_RE = re.compile(r"^\|\s*`(\w+)`\s*\|", re.M)

# Fields the route copies onto every frame from the task stream.
_AGENT_FIELDS = frozenset({"agent_id", "parent_agent_id"})

# Frames the chat route yields itself (``chat._turn_frames``), not built by ``client_frame`` from a
# stream record: ``task_created`` is the turn's first frame, its task id alone, no agent fields.
_ROUTE_MADE_FRAMES = {"task_created": frozenset({"task_id"})}

# Events whose body is an open object built elsewhere; the table names its
# top-level keys but they are not resolvable from a literal.
_OPEN_BODIES = {"conversation_analyzed": "the turn hook's analysis result"}


def _stream_reference() -> Dict[str, Set[str]]:
    """Event -> documented field names, from the chat stream reference: the page is the reference."""
    path = DOCS_DIR / STREAM_DOC
    if not path.is_file():
        return {}  # reported by test_stream_reference_names_every_event_the_chat_route_sends
    section = path.read_text(encoding="utf-8")

    events: Dict[str, Set[str]] = {}
    headings = list(_EVENT_HEADING_RE.finditer(section))
    for i, heading in enumerate(headings):
        stop = headings[i + 1].start() if i + 1 < len(headings) else len(section)
        body = section[heading.end() : stop]
        # The first table under the heading is the field table; later tables
        # (stop_reason values, error codes) describe values, not fields.
        table = re.search(r"(?:^\|.*\n)+", body, re.M)
        events[heading.group(1)] = set(_TABLE_FIELD_RE.findall(table.group(0))) if table else set()
    return events


def _event_name_compare(node: ast.AST, module_sets: Dict[str, Set[str]]) -> Set[str]:
    """Names in tests like ``ev.get("event") == "x"`` or ``ev.get("event") in _SET``."""
    names: Set[str] = set()
    for compare in ast.walk(node):
        if not isinstance(compare, ast.Compare):
            continue
        left = compare.left
        if not (
            isinstance(left, ast.Call)
            and isinstance(left.func, ast.Attribute)
            and left.func.attr == "get"
            and left.args
            and _constant_string(left.args[0]) == "event"
        ):
            continue
        for op, right in zip(compare.ops, compare.comparators):
            if isinstance(op, ast.Eq) and _constant_string(right):
                names.add(right.value)
            elif isinstance(op, ast.In) and isinstance(right, ast.Name):
                names |= module_sets.get(right.id, set())
    return names


def _module_string_sets(tree: ast.Module) -> Dict[str, Set[str]]:
    """Module-level ``NAME = frozenset({...})`` / set literals of strings."""
    found: Dict[str, Set[str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name):
            found[target.id] = {
                c.value for c in ast.walk(node.value) if isinstance(c, ast.Constant) and isinstance(c.value, str)
            }
    return found


def _function(tree: ast.AST, name: str) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


@functools.lru_cache(maxsize=1)
def _chat_sse_branches() -> Dict[str, ast.Module]:
    """Event name -> the body of the ``client_frame`` branch that returns its frame.

    ``client_frame`` builds every frame the chat route sends, over SSE and
    the WebSocket alike, and the task stream route's.
    """
    tree = ast.parse(_FRAME_BUILDER.read_text(encoding="utf-8"))
    # The frame builder tests against its own tables and the reader's (``DATA_EVENTS``).
    module_sets = {**_module_string_sets(ast.parse(_ORCHESTRATOR.read_text(encoding="utf-8"))),
                   **_module_string_sets(tree)}
    builder = _function(tree, "client_frame")
    branches: Dict[str, ast.Module] = {}
    for node in ast.walk(builder):
        if not isinstance(node, ast.If):
            continue
        if not any(
            isinstance(n, ast.Return) and n.value is not None
            for stmt in node.body
            for n in ast.walk(stmt)
        ):
            continue
        for name in _event_name_compare(node.test, module_sets):
            branches[name] = ast.Module(body=node.body, type_ignores=[])
    return branches


def _chat_sse_events() -> frozenset:
    """Every event name the chat route can send (SSE and WebSocket alike)."""
    return frozenset(_chat_sse_branches()) | frozenset(_ROUTE_MADE_FRAMES)


def _dict_literal_keys(node: ast.AST) -> Optional[Set[str]]:
    """Constant keys of a dict literal or ``dict(k=...)``; None when it is neither."""
    if isinstance(node, ast.Dict):
        keys: Set[str] = set()
        for key, value in zip(node.keys, node.values):
            if key is None:
                keys |= _dict_literal_keys(value) or set()
            elif _constant_string(key):
                keys.add(key.value)
        return keys
    if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "dict":
        return {kw.arg for kw in node.keywords if kw.arg}
    return None


def _keys_of_name(name: str, function: ast.AST, before_line: int) -> Optional[Set[str]]:
    """Keys a local dict holds at a line: its last literal assignment plus later item writes."""
    assigned_at, keys = None, None
    for node in ast.walk(function):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        value = getattr(node, "value", None)
        if value is None or node.lineno >= before_line:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            literal = _dict_literal_keys(value)
            if literal is not None and (assigned_at is None or node.lineno > assigned_at):
                assigned_at, keys = node.lineno, set(literal)
    if keys is None:
        return None
    for node in ast.walk(function):
        if not isinstance(node, ast.Assign) or not (assigned_at < node.lineno < before_line):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == name
                and _constant_string(target.slice)
            ):
                keys.add(target.slice.value)
    return keys


@functools.lru_cache(maxsize=1)
def _stream_event_producers() -> Dict[str, List[Optional[frozenset]]]:
    """Event name -> keys each ``motet.stream_event(name, ...)`` call sends (None: unresolvable)."""
    producers: Dict[str, List[Optional[frozenset]]] = {}
    for path in (REPO_ROOT / "motet").rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(function):
                if not (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "stream_event"
                    and call.args
                    and _constant_string(call.args[0])
                ):
                    continue
                keys: Optional[Set[str]] = set()
                for kw in call.keywords:
                    if kw.arg == "stream_key":
                        continue
                    value = kw.value
                    if kw.arg == "data" and isinstance(value, ast.Call) and getattr(value.func, "attr", "") == "dumps":
                        value = value.args[0]  # the body is the JSON object in `data`
                    elif kw.arg is not None:
                        keys.add(kw.arg)
                        continue
                    resolved = (
                        _keys_of_name(value.id, function, call.lineno)
                        if isinstance(value, ast.Name)
                        else _dict_literal_keys(value)
                    )
                    if resolved is None:
                        keys = None
                        break
                    keys |= resolved
                # One function may emit the same name more than once; those
                # nested in another call are the same event (e.g. a helper).
                producers.setdefault(call.args[0].value, []).append(
                    frozenset(keys) if keys is not None else None
                )
    return producers


@functools.lru_cache(maxsize=1)
def _orchestrator_event_literals() -> Dict[str, Set[str]]:
    """Event name -> keys of ``{"event": name, ...}`` literals the orchestrator yields."""
    found: Dict[str, Set[str]] = {}
    for node in ast.walk(ast.parse(_ORCHESTRATOR.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Dict):
            continue
        pairs = dict(zip([_constant_string(k) for k in node.keys], node.values))
        name = _constant_string(pairs.get("event"))
        if name:
            found.setdefault(name, set()).update((_dict_literal_keys(node) or set()) - {"event"})
    return found


@functools.lru_cache(maxsize=1)
def _reader_named_events() -> frozenset:
    """Events the stream reader's mapping rebuilds by name; the rest pass through with the record's extras."""
    tree = ast.parse(_ORCHESTRATOR.read_text(encoding="utf-8"))
    module_sets = _module_string_sets(tree)
    reader = _function(tree, "entry_event")
    names = set()
    for node in ast.walk(reader):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "event":
            for op, right in zip(node.ops, node.comparators):
                if isinstance(op, ast.Eq) and _constant_string(right):
                    names.add(right.value)
                elif isinstance(op, ast.In) and isinstance(right, (ast.Tuple, ast.List, ast.Set)):
                    names.update(e.value for e in right.elts if _constant_string(e))
                elif isinstance(op, ast.In) and isinstance(right, ast.Name):
                    names.update(module_sets.get(right.id, set()))
    return frozenset(names)


@functools.lru_cache(maxsize=1)
def _task_stream_record_fields() -> frozenset:
    """Plaintext fields every task stream record carries (``plaintext_fields`` in the context)."""
    function = _function(ast.parse(_STREAMING_CONTEXT.read_text(encoding="utf-8")), "_stream_event_raw")
    keys = _keys_of_name("plaintext_fields", function, 10**9)
    assert keys, "plaintext_fields literal not found in _stream_event_raw"
    return frozenset(keys - {"event"})


def _route_built_body(branch: ast.AST) -> Optional[Set[str]]:
    """Keys of the body literal the route builds itself for an event, if it does."""
    for node in ast.walk(branch):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") in {
            "_sse_line",
            "_with_agent_fields",
        }:
            for arg in node.args:
                keys = _dict_literal_keys(arg)
                if keys:
                    return keys
    return None


def _route_adds_task_id(branch: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Subscript) and _constant_string(node.slice) == "task_id"
        for node in ast.walk(branch)
    )


def _expected_event_fields(name: str) -> Optional[Set[str]]:
    """The fields the server can put on a frame, or None when the body is open."""
    if name == "error":
        from motet.core.commands.public_errors import PublicErrorCode, public_error

        body = public_error(PublicErrorCode.COMMAND_FAILED, message="m", error_type="ValueError").sse_body()
        return set(body) | {"task_id"} | _AGENT_FIELDS
    if name == "usage":
        from motet.core.reasoning.react.loop_results import empty_usage_accumulator, usage_stream_fields

        return set(usage_stream_fields({**empty_usage_accumulator(), "cost_usd": 0.01})) | _AGENT_FIELDS
    if name == "task_end":
        # The worker's last frame on a task that is not a turn: every field end_payload can put on it.
        from motet.core.distributed import task_stream as ts

        big = {"status": "success", "data": {"rows": "x" * (ts.END_RESULT_CAP_BYTES + 1)}}
        paused = {"status": "success", "data": {"suspended": True, "workflow_run_id": "wr", "suspend_reason": "r"}}
        bodies = (
            ts.end_payload("t", ts.COMPLETED, result={"status": "success", "data": {"a": 1}}),
            ts.end_payload("t", ts.COMPLETED, result=big),
            ts.end_payload("t", ts.FAILED, "ValueError", "m"),
            ts.end_payload("t", ts.CANCELLED),
            ts.end_payload("t", ts.PAUSED, result=paused),
        )
        return {key for body in bodies for key in body} | _AGENT_FIELDS
    if name == "activity":
        # The runtime's activity writer, for every status a row can have.
        import json as _json
        from types import SimpleNamespace

        from motet.core.commands.activity import note_activity_model, write_activity

        sent: List[Dict[str, Any]] = []
        writer = SimpleNamespace(
            command_id="c1", task_id="t1", tenant_id="acme", stream_key="acme:task:t1:response",
            metadata={"agentic_loop_iteration": 2},
            stream_event=lambda event, stream_key=None, **fields: sent.append(_json.loads(fields["data"])),
        )
        write_activity(writer, label="Calling the model", status="running", detail="Preparing core.code_shell")
        note_activity_model(writer, "Calling the model", "claude-haiku-5-5")
        write_activity(writer, label="Calling the model", status="done", duration_ms=10)
        write_activity(writer, label="Calling the model", status="failed", duration_ms=10, error=ValueError("x"))
        return {key for body in sent for key in body} | _AGENT_FIELDS
    if name == "steered":
        # Written by the chat route onto the running turn's stream, for every client that reads it.
        from motet.core.conversations.inbox import Owner
        from motet.interfaces.api.shared.turn_delivery import Delivery

        return set(Delivery("joined", Owner("t", "p", "u"), "c", "m").steered_body()) | _AGENT_FIELDS
    if name in _ROUTE_MADE_FRAMES:
        return set(_ROUTE_MADE_FRAMES[name])
    if name in _OPEN_BODIES:
        return None

    branch = _chat_sse_branches()[name]
    built = _route_built_body(branch)
    if built is not None:
        return built | _AGENT_FIELDS

    produced: Set[str] = set()
    for keys in _stream_event_producers().get(name, []):
        if keys is None:
            return None
        produced |= keys
    produced |= _orchestrator_event_literals().get(name, set())
    if name not in _reader_named_events():
        produced |= _task_stream_record_fields()
    if _route_adds_task_id(branch):
        produced.add("task_id")
    return (produced - _AGENT_FIELDS) | _AGENT_FIELDS


def test_stream_reference_names_every_event_the_chat_route_sends() -> None:
    """The chat stream reference has a table for each event the chat SSE route sends, and no other."""
    documented = _stream_reference()
    assert documented, f"{STREAM_DOC} is missing, or has no table per event"
    sent = set(_chat_sse_events())
    assert len(sent) > 10, f"found only {sorted(sent)} in the chat route; the AST walk is broken"

    missing = sorted(sent - set(documented))
    invented = sorted(set(documented) - sent)
    assert not missing and not invented, (
        f"{STREAM_DOC} chat stream reference does not match {_CHAT_ROUTE.relative_to(REPO_ROOT)}:\n"
        f"  sent but not documented: {missing}\n  documented but never sent: {invented}"
    )


def test_every_chat_frame_has_a_producer() -> None:
    """The route sends no frame that nothing produces: a dead branch fails here."""
    produced = set(_stream_event_producers()) | set(_orchestrator_event_literals()) | set(_ROUTE_MADE_FRAMES) | {"steered"}
    dead = sorted(set(_chat_sse_events()) - produced)
    assert not dead, f"the chat route forwards {dead}, but no stream_event call or orchestrator event produces them"


def test_route_made_frames_are_yielded_by_the_chat_route() -> None:
    """A frame the route makes itself must be yielded by ``_turn_frames`` with the fields its table names."""
    tree = ast.parse(_CHAT_ROUTE.read_text(encoding="utf-8"))
    yielded: Dict[str, Set[str]] = {}
    for node in ast.walk(_function(tree, "_turn_frames")):
        value = node.value if isinstance(node, ast.Yield) else None
        if isinstance(value, ast.Tuple) and value.elts and _constant_string(value.elts[0]):
            body = _dict_literal_keys(value.elts[1]) if len(value.elts) > 1 else None
            if body is not None:
                yielded[value.elts[0].value] = body
    for name, fields in _ROUTE_MADE_FRAMES.items():
        assert yielded.get(name) == set(fields), f"chat._turn_frames does not yield `{name}` with {sorted(fields)}: {yielded}"


@pytest.mark.parametrize("event", sorted(_stream_reference()))
def test_stream_reference_fields_match_the_server(event: str) -> None:
    """Each event's field table names exactly the fields its producers and the route send."""
    documented = _stream_reference()[event]
    expected = _expected_event_fields(event)
    if expected is None:
        pytest.skip(f"{event}: {_OPEN_BODIES.get(event, 'a producer builds its body dynamically')}")
    assert documented == expected, (
        f"{STREAM_DOC} `{event}` table drifted from the server:\n"
        f"  sent but not documented: {sorted(expected - documented)}\n"
        f"  documented but never sent: {sorted(documented - expected)}"
    )


def test_stream_field_extraction_reads_known_producers() -> None:
    """Guard the extractor: if these stop resolving, the field check above goes quiet."""
    assert _expected_event_fields("tool_execution_started") == (
        {"tool_name", "tool_call_id", "label", "workflow_id", "workflow_step_id", "background"} | _AGENT_FIELDS
    )
    assert {"content", "stop_reason", "media", "task_id"} <= (_expected_event_fields("end") or set())
    assert _expected_event_fields("agent_turn_start") == {"task_id"} | _AGENT_FIELDS
    assert {"error", "code", "retryable", "error_ref"} <= (_expected_event_fields("tool_execution_failed") or set())
    assert _expected_event_fields("token") == {"t"} | _AGENT_FIELDS
    # A passthrough event (one the reader does not rebuild) would carry the record's fields.
    assert {"tenant_id", "command_id", "timestamp"} <= _task_stream_record_fields()


# Ids and fields a chat client must never receive: internal routing ids
# would freeze into the public contract, and raw error fields carry
# exception text (addresses, paths, SQL, a third party's error body).
_INTERNAL_FRAME_FIELDS = frozenset(
    {"tenant_id", "project_id", "command_id", "principal_id", "worker_id", "timestamp",
     "error_message", "error_type", "traceback", "exception", "stack_trace", "error_summary"}
)


def test_motets_own_event_names_are_documented_frames_or_never_forwarded() -> None:
    """A task stream forwards a command's own event names (``custom_frame``), so every name Motet's code itself
    writes must be either a documented frame or reserved: an internal lifecycle event must not reach a watcher."""
    from motet.interfaces.api.shared.client_frames import client_frame

    documented = set(_chat_sse_events())
    leaked = sorted(
        name for name in _stream_event_producers()
        if name not in documented and client_frame({"event": name, "x": 1}, "task", custom=True) is not None
    )
    assert leaked == [], f"reserve these in motet_sdk.streams.MOTET_STREAM_EVENTS (or a prefix): {leaked}"


@pytest.mark.parametrize("event", sorted(_chat_sse_events()))
def test_no_chat_frame_carries_internal_ids_or_error_text(event: str) -> None:
    """Every frame the chat route sends is free of internal ids and raw error fields.

    Fields come from the same producers and route code as the reference
    check, so a new event type, a new producer keyword, or a passthrough of
    the task stream record fails here. ``error_type`` is allowed on the
    ``error`` frame and a failed ``task_end`` only, where it is a command's
    exception type for ``command_failed`` (the same public error contract).
    """
    fields = _expected_event_fields(event)
    if fields is None:
        pytest.skip(f"{event}: a producer builds its body dynamically")
    allowed = {"error_type"} if event in ("error", "task_end") else set()
    leaked = sorted((fields & _INTERNAL_FRAME_FIELDS) - allowed)
    assert not leaked, f"chat frame `{event}` carries internal fields {leaked}"


# ---------------------------------------------------------------------------
# Credentials, headers and request bodies in HTTP samples.
# ---------------------------------------------------------------------------

_API_DIR = REPO_ROOT / "motet" / "interfaces" / "api"
_HTTP_APP = REPO_ROOT / "motet" / "interfaces" / "http.py"
_AUTH_IDENTIFIER_RE = re.compile(r"principal|^require_|^get_current|verify|signature|authenticate", re.IGNORECASE)
_API_PATH_IN_TEXT_RE = re.compile(r"""(?:https?://[^\s'"\\/]+|\$\{?\w+\}?)?(/api/v1/[^\s'"\\?`]*)""")
_CLIENT_FENCE_RE = re.compile(r"^```(python|typescript|tsx|javascript|js|ts)\n(.*?)^```", re.S | re.M)
_FENCE_ANY_RE = re.compile(r"^```[^\n]*\n(.*?)^```", re.S | re.M)


def _reads_credentials(function: ast.AST) -> bool:
    """True when a handler's code (not its docstring) names a principal, a check or a signature."""
    names = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
    return any(_AUTH_IDENTIFIER_RE.search(name) for name in names)


@functools.lru_cache(maxsize=1)
def _open_routes() -> List[Tuple[str, "re.Pattern[str]"]]:
    """Routes that take no credential: no router or route dependency and no auth in the handler.

    A handler whose code reads a principal, calls a ``require_*`` check or
    verifies a signature is treated as protected; anything else answers
    anonymously.
    """
    routes: List[Tuple[str, "re.Pattern[str]"]] = []
    for path in _API_DIR.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        routers: Dict[str, Tuple[str, bool]] = {}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and getattr(node.value.func, "id", "") == "APIRouter"
            ):
                kws = {kw.arg: kw.value for kw in node.value.keywords}
                prefix = _constant_string(kws.get("prefix")) or ""
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        routers[target.id] = (prefix, "dependencies" in kws)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.attr in {"get", "post", "put", "patch", "delete"}
                    and dec.args
                    and _constant_string(dec.args[0]) is not None
                ):
                    continue
                prefix, guarded = routers.get(dec.func.value.id, ("", False))
                guarded = guarded or any(kw.arg == "dependencies" for kw in dec.keywords)
                if guarded or _reads_credentials(node):
                    continue
                parts = [re.escape(p) for p in _PATH_PARAM_RE.split((prefix + dec.args[0].value).rstrip("/"))]
                routes.append((dec.func.attr.upper(), re.compile("^" + "[^/]+".join(parts) + "/?$")))
    return routes


def _is_open_route(path: str) -> bool:
    return any(pattern.match(path.rstrip("/") or "/") for _, pattern in _open_routes())


def _curl_commands(text: str) -> Iterator[str]:
    """Each curl command in the doc's shell blocks, continuation lines joined."""
    for block in _BASH_BLOCK_RE.findall(text):
        for line in _CONTINUATION_RE.sub(" ", block).splitlines():
            if re.search(r"(^|\s|\|)curl\s", line):
                yield line


@pytest.mark.parametrize("doc", ALL_DOC_NAMES)
def test_api_samples_send_a_bearer_token(doc: str) -> None:
    """A sample that calls a protected /api route sends ``Authorization``.

    Without it the reader gets ``401 missing bearer token`` from the first
    sample they copy. Routes that take no credential (health, sign-in, the
    developer docs) are read off the code, not listed here.
    """
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    missing = []
    for command in _curl_commands(text):
        match = _API_PATH_IN_TEXT_RE.search(command)
        if not match or "Authorization" in command or _is_open_route(match.group(1)):
            continue
        missing.append(f"curl {match.group(1)}")
    for language, body in _CLIENT_FENCE_RE.findall(text):
        calls = [m.group(1) for m in _API_PATH_IN_TEXT_RE.finditer(body)]
        protected = [p for p in calls if not _is_open_route(p)]
        if protected and "Authorization" not in body and re.search(r"requests\.|httpx\.|urllib|fetch\(|WebSocket\(", body):
            missing.append(f"{language} sample calling {protected[0]}")
    assert not missing, (
        f"{doc} has samples that call a protected route without "
        f"`Authorization: Bearer <token>`:\n  " + "\n  ".join(sorted(set(missing)))
    )


@pytest.mark.parametrize("doc", ALL_DOC_NAMES)
def test_samples_do_not_send_x_api_key(doc: str) -> None:
    """No sample authenticates with ``X-API-Key``.

    A service account token is a bearer token (``Authorization: Bearer
    sa_...``); ``X-API-Key`` with one is refused. The header accepts only the
    single static ``MOTET_API_KEY``, which signs in as a role-less platform
    principal, so no sample for a user or an app should teach it.
    """
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    offending = [
        f"line {text[: m.start()].count(chr(10)) + 1}"
        for m in _FENCE_ANY_RE.finditer(text)
        if re.search(r"x-api-key", m.group(1), re.IGNORECASE)
    ]
    offending += [
        f"line {text[: m.start()].count(chr(10)) + 1}"
        for m in re.finditer(r"X-API-Key:?\s*`?sa_", text, re.IGNORECASE)
    ]
    assert not offending, f"{doc} teaches X-API-Key (use Authorization: Bearer): " + ", ".join(offending)


@functools.lru_cache(maxsize=1)
def _app_level_paths() -> List["re.Pattern[str]"]:
    """Paths the app serves outside /api: ``@app.<verb>`` in http.py and the /v1 facade."""
    patterns: List["re.Pattern[str]"] = []
    for node in ast.walk(ast.parse(_HTTP_APP.read_text(encoding="utf-8"))):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and getattr(dec.func.value, "id", "") == "app"
                and dec.args
                and _constant_string(dec.args[0])
            ):
                raw = dec.args[0].value.replace("{full_path:path}", "{rest}")
                parts = [re.escape(p) for p in _PATH_PARAM_RE.split(raw.rstrip("/"))]
                patterns.append(re.compile("^" + ".+".join(parts) + "/?$"))
    patterns.append(re.compile(r"^/v1/"))  # the OpenAI-compatible facade, mounted under its own prefix
    return patterns


@pytest.mark.parametrize("doc", ALL_DOC_NAMES)
def test_api_host_paths_exist(doc: str) -> None:
    """A curl to ``$MOTET_API_URL`` outside /api names a path the app serves (e.g. not ``/me``)."""
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    missing = set()
    for command in _curl_commands(text):
        for url in _URL_RE.findall(command):
            path = _url_path(url) or "/"
            if not _API_URL_VAR_RE.match(url) or path.startswith("/api/"):
                continue
            if not any(p.match(path) for p in _app_level_paths()):
                missing.add(path)
    assert not missing, f"{doc} curls paths the API does not serve: {sorted(missing)}"


@functools.lru_cache(maxsize=None)
def _body_model_fields(method: str, path: str) -> Optional[frozenset]:
    """Fields of the Pydantic body model of the route at (method, path), read with ast."""
    for module_path in _API_DIR.rglob("*.py"):
        source = module_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        prefix = ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "APIRouter":
                for kw in node.keywords:
                    if kw.arg == "prefix" and _constant_string(kw.value) is not None:
                        prefix = kw.value.value
        classes = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and any(getattr(b, "id", "") in {"BaseModel", "BaseCommandData"} for b in node.bases)
        }
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr.upper() == method
                    and dec.args
                    and _constant_string(dec.args[0]) is not None
                ):
                    continue
                parts = [re.escape(p) for p in _PATH_PARAM_RE.split((prefix + dec.args[0].value).rstrip("/"))]
                if not re.match("^" + "[^/]+".join(parts) + "/?$", path):
                    continue
                for arg in node.args.args:
                    model = classes.get(getattr(arg.annotation, "id", ""))
                    if model is None:
                        continue
                    if re.search(r"""extra\s*=\s*["']allow""", ast.get_source_segment(source, model) or ""):
                        return None  # the model keeps unknown keys
                    return frozenset(
                        stmt.target.id
                        for stmt in model.body
                        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
                    )
    return None


_DATA_FLAG_RE = re.compile(r"(?:-d|--data(?:-raw)?)\s+'(\{.*?\})'", re.S)


@pytest.mark.parametrize("doc", ALL_DOC_NAMES)
def test_curl_request_bodies_use_real_fields(doc: str) -> None:
    """Top-level keys of a curl JSON body are fields of the route's request model.

    Request models ignore unknown keys, so a misspelt field is dropped and the
    request runs on defaults rather than failing.
    """
    import json as _json

    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    problems = []
    for command in _curl_commands(text):
        path_match = _API_PATH_IN_TEXT_RE.search(command)
        body_match = _DATA_FLAG_RE.search(command)
        if not path_match or not body_match:
            continue
        method_flag = _METHOD_FLAG_RE.search(command)
        method = method_flag.group(1) if method_flag else "POST"
        fields = _body_model_fields(method, path_match.group(1).rstrip("/"))
        if fields is None:
            continue
        try:
            body = _json.loads(body_match.group(1))
        except ValueError:
            continue  # placeholders such as <id> in the body
        unknown = sorted(set(body) - fields) if isinstance(body, dict) else []
        if unknown:
            problems.append(f"{method} {path_match.group(1)}: {unknown}")
    assert not problems, f"{doc} sends request fields the route does not define:\n  " + "\n  ".join(problems)


def test_header_and_body_checks_see_the_known_routes() -> None:
    """Guard the route readers the checks above rely on."""
    assert _is_open_route("/api/v1/developer-docs")
    assert _is_open_route("/api/v1/auth/login")
    assert not _is_open_route("/api/v1/chat")
    assert not _is_open_route("/api/v1/identity/me")
    assert not _is_open_route("/api/v1/seats")  # guarded by a route dependency
    assert {"messages", "stream", "conversation_id", "agent_id"} <= (_body_model_fields("POST", "/api/v1/chat") or set())
    assert any(p.match("/health") for p in _app_level_paths())
    assert not any(p.match("/me") for p in _app_level_paths())


# A scaffolded TypeScript bundle's tsconfig (create-motet-bundle), over the samples.
_TS_CONFIG = {
    "compilerOptions": {
        "target": "es2023", "module": "nodenext", "moduleResolution": "nodenext", "strict": True, "noEmit": True,
        "allowImportingTsExtensions": True, "erasableSyntaxOnly": True, "verbatimModuleSyntax": True,
        "skipLibCheck": True, "types": ["node"],
    },
    "include": ["**/*.ts"],
}
_TS_PATH_LINE = re.compile(r"^//\s*([\w./-]+\.ts)\s*$")


def _ts_samples() -> Dict[str, List[Tuple[int, str]]]:
    """Every ``ts`` fence by doc, with its line, skip-marked fences left out."""
    found: Dict[str, List[Tuple[int, str]]] = {}
    for path in doc_paths():
        text = path.read_text(encoding="utf-8")
        for match in FENCE_RE.finditer(text):
            if (match.group(1) or "").lower() != "ts":
                continue
            if SKIP_MARKER in text[: match.start()].rstrip().rsplit("\n", 1)[-1]:
                continue
            found.setdefault(path.name, []).append((text[: match.start()].count("\n") + 1, match.group(2)))
    return found


@pytest.mark.parametrize("doc", sorted(_ts_samples()))
def test_typescript_samples_type_check(doc: str, tmp_path: pathlib.Path) -> None:
    import json as _json
    import subprocess

    from tests.fixtures.typescript_sdk import PACKAGE, link_sdk, require_packages

    require_packages()
    link_sdk(tmp_path)
    (tmp_path / "node_modules" / "@types").symlink_to(PACKAGE / "node_modules" / "@types", target_is_directory=True)
    (tmp_path / "tsconfig.json").write_text(_json.dumps(_TS_CONFIG))
    (tmp_path / "package.json").write_text(_json.dumps({"name": "samples", "private": True, "type": "module"}))
    where: Dict[str, int] = {}
    for index, (line, source) in enumerate(_ts_samples()[doc]):
        named = _TS_PATH_LINE.match(source.split("\n", 1)[0])
        rel = named.group(1) if named else f"sample_{index}.ts"
        assert rel not in where, f"{doc}:{line} writes {rel}, as the sample at line {where.get(rel)} does"
        where[rel] = line
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(source)
    checked = subprocess.run([str(PACKAGE / "node_modules" / ".bin" / "tsc"), "-p", ".", "--pretty", "false"],
                             cwd=tmp_path, capture_output=True, text=True, timeout=300)
    out = checked.stdout + checked.stderr
    for rel, line in where.items():
        out = out.replace(rel, f"{rel} ({doc}:{line})")
    assert checked.returncode == 0, f"{doc}'s TypeScript samples do not type-check:\n{out[-4000:]}"


def test_typescript_samples_are_found() -> None:
    """Guard check 16 against a glob or fence pattern that finds nothing."""
    assert len(_ts_samples().get("typescript-bundles.md", [])) >= 4
