"""
Motet SDK - Check a bundle against this SDK's contract

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    The static checks ``motet bundle lint`` and ``bundle check`` add to
    the platform's linter, so a bundle that publish (or the bundle process
    importing it) would refuse fails on the laptop. Nothing is imported from
    the bundle and nothing runs in Docker:

    - the manifest: ``manifest.yaml`` read with the SDK's schema
      (``motet_sdk.manifest.validate_manifest``: ``format_version``,
      ``type``, ``namespace``, ``name``, ``version``, ``permissions``,
      ``secrets``), and the bundle rules publish applies
      (``motet_sdk.bundle_types.manifest_problems``: the name and namespace,
      and one type whose parts are all the bundle holds);
    - imports from ``motet_sdk``: every name the bundle imports exists in
      this SDK;
    - ``@motet.tool``: called, with a non-empty ``description``;
    - ``@motet.command``: no routing keywords (``ROUTING_KEYWORDS``:
      ``required_capabilities``, ``capability_inference``,
      ``preferred_pool_type``). A bundle's commands run on its own bundle
      seat (``BUNDLE_ROUTING_RULE``); the platform's linter refuses the same
      keywords with ``command_routing_errors``;
    - ``@motet.command(activity=...)``: a string literal that is plain text
      on one line, at most 80 characters (``command_activity_errors``,
      ``motet_sdk.streams.activity_label_problem``); the platform's linter
      runs the same check;
    - ``@motet.tool(presentation={"activity": ...})``: the tool's row label,
      held to the same rule (``tool_activity_errors``); a ``presentation``
      that is not a dict literal is not checked here;
    - ``config/mcp.yaml``: a bundle does not declare MCP servers
      (``mcp_service_errors``). Its tools would be named in four parts,
      which a model's tool call cannot reach; an MCP server is a bundle
      of its own. The platform's linter runs the same check;
    - the runtime's files (``node_rules.runtime_errors``): a ``node26``
      bundle's lockfile, ``package.json`` and modules, and no TypeScript in
      a Python runtime's bundle. The platform's linter runs the same rules.

    Each finding has the platform linter's shape (``file``, ``line``,
    ``message``, ``severity``) and says what to change.

Dependencies:
    - ast: reading bundle code without importing it
    - motet_sdk.manifest: the manifest schema
    - motet_sdk.bundle_types: the bundle type, name and namespace rules
    - yaml: manifest.yaml

Usage:
    from motet_sdk.bundle_build.contract import contract_errors
    errors = contract_errors({"manifest.yaml": b"...", "tools/hello.py": b"..."})
    [e["message"] for e in errors]

Notes:
    - Names are checked against the SDK installed here; a bundle built for a
      newer SDK is checked against that SDK by installing it.
    - Syntax errors are left to the platform's linter, which reports them.
"""

from __future__ import annotations

import ast
import difflib
import importlib
import importlib.util
from typing import Any, Dict, List, Optional, Tuple

from motet_sdk.bundle_types import manifest_problems
from motet_sdk.streams import activity_label_problem

# Keywords that say where a command runs; a bundle command takes none (it runs on its bundle seat).
ROUTING_KEYWORDS = ("required_capabilities", "capability_inference", "preferred_pool_type")
BUNDLE_ROUTING_RULE = (
    "a bundle's commands run on its own bundle seat, the bundle's own component; work another worker "
    "does goes through a core tool or command, e.g. motet.tools.execute(\"core.device_shell\", ...) runs on the "
    "person's device"
)
SDK_PACKAGE = "motet_sdk"
_MANIFEST_NAMES = ("manifest.yaml", "manifest.yml")
MCP_CONFIG_NAMES = ("config/mcp.yaml", "config/mcp.yml")
MCP_SERVICES_RULE = (
    "a bundle cannot declare MCP servers: their tools would be named mcp.<bundle>.<service>.<tool>, which a "
    "model's tool call cannot reach. An MCP server is a bundle of its own; remove config/mcp.yaml"
)


def _error(file: str, line: int, message: str) -> Dict[str, Any]:
    return {"file": file, "line": int(line or 0), "message": message, "severity": "error"}


def manifest_errors(files: Dict[str, bytes]) -> List[Dict[str, Any]]:
    """The manifest read with the SDK's schema, and its name as publish requires it."""
    import tempfile
    from pathlib import Path

    import yaml

    from motet_sdk.manifest import validate_manifest

    name = next((n for n in _MANIFEST_NAMES if n in files), "")
    if not name:
        return [_error("manifest.yaml", 0, "the bundle has no manifest.yaml; motet bundle init writes one")]
    try:
        raw = yaml.safe_load(files[name].decode("utf-8", errors="replace"))
    except yaml.YAMLError as exc:
        return [_error(name, 0, f"manifest.yaml is not YAML: {exc}")]
    if not isinstance(raw, dict):
        return [_error(name, 0, "manifest.yaml must be a mapping with format_version, type, namespace, name and version")]
    errors: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="motet-manifest-") as tmp:
        (Path(tmp) / "manifest.yaml").write_bytes(files[name])
        problem = validate_manifest(Path(tmp))
    if problem:
        errors.append(_error(name, 0, f"manifest.yaml does not match the SDK's manifest schema: {problem}. "
                                      "Required: format_version: \"1\", type: tools|skills|mcp|app, "
                                      "namespace: <slug>, name: <slug>, version: \"0.1.0\""))
    errors.extend(_error(name, 0, found) for found in manifest_problems(raw, files))
    return errors


def mcp_service_errors(files: Dict[str, bytes]) -> List[Dict[str, Any]]:
    """A ``config/mcp.yaml`` with a ``services:`` entry is refused (``MCP_SERVICES_RULE``)."""
    import yaml

    errors: List[Dict[str, Any]] = []
    for name in MCP_CONFIG_NAMES:
        if name not in files:
            continue
        try:
            raw = yaml.safe_load(files[name].decode("utf-8", errors="replace"))
        except yaml.YAMLError:
            continue  # the platform's linter reports YAML that does not parse
        services = raw.get("services") if isinstance(raw, dict) else None
        if services:
            errors.append(_error(name, 0, MCP_SERVICES_RULE))
    return errors


def _module_exists(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _exported(module: str, name: str) -> Optional[bool]:
    """Whether ``from module import name`` works with this SDK; None when the module cannot be read."""
    try:
        mod = importlib.import_module(module)
    except ImportError:
        return None
    return hasattr(mod, name) or _module_exists(f"{module}.{name}")


def _suggestions(module: str, name: str) -> str:
    try:
        mod = importlib.import_module(module)
    except ImportError:
        return ""
    public = [n for n in (getattr(mod, "__all__", None) or dir(mod)) if not n.startswith("_")]
    close = difflib.get_close_matches(name, public, n=3)
    return f" (did you mean {', '.join(close)}?)" if close else ""


_DECORATOR_HINT = ("the decorators live on motet: from motet_sdk import motet, then @motet.command(...), "
                   "@motet.tool(description=...) or @motet.on(...)")


def _import_errors(rel: str, tree: ast.AST) -> List[Dict[str, Any]]:
    from motet_sdk import _version

    sdk = f"motet-sdk {_version.get_version()}"
    errors: List[Dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and (
                node.module == SDK_PACKAGE or node.module.startswith(SDK_PACKAGE + ".")):
            if not _module_exists(node.module):
                errors.append(_error(rel, node.lineno, f"No module {node.module!r} in {sdk}"))
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                if _exported(node.module, alias.name) is False:
                    hint = f"; {_DECORATOR_HINT}" if alias.name in ("tool", "command", "on") else ""
                    errors.append(_error(rel, node.lineno, f"cannot import {alias.name!r} from {node.module!r}: "
                                                           f"{sdk} has no such name{_suggestions(node.module, alias.name)}{hint}"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.name == SDK_PACKAGE or alias.name.startswith(SDK_PACKAGE + ".")) and not _module_exists(alias.name):
                    errors.append(_error(rel, node.lineno, f"No module {alias.name!r} in {sdk}"))
    return errors


def _is_motet_attr(node: ast.AST, attr: str) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == attr and isinstance(node.value, ast.Name) \
        and node.value.id == "motet"


def motet_decorated(tree: ast.AST, attr: str) -> List[Tuple[Any, Any]]:
    """Each function in ``tree`` decorated ``@motet.<attr>`` or ``@motet.<attr>(...)``, with that decorator node."""
    found: List[Tuple[Any, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if _is_motet_attr(dec.func if isinstance(dec, ast.Call) else dec, attr):
                    found.append((node, dec))
                    break
    return found


def _tool_errors(rel: str, tree: ast.AST) -> List[Dict[str, Any]]:
    errors: List[Dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if _is_motet_attr(dec, "tool"):
                errors.append(_error(rel, dec.lineno, f"Tool function '{node.name}': @motet.tool must be called "
                                                      "with a description: @motet.tool(description=\"what it does "
                                                      "and when to use it\")"))
                continue
            if not (isinstance(dec, ast.Call) and _is_motet_attr(dec.func, "tool")):
                continue
            if any(kw.arg is None for kw in dec.keywords):
                continue  # **options: cannot tell statically
            described = dec.args[0] if dec.args else next(
                (kw.value for kw in dec.keywords if kw.arg == "description"), None)
            if described is None:
                errors.append(_error(rel, dec.lineno, f"Tool function '{node.name}': @motet.tool(...) has no "
                                                      "description; pass description=\"what it does and when to "
                                                      "use it\" (the model reads it to choose the tool)"))
            elif isinstance(described, ast.Constant) and not str(described.value or "").strip():
                errors.append(_error(rel, dec.lineno, f"Tool function '{node.name}': @motet.tool description "
                                                      "is empty"))
    return errors


def command_routing_errors(rel: str, tree: ast.AST) -> List[Dict[str, Any]]:
    """Each ``@motet.command(...)`` in ``tree`` that passes a routing keyword (``ROUTING_KEYWORDS``)."""
    errors: List[Dict[str, Any]] = []
    for node, dec in motet_decorated(tree, "command"):
        for kw in dec.keywords if isinstance(dec, ast.Call) else ():
            if kw.arg in ROUTING_KEYWORDS:
                errors.append(_error(rel, kw.value.lineno, f"Command function '{node.name}': "
                                                           f"@motet.command({kw.arg}=...) is not allowed: "
                                                           f"{BUNDLE_ROUTING_RULE}. Remove {kw.arg}."))
    return errors


def command_activity_errors(rel: str, tree: ast.AST) -> List[Dict[str, Any]]:
    """Each ``@motet.command(activity=...)`` in ``tree`` whose label is not a fine plain-text string literal."""
    errors: List[Dict[str, Any]] = []
    for node, dec in motet_decorated(tree, "command"):
        for kw in dec.keywords if isinstance(dec, ast.Call) else ():
            if kw.arg != "activity" or (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                continue
            if not (isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)):
                problem = "must be a string literal (the label is read when the bundle is published)"
            else:
                problem = activity_label_problem(kw.value.value)
            if problem:
                errors.append(_error(rel, kw.value.lineno, f"Command function '{node.name}': "
                                                           f"@motet.command(activity=...) label {problem}."))
    return errors


def tool_activity_errors(rel: str, tree: ast.AST) -> List[Dict[str, Any]]:
    """Each ``@motet.tool(presentation={"activity": ...})`` in ``tree`` whose label is not a fine plain-text literal."""
    errors: List[Dict[str, Any]] = []
    for node, dec in motet_decorated(tree, "tool"):
        for kw in dec.keywords if isinstance(dec, ast.Call) else ():
            if kw.arg != "presentation" or not isinstance(kw.value, ast.Dict):
                continue  # a presentation built elsewhere: the decorator checks it when the bundle loads
            for key, value in zip(kw.value.keys, kw.value.values):
                if not (isinstance(key, ast.Constant) and key.value == "activity"):
                    continue
                if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
                    problem = "must be a string literal (the label is read when the bundle is published)"
                else:
                    problem = activity_label_problem(value.value)
                if problem:
                    errors.append(_error(rel, value.lineno, f"Tool function '{node.name}': "
                                                            f"@motet.tool(presentation={{\"activity\": ...}}) "
                                                            f"label {problem}."))
    return errors


def python_errors(rel: str, content: bytes) -> List[Dict[str, Any]]:
    """Imports from motet_sdk, ``@motet.tool`` and ``@motet.command`` use in one module."""
    try:
        tree = ast.parse(content.decode("utf-8", errors="replace"), filename=rel)
    except SyntaxError:
        return []  # the platform's linter reports it
    return (_import_errors(rel, tree) + _tool_errors(rel, tree) + command_routing_errors(rel, tree)
            + command_activity_errors(rel, tree) + tool_activity_errors(rel, tree))


def contract_errors(files: Dict[str, bytes]) -> List[Dict[str, Any]]:
    """Every contract finding for a bundle's files (``{relative path: bytes}``)."""
    from motet_sdk.bundle_build.node_rules import runtime_errors

    errors = manifest_errors(files) + mcp_service_errors(files) + runtime_errors(files)
    for rel in sorted(files):
        if rel.endswith(".py"):
            errors.extend(python_errors(rel, files[rel]))
    return errors


__all__ = ["BUNDLE_ROUTING_RULE", "MCP_CONFIG_NAMES", "MCP_SERVICES_RULE", "ROUTING_KEYWORDS",
           "command_activity_errors", "command_routing_errors", "contract_errors", "manifest_errors",
           "mcp_service_errors", "motet_decorated", "python_errors"]
