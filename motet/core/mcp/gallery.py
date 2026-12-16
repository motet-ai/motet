"""
Motet - MCP Server Gallery

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    The MCP servers an organization may install from their publishers: the
    operator's first, then each other publisher's ``mcp`` packages open to
    the organization (``available_to``). An organization installs the
    publisher's version as it is, through the same review its own servers
    take: which of the version's tools are offered (the rest off), each
    offered tool's rule, and who shares an instance and how long it lives
    within the package's floor (``instance_scope``). The review is kept on
    the organization's install (``InstallRecord.instance`` and
    ``tools_off``) and the install is pinned to the reviewed version; the
    publisher's newer version is offered as an update with what its tools
    changed against the review, and installed only when the admin reviews
    it.

    ``gallery`` lists each package with its newest version's tools as
    review shows them, its floor and the scopes it allows, the seat
    classes the organization may run it in (``size_classes``: at or above
    the version's minimum, up to the plan's largest,
    ``plan_max_size_class``), and the organization's install (its
    version, review, the tools its review put under approval, and any
    update);
    A package whose server reads the organization's own key
    (``mcp_server:<id>:key`` in its ``auth.credential_keys``,
    ``takes_org_key``) is installed with that key, which the
    organization's admin gives. A package whose server acts as each person
    with their own lockbox entry (``auth.entry`` with ``auth.from:
    person``, ``person_entry_id``: the operator's GitHub) is installed with
    no key; each version says so in ``person_entry``. One that acts as the
    organization (``auth.from: organization``) says so in
    ``organization_entry``, and one that can do either (``from: [person,
    organization]``) in ``entry_choice``: the install's instance scope
    then decides, one instance per user acting as each person.
    ``gallery_server`` reads one server on its own, as ``gallery`` lists it.
    ``install_reviewed`` installs the version an admin reviewed (the
    version, its seat class against the organization's plan and the
    organization's key checked, a key given stored first),
    through ``install``, which writes the Audit row, runs the install
    command (the caller's ``Deployer``) and sets the review's rules;
    ``remove`` uninstalls one through ``tenant_server_admin.uninstall``.
    ``review_problem`` checks a review against a version before the
    install command runs; ``first_review`` is the review an organization's
    starter set is installed with. ``not_installed_answer`` is the answer
    to a call of a server's tool the organization has not installed, which
    the turn shows the person with a link to the gallery;
    ``disabled_answer`` is the answer for a server its admin turned off,
    and ``not_offered_answer`` the one for a tool the organization's
    review of an installed server does not offer.

Dependencies:
    - motet.core.bundles.bundle_registry: publishers, packages and the organization's installs
    - motet.core.mcp.instance_scope: a package's floor and the scopes it allows
    - motet.core.mcp.tool_review: what a newer version's tools changed against the review
    - motet.core.mcp.tenant_server_admin: a listed tool as review shows it
    - motet.core.mcp.remote_servers: whether a package's server is reached at a URL
    - motet.core.bundles.seat_settings: the plan's caps and the seat classes within them

Usage:
    from motet.core.mcp.gallery import gallery, install_reviewed, review_problem

    await install_reviewed(deployer, vault, "acme", "playwright", tools, actor="acme-admin")

    for server in gallery("acme"):              # [{"server_id": "playwright", "publisher": "platform", ...}]
        ...
    review_problem(catalog, tools_off=["browser_close"], instance={"visibility": "user", ...})   # "" when fine

Notes:
    - The organization's own servers are not in the gallery
      (``tenant_server_admin.tenant_servers`` lists them).
    - A package from another publisher that the organization runs stays
      listed even when no longer open to it, so it can still be reviewed
      or removed.
    - An install is refused before its Audit row when its seat class is
      above the organization's plan's largest (``settings_problem``, as a
      package's install): the class chosen, or the version's minimum when
      none is chosen. The starter set installs through it too.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client()


def stored_tools(catalog: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The tools a version's publish listed and stored (``server_tools``)."""
    found = catalog.get("server_tools")
    listed: Dict[str, Any] = found if isinstance(found, dict) else {}
    return [t for t in listed.get("tools") or [] if isinstance(t, dict) and t.get("name")]


def sign_in_kind(server: Dict[str, Any]) -> str:
    """How a package's server signs in: ``oauth`` (each person signs in), ``token`` (each person's own token, from
    their lockbox), ``key`` (a key the publisher's package names), or ``none``."""
    from motet.core.mcp.remote_servers import is_remote, remote_auth

    if is_remote(server):
        return remote_auth(server)
    if person_entry_id(server):
        return "token"
    auth = server.get("auth")
    kind = str(auth.get("type") or "") if isinstance(auth, dict) else ""
    return "oauth" if kind == "oauth2" else ("key" if kind == "api_key" else "none")


def takes_org_key(server_id: str, server: Dict[str, Any]) -> bool:
    """Whether a package's server reads the installing organization's key (``mcp_server:<id>:key``), which the
    organization's admin gives when installing it."""
    from motet_sdk.vault_ids import mcp_server_key_id

    auth = server.get("auth")
    keys = auth.get("credential_keys") if isinstance(auth, dict) else None
    return isinstance(keys, list) and mcp_server_key_id(server_id) in keys


def _auth_of(server: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    auth = server.get("auth")
    return auth if isinstance(auth, dict) else None


def person_entry_id(server: Dict[str, Any]) -> str:
    """The lockbox entry each caller gives a package's server (``auth.entry`` with ``auth.from: person``), or "".

    Such a server acts as each person with their own token; installing it asks the organization for no key.
    """
    from motet.core.mcp.server_config import ENTRY_FROM_PERSON, entry_from_of

    auth = _auth_of(server)
    if auth is None or entry_from_of(auth) != ENTRY_FROM_PERSON:
        return ""
    return str(auth.get("entry") or "").strip()


def organization_entry_id(server: Dict[str, Any]) -> str:
    """The organization's lockbox entry a package's server reads as the organization (``auth.from: organization``,
    or both, chosen by the install's instance scope), or "". Installing such a server is the admin's consent for
    that entry."""
    from motet.core.mcp.server_config import ENTRY_FROM_ORGANIZATION, entry_from_of, is_entry_choice

    auth = _auth_of(server)
    whose = entry_from_of(auth)
    if auth is None or not (whose == ENTRY_FROM_ORGANIZATION or is_entry_choice(whose)):
        return ""
    return str(auth.get("entry") or "").strip()


def entry_choice(server: Dict[str, Any]) -> bool:
    """Whether a package's server can act as each person or as the organization (``auth.from: [person,
    organization]``): the install's instance scope decides which."""
    from motet.core.mcp.server_config import entry_from_of, is_entry_choice

    return is_entry_choice(entry_from_of(_auth_of(server)))


def display_name(server_id: str, server: Dict[str, Any]) -> str:
    """A server's name as people read it: its presentation's, else its sign-in's (``auth.display_name``), else its
    id title-cased."""
    found, auth = server.get("presentation"), server.get("auth")
    presentation: Dict[str, Any] = found if isinstance(found, dict) else {}
    sign_in: Dict[str, Any] = auth if isinstance(auth, dict) else {}
    return str(presentation.get("display_name") or sign_in.get("display_name")
               or server_id.replace("_", " ").title())


def review_problem(catalog: Dict[str, Any], *, tools_off: List[str], instance: Dict[str, str]) -> str:
    """Why a review cannot be installed with this version ("" when it can): a tool it does not list, or a scope wider
    than its floor."""
    from motet.core.mcp.instance_scope import InstanceScope, scope_problem

    listed = {str(t["name"]) for t in stored_tools(catalog)}
    unknown = sorted(set(tools_off) - listed)
    if unknown:
        return f"it lists no {', '.join(unknown)}"
    if not instance:
        return ""
    server = dict(catalog.get("server") or {})
    return scope_problem(InstanceScope.of(instance), InstanceScope.of(server), server)


def _version_entry(server_id: str, version: str, catalog: Dict[str, Any]) -> Dict[str, Any]:
    from motet.core.bundles.seat_settings import effective_seat_size
    from motet.core.mcp.instance_scope import InstanceScope, scope_choices
    from motet.core.mcp.tenant_server_admin import listed_entry

    server = dict(catalog.get("server") or {})
    floor = InstanceScope.of(server)
    return {
        "version": version, "auth": sign_in_kind(server), "org_key": takes_org_key(server_id, server),
        "person_entry": person_entry_id(server),
        # Read as the organization: its install is the admin's consent; with a choice, the instance scope decides.
        "organization_entry": organization_entry_id(server), "entry_choice": entry_choice(server),
        "tools": [listed_entry(t) for t in stored_tools(catalog)],
        "floor": floor.as_config(),
        "choices": [s.as_config() for s in scope_choices(floor, server)],
        # The class an instance's seat runs in before the organization chooses one (its minimum, else small).
        "size_class": effective_seat_size(catalog),
    }


def _changes(installed: Dict[str, Any], tools_off: List[str], newer: Dict[str, Any]) -> Dict[str, List[str]]:
    """What a newer version's tools changed against the organization's review of the installed one."""
    from motet.core.mcp.tool_review import Reviewed

    off = set(tools_off)
    offered = [t for t in stored_tools(installed) if t["name"] not in off]
    return Reviewed.of(offered, off=off).changes(stored_tools(newer))


def _offered(client: Any, tenant: str, only: Optional[str] = None) -> Dict[str, tuple]:
    """Server id -> (publisher, newest version) of each mcp package another publisher opens to ``tenant`` (of
    ``only`` alone, when named)."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet_sdk.bundle_types import TYPE_MCP, declared_type

    found: Dict[str, tuple] = {}
    publishers = sorted(registry.publishers(client), key=lambda p: (p != PLATFORM_TENANT_ID, p))
    for publisher in publishers:
        if publisher == tenant:
            continue
        for name in registry.list_packages(client, publisher) if only is None else [only]:
            if name in found:
                continue
            version = registry.latest_version(client, publisher, name)
            package = registry.get_package(client, publisher, name, version) if version else None
            if package is None or declared_type(package.catalog) != TYPE_MCP or not package.available_for(tenant):
                continue
            found[name] = (publisher, version)
    return found


def _entry(client: Any, tenant: str, name: str, offered: Optional[tuple], install: Any,
           caps: Any = None) -> Optional[Dict[str, Any]]:
    """One gallery server: the newest version ``offered`` (publisher, version), the organization's ``install`` and
    the seat classes it may choose under its plan (``caps``, the organization's when None)."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.seat_settings import mcp_size_choice, min_size
    from motet.core.mcp.remote_servers import is_remote
    from motet.core.mcp.tenant_server_admin import review_approvals, tool_changes
    from motet_sdk.bundle_types import TYPE_MCP, declared_type

    publisher, newest = offered or (install.publisher if install else "", "")
    package = registry.get_package(client, publisher, name, newest) if newest else None
    held = registry.get_package(client, tenant, name, install.bundle_version) if install else None
    if install and held is None:
        held = registry.get_package(client, publisher, name, install.bundle_version)
    latest = package or held
    if latest is None or declared_type(latest.catalog) != TYPE_MCP:
        return None
    server = dict(latest.catalog.get("server") or {})
    entry: Dict[str, Any] = {
        "server_id": name, "publisher": publisher, "name": display_name(name, server),
        "remote": is_remote(server),
        "newest": _version_entry(name, latest.bundle_version, dict(latest.catalog)),
        "installed": None,
        **mcp_size_choice(tenant, min_size(dict(latest.catalog)), caps=caps),
    }
    if install is not None:
        mine: Dict[str, Any] = {
            "version": install.bundle_version, "instance": dict(install.instance),
            "tools_off": list(install.tools_off), "approve": review_approvals(tenant, name),
            "trust_changes": bool(install.trust_changes),
            "questions": not bool(install.questions_off),
            "follow": install.follow, "update": None,
            # What its running instances listed differently from the review of the installed version.
            "changes": tool_changes(tenant, name, install.bundle_version, dict(held.catalog.get("server") or {}))
            if held is not None else None,
        }
        if held is not None and package is not None and package.bundle_version != install.bundle_version:
            mine["update"] = {"version": package.bundle_version,
                              "changes": _changes(dict(held.catalog), install.tools_off, dict(package.catalog))}
        entry["installed"] = mine
    return entry


def gallery(tenant_id: str) -> List[Dict[str, Any]]:
    """Each server the organization may install from another publisher, the operator's first, with its install."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.seat_settings import mcp_plan_caps

    client = _redis()
    tenant = registry.normalize_owner(tenant_id)
    offered = _offered(client, tenant)
    installs = {i.name: i for i in registry.list_installs(client, tenant) if i.publisher != tenant}
    caps = mcp_plan_caps(tenant)
    entries = (_entry(client, tenant, name, offered.get(name), installs.get(name), caps)
               for name in [*offered, *sorted(n for n in installs if n not in offered)])
    return [entry for entry in entries if entry is not None]


def gallery_server(tenant_id: str, server_id: str) -> Optional[Dict[str, Any]]:
    """One server of the organization's gallery, read on its own (as ``gallery`` lists it), or None."""
    from motet.core.bundles import bundle_registry as registry

    if not server_id or server_id != server_id.strip() or ":" in server_id:
        return None
    client = _redis()
    tenant = registry.normalize_owner(tenant_id)
    install = registry.get_install(client, tenant, server_id)
    if install is not None and install.publisher == tenant:
        install = None
    return _entry(client, tenant, server_id, _offered(client, tenant, only=server_id).get(server_id), install)


def with_key_state(vault: Any, tenant_id: str, servers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The servers, each install of one that signs in with the organization's key saying whether it is stored."""
    from motet.core.mcp.tenant_server_admin import key_stored

    for server in servers:
        if server["installed"] and server["newest"].get("org_key"):
            server["installed"]["key_stored"] = key_stored(vault, tenant_id, server["server_id"])
    return servers


def _version_catalog(publisher: str, server_id: str, version: str) -> Optional[Dict[str, Any]]:
    """The catalog of ``publisher``'s ``version`` of ``server_id``, or None when it holds none."""
    from motet.core.bundles import bundle_registry as registry

    package = registry.get_package(_redis(), publisher, server_id, version)
    return dict(package.catalog or {}) if package is not None else None


def _require_within_plan(tenant_id: str, server: Dict[str, Any], version: str, size_class: Optional[str]) -> None:
    """Refuse (422) a gallery install whose seat class is above the organization's plan's largest, as a package's
    install is refused (``seat_settings.settings_problem``): the class chosen, or with none chosen, the version's
    minimum. A class the organization chose before and keeps is not checked again."""
    from motet.core.bundles.seat_settings import mcp_plan_caps, settings_problem
    from motet.core.mcp import tenant_server_admin as admin

    catalog = _version_catalog(server["publisher"], server["server_id"], version)
    if catalog is None:
        return
    problem = settings_problem(catalog, size_class or None, None, mcp_plan_caps(tenant_id))
    if problem:
        raise admin.TenantServerError(f"{server['name']} cannot run that way for {tenant_id!r}: {problem}")


async def install(deployer: Any, tenant_id: str, server: Dict[str, Any], tools: List[Dict[str, Any]], *, actor: str,
                  version: str = "", visibility: Optional[str] = None, lifecycle_duration: Optional[str] = None,
                  size_class: Optional[str] = None) -> None:
    """Install a gallery server's version (the newest when none) for the organization with this review: the tools
    not offered turned off, a scope only when it differs from the package's; then the review's approval rules.

    ``deployer`` runs the install command as the admin (``tenant_server_admin.Deployer``); the Audit row comes
    first.
    """
    from motet.core.bundles.deploy_models import InstallBundleData, McpInstallReview
    from motet.core.mcp import tenant_server_admin as admin

    version = version or server["newest"]["version"]
    await asyncio.to_thread(_require_within_plan, tenant_id, server, version, size_class)
    floor = server["newest"]["floor"]
    chosen = {"visibility": visibility or floor["visibility"],
              "lifecycle_duration": lifecycle_duration or floor["lifecycle_duration"]}
    review = McpInstallReview(tools_off=sorted(str(t["name"]) for t in tools if t.get("state") != "offered"),
                              instance={} if chosen == floor else chosen)
    await asyncio.to_thread(
        admin.audit, admin.AUDIT_REVIEWED if server["installed"] else admin.AUDIT_ADDED, tenant_id,
        server["server_id"], actor, f"{server['publisher']}'s {version}, turns off {', '.join(review.tools_off) or 'none'}")
    await deployer.install(InstallBundleData(bundle_id=server["server_id"], bundle_version=version,
                                             tenant_ids=[tenant_id], publisher=server["publisher"], mcp_review=review,
                                             size_class=size_class))
    await asyncio.to_thread(admin.apply_review_rules, tenant_id, server["server_id"], tools, actor=actor)


async def install_reviewed(deployer: Any, vault: Any, tenant_id: str, server_id: str, tools: List[Dict[str, Any]], *,
                           actor: str, key: Optional[str] = None, version: str = "", visibility: Optional[str] = None,
                           lifecycle_duration: Optional[str] = None,
                           size_class: Optional[str] = None,
                           trust_changes: Optional[bool] = None,
                           questions: Optional[bool] = None) -> Dict[str, Any]:
    """Install the gallery server the admin reviewed; the server as the gallery lists it afterwards.

    ``trust_changes`` says whether the organization trusts the server to change its tools while it runs
    (``tenant_server_admin.set_trust_changes``, set after the install with its own Audit row); None keeps what the
    install had, and a first install is not trusted.

    404 for a server the gallery does not list; 422 for a version that is neither the newest nor the one
    installed, or for a server that signs in with the organization's key when none is given or stored. A key
    given is stored before the install.
    """
    from motet.core.mcp import tenant_server_admin as admin

    found = await asyncio.to_thread(gallery_server, tenant_id, server_id)
    if found is None:
        raise admin.TenantServerError(f"No server {server_id!r} in the organization's gallery", status=404)
    version = version or found["newest"]["version"]
    if version != found["newest"]["version"] and not (found["installed"] and version == found["installed"]["version"]):
        raise admin.TenantServerError(f"{server_id} {version} is not one the organization may install")
    org_key = bool(found["newest"].get("org_key"))
    if org_key and not key and not await asyncio.to_thread(admin.key_stored, vault, tenant_id, server_id):
        raise admin.TenantServerError(f"{found['name']} signs in with the organization's key: give it")
    if org_key and key:
        await asyncio.to_thread(admin.store_key, vault, tenant_id, server_id, key, actor=actor)
    await install(deployer, tenant_id, found, tools, actor=actor, version=version, visibility=visibility,
                  lifecycle_duration=lifecycle_duration, size_class=size_class)
    if trust_changes is not None and await asyncio.to_thread(
            admin.set_trust_changes, tenant_id, server_id, trust_changes, actor=actor):
        await admin.sync_tool_search(deployer, tenant_id, server_id)
    if questions is not None:
        await asyncio.to_thread(admin.set_questions, tenant_id, server_id, questions, actor=actor)
    installed = await asyncio.to_thread(gallery_server, tenant_id, server_id)
    if installed is None:
        raise admin.TenantServerError(f"{server_id} was installed but is not listed", status=500)
    return (await asyncio.to_thread(with_key_state, vault, tenant_id, [installed]))[0]


async def remove(deployer: Any, vault: Any, tenant_id: str, server_id: str, *, actor: str) -> Dict[str, Any]:
    """Uninstall a gallery server for the organization (the publisher's package stays in the gallery), dropping its
    review's rules and, when it took one, the organization's key; 404 when the organization does not run it."""
    from motet.core.mcp import tenant_server_admin as admin

    found = await asyncio.to_thread(gallery_server, tenant_id, server_id)
    if found is None or not found["installed"]:
        raise admin.TenantServerError(f"The organization does not run {server_id!r}", status=404)
    rules, key_deleted = await admin.uninstall(
        deployer, vault, tenant_id, server_id, publisher=found["publisher"], detail=f"{found['publisher']}'s package",
        actor=actor, installed=True, owns_key=bool(found["newest"].get("org_key")))
    return {"server_id": server_id, "removed_rules": rules, "key_deleted": key_deleted}


def first_review(server: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A gallery server's first review, as an admin's first review starts: every tool that fits on, with no rule
    (its calls run until the admin makes them wait for approval)."""
    return [{"name": t["name"], "state": "unfit" if t.get("unfit") else "offered", "rule": "none"}
            for t in server["newest"]["tools"]]


#: Manage's page where an organization's admin installs a server (MCP servers, the Gallery card),
#: under the organization's address.
GALLERY_PAGE = "/tools/mcp-servers"


def gallery_page(tenant_id: Optional[str]) -> str:
    """The address of the Gallery in Manage for ``tenant_id``; Manage's own address when none is known."""
    tid = str(tenant_id or "").strip().lower()
    return f"/manage/{tid}{GALLERY_PAGE}" if tid else "/manage"


def not_installed_answer(tool_name: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """The answer to a call of a tool of an MCP server the organization has not installed.

    Shaped as a tool result the model reads (``message``) and the turn turns into a notice for the person
    (``not_installed``). ``tool_execution`` gives it when the MCP client finds the server is not installed
    (``client.ServerNotInstalled``), before anything is sent. ``gallery_url`` is the Gallery's address in
    Manage for ``tenant_id``, the organization the call ran in.
    """
    parts = str(tool_name or "").split(".", 2)
    server_id = parts[1] if len(parts) > 1 else str(tool_name or "")
    name = display_name(server_id, {})
    return {
        "not_installed": True, "service_id": server_id, "display_name": name, "tool_name": tool_name,
        "message": f"The {name} MCP server is not installed in this organization, so {tool_name} cannot run. Tell "
                   f"the person that an admin of the organization can install it from Manage › MCP servers "
                   f"(Gallery, when it is offered there).",
        "gallery_url": gallery_page(tenant_id), "executed": False,
    }


def disabled_answer(tool_name: str) -> Dict[str, Any]:
    """The answer to a call of a tool of an MCP server the organization's admin has turned off.

    A tool error the model reads; nothing was sent. The server is still
    installed, so the person is pointed at its switch, not at the gallery.
    """
    parts = str(tool_name or "").split(".", 2)
    server_id = parts[1] if len(parts) > 1 else str(tool_name or "")
    name = display_name(server_id, {})
    return {
        "status": "error", "disabled": True, "service_id": server_id, "display_name": name, "tool_name": tool_name,
        "error": f"The {name} MCP server is turned off for this organization, so {tool_name} cannot run. Tell the "
                 f"person that an admin of the organization can turn it back on in Manage › MCP servers.",
        "executed": False,
    }


def not_offered_answer(tool_name: str, refusal: str) -> Dict[str, Any]:
    """The answer to a call of a tool the organization's review of its server does not offer.

    A tool error the model reads; nothing was sent, no credential was read and no seat was started.
    ``refusal`` is the review's reason (``ToolHold.call_refusal``).
    """
    parts = str(tool_name or "").split(".", 2)
    server_id = parts[1] if len(parts) > 1 else str(tool_name or "")
    name = display_name(server_id, {})
    return {
        "status": "error", "not_offered": True, "service_id": server_id, "display_name": name,
        "tool_name": tool_name,
        "error": f"{tool_name} cannot run: {refusal}. Tell the person that an admin of the organization can "
                 f"review the {name} MCP server's tools in Manage › MCP servers.",
        "executed": False,
    }


def find_not_installed(result: Any) -> Optional[Dict[str, Any]]:
    """The not-installed answer in a tool result, wherever the call's envelope put it (top level, result, data)."""
    nested = [result.get("result"), result.get("data")] if isinstance(result, dict) else []
    for found in (result, *nested):
        if isinstance(found, dict) and found.get("not_installed") is True:
            return found
    return None


__all__ = ["GALLERY_PAGE", "gallery_page", "disabled_answer", "display_name", "find_not_installed", "first_review", "gallery", "gallery_server",
           "install", "install_reviewed", "not_installed_answer", "not_offered_answer", "person_entry_id", "remove", "review_problem",
           "sign_in_kind",
           "stored_tools", "takes_org_key", "with_key_state"]
