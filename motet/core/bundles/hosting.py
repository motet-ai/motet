"""
Motet - Bundle Hosting

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Where a bundle's code runs. A bundle with code (it ships command or
    tool modules, or declares ``config/exec.yaml``
    ``worker_requirements_path``; its catalog's ``hosted``,
    ``catalog_is_hosted``) is hosted: its command and tool code runs only
    on its bundle seat, which serves the component ``bundle:<id>`` and
    nothing else. Standard workers load the rest of it (config, agents,
    skills, workflows) and register its commands and
    tools from the descriptors its describe stored at publish, so discovery
    and dispatch see them everywhere.

    Only a ``tools`` bundle has commands and tools. A call's bundle is
    the installed bundle that serves its name (``bundle_of_call``, a
    lookup in the tenant's installed catalog,
    ``motet.core.bundles.bundle_names``), and with it the call's
    component (``motet.core.workers.components.component_of``): each
    command a bundle serves, each ``core.tool_execution`` of a tool it
    serves and each ``core.event_handler_invoke`` of its handlers. A name
    no installed bundle serves (``core.*``, ``mcp.<server>.<tool>``) is
    the runtime's.

    A worker never imports a bundle's code. A bundle's own seat runs it in
    the bundle process (the ``seat`` load mode); every other worker loads
    the rest of the bundle and holds proxies for its commands and tools
    (``declarative``).

Dependencies:
    - motet.core.bundles.bundle_names: which installed bundle serves a name
    - motet_sdk.bundle_runtimes: the runtime a hosted version names, and the default

Usage:
    from motet.core.bundles.hosting import bundle_of_call
    bundle_of_call("sales.forecast", None)   # "sales-tools": the installed bundle that serves it
    worker_bundle_id()   # this process's bundle when it is a bundle worker (MOTET_WORKER_BUNDLE_ID)
    bundle_load_mode("sales")   # "seat" on the bundle's own seat, else "declarative"
    version_runtime(catalog)    # "python3.14": the runtime a hosted version's bundle process runs on
    version_process(catalog)    # {"sdk_version": "0.9.0", "interface_version": 1}: what that process speaks
    raise BundleLoadFailedError("sales.lookup", "sales", "v1", "bundle_1", "TypeError: ...")

Notes:
    - ``bundle_packages_disk_name`` names the squashfs of a pinned worker
      image's /opt/bundle. A Firecracker bundle seat knows the one it was
      started on (``MOTET_BUNDLE_PACKAGES_DISK``) and refuses to load a
      version pinned to another (``packages_disk_refusal``).
    - ``BundleLoadFailedError`` is what a worker answers for a bundle's
      command or tool when its load of that bundle failed
      (``bundle_reload.load_failure_error``); its message carries
      ``BUNDLE_LOAD_FAILED`` and the load's reason, never the worker id.
    - A bundle id is a slug (``[a-z0-9][a-z0-9_-]*``); the manifest's name
      rule is stricter.
    - ``version_runtime`` reads the catalog's ``exec.runtime``, which publish
      records for every ``tools`` bundle; the package listing and the deploy
      API show it per version as ``runtime``.
    - ``version_process`` reads the catalog's ``bundle_process`` (the SDK and
      protocol describe answered at publish, for a Python and a Node runtime
      alike) as ``sdk_version`` and ``interface_version``, shown beside
      ``runtime``. A value the catalog does not record is None, never a
      default: a bundle without code, a version published before describe
      reported it.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Optional

from motet_sdk.bundle_types import RESERVED_NAMESPACES


ENV_WORKER_BUNDLE = "MOTET_WORKER_BUNDLE_ID"
# The packages disk a Firecracker bundle seat was started on (its wake payload's ``bundle_disk``).
ENV_PACKAGES_DISK = "MOTET_BUNDLE_PACKAGES_DISK"
EVENT_HANDLER_COMMAND = "core.event_handler_invoke"
TOOL_EXECUTION_COMMAND = "core.tool_execution"
# Catalog key for the command and tool descriptors a bundle worker reported.
HOSTED_DESCRIPTORS_KEY = "hosted_descriptors"
LOAD_SEAT = "seat"
LOAD_DECLARATIVE = "declarative"
_BUNDLE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# The words a BundleLoadFailedError's message carries, also after it crossed a worker boundary as text.
BUNDLE_LOAD_FAILED = "failed to load, so"


class BundleLoadFailedError(RuntimeError):
    """A bundle's command or tool cannot run on this worker: its load of the bundle failed, with that reason."""

    def __init__(self, name: str, bundle_id: str, bundle_version: str, worker_id: str, reason: str) -> None:
        self.name = name
        self.bundle_id = bundle_id
        self.bundle_version = bundle_version
        self.worker_id = worker_id
        self.reason = reason
        version = f" version {bundle_version[:12]}" if bundle_version else ""
        # The worker id stays out of the message, which a client may see; it is logged with the error.
        super().__init__(f"bundle '{bundle_id}'{version} {BUNDLE_LOAD_FAILED} {name} cannot run: "
                         f"{reason or 'no reason recorded'}")


def catalog_is_hosted(catalog: Optional[Dict[str, Any]]) -> bool:
    """Whether a version's catalog is a ``tools`` bundle's: its code runs in its own bundle process on its seat.

    Lint refuses commands or tools in a bundle of any other type.
    """
    from motet_sdk.bundle_types import TYPE_TOOLS, declared_type

    return declared_type(catalog) == TYPE_TOOLS


def version_runtime(catalog: Optional[Dict[str, Any]]) -> Optional[str]:
    """The runtime a version's bundle process runs on (``exec.runtime``); None for a bundle that is not hosted.

    A hosted version whose catalog records none runs on ``DEFAULT_RUNTIME``.
    """
    from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, RUNTIME_KEY

    if not catalog_is_hosted(catalog):
        return None
    return str(((catalog or {}).get("exec") or {}).get(RUNTIME_KEY) or DEFAULT_RUNTIME)


def version_process(catalog: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The SDK version and bundle interface version a hosted version's bundle process speaks.

    Read from the catalog's ``bundle_process`` (``sdk.version`` and
    ``protocol.interface``), which publish records from the bundle's own
    describe. Each is None when the catalog does not record it, and both are
    None for a bundle that is not hosted.
    """
    out: Dict[str, Any] = {"sdk_version": None, "interface_version": None}
    if not catalog_is_hosted(catalog):
        return out

    def block(parent: Any, key: str) -> Dict[str, Any]:
        value = parent.get(key) if isinstance(parent, dict) else None
        return value if isinstance(value, dict) else {}

    process = block(catalog, "bundle_process")
    sdk, protocol = block(process, "sdk"), block(process, "protocol")
    version = sdk.get("version")
    if version not in (None, ""):
        out["sdk_version"] = str(version)
    interface = protocol.get("interface")
    if isinstance(interface, int) and not isinstance(interface, bool) and interface > 0:
        out["interface_version"] = interface
    return out


def bundle_disk_name(oci_image_ref: str) -> str:
    """The squashfs a bundle exec image is exported to, named by its pinned ref (``bundle-<hex>.sqsh``).

    The same string on the host's ``runtime bundle build`` and here, so
    the control plane can name the disk a start needs without asking.
    """
    import hashlib

    ref = (oci_image_ref or "").strip()
    return f"bundle-{hashlib.sha256(ref.encode('utf-8')).hexdigest()[:16]}.sqsh" if ref else ""


def bundle_packages_disk_name(worker_image_ref: str) -> str:
    """The squashfs of a bundle worker image's /opt/bundle, for its bundle seats (``bundle-<hex>.sqsh``).

    The same string as the host's ``bundle_packages_disk_name``: the ref with
    a ``#packages`` suffix, so it never names a full export of that image.
    """
    ref = (worker_image_ref or "").strip()
    return bundle_disk_name(f"{ref}#packages") if ref else ""


def seat_packages_disk() -> str:
    """The packages disk this bundle seat was started on (``MOTET_BUNDLE_PACKAGES_DISK``); "" off a Firecracker bundle seat."""
    return (os.getenv(ENV_PACKAGES_DISK, "") or "").strip()


def packages_disk_refusal(catalog: Optional[Dict[str, Any]], held: str) -> str:
    """Why a bundle seat on packages disk ``held`` must not load a version with ``catalog``; "" when it may.

    A seat runs the packages its start bound; a version pinned to another
    image needs another disk, which only a new seat has. Loading it here
    would run the new code against the old packages, so the load fails
    and the deploy does not count this seat as converged. No disk known
    (``held`` empty) or no pin in the catalog is no refusal.
    """
    if not held:
        return ""
    ref = str(((catalog or {}).get("exec") or {}).get("worker_image_ref") or "").strip()
    wanted = bundle_packages_disk_name(ref)
    if not wanted or wanted == held:
        return ""
    return (
        f"this seat runs packages disk {held} and the version is pinned to {ref} (disk {wanted}): "
        "the seat must be started again on the new pin"
    )


def is_hostable_bundle_id(bundle_id: str) -> bool:
    return bool(_BUNDLE_ID_RE.match(bundle_id or ""))


def worker_bundle_id() -> Optional[str]:
    """The bundle this process hosts, when it is a bundle worker (``MOTET_WORKER_BUNDLE_ID``)."""
    raw = (os.getenv(ENV_WORKER_BUNDLE, "") or "").strip().lower()
    if not raw:
        return None
    if not is_hostable_bundle_id(raw):
        raise RuntimeError(f"{ENV_WORKER_BUNDLE}={raw!r} is not a bundle slug")
    return raw


def bundle_load_mode(bundle_id: str) -> str:
    """How this process loads ``bundle_id``: ``seat`` on the bundle's own seat, else ``declarative``.

    ``seat``: this is the bundle's worker; it loads config and runs the
    commands and tools in the bundle process. ``declarative``: everything
    but the command and tool code, with the commands and tools registered
    as proxies from the catalog's descriptors (none for a bundle without
    code).
    """
    if worker_bundle_id() == bundle_id:
        return LOAD_SEAT
    return LOAD_DECLARATIVE


def _field(data: Any, name: str) -> Any:
    return data.get(name) if isinstance(data, dict) else getattr(data, name, None)


def bundle_of_call(command_type: str, data: Any, *, tenant_id: Optional[str] = None) -> Optional[str]:
    """The bundle whose code runs a command of ``command_type`` with ``data``, else None.

    A command is the installed bundle's that serves it; a
    ``core.tool_execution`` is the bundle's that serves the tool it runs
    (``data.tool_name``); a ``core.event_handler_invoke`` is its handler's
    (``data.bundle_id``). Looked up for ``tenant_id``, else for this
    process's tenant.
    """
    from motet.core.bundles.bundle_names import serving_bundle

    if command_type == EVENT_HANDLER_COMMAND:
        bundle = str(_field(data, "bundle_id") or "").strip()
        return bundle if bundle and bundle not in RESERVED_NAMESPACES else None
    if command_type == TOOL_EXECUTION_COMMAND:
        return serving_bundle(str(_field(data, "tool_name") or ""), tenant_id=tenant_id)
    return serving_bundle(command_type or "", tenant_id=tenant_id)
