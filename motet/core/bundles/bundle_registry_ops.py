"""
Motet - Bundle Registry Operations for Deploys

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    What the deploy commands do to the bundle registries, one per owner (a
    tenant, or the platform): which registry a deploy publishes into
    (``_publisher``) and who may install a version (``_available_to``), the
    refusals before anything is built (another publisher's install under the
    name, a withdrawn version, a name another source owns), installing a
    published version for the owners its targeting names
    (``_install_published``: the tenants named, or the platform as a shared
    install that every known tenant follows unless it pinned another version
    or runs another publisher's), the install status and hosted flag, and the
    reads the API and admin tools list installs and history with.

    A follow-latest upgrade (the shared install's tenants,
    ``ensure_shared_installs``) never moves a tenant to a version whose
    skills reach more network, or run in a larger workspace size class,
    than the version it runs (``motet.core.bundles.exec_approval``): its
    admin installs that version from the install screen, which asks again.

    ``ensure_shared_installs`` runs on the platform before a tenant's seat is
    started or claimed, so a tenant the platform first hears of gets the
    platform's shared bundles. ``shared_installs_current`` is its question
    alone (is the tenant up to date?), two reads and no write, which a seat
    start asks first with a portal-aware client: the read of the tenant's
    Valkey may wait for it to wake.

Dependencies:
    - motet.core.bundles.bundle_registry: the registry records (packages,
      installs, history, shared generation)
    - motet.core.bundles.registry_views: which registries a process reads and
      a deploy installs into
    - motet.core.bundles.deploy_models: BundleDeployError, BundleTargeting
    - motet.core.distributed.tenant_keys: PLATFORM_TENANT_ID
    - motet.core.security.lockbox_uses: the organization's use records a changed server entry forgets

Usage:
    from motet.core.bundles.bundle_registry_ops import (
        _get_bundle_history, _list_all_bundles, ensure_shared_installs,
    )

    installed = ensure_shared_installs(redis_client, "acme")  # ["sales", ...]
    installs = _list_all_bundles(redis_client, tenant_id="acme")
    history = _get_bundle_history(redis_client, "sales", tenant_id="acme")

Notes:
    - A tenant holds one install per name; another publisher's package under
      it is refused before anything is built or stored.
    - The registry modules are imported where used, so importing this module
      stays cheap for the API and the seat code that call
      ``ensure_shared_installs``.
    - A version whose MCP server reads another entry, or another's
      (``auth.entry``, ``auth.from``), than the one an owner runs is
      installed for that owner only after the organization's use records of
      that server are forgotten (``forget_uses_on_entry_change``): an
      admin's switch for a server acting as each caller never becomes
      consent for one acting as the organization. A first install of a
      name (an owner's, a shared one) forgets every organization use
      record of that server first, so a record an uninstall left is never
      an answer for the new server. In a shared pass a tenant whose
      records cannot be forgotten is skipped and named
      (``uses_not_forgotten``), never the whole pass; at a seat start
      (``ensure_shared_installs``) the bundle waits for the next start,
      logged at warning with the tenant.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

import structlog

from motet.core.bundles.deploy_models import BundleDeployError, BundleTargeting, McpInstallReview
from motet.core.bundles.exec_approval import HOLDS, held_back_by

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Registry access: a registry per owner (motet.core.bundles.bundle_registry)
# ---------------------------------------------------------------------------

def _publisher(data: Any) -> str:
    """The registry a deploy publishes into or installs from: the data's ``publisher``, or the platform's.

    The API sets it: a product tenant's admin publishes into its own
    registry; the platform's names any publisher.
    """
    from motet.core.bundles.bundle_registry import normalize_owner

    return normalize_owner(getattr(data, "publisher", None))


def _available_to(publisher: str, targeting: Optional["BundleTargeting"], available_to: Iterable[str]) -> List[str]:
    """Who may install a published version: the tenants the targeting names and ``available_to``.

    ``*`` opens it to every tenant. A tenant's publish that names no one is
    private to the publisher; the platform's is open, as a shared install is.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    asked = [str(t or "").strip() for t in available_to if str(t or "").strip()]
    if registry.AVAILABLE_TO_ALL in asked:
        return [registry.AVAILABLE_TO_ALL]
    named = sorted({*views.tenant_ids_of(targeting), *(registry.normalize_owner(t) for t in asked)})
    if not named and publisher != PLATFORM_TENANT_ID:
        return [publisher]
    return named


def _refuse_other_publishers_installs(redis_client: Any, bundle_id: str, publisher: str, owners: Iterable[str]) -> None:
    """A tenant holds one install per name: refuse when one of ``owners`` runs another publisher's ``bundle_id``."""
    from motet.core.bundles import bundle_registry as registry

    held = {
        owner: install.publisher
        for owner in owners
        for install in [registry.get_install(redis_client, owner, bundle_id)]
        if install is not None and install.publisher != publisher
    }
    if held:
        who = ", ".join(f"{owner} runs {bundle_id} from {whom!r}" for owner, whom in held.items())
        raise BundleDeployError(
            f"Bundle '{bundle_id}' from '{publisher}' cannot be installed: {who}; uninstall it first",
            details={"bundle_id": bundle_id, "publisher": publisher, "held_by_other_publisher": held},
        )


def _refuse_withdrawn(redis_client: Any, bundle_id: str, bundle_version: str, publisher: str) -> None:
    """A version its publisher withdrew is not published or installed again."""
    from motet.core.bundles import bundle_registry as registry

    if registry.is_withdrawn(redis_client, publisher, bundle_id, bundle_version):
        entry = registry.withdrawn(redis_client, publisher, bundle_id).get(bundle_version) or {}
        raise BundleDeployError(
            f"Bundle '{bundle_id}' version '{entry.get('manifest_version') or bundle_version}' was withdrawn by "
            f"'{publisher}'" + (f": {entry['reason']}" if entry.get("reason") else ""),
            details={"bundle_id": bundle_id, "bundle_version": bundle_version, "publisher": publisher, **entry},
        )


def _selectors(targeting: Optional["BundleTargeting"]) -> Dict[str, Any]:
    """A targeting's worker selectors: what an install keeps of it."""
    if targeting is None:
        return {}
    return {k: v for k, v in targeting.model_dump().items() if k != "tenant_ids"}


def _fetch_artifact(
    redis_client: Any, bundle_id: str, bundle_version: str, owner: Optional[str] = None
) -> Optional[bytes]:
    """A package's bytes, checked against its record, from ``owner``'s registry or the first this process reads."""
    from motet.core.bundles import registry_views

    return registry_views.fetch_bytes(redis_client, bundle_id, bundle_version, owner)


def _install_published(
    redis_client: Any,
    motet_ctx: Any,
    *,
    bundle_id: str,
    bundle_version: str,
    targeting: Optional["BundleTargeting"],
    publisher: str,
    live_tenants: Optional[List[str]] = None,
    mcp_review: Optional[McpInstallReview] = None,
) -> Dict[str, Any]:
    """Install a published version of ``publisher``'s package for the owners its targeting names.

    Tenants named: each gets the version. None named by the platform: the
    platform gets a shared install, and every known tenant gets the
    version unless it pinned another or runs another publisher's under the
    name. None named by a tenant: the tenant itself. Returns ``owners``
    (now on this version), ``pinned`` (tenants that kept theirs),
    ``other_publisher`` (tenants that run another publisher's),
    ``namespace_taken`` (tenants that use its namespace for another
    publisher's bundles, or repeat one of its names) and, for tenants that
    kept theirs until their admin installs it from the install screen,
    ``network_widened`` (this version's skills, or a tools bundle's
    code, reach more network),
    ``size_raised`` (a larger workspace size class) and
    ``credentials_added`` (it sends a secret somewhere new):
    ``exec_approval.held_back_by``.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    named = views.tenant_ids_of(targeting)
    shared = not named and publisher == PLATFORM_TENANT_ID
    selectors = _selectors(targeting)
    asked_by = str(getattr(motet_ctx, "principal_id", "") or "")
    job = str(getattr(motet_ctx, "command_id", "") or "")
    from motet.core.bundles.namespaces import namespace_install_conflict

    owners: List[str] = []
    pinned: Dict[str, str] = {}
    other_publisher: Dict[str, str] = {}
    # Tenants a shared install skips: they use the bundle's namespace for another publisher's bundles.
    namespace_taken: Dict[str, str] = {}
    held_back: Dict[str, Dict[str, str]] = {hold: {} for hold in HOLDS}
    # Tenants a shared install skips: their organization's use records of the server could not be forgotten.
    uses_not_forgotten: Dict[str, str] = {}
    package_catalog: Optional[Dict[str, Any]] = None
    # A reviewed MCP server package is pinned: the publisher's next version waits for the next review.
    review = None if shared else mcp_review
    for owner in (views.install_owners(named) if shared or named else [publisher]):
        if package_catalog is None:
            found = registry.get_package(redis_client, publisher, bundle_id, bundle_version)
            package_catalog = dict(found.catalog or {}) if found is not None else {}
        forget_uses_on_entry_change(redis_client, owner, bundle_id, package_catalog)
        registry.install_package(
            redis_client, tenant_id=owner, publisher=publisher, name=bundle_id, bundle_version=bundle_version,
            targeting=selectors, shared=shared, installed_by=asked_by, deploy_job_id=job,
            follow=views.FOLLOW_LATEST if shared else ("pin" if review else None),
            instance=dict(review.instance) if review else None,
            tools_off=list(review.tools_off) if review else None,
        )
        owners.append(owner)
    if shared:
        # A pass over every tenant, the platform's own work: a sleeping tenant is skipped, never woken. Its
        # first seat start gives it the shared install (``ensure_shared_installs``, by the shared generation).
        from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant, sweeping

        with sweeping():
            for tenant in awake_only(views.known_tenants(redis_client, also=live_tenants or [])):
                try:
                    if bundle_id in registry.declined(redis_client, tenant):
                        continue
                    held = registry.get_install(redis_client, tenant, bundle_id)
                    if held is not None and held.publisher != publisher:
                        other_publisher[tenant] = held.publisher
                        continue
                    if package_catalog is None:
                        record = registry.get_package(redis_client, publisher, bundle_id, bundle_version)
                        package_catalog = dict(record.catalog or {}) if record is not None else {}
                    taken = namespace_install_conflict(redis_client, tenant, bundle_id=bundle_id, publisher=publisher,
                                                       catalog=package_catalog)
                    if taken:
                        namespace_taken[tenant] = taken
                        continue
                    if held is not None and held.follow != views.FOLLOW_LATEST and held.bundle_version != bundle_version:
                        pinned[tenant] = held.bundle_version
                        continue
                    hold = held_back_by(redis_client, tenant, bundle_id, package_catalog, publisher=publisher) if held else None
                    if held is not None and hold is not None:
                        held_back[hold][tenant] = held.bundle_version
                        continue
                    try:
                        forget_uses_on_entry_change(redis_client, tenant, bundle_id, package_catalog)
                    except Exception as exc:
                        if skipped_tenant(exc, what="shared_bundle_install", tenant_id=tenant):
                            continue
                        # One tenant's Valkey does not stop the pass: this tenant is skipped, and its next seat
                        # start installs the shared version (``ensure_shared_installs``, by the generation below).
                        uses_not_forgotten[tenant] = type(exc).__name__
                        logger.warning("shared_bundle_install_skipped_uses_not_forgotten", tenant_id=tenant,
                                       bundle_id=bundle_id, bundle_version=bundle_version, error=str(exc)[:200],
                                       error_type=type(exc).__name__)
                        continue
                    registry.install_package(
                        redis_client, tenant_id=tenant, publisher=publisher, name=bundle_id,
                        bundle_version=bundle_version, targeting=selectors, installed_by=asked_by, deploy_job_id=job,
                        follow=views.FOLLOW_LATEST,
                    )
                    owners.append(tenant)
                except Exception as exc:
                    if skipped_tenant(exc, what="shared_bundle_install", tenant_id=tenant):
                        continue
                    raise
    if shared:
        registry.bump_shared_generation(redis_client)
    if pinned or other_publisher or namespace_taken or uses_not_forgotten or any(held_back.values()):
        logger.info("publish_bundle_tenants_kept_their_version", bundle_id=bundle_id,
                    bundle_version=bundle_version, pinned=pinned, other_publisher=other_publisher,
                    namespace_taken=namespace_taken, uses_not_forgotten=uses_not_forgotten, **held_back)
    return {"owners": owners, "pinned": pinned, "shared": shared, "other_publisher": other_publisher,
            "namespace_taken": namespace_taken, "uses_not_forgotten": uses_not_forgotten, **held_back}


def forget_uses_on_entry_change(redis_client: Any, owner: str, bundle_id: str,
                                catalog: Optional[Dict[str, Any]]) -> int:
    """Before ``owner`` installs ``catalog``'s version of ``bundle_id``: when its MCP server reads another entry, or
    another's (``auth.entry`` or ``auth.from``), than the version the owner runs, forget the organization's use
    records of that server for the old entry and the new one, in every project. An admin's answer for a server that
    acted as each caller is no consent for one that acts as the organization, nor the reverse; an install by a
    person admin writes its own record afterwards (``deploy._organization_entry_uses``). Returns how many were
    forgotten. Raises when they cannot be forgotten, so the version is not installed over an answer it does not
    have.

    When the owner runs no version of ``bundle_id``, every organization use record of that server is forgotten,
    whatever its entry: such a record is a leftover of an earlier server of that name (an uninstall that could not
    forget it), never an answer for this one."""
    from motet.core.bundles.exec_approval import _installed, server_entry_from
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.security import lockbox_uses as uses
    from motet.core.security.lockbox import ORGANIZATION_PRINCIPAL

    if owner == PLATFORM_TENANT_ID:
        return 0
    install, held = _installed(redis_client, owner, bundle_id)
    if install is None:
        leftover = uses.forget_principal_consumer(owner, ORGANIZATION_PRINCIPAL, uses.mcp_consumer(bundle_id))
        if leftover:
            logger.warning("organization_uses_forgotten_before_first_install", tenant_id=owner, bundle_id=bundle_id,
                           forgotten=leftover)
        return leftover
    if held is None:
        return 0
    was, now = server_entry_from(held), server_entry_from(catalog)
    if was == now:
        return 0
    forgotten = 0
    for entry in sorted({was[0], now[0]} - {""}):
        forgotten += uses.forget(owner, entry, ORGANIZATION_PRINCIPAL, consumer=uses.mcp_consumer(bundle_id))
    logger.info("organization_uses_forgotten_for_entry_change", tenant_id=owner, bundle_id=bundle_id,
                was=str(was), now=str(now), forgotten=forgotten)
    return forgotten


def shared_installs_current(redis_client: Any, tenant_id: str) -> bool:
    """Whether ``tenant_id`` already has the platform's shared bundles as they stand now.

    Two reads and no write: the platform's shared generation and the
    generation the tenant was last brought up to. It is the answer nearly
    every seat start gets, and its second read is the first one a seat
    start makes of the tenant's own Valkey, which may be asleep; a caller
    on a worker's loop asks it with a portal-aware client, so the wait for
    that Valkey is not the loop's. The platform itself is always current.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    tenant = registry.normalize_owner(tenant_id)
    if tenant == PLATFORM_TENANT_ID:
        return True
    return bool(registry.shared_seen(redis_client, tenant) == registry.shared_generation(redis_client))


def ensure_shared_installs(redis_client: Any, tenant_id: str) -> List[str]:
    """Give ``tenant_id`` the platform's shared bundles it lacks or follows; returns the bundles installed.

    Runs on the platform before a tenant's seat is started or claimed, so
    a tenant the platform first hears of then has what every tenant has.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    from motet.core.bundles.namespaces import namespace_install_conflict

    tenant = registry.normalize_owner(tenant_id)
    if tenant == PLATFORM_TENANT_ID:
        return []
    # One read when nothing changed since this tenant was last brought up to date.
    generation = registry.shared_generation(redis_client)
    if registry.shared_seen(redis_client, tenant) == generation:
        return []
    installed: List[str] = []
    failed = False
    declined = set(registry.declined(redis_client, tenant))
    for shared in registry.list_installs(redis_client, PLATFORM_TENANT_ID):
        if not shared.shared or shared.name in declined:
            continue
        held = registry.get_install(redis_client, tenant, shared.name)
        if held is not None and (held.bundle_version == shared.bundle_version or held.follow != views.FOLLOW_LATEST
                                 or held.publisher != PLATFORM_TENANT_ID):
            continue
        record = registry.get_package(redis_client, PLATFORM_TENANT_ID, shared.name, shared.bundle_version)
        catalog = dict(record.catalog or {}) if record is not None else {}
        taken = namespace_install_conflict(redis_client, tenant, bundle_id=shared.name, publisher=PLATFORM_TENANT_ID,
                                           catalog=catalog)
        if taken:
            logger.info("shared_bundle_skipped_namespace_taken", tenant_id=tenant, bundle_id=shared.name, reason=taken)
            continue
        hold = held_back_by(redis_client, tenant, shared.name, catalog, publisher=PLATFORM_TENANT_ID) if held else None
        if held is not None and hold is not None:
            logger.info("shared_bundle_kept_for_approval", tenant_id=tenant, bundle_id=shared.name, reason=hold,
                        held_version=held.bundle_version, offered_version=shared.bundle_version)
            continue
        try:
            try:
                forget_uses_on_entry_change(redis_client, tenant, shared.name, catalog)
            except Exception as exc:
                # The seat starts without this shared bundle; the generation is not marked seen, so its next start
                # tries again.
                failed = True
                logger.warning("ensure_shared_install_skipped_uses_not_forgotten", tenant_id=tenant,
                               bundle_id=shared.name, bundle_version=shared.bundle_version, error=str(exc)[:200],
                               error_type=type(exc).__name__)
                continue
            registry.install_package(
                redis_client, tenant_id=tenant, publisher=PLATFORM_TENANT_ID, name=shared.name,
                bundle_version=shared.bundle_version, targeting=dict(shared.targeting),
                installed_by="service:" + tenant, follow=views.FOLLOW_LATEST,
            )
            installed.append(shared.name)
        except Exception as e:
            failed = True
            logger.error("ensure_shared_install_failed", tenant_id=tenant, bundle_id=shared.name,
                         bundle_version=shared.bundle_version, error=str(e), error_type=type(e).__name__,
                         exc_info=True)
    if not failed:
        registry.mark_shared_seen(redis_client, tenant, generation)
    if installed:
        logger.info("shared_bundles_installed", tenant_id=tenant, bundles=installed)
    return installed


def _installed_at(
    redis_client: Any, bundle_id: str, bundle_version: str, targeting: Optional["BundleTargeting"]
) -> bool:
    """Whether every owner the targeting names already runs ``bundle_version`` of ``bundle_id``."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views

    for owner in views.install_owners(views.tenant_ids_of(targeting)):
        held = registry.get_install(redis_client, owner, bundle_id)
        if held is None or held.bundle_version != bundle_version:
            return False
    return True


def _set_install_status(redis_client: Any, bundle_id: str, owners: List[str], status: str) -> None:
    from motet.core.bundles import bundle_registry as registry

    for owner in owners:
        registry.set_install_status(redis_client, owner, bundle_id, status)


def _get_registry_entry(
    redis_client: Any, bundle_id: str, tenant_id: Optional[str] = None, *, own: bool = False
) -> Optional[Dict[str, Any]]:
    """The install of ``bundle_id`` as ``tenant_id``, or this process, sees it (``registry_views.entry``).

    ``own`` raises an ``ASLEEP`` answer while ``tenant_id``'s Valkey sleeps, instead of None.
    """
    from motet.core.bundles import registry_views

    return registry_views.entry_for(redis_client, bundle_id, tenant_id, own=own)


def _validate_namespace_ownership(
    redis_client: Any,
    bundle_id: str,
    source_fingerprint: str,
    publisher: Optional[str] = None,
) -> None:
    """
    Ensure ``publisher`` publishes ``bundle_id`` from this source, or has not published it.
    Raises RuntimeError if it publishes the name from a different source.
    """
    from motet.core.bundles import registry_views

    stored_fp = registry_views.claimed_source(redis_client, publisher, bundle_id)
    if stored_fp and stored_fp != source_fingerprint:
        raise RuntimeError(
            f"Bundle namespace '{bundle_id}' is already claimed by a different repo/path. "
            "Contact an admin to transfer ownership."
        )


def _lookup_bundle_id_by_source(
    redis_client: Any, source_fingerprint: str, publisher: Optional[str] = None
) -> Optional[str]:
    """The bundle ``publisher`` publishes from ``source_fingerprint``, or None."""
    from motet.core.bundles import registry_views

    return registry_views.bundle_of_source(redis_client, publisher, source_fingerprint)


def _get_bundle_history(
    redis_client: Any, bundle_id: str, tenant_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """What happened to a bundle in the registries ``tenant_id``, or this process, sees (oldest first)."""
    from motet.core.bundles import registry_views

    return registry_views.history(redis_client, bundle_id, tenant_id)


def _list_all_bundles(redis_client: Any, tenant_id: Optional[str] = None, *, own: bool = False) -> List[Dict[str, Any]]:
    """The installs ``tenant_id``, or this process, sees, one entry per bundle.

    A seat reads its own tenant's registry; a process that serves every
    tenant reads them all. ``own`` raises an ``ASLEEP`` answer while
    ``tenant_id``'s Valkey sleeps, instead of leaving its installs out.
    """
    from motet.core.bundles import registry_views

    return registry_views.entries(redis_client, tenant_id, own=own)
