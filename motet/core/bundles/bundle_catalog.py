"""
Motet - Bundle Content Catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A bundle's content catalog: what its package holds, read from the files
    without importing them, and where the catalog is stored and read.

    ``_extract_bundle_catalog`` reads the file set by AST and YAML: the
    ``@motet.command`` commands and ``@motet.tool`` tools by name,
    workflows, agents and agent configs, surfaces, declared schedules
    (``schedules``, ``motet_sdk.schedule_files``), MCP servers, model
    ids, skills, the optional ``exec`` block from ``config/exec.yaml``, and
    the manifest's ``permissions``, ``depends_on``, valid ``run_as``
    entries, ``secrets`` and ``resources`` (``min_size``, a tools bundle's
    ``max_seats``), and the ``@motet.on`` event handlers (``handlers``: kinds,
    ``where``, batching, ``run_as``, concurrency, the event model; a hosted
    bundle's describe replaces them at publish). Names are under the
    bundle's ``namespace``, which the catalog carries with its ``type``; a
    ``tools`` bundle runs in its own bundle process (``hosting.catalog_is_hosted``),
    on the runtime its ``exec.runtime`` records (the declared one, else
    ``motet_sdk.bundle_runtimes.DEFAULT_RUNTIME``). A Node runtime's
    ``exec`` also records ``worker_dependencies_sha256``, the hash of its
    ``package.json`` and lockfile; its command and tool names come only
    from describe at publish (the AST read is Python's).
    Each skill's record names the sibling skills it links to (``links``)
    and the programs it needs (``requires_bins``) when it has any
    (``motet_sdk.skill_links``).
    A ``skills`` bundle whose scripts carry ``# /// script`` blocks
    (PEP 723) records them in ``exec.inline_scripts`` (path,
    ``requires_python``, dependencies, lockfile) with
    ``exec.inline_dependencies_sha256`` (``motet_sdk.inline_script``).
    An ``mcp`` bundle's catalog holds its ``server`` (``server.yaml`` as
    written; publish replaces ``exec_image`` with the image pinned by
    digest) and names its server id in ``mcp_servers``.
    Each command's and tool's description and schema come from the
    bundle's ``describe`` run at publish (``hosted_descriptors``), since an
    AST read cannot produce them.

    ``_store_catalog`` writes a version's catalog into every registry that
    holds the publisher's version; ``_get_catalog``, ``_get_worker_state`` and
    ``_list_all_catalogs`` are the reads the API, admin tools, workflow and
    agent listings, and the workers use.

Dependencies:
    - ast / PyYAML: the catalog is read from source, never imported
    - motet_sdk.bundle_build.contract.motet_decorated: the ``@motet.command`` /
      ``@motet.tool`` functions, the same reading the SDK's contract checks use
    - motet.core.bundles.bundle_manifest: manifest, agents and surfaces readers
    - motet.core.bundles.bundle_lint: exec block normalisation and the
      requirements hash
    - motet_sdk.bundle_runtimes: the default runtime of a tools bundle that names none
    - motet.core.bundles.bundle_registry / registry_views: catalog storage and
      reads (imported where used)

Usage:
    from motet.core.bundles.bundle_catalog import (
        _extract_bundle_catalog, _get_catalog, _list_all_catalogs,
    )

    catalog = _extract_bundle_catalog("sales", bundle_files)
    catalog["commands"]  # ["sales.quote", ...]
    current = _get_catalog(redis_client, "sales", owner="acme")
    every = _list_all_catalogs(redis_client, tenant_id="acme")

Notes:
    - The extraction is tolerant: a malformed agents or surfaces file yields
      no entries here; validate checks those strictly.
"""

from __future__ import annotations

import ast
import hashlib
from typing import Any, Dict, List, Optional, Tuple

from motet_sdk.bundle_build.contract import motet_decorated
from motet_sdk.schedule_files import read_declared_schedules

from motet.core.bundles.deploy_models import BundleTargeting
from motet.core.bundles.bundle_manifest import (
    _extract_bundle_agents_configs,
    _extract_bundle_surfaces,
    _parse_manifest,
)
from motet.core.bundles.bundle_lint import (
    _enrich_exec_meta_requirements_sha,
    _normalize_exec_config_block,
)

# A Node runtime's package.json and lockfile, hashed together (``motet_sdk.bundle_build.node_dependencies_bytes``).
NODE_DEPENDENCIES_SHA_KEY = "worker_dependencies_sha256"


def _decorator_name(dec: Any, default: str) -> str:
    """The ``name=`` a ``@motet.tool(name=...)`` gives, else ``default``."""
    for kw in dec.keywords if isinstance(dec, ast.Call) else ():
        if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            if kw.value.value.strip():
                return kw.value.value.strip()
    return default


def _extract_bundle_catalog(bundle_id: str, bundle_files: Dict[str, bytes]) -> Dict[str, Any]:
    """
    Extract the bundle content catalog from bundle files via AST / YAML analysis.

    Called by validate_bundle after the lint pass (files already in memory).
    Returns a dict with commands, tools, workflows, agents, agent_configs,
    surfaces, mcp_servers, model_ids, skills lists, and optional exec
    (from config/exec.yaml). Names are under the bundle's namespace
    (e.g. 'hello-world.hello_world').
    """
    yaml: Any = None
    try:
        import yaml  # type: ignore[import]
        _yaml_available = True
    except ImportError:
        _yaml_available = False

    commands: List[str] = []
    tools: List[str] = []
    workflows: List[str] = []
    agents: List[str] = []
    agent_configs: List[Dict[str, Any]] = []
    surfaces: List[Dict[str, Any]] = []
    mcp_servers: List[str] = []
    model_ids: List[str] = []
    skills: List[Dict[str, Any]] = []
    exec_meta: Optional[Dict[str, Any]] = None

    # Every name is under the bundle's namespace (validated before extraction).
    bundle_type, namespace = declared_bundle_identity(bundle_files)
    # config/agents.yaml / surfaces.yaml are validated in strict mode in validate
    # commands; catalog extraction is tolerant to avoid hiding other metadata.
    agent_configs = _extract_bundle_agents_configs(namespace, bundle_files, strict=False)
    agents = [
        f"{namespace}.{str(cfg.get('agent_id', '')).strip()}"
        for cfg in agent_configs
        if str(cfg.get("agent_id", "")).strip()
    ]
    surfaces = _extract_bundle_surfaces(namespace, bundle_files, strict=False)

    for file_path, content_bytes in bundle_files.items():
        try:
            content = content_bytes.decode("utf-8", errors="replace")
        except Exception:
            continue  # skip binary / non-decodable files

        # commands/*.py and tools/*.py: the @motet.command and @motet.tool functions
        if file_path.endswith(".py") and file_path.startswith(("commands/", "tools/")):
            try:
                tree = ast.parse(content, filename=file_path)
            except SyntaxError:
                continue  # lint already caught syntax errors
            if file_path.startswith("commands/"):
                commands.extend(f"{namespace}.{node.name}" for node, _ in motet_decorated(tree, "command"))
            else:
                tools.extend(f"{namespace}.{_decorator_name(dec, node.name)}"
                             for node, dec in motet_decorated(tree, "tool"))

        # workflows/*.yaml — collect workflow_id values (under the namespace)
        elif (
            (file_path.startswith("workflows/") or file_path.startswith("workflow/"))
            and (file_path.endswith(".yaml") or file_path.endswith(".yml"))
            and _yaml_available
        ):
            try:
                wf_data = yaml.safe_load(content) or {}
                original_id = wf_data.get("workflow_id") or file_path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                workflows.append(f"{namespace}.{original_id}")
            except Exception:
                pass  # skip malformed workflow YAML

        # config/models.yaml — collect model profile IDs
        elif file_path in ("config/models.yaml", "config/models.yml", "models/models.yaml") and _yaml_available:
            try:
                models_data = yaml.safe_load(content) or {}
                for model_profile_id in models_data.get("profiles", {}).keys():
                    model_ids.append(f"{namespace}.{model_profile_id}")
            except Exception:
                pass  # skip malformed models YAML

        # config/exec.yaml — OCI image / digest hints for the bundle's exec image
        elif file_path in ("config/exec.yaml", "config/exec.yml") and _yaml_available:
            try:
                raw_exec = yaml.safe_load(content) or {}
                if isinstance(raw_exec, dict):
                    norm = _normalize_exec_config_block(raw_exec)
                    if norm:
                        exec_meta = norm
            except Exception:
                pass

        # skills/<name>/SKILL.md — ADR-0073 catalog metadata (full load on worker)
        elif file_path.startswith("skills/") and file_path.endswith("/SKILL.md"):
            try:
                from motet.core.skills.parser import parse_skill_markdown_text

                from motet_sdk.skill_links import required_programs, skill_links

                doc = parse_skill_markdown_text(content, source_hint=file_path)
                parts = file_path.split("/")
                dir_name = parts[-2] if len(parts) >= 2 else ""
                skill_key = f"{namespace}.{doc.name}"
                from motet.core.skills.parser import catalog_description

                entry: Dict[str, Any] = {
                    "id": skill_key,
                    "name": doc.name,
                    "description": catalog_description(doc.description),
                    "path": "/".join(parts[:-1]) + "/",
                    "dir": dir_name,
                    "dir_matches_name": dir_name == doc.name,
                }
                links = skill_links(bundle_files, "/".join(parts[:-1]))[0]
                programs = required_programs(doc.raw_frontmatter)
                if links:
                    entry["links"] = links
                if programs:
                    entry["requires_bins"] = programs
                skills.append(entry)
            except Exception:
                pass  # lint/validate should catch broken SKILL.md earlier

    skills_sorted = sorted(skills, key=lambda s: str(s.get("id", "")))

    out: Dict[str, Any] = {
        "bundle_id": bundle_id,
        "commands": sorted(commands),
        "tools": sorted(tools),
        "workflows": sorted(workflows),
        "agents": sorted(agents),
        "agent_configs": agent_configs,
        "surfaces": surfaces,
        "schedules": read_declared_schedules(bundle_files)[0],
        "mcp_servers": sorted(mcp_servers),
        "model_ids": sorted(model_ids),
        "skills": skills_sorted,
    }
    if exec_meta:
        out["exec"] = _enrich_exec_meta_requirements_sha(exec_meta, bundle_files)
    # A tools bundle that declares no worker requirements builds on none: its
    # requirements hash is the empty file's, so hot deploy and the build compare
    # it as any other.
    from motet_sdk.bundle_build import is_node, worker_requirements_path
    from motet_sdk.bundle_types import TYPE_TOOLS

    if bundle_type == TYPE_TOOLS and is_node(bundle_files):
        # A Node runtime's dependencies are its package.json and lockfile: their hash is what hot deploy
        # compares and the build checks (lint refuses a bundle that ships neither).
        from motet_sdk.bundle_build import node_dependencies_bytes, node_dependencies_of

        try:
            dependencies = node_dependencies_bytes(*node_dependencies_of(bundle_files))
        except KeyError:
            dependencies = b""
        out["exec"] = {**dict(out.get("exec") or {}),
                       NODE_DEPENDENCIES_SHA_KEY: hashlib.sha256(dependencies).hexdigest()}
    elif bundle_type == TYPE_TOOLS and worker_requirements_path(bundle_files) is None:
        out["exec"] = {**dict(out.get("exec") or {}), "worker_requirements_sha256": hashlib.sha256(b"").hexdigest()}
    # An imported skills bundle's config/source.yaml: where its folders came from (a repository, ref,
    # commit and path, or an archive's name and hash), for the package listing.
    source = _declared_source(bundle_files)
    if source:
        out["source"] = source
    # A skill script's '# /// script' block (PEP 723): each script, its requires-python and packages, and
    # the hash of what decides them (blocks and lockfiles), which hot deploy compares and the build checks.
    from motet_sdk.inline_script import inline_dependencies_sha256, inline_scripts

    scripts = inline_scripts(bundle_files)
    if scripts:
        out["exec"] = {**dict(out.get("exec") or {}),
                       "inline_scripts": [s.catalog_entry() for s in scripts],
                       "inline_dependencies_sha256": inline_dependencies_sha256(scripts, bundle_files)}
    # A tools bundle's version records the runtime its bundle process runs on: the declared one, else the default.
    if bundle_type == TYPE_TOOLS:
        from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, RUNTIME_KEY

        tools_exec = dict(out.get("exec") or {})
        out["exec"] = {**tools_exec, RUNTIME_KEY: str(tools_exec.get(RUNTIME_KEY) or DEFAULT_RUNTIME)}
    out["type"], out["namespace"] = bundle_type, namespace
    # An mcp bundle's one server: its server.yaml as written (lint holds it to the settings model); the
    # bundle's name is the server id, and publish pins the image it names.
    from motet_sdk.bundle_types import TYPE_MCP, server_definition

    if bundle_type == TYPE_MCP:
        server = server_definition(bundle_files)
        out["server"] = dict(server) if isinstance(server, dict) else {}
        out["mcp_servers"] = [bundle_id]
    out["depends_on"] = declared_dependencies(bundle_files)
    out["permissions"] = declared_permissions(bundle_files)
    _attach_declared_schemas(out["permissions"], bundle_files)
    out["run_as"] = declared_run_as_entries(namespace, bundle_files)
    out["handlers"] = extract_event_handlers(namespace, bundle_files)[0]
    out["secrets"] = declared_secrets(bundle_files)
    out["resources"] = declared_bundle_resources(bundle_files)
    return out


_SOURCE_KEYS = ("kind", "url", "ref", "commit", "path", "filename", "archive_sha256")


def _declared_source(bundle_files: Dict[str, bytes]) -> Dict[str, str]:
    """``config/source.yaml``'s known string fields, or {} when there is none or it does not read."""
    import yaml

    raw = bundle_files.get("config/source.yaml")
    if raw is None:
        return {}
    try:
        loaded = yaml.safe_load(raw.decode("utf-8", errors="replace"))
    except yaml.YAMLError:
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {k: str(loaded[k])[:500] for k in _SOURCE_KEYS if isinstance(loaded.get(k), (str, int)) and str(loaded[k])}


def declared_bundle_resources(bundle_files: Dict[str, bytes]) -> Dict[str, Any]:
    """The manifest's ``resources`` as the catalog carries them (``min_size``, a tools bundle's ``max_seats``); {} for an app bundle."""
    from motet_sdk.seat_resources import declared_resources

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return {}
    return declared_resources(manifest, bundle_files)


def declared_secrets(bundle_files: Dict[str, bytes]) -> List[Dict[str, Any]]:
    """The manifest's ``secrets:`` as the catalog carries them: name, description, required (invalid entries dropped)."""
    from motet_sdk.bundle_credentials import declared_secrets_of

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    return declared_secrets_of(manifest)


def declared_event_schema(schema_path: str, bundle_files: Dict[str, bytes]) -> Tuple[Optional[Dict[str, Any]], str]:
    """A declared event's JSON Schema read from the bundle (``(schema, "")``), or ``(None, why)``."""
    import json

    path = str(schema_path or "").strip().lstrip("./")
    if not path:
        return None, ""
    raw = bundle_files.get(path)
    if raw is None:
        return None, f"schema {schema_path!r} is not a file in the bundle"
    try:
        schema = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"schema {schema_path!r} is not JSON: {exc}"
    if not isinstance(schema, dict):
        return None, f"schema {schema_path!r} is not a JSON object"
    return schema, ""


def _attach_declared_schemas(permissions: Dict[str, Any], bundle_files: Dict[str, bytes]) -> None:
    """Put each declared event's schema (read from its file) beside its path, for the platform to validate with."""
    for entry in ((permissions.get("events") or {}).get("publishes") or []):
        schema, _problem = declared_event_schema(str(entry.get("schema") or ""), bundle_files)
        entry["schema_path"] = str(entry.get("schema") or "")
        entry["schema"] = schema


def declared_run_as_entries(namespace: str, bundle_files: Dict[str, bytes]) -> List[str]:
    """The manifest's valid ``run_as`` entries, as the catalog carries them for the platform."""
    from motet.core.bundles.run_as import declared_entries, run_as_entry_error

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    return [str(e).strip() for e in declared_entries(manifest) if run_as_entry_error(namespace, e) is None]


def extract_event_handlers(namespace: str, bundle_files: Dict[str, bytes]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The ``@motet.on`` handlers in ``commands/`` and ``tools/`` (named under ``namespace``), read without
    importing; and what is wrong."""
    from motet_sdk.handler_scan import scan_handlers

    return scan_handlers(namespace, bundle_files)


def declared_permissions(bundle_files: Dict[str, bytes]) -> Dict[str, Any]:
    """The manifest's ``permissions`` block as the catalog carries it (invalid parts dropped)."""
    from motet_sdk.permissions import declared_permissions_of

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return declared_permissions_of({})
    return declared_permissions_of(manifest)


def declared_bundle_identity(bundle_files: Dict[str, bytes]) -> Tuple[str, str]:
    """The manifest's bundle ``type`` and ``namespace`` (lower case; "" when absent)."""
    from motet_sdk.bundle_types import declared_namespace, declared_type

    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return "", ""
    return declared_type(manifest), declared_namespace(manifest)


def declared_dependencies(bundle_files: Dict[str, bytes]) -> List[str]:
    """The hosted bundles the manifest's ``depends_on`` names, lower case, once each, in order."""
    try:
        manifest = _parse_manifest(bundle_files)
    except ValueError:
        return []
    raw = manifest.get("depends_on") if isinstance(manifest, dict) else None
    seen: List[str] = []
    for entry in raw if isinstance(raw, (list, tuple)) else []:
        name = str(entry or "").strip().lower()
        if name and name not in seen:
            seen.append(name)
    return seen


def _store_catalog(
    redis_client: Any,
    bundle_id: str,
    bundle_version: str,
    catalog: Dict[str, Any],
    targeting: Optional[BundleTargeting] = None,
    publisher: Optional[str] = None,
) -> None:
    """Write a package version's catalog into every registry that holds ``publisher``'s version of it."""
    from motet.core.bundles import bundle_registry as registry

    source = registry.normalize_owner(publisher)
    content = {k: v for k, v in catalog.items() if k not in ("bundle_id", "bundle_version", "targeting", "extracted_at")}
    holders = {source, *registry.installed_tenants(redis_client, bundle_id)}
    for owner in sorted(holders):
        registry.update_package_catalog(redis_client, owner, bundle_id, bundle_version, content, publisher=source)


def _get_catalog(redis_client: Any, bundle_id: str, owner: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The catalog of the version of ``bundle_id`` that ``owner``, or this process, runs."""
    from motet.core.bundles import registry_views

    return registry_views.catalog(redis_client, bundle_id, owner)


def _get_worker_state(redis_client: Any, bundle_id: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """Worker id to what it loaded, across the registries ``tenant_id``, or this process, sees."""
    from motet.core.bundles import registry_views

    return registry_views.worker_state(redis_client, bundle_id, tenant_id)


def _list_all_catalogs(redis_client: Any, tenant_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Bundle id to catalog, for the installs ``tenant_id``, or this process, sees."""
    from motet.core.bundles import registry_views

    return registry_views.catalogs(redis_client, tenant_id)
