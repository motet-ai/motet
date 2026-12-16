"""
Motet - MCP Registry server.json Import

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Reads an MCP Registry ``server.json`` (the ``2025-12-11`` schema: a
    server's ``name``, ``title``, ``description`` and ``version``, its
    ``remotes`` and its ``packages``) into the choices an organization's
    admin starts adding a server from, each the same fields the Add MCP
    server drawer and ``motet mcp server add`` fill in:

    - a ``streamable-http`` remote becomes a remote server (its URL; a
      secret header is its key, ``Authorization`` sent as ``Bearer``);
    - an ``oci`` package with the ``stdio`` transport becomes an image
      server: its image as named (a tag the API resolves to its digest),
      its package arguments as the program's arguments, its plain
      environment values, and the variable a secret goes in as the key's;
    - an ``npm`` or ``pypi`` package with the ``stdio`` transport becomes a
      server built from that package (``image.package``: its registry,
      name and version) with the same arguments and environment; anything
      else (an ``sse`` remote, a package run as an HTTP server, ``nuget``,
      ``mcpb``, ``cargo``) is listed with why it cannot be added.

    A value the file leaves to the person adding it (a required argument or
    variable with no default, a ``{placeholder}`` in a URL or value) is
    listed in the choice's ``needs``. Nothing in the file is trusted as an
    id: ``suggested_id`` is derived from its name and checked like any id.

Dependencies:
    - None beyond the standard library (the import route resolves image tags with ``mcp.image_registry``)

Usage:
    found = read_server_json(json.loads(text))
    found["choices"][0]   # {"kind": "image", "supported": True, "image": {...}, "needs": [...], ...}

Notes:
    - An OCI package's ``runtimeArguments`` are ``docker run``'s; a seat does
      not take them, and the choice says so.
    - Only one secret is supported, the server's own key; a second one is
      listed in ``needs``.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

PACKAGE_REGISTRIES = ("npm", "pypi")
_PLACEHOLDER = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")


class ServerJsonError(ValueError):
    """The file is not a server.json; the message says why."""


def suggest_id(name: str) -> str:
    """An id from a registry name (``io.github.acme/crm-server`` → ``crm_server``); checked like any id after."""
    last = str(name or "").rsplit("/", 1)[-1].lower()
    cleaned = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", last)).strip("_")
    if not cleaned:
        return ""
    return (cleaned if cleaned[0].isalpha() else f"mcp_{cleaned}")[:31].rstrip("_")


def _text(value: Any) -> str:
    return str(value) if value is not None else ""


def _arguments(items: Any, needs: List[str]) -> List[str]:
    """Package arguments as a command line: each value or default; a required one with neither is a need."""
    out: List[str] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        value = _text(item.get("value") if item.get("value") is not None else item.get("default"))
        label = _text(item.get("name") or item.get("valueHint") or "an argument")
        if value and _PLACEHOLDER.search(value):
            needs.append(f"fill in {', '.join(_PLACEHOLDER.findall(value))} in {label}")
        if item.get("type") == "named":
            if value:
                out.extend([_text(item.get("name")), value])
            elif item.get("isRequired"):
                needs.append(f"a value for {label}")
        elif value:
            out.append(value)
        elif item.get("isRequired"):
            needs.append(f"a value for {label}")
    return out


def _environment(items: Any, needs: List[str]) -> Tuple[Dict[str, str], str]:
    """Plain environment values, and the one variable a secret goes in (the server's key)."""
    env: Dict[str, str] = {}
    key_env = ""
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = _text(item["name"])
        if item.get("isSecret"):
            if key_env:
                needs.append(f"{name}: only one secret is supported, the server's key ({key_env})")
            else:
                key_env = name
            continue
        value = _text(item.get("value") if item.get("value") is not None else item.get("default"))
        if value:
            env[name] = value
        elif item.get("isRequired"):
            choices = item.get("choices")
            needs.append(f"a value for {name}" + (f" (one of {', '.join(map(str, choices))})"
                                                  if isinstance(choices, list) and choices else ""))
    return env, key_env


def _remote(remote: Dict[str, Any]) -> Dict[str, Any]:
    url = _text(remote.get("url"))
    choice: Dict[str, Any] = {"kind": "remote", "label": f"{remote.get('type')} at {url}", "url": url,
                              "auth": "none", "key_header": "", "needs": [], "supported": True, "why_not": ""}
    if remote.get("type") != "streamable-http":
        choice.update(supported=False, why_not=f"its transport is {remote.get('type')!r}; Motet speaks Streamable "
                                               "HTTP (streamable-http)")
    for name in _PLACEHOLDER.findall(url):
        choice["needs"].append(f"fill in {name} in the URL")
    for header in remote.get("headers") or []:
        if not isinstance(header, dict) or not header.get("name"):
            continue
        if header.get("isSecret"):
            if choice["auth"] == "key":
                choice["needs"].append(f"{header['name']}: only one secret header is supported, the key")
                continue
            choice["auth"] = "key"
            if str(header["name"]).lower() != "authorization":
                choice["key_header"] = _text(header["name"])
        elif header.get("isRequired") or header.get("value") or header.get("default"):
            choice.update(supported=False, why_not=f"it needs the header {header['name']}, and a remote server "
                                                   "sends only its key")
    return choice


def _package(package: Dict[str, Any]) -> Dict[str, Any]:
    kind = _text(package.get("registryType"))
    identifier = _text(package.get("identifier"))
    version = _text(package.get("version"))
    needs: List[str] = []
    args = _arguments(package.get("packageArguments"), needs)
    env, key_env = _environment(package.get("environmentVariables"), needs)
    transport = (package.get("transport") or {}).get("type") if isinstance(package.get("transport"), dict) else None
    label = f"{kind} {identifier}" + (f" {version}" if version and kind != "oci" else "")
    choice: Dict[str, Any] = {
        "kind": "image", "label": label, "url": "", "needs": needs, "supported": True, "why_not": "",
        "source": {"registry_type": kind, "identifier": identifier, "version": version},
        "image": {"ref": identifier, "command": "", "args": args, "env": env, "key_env": key_env,
                  "size_class": "small"},
    }
    if kind in PACKAGE_REGISTRIES:
        choice["image"].update(ref="", package={"registry": kind, "name": identifier, "version": version, "bin": ""})
        if not version:
            needs.append("the package's exact version")
    if transport != "stdio":
        choice.update(supported=False, why_not=f"it runs as an HTTP server ({transport}); a server in its own seat "
                                               "speaks stdio")
    elif kind not in ("oci", *PACKAGE_REGISTRIES):
        choice.update(supported=False, why_not=f"{kind or 'this'} packages are not supported")
    if kind == "oci" and package.get("runtimeArguments"):
        needs.append("its runtime arguments are docker run's; a seat does not take them")
    return choice


def read_server_json(doc: Any) -> Dict[str, Any]:
    """The server's name and text, and one choice per remote and package, in the file's order (remotes first)."""
    if not isinstance(doc, dict):
        raise ServerJsonError("A server.json is a JSON object")
    missing = [k for k in ("name", "description", "version") if not doc.get(k)]
    if missing:
        raise ServerJsonError(f"A server.json names its {', '.join(missing)}")
    remotes = [r for r in doc.get("remotes") or [] if isinstance(r, dict)]
    packages = [p for p in doc.get("packages") or [] if isinstance(p, dict)]
    if not remotes and not packages:
        raise ServerJsonError("The server.json names no remote and no package")
    schema: Optional[str] = doc.get("$schema")
    return {
        "name": _text(doc["name"]), "title": _text(doc.get("title")), "description": _text(doc["description"]),
        "version": _text(doc["version"]), "suggested_id": suggest_id(_text(doc["name"])),
        "schema": _text(schema),
        "choices": [_remote(r) for r in remotes] + [_package(p) for p in packages],
    }


__all__ = ["ServerJsonError", "read_server_json", "suggest_id"]
