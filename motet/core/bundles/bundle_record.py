"""
Motet - Bundle record: the bundle registries in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The system of record for every owner's bundle registry, in schema
    ``catalog``: package versions (``bundle_packages``), installs
    (``bundle_installs``), the append-only history (``bundle_history``),
    withdrawals (``bundle_withdrawn``), the hosted-image index with each
    image's latest audit (``bundle_images``), the declined names
    (``bundle_names``), source claims (``bundle_claims``) and the owners that
    have published (``bundle_publishers``).

    A write is one transaction on one owner: ``write(owner, fn)`` moves the
    owner's revision in ``catalog.revisions`` (family ``bundle``) first, which
    holds the owner's row lock until commit, so two writers of one owner run
    one after the other. ``fn`` gets a ``BundleTx`` that reads any owner's
    rows and writes the locked owner's. Before commit the transaction reads
    the owner's whole state (``OwnerState``), which the registry projects
    into Valkey at that revision.

Dependencies:
    - motet.core.records.catalog: the catalog database pool
    - motet.core.records.postgres: ``jsonb``

Usage:
    from motet.core.bundles.bundle_record import get_bundle_record
    rev, state, result = get_bundle_record().write("acme", lambda tx: tx.put_install("acme", "sales", {...}))
    rev, state = get_bundle_record().snapshot("acme")      # for a rebuild
    versions = get_bundle_record().packages("examples")     # {(name, version): (record, published_at)}

Notes:
    - Rows are the registry's records as dicts (``PackageRecord`` and
      ``InstallRecord`` dumps, history and withdrawal entries, image entries);
      the registry turns them into the Valkey layout.
    - ``packages(owner)`` reads one owner's package versions without its
      Valkey: the registry answers from it while that owner's Valkey sleeps.
      ``all_packages()`` reads every owner's in one query (the bundle disks
      in use, ``disk_retention``). ``all_installs()`` reads every owner's
      installs, each with its version's package, in one query: the listing
      over every organization, asleep ones included, which wakes none.
    - ``after_commit`` callbacks (deleting replaced package bytes) run only
      once the transaction committed.
    - Every registry row and the bundle family's revision reference
      ``catalog.tenants`` (``ON DELETE CASCADE``): a write for an owner with
      no tenant row fails at its revision bump, raised as
      ``BundleOwnerUnknown`` (which the pool raises as the write's
      ``RecordError``), and deleting a tenant row deletes its registry.
      ``platform`` has a row.
    - ``OwnerState.history`` holds the newest ``HISTORY_PROJECTED`` entries
      per bundle, which is what Valkey keeps; the table keeps every entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import structlog

from motet.core.records.catalog import CatalogTable, bump_revision, family_revisions
from motet.core.records.postgres import json_value, jsonb
from motet.core.records.slot import RecordSlot

logger = structlog.get_logger(__name__)

FAMILY = "bundle"
HISTORY_PROJECTED = 50
NAME_DECLINED = "declined"

Row = Dict[str, Any]


@dataclass
class OwnerState:
    """Everything an owner's registry holds, as the projection needs it."""

    owner: str
    packages: Dict[Tuple[str, str], Tuple[Row, float]] = field(default_factory=dict)
    installs: Dict[str, Row] = field(default_factory=dict)
    history: Dict[str, List[Tuple[float, Row]]] = field(default_factory=dict)
    withdrawn: Dict[str, Dict[str, Row]] = field(default_factory=dict)
    images: Dict[str, Row] = field(default_factory=dict)
    declined: Set[str] = field(default_factory=set)
    claims: Dict[str, str] = field(default_factory=dict)
    published: bool = False


class BundleTx:
    """One owner's write transaction: reads any owner, writes the locked one."""

    owner: str

    def get_package(self, owner: str, name: str, version: str) -> Optional[Row]: raise NotImplementedError
    def put_package(self, name: str, version: str, record: Row, published_at: float) -> None: raise NotImplementedError
    def delete_package(self, name: str, version: str) -> bool: raise NotImplementedError
    def versions(self, owner: str, name: str) -> List[str]: raise NotImplementedError

    def get_install(self, owner: str, name: str) -> Optional[Row]: raise NotImplementedError
    def put_install(self, name: str, record: Row) -> None: raise NotImplementedError
    def delete_install(self, name: str) -> bool: raise NotImplementedError
    def add_history(self, name: str, at: float, entry: Row) -> None: raise NotImplementedError

    def withdrawn(self, publisher: str, name: str) -> Dict[str, Row]: raise NotImplementedError
    def put_withdrawn(self, name: str, version: str, entry: Row) -> None: raise NotImplementedError

    def get_image(self, owner: str, content_key: str) -> Optional[Row]: raise NotImplementedError
    def put_image(self, content_key: str, entry: Row) -> None: raise NotImplementedError
    def delete_image(self, content_key: str) -> None: raise NotImplementedError

    def set_name(self, kind: str, name: str, present: bool) -> None: raise NotImplementedError
    def put_claim(self, name: str, source_fingerprint: str) -> None: raise NotImplementedError
    def delete_claim(self, name: str) -> str: raise NotImplementedError
    def add_publisher(self) -> None: raise NotImplementedError

    def after_commit(self, fn: Callable[[], None]) -> None: raise NotImplementedError
    def state(self) -> OwnerState: raise NotImplementedError


class BundleRecord:
    """What the bundle registry needs from the record."""

    def write(self, owner: str, fn: Callable[[BundleTx], Any]) -> Tuple[int, OwnerState, Any]: raise NotImplementedError
    def snapshot(self, owner: str) -> Tuple[int, OwnerState]: raise NotImplementedError
    def revisions(self) -> List[Tuple[str, int]]: raise NotImplementedError

    def packages(self, owner: str) -> Dict[Tuple[str, str], Tuple[Row, float]]:
        """``owner``'s package versions, ``(name, version) -> (record, published_at)``."""
        return self.snapshot(owner)[1].packages

    def all_packages(self) -> List[Row]:
        """Every owner's package versions' records, in one read."""
        return [record for owner, _rev in self.revisions() for record, _at in self.packages(owner).values()]

    def all_installs(self) -> List[Tuple[str, Row, Optional[Row]]]:
        """Every owner's installs, ``(owner, install, package)`` by owner and name; the package its version is, or None."""
        found: List[Tuple[str, Row, Optional[Row]]] = []
        for owner, _rev in self.revisions():
            state = self.snapshot(owner)[1]
            for name, install in state.installs.items():
                package = state.packages.get((name, str(install.get("bundle_version") or "")))
                found.append((owner, install, package[0] if package else None))
        return sorted(found, key=lambda row: (row[0], str(row[1].get("name") or "")))

    def all_images(self) -> List[Row]:
        """Every publisher's image index entries, in one read."""
        return [entry for owner, _rev in self.revisions() for entry in self.snapshot(owner)[1].images.values()]


def _loaded(raw: Any) -> Row:
    return dict(json_value(raw) or {})




class _PostgresTx(BundleTx):
    def __init__(self, cur: Any, owner: str) -> None:
        self._cur = cur
        self.owner = owner
        self.callbacks: List[Callable[[], None]] = []

    def _one(self, sql: str, params: Tuple[Any, ...]) -> Optional[Tuple[Any, ...]]:
        self._cur.execute(sql, params)
        return self._cur.fetchone()

    def _all(self, sql: str, params: Tuple[Any, ...]) -> List[Tuple[Any, ...]]:
        self._cur.execute(sql, params)
        return list(self._cur.fetchall())

    # --- packages ---

    def get_package(self, owner: str, name: str, version: str) -> Optional[Row]:
        found = self._one("SELECT record FROM catalog.bundle_packages WHERE owner = %s AND name = %s "
                          "AND bundle_version = %s", (owner, name, version))
        return _loaded(found[0]) if found else None

    def put_package(self, name: str, version: str, record: Row, published_at: float) -> None:
        self._cur.execute(
            "INSERT INTO catalog.bundle_packages (owner, name, bundle_version, record, published_at) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (owner, name, bundle_version) "
            "DO UPDATE SET record = EXCLUDED.record, published_at = EXCLUDED.published_at",
            (self.owner, name, version, jsonb(record), float(published_at)),
        )

    def delete_package(self, name: str, version: str) -> bool:
        self._cur.execute("DELETE FROM catalog.bundle_packages WHERE owner = %s AND name = %s AND bundle_version = %s",
                          (self.owner, name, version))
        return self._cur.rowcount > 0

    def versions(self, owner: str, name: str) -> List[str]:
        return [str(v) for (v,) in self._all(
            "SELECT bundle_version FROM catalog.bundle_packages WHERE owner = %s AND name = %s "
            "ORDER BY published_at, bundle_version", (owner, name))]

    # --- installs and history ---

    def get_install(self, owner: str, name: str) -> Optional[Row]:
        found = self._one("SELECT record FROM catalog.bundle_installs WHERE owner = %s AND name = %s", (owner, name))
        return _loaded(found[0]) if found else None

    def put_install(self, name: str, record: Row) -> None:
        self._cur.execute(
            "INSERT INTO catalog.bundle_installs (owner, name, record) VALUES (%s, %s, %s) "
            "ON CONFLICT (owner, name) DO UPDATE SET record = EXCLUDED.record",
            (self.owner, name, jsonb(record)),
        )

    def delete_install(self, name: str) -> bool:
        self._cur.execute("DELETE FROM catalog.bundle_installs WHERE owner = %s AND name = %s", (self.owner, name))
        return self._cur.rowcount > 0

    def add_history(self, name: str, at: float, entry: Row) -> None:
        self._cur.execute("INSERT INTO catalog.bundle_history (owner, name, at, entry) VALUES (%s, %s, %s, %s)",
                          (self.owner, name, float(at), jsonb(entry)))

    # --- withdrawals, images, names, claims ---

    def withdrawn(self, publisher: str, name: str) -> Dict[str, Row]:
        return {str(v): _loaded(e) for v, e in self._all(
            "SELECT bundle_version, entry FROM catalog.bundle_withdrawn WHERE publisher = %s AND name = %s",
            (publisher, name))}

    def put_withdrawn(self, name: str, version: str, entry: Row) -> None:
        self._cur.execute(
            "INSERT INTO catalog.bundle_withdrawn (publisher, name, bundle_version, entry) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (publisher, name, bundle_version) DO UPDATE SET entry = EXCLUDED.entry",
            (self.owner, name, version, jsonb(entry)),
        )

    def get_image(self, owner: str, content_key: str) -> Optional[Row]:
        found = self._one("SELECT entry FROM catalog.bundle_images WHERE owner = %s AND content_key = %s",
                          (owner, content_key))
        return _loaded(found[0]) if found else None

    def put_image(self, content_key: str, entry: Row) -> None:
        self._cur.execute(
            "INSERT INTO catalog.bundle_images (owner, content_key, entry) VALUES (%s, %s, %s) "
            "ON CONFLICT (owner, content_key) DO UPDATE SET entry = EXCLUDED.entry",
            (self.owner, content_key, jsonb(entry)),
        )

    def delete_image(self, content_key: str) -> None:
        self._cur.execute("DELETE FROM catalog.bundle_images WHERE owner = %s AND content_key = %s",
                          (self.owner, content_key))

    def set_name(self, kind: str, name: str, present: bool) -> None:
        if present:
            self._cur.execute("INSERT INTO catalog.bundle_names (owner, kind, name) VALUES (%s, %s, %s) "
                              "ON CONFLICT DO NOTHING", (self.owner, kind, name))
        else:
            self._cur.execute("DELETE FROM catalog.bundle_names WHERE owner = %s AND kind = %s AND name = %s",
                              (self.owner, kind, name))

    def put_claim(self, name: str, source_fingerprint: str) -> None:
        self._cur.execute(
            "INSERT INTO catalog.bundle_claims (publisher, name, source_fingerprint) VALUES (%s, %s, %s) "
            "ON CONFLICT (publisher, name) DO UPDATE SET source_fingerprint = EXCLUDED.source_fingerprint",
            (self.owner, name, source_fingerprint),
        )

    def delete_claim(self, name: str) -> str:
        found = self._one("DELETE FROM catalog.bundle_claims WHERE publisher = %s AND name = %s "
                          "RETURNING source_fingerprint", (self.owner, name))
        return str(found[0] or "") if found else ""

    def add_publisher(self) -> None:
        self._cur.execute("INSERT INTO catalog.bundle_publishers (owner) VALUES (%s) ON CONFLICT DO NOTHING",
                          (self.owner,))

    def after_commit(self, fn: Callable[[], None]) -> None:
        self.callbacks.append(fn)

    # --- the owner's whole state ---

    def state(self) -> OwnerState:
        owner = self.owner
        state = OwnerState(owner=owner)
        for name, version, record, published_at in self._all(
                "SELECT name, bundle_version, record, published_at FROM catalog.bundle_packages WHERE owner = %s",
                (owner,)):
            state.packages[(str(name), str(version))] = (_loaded(record), float(published_at))
        for name, record in self._all("SELECT name, record FROM catalog.bundle_installs WHERE owner = %s", (owner,)):
            state.installs[str(name)] = _loaded(record)
        for name, at, entry in self._all(
                "SELECT name, at, entry FROM (SELECT name, at, entry, id, row_number() OVER "
                "(PARTITION BY name ORDER BY id DESC) AS n FROM catalog.bundle_history WHERE owner = %s) h "
                "WHERE n <= %s ORDER BY name, id", (owner, HISTORY_PROJECTED)):
            state.history.setdefault(str(name), []).append((float(at), _loaded(entry)))
        for name, version, entry in self._all(
                "SELECT name, bundle_version, entry FROM catalog.bundle_withdrawn WHERE publisher = %s", (owner,)):
            state.withdrawn.setdefault(str(name), {})[str(version)] = _loaded(entry)
        for content_key, entry in self._all(
                "SELECT content_key, entry FROM catalog.bundle_images WHERE owner = %s", (owner,)):
            state.images[str(content_key)] = _loaded(entry)
        for (name,) in self._all("SELECT name FROM catalog.bundle_names WHERE owner = %s AND kind = %s",
                                 (owner, NAME_DECLINED)):
            state.declined.add(str(name))
        for name, source in self._all(
                "SELECT name, source_fingerprint FROM catalog.bundle_claims WHERE publisher = %s", (owner,)):
            state.claims[str(name)] = str(source or "")
        state.published = self._one("SELECT 1 FROM catalog.bundle_publishers WHERE owner = %s", (owner,)) is not None
        return state


class BundleOwnerUnknown(ValueError):
    """A registry write for an owner that is not a tenant (no ``catalog.tenants`` row)."""


#: The foreign keys from the registry's rows and the bundle family's revision to ``catalog.tenants``
#: (platform migration ``0044_bundle_owner_fk``); a violation of one is a write for an owner that is not a tenant.
OWNER_CONSTRAINTS = frozenset({
    "bundle_installs_owner_tenant", "bundle_history_owner_tenant", "bundle_packages_owner_tenant",
    "bundle_images_owner_tenant", "bundle_names_owner_tenant", "bundle_publishers_owner_tenant",
    "bundle_withdrawn_publisher_tenant", "bundle_claims_publisher_tenant", "revisions_bundle_owner_tenant",
})


def _owner_violation(exc: BaseException) -> bool:
    """True for a foreign key violation of one of ``OWNER_CONSTRAINTS``."""
    if getattr(exc, "sqlstate", None) != "23503":
        return False
    return getattr(getattr(exc, "diag", None), "constraint_name", None) in OWNER_CONSTRAINTS


class PostgresBundleRecord(CatalogTable, BundleRecord):
    """The bundle registries through the catalog login."""

    def write(self, owner: str, fn: Callable[[BundleTx], Any]) -> Tuple[int, OwnerState, Any]:
        holder: Dict[str, Any] = {}

        def _txn(cur: Any) -> Tuple[int, OwnerState, Any]:
            try:
                with cur.connection.transaction():
                    # Every owner is a tenant (``platform`` among them): the foreign keys refuse any other id.
                    rev = bump_revision(cur, FAMILY, owner)
                    tx = _PostgresTx(cur, owner)
                    holder["tx"] = tx
                    result = fn(tx)
                    return rev, tx.state(), result
            except Exception as exc:
                if _owner_violation(exc):
                    raise BundleOwnerUnknown(f"bundle registry owner {owner!r} is not a tenant") from exc
                raise

        rev, state, result = self.pool.run("bundle_write", _txn)
        for callback in holder["tx"].callbacks:
            try:
                callback()
            except Exception as exc:
                logger.warning("bundle_record_after_commit_failed", owner=owner, error=str(exc),
                               error_type=type(exc).__name__)
        return rev, state, result

    def snapshot(self, owner: str) -> Tuple[int, OwnerState]:
        def _txn(cur: Any) -> Tuple[int, OwnerState]:
            with cur.connection.transaction():
                cur.execute("SELECT rev FROM catalog.revisions WHERE family = %s AND owner = %s FOR SHARE",
                            (FAMILY, owner))
                found = cur.fetchone()
                return (int(found[0]) if found else 0), _PostgresTx(cur, owner).state()

        return self.pool.run("bundle_snapshot", _txn)

    def packages(self, owner: str) -> Dict[Tuple[str, str], Tuple[Row, float]]:
        def _txn(cur: Any) -> Dict[Tuple[str, str], Tuple[Row, float]]:
            cur.execute("SELECT name, bundle_version, record, published_at FROM catalog.bundle_packages "
                        "WHERE owner = %s", (owner,))
            return {(str(n), str(v)): (_loaded(r), float(at)) for n, v, r, at in cur.fetchall()}

        return self.pool.run("bundle_packages", _txn)

    def revisions(self) -> List[Tuple[str, int]]:
        return family_revisions(self.pool, FAMILY)

    def all_packages(self) -> List[Row]:
        return self._all("bundle_all_packages", "SELECT record FROM catalog.bundle_packages")

    def all_installs(self) -> List[Tuple[str, Row, Optional[Row]]]:
        def _txn(cur: Any) -> List[Tuple[str, Row, Optional[Row]]]:
            cur.execute("SELECT i.owner, i.record, p.record FROM catalog.bundle_installs i "
                        "LEFT JOIN catalog.bundle_packages p ON p.owner = i.owner AND p.name = i.name "
                        "AND p.bundle_version = i.record->>'bundle_version' ORDER BY i.owner, i.name")
            return [(str(owner), _loaded(install), _loaded(package) if package is not None else None)
                    for owner, install, package in cur.fetchall()]

        return self.pool.run("bundle_all_installs", _txn)

    def all_images(self) -> List[Row]:
        return self._all("bundle_all_images", "SELECT entry FROM catalog.bundle_images")

    def _all(self, name: str, query: str) -> List[Row]:
        def _txn(cur: Any) -> List[Row]:
            cur.execute(query)
            return [_loaded(r) for (r,) in cur.fetchall()]

        return self.pool.run(name, _txn)


record_slot: RecordSlot[BundleRecord] = RecordSlot(PostgresBundleRecord)
get_bundle_record = record_slot.get
set_bundle_record = record_slot.set


__all__ = [
    "BundleOwnerUnknown",
    "BundleRecord",
    "BundleTx",
    "FAMILY",
    "HISTORY_PROJECTED",
    "NAME_DECLINED",
    "OWNER_CONSTRAINTS",
    "OwnerState",
    "PostgresBundleRecord",
    "get_bundle_record",
    "record_slot",
    "set_bundle_record",
]
