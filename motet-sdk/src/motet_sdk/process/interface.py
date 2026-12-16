"""
Motet SDK - The bundle process interface description.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    ``interface_v1.json`` lists every method of the session between a bundle
    seat's runtime and its bundle process: its direction (``runtime>bundle``,
    ``bundle>runtime`` or ``both``), whether it is a request or a notification,
    the JSON Schema of its params and result, whether its reply is streamed
    (``more``) and the named errors it may raise. Both ends validate what they
    send and receive against it, and a unit test holds the SDK's remote context
    and the runtime's servicer to it: a method in the description with no
    handler, or a handler for a method not in it, fails.

    The validator here covers the JSON Schema subset the description uses
    (``type`` with a list of types, ``properties``, ``required``,
    ``additionalProperties``, ``items``, ``enum``, ``const``, ``anyOf``,
    ``minLength``, ``minItems``, ``maxItems``, ``$ref`` into ``definitions``),
    so the SDK needs no JSON Schema library.

    Usage:
        from motet_sdk.process.interface import interface, validate_params

        spec = interface()                      # the parsed description (cached)
        spec.methods["state.get"]["params"]     # its params schema
        problems = validate_params("state.get", {"call": "c1", "key": "k"})   # [] when valid

        # Another description in the same format (the device link's):
        device = load_interface(path_to_device_v1_json)
        problems = validate_params("call", params, spec=device)
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

INTERFACE_FILE = "interface_v1.json"
DIRECTION_TO_BUNDLE = "runtime>bundle"
DIRECTION_TO_RUNTIME = "bundle>runtime"
DIRECTION_BOTH = "both"
KIND_REQUEST = "request"
KIND_NOTIFICATION = "notification"

_TYPE_NAMES = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list, tuple),
    "null": (type(None),),
}


@dataclass(frozen=True)
class Interface:
    """The parsed interface description."""

    protocol: str
    version: int
    sha256: str
    methods: Dict[str, Dict[str, Any]]
    errors: Dict[str, Dict[str, Any]]
    definitions: Dict[str, Any]
    frame: Dict[str, Any]

    def names(self, *, direction: Optional[str] = None, kind: Optional[str] = None) -> List[str]:
        """Method names, filtered by direction and kind."""
        out = []
        for name, entry in self.methods.items():
            if direction and entry["direction"] not in (direction, DIRECTION_BOTH):
                continue
            if kind and entry["kind"] != kind:
                continue
            out.append(name)
        return sorted(out)

    def upcalls(self) -> List[str]:
        """The bundle>runtime requests that carry a call id."""
        return [n for n in self.names(direction=DIRECTION_TO_RUNTIME, kind=KIND_REQUEST)
                if "call" in (self.methods[n]["params"].get("properties") or {})]

    def is_streamed(self, method: str) -> bool:
        return bool(self.methods.get(method, {}).get("more"))


def interface_path() -> Path:
    return Path(__file__).with_name(INTERFACE_FILE)


@lru_cache(maxsize=1)
def interface() -> Interface:
    """The bundle process description shipped with this SDK, parsed once."""
    return load_interface(interface_path())


def load_interface(path: Path) -> Interface:
    """A description in this format, parsed (the caller caches it)."""
    raw = Path(path).read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    return Interface(
        protocol=str(doc["protocol"]),
        version=int(doc["version"]),
        sha256=hashlib.sha256(raw).hexdigest(),
        methods=dict(doc["methods"]),
        errors=dict(doc.get("errors") or {}),
        definitions=dict(doc.get("definitions") or {}),
        frame=dict(doc.get("frame") or {}),
    )


# --- validation ---


def _type_ok(value: Any, type_name: str) -> bool:
    kinds = _TYPE_NAMES.get(type_name)
    if kinds is None:
        return True
    if type_name in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, kinds)


def _check(value: Any, schema: Dict[str, Any], path: str, definitions: Dict[str, Any], out: List[str]) -> None:
    if not schema:
        return
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/definitions/"):
        _check(value, definitions.get(ref[len("#/definitions/"):], {}), path, definitions, out)
        return
    if "const" in schema and value != schema["const"]:
        out.append(f"{path}: expected {schema['const']!r}")
        return
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path}: not one of {schema['enum']!r}")
        return
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            trial: List[str] = []
            _check(value, option, path, definitions, trial)
            if not trial:
                break
        else:
            out.append(f"{path}: matches none of the allowed shapes")
        return
    types = schema.get("type")
    if types is not None:
        names = types if isinstance(types, list) else [types]
        if isinstance(value, bytes):
            names = list(names) + ["bytes"]
        if not any(_type_ok(value, t) for t in names) and not isinstance(value, bytes):
            out.append(f"{path}: expected {' or '.join(names)}, got {type(value).__name__}")
            return
    if isinstance(value, str) and "minLength" in schema and len(value) < int(schema["minLength"]):
        out.append(f"{path}: shorter than {schema['minLength']}")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in schema.get("required") or []:
            if key not in value:
                out.append(f"{path}: missing {key!r}")
        for key, item in value.items():
            if key in props:
                _check(item, props[key], f"{path}.{key}", definitions, out)
            elif schema.get("additionalProperties") is False:
                out.append(f"{path}: unexpected member {key!r}")
    if isinstance(value, (list, tuple)):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            out.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            out.append(f"{path}: more than {schema['maxItems']} items")
        items = schema.get("items")
        if isinstance(items, dict) and items:
            for index, item in enumerate(value):
                _check(item, items, f"{path}[{index}]", definitions, out)


def validate(value: Any, schema: Dict[str, Any], *, path: str = "$", spec: Optional[Interface] = None) -> List[str]:
    """The problems of ``value`` against ``schema``; empty when it conforms (``spec``: the bundle process's by default)."""
    out: List[str] = []
    _check(value, schema, path, (spec or interface()).definitions, out)
    return out


def validate_params(method: str, params: Any, *, spec: Optional[Interface] = None) -> List[str]:
    """The problems of a method's params; ``["unknown method ..."]`` for a method not in the description."""
    spec = spec or interface()
    entry = spec.methods.get(method)
    if entry is None:
        return [f"unknown method {method!r}"]
    return validate(params, entry.get("params") or {}, path="params", spec=spec)


def validate_result(method: str, result: Any, *, spec: Optional[Interface] = None) -> List[str]:
    spec = spec or interface()
    entry = spec.methods.get(method)
    if entry is None:
        return [f"unknown method {method!r}"]
    if entry.get("kind") != KIND_REQUEST:
        return [f"{method} is a notification and has no result"]
    return validate(result, entry.get("result") or {}, path="result", spec=spec)


__all__ = [
    "DIRECTION_BOTH",
    "DIRECTION_TO_BUNDLE",
    "DIRECTION_TO_RUNTIME",
    "INTERFACE_FILE",
    "Interface",
    "KIND_NOTIFICATION",
    "KIND_REQUEST",
    "interface",
    "interface_path",
    "load_interface",
    "validate",
    "validate_params",
    "validate_result",
]
