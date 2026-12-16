"""
Motet - What an install of a bundle runs with, as its admin approved it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A skills bundle's ``config/exec.yaml`` declares what its skill scripts
    may reach (``network``, read by ``motet_sdk.exec_config``), and publish
    records it in the version's catalog (``exec.network``). An install
    names one version; the tenant admin approved that version's policy on
    the install screen. The policy an install runs is therefore its
    version's: the declared one, else ``open`` when the installing tenant
    published the bundle and ``none`` when another publisher did.

    This is the one place the install screen, the follow-latest upgrade,
    a skill's activation and the workspace read it:

    - ``version_network``: a version's policy for one tenant (None for a
      bundle that is not of type ``skills``);
    - ``installed_network``: the policy of the version a tenant runs;
    - ``skill_network``: one skill's, for its activation and its workspace
      (a server's own ``.agents/skills`` skill reaches the internet);
    - ``network_view`` / ``version_network_view``: the policy as the API
      and a tool answer show it; the version's view also says whose reach
      it is (``subject``: ``skills`` or ``code``).

    A ``tools`` bundle may declare the hosts its code reaches the same way
    (``network`` with ``hosts`` or ``none``); its bundle seat's egress proxy
    holds the bundle process to them. ``version_code_network`` is that
    declaration (None when the version declares none: its code reaches any
    public host), the version's view shows it with ``subject`` ``code``, and a
    follow-latest upgrade to a version that reaches more than the list the
    installed one declares waits for the admin.

    A version's credentialed upstreams (``exec.credentials``) are approved
    the same way: ``version_credentials``, ``installed_credentials`` and
    ``skill_credentials`` (a server's own skill has none). The network view
    carries them (``credentials``, each with its ``text``), so the install
    screen and the activation card show what each sends where.

    A credential is the bundle's own secret (``UpstreamCredential``) or
    names each person's Lockbox entry (``EntryCredential``), which the
    catalog records expanded. A version's view shows such a credential
    with its service's ``title`` and ``adds_hosts``, the hosts it adds to
    the skill's own list, for the install screen's line. A skill's policy is its version's own host
    list and the hosts of each credential that names an entry
    (``version_network``); ``version_own_network`` is the list without
    them, which a follow-latest upgrade compares, so a version that adds
    such a credential waits as a credential change, not a network one.

    A version's minimum workspace size class (``resources.min_size``;
    ``small`` when it names none) is approved the same way:
    ``version_size_class`` and ``version_size_class_view`` for the install
    screen. What a tenant's skill workspaces of that bundle run in is its
    install's class (``installed_size_class``: the organization's choice
    at or above the minimum, the class the Seats view shows,
    ``seat_settings.installed_seat_size``), so a
    version that raises its minimum above the class an install runs in
    waits for the admin.

Dependencies:
    - motet_sdk.exec_config: NetworkPolicy, declared policy, the install default, both kinds of credential
    - motet_sdk.bundle_types: a catalog's declared type
    - motet.core.bundles.seat_settings: a tenant's install, its version's catalog and the class it runs in

Usage:
    from motet.core.bundles.exec_approval import installed_network, network_view, version_network

    policy = version_network(catalog, publisher="platform", tenant="acme")   # NetworkPolicy, or None
    policy = installed_network(redis_client, "acme", "deepl-skills")         # the version acme runs
    policy = skill_network("acme", registered_skill)                          # its bundle's, or open
    network_view(policy)   # {"mode": "hosts", "hosts": ["api.deepl.com"], "text": "only api.deepl.com", "credentials": []}
    version_code_network(tools_catalog)                                       # NetworkPolicy, or None for none declared
    skill_credentials("acme", registered_skill)                               # (UpstreamCredential(...), EntryCredential(...))
    held_back_by(redis_client, "acme", "deepl-skills", catalog, publisher="platform")   # "credentials_added" or None

Notes:
    - A version whose policy widens the one a tenant runs, whose size class
      is larger, or that adds or changes a credential is not installed for
      that tenant by a follow-latest upgrade (``held_back_by``, read by
      ``motet.core.bundles.bundle_registry_ops``); its admin installs it
      from the install screen, which shows the change. For a credential
      that names an entry, a change is another entry, a new rule, host or
      ``read`` matcher, or a move from ``read`` to ``write``.
    - A bundle the tenant does not run reaches nothing (``none``).
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple

from motet_sdk.bundle_types import TYPE_SKILLS, TYPE_TOOLS, declared_type
from motet_sdk.exec_config import (
    CREDENTIALS_KEY, DEFAULT_SKILL_SIZE_CLASS, NETWORK_KEY, WORKSPACE_SIZE_CLASSES, Credential, EntryCredential,
    NetworkPolicy, adds_credentials, credentialed_network, credentials_from_list, install_network, raises_size_class,
)

# Why a follow-latest upgrade is held for the tenant admin (``held_back_by``).
NETWORK_WIDENED = "network_widened"
SIZE_RAISED = "size_raised"
CREDENTIALS_ADDED = "credentials_added"
#: An MCP server's version changes whose Lockbox entry it reads (``auth.from``: each person's, or the organization's).
ENTRY_FROM_CHANGED = "entry_from_changed"
HOLDS: Tuple[str, ...] = (NETWORK_WIDENED, SIZE_RAISED, CREDENTIALS_ADDED, ENTRY_FROM_CHANGED)


def server_entry_from(catalog: Optional[Mapping[str, Any]]) -> Tuple[str, Any]:
    """An MCP server version's (``auth.entry``, ``auth.from``) as its catalog states them; ("", None) for none."""
    server = (catalog or {}).get("server") if isinstance(catalog, Mapping) else None
    auth = server.get("auth") if isinstance(server, Mapping) else None
    if not isinstance(auth, Mapping):
        return "", None
    whose = auth.get("from")
    return str(auth.get("entry") or ""), sorted(str(v) for v in whose) if isinstance(whose, list) else whose


def _exec_meta(catalog: Mapping[str, Any]) -> Mapping[str, Any]:
    exec_meta = catalog.get("exec")
    return exec_meta if isinstance(exec_meta, Mapping) else {}


def _installed(redis_client: Any, tenant_id: str, bundle_id: str) -> Tuple[Any, Optional[Dict[str, Any]]]:
    """(the tenant's install of ``bundle_id`` or None, its version's catalog or None): ``seat_settings.installed_catalog``."""
    from motet.core.bundles.seat_settings import installed_catalog

    return installed_catalog(redis_client, tenant_id, bundle_id)


def _registry_client(redis_client: Any) -> Any:
    if redis_client is not None:
        return redis_client
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client()


def _from_bundle(skill: Any) -> bool:
    """Whether ``skill`` comes from a bundle install (a server's own ``.agents/skills`` skill does not)."""
    return getattr(skill, "source", "") == "bundle" and bool(getattr(skill, "bundle_id", ""))


def version_own_network(catalog: Mapping[str, Any], *, publisher: str, tenant: str) -> Optional[NetworkPolicy]:
    """What a version's skills reach for ``tenant`` by its own ``network``, without the hosts a credential adds.

    The declared policy, else the install default; None for a bundle that
    is not of type ``skills``. A host list may be empty: the version's
    credentials supply every host it reaches.
    """
    if declared_type(catalog) != TYPE_SKILLS:
        return None
    raw = _exec_meta(catalog).get(NETWORK_KEY)
    declared = NetworkPolicy.from_dict(raw, allow_empty=True) if raw is not None else None
    return install_network(declared, own=bool(publisher) and publisher == tenant)


def version_network(catalog: Mapping[str, Any], *, publisher: str, tenant: str) -> Optional[NetworkPolicy]:
    """The network a version's skills run with for ``tenant``; None for a bundle that is not of type ``skills``.

    Its own policy and, for a host list, the hosts of each credential that
    names a person's entry.
    """
    own = version_own_network(catalog, publisher=publisher, tenant=tenant)
    return credentialed_network(own, version_credentials(catalog)) if own is not None else None


def version_code_network(catalog: Mapping[str, Any]) -> Optional[NetworkPolicy]:
    """The hosts a ``tools`` bundle's code may reach, as the version declares them.

    None when it declares none (its code reaches any public host, as
    ``open`` does) and for a bundle of another type.
    """
    if declared_type(catalog) != TYPE_TOOLS:
        return None
    raw = _exec_meta(catalog).get(NETWORK_KEY)
    return NetworkPolicy.from_dict(raw) if raw is not None else None


def installed_network(redis_client: Any, tenant_id: str, bundle_id: str) -> NetworkPolicy:
    """The network the skills of the version of ``bundle_id`` that ``tenant_id`` runs may reach."""
    from motet.core.bundles import bundle_registry as registry

    install, catalog = _installed(redis_client, tenant_id, bundle_id)
    if install is None or catalog is None:
        return NetworkPolicy.none()
    policy = version_network(catalog, publisher=install.publisher, tenant=registry.normalize_owner(tenant_id))
    return policy if policy is not None else NetworkPolicy.none()


def skill_network(tenant_id: str, skill: Any, redis_client: Any = None) -> NetworkPolicy:
    """What a skill's scripts may reach: its bundle install's; a server's own skill (``.agents/skills``) is ``open``."""
    if not _from_bundle(skill):
        return NetworkPolicy.open()
    return installed_network(_registry_client(redis_client), tenant_id, skill.bundle_id)


def version_credentials(catalog: Mapping[str, Any]) -> Tuple[Credential, ...]:
    """The credentials a version's skills use, of both kinds; () for a bundle that is not of type ``skills``."""
    if declared_type(catalog) != TYPE_SKILLS:
        return ()
    return credentials_from_list(_exec_meta(catalog).get(CREDENTIALS_KEY))


def installed_credentials(redis_client: Any, tenant_id: str, bundle_id: str) -> Tuple[Credential, ...]:
    """The credentials of the version of ``bundle_id`` that ``tenant_id`` runs; () when it runs none."""
    _install, catalog = _installed(redis_client, tenant_id, bundle_id)
    return version_credentials(catalog) if catalog is not None else ()


def skill_credentials(tenant_id: str, skill: Any, redis_client: Any = None) -> Tuple[Credential, ...]:
    """A skill's credentials: its bundle install's; a server's own skill has none."""
    if not _from_bundle(skill):
        return ()
    return installed_credentials(_registry_client(redis_client), tenant_id, skill.bundle_id)


# Whose reach a network view describes: a skills bundle's scripts, or a tools bundle's code.
SUBJECT_SKILLS = "skills"
SUBJECT_CODE = "code"


def network_view(policy: NetworkPolicy, credentials: Tuple[Credential, ...] = (), *,
                 own: Optional[NetworkPolicy] = None) -> Dict[str, Any]:
    """``{"mode", "hosts", "text", "credentials"}``, as the API and tool answers show a policy and its credentials.

    Each credential is its ``summary`` and its ``text``: all of a bundle
    secret's upstream; whose entry, the level and the hosts of one that
    names an entry, with its service's ``title`` and, when the skill's
    ``own`` policy is given, the hosts it adds to it (``adds_hosts``).
    """
    return {**policy.as_dict(), "text": policy.describe(),
            "credentials": [_credential_view(credential, own) for credential in credentials]}


def _credential_view(credential: Credential, own: Optional[NetworkPolicy]) -> Dict[str, Any]:
    row = {**credential.summary(), "text": credential.describe()}
    if isinstance(credential, EntryCredential):
        row["title"] = _entry_title(credential.entry)
        if own is not None:
            row["adds_hosts"] = list(credential.added_hosts(own))
    return row


def permissions_view(permissions: Mapping[str, Any], tenant: Optional[str]) -> Dict[str, Any]:
    """A version's ``permissions`` as the install screen reads them: the catalog's block, with ``entry_titles``
    (each Lockbox entry it names, by id, to its service's title for ``tenant``) when it names any."""
    from motet.core.security.lockbox_services import service_definition

    view = dict(permissions or {})
    entries = [str(entry) for entry in view.get("entries") or [] if str(entry).strip()]
    if entries:
        titles = {}
        for entry in entries:
            found = service_definition(entry, tenant or None)
            titles[entry] = found.title if found is not None else entry
        view["entry_titles"] = titles
    return view


def _entry_title(entry: str) -> str:
    """A Lockbox service as people read it ("GitHub"); its id when it has no definition. A bundle's credential is
    published for any organization, so it names a platform service (``lockbox_services`` with no organization)."""
    from motet.core.security.lockbox_services import service_definition

    found = service_definition(entry, None)
    return found.title if found is not None else entry


def version_network_view(catalog: Mapping[str, Any], *, publisher: str, tenant: str) -> Optional[Dict[str, Any]]:
    """``network_view`` of what a version reaches for ``tenant``, with whose reach it is (``subject``).

    A skills bundle's policy and credentials (``skills``); a tools bundle's
    declared hosts (``code``); None for a tools bundle that declares none
    and for any other type.
    """
    policy = version_network(catalog, publisher=publisher, tenant=tenant)
    if policy is not None:
        own = version_own_network(catalog, publisher=publisher, tenant=tenant)
        return {**network_view(policy, version_credentials(catalog), own=own), "subject": SUBJECT_SKILLS}
    code = version_code_network(catalog)
    return {**network_view(code), "subject": SUBJECT_CODE} if code is not None else None


def version_size_class(catalog: Mapping[str, Any]) -> Optional[str]:
    """The smallest workspace size class a version's skills run in (its ``resources.min_size``, ``small`` for none); None for a bundle that is not of type ``skills``."""
    if declared_type(catalog) != TYPE_SKILLS:
        return None
    from motet.core.bundles.seat_settings import min_size

    declared = min_size(catalog)
    return declared if declared in WORKSPACE_SIZE_CLASSES else DEFAULT_SKILL_SIZE_CLASS


def installed_size_class(redis_client: Any, tenant_id: str, bundle_id: str) -> str:
    """The workspace size class the skills of the version of ``bundle_id`` that ``tenant_id`` runs get: the class
    the Seats view shows (``seat_settings.installed_seat_size``), ``small`` for none or another type."""
    from motet.core.bundles.seat_settings import installed_seat_size

    return installed_seat_size(redis_client, tenant_id, bundle_id, of_type=TYPE_SKILLS) or DEFAULT_SKILL_SIZE_CLASS


def version_size_class_view(catalog: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """A version's workspace size for the install screen: ``{"size_class", "text"}``; None for a bundle not of type ``skills``."""
    from motet.core.distributed.seats.roles import workspace_class_size

    size_class = version_size_class(catalog)
    if size_class is None:
        return None
    return {"size_class": size_class, "text": workspace_class_size(size_class).describe()}


def held_back_by(redis_client: Any, tenant: str, bundle_id: str, catalog: Dict[str, Any], *,
                 publisher: str) -> Optional[str]:
    """Why a follow-latest upgrade of ``tenant`` to ``catalog``'s version waits for its admin (one of ``HOLDS``), or None.

    The version's skills reach more network, run in a larger size class, or
    send a credential somewhere, or let one do something, that the version
    the tenant runs does not; or its MCP server reads another Lockbox entry,
    or another's (``auth.from``), than the version the tenant runs. The network compared is each version's own
    (``version_own_network``): the hosts a credential adds are that
    credential's change. A tools bundle's version waits when its code
    reaches more than the list the version the tenant runs declares.
    """
    from motet.core.bundles import bundle_registry as registry

    # A version whose server reads another entry, or another's (a person's, the organization's), waits for the
    # admin: an install is the admin's consent to what the server reads, and a follow-latest upgrade is not one.
    installed_now, held_now = _installed(redis_client, tenant, bundle_id)
    if installed_now is not None and held_now is not None and server_entry_from(held_now) != server_entry_from(catalog):
        return ENTRY_FROM_CHANGED
    if declared_type(catalog) == TYPE_TOOLS:
        return _code_network_hold(redis_client, tenant, bundle_id, catalog)
    offered = version_own_network(catalog, publisher=publisher, tenant=tenant)
    if offered is None:
        return None
    install, held = _installed(redis_client, tenant, bundle_id)
    held_network = (version_own_network(held, publisher=install.publisher, tenant=registry.normalize_owner(tenant))
                    if install is not None and held is not None else None)
    if offered.widens(held_network or NetworkPolicy.none()):
        return NETWORK_WIDENED
    # The new minimum against the class the install runs in (its choice, or the held version's minimum).
    if raises_size_class(version_size_class(catalog) or DEFAULT_SKILL_SIZE_CLASS,
                         installed_size_class(redis_client, tenant, bundle_id) if install is not None
                         else DEFAULT_SKILL_SIZE_CLASS):
        return SIZE_RAISED
    if adds_credentials(version_credentials(catalog), version_credentials(held) if held is not None else ()):
        return CREDENTIALS_ADDED
    return None


def _code_network_hold(redis_client: Any, tenant: str, bundle_id: str, catalog: Mapping[str, Any]) -> Optional[str]:
    """``NETWORK_WIDENED`` when a tools bundle's version reaches more than the list the installed one declares.

    A version that declares no list reaches any public host. An install
    whose version declares none approved that, so nothing widens it.
    """
    install, held = _installed(redis_client, tenant, bundle_id)
    approved = version_code_network(held) if install is not None and held is not None else None
    if approved is None:
        return None
    offered = version_code_network(catalog) or NetworkPolicy.open()
    return NETWORK_WIDENED if offered.widens(approved) else None


__all__ = [
    "CREDENTIALS_ADDED", "HOLDS", "NETWORK_WIDENED", "SIZE_RAISED", "SUBJECT_CODE",
    "SUBJECT_SKILLS", "held_back_by", "installed_credentials", "installed_network",
    "installed_size_class", "network_view", "skill_credentials", "skill_network", "version_code_network",
    "version_credentials", "version_network", "version_network_view", "version_own_network", "version_size_class",
    "version_size_class_view",
]
