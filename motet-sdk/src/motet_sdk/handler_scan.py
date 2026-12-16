"""
Motet SDK - Reading a bundle's event handlers without running it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Finds every ``@motet.on(...)`` in a bundle's ``commands/*.py`` and
    ``tools/*.py`` by parsing the files (``ast``), never importing them,
    and turns each into the descriptor a package catalog carries:
    ``name`` (``<bundle>.<function>``), ``kinds``, ``where``, ``batch``,
    ``window_seconds``, ``run_as``, ``concurrency`` and ``event_model``
    (the ``T`` of the first parameter's ``EventBatch[T]`` annotation, by
    name). The platform subscribes a tenant from these, so a handler's
    arguments must be literals; one that is not is reported and left out.
    The deployer's catalog, the lint and ``motet bundle check`` use it;
    a hosted bundle's ``describe`` reports the same descriptors from the
    imported code.

Dependencies:
    - ast: parsing without importing

Usage:
    from motet_sdk.handler_scan import scan_handlers
    handlers, problems = scan_handlers("shop", {"commands/orders.py": source_bytes})

Notes:
    - Pure: no I/O beyond the bytes it is given.
"""

from __future__ import annotations

import ast
from typing import Any, Dict, List, Tuple

HANDLER_KEYWORDS = ("where", "batch", "window_seconds", "run_as", "concurrency")


def _is_motet_on(dec: Any) -> bool:
    func = dec.func if isinstance(dec, ast.Call) else dec
    return isinstance(func, ast.Attribute) and func.attr == "on" and getattr(func.value, "id", None) == "motet"


def _event_model_name(node: Any) -> str:
    """``T`` of the first parameter's ``EventBatch[T]`` annotation, by name; ``MotetEvent`` without one."""
    args = list(node.args.posonlyargs) + list(node.args.args)
    annotation = args[0].annotation if args else None
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            annotation = ast.parse(annotation.value, mode="eval").body
        except SyntaxError:
            return "MotetEvent"
    if isinstance(annotation, ast.Subscript):
        inner = annotation.slice
        if isinstance(inner, ast.Name):
            return inner.id
        if isinstance(inner, ast.Attribute):
            return inner.attr
    return "MotetEvent"


def scan_handlers(namespace: str, bundle_files: Dict[str, bytes]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The ``@motet.on`` handlers in ``commands/`` and ``tools/`` (named under ``namespace``), and what is wrong
    with their declarations."""
    handlers: List[Dict[str, Any]] = []
    problems: List[str] = []
    for file_path, content_bytes in sorted(bundle_files.items()):
        if not (file_path.startswith(("commands/", "tools/")) and file_path.endswith(".py")):
            continue
        try:
            tree = ast.parse(content_bytes.decode("utf-8", errors="replace"), filename=file_path)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not _is_motet_on(dec):
                    continue
                where = f"{file_path}: @motet.on on {node.name}"
                if not isinstance(dec, ast.Call):
                    problems.append(f'{where}: @motet.on takes the event kinds, e.g. @motet.on("core.tool_execution_completed")')
                    break
                try:
                    kinds = [ast.literal_eval(arg) for arg in dec.args]
                    options = {kw.arg: ast.literal_eval(kw.value) for kw in dec.keywords if kw.arg}
                except (ValueError, SyntaxError):
                    problems.append(f"{where}: its arguments must be literals (the platform reads them without "
                                    f"running the bundle)")
                    break
                unknown = [k for k in options if k not in HANDLER_KEYWORDS]
                if unknown or not kinds or not all(isinstance(k, str) and k.strip() for k in kinds):
                    problems.append(f"{where}: takes one or more kind strings and only "
                                    f"{', '.join(HANDLER_KEYWORDS)}" + (f" (got {', '.join(unknown)})" if unknown else ""))
                    break
                handlers.append({
                    "kind": "handler", "name": f"{namespace}.{node.name}", "kinds": [k.strip() for k in kinds],
                    "where": dict(options.get("where") or {}), "batch": int(options.get("batch") or 10),
                    "window_seconds": float(options.get("window_seconds") or 0.0),
                    "run_as": str(options.get("run_as") or ""), "concurrency": int(options.get("concurrency") or 1),
                    "event_model": _event_model_name(node), "file": file_path,
                })
                break
    return handlers, problems


__all__ = ["HANDLER_KEYWORDS", "scan_handlers"]
