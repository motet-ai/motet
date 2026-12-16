"""
Motet SDK - TypeScript types for the bundle-process interface

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Writes ``motet-sdk/typescript/src/interface.ts`` from
    ``motet_sdk/process/interface_v1.json``, the description both SDKs and
    the runtime are held to. The file carries:

    - ``INTERFACE``: the protocol name, the interface version and the
      description's sha256 (of its bytes, as ``motet_sdk.process.interface``
      computes it), which the host sends in ``ready``;
    - ``FRAME``: the frame limit, the ``$bytes`` marker and the stream window;
    - ``ERROR_CODES``: each named error's JSON-RPC code;
    - ``METHODS``: each method's direction, kind and whether it streams;
    - ``WIRE_NAMES`` and a ``<Method>Options`` type for each method the
      bundle sends for a call: the params but ``call``, by their own
      snake_case names, with the properties of ``kwargs`` flattened in, and
      each option's wire path (``kwargs.<name>`` for those); ``UpcallTypes``
      maps each such method to its options and result;
    - one interface per shared definition and a ``<Method>Params`` /
      ``<Method>Result`` type per method, and ``MethodTypes`` mapping each
      method name to them.

    The generator reads only the JSON Schema the description uses: ``type``
    (a name or a list), ``properties``, ``required``,
    ``additionalProperties``, ``items``, ``enum``, ``const``, ``anyOf`` and
    ``$ref`` into ``definitions``. A ``$bytes`` value is a ``Uint8Array`` on
    the TypeScript side, as the wire attaches it.

Dependencies:
    - Python standard library only, so the drift check runs without Node

Usage:
    python motet-sdk/typescript/scripts/generate_interface.py          # rewrite src/interface.ts
    python motet-sdk/typescript/scripts/generate_interface.py --check  # exit 1 when it is out of date

Notes:
    - ``tests/unit/sdk/test_typescript_sdk.py`` fails when the checked-in
      file is not what this script writes, so a change to the description
      reaches the TypeScript types in the same change.
    - Output is deterministic: methods and definitions sorted by name,
      properties in the description's order.
    - A definition whose type name is a method's params or result type
      (``memory_store_result`` and the ``memory.store`` result) takes a
      ``Data`` suffix (``MemoryStoreResultData``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

PACKAGE = Path(__file__).resolve().parents[1]
DESCRIPTION = PACKAGE.parent / "src" / "motet_sdk" / "process" / "interface_v1.json"
OUTPUT = PACKAGE / "src" / "interface.ts"
_IDENT = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_BYTES_REF = "#/definitions/bytes"
# Definition name -> its TypeScript type name; set by ``render`` for the description it reads.
_DEFINITION_TYPES: Dict[str, str] = {}


def type_name(name: str) -> str:
    """``tool_output.send`` -> ``ToolOutputSend``."""
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[._]", name) if part)


def bundle_sends(entry: Dict[str, Any]) -> bool:
    """Whether the bundle process sends this method on behalf of a call (it carries ``call``)."""
    return entry["direction"] in ("bundle>runtime", "both") and "call" in ((entry.get("params") or {}).get("properties") or {})


def option_fields(entry: Dict[str, Any]) -> List[Tuple[str, str, Dict[str, Any], bool]]:
    """``(name, wire path, schema, required)`` for each option a bundle passes: the params but ``call``,
    with the properties of ``kwargs`` flattened in (wire path ``kwargs.<name>``)."""
    params = entry.get("params") or {}
    properties = params.get("properties") or {}
    required = set(params.get("required") or [])
    out: List[Tuple[str, str, Dict[str, Any], bool]] = []
    for prop, sub in properties.items():
        if prop == "call":
            continue
        if prop == "kwargs" and (sub or {}).get("properties"):
            inner_required = set(sub.get("required") or [])
            for inner, inner_sub in sub["properties"].items():
                out.append((inner, f"kwargs.{inner}", inner_sub, inner in inner_required))
            continue
        out.append((prop, prop, sub, prop in required))
    names = [name for name, _, _, _ in out]
    if len(names) != len(set(names)):
        raise ValueError(f"an option of one method is named both in its params and in kwargs: {sorted(names)}")
    return out


def _doc(text: str, indent: str) -> List[str]:
    text = " ".join(str(text or "").split()).replace("*/", "*\\/")
    return [f"{indent}/** {text} */"] if text else []


def _key(name: str) -> str:
    return name if _IDENT.match(name) else json.dumps(name)


def ts_type(schema: Any, indent: str = "") -> str:
    """The TypeScript type of one JSON Schema."""
    if not isinstance(schema, dict) or not schema:
        return "unknown"
    if "$ref" in schema:
        ref = str(schema["$ref"])
        if ref == _BYTES_REF:
            return "Uint8Array"
        name = ref.rsplit("/", 1)[-1]
        return _DEFINITION_TYPES.get(name) or type_name(name)
    if "const" in schema:
        return json.dumps(schema["const"])
    if "anyOf" in schema:
        return " | ".join(ts_type(part, indent) for part in schema["anyOf"])
    if "enum" in schema:
        return " | ".join(json.dumps(v) for v in schema["enum"])
    raw = schema.get("type")
    names = raw if isinstance(raw, list) else [raw] if raw else []
    if not names:
        return "unknown"
    return " | ".join(_one_type(name, schema, indent) for name in names)


def _one_type(name: str, schema: Dict[str, Any], indent: str) -> str:
    if name in ("integer", "number"):
        return "number"
    if name in ("string", "boolean", "null"):
        return name
    if name == "array":
        items = schema.get("items")
        inner = ts_type(items, indent) if items else "unknown"
        return f"Array<{inner}>"
    if name == "object":
        return _object_type(schema, indent)
    raise ValueError(f"the description uses a type this generator does not read: {name!r}")


def _object_type(schema: Dict[str, Any], indent: str) -> str:
    properties = schema.get("properties") or {}
    extra = schema.get("additionalProperties", True)
    if not properties:
        return "Record<string, unknown>" if extra is not False else "Record<string, never>"
    required = set(schema.get("required") or [])
    inner = indent + "  "
    lines = ["{"]
    for prop, sub in properties.items():
        lines.extend(_doc((sub or {}).get("description", ""), inner))
        mark = "" if prop in required else "?"
        lines.append(f"{inner}{_key(prop)}{mark}: {ts_type(sub, inner)};")
    if extra is not False:
        lines.append(f"{inner}[key: string]: unknown;")
    lines.append(f"{indent}}}")
    return "\n".join(lines)


def render(description_bytes: bytes) -> str:
    """The text of ``src/interface.ts`` for these description bytes."""
    spec = json.loads(description_bytes)
    sha256 = hashlib.sha256(description_bytes).hexdigest()
    frame = spec["frame"]
    method_types = {type_name(m) + suffix for m in spec["methods"] for suffix in ("Params", "Result")}
    _DEFINITION_TYPES.clear()
    for name in spec["definitions"]:
        # A definition named like a method's params or result (memory_store_result) gets a Data suffix.
        _DEFINITION_TYPES[name] = type_name(name) + ("Data" if type_name(name) in method_types else "")
    out: List[str] = [
        "// Motet TypeScript SDK - the bundle-process interface, as types.",
        "//",
        "// Copyright (c) 2024-2026 Motet Contributors",
        "// Licensed under the Apache License, Version 2.0.",
        "//",
        "// Generated by scripts/generate_interface.py from",
        "// motet-sdk/src/motet_sdk/process/interface_v1.json. Do not edit by hand:",
        "// change the description and run the script.",
        "",
        "export const INTERFACE = {",
        f"  protocol: {json.dumps(spec['protocol'])},",
        f"  version: {int(spec['version'])},",
        f"  sha256: {json.dumps(sha256)},",
        "} as const;",
        "",
        "export const FRAME = {",
        f"  maxBytes: {int(frame['max_bytes'])},",
        f"  bytesMarker: {json.dumps(frame['bytes_marker'])},",
        f"  streamWindow: {int(frame['stream_window'])},",
        f"  ackEvery: {int(frame['ack_every'])},",
        "} as const;",
        "",
        "export const ERROR_CODES = {",
    ]
    for name in sorted(spec["errors"]):
        out.extend(_doc(spec["errors"][name].get("doc", ""), "  "))
        out.append(f"  {json.dumps(name)}: {int(spec['errors'][name]['code'])},")
    out += ["} as const;", "", "export type ErrorName = keyof typeof ERROR_CODES;", ""]

    for name in sorted(spec["definitions"]):
        if name == "bytes":
            continue
        out.append(f"export type {_DEFINITION_TYPES[name]} = {ts_type(spec['definitions'][name])};")
        out.append("")

    methods = spec["methods"]
    out.append("export const METHODS = {")
    for name in sorted(methods):
        entry = methods[name]
        out.append(f"  {json.dumps(name)}: {{ direction: {json.dumps(entry['direction'])}, "
                   f"kind: {json.dumps(entry['kind'])}, streamed: {'true' if entry.get('more') else 'false'} }},")
    out += ["} as const;", "", "export type MethodName = keyof typeof METHODS;", ""]

    for name in sorted(methods):
        entry = methods[name]
        base = type_name(name)
        out.extend(_doc(entry.get("doc", ""), ""))
        out.append(f"export type {base}Params = {ts_type(entry.get('params') or {'type': 'object'})};")
        result = entry.get("result")
        out.append(f"export type {base}Result = {ts_type(result) if result is not None else 'void'};")
        out.append("")

    out.append("/** Each method a bundle sends for a call: its options' names and their wire paths. */")
    out.append("export const WIRE_NAMES = {")
    for name in sorted(methods):
        if not bundle_sends(methods[name]):
            continue
        pairs = ", ".join(f"{_key(c)}: {json.dumps(w)}" for c, w, _, _ in option_fields(methods[name]))
        out.append(f"  {json.dumps(name)}: {{ {pairs} }},")
    out += ["} as const;", "", "export type UpcallName = keyof typeof WIRE_NAMES;", ""]

    for name in sorted(methods):
        if not bundle_sends(methods[name]):
            continue
        out.append(f"/** The options of {name}; the context sends those under kwargs inside kwargs. */")
        fields = option_fields(methods[name])
        if not fields:
            out.append(f"export type {type_name(name)}Options = Record<string, never>;")
            continue
        out.append(f"export type {type_name(name)}Options = {{")
        for option, _, sub, required in fields:
            out.extend(_doc((sub or {}).get("description", ""), "  "))
            out.append(f"  {_key(option)}{'' if required else '?'}: {ts_type(sub, '  ')};")
        out.append("};")
    out.append("")

    out.append("export interface UpcallTypes {")
    for name in sorted(methods):
        if bundle_sends(methods[name]):
            base = type_name(name)
            out.append(f"  {json.dumps(name)}: {{ options: {base}Options; result: {base}Result }};")
    out += ["}", ""]

    out.append("export interface MethodTypes {")
    for name in sorted(methods):
        base = type_name(name)
        out.append(f"  {json.dumps(name)}: {{ params: {base}Params; result: {base}Result }};")
    out += ["}", ""]
    return "\n".join(out)


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--check", action="store_true", help="exit 1 when src/interface.ts is out of date")
    args = parser.parse_args(argv)
    text = render(DESCRIPTION.read_bytes())
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != text:
            print(f"{OUTPUT} is out of date; run {Path(__file__).name}", file=sys.stderr)
            return 1
        return 0
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
