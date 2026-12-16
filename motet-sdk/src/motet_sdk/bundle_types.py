"""
Motet SDK - Bundle types and namespaces

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    A bundle has one type, one runtime role and at most one image. Its
    manifest names the type and the namespace its names live under:

    - ``tools``: commands, tools and event handlers (``commands/``,
      ``tools/``), run on the bundle's own seat from its worker image;
    - ``skills``: a set of skills (``skills/<name>/SKILL.md``), run in
      workspaces from its exec image;
    - ``mcp``: exactly one MCP server (``server.yaml``), run in an MCP
      server seat from the image it names;
    - ``app``: agents, workflows, surfaces, model profiles and declared
      schedules (``schedules/<name>.yaml``, ``schedule_files``), with no
      runtime of their own.

    ``bundle_parts`` reads which of those parts a bundle's files hold,
    without importing anything, and ``type_problems`` says what is wrong
    with the declared type: none, an unknown one, parts of more than one
    type (a bundle that mixes types is split), or parts that do not match
    the declared type. ``namespace_problem`` and ``mcp_server_id_problem``
    hold the namespace and an ``mcp`` bundle's server id to their rules, and
    ``mcp_server_problems`` holds its ``server.yaml`` to the bundle's shape.
    ``motet bundle lint`` and ``check`` and the platform's lint run
    the same checks.

    A namespace is owned by one publisher and shared by its bundles:
    ``sales.lookup`` (a tool of the ``sales-tools`` bundle) and
    ``sales.assistant`` (an agent of the ``sales`` bundle, of type ``app``) are both
    in ``sales``. ``namespace_of`` reads the namespace from a qualified
    name; which bundle serves a name is a lookup in the installed
    catalog, never read from the string.

Dependencies:
    - re: the namespace and server id rules
    - yaml: ``config/exec.yaml``, imported where it is read

Usage:
    from motet_sdk.bundle_types import namespace_of, bundle_parts, type_problems

    namespace_of("sales.lookup")   # "sales"; "" for core.*, mcp.*, and bare names
    bundle_parts(files)            # {"tools"} for a bundle with commands/ or tools/ modules, {"mcp"} for server.yaml
    type_problems(manifest, files) # [] when the type matches what the bundle holds

Notes:
    - ``EXEC_FILES`` and ``SERVER_FILES`` are the one list of where a
      bundle's exec config and an ``mcp`` bundle's server file live;
      ``parse_yaml`` reads either leniently (None when it does not read).
    - ``RESERVED_NAMESPACES`` is the one list of first segments no bundle
      may claim as its namespace or name (``core``, ``mcp``, ``workflow``,
      ``webhook``, ``user``, ...); ``motet_sdk.events`` uses it too.
    - An ``mcp`` bundle's server id is its ``name``: the namespace itself or
      the namespace and ``_`` and more (``sales``, ``sales_crm``), so its
      tools are ``mcp.<server>.<tool>`` in three parts.
    - ``server.yaml`` holds one MCP server's settings as the runtime
      reads them, without ``service_id`` (the bundle's name is the id). It
      names the server's image (``exec_image``); the bundle does not build
      one. The platform's lint also validates it with the runtime's own
      model.
    - An HTTP server (``transport: http`` or ``streamable-http``) runs in
      its own seat: ``start_server: true`` and a ``base_url`` on the seat's
      loopback with a port (``http_server_problems``). A server that runs
      somewhere else is a remote server.
    - A remote server's ``server.yaml`` (``transport: remote``) names no
      image or command: a ``remote`` block (``url``, ``auth`` of ``oauth``,
      ``key`` or ``none``, an optional ``key_header``) and the reviewed
      ``tools`` (``name``, the text the model reads, ``state`` of
      ``offered``, ``off`` or ``unfit``). No ``tools`` is a draft, listed for
      review only. ``remote_server_problems`` holds it to that shape;
      ``oauth`` runs per user (each person's own token), and its instances
      are released when idle or one per conversation
      (``lifecycle_duration``: ``idle_timeout`` or ``conversation``).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit
from typing import Any, Dict, FrozenSet, List, Set, Tuple

TYPE_TOOLS = "tools"
TYPE_SKILLS = "skills"
TYPE_MCP = "mcp"
TYPE_APP = "app"
BUNDLE_TYPES: Tuple[str, ...] = (TYPE_TOOLS, TYPE_SKILLS, TYPE_MCP, TYPE_APP)

# First segments no bundle may claim as its namespace.
RESERVED_NAMESPACES: FrozenSet[str] = frozenset({
    "core", "mcp", "workflow", "webhook", "user",
    "motet_admin", "motet-admin", "admin", "internal", "reserved", "system",
})

# A bundle's name (an mcp bundle's follows MCP_SERVER_ID_RE): lowercase letters, digits and '-'.
BUNDLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# A namespace: lowercase letters, digits, '-' and '_'; no dots (dots separate it from its names).
NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
NAMESPACE_MAX = 40
# An MCP server id: provider-safe in the wire name, no hyphen and no double underscore.
MCP_SERVER_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")

# The manifest files a bundle may ship, in the order they are looked for.
MANIFEST_NAMES: Tuple[str, ...] = ("manifest.yaml", "manifest.yml", "bundle.json")
_AGENT_FILES = ("config/agents.yaml", "config/agents.yml", "agents/agents.yaml", "agents/agents.yml")
_SURFACE_FILES = ("config/surfaces.yaml", "config/surfaces.yml", "surfaces/surfaces.yaml", "surfaces/surfaces.yml")
_MODEL_FILES = ("config/models.yaml", "config/models.yml", "models/models.yaml")
# A tools or skills bundle's exec config, in the order a reader looks for it.
EXEC_FILES: Tuple[str, ...] = ("config/exec.yaml", "config/exec.yml")
# An mcp bundle's one server.
SERVER_FILES: Tuple[str, ...] = ("server.yaml", "server.yml")

# A remote MCP server (an https URL the platform's bridge connects to) in an mcp bundle's server.yaml.
REMOTE_TRANSPORT = "remote"
# A source the platform builds the server from: publish sets its command (the package's executable).
PACKAGE_SOURCE_KINDS: Tuple[str, ...] = ("pypi", "npm")
REMOTE_AUTH_KINDS: Tuple[str, ...] = ("oauth", "key", "none")
REMOTE_TOOL_STATES: Tuple[str, ...] = ("offered", "off", "unfit")
REMOTE_LIFETIMES: Tuple[str, ...] = ("idle_timeout", "conversation")
_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")
# The exec keys only one type has. ``network`` is not here: a skills bundle declares it for its scripts and a
# tools bundle for its code, so it says nothing of the type.
_EXEC_KEYS_BY_TYPE: Dict[str, FrozenSet[str]] = {
    TYPE_TOOLS: frozenset({"worker_requirements_path", "worker_lockfile_path", "runtime"}),
    TYPE_SKILLS: frozenset({"oci_image_ref", "exec_artifact_digest", "base_image_stack", "requirements_path",
                            "runtime_capabilities", "x-seat"}),
}

SPLIT_HINT = ("a bundle has one type: commands and tools are type tools, skills type skills, and agents, "
              "workflows, surfaces and model profiles type app; split it into one bundle per type "
              "under the same namespace, joined by depends_on")


def namespace_of(name: str) -> str:
    """The namespace a qualified name is under: its first segment, or '' for none.

    ``sales.lookup`` and ``sales.reports.weekly`` are in ``sales``. A bare
    name and a name whose first segment is in ``RESERVED_NAMESPACES``
    (``core.*``, ``mcp.*``, ``workflow.*``, ``user.*``, ...) are in none.
    Which bundle serves the name is the installed catalog's answer.
    """
    head, sep, rest = str(name or "").partition(".")
    if not sep or not head or not rest or head in RESERVED_NAMESPACES:
        return ""
    return head


def name_problem(manifest: Any) -> str:
    """What is wrong with a manifest's ``name``, or "": not reserved, and a slug (an mcp bundle's is held by its own rule)."""
    name = manifest.get("name") if isinstance(manifest, dict) else None
    if not isinstance(name, str) or not name:
        return "the manifest names no bundle: add name: <slug>"
    if name in RESERVED_NAMESPACES:
        return f"bundle name {name!r} is reserved; choose another"
    if declared_type(manifest) == TYPE_MCP:
        return ""
    if not BUNDLE_NAME_RE.match(name):
        return (f"bundle name {name!r} must be lowercase letters, digits and hyphens "
                "(no dots: dots separate a namespace from its names)")
    return ""


def namespace_problem(namespace: Any) -> str:
    """What is wrong with a manifest's ``namespace``, or "" when it is valid."""
    value = namespace if isinstance(namespace, str) else ""
    if not value:
        return "the manifest names no namespace: add namespace: <slug>, the prefix every name in the bundle has"
    if not NAMESPACE_RE.match(value) or len(value) > NAMESPACE_MAX:
        return (f"namespace {value!r} must be lowercase letters, digits, '-' and '_', at most {NAMESPACE_MAX} "
                "characters (no dots: dots separate the namespace from its names)")
    if value in RESERVED_NAMESPACES:
        return f"namespace {value!r} is reserved; choose another"
    return ""


def mcp_server_id_problem(namespace: str, name: str) -> str:
    """What is wrong with an ``mcp`` bundle's name as its server id, or "" when it is valid."""
    if not MCP_SERVER_ID_RE.match(name or ""):
        return (f"an mcp bundle's name is its server id: {name!r} must be a lowercase letter, then letters, "
                "digits and '_', 2 to 31 characters (no '-', no '.')")
    if "__" in name:
        return f"an mcp bundle's name {name!r} may not contain '__'"
    if name != namespace and not name.startswith(f"{namespace}_"):
        return (f"an mcp bundle's name is its server id and belongs to its namespace: name it {namespace!r} or "
                f"'{namespace}_<something>' (it is {name!r})")
    return ""


def parse_yaml(raw: Any) -> Any:
    """A bundle file's YAML (bytes or text) as data; None when it does not read."""
    import yaml

    try:
        return yaml.safe_load(raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw)
    except (ValueError, yaml.YAMLError):
        return None


# A command or tool module: Python, or TypeScript / JavaScript for a Node runtime's bundle.
MODULE_SUFFIXES: Tuple[str, ...] = (".py", ".ts", ".mts", ".js", ".mjs")


def _is_module(path: str, directory: str) -> bool:
    if not (path.startswith(f"{directory}/") and path.endswith(MODULE_SUFFIXES)) or path.endswith(".d.ts"):
        return False
    name = path.rsplit("/", 1)[-1]
    return not name.startswith("_") and ".test." not in name and "/node_modules/" not in path


def bundle_parts(files: Dict[str, Any]) -> Dict[str, List[str]]:
    """The parts a bundle's files hold, by the type each belongs to: ``{type: [the files that make it so]}``."""
    parts: Dict[str, List[str]] = {}

    def add(kind: str, path: str) -> None:
        parts.setdefault(kind, []).append(path)

    for path in sorted(files):
        if _is_module(path, "commands") or _is_module(path, "tools"):
            add(TYPE_TOOLS, path)
        elif path.startswith("skills/") and path.endswith("/SKILL.md"):
            add(TYPE_SKILLS, path)
        elif path in _AGENT_FILES or path in _SURFACE_FILES or path in _MODEL_FILES:
            add(TYPE_APP, path)
        elif path.startswith(("workflows/", "workflow/")) and path.endswith((".yaml", ".yml")):
            add(TYPE_APP, path)
        elif path.startswith("schedules/") and path.endswith((".yaml", ".yml")):
            add(TYPE_APP, path)
        elif path in SERVER_FILES:
            add(TYPE_MCP, path)
    for path in EXEC_FILES:
        if path not in files:
            continue
        loaded = parse_yaml(files[path])
        keys = set(loaded) if isinstance(loaded, dict) else set()
        for kind, owned in _EXEC_KEYS_BY_TYPE.items():
            if keys & owned:
                add(kind, f"{path} ({', '.join(sorted(keys & owned))})")
    return parts


def declared_type(manifest: Any) -> str:
    """The manifest's ``type``, lower case, or ""."""
    raw = manifest.get("type") if isinstance(manifest, dict) else None
    return str(raw).strip().lower() if isinstance(raw, str) else ""


def declared_namespace(manifest: Any) -> str:
    """The ``namespace`` a manifest, a published catalog or a describe answer names, lower case, or ""."""
    raw = manifest.get("namespace") if isinstance(manifest, dict) else None
    return str(raw).strip().lower() if isinstance(raw, str) else ""


def _describe(parts: Dict[str, List[str]], kind: str) -> str:
    found = parts.get(kind) or []
    more = f" and {len(found) - 2} more" if len(found) > 2 else ""
    return f"{kind} ({', '.join(found[:2])}{more})"


def type_problems(manifest: Any, files: Dict[str, Any]) -> List[str]:
    """What is wrong with a bundle's declared type given the files it holds; [] when nothing is."""
    kind = declared_type(manifest)
    parts = bundle_parts(files)
    kinds: Set[str] = set(parts)
    problems: List[str] = []
    if not kind:
        problems.append(f"the manifest names no type: add type: one of {', '.join(BUNDLE_TYPES)}")
    elif kind not in BUNDLE_TYPES:
        problems.append(f"type {kind!r} is not a bundle type; use one of {', '.join(BUNDLE_TYPES)}")
    if len(kinds) > 1:
        problems.append(f"the bundle holds parts of {len(kinds)} types, "
                        f"{'; '.join(_describe(parts, k) for k in sorted(kinds))}: {SPLIT_HINT}")
    elif kind in BUNDLE_TYPES and kinds and kinds != {kind}:
        other = next(iter(kinds))
        problems.append(f"a bundle of type {kind} holds {_describe(parts, other)}, which belong in a bundle of type {other}")
    if kind in (TYPE_TOOLS, TYPE_SKILLS, TYPE_MCP) and not kinds:
        wanted = {TYPE_TOOLS: "commands/ or tools/ modules", TYPE_SKILLS: "skills/<name>/SKILL.md",
                  TYPE_MCP: "server.yaml (its one MCP server)"}[kind]
        problems.append(f"a bundle of type {kind} holds {wanted}; this one holds none")
    if kind == TYPE_MCP:
        name = str((manifest or {}).get("name") or "").strip().lower() if isinstance(manifest, dict) else ""
        problem = mcp_server_id_problem(declared_namespace(manifest), name)
        if problem:
            problems.append(problem)
    return problems


def server_definition(files: Dict[str, Any]) -> Any:
    """An mcp bundle's ``server.yaml`` as loaded (a mapping when well formed), or None when it has none."""
    path = next((p for p in SERVER_FILES if p in files), "")
    return parse_yaml(files[path]) if path else None


def mcp_server_problems(manifest: Any, files: Dict[str, Any]) -> List[str]:
    """What is wrong with an ``mcp`` bundle's ``server.yaml``; [] for any other type.

    The shape only: one file, a mapping, no ``service_id`` (the bundle's
    name is the server id), an image (``exec_image``, or the ``source``
    publish takes it from) and a ``command`` (publish sets a PyPI or npm
    package source's), and no ``x-build`` (the
    bundle names an image; it does not build one).
    The platform's lint validates every setting with the runtime's model.
    """
    if declared_type(manifest) != TYPE_MCP:
        return []
    present = [p for p in SERVER_FILES if p in files]
    if len(present) > 1:
        return [f"an mcp bundle holds one server file; this one holds {' and '.join(present)}"]
    if not present:
        return []  # type_problems names the missing part
    server = server_definition(files)
    if not isinstance(server, dict):
        return [f"{present[0]} must be a mapping of the server's settings (transport, exec_image, command, ...)"]
    problems: List[str] = []
    if "service_id" in server:
        problems.append(f"{present[0]} names a service_id; the bundle's name is the server id, so remove it")
    set_by_platform = sorted(k for k in ("bundle_publisher", "bundle_version") if k in server)
    if set_by_platform:
        problems.append(f"{present[0]} sets {', '.join(set_by_platform)}; the platform sets those for an installed "
                        "version, so remove them")
    if "x-build" in server:
        problems.append(f"{present[0]} has x-build; an mcp bundle names its server's image (exec_image) "
                        "and does not build one")
    if str(server.get("transport") or "").strip() == REMOTE_TRANSPORT:
        return problems + remote_server_problems(server, present[0])
    # A source is where publish takes the image from; publish pins exec_image itself.
    if not isinstance(server.get("source"), dict) and not str(server.get("exec_image") or "").strip():
        problems.append(f"{present[0]} names no exec_image: an mcp bundle's server runs from the image it names, "
                        "or the source publish takes it from")
    source = server.get("source")
    built = isinstance(source, dict) and source.get("kind") in PACKAGE_SOURCE_KINDS
    if not built and not str(server.get("command") or "").strip():
        problems.append(f"{present[0]} names no command: the program the server's image runs")
    return problems + http_server_problems(server, present[0])


HTTP_TRANSPORTS = frozenset({"http", "streamable-http"})
_SEAT_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def http_server_problems(server: Dict[str, Any], path: str = "server.yaml") -> List[str]:
    """What is wrong with an HTTP server's settings; [] when nothing is, or the server is not HTTP.

    An HTTP server runs in its own seat: the seat starts it (``start_server``)
    and reaches it at ``base_url`` on the seat's loopback. A server that
    runs somewhere else is a remote server (``transport: remote``).
    """
    if str(server.get("transport") or "").strip() not in HTTP_TRANSPORTS:
        return []
    remote = f"a server that runs somewhere else is a remote server (transport: {REMOTE_TRANSPORT})"
    if server.get("start_server") is not True:
        return [f"{path} is an HTTP server its seat does not start (start_server is not true); {remote}"]
    url = str(server.get("base_url") or "").strip()
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return [f"{path} has a base_url that does not parse"]
    if parts.scheme != "http" or host not in _SEAT_LOOPBACK_HOSTS or not port:
        return [f"{path} needs a base_url on its seat's loopback with a port (http://127.0.0.1:<port>/...), "
                f"not {url or 'none'}; {remote}"]
    return []


def remote_server_problems(server: Dict[str, Any], path: str = "server.yaml") -> List[str]:
    """What is wrong with a remote server's ``server.yaml`` (``transport: remote``); [] when nothing is."""
    problems: List[str] = []
    for key in ("exec_image", "command", "args", "working_dir"):
        if key in server:
            problems.append(f"{path} sets {key}; a remote server runs the platform's bridge, so remove it")
    remote = server.get("remote")
    if not isinstance(remote, dict):
        return problems + [f"{path} has transport remote but no remote block (url, auth)"]
    url = remote.get("url")
    if not isinstance(url, str) or not url.strip().lower().startswith(("https://", "http://")):
        problems.append(f"{path}: remote.url must be the server's https URL")
    auth = remote.get("auth", "none")
    if auth not in REMOTE_AUTH_KINDS:
        problems.append(f"{path}: remote.auth must be one of {', '.join(REMOTE_AUTH_KINDS)}, not {auth!r}")
    header = remote.get("key_header")
    if header is not None and (auth != "key" or not isinstance(header, str) or not _HEADER_NAME.match(header)):
        problems.append(f"{path}: remote.key_header names the header a key goes in, for auth key only")
    visibility = str(server.get("visibility") or "project")
    if auth == "oauth" and visibility != "user":
        problems.append(f"{path}: an oauth server signs in each person, so its visibility is user")
    lifetime = server.get("lifecycle_duration", "idle_timeout")
    if lifetime not in REMOTE_LIFETIMES:
        problems.append(f"{path}: lifecycle_duration is {' or '.join(REMOTE_LIFETIMES)} (released when idle, or one "
                        f"per conversation), not {lifetime!r}")
    tools = server.get("tools")
    if tools is None:
        return problems
    if not isinstance(tools, list):
        return problems + [f"{path}: tools must be a list of the reviewed tools"]
    seen: Set[str] = set()
    for i, tool in enumerate(tools):
        name = tool.get("name") if isinstance(tool, dict) else None
        if not isinstance(name, str) or not name.strip():
            problems.append(f"{path}: tools[{i}] names no tool")
            continue
        if name in seen:
            problems.append(f"{path}: tools lists {name!r} twice")
        seen.add(name)
        if tool.get("state", "offered") not in REMOTE_TOOL_STATES:
            problems.append(f"{path}: tools[{i}] ({name}) state must be one of {', '.join(REMOTE_TOOL_STATES)}")
    return problems


def manifest_problems(manifest: Any, files: Dict[str, Any]) -> List[str]:
    """The namespace and type rules for a manifest and the files beside it, and what a bundle that names a
    person's Lockbox entry must declare (``motet_sdk.lockbox.entries_problems``)."""
    found = [name_problem(manifest),
             namespace_problem(manifest.get("namespace") if isinstance(manifest, dict) else None)]
    from motet_sdk.lockbox import entries_problems
    from motet_sdk.schedule_files import read_declared_schedules

    from motet_sdk.seat_resources import resources_problems

    return ([p for p in found if p] + type_problems(manifest, files) + mcp_server_problems(manifest, files)
            + read_declared_schedules(files)[1] + resources_problems(manifest, files)
            + entries_problems(manifest, files))


__all__ = [
    "EXEC_FILES", "MANIFEST_NAMES", "MCP_SERVER_ID_RE", "SERVER_FILES", "NAMESPACE_RE", "BUNDLE_NAME_RE", "BUNDLE_TYPES", "RESERVED_NAMESPACES", "SPLIT_HINT",
    "TYPE_APP", "TYPE_MCP", "TYPE_SKILLS", "TYPE_TOOLS", "declared_namespace", "declared_type",
    "http_server_problems", "manifest_problems", "mcp_server_id_problem", "mcp_server_problems", "name_problem", "namespace_of", "namespace_problem", "bundle_parts",
    "REMOTE_AUTH_KINDS", "REMOTE_LIFETIMES", "REMOTE_TOOL_STATES", "REMOTE_TRANSPORT", "remote_server_problems",
    "parse_yaml", "server_definition", "type_problems",
]
