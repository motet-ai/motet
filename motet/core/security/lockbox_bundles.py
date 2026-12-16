"""
Motet - Lockbox consumers that are bundles: which installed bundle may use which entry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A bundle is a consumer of a person's lockbox entry
    (``bundle:{bundle_id}``, ``lockbox_uses.bundle_consumer``). Before the
    person is asked, the organization's install has to make the bundle one
    that may ask at all. This module is that rule, read from the version
    the organization runs. A bundle has one type, so it is one of two
    kinds of consumer:

    - A ``tools`` bundle, whose code receives the value. Its manifest
      names the entry exactly (``permissions.entries``), and it declares
      the hosts its code reaches (``config/exec.yaml`` ``network`` with
      ``hosts`` or ``none``), which its bundle seat's egress proxy
      enforces. A bundle that declares none, or ``open``, could send the
      value anywhere, so it reads no entry. An entry named as
      ``{entry, scopes_needed}`` carries the scopes the person's sign-in
      has to hold (the catalog's ``permissions.entry_scopes``).
    - A ``skills`` bundle, whose scripts never hold the value. One of its
      credentials names the entry (``config/exec.yaml`` ``credentials``,
      ``entry`` with ``from: person``), with the access level it declares
      (``read`` or ``write``). The workspace's egress proxy adds the value
      on the way to the hosts the entry's rules name.

    An organization's own service (an ``org_`` id) is used only by a bundle
    that organization published: another organization's service of the
    same id is another service. A remote MCP server's sign-in
    (``org_{server}``, a definition that names its ``mcp_server``) is used
    by no bundle: the token is meant for that server only, and a bundle
    that acts as a person there needs a service of its own. A skills credential for one holds only
    while the hosts and rules its version was published with are the
    service's now.

    ``asking_bundle`` answers one bundle and entry: the installed version,
    its kind, the hosts the value can go to and, for a skills bundle, its
    declared level; or why it may not ask. ``bundles_asking`` lists the
    installed bundles that may ask for each entry, for the person's
    Lockbox. Neither reads a use record: whether the person allowed the
    bundle is the Lockbox's own question.

Dependencies:
    - motet.core.bundles.seat_settings: an organization's install and its version's catalog
    - motet.core.bundles.bundle_registry: the organization's installs
    - motet.core.bundles.exec_approval: the hosts a tools bundle's code may reach, a skills bundle's credentials
    - motet_sdk.bundle_types / motet_sdk.permissions / motet_sdk.exec_config: the type, the ``entries`` area, a
      credential that names an entry

Usage:
    from motet.core.security.lockbox_bundles import AskingBundle, bundles_asking, asking_bundle

    found = asking_bundle(redis_client, "acme", "crm-tools", "github")
    found.refusal        # "" when it may ask the person, else why not
    found.version, found.publisher, found.hosts
    found.holds_value    # True for a tools bundle: only such a bundle is ever handed a value
    found.access         # "read" or "write" for a skills bundle: the level its installed version declares
    found.scopes_needed  # the scopes the installed version needs the person's sign-in to hold (either kind)
    bundles_asking(redis_client, "acme")              # {"github": [AskingBundle(...), ...]} that may ask

Notes:
    - The rule is checked where the value is served (the API) and where a
      skill workspace's entry is read (the Lockbox), from the installed
      version's catalog, never from what a seat says of itself.
    - A version published before a bundle named the entry carries no
      ``entries`` in its catalog and is refused until it is published again.
      One whose catalog carries no ``entry_scopes`` needs no scopes.
    - Only a tools bundle is given a value (``holds_value``): the route
      that serves one refuses every other kind.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Tuple

import structlog

logger = structlog.get_logger(__name__)

#: The two kinds of bundle that use a person's entry: a tools bundle's code, a skills bundle's scripts.
KIND_TOOLS = "tools"
KIND_SKILLS = "skills"


@dataclass(frozen=True)
class AskingBundle:
    """An installed bundle as a consumer of one entry: who it is, where the value can go, or why it may not ask."""

    bundle_id: str
    #: Why this bundle may not use the entry; "" when it may ask the person.
    refusal: str = ""
    version: str = ""
    publisher: str = ""
    #: The hosts the value can go to: the ones a tools bundle's code may reach (empty for ``none``), or the ones
    #: a skills bundle's credential sends the entry to.
    hosts: Tuple[str, ...] = ()
    #: ``tools`` or ``skills`` for an installed bundle of that type; "" when it is neither or not installed.
    kind: str = ""
    #: The access level a skills bundle's installed version declares for the entry; "" for a tools bundle.
    access: str = ""
    #: The scopes the installed version needs the person's sign-in for the entry to hold: a skills bundle's
    #: credential's ``scopes_needed``, or a tools bundle's ``permissions.entries`` mapping's.
    scopes_needed: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.refusal

    @property
    def holds_value(self) -> bool:
        """Whether the bundle's code receives the value: a tools bundle's does, a skills bundle's scripts never do."""
        return self.kind == KIND_TOOLS

    @property
    def skills(self) -> bool:
        """Whether this is a skills bundle: the workspace's proxy adds the entry, at the level in force."""
        return self.kind == KIND_SKILLS


def _named_entries(catalog: Mapping[str, Any]) -> Tuple[str, ...]:
    from motet_sdk.permissions import ENTRIES_AREA

    declared = catalog.get("permissions")
    raw = declared.get(ENTRIES_AREA) if isinstance(declared, Mapping) else None
    return tuple(str(e) for e in raw) if isinstance(raw, (list, tuple)) else ()


def _named_scopes(catalog: Mapping[str, Any], entry: str) -> Tuple[str, ...]:
    """The scopes a tools version's manifest names for ``entry`` (``permissions.entry_scopes``); () for none."""
    from motet_sdk.permissions import ENTRY_SCOPES_KEY

    declared = catalog.get("permissions")
    raw = declared.get(ENTRY_SCOPES_KEY) if isinstance(declared, Mapping) else None
    scopes = raw.get(entry) if isinstance(raw, Mapping) else None
    return tuple(str(s) for s in scopes) if isinstance(scopes, (list, tuple)) else ()


def _entry_credentials(bundle_id: str, catalog: Mapping[str, Any]) -> Tuple[Any, ...]:
    """A skills version's credentials that name a person's entry; () for a catalog whose credentials do not read."""
    from motet_sdk.exec_config import EntryCredential

    from motet.core.bundles.exec_approval import version_credentials

    try:
        credentials = version_credentials(catalog)
    except ValueError as exc:
        # A catalog this release cannot read gives the bundle nothing: no entry is used on a guess.
        logger.warning("lockbox_bundle_credentials_unreadable", bundle_id=bundle_id, error=str(exc))
        return ()
    return tuple(c for c in credentials if isinstance(c, EntryCredential))


def _asked_entries(bundle_id: str, catalog: Mapping[str, Any]) -> Tuple[str, ...]:
    """The entries an installed version asks for: a skills bundle's credentials', a tools bundle's manifest's."""
    from motet_sdk.bundle_types import TYPE_SKILLS, declared_type

    if declared_type(catalog) == TYPE_SKILLS:
        return tuple(c.entry for c in _entry_credentials(bundle_id, catalog))
    return _named_entries(catalog)


def _organization_refusal(bundle_id: str, entry: str, tenant_id: str, publisher: str) -> str:
    """Why ``bundle_id`` may not use the organization's own service ``entry`` in ``tenant_id``: one published by
    another organization names that organization's service, which is never this one's (an id of the same name
    here is another service). "" for a platform service, or for one the bundle's own organization published."""
    from .lockbox_services import is_organization_id

    if not is_organization_id(entry) or publisher == tenant_id:
        return ""
    return (f"{entry} is an organization's own service, and {bundle_id} was published by "
            f"{publisher or 'another organization'}, not by {tenant_id}")


def _server_sign_in_refusal(bundle_id: str, entry: str, tenant_id: str) -> str:
    """Why ``bundle_id`` may not use ``entry``: it is a remote MCP server's sign-in (the organization's definition
    names its ``mcp_server``), whose token is meant for that server only. "" for any other service."""
    from .lockbox_services import is_organization_id, service_definition

    if not is_organization_id(entry):
        return ""
    found = service_definition(entry, tenant_id)
    if found is None or not found.mcp_server:
        return ""
    return (f"{entry} is the sign-in of the MCP server {found.mcp_server} and is used by that server only; "
            f"{bundle_id} needs a service of its own")


def _skills_part_refusal(bundle_id: str, entry: str, tenant_id: str, named: Any) -> str:
    """Why a skills bundle's credential for the organization's own service ``entry`` is not used: the hosts and
    header it was published with are not the service's now (its admin changed where it goes since). "" when they
    are, and for a platform service, whose part a version keeps from its release."""
    from .lockbox_services import is_organization_id, proxy_part

    if not is_organization_id(entry):
        return ""
    current = proxy_part(entry, tenant_id)
    published = getattr(named, "part", None)

    def where(part: Any) -> Dict[str, Any]:
        # What a part says in words is not where it sends anything (a version records none).
        return {key: value for key, value in part.as_dict().items() if key != "reaches"}

    if current is None or published is None or where(current) != where(published):
        return (f"the installed version of {bundle_id} was published for where {entry} sent a credential then; "
                "the organization changed that since, so publish the bundle again")
    return ""


def _judge(bundle_id: str, entry: str, install: Any, catalog: Any, tenant_id: str = "") -> AskingBundle:
    from motet_sdk.bundle_types import TYPE_SKILLS, TYPE_TOOLS, declared_type
    from motet_sdk.exec_config import NETWORK_OPEN

    from motet.core.bundles.exec_approval import version_code_network

    if install is None:
        return AskingBundle(bundle_id, refusal=f"the bundle {bundle_id} is not installed in this organization")
    version, publisher = str(install.bundle_version or ""), str(install.publisher or "")
    if catalog is None:
        return AskingBundle(bundle_id, version=version, publisher=publisher,
                             refusal=f"the installed version of {bundle_id} has no catalog to read its manifest from")
    elsewhere = (_organization_refusal(bundle_id, entry, tenant_id, publisher)
                 or _server_sign_in_refusal(bundle_id, entry, tenant_id))
    if elsewhere:
        return AskingBundle(bundle_id, version=version, publisher=publisher, refusal=elsewhere)
    if declared_type(catalog) == TYPE_SKILLS:
        return _judge_skills(bundle_id, entry, version, publisher, catalog, tenant_id)
    if declared_type(catalog) != TYPE_TOOLS:
        return AskingBundle(bundle_id, version=version, publisher=publisher,
                             refusal=f"{bundle_id} is not a tools bundle: it has no code that reads an entry")
    if entry not in _named_entries(catalog):
        return AskingBundle(bundle_id, version=version, publisher=publisher, kind=KIND_TOOLS,
                             refusal=f"the installed version of {bundle_id} does not name the entry {entry} under "
                                     "permissions.entries in its manifest")
    network = version_code_network(catalog)
    if network is None or network.mode == NETWORK_OPEN:
        return AskingBundle(bundle_id, version=version, publisher=publisher, kind=KIND_TOOLS,
                             refusal=f"the installed version of {bundle_id} does not declare the hosts its code reaches "
                                     "(network in config/exec.yaml), so it is given no entry")
    return AskingBundle(bundle_id, version=version, publisher=publisher, hosts=tuple(network.hosts), kind=KIND_TOOLS,
                        scopes_needed=_named_scopes(catalog, entry))


def _judge_skills(bundle_id: str, entry: str, version: str, publisher: str, catalog: Mapping[str, Any],
                  tenant_id: str = "") -> AskingBundle:
    """A skills bundle as a consumer of ``entry``: the credential of its installed version that names it."""
    named = next((c for c in _entry_credentials(bundle_id, catalog) if c.entry == entry), None)
    if named is None:
        return AskingBundle(bundle_id, version=version, publisher=publisher, kind=KIND_SKILLS,
                             refusal=f"the installed version of {bundle_id} names no credential for the entry {entry} "
                                     "(credentials in config/exec.yaml)")
    moved = _skills_part_refusal(bundle_id, entry, tenant_id, named)
    if moved:
        return AskingBundle(bundle_id, version=version, publisher=publisher, kind=KIND_SKILLS, refusal=moved)
    return AskingBundle(bundle_id, version=version, publisher=publisher, hosts=tuple(named.rule_hosts),
                         kind=KIND_SKILLS, access=str(named.access), scopes_needed=tuple(named.scopes_needed))


def asking_bundle(redis_client: Any, tenant_id: str, bundle_id: str, entry: str) -> AskingBundle:
    """``bundle_id`` as a consumer of ``entry`` in ``tenant_id``: its installed version, its kind, the hosts and,
    for a skills bundle, its declared level; or the refusal."""
    from motet.core.bundles.seat_settings import installed_catalog

    bundle = (bundle_id or "").strip().lower()
    if not bundle:
        return AskingBundle("", refusal="no bundle was named")
    install, catalog = installed_catalog(redis_client, tenant_id, bundle)
    return _judge(bundle, entry, install, catalog, tenant_id)


def bundles_asking(redis_client: Any, tenant_id: str) -> Dict[str, List[AskingBundle]]:
    """The bundles installed in ``tenant_id`` that may ask a person for an entry: ``{entry: [bundle, ...]}``,
    each list by bundle id. A tools bundle that names an entry and may not read it (no declared hosts) is left out."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.seat_settings import installed_catalog

    asking: Dict[str, List[AskingBundle]] = {}
    for install in registry.list_installs(redis_client, tenant_id):
        _install, catalog = installed_catalog(redis_client, tenant_id, install.name)
        for entry in (_asked_entries(install.name, catalog) if catalog is not None else ()):
            found = _judge(install.name, entry, install, catalog, tenant_id)
            if found.ok:
                asking.setdefault(entry, []).append(found)
            else:
                logger.info("lockbox_bundle_not_asking", bundle_id=install.name, entry=entry, tenant_id=tenant_id,
                            reason=found.refusal)
    return {entry: sorted(found, key=lambda b: b.bundle_id) for entry, found in asking.items()}


__all__ = ["KIND_SKILLS", "KIND_TOOLS", "AskingBundle", "bundles_asking", "asking_bundle"]
