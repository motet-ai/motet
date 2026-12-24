"""
Motet - Bundle Lint Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    AST / YAML / skills / exec lint helpers for the bundle deployment pipeline.
    Deploy and publish commands remain in deploy.py and import this module.
    Event handlers (``@motet.on``) are checked with the SDK's policy
    (``motet_sdk.event_matching.handler_problems``): literal arguments,
    kinds within one namespace that ``events: observe`` covers, another
    bundle's kinds only through ``depends_on``, an ``EventBatch[T]`` that
    fits the kinds, a ``run_as`` from the manifest's list.

Dependencies:
    - ast / re / hashlib: Syntax and content linting
    - pydantic: LintError model
    - motet_sdk.exec_config: a skills bundle's ``network`` and ``x-seat.size_class`` in config/exec.yaml
    - motet_sdk.bundle_runtimes: a tools bundle's ``runtime`` in config/exec.yaml

Usage:
    from motet.core.bundles.bundle_lint import (
        LintError, _lint_bundle, _collect_lint_errors, _fatal_lint_errors,
    )

Notes:
    - ``@motet.command`` is the one command decorator. A ``distributed_command``
      decorator or import is a lint error that tells the author to use
      ``@motet.command`` (``from motet_sdk import motet``).
    - A manifest ``run_as`` entry outside the bundle's own namespace is a
      lint error (``motet.core.bundles.run_as``); a ``depends_on`` entry
      that is not another bundle's slug is one too, and so is a ``secrets``
      entry that is not {name, description, required} with a short, distinct
      name (``motet_sdk.bundle_credentials.parse_secrets``).
    - Bundle code imports Motet from ``motet_sdk`` only: an import of the
      runtime package (``motet``) is a lint error, and so is ``motet.redis``
      on the context (a bundle's state is ``motet.state``).
    - ``@motet.command`` takes no routing keywords (``required_capabilities``,
      ``capability_inference``, ``preferred_pool_type``): a bundle's
      commands run on its own bundle seat. The check and its message are
      the SDK's (``motet_sdk.bundle_build.contract.command_routing_errors``).
    - A ``@motet.command(activity=...)`` label is a plain-text string literal
      on one line, at most 80 characters
      (``motet_sdk.bundle_build.contract.command_activity_errors``), and so
      is a ``@motet.tool(presentation={"activity": ...})`` row label
      (``tool_activity_errors``).
    - ``@motet.tool`` descriptions are held to the model-facing standard
      (``motet_sdk.tool_description``): a description that does
      not say when to use the tool, when not to, and what it returns, a
      schema field without ``Field(description=...)``, or another tool named
      in wire form (``core__x``) instead of its canonical name is a warning. A
      ``@motet.tool`` with no description at all is an error: the decorator
      requires one, so the bundle would not import.
    - A ``config/mcp.yaml`` with ``services:`` is a lint error: a bundle
      does not declare MCP servers (the SDK's
      ``motet_sdk.bundle_build.contract.mcp_service_errors``, which
      ``motet bundle lint`` and ``check`` run too).
    - An ``mcp`` bundle's ``server.yaml`` is validated with the runtime's
      own server model (``MCPInstanceConfig``, ``_lint_mcp_server``), so
      a server that lints is one the runtime accepts.
    - A skills bundle's ``config/exec.yaml`` ``network`` (``none``, ``open``
      or ``{hosts: [...]}`` in the device's host syntax) is read by
      ``motet_sdk.exec_config.declared_network``: a value it cannot read is
      a lint error, and the catalog's ``exec`` block carries the declared
      policy as ``{"mode", "hosts"}``. Its ``x-seat.size_class`` (``small``,
      ``medium`` or ``large``, ``declared_size_class``) is checked the same
      way and carried as ``exec.size_class``. Its ``credentials``
      (``declared_credentials``) are carried as ``exec.credentials``; each
      must name a secret ``manifest.yaml`` declares and a host of a
      ``network: {hosts: [...]}`` (``_lint_exec_credentials``,
      ``credential_problems``). A credential that names a person's Lockbox
      entry (``entry``, ``from: person``) declares no secret and no host:
      it takes ``access``, ``scopes_needed`` and ``description`` only,
      needs a ``network`` host list (which may be empty) and is carried
      expanded from its service's proxy part (``intercept``, ``hosts``,
      ``rules``, ``env``, ``levels``). ``scopes_needed`` on one is an error
      for a service with no scopes to need (one that takes only a token,
      or whose sign-in asks for none, such as GitHub's), and a
      warning for a scope the service's sign-in does not offer
      (``_lint_needed_scopes``). A tools bundle's ``permissions.entries``
      mapping (``{entry, scopes_needed}``) is held to the same two rules
      (``_lint_entry_scopes``; one ``_needed_scope_problems``). This module passes the SDK's reader
      the proxy parts a version may name (``_entry_parts``: the Lockbox templates' and, when an
      organization publishes it, that organization's own; the one place lint and publish take them
      from); the reader looks none up. Publish lints and extracts a catalog as its publisher
      (``publishing_as``); an organization's own service (an ``org_`` id) named in
      ``permissions.entries`` or an MCP server's ``auth.entry`` is one the publishing organization
      has (``_lint_organization_entries``; an MCP server's own ``org_<server>`` sign-in always is,
      and a tools bundle's ``permissions.entries`` never names a remote MCP server's sign-in),
      and ``organization_entries`` lists the ones a catalog names, which publish and install
      offer to no other tenant.
      A credential with ``delivery: env | file`` (``DeliveredCredential``)
      names a declared secret and no host, needs no host list, and is a
      lint warning: its scripts receive the secret. ``delivery`` on one
      that names a person's entry is an error: a person's entry is never
      delivered inside the sandbox.
    - Publish digest-pinning helpers stay in deploy.py (publish-time gate).
    - ``_lint_bundle_manifest`` holds the manifest to the bundle rules
      (``motet_sdk.bundle_types``): a name, a namespace that is not reserved, and
      one type (``tools``, ``skills``, ``mcp``, ``app``) matching what the
      bundle holds; a bundle that mixes types is refused with how to split
      it. It lazy-imports manifest helpers to avoid an import cycle.
    - ``_lint_lockbox_flow`` warns where an entry from ``motet.lockbox.use``,
      or its value, reaches a command's or tool's result, an event or a log
      line within one function (``lint_lockbox_flow``, which says what it
      does not follow).
"""

from __future__ import annotations

import ast
import hashlib
import re
import sys
from pathlib import PurePosixPath
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import structlog
from pydantic import BaseModel
from motet_sdk.bundle_runtimes import RUNTIME_KEY, declared_runtime
from motet_sdk.bundle_types import declared_namespace
from motet_sdk.exec_config import (
    CREDENTIALS_KEY, DeliveredCredential, EntryCredential, NETWORK_KEY, SEAT_KEY, SIZE_CLASS_KEY, credential_problems, declared_credentials,
    declared_network, declared_size_class,
)

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Lint helpers
# ---------------------------------------------------------------------------

DANGEROUS_IMPORTS = frozenset(["subprocess", "ctypes", "pty", "socket"])
THREADING_ANTIPATTERNS = [
    (r"\bthreading\.Lock\b", "Use WorkerLock from motet_sdk"),
    (r"\bthreading\.RLock\b", "Use WorkerRLock from motet_sdk"),
    (r"\bthreading\.Event\b", "Use WorkerEvent from motet_sdk"),
    (r"\bthreading\.Semaphore\b", "Use WorkerSemaphore from motet_sdk"),
    (r"\btime\.sleep\b", "Use worker_sleep from motet_sdk"),
    (r"\bThreadPoolExecutor\b", "Use WorkerExecutor from motet_sdk"),
    (r"\bthreading\.Thread\b", "Use WorkerThread from motet_sdk"),
]

_THREADING_RE = [(re.compile(pat), msg) for pat, msg in THREADING_ANTIPATTERNS]

# Regex for hardcoded system principal strings in bundle code (ADR-0090).
_SYSTEM_PRINCIPAL_RE = re.compile(r"""["']system:[a-z]""")

# Ad-hoc stack identity access patterns that should use resolve_current_identity.
_ADHOC_IDENTITY_RE = re.compile(
    r"""stack\._(?:principal_id|tenant_id|project_id)\b"""
    r"""|getattr\(\s*stack\s*,\s*["']_?(?:principal_id|tenant_id|project_id)["']"""
)


def _get_decorator_qualified_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> List[str]:
    """Return decorator names for a function node.

    Handles bare names (``@staticmethod``), attribute access
    (``@motet.tool``), and call forms (``@motet.tool(...)``,
    ``@motet.command(...)``).  Returns strings like ``"staticmethod"``,
    ``"motet.tool"``, ``"motet.command"``.
    """
    names: List[str] = []
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name):
            names.append(dec.id)
        elif isinstance(dec, ast.Attribute):
            if isinstance(dec.value, ast.Name):
                names.append(f"{dec.value.id}.{dec.attr}")
            else:
                names.append(dec.attr)
        elif isinstance(dec, ast.Call):
            func = dec.func
            if isinstance(func, ast.Name):
                names.append(func.id)
            elif isinstance(func, ast.Attribute):
                if isinstance(func.value, ast.Name):
                    names.append(f"{func.value.id}.{func.attr}")
                else:
                    names.append(func.attr)
    return names


# ``distributed_command`` is not a Motet decorator; bundles that still use the
# name fail lint with this message instead of an ImportError at load time.
_UNKNOWN_COMMAND_DECORATOR = "distributed_command"
_UNKNOWN_COMMAND_DECORATOR_MESSAGE = (
    "'distributed_command' is not a Motet decorator. Use @motet.command "
    "(from motet_sdk import motet)."
)


def _is_unknown_command_decorator(decorator_name: str) -> bool:
    """True for ``distributed_command`` or ``<module>.distributed_command``."""
    return decorator_name.rsplit(".", 1)[-1] == _UNKNOWN_COMMAND_DECORATOR


# The bundle contract: bundle code reaches Motet through ``motet_sdk`` alone.
_RUNTIME_PACKAGE = "motet"
_RUNTIME_IMPORT_MESSAGE = (
    "Import of the Motet runtime ('{module}'). Bundle code imports from motet_sdk; "
    "the runtime package is not part of the bundle contract."
)
_CONTEXT_REDIS_MESSAGE = (
    "motet.redis is not part of the bundle contract. Use motet.state "
    "(get / set / delete / keys) for the bundle's own state."
)
# Names a MotetContext is commonly bound to in bundle code.
_CONTEXT_NAMES = frozenset({"motet", "ctx", "context"})


def _is_runtime_module(module: Optional[str]) -> bool:
    """True for the runtime package or a module under it (never ``motet_sdk``)."""
    name = str(module or "")
    return name == _RUNTIME_PACKAGE or name.startswith(f"{_RUNTIME_PACKAGE}.")


def _is_context_expression(node: ast.AST) -> bool:
    """True for a name a context is commonly bound to, or a ``get_motet_context()`` call."""
    if isinstance(node, ast.Name):
        return node.id in _CONTEXT_NAMES
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        return name == "get_motet_context"
    return False


def _lint_bundle_contract(file_path: str, tree: ast.AST) -> List["LintError"]:
    """Runtime imports, ``motet.redis``, routing keywords and row labels on ``@motet.command`` / ``@motet.tool``."""
    from motet_sdk.bundle_build.contract import (
        command_activity_errors,
        command_routing_errors,
        tool_activity_errors,
    )

    errors: List[LintError] = [LintError(**found) for found in
                               command_routing_errors(file_path, tree) + command_activity_errors(file_path, tree)
                               + tool_activity_errors(file_path, tree)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_runtime_module(alias.name):
                    errors.append(LintError(
                        file=file_path,
                        line=getattr(node, "lineno", 0),
                        message=_RUNTIME_IMPORT_MESSAGE.format(module=alias.name),
                        severity="error",
                    ))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and _is_runtime_module(node.module):
                errors.append(LintError(
                    file=file_path,
                    line=getattr(node, "lineno", 0),
                    message=_RUNTIME_IMPORT_MESSAGE.format(module=node.module),
                    severity="error",
                ))
        elif isinstance(node, ast.Attribute):
            if node.attr == "redis" and _is_context_expression(node.value):
                errors.append(LintError(
                    file=file_path,
                    line=getattr(node, "lineno", 0),
                    message=_CONTEXT_REDIS_MESSAGE,
                    severity="error",
                ))
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Name)
                and func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "redis"
                and _is_context_expression(node.args[0])
            ):
                errors.append(LintError(
                    file=file_path,
                    line=getattr(node, "lineno", 0),
                    message=_CONTEXT_REDIS_MESSAGE,
                    severity="error",
                ))
    return errors


def _is_motet_tool(decorator_names: List[str]) -> bool:
    """Return True if decorator list includes @motet.tool."""
    return "motet.tool" in decorator_names


class LintError(BaseModel):
    """A single lint finding."""
    file: str
    line: int
    message: str
    severity: str = "error"  # "error" | "warning"


def _motet_tool_call(node: ast.FunctionDef | ast.AsyncFunctionDef) -> Optional[ast.Call]:
    """The ``@motet.tool(...)`` decorator call on a function, if it has one."""
    for dec in node.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        func = dec.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "tool"
            and isinstance(func.value, ast.Name)
            and func.value.id == "motet"
        ):
            return dec
    return None


def _call_argument(call: ast.Call, keyword: str, position: Optional[int] = None) -> Optional[ast.AST]:
    for kw in call.keywords:
        if kw.arg == keyword:
            return kw.value
    if position is not None and len(call.args) > position:
        return call.args[position]
    return None


def _undescribed_fields(cls: ast.ClassDef) -> List[Tuple[str, int]]:
    """Annotated fields of a Pydantic model class with no ``Field(description=...)``."""
    missing: List[Tuple[str, int]] = []
    for stmt in cls.body:
        if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
            continue
        name = stmt.target.id
        if name.startswith("_") or name == "model_config":
            continue
        value = stmt.value
        described = False
        if isinstance(value, ast.Call):
            func = value.func
            func_name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if func_name == "Field":
                for kw in value.keywords:
                    if kw.arg == "description":
                        described = not (
                            isinstance(kw.value, ast.Constant)
                            and not str(kw.value.value or "").strip()
                        )
        if not described:
            missing.append((name, stmt.lineno))
    return missing


def _lint_tool_descriptions(file_path: str, tree: ast.AST) -> List["LintError"]:
    """Hold each ``@motet.tool`` to the model-facing description standard."""
    from motet_sdk.tool_description import (
        canonical_name,
        description_problems,
        wire_tool_references,
    )

    classes = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    errors: List[LintError] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        call = _motet_tool_call(node)
        if call is None:
            continue
        name_node = _call_argument(call, "name", 1)
        tool = (
            name_node.value
            if isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)
            else node.name
        )
        desc_node = _call_argument(call, "description", 0)
        if desc_node is None:
            errors.append(LintError(
                file=file_path,
                line=call.lineno,
                message=(
                    f"@motet.tool '{tool}' has no description. The decorator requires "
                    "description=...; say what the tool does, when to use it, when not "
                    "to, and what it returns."
                ),
                severity="error",
            ))
        elif isinstance(desc_node, ast.Constant) and isinstance(desc_node.value, str):
            text = desc_node.value
            problems = description_problems(text)
            if problems:
                errors.append(LintError(
                    file=file_path,
                    line=call.lineno,
                    message=(
                        f"@motet.tool '{tool}' description: " + "; ".join(problems)
                        + ". The model picks tools from this text alone."
                    ),
                    severity="warning",
                ))
            for ref in wire_tool_references(text):
                errors.append(LintError(
                    file=file_path,
                    line=call.lineno,
                    message=(
                        f"@motet.tool '{tool}' description names {ref}; write "
                        f"{canonical_name(ref)}. Motet shows the model each known tool "
                        "name in the form its tool list uses."
                    ),
                    severity="warning",
                ))
        schema_node = _call_argument(call, "schema")
        if isinstance(schema_node, ast.Name) and schema_node.id in classes:
            for field, line in _undescribed_fields(classes[schema_node.id]):
                errors.append(LintError(
                    file=file_path,
                    line=line,
                    message=(
                        f"@motet.tool '{tool}' parameter '{field}' ({schema_node.id}) has no "
                        "Field(description=...); the model sees the name and type only."
                    ),
                    severity="warning",
                ))
    return errors


def _lint_lockbox_flow(file_path: str, tree: ast.AST) -> List[LintError]:
    """A warning where an entry from ``motet.lockbox.use``, or its value, reaches a command's or tool's result, an
    event or a log line within one function (``lint_lockbox_flow``). The seat's replacement of served values is
    the guard; this flags the mistake at publish."""
    from motet.core.bundles.lint_lockbox_flow import lockbox_flow_findings

    def result_kind(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        names = set(_get_decorator_qualified_names(node))
        return "command" if "motet.command" in names else "tool" if "motet.tool" in names else ""

    return [LintError(file=file_path, line=line, message=message, severity="warning")
            for line, message in lockbox_flow_findings(tree, result_kind=result_kind)]


def _lint_python_file(file_path: str, content: str) -> List[LintError]:
    """
    Run syntax, safety, description, and concurrency-primitive checks on a single Python file.
    Returns a list of LintError objects.
    """
    errors: List[LintError] = []

    # --- Syntax check ---
    try:
        tree = ast.parse(content, filename=file_path)
    except SyntaxError as e:
        errors.append(LintError(
            file=file_path,
            line=e.lineno or 0,
            message=f"SyntaxError: {e.msg}",
            severity="error",
        ))
        return errors  # can't analyse further without a valid AST

    # --- Safety checks via AST ---
    for node in ast.walk(tree):
        # Block eval/exec with dynamic code. Builtin compile() remains visible
        # as a warning so deployers can review it without rejecting common
        # vendored helpers such as regex/schema validators.
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                if func.id in ("eval", "exec"):
                    errors.append(LintError(
                        file=file_path,
                        line=getattr(node, "lineno", 0),
                        message=f"Unsafe call: {func.id}() is not allowed in bundle code",
                        severity="error",
                    ))
                elif func.id == "compile":
                    errors.append(LintError(
                        file=file_path,
                        line=getattr(node, "lineno", 0),
                        message="Dynamic code compilation via compile(): review before deploying bundle code",
                        severity="warning",
                    ))

        # Warn on dangerous imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in DANGEROUS_IMPORTS:
                    errors.append(LintError(
                        file=file_path,
                        line=getattr(node, "lineno", 0),
                        message=f"Dangerous import '{alias.name}': use with caution in bundle code",
                        severity="warning",
                    ))
        if isinstance(node, ast.ImportFrom):
            if node.module in DANGEROUS_IMPORTS:
                errors.append(LintError(
                    file=file_path,
                    line=getattr(node, "lineno", 0),
                    message=f"Dangerous import from '{node.module}': use with caution in bundle code",
                    severity="warning",
                ))

    # --- Bundle contract: motet_sdk is the only Motet import; no motet.redis ---
    errors.extend(_lint_bundle_contract(file_path, tree))

    # --- A person's Lockbox entry that flows to a result, an event or a log line ---
    errors.extend(_lint_lockbox_flow(file_path, tree))

    # --- Command decorator: @motet.command is the only command decorator ---
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(
                _is_unknown_command_decorator(name)
                for name in _get_decorator_qualified_names(node)
            ):
                errors.append(LintError(
                    file=file_path,
                    line=node.lineno,
                    message=(
                        f"Command function '{node.name}': "
                        f"{_UNKNOWN_COMMAND_DECORATOR_MESSAGE}"
                    ),
                    severity="error",
                ))
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == _UNKNOWN_COMMAND_DECORATOR for alias in node.names):
                errors.append(LintError(
                    file=file_path,
                    line=getattr(node, "lineno", 0),
                    message=_UNKNOWN_COMMAND_DECORATOR_MESSAGE,
                    severity="error",
                ))

    # --- Description checks: commands and tools must have docstrings ---
    _COMMAND_DECORATORS = {"motet.command"}
    _TOOL_DECORATORS = {"motet.tool"}

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            dec_names = set(_get_decorator_qualified_names(node))
            has_docstring = (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
            )
            if dec_names & _COMMAND_DECORATORS and not has_docstring:
                errors.append(LintError(
                    file=file_path,
                    line=node.lineno,
                    message=f"Command function '{node.name}' is missing a docstring (required for AI discovery)",
                    severity="error",
                ))
            elif dec_names & _TOOL_DECORATORS and not has_docstring:
                errors.append(LintError(
                    file=file_path,
                    line=node.lineno,
                    message=f"Tool function '{node.name}' is missing a docstring (required for AI discovery)",
                    severity="error",
                ))

        # Pydantic BaseModel subclasses (command data) must have docstrings
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                base_name = ""
                if isinstance(base, ast.Name):
                    base_name = base.id
                elif isinstance(base, ast.Attribute):
                    base_name = base.attr
                if base_name == "BaseModel":
                    if not (node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)):
                        errors.append(LintError(
                            file=file_path,
                            line=node.lineno,
                            message=f"Data class '{node.name}' is missing a docstring (required for AI discovery)",
                            severity="error",
                        ))

    # --- Model-facing tool text: what / when / when not / returns ---
    errors.extend(_lint_tool_descriptions(file_path, tree))

    # --- Concurrency primitive warnings (line-by-line regex) ---
    for line_num, line_content in enumerate(content.splitlines(), start=1):
        for pattern, suggestion in _THREADING_RE:
            if pattern.search(line_content):
                errors.append(LintError(
                    file=file_path,
                    line=line_num,
                    message=f"Pool-incompatible primitive detected. {suggestion}",
                    severity="warning",
                ))
                break  # one warning per line

    # --- Identity hygiene checks (ADR-0090) ---

    # Rule: @motet.tool functions must not accept a MotetContext parameter.
    # Tool functions receive (params: dict); MotetContext is for commands only.
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_motet_tool(_get_decorator_qualified_names(node)):
            continue

        for arg in node.args.args:
            ann = arg.annotation
            ann_name = ""
            if isinstance(ann, ast.Name):
                ann_name = ann.id
            elif isinstance(ann, ast.Attribute):
                ann_name = ann.attr
            if ann_name == "MotetContext":
                errors.append(LintError(
                    file=file_path,
                    line=arg.lineno if hasattr(arg, "lineno") else node.lineno,
                    message=(
                        f"@motet.tool function '{node.name}' has a MotetContext parameter. "
                        "Tool functions receive (params: dict), not MotetContext. "
                        "Use resolve_current_identity() for identity access."
                    ),
                    severity="error",
                ))

    # Rule: no hardcoded "system:*" principal strings in bundle code.
    for line_num, line_content in enumerate(content.splitlines(), start=1):
        if _SYSTEM_PRINCIPAL_RE.search(line_content):
            stripped = line_content.lstrip()
            if stripped.startswith("#"):
                continue
            errors.append(LintError(
                file=file_path,
                line=line_num,
                message=(
                    'Hardcoded "system:*" principal string detected. '
                    "Use IdentityContext with named constants instead (ADR-0090)."
                ),
                severity="warning",
            ))

    # Rule: ad-hoc stack identity access should use resolve_current_identity.
    if file_path.startswith("tools/") or "/tools/" in file_path:
        for line_num, line_content in enumerate(content.splitlines(), start=1):
            if _ADHOC_IDENTITY_RE.search(line_content):
                stripped = line_content.lstrip()
                if stripped.startswith("#"):
                    continue
                errors.append(LintError(
                    file=file_path,
                    line=line_num,
                    message=(
                        "Ad-hoc stack identity access detected. "
                        "Use resolve_current_identity() from motet_sdk instead (ADR-0090)."
                    ),
                    severity="warning",
                ))

    return errors


def _lint_yaml_file(file_path: str, content: str) -> List[LintError]:
    """Basic YAML validation."""
    import yaml  # type: ignore[import]

    errors: List[LintError] = []
    try:
        yaml.safe_load(content)
    except (yaml.YAMLError, RecursionError) as e:
        errors.append(LintError(file=file_path, line=0, message=f"YAML parse error: {e}", severity="error"))
    return errors


_MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_SCRIPT_REF_RE = re.compile(r"(?<![\w/.-])(scripts/[A-Za-z0-9_./-]+\.(?:py|sh|js|mjs|ts))(?![\w/.-])")
_HOST_ABSOLUTE_PATH_RE = re.compile(r"(?<![\w])(/(?:Users|home|tmp|var/folders|work|app)/[^\s)`'\"]+)")
_STD_LIB_MODULES = set(getattr(sys, "stdlib_module_names", set()))
_COMMON_LOCAL_IMPORTS = {"motet", "motet_sdk"}


def _line_for_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, max(offset, 0)) + 1


def _is_external_markdown_link(target: str) -> bool:
    lowered = target.strip().lower()
    return (
        not lowered
        or lowered.startswith("#")
        or lowered.startswith(("http://", "https://", "mailto:", "tel:"))
    )


def _safe_skill_relative_path(path: str) -> Optional[str]:
    normalized = path.strip().replace("\\", "/")
    if not normalized or normalized.startswith("/"):
        return None
    parts = [part for part in normalized.split("/") if part]
    if any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _third_party_imports(content: str) -> List[str]:
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                imports.add(root)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            root = (node.module or "").split(".", 1)[0]
            if root:
                imports.add(root)
    return sorted(
        name
        for name in imports
        if name not in _STD_LIB_MODULES and name not in _COMMON_LOCAL_IMPORTS
    )


def _lint_inline_scripts(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """A skill script's ``# /// script`` block (PEP 723), held to what publish can build.

    The SDK reads the blocks and names what it refuses
    (``motet_sdk.inline_script``: one block, valid TOML, plain requirements,
    no ``[tool.uv]`` package source). Here, ``requires-python`` must also
    admit the exec stacks' Python (``EXEC_STACK_PYTHON``) or one publish
    installs (``script_python``, ``MOTET_SKILL_SCRIPT_PYTHONS``), since a
    workspace downloads none, and a stack the bundle names must carry ``uv``
    (``ImageStack.carries``), since a block runs with ``uv run``. A bundle that
    names no stack builds on ``code``.
    """
    from motet_sdk.bundle_build import exec_config
    from motet_sdk.inline_script import inline_scripts
    from motet.core.execution.image_stacks import (
        EXEC_STACK_PYTHON,
        admits_minor,
        offered_script_pythons,
        resolve_image_stack,
        script_python,
    )

    errors: List[LintError] = []
    scripts = inline_scripts(bundle_files)
    stack_name = str(exec_config(bundle_files).get("base_image_stack") or "").strip()
    stack = resolve_image_stack(stack_name) if scripts and stack_name else None
    if stack is not None and not stack.carries("uv"):
        errors.append(LintError(
            file=scripts[0].path, line=0, severity="error",
            message=(f"{scripts[0].path} declares its packages in a '# /// script' block, which runs with uv; "
                     f"the {stack_name} stack has no uv; set base_image_stack: code"),
        ))
    for script in scripts:
        errors.extend(LintError(file=script.path, line=0, message=problem, severity="error")
                      for problem in script.problems)
        if not script.requires_python or script_python(script.requires_python) is not None:
            continue
        if admits_minor(script.requires_python, EXEC_STACK_PYTHON) is None:
            message = f"{script.path}: requires-python {script.requires_python!r} is not a version specifier"
        else:
            message = (f"{script.path}: requires-python {script.requires_python!r} admits no Python skill scripts "
                       f"run on: the stack's {EXEC_STACK_PYTHON}, or one publish installs "
                       f"({', '.join(offered_script_pythons())})")
        errors.append(LintError(file=script.path, line=0, severity="error", message=message))
    return errors


def _lint_skill_links(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """Links between a bundle's skills, an instruction to generate skills, and the programs a skill needs.

    A ``../`` link to another skill of the bundle is fine: the workspace
    places linked siblings beside the skill. One that leaves the bundle or
    names no skill is a warning, and so is ``generate-skills``
    (``motet_sdk.skill_links``). A program a skill names
    (``metadata.openclaw.requires.bins``, ``metadata.requires-bins``) that
    the bundle's image stack does not carry is an error naming both.
    """
    from motet_sdk.bundle_build import exec_config
    from motet_sdk.skill_links import generates_skills, required_programs, skill_links

    errors: List[LintError] = []
    stack_name, carries = _skill_stack_carries(exec_config(bundle_files), bundle_files)
    for file_path in sorted(bundle_files):
        parts = file_path.split("/")
        if not (len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md"):
            continue
        skill_dir = f"skills/{parts[1]}"
        _linked, broken = skill_links(bundle_files, skill_dir)
        for source, target in broken:
            errors.append(LintError(
                file=source, line=0, severity="warning",
                message=(f"{target!r} leaves the bundle or names no skill in it; a skill's workspace holds only "
                         "the skill and the bundle's skills it links to"),
            ))
        if generates_skills(bundle_files, skill_dir):
            errors.append(LintError(
                file=file_path, line=0, severity="warning",
                message=("the skill tells the agent to generate skills (generate-skills); a workspace has the "
                         "skills this bundle publishes, so publish the ones it needs"),
            ))
        if carries is None:
            continue
        try:
            from motet.core.skills.parser import parse_skill_markdown_text

            doc = parse_skill_markdown_text(bundle_files[file_path].decode("utf-8", errors="replace"),
                                            source_hint=file_path)
        except ValueError:
            continue
        missing = [p for p in required_programs(doc.raw_frontmatter) if not carries(p)]
        if missing:
            errors.append(LintError(
                file=file_path, line=0, severity="error",
                message=(f"the skill needs {', '.join(missing)}, which the {stack_name} stack does not carry; "
                         "name a stack that does (base_image_stack or runtime_capabilities)"),
            ))
    return errors


def _skill_stack_carries(
    config: Dict[str, Any], bundle_files: Dict[str, bytes],
) -> Tuple[str, Optional[Any]]:
    """``(stack name, whether it carries a program)`` for a skills bundle's workspaces; None when the stack is unknown.

    ``base_image_stack``, else the stack ``runtime_capabilities`` resolve to
    (with those capabilities), else ``code`` for a bundle whose scripts have
    ``# /// script`` blocks, else the default skill stack.
    """
    from motet_sdk.inline_script import inline_scripts
    from motet.core.execution.image_stacks import (
        CODE_STACK,
        default_skill_image_stack,
        resolve_image_stack,
        resolve_image_stack_for_capabilities,
    )

    named = str(config.get("base_image_stack") or "").strip()
    asked = [str(c) for c in config.get("runtime_capabilities") or [] if str(c).strip()]
    if not named and asked:
        resolution = resolve_image_stack_for_capabilities(asked)
        found = resolution.stack
        if found is None:
            return "", None
        return found.name, lambda program: found.carries(program) or program.lower() in {a.lower() for a in asked}
    if not named:
        named = CODE_STACK if inline_scripts(bundle_files) else default_skill_image_stack()
    stack = resolve_image_stack(named)
    return named, (stack.carries if stack is not None else None)


def _lint_skill_portability(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """Warn on Agent Skill portability issues that can break workspace execution."""
    from motet_sdk.inline_script import read_block

    errors: List[LintError] = []
    has_requirements = any(path in bundle_files for path in ("config/exec.yaml", "config/exec.yml"))

    for file_path, raw in bundle_files.items():
        if not (file_path.startswith("skills/") and file_path.endswith("/SKILL.md")):
            continue
        parts = file_path.split("/")
        if len(parts) < 3:
            continue
        skill_root = "/".join(parts[:-1])
        content = raw.decode("utf-8", errors="replace")

        try:
            from motet.core.skills.parser import parse_skill_markdown_text

            doc = parse_skill_markdown_text(content, source_hint=file_path)
        except ValueError:
            # Structural SKILL.md errors are reported by _lint_skill_markdown_file.
            doc = None

        if doc is not None and doc.raw_frontmatter.get("allowed-tools"):
            errors.append(
                LintError(
                    file=file_path,
                    line=0,
                    message=(
                        "SKILL frontmatter 'allowed-tools' is ignored: Motet grants no tool access "
                        "from it and does not show it to the model."
                    ),
                    severity="warning",
                )
            )

        for match in _HOST_ABSOLUTE_PATH_RE.finditer(content):
            errors.append(
                LintError(
                    file=file_path,
                    line=_line_for_offset(content, match.start()),
                    message=(
                        f"SKILL.md references host-style absolute path {match.group(1)!r}; "
                        "use skill-relative paths or /scratch workspace paths instead."
                    ),
                    severity="warning",
                )
            )

        for match in _MARKDOWN_LINK_RE.finditer(content):
            raw_target = match.group(1).strip()
            target = raw_target.split("#", 1)[0]
            if _is_external_markdown_link(raw_target) or not target:
                continue
            if target.startswith("../"):
                continue  # a link to a sibling skill: _lint_skill_links checks it
            safe = _safe_skill_relative_path(target)
            if not safe:
                errors.append(
                    LintError(
                        file=file_path,
                        line=_line_for_offset(content, match.start()),
                        message=(
                            f"Markdown link target {raw_target!r} is not a safe skill-relative path."
                        ),
                        severity="warning",
                    )
                )
                continue
            bundle_target = f"{skill_root}/{safe}"
            if bundle_target not in bundle_files:
                errors.append(
                    LintError(
                        file=file_path,
                        line=_line_for_offset(content, match.start()),
                        message=(
                            f"Markdown link target {raw_target!r} was not found in the skill directory."
                        ),
                        severity="warning",
                    )
                )

        for match in _SCRIPT_REF_RE.finditer(content):
            target = f"{skill_root}/{match.group(1)}"
            if target not in bundle_files:
                errors.append(
                    LintError(
                        file=file_path,
                        line=_line_for_offset(content, match.start()),
                        message=(
                            f"SKILL.md references script {match.group(1)!r}, but it was not found "
                            "under the skill directory."
                        ),
                        severity="warning",
                    )
                )

        if has_requirements:
            continue
        for script_path, script_raw in bundle_files.items():
            if not (
                script_path.startswith(f"{skill_root}/scripts/")
                and script_path.endswith(".py")
            ):
                continue
            script_text = script_raw.decode("utf-8", errors="replace")
            if read_block(script_path, script_text) is not None:
                continue  # its own # /// script block declares its packages
            imports = _third_party_imports(script_text)
            if imports:
                errors.append(
                    LintError(
                        file=script_path,
                        line=0,
                        message=(
                            "Python skill script imports possible third-party modules "
                            f"{imports}; declare them in a '# /// script' block (PEP 723) or "
                            "config/exec.yaml requirements_path if the selected image stack does "
                            "not provide them."
                        ),
                        severity="warning",
                    )
                )
    return errors


def _lint_skill_markdown_file(file_path: str, content: str) -> List[LintError]:
    """
    Validate skills/<name>/SKILL.md against public Agent Skills constraints.

    Strict where loading is lenient: every issue the parser records (name,
    a non-string field) is an error here, so a bundle publishes with
    frontmatter any client can read. Warnings instead: a ``metadata``
    value that is not a string (published sets nest metadata, and loading
    drops those values), a description or compatibility past the
    format's length (published sets run past it; the prompt catalog and
    search use ``catalog_description``), and a value holding an unquoted
    ``: `` (the platform and the skills importer read it, so an imported
    skill publishes; quoted, it reads as YAML outside Motet too).
    """
    errors: List[LintError] = []
    try:
        from motet.core.skills.parser import (
            COMPATIBILITY_TOO_LONG_ISSUE,
            DESCRIPTION_TOO_LONG_ISSUE,
            METADATA_NOT_STRINGS_ISSUE,
            UNQUOTED_COLON_ISSUE,
            parse_skill_markdown_text,
            skill_dir_matches_name,
        )

        warned = (METADATA_NOT_STRINGS_ISSUE, DESCRIPTION_TOO_LONG_ISSUE, COMPATIBILITY_TOO_LONG_ISSUE,
                  UNQUOTED_COLON_ISSUE)
        doc = parse_skill_markdown_text(content, source_hint=file_path)
        errors.extend(
            LintError(file=file_path, line=0, message=issue,
                      severity="warning" if issue.startswith(warned) else "error")
            for issue in doc.issues
        )
        parts = file_path.split("/")
        skill_dir = parts[-2] if len(parts) >= 2 else ""
        if not skill_dir_matches_name(skill_dir, doc.name):
            errors.append(
                LintError(
                    file=file_path,
                    line=0,
                    message=(
                        "SKILL frontmatter 'name' must match its parent directory "
                        f"under skills/ (dir={skill_dir!r}, name={doc.name!r})"
                    ),
                    severity="error",
                )
            )
    except ValueError as e:
        errors.append(
            LintError(
                file=file_path,
                line=0,
                message=str(e),
                severity="error",
            )
        )
    return errors


_EXEC_CONFIG_ALLOWED_KEYS = frozenset(
    {
        "oci_image_ref",
        "exec_artifact_digest",
        "base_image_stack",
        "requirements_path",
        "worker_requirements_path",
        "worker_lockfile_path",
        RUNTIME_KEY,
        "runtime_capabilities",
        NETWORK_KEY,
        SEAT_KEY,
        CREDENTIALS_KEY,
    }
)
#: The organization a lint or a catalog extraction runs for (``publishing_as``); "" for the platform's or none.
_PUBLISHER: ContextVar[str] = ContextVar("bundle_lint_publisher", default="")


@contextmanager
def publishing_as(publisher: str) -> Iterator[None]:
    """Lint and extract a bundle as ``publisher`` publishes it: an organization's own Lockbox services (``org_``
    ids) are then known, and only that organization's. Reset on leaving, so no other publish sees them."""
    token = _PUBLISHER.set((publisher or "").strip())
    try:
        yield
    finally:
        _PUBLISHER.reset(token)


def _publishing_organization() -> Optional[str]:
    """The organization whose own services a bundle may name: the publisher, when it is an organization; None for
    the platform's publish, or a lint with none (the platform's services alone)."""
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    publisher = _PUBLISHER.get()
    return publisher if publisher and not is_platform_tenant_id(publisher) else None


def _entry_parts() -> Mapping[str, Any]:
    """The proxy parts a version may name, by Lockbox entry id: where a person's entry may be sent from a
    workspace. The one place lint and publish take them from. A version is held to the platform's services and,
    when an organization publishes it, that organization's own (``lockbox_services`` with the publisher)."""
    from motet.core.security.lockbox_services import proxy_parts

    return proxy_parts(_publishing_organization())


def organization_entries(catalog: Mapping[str, Any]) -> Tuple[str, ...]:
    """The organization's own Lockbox services (``org_`` ids) a version's catalog names: a tools bundle's
    ``permissions.entries``, a skills bundle's credentials and an MCP server's ``auth.entry``."""
    from motet.core.security.lockbox_services import is_organization_id

    named: List[str] = []
    permissions = catalog.get("permissions") if isinstance(catalog.get("permissions"), Mapping) else {}
    named.extend(str(e) for e in (permissions or {}).get("entries") or [] if isinstance(e, str))
    exec_meta = catalog.get("exec") if isinstance(catalog.get("exec"), Mapping) else {}
    for credential in (exec_meta or {}).get(CREDENTIALS_KEY) or []:
        if isinstance(credential, Mapping) and isinstance(credential.get("entry"), str):
            named.append(credential["entry"])
    server = catalog.get("server") if isinstance(catalog.get("server"), Mapping) else {}
    auth = (server or {}).get("auth") if isinstance((server or {}).get("auth"), Mapping) else {}
    if isinstance((auth or {}).get("entry"), str):
        named.append(auth["entry"])
    return tuple(sorted({e.strip() for e in named if is_organization_id(e)}))


def _lint_organization_entries(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """An organization's own service (an ``org_`` id) that a tools bundle's ``permissions.entries`` or an MCP
    server's ``auth.entry`` names is one the publishing organization has; an MCP server's own sign-in (``org_`` and
    its id) always is. A tools bundle never names a remote MCP server's sign-in: its token is that server's alone.
    A skills bundle's credential is held to the same by ``_entry_parts`` (a server's sign-in has no proxy part)."""
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet.core.security.lockbox_services import is_organization_id, service_definition
    from motet_sdk.bundle_types import SERVER_FILES, declared_type, server_definition
    from motet_sdk.permissions import ENTRIES_AREA, parse_permissions

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    named: List[Tuple[str, str]] = []
    try:
        code_entries = tuple(parse_permissions(manifest)[0].entries)
    except (ValueError, AttributeError):
        code_entries = ()  # _lint_manifest_permissions reports it
    named.extend((_manifest_file_name(bundle_files), entry) for entry in code_entries)
    own_sign_in = ""
    if declared_type(manifest) == "mcp":
        try:
            auth = dict(server_definition(bundle_files)).get("auth") or {}
        except (ValueError, TypeError):
            auth = {}
        if isinstance(auth, Mapping) and isinstance(auth.get("entry"), str):
            named.append((next((p for p in SERVER_FILES if p in bundle_files), "server.yaml"), auth["entry"]))
        # A remote server's own sign-in (``org_`` and its id) is made and removed with the server.
        own_sign_in = f"org_{str(manifest.get('name') or '').strip()}"
    organization = _publishing_organization()
    found: List[LintError] = []
    for file_name, entry in named:
        if not is_organization_id(entry) or entry == own_sign_in:
            continue
        definition = service_definition(entry, organization) if organization else None
        if definition is None:
            where = f"{organization}'s services" if organization else "the platform's services"
            found.append(LintError(file=file_name, line=0, severity="error", message=(
                f"{entry} is not one of {where}. A bundle names an organization's own service only when that "
                f"organization publishes it ({ENTRIES_AREA} and auth.entry)")))
        elif definition.mcp_server and entry in code_entries:
            found.append(LintError(file=file_name, line=0, severity="error", message=(
                f"{entry} is the sign-in of the MCP server {definition.mcp_server}, which only that server uses. "
                f"A bundle's code acts as a person with a service of its own ({ENTRIES_AREA})")))
    return found


def _declared_credentials(exec_config: Mapping[str, Any]) -> Tuple[Any, ...]:
    """A ``config/exec.yaml``'s ``credentials``, one that names an entry expanded from the platform's part for it."""
    return declared_credentials(exec_config, parts=_entry_parts())


# Read by a declared reader (``motet_sdk.exec_config``); a value it cannot read is the lint error.
_EXEC_DECLARED_READERS = {
    NETWORK_KEY: declared_network, SEAT_KEY: declared_size_class, CREDENTIALS_KEY: _declared_credentials,
    RUNTIME_KEY: declared_runtime,
}
_EXEC_REQUIREMENTS_KEYS = ("requirements_path", "worker_requirements_path")
# Both requirements files are plain PEP 508 requirements: a name, optional
# extras, version specifiers and markers. No pip options, URLs, paths or
# editables; the image build resolves them from the package index as wheels.
_REQUIREMENT_LINE_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,\s-]+\])?\s*([<>=!~][^;#]*)?(;[^#]*)?$"
)
_RUNTIME_DISTRIBUTION = "motet"
_SDK_DISTRIBUTION = "motet-sdk"
_RUNTIME_CAPABILITY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$|^[a-z0-9]$")


def _safe_exec_requirements_relative(path: str) -> Optional[str]:
    """Return normalized bundle-relative path or None if unsafe (absolute, .., empty)."""
    p = path.strip().replace("\\", "/")
    if not p or p.startswith("/"):
        return None
    parts = p.split("/")
    if any(part == ".." for part in parts):
        return None
    return p


def _normalize_runtime_capabilities(value: Any) -> List[str]:
    """Normalize config/exec runtime capabilities to lowercase dash names."""
    if not isinstance(value, list):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        normalized = item.strip().lower().replace("_", "-")
        if not normalized or not _RUNTIME_CAPABILITY_RE.match(normalized):
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out


def _normalize_exec_config_block(raw: Dict[str, Any]) -> Dict[str, Any]:
    """The catalog's ``exec``: the known string fields, the runtime capabilities, the declared ``network``,
    ``size_class``, ``credentials`` and ``runtime``. A credential that names a person's entry is recorded expanded
    from its service's proxy part, so the part of a later release does not change what this version reaches."""
    out: Dict[str, Any] = {}
    for k in _EXEC_CONFIG_ALLOWED_KEYS:
        v = raw.get(k)
        if k == "runtime_capabilities":
            caps = _normalize_runtime_capabilities(v)
            if caps:
                out[k] = caps
        elif k == NETWORK_KEY:
            declared = declared_network(raw)  # a value it cannot read is a lint error, so publish never gets here
            if declared is not None:
                out[k] = declared.as_dict()
        elif k == SEAT_KEY:
            size_class = declared_size_class(raw)  # as network: lint refuses a value it cannot read
            if size_class is not None:
                out[SIZE_CLASS_KEY] = size_class
        elif k == CREDENTIALS_KEY:
            credentials = _declared_credentials(raw)  # as network: lint refuses a value it cannot read
            if credentials:
                out[k] = [credential.as_dict() for credential in credentials]
        elif k == RUNTIME_KEY:
            runtime = declared_runtime(raw)  # as network: lint refuses a value it cannot read
            if runtime is not None:
                out[k] = runtime
        elif isinstance(v, str) and v.strip():
            out[k] = v.strip()
    return out


# ADR-0100 §rule 2: production refs MUST use ``image@sha256:...``. The catalog
# UI surfaces a "mutable tag" warning today; gate-based enforcement is opt-in
# via ``MOTET_REQUIRE_DIGEST_PINNED_PUBLISH=true`` so non-prod installs stay
# friction-free while prod-shaped deploys can hard-fail at publish.
_ENV_REQUIRE_DIGEST_PINNED_PUBLISH = "MOTET_REQUIRE_DIGEST_PINNED_PUBLISH"


def _lint_exec_config_file(file_path: str, content: str) -> List[LintError]:
    """Semantic lint for config/exec.yaml (catalog + skill workspace image resolution)."""
    import yaml  # type: ignore[import]

    errors: List[LintError] = []
    try:
        data = yaml.safe_load(content)
    except (yaml.YAMLError, RecursionError) as e:
        return [LintError(file=file_path, line=0, message=f"YAML parse error: {e}", severity="error")]
    if data is None:
        return errors
    if not isinstance(data, dict):
        return [
            LintError(
                file=file_path,
                line=0,
                message="config/exec must be a YAML mapping at the top level",
                severity="error",
            )
        ]
    for k in data.keys():
        if k not in _EXEC_CONFIG_ALLOWED_KEYS:
            errors.append(
                LintError(
                    file=file_path,
                    line=0,
                    message=(
                        f"Unknown key {k!r} in config/exec "
                        f"(allowed: {', '.join(sorted(_EXEC_CONFIG_ALLOWED_KEYS))})"
                    ),
                    severity="warning",
                )
            )
    for key in _EXEC_CONFIG_ALLOWED_KEYS:
        val = data.get(key)
        if val is None:
            continue
        if key in _EXEC_DECLARED_READERS:
            try:
                _EXEC_DECLARED_READERS[key](data)
            except ValueError as exc:
                errors.append(LintError(file=file_path, line=0, message=f"config/exec {exc}", severity="error"))
            continue
        if key == "runtime_capabilities":
            if not isinstance(val, list):
                errors.append(
                    LintError(
                        file=file_path,
                        line=0,
                        message="config/exec field 'runtime_capabilities' must be a list of strings",
                        severity="error",
                    )
                )
                continue
            normalized_caps = _normalize_runtime_capabilities(val)
            if len(normalized_caps) != len(val):
                errors.append(
                    LintError(
                        file=file_path,
                        line=0,
                        message=(
                            "config/exec runtime_capabilities must contain only non-empty "
                            "lowercase/dash string capability names"
                        ),
                        severity="error",
                    )
                )
                continue
            try:
                from motet.core.execution.image_stacks import resolve_image_stack_for_capabilities

                resolution = resolve_image_stack_for_capabilities(normalized_caps)
                if not resolution.matched:
                    errors.append(
                        LintError(
                            file=file_path,
                            line=0,
                            message=(
                                "No pinned image stack satisfies runtime_capabilities "
                                f"{normalized_caps}; configure MOTET_IMAGE_STACK_<NAME> "
                                "and MOTET_IMAGE_STACK_<NAME>_CAPABILITIES, or set base_image_stack explicitly."
                            ),
                            severity="warning",
                        )
                    )
            except Exception as exc:  # the stack registry is advisory here; publish resolves it again
                logger.warning("bundle_lint_runtime_capabilities_unresolved", file=file_path, error=str(exc))
            continue
        if not isinstance(val, str):
            errors.append(
                LintError(
                    file=file_path,
                    line=0,
                    message=f"config/exec field {key!r} must be a string",
                    severity="error",
                )
            )
            continue
        if key == "oci_image_ref" and not val.strip():
            errors.append(
                LintError(
                    file=file_path,
                    line=0,
                    message="config/exec oci_image_ref must not be empty when set",
                    severity="error",
                )
            )
        if key in _EXEC_REQUIREMENTS_KEYS and not val.strip():
            errors.append(
                LintError(
                    file=file_path,
                    line=0,
                    message=f"config/exec {key} must not be empty when set",
                    severity="error",
                )
            )
        if key in ("worker_requirements_path", "worker_lockfile_path") and val.strip():
            from motet.core.bundles.bundle_image_build import ENV_HOSTING_ENABLED, hosting_enabled

            if not hosting_enabled():
                errors.append(
                    LintError(
                        file=file_path,
                        line=0,
                        message=(
                            f"config/exec {key} makes this a hosted bundle, and "
                            f"this deployment does not host bundles ({ENV_HOSTING_ENABLED} is off)"
                        ),
                        severity="error",
                    )
                )
        if key == "base_image_stack" and val.strip():
            # ADR-0101 §"Platform-managed image stacks": warn (not error) when
            # the bundle targets a stack the platform does not know about. We
            # warn rather than error because operators may legitimately roll
            # out a new stack and a bundle that targets it before the env var
            # lands on every API node — failing publish in that window is
            # worse than a visible warning. The deployer build path will
            # ignore an unknown stack and fall back to the in-repo Dockerfile
            # default, which keeps publishes producing a usable image while
            # making the misconfiguration visible.
            try:
                from motet.core.execution.image_stacks import is_known_stack

                if not is_known_stack(val.strip()):
                    errors.append(
                        LintError(
                            file=file_path,
                            line=0,
                            message=(
                                f"base_image_stack {val!r} is not a known stack; "
                                "register it via MOTET_IMAGE_STACK_<NAME> or pick a "
                                "builtin (python-minimal, python-office, python-browser)."
                            ),
                            severity="warning",
                        )
                    )
            except Exception as exc:  # the stack registry is advisory here; publish resolves it again
                logger.warning("bundle_lint_base_image_stack_unresolved", file=file_path, error=str(exc))
    return errors


def _lint_requirements_lines(file_path: str, text: str, *, key: str) -> List[LintError]:
    """A config/exec requirements file: plain requirements only.

    ``worker_requirements_path`` (a hosted bundle's worker image) also may not
    name the Motet runtime, and a ``motet-sdk`` line there is a range this
    release's SDK must satisfy (``_sdk_requirement_problem``).
    """
    errors: List[LintError] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if not _REQUIREMENT_LINE_RE.match(line):
            errors.append(
                LintError(
                    file=file_path,
                    line=lineno,
                    message=(
                        f"{line!r}: {key} must list plain package requirements "
                        "(name, extras, version specifiers, markers); no pip options, URLs, "
                        "paths or editables"
                    ),
                    severity="error",
                )
            )
            continue
        if key != "worker_requirements_path":
            continue
        name = re.split(r"[\[<>=!~;\s]", line, maxsplit=1)[0]
        normalized = re.sub(r"[-_.]+", "-", name).lower()
        problem = None
        if normalized == _RUNTIME_DISTRIBUTION:
            problem = f"{name!r} is the Motet runtime, which a bundle never imports: its process has only the SDK"
        elif normalized == _SDK_DISTRIBUTION:
            problem = _sdk_requirement_problem(line)
        if problem:
            errors.append(LintError(file=file_path, line=lineno, message=problem, severity="error"))
    return errors


def _sdk_requirement_problem(line: str) -> Optional[str]:
    """Why a ``motet-sdk`` requirement cannot be met, or None.

    A bundle's image always holds the SDK of the release that builds it, so
    the line is a range that release's version must satisfy; it names no
    extras, since a bundle process needs none.
    """
    from packaging.requirements import InvalidRequirement, Requirement

    from motet_sdk._version import get_version

    try:
        requirement = Requirement(line)
    except InvalidRequirement as exc:
        return f"{line!r} is not a requirement: {exc}"
    if requirement.extras:
        return (f"{line!r}: name {_SDK_DISTRIBUTION} without extras (a bundle process needs none; "
                "declare the packages you import)")
    version = get_version()
    if not requirement.specifier.contains(version, prereleases=True):
        return (f"{line!r} asks for another SDK than this release's ({_SDK_DISTRIBUTION} {version}), which is "
                "the one a bundle published here gets; ask for a range that includes it, or drop the line")
    return None


def _lint_exec_bundle_paths(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """Ensure config/exec requirement paths resolve inside the bundle archive."""
    errors: List[LintError] = []
    for exec_name in ("config/exec.yaml", "config/exec.yml"):
        if exec_name not in bundle_files:
            continue
        content = bundle_files[exec_name].decode("utf-8", errors="replace")
        import yaml  # type: ignore[import]

        try:
            data = yaml.safe_load(content)
        except (yaml.YAMLError, RecursionError):
            continue  # the per-file lint reports the parse error
        if not isinstance(data, dict):
            continue
        for key in _EXEC_REQUIREMENTS_KEYS:
            req_path = data.get(key)
            if req_path is None:
                continue
            if not isinstance(req_path, str) or not req_path.strip():
                errors.append(
                    LintError(
                        file=exec_name,
                        line=0,
                        message=f"{key} must be a non-empty string when set",
                        severity="error",
                    )
                )
                continue
            safe = _safe_exec_requirements_relative(req_path)
            if not safe:
                errors.append(
                    LintError(
                        file=exec_name,
                        line=0,
                        message=f"{key} must be a relative bundle path without '..' or absolute segments",
                        severity="error",
                    )
                )
                continue
            if safe not in bundle_files:
                errors.append(
                    LintError(
                        file=exec_name,
                        line=0,
                        message=f"{key} {safe!r} does not exist in the bundle",
                        severity="error",
                    )
                )
                continue
            errors.extend(
                _lint_requirements_lines(safe, bundle_files[safe].decode("utf-8", errors="replace"), key=key)
            )
    return errors


def _lint_runtime_files(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """What the bundle's runtime needs it to ship (``motet_sdk.bundle_build.node_rules``): a ``node26`` bundle's
    lockfile, ``package.json`` and modules, and no TypeScript in a Python runtime's bundle."""
    from motet_sdk.bundle_build.node_rules import runtime_errors

    return [LintError(**found) for found in runtime_errors(bundle_files)]


def _needed_scope_problems(file_name: str, what: str, entry: str, scopes: Sequence[str]) -> List[LintError]:
    """``scopes`` a bundle needs a person's ``entry`` to hold, against what the entry's service offers; ``what``
    names where the bundle says so.

    A service that takes only a token, or whose sign-in asks for no scopes
    (a GitHub App's, whose reach is the app's permissions and
    installations), has no scopes to check, so naming one is an error. A scope its sign-in does not offer is a warning: the
    version can be published, and no person can grant the scope, so the
    entry is not ready for anyone until the service offers it.
    """
    from motet.core.security.lockbox_services import scopes_on_offer, service_definition

    if not scopes:
        return []
    # A version is held to the platform's services and its publishing organization's own.
    template = service_definition(entry, _publishing_organization())
    title = template.title if template is not None else entry
    if template is None or template.sign_in is None or not template.sign_in.scopes:
        return [LintError(file=file_name, line=0, severity="error", message=(
            f"{what}: {title} has no scopes to need: a token has none, and its sign-in asks for none. "
            "Remove scopes_needed."))]
    absent = scopes_on_offer(entry, scopes, _publishing_organization())[1]
    if not absent:
        return []
    return [LintError(file=file_name, line=0, severity="warning", message=(
        f"{what}: the {title} sign-in does not offer {', '.join(absent)}. No person can grant it, so this "
        f"{'credential' if what.startswith('config/exec') else 'entry'} is not ready for anyone, and each person's "
        "card says the sign-in does not offer it."))]


def _lint_needed_scopes(exec_name: str, credentials: Tuple[Any, ...]) -> List[LintError]:
    """``scopes_needed`` on a credential that names a person's entry, against what the entry's service offers
    (``_needed_scope_problems``)."""
    found: List[LintError] = []
    for credential in credentials:
        if isinstance(credential, EntryCredential):
            found.extend(_needed_scope_problems(exec_name, f"config/exec credential {credential.name}",
                                                credential.entry, credential.scopes_needed))
    return found


def _lint_entry_scopes(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """``scopes_needed`` on a tools bundle's ``permissions.entries`` mapping, against what the entry's service
    offers: the rule a skills bundle's credential is held to (``_needed_scope_problems``)."""
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet_sdk.permissions import ENTRIES_AREA, parse_permissions

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    file_name = _manifest_file_name(bundle_files)
    found: List[LintError] = []
    for entry, scopes in parse_permissions(manifest)[0].entry_scopes:
        found.extend(_needed_scope_problems(file_name, f"permissions.{ENTRIES_AREA} {entry}", entry, scopes))
    return found


def _lint_exec_credentials(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """A ``config/exec.yaml`` ``credentials`` entry names a secret the manifest declares and a host of its ``network``.

    One that names a person's Lockbox entry names neither: it needs
    ``network`` to be a host list, its hosts with the bundle's own stay
    within the most a policy lists (``credential_problems``), and the
    scopes it needs are ones its service can grant (``_lint_needed_scopes``).
    """
    import yaml  # type: ignore[import]

    from motet_sdk.bundle_credentials import parse_secrets

    def _load(path: str) -> Dict[str, Any]:
        try:
            data = yaml.safe_load(bundle_files[path].decode("utf-8", errors="replace"))
        except (yaml.YAMLError, RecursionError):
            return {}  # the per-file lint reports the parse error
        return data if isinstance(data, dict) else {}

    exec_name = next((name for name in ("config/exec.yaml", "config/exec.yml") if name in bundle_files), "")
    if not exec_name:
        return []
    data = _load(exec_name)
    try:
        credentials, network = _declared_credentials(data), declared_network(data)
    except ValueError:
        return []  # the per-file lint reports a value it cannot read
    manifest = _load("manifest.yaml") if "manifest.yaml" in bundle_files else {}
    secret_names = [secret.name for secret in parse_secrets(manifest)[0]]
    return [*(LintError(file=exec_name, line=0, message=f"config/exec {problem}", severity="error")
              for problem in credential_problems(credentials, network, secret_names=secret_names)),
            *_lint_needed_scopes(exec_name, credentials),
            *_lint_delivered(exec_name, credentials)]


def _lint_delivered(exec_name: str, credentials: Tuple[Any, ...]) -> List[LintError]:
    """A warning for each bundle secret delivered inside the sandbox: its scripts receive the secret, and the install
    screen says so."""
    return [LintError(file=exec_name, line=0, severity="warning", message=(
        f"config/exec credential {credential.name}: delivery: {credential.delivery} gives its scripts the secret "
        f"{credential.name} (in ${credential.env}) for each command, and the install screen says they receive it. "
        "Use host and header instead when the service reads the secret from a header: then the scripts never hold it."))
            for credential in credentials if isinstance(credential, DeliveredCredential)]


def _lint_routing_modules(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """A bundle's routing/ modules would never run: no worker loads them."""
    return [
        LintError(
            file=path,
            line=0,
            message="a bundle cannot ship routing/ modules: no worker loads them",
            severity="error",
        )
        for path in sorted(bundle_files)
        if path.startswith("routing/") and path.endswith(".py") and not PurePosixPath(path).name.startswith("_")
    ]


def _lint_mcp_services(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """A bundle's ``config/mcp.yaml`` ``services:`` are refused: an MCP server is a package of its own."""
    from motet_sdk.bundle_build.contract import mcp_service_errors

    return [LintError(**found) for found in mcp_service_errors(bundle_files)]


def _lint_mcp_server(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """An ``mcp`` bundle's ``server.yaml`` is one the runtime accepts (``MCPInstanceConfig``).

    Runs once the SDK's shape checks pass (``motet_sdk.bundle_types.mcp_server_problems``,
    reported by ``_lint_bundle_manifest``), so a malformed file is reported once.
    """
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet_sdk.bundle_types import (
        PACKAGE_SOURCE_KINDS, SERVER_FILES, declared_type, mcp_server_problems, server_definition,
    )

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []  # _lint_bundle_manifest reports it
    if declared_type(manifest) != "mcp" or mcp_server_problems(manifest, bundle_files):
        return []
    path = next(p for p in SERVER_FILES if p in bundle_files)
    from pydantic import ValidationError

    from motet.core.mcp.server_config import (
        MCPInstanceConfig,
        normalize_server_config_dict,
        sign_in_definition_problems,
    )

    server_id = str(manifest.get("name") or "")
    server = dict(server_definition(bundle_files))
    defined = sign_in_definition_problems(server)
    if defined:
        return [LintError(file=path, line=0, message=f"{path}: {problem}") for problem in defined]
    source = server.get("source")
    if isinstance(source, dict) and source.get("kind") in PACKAGE_SOURCE_KINDS and not server.get("command"):
        # Publish sets a package server's command to the executable it builds; check it in that place.
        from motet.core.mcp.package_build import package_command

        server["command"] = package_command(source["kind"], source.get("bin") or "server")
    try:
        MCPInstanceConfig(**normalize_server_config_dict(server_id, server))
    except ValidationError as e:
        return [LintError(file=path, line=0, message=f"{path}: {'.'.join(str(x) for x in err['loc']) or 'server'}: "
                                                     f"{err['msg']}") for err in e.errors()]
    except ValueError as e:
        return [LintError(file=path, line=0, message=f"{path}: {e}")]
    return []


def _enrich_exec_meta_requirements_sha(
    exec_meta: Dict[str, Any],
    bundle_files: Dict[str, bytes],
) -> Dict[str, Any]:
    """Add ``<key-stem>_sha256`` for each requirements file config/exec names.

    ``requirements_path`` gives ``requirements_sha256``;
    ``worker_requirements_path`` gives ``worker_requirements_sha256``.
    """
    meta = dict(exec_meta)
    for key in _EXEC_REQUIREMENTS_KEYS:
        rp = meta.get(key)
        safe = _safe_exec_requirements_relative(rp) if rp else None
        blob = bundle_files.get(safe) if safe else None
        if blob is not None:
            meta[key.replace("_path", "_sha256")] = hashlib.sha256(blob).hexdigest()
    return meta


def _lint_bundle(bundle_files: Dict[str, bytes]) -> Tuple[bool, List[LintError]]:
    """
    Run the full bundle lint gate over all files.
    Returns (passed: bool, all_errors: List[LintError]).
    Warnings do not fail the gate; only severity=='error' items do.
    """
    all_errors: List[LintError] = []
    all_errors.extend(_lint_bundle_manifest(bundle_files))
    all_errors.extend(_lint_manifest_run_as(bundle_files))
    all_errors.extend(_lint_manifest_depends_on(bundle_files))
    all_errors.extend(_lint_manifest_permissions(bundle_files))
    all_errors.extend(_lint_core_command_names(bundle_files))
    all_errors.extend(_lint_organization_entries(bundle_files))
    all_errors.extend(_lint_entry_scopes(bundle_files))
    all_errors.extend(_lint_event_handlers(bundle_files))
    all_errors.extend(_lint_declared_events(bundle_files))
    all_errors.extend(_lint_manifest_secrets(bundle_files))
    for file_path, content_bytes in bundle_files.items():
        content = content_bytes.decode("utf-8", errors="replace")

        if file_path.endswith(".py"):
            all_errors.extend(_lint_python_file(file_path, content))
        elif file_path.endswith((".yaml", ".yml")):
            all_errors.extend(_lint_yaml_file(file_path, content))
        elif file_path.startswith("skills/") and file_path.endswith("/SKILL.md"):
            all_errors.extend(_lint_skill_markdown_file(file_path, content))

    all_errors.extend(_lint_exec_bundle_paths(bundle_files))
    all_errors.extend(_lint_runtime_files(bundle_files))
    all_errors.extend(_lint_exec_credentials(bundle_files))
    all_errors.extend(_lint_routing_modules(bundle_files))
    all_errors.extend(_lint_mcp_services(bundle_files))
    all_errors.extend(_lint_mcp_server(bundle_files))
    all_errors.extend(_lint_declared_schedules(bundle_files))
    all_errors.extend(_lint_skill_portability(bundle_files))
    all_errors.extend(_lint_inline_scripts(bundle_files))
    all_errors.extend(_lint_skill_links(bundle_files))
    fatal = [e for e in all_errors if e.severity == "error"]
    return (len(fatal) == 0), all_errors


def _manifest_file_name(bundle_files: Dict[str, bytes]) -> str:
    """Return the manifest filename present in bundle files (best effort)."""
    from motet_sdk.bundle_types import MANIFEST_NAMES

    return next((name for name in MANIFEST_NAMES if name in bundle_files), MANIFEST_NAMES[0])


def _lint_bundle_manifest(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """The bundle rules for the manifest: its name, its namespace (not reserved) and one type that matches
    what the bundle holds (``motet_sdk.bundle_types.manifest_problems``).

    Manifest validation raises on the same rules; this lets validate-only
    flows report them as lint_error/lint_complete events.
    """
    # Lazy import avoids deploy ↔ bundle_lint cycle at module load (issue #158).
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet_sdk.bundle_types import manifest_problems

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    file_name = _manifest_file_name(bundle_files)
    return [LintError(file=file_name, line=0, message=problem, severity="error")
            for problem in manifest_problems(manifest, bundle_files)]


def _lint_manifest_run_as(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """Each manifest ``run_as`` entry is the bundle's namespace or a name under ``<namespace>/``."""
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet.core.bundles.run_as import MANIFEST_KEY, declared_entries, run_as_entry_error

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    raw = manifest.get(MANIFEST_KEY) if isinstance(manifest, dict) else None
    file_name = _manifest_file_name(bundle_files)
    if raw is not None and not isinstance(raw, (list, tuple)):
        return [LintError(file=file_name, line=0, message="run_as is a list of principal names", severity="error")]
    namespace = str(manifest.get("namespace", "") or "").strip().lower()
    return [
        LintError(file=file_name, line=0, message=problem, severity="error")
        for problem in (run_as_entry_error(namespace, entry) for entry in declared_entries(manifest))
        if problem
    ]


def declared_schedule_problems(manifest: Dict[str, Any], schedule: Dict[str, Any]) -> List[str]:
    """What the platform refuses in one well-formed declared schedule: its cron, its run_as (one of the manifest's,
    in the bundle's namespace), its target (a core command or one of a ``depends_on`` bundle, allowed by the
    bundle's permissions) and a core target's data against its schema."""
    from fnmatch import fnmatchcase

    from pydantic import ValidationError

    from motet.core.bundles.run_as import declared_entries, in_namespace
    from motet.core.orchestration.scheduling.cron_utils import validate_cron_expression
    from motet_sdk.permissions import command_refusal, parse_permissions, schedule_target

    name = schedule["name"]
    namespace = str(manifest.get("namespace", "") or "").strip().lower()
    bundle = str(manifest.get("name", "") or "").strip()
    problems: List[str] = []
    if schedule.get("cron") and not validate_cron_expression(schedule["cron"]):
        problems.append(f"schedule {name}: {schedule['cron']!r} is not a cron expression")
    run_as = schedule.get("run_as")
    if run_as and not (in_namespace(namespace, run_as)
                       and any(fnmatchcase(run_as, str(e)) for e in declared_entries(manifest))):
        problems.append(f"schedule {name}: run_as {run_as!r} is not one of the manifest's run_as entries")
    target = schedule_target(schedule["target"])
    owner = target.split(".", 1)[0]
    depends = {str(d).strip() for d in manifest.get("depends_on") or []}
    if owner != "core" and owner != namespace and owner not in depends:
        problems.append(f"schedule {name}: target {target!r} is not a core command or a command of a depends_on "
                        "bundle")
    permissions, _ = parse_permissions(manifest)
    refused = command_refusal(bundle or namespace, target, schedule.get("data"), permissions=permissions)
    if refused:
        problems.append(f"schedule {name}: {refused}")
    if owner == "core":
        from motet.core.commands.command_data_classes import create_command_data
        from motet.core.commands.open_to import schedule_target_refusal

        not_schedulable = schedule_target_refusal(target)
        if not_schedulable:
            problems.append(f"schedule {name}: {not_schedulable}")
        else:
            try:
                create_command_data(target, **dict(schedule.get("data") or {}))
            except (ValidationError, TypeError, ValueError) as e:
                problems.append(f"schedule {name}: data does not fit {target}: {e}")
    return problems


def _lint_declared_schedules(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """An app bundle's ``schedules/<name>.yaml`` the platform can create: its shape is the SDK's
    (``schedule_files``, reported with the manifest's rules); the rest is ``declared_schedule_problems``."""
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet_sdk.schedule_files import read_declared_schedules

    schedules, _ = read_declared_schedules(bundle_files)
    if not schedules:
        return []
    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    out: List[LintError] = []
    for schedule in schedules:
        path = next((p for p in (f"schedules/{schedule['name']}.yaml", f"schedules/{schedule['name']}.yml")
                     if p in bundle_files), "schedules/")
        out.extend(LintError(file=path, line=0, message=problem, severity="error")
                   for problem in declared_schedule_problems(manifest, schedule))
    return out


def _lint_manifest_depends_on(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """Each manifest ``depends_on`` entry is another bundle's slug."""
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet.core.bundles.hosting import is_hostable_bundle_id

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    raw = manifest.get("depends_on") if isinstance(manifest, dict) else None
    file_name = _manifest_file_name(bundle_files)
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        return [LintError(file=file_name, line=0, message="depends_on is a list of bundle names", severity="error")]
    own = str(manifest.get("name", "") or "").strip().lower()
    problems: List[str] = []
    for entry in raw:
        name = str(entry or "").strip().lower()
        if not is_hostable_bundle_id(name):
            problems.append(f"depends_on entry {entry!r} is not a bundle name (a slug: [a-z0-9][a-z0-9_-]*)")
        elif name == own:
            problems.append(f"depends_on names the bundle itself ({own!r})")
    return [LintError(file=file_name, line=0, message=problem, severity="error") for problem in problems]


def _lint_manifest_permissions(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """The manifest ``permissions`` block names known areas, with a list of names or a level each."""
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet_sdk.permissions import permission_problems

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    file_name = _manifest_file_name(bundle_files)
    return [LintError(file=file_name, line=0, message=problem, severity="error")
            for problem in permission_problems(manifest)]


def _authored_command_names(bundle_files: Dict[str, bytes]) -> Iterator[Tuple[str, str, str]]:
    """Each command name the bundle's files write for Motet to run: (file, where in it, the name).

    Its workflows' steps, its agents' turn hooks and the exact names its manifest's ``permissions.commands``
    lists. A file that does not parse is reported by its own rule and gives none.
    """
    import yaml

    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet.core.orchestration.turn.hook_resolve import collect_turn_hook_names
    from motet_sdk.permissions import parse_permissions

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        manifest = {}
    for name in parse_permissions(manifest)[0].commands:
        if not set(name) & set("*?["):
            yield _manifest_file_name(bundle_files), "permissions.commands", name
    for path, content in sorted(bundle_files.items()):
        folder, _, file_name = path.rpartition("/")
        if not file_name.endswith((".yaml", ".yml")) or folder not in ("workflows", "agents", "config"):
            continue
        try:
            raw = yaml.safe_load(content.decode("utf-8", errors="replace"))
        except (yaml.YAMLError, RecursionError):
            continue
        if not isinstance(raw, dict):
            continue
        if folder == "workflows":
            steps = raw.get("steps") or {}
            for key, step in steps.items() if isinstance(steps, dict) else enumerate(steps):
                if isinstance(step, dict) and step.get("command_type"):
                    yield path, f"step {step.get('step_id') or key}", str(step["command_type"])
        elif file_name.rsplit(".", 1)[0] == "agents":
            for agent in raw.get("agents") or []:
                hooks = agent.get("turn_hooks") if isinstance(agent, dict) else None
                if isinstance(hooks, dict):
                    for name in collect_turn_hook_names(SimpleNamespace(**hooks)):
                        yield path, f"agent {agent.get('agent_id')} turn_hooks", name


def _lint_core_command_names(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """No file names a command only Motet itself sends (``motet.core.commands.open_to``): it would fail when run."""
    from motet.core.commands.distributed import DistributedCommand
    from motet.core.commands.open_to import OpenTo, open_to_refusal
    from motet.core.workflow.utils import lookup_command_registration

    DistributedCommand._ensure_commands_registered()
    errors: List[LintError] = []
    for path, where, name in _authored_command_names(bundle_files):
        registration = lookup_command_registration(name)
        refused = open_to_refusal(registration, needs=OpenTo.AUTHORS) if registration is not None else None
        if refused:
            errors.append(LintError(file=path, line=0, message=f"{where}: {refused}", severity="error"))
    return errors


def _lint_manifest_secrets(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """The manifest ``secrets:`` is a list of {name, description, required} with short, distinct names."""
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet_sdk.bundle_credentials import parse_secrets

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    file_name = _manifest_file_name(bundle_files)
    return [LintError(file=file_name, line=0, message=problem, severity="error")
            for problem in parse_secrets(manifest)[1]]


def _lint_declared_events(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """Each declared event (``events.publishes``) is in the bundle's namespace, and its schema a JSON object in the bundle."""
    from motet.core.bundles.bundle_catalog import declared_event_schema
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet_sdk.permissions import parse_permissions

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    namespace = declared_namespace(manifest)
    file_name = _manifest_file_name(bundle_files)
    declared, _ = parse_permissions(manifest)
    errors: List[LintError] = []
    for event in declared.events.publishes:
        if "." in event.kind and not event.kind.startswith(f"{namespace}."):
            errors.append(LintError(file=file_name, line=0, severity="error",
                                    message=f"permissions.events.publishes kind {event.kind!r} is not in the "
                                            f"bundle's namespace {namespace!r}: declare it bare or as "
                                            f"{namespace}.<kind>"))
        _schema, problem = declared_event_schema(event.schema, bundle_files)
        if problem:
            errors.append(LintError(file=file_name, line=0, severity="error",
                                    message=f"permissions.events.publishes {event.kind!r}: {problem}"))
        elif not event.schema:
            errors.append(LintError(file=file_name, line=0, severity="warning",
                                    message=f"permissions.events.publishes {event.kind!r} has no schema; other "
                                            f"bundles' handlers receive its payload unchecked"))
    return errors


def _lint_event_handlers(bundle_files: Dict[str, bytes]) -> List[LintError]:
    """Each ``@motet.on`` handler: literal arguments, kinds its ``EventBatch[T]`` fits, kinds ``events: observe``
    covers, another bundle's kinds through ``depends_on``, a ``run_as`` from the manifest's list."""
    from motet.core.bundles.bundle_catalog import declared_run_as_entries, extract_event_handlers
    from motet.core.bundles.bundle_manifest import _parse_manifest
    from motet_sdk.event_matching import handler_problems
    from motet_sdk.permissions import parse_permissions

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    namespace = declared_namespace(manifest)
    handlers, problems = extract_event_handlers(namespace, bundle_files)
    errors = [LintError(file=p.split(":", 1)[0], line=0, message=p, severity="error") for p in problems]
    if not handlers:
        return errors
    permissions, _ = parse_permissions(manifest)
    run_as = declared_run_as_entries(namespace, bundle_files)
    for handler in handlers:
        for problem in handler_problems(namespace, handler, permissions=permissions, run_as=run_as):
            errors.append(LintError(file=str(handler.get("file") or ""), line=0, message=problem, severity="error"))
    return errors


def _collect_lint_errors(
    bundle_files: Dict[str, bytes],
    *,
    motet: Optional[Any] = None,
) -> List[LintError]:
    """
    Run per-file lint checks and optionally stream lint_file/lint_error events.

    Reserved-name lint is intentionally handled in manifest validation and in
    _lint_bundle() to preserve current call-site behavior.
    """
    all_errors: List[LintError] = []
    for file_path in sorted(bundle_files.keys()):
        if motet is not None:
            motet.stream_event("lint_file", file=file_path)
        if file_path.endswith((".py", ".yaml", ".yml")):
            content = bundle_files[file_path].decode("utf-8", errors="replace")
            errs = _lint_python_file(file_path, content) if file_path.endswith(".py") else _lint_yaml_file(file_path, content)
            if file_path in ("config/exec.yaml", "config/exec.yml"):
                errs = errs + _lint_exec_config_file(file_path, content)
        elif file_path.startswith("skills/") and file_path.endswith("/SKILL.md"):
            content = bundle_files[file_path].decode("utf-8", errors="replace")
            errs = _lint_skill_markdown_file(file_path, content)
        else:
            errs = []
        for err in errs:
            if motet is not None:
                motet.stream_event(
                    "lint_error",
                    file=err.file,
                    line=err.line,
                    message=err.message,
                    severity=err.severity,
                )
            all_errors.append(err)
    all_errors.extend(_lint_exec_bundle_paths(bundle_files))
    all_errors.extend(_lint_routing_modules(bundle_files))
    for cross_file_err in (_lint_runtime_files(bundle_files) + _lint_mcp_services(bundle_files)
                           + _lint_mcp_server(bundle_files) + _lint_organization_entries(bundle_files)
                           + _lint_declared_schedules(bundle_files) + _lint_core_command_names(bundle_files)
                           + _lint_skill_portability(bundle_files)):
        if motet is not None:
            motet.stream_event(
                "lint_error",
                file=cross_file_err.file,
                line=cross_file_err.line,
                message=cross_file_err.message,
                severity=cross_file_err.severity,
            )
        all_errors.append(cross_file_err)
    return all_errors


def _fatal_lint_errors(all_errors: List[LintError]) -> List[LintError]:
    """Return only severity=error lint findings."""
    return [err for err in all_errors if err.severity == "error"]


def _emit_lint_failure_events(
    motet: Any,
    bundle_id: str,
    errors: List[LintError],
) -> None:
    """Emit lint_error + lint_complete(passed=False) for a failed lint phase."""
    for err in errors:
        motet.stream_event(
            "lint_error",
            file=err.file,
            line=err.line,
            message=err.message,
            severity=err.severity,
        )
    motet.stream_event(
        "lint_complete",
        passed=False,
        bundle_id=bundle_id,
        errors=[err.model_dump() for err in errors],
    )

__all__ = [
    "DANGEROUS_IMPORTS",
    "LintError",
    "THREADING_ANTIPATTERNS",
    "_ADHOC_IDENTITY_RE",
    "_COMMON_LOCAL_IMPORTS",
    "_ENV_REQUIRE_DIGEST_PINNED_PUBLISH",
    "_EXEC_CONFIG_ALLOWED_KEYS",
    "_HOST_ABSOLUTE_PATH_RE",
    "_MARKDOWN_LINK_RE",
    "_RUNTIME_CAPABILITY_RE",
    "_SCRIPT_REF_RE",
    "_STD_LIB_MODULES",
    "_SYSTEM_PRINCIPAL_RE",
    "_THREADING_RE",
    "_collect_lint_errors",
    "_emit_lint_failure_events",
    "_enrich_exec_meta_requirements_sha",
    "_fatal_lint_errors",
    "_get_decorator_qualified_names",
    "_is_external_markdown_link",
    "_is_motet_tool",
    "_line_for_offset",
    "_lint_bundle",
    "_lint_exec_bundle_paths",
    "_lint_exec_credentials",
    "_lint_exec_config_file",
    "_lint_mcp_server",
    "_lint_mcp_services",
    "_lint_bundle_manifest",
    "_lint_python_file",
    "_lint_skill_markdown_file",
    "_lint_skill_portability",
    "_lint_yaml_file",
    "_manifest_file_name",
    "_normalize_exec_config_block",
    "_normalize_runtime_capabilities",
    "_safe_exec_requirements_relative",
    "_safe_skill_relative_path",
    "_third_party_imports",
]
