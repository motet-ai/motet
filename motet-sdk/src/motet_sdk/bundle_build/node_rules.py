"""
Motet SDK - What a Node runtime's bundle must ship

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    The rules a ``runtime: node26`` bundle is held to before its image is
    built, as findings with the platform linter's shape (``file``,
    ``line``, ``message``, ``severity``). The platform's lint and
    ``motet bundle check`` run the same rules:

    - ``config/exec.yaml`` names ``worker_lockfile_path`` (an npm lockfile,
      ``lockfileVersion`` 3), and not ``worker_requirements_path``;
    - ``package.json`` beside the lockfile has ``"type": "module"`` and
      depends on ``@motet/sdk`` and its peer ``zod``;
    - no installed (non-dev) package needs an install script: the image
      build never runs one, so such a package would not work;
    - its command and tool modules are TypeScript or JavaScript, not Python;
    - it ships no ``node_modules/``: its packages are its image's, where its
      imports resolve to the SDK frozen into it.

    A Python runtime's bundle may not name ``worker_lockfile_path`` or ship
    TypeScript or JavaScript command and tool modules (the message says to
    set ``runtime: node26``).

    A warning, not an error: in a module that declares ``resumable: true``,
    a ``catch`` block that neither calls ``isControlError`` nor throws. A
    suspended wait throws ``CallSuspended`` into the body; a catch that
    swallows it lets the body run on after its slice ended.

    Also a warning: a camelCase field name in a described command's or
    tool's input schema (``schema_name_warnings``, read from the describe
    step). Keys are snake_case in both SDKs, and a workflow step's
    ``command_data``, its ``{{step.field}}`` references and the model's tool
    schema use a field name as written.

Dependencies:
    - json: package.json and the lockfile
    - motet_sdk.bundle_build: the exec config, runtime and code file readers

Usage:
    from motet_sdk.bundle_build.node_rules import runtime_errors
    for finding in runtime_errors(files):
        print(finding["file"], finding["message"])
"""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Any, Dict, List

from motet_sdk.bundle_build import (
    EXEC_FILES,
    WORKER_REQUIREMENTS_KEY,
    code_files,
    exec_config,
    runtime_of,
)
from motet_sdk.bundle_runtimes import LANGUAGE_NODE, LOCKFILE_KEY, PACKAGE_JSON, runtime_language

SDK_PACKAGE = "@motet/sdk"
SDK_PEER = "zod"
LOCKFILE_VERSION = 3


def _error(file: str, message: str) -> Dict[str, Any]:
    return {"file": file, "line": 0, "message": message, "severity": "error"}


def _safe_relative(path: str) -> str:
    p = str(path or "").strip().replace("\\", "/")
    if not p or p.startswith("/") or ".." in p.split("/"):
        return ""
    return p


def _json(files: Dict[str, Any], path: str) -> Any:
    raw = files[path]
    try:
        return json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path} is not JSON: {exc}") from exc


def _package_name(lock_path: str) -> str:
    return lock_path[lock_path.rfind("node_modules/") + len("node_modules/"):]


def _node_errors(files: Dict[str, Any], exec_name: str) -> List[Dict[str, Any]]:
    errors: List[Dict[str, Any]] = []
    config = exec_config(files)
    if config.get(WORKER_REQUIREMENTS_KEY):
        errors.append(_error(exec_name, f"config/exec {WORKER_REQUIREMENTS_KEY} is a Python runtime's; a "
                                        f"{runtime_of(files)} bundle names its npm lockfile as {LOCKFILE_KEY}"))
    shipped = sorted(rel for rel in files if "node_modules" in rel.split("/")[:-1])
    if shipped:
        errors.append(_error(shipped[0], f"the bundle ships node_modules/ ({len(shipped)} files); its packages come "
                                         "from its lockfile, installed in its image. Leave node_modules out"))
    python_modules = [rel for rel in code_files(files) if rel.endswith(".py")]
    if python_modules:
        errors.append(_error(python_modules[0], f"a {runtime_of(files)} bundle's commands and tools are TypeScript "
                                                f"or JavaScript; {len(python_modules)} Python module(s) would never load"))
    lockfile = _safe_relative(str(config.get(LOCKFILE_KEY) or ""))
    if not config.get(LOCKFILE_KEY):
        return errors + [_error(exec_name, f"config/exec needs {LOCKFILE_KEY}: package-lock.json (npm install writes "
                                           "it), so the image installs exactly the packages the bundle was tested with")]
    if not lockfile:
        return errors + [_error(exec_name, f"{LOCKFILE_KEY} must be a relative bundle path without '..'")]
    if lockfile not in files:
        return errors + [_error(exec_name, f"{LOCKFILE_KEY} {lockfile!r} does not exist in the bundle")]
    package_json = str(PurePosixPath(lockfile).parent / PACKAGE_JSON) if "/" in lockfile else PACKAGE_JSON
    if package_json not in files:
        return errors + [_error(exec_name, f"{lockfile} has no {package_json} beside it")]
    try:
        lock, manifest = _json(files, lockfile), _json(files, package_json)
    except ValueError as exc:
        return errors + [_error(lockfile, str(exc))]
    if not isinstance(lock, dict) or lock.get("lockfileVersion") != LOCKFILE_VERSION:
        version = lock.get("lockfileVersion") if isinstance(lock, dict) else None
        errors.append(_error(lockfile, f"{lockfile} is lockfileVersion {version}; the image installs lockfileVersion "
                                       f"{LOCKFILE_VERSION} (npm 9 or newer writes it)"))
        return errors
    if not isinstance(manifest, dict):
        return errors + [_error(package_json, f"{package_json} must be a JSON object")]
    if manifest.get("type") != "module":
        errors.append(_error(package_json, f'{package_json} needs "type": "module": a bundle\'s modules are ES '
                                           "modules, and publish strips .ts to .js"))
    dependencies = manifest.get("dependencies") if isinstance(manifest.get("dependencies"), dict) else {}
    for needed in (SDK_PACKAGE, SDK_PEER):
        if needed not in dependencies:
            errors.append(_error(package_json, f"{package_json} dependencies need {needed!r}"
                                               + (" (the SDK's peer)" if needed == SDK_PEER else "")))
    packages = lock.get("packages") if isinstance(lock.get("packages"), dict) else {}
    scripted = sorted({_package_name(path) for path, entry in packages.items()
                       if path and isinstance(entry, dict) and entry.get("hasInstallScript") and not entry.get("dev")
                       and path != f"node_modules/{SDK_PACKAGE}"})
    if scripted:
        errors.append(_error(lockfile, "these packages need an install script, which a bundle image never runs: "
                                       + ", ".join(scripted)))
    return errors


_CATCH = re.compile(r"\bcatch\s*(\([^)]*\))?\s*\{")
_RESUMABLE = re.compile(r"\bresumable\s*:\s*true\b")


def _block(text: str, open_brace: int) -> str:
    """The text between the brace at ``open_brace`` and its match (braces counted, strings not parsed)."""
    depth = 0
    for i in range(open_brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace + 1:i]
    return text[open_brace + 1:]


def control_error_warnings(files: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A ``catch`` in a resumable command's module that neither calls ``isControlError`` nor throws."""
    found: List[Dict[str, Any]] = []
    for rel in code_files(files):
        if rel.endswith(".py"):
            continue
        raw = files[rel]
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        if not _RESUMABLE.search(text):
            continue
        for match in _CATCH.finditer(text):
            body = _block(text, match.end() - 1)
            if "isControlError" in body or re.search(r"\bthrow\b", body):
                continue
            found.append({"file": rel, "line": text.count("\n", 0, match.start()) + 1, "severity": "warning",
                          "message": "this catch in a resumable command's module neither rethrows nor checks "
                                     "isControlError(e): a suspended wait throws CallSuspended, and a catch that "
                                     "swallows it runs the body on after its slice ended. Start the catch with "
                                     "if (isControlError(e)) throw e;"})
    return found


_CAMEL = re.compile(r"[a-z0-9][A-Z]")


def _camel_fields(schema: Any, path: str = "") -> List[str]:
    """The dotted paths of camelCase property names anywhere in a JSON Schema (nested objects, items, $defs)."""
    found: List[str] = []
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "properties" and isinstance(value, dict):
                for prop, sub in value.items():
                    where = f"{path}.{prop}" if path else str(prop)
                    if _CAMEL.search(str(prop)):
                        found.append(where)
                    found.extend(_camel_fields(sub, where))
            elif isinstance(value, (dict, list)):
                found.extend(_camel_fields(value, path))
    elif isinstance(schema, list):
        for item in schema:
            found.extend(_camel_fields(item, path))
    return found


def schema_name_warnings(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A warning per camelCase field in a described command's or tool's input schema."""
    warnings: List[Dict[str, Any]] = []
    for row in rows:
        for field in dict.fromkeys(_camel_fields(row.get("schema") or {})):
            warnings.append({"name": str(row.get("name") or ""), "field": field, "severity": "warning",
                             "message": f"{row.get('kind') or 'command'} {row.get('name')}: input field {field!r} is "
                                        "camelCase; name it in snake_case, as workflows, other commands and the "
                                        "model use it as written"})
    return warnings


def runtime_errors(files: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every finding about what the bundle's runtime needs it to ship (none for a bundle with no exec config), and
    for a Node runtime the catch warnings (``control_error_warnings``)."""
    exec_name = next((name for name in EXEC_FILES if name in files), "")
    if runtime_language(runtime_of(files)) == LANGUAGE_NODE:
        return _node_errors(files, exec_name or EXEC_FILES[0]) + control_error_warnings(files)
    errors: List[Dict[str, Any]] = []
    if exec_config(files).get(LOCKFILE_KEY):
        errors.append(_error(exec_name, f"config/exec {LOCKFILE_KEY} is a Node runtime's; set runtime: node26 "
                                        "for a TypeScript bundle"))
    scripts = [rel for rel in code_files(files) if not rel.endswith(".py")]
    if scripts:
        errors.append(_error(scripts[0], "TypeScript and JavaScript commands and tools run on a Node runtime: set "
                                         "runtime: node26 and worker_lockfile_path: package-lock.json in "
                                         "config/exec.yaml"))
    return errors


__all__ = ["LOCKFILE_VERSION", "SDK_PACKAGE", "SDK_PEER", "control_error_warnings", "runtime_errors",
           "schema_name_warnings"]
