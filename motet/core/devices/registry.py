"""
Motet - Device registry: a person's registered devices, their tokens and their keys

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    A device is registered by a person in an organization, with the static
    public key of its link (X25519, made on the device). Registration
    returns a device token once; the device presents it to the device
    relay. The registry keeps:

    - ``{T}:device_registry:meta:{device_id}``: the record (owner,
      organization, name, public key, created, revoked, last connected,
      last seen by a relay, the token's hash and the hashes handed out
      next);
    - ``{T}:device_registry:token:{sha256}``: the device a token (its
      current one, or one handed out next) is for, stored by the token's
      hash only;
    - ``{T}:device_registry:index:{principal}``: the person's devices;
    - ``{T}:device_registry:all``: the organization's live devices, for its
      admin's listing (``list_organization_devices``), kept with the
      person's index;
    - ``motet:device_registry:token:{sha256}``: which organization a token
      belongs to, so the relay can check a token without knowing it;
    - ``motet:device_registry:replaced:{sha256}``: ``{tenant}:{device}`` for
      a token a newer one replaced, kept ``DEVICE_IDLE_SECONDS``, so its
      reuse is recognized;
    - ``{T}:devices:keys:{device_id}``: the public key and owner, the one
      record the organization's device broker seat reads (it never sees a
      token);
    - ``{T}:devices:rules:{device_id}``: the owner's command rules for the
      device (a hash, rule id to rule): a ``motet_sdk.shell_rules`` pattern
      and ``allow``, ``ask`` or ``deny``. The owner adds and removes them
      (``add_rule``, ``remove_rule``; "always allow" on an approval adds
      one); turns and the broker read them (``device_rules``).

    Revoking a device marks its record, drops its tokens, its key record, its
    rules and its presence (what it offered, its place in the person's
    online set), and takes it out of the person's index; the broker refuses
    its next link and no turn shows its tools.

    ``connect`` is the relay's check of a device token. It answers with a
    ``DeviceConnection``: the ``DeviceIdentity`` (device, owner,
    organization) the relay works with, and the next token, which the relay
    hands the device in its welcome. A token works until the device
    connects with a newer one it was handed: that one becomes the device's
    token and the old one is replaced. A replaced token presented again
    revokes the device (only a copy can still hold it). Up to
    ``MAX_OFFERED_TOKENS`` handed-out tokens wait to be used, so a welcome
    the device never received costs nothing. A device no relay has held for
    ``DEVICE_IDLE_SECONDS`` (30 days) is revoked at its next connect: its
    person registers it again.

Dependencies:
    - motet.core.distributed.redis_manager: the Valkey client
    - motet.core.distributed.tenant_keys: tenant and platform key prefixes
    - motet.core.tenancy.tenant_status: a disabled organization's devices are refused
    - motet.core.devices.presence: the presence keys a revocation deletes
    - motet.core.records.change_log: each row's change, on the same transaction
    - motet.core.tenancy.tenant_projection: the tenants a full locator reconcile walks
    - motet_sdk.link.noise: ``decode_public_key`` (base64 X25519, 32 bytes)
    - motet_sdk.shell_rules: the person's rules are its patterns and effects

Usage:
    registry = DeviceRegistry()
    record, token = registry.register(principal_id="alice", tenant_id="acme", device_name="laptop",
                                      public_key=public_key_b64)
    connection = registry.connect(token, device_id)   # the relay; connection.next_token goes in its welcome
    registry.mark_seen("acme", "dev_1")               # the relay, when the device goes
    key = registry.public_key("acme", "alice", "dev_1")   # the broker
    registry.add_rule("acme", "alice", "dev_1", pattern="git push *", effect=Effect.ASK)
    rules = device_rules("acme", "dev_1")                  # a turn or the broker

Notes:
    - Every tenant row above (records, tokens, indexes, keys, rules) is
      change-logged to ``records.kv`` (family ``devices``) on the write's
      transaction, so a lost Valkey gets the registry back; presence is
      not (it is live state). The platform's locator is written after a
      registration's rows and deleted before a revocation's, never in the
      same transaction; ``reconcile_device_locators`` (the audit ingest's
      housekeeping, and after a tenant's restore) writes a live device's
      missing locator and drops one whose device row is gone.
    - The registry's rows are the platform's: the gateway refuses
      ``{T}:device_registry:*`` to seats. Seats read ``{T}:devices:keys:*``
      and ``{T}:devices:rules:*`` and never write them.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import structlog

from motet_sdk.link.noise import decode_public_key
from motet_sdk.shell_rules import CommandRule, Effect, validate_pattern

logger = structlog.get_logger(__name__)

DEVICE_TOKEN_PREFIX = "ld_"
#: A device no relay has held for this long is revoked at its next connect.
DEVICE_IDLE_SECONDS = 30 * 24 * 3600
#: Handed-out next tokens a device may still connect with (a welcome it never received).
MAX_OFFERED_TOKENS = 3
FAMILY = "device_registry"
# The registry's rows (records, tokens, indexes, keys, rules) are change-logged under one family.
CHANGE_FAMILY = "devices"
#: What a person's own rule for their device may do (``approve`` is the organization's).
PERSON_EFFECTS = (Effect.ALLOW, Effect.ASK, Effect.DENY)
#: The most rules one device keeps.
MAX_RULES_PER_DEVICE = 200
PERSON_SOURCE = "person"


@dataclass(frozen=True)
class DeviceRecord:
    """A registered device (no secret)."""

    device_id: str
    principal_id: str
    tenant_id: str
    device_name: str
    public_key: str
    created_at: str
    revoked: bool
    last_connected_at: Optional[str] = None


@dataclass(frozen=True)
class DeviceRule:
    """One of a person's command rules for their device."""

    rule_id: str
    pattern: str
    effect: Effect
    created_at: str = ""

    def as_command_rule(self) -> CommandRule:
        return CommandRule(self.pattern, self.effect, source=PERSON_SOURCE, rule_id=self.rule_id)


def rules_key(tenant_id: str, device_id: str) -> str:
    return _tenant_key(tenant_id, _rules_logical(device_id))


def _rule_from(rule_id: str, raw: Any) -> DeviceRule:
    row = json.loads(_text(raw))
    return DeviceRule(rule_id=rule_id, pattern=str(row["pattern"]), effect=Effect(row["effect"]),
                      created_at=str(row.get("created_at") or ""))


def device_rules(tenant_id: str, device_id: str, client: Any = None) -> List[DeviceRule]:
    """The device owner's command rules, oldest first (read by turns and the broker as well as the platform)."""
    if client is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        client = get_sync_redis_client("devices")
    return rules_from(client.hgetall(rules_key(tenant_id, device_id)))


def rules_from(raw: Any) -> List[DeviceRule]:
    """A device's rules hash as read from Valkey, oldest first."""
    rules = [_rule_from(_text(k), v) for k, v in (raw or {}).items()]
    return sorted(rules, key=lambda r: (r.created_at, r.rule_id))


@dataclass(frozen=True)
class DeviceIdentity:
    """Who a valid device token is: the device, its owner and their organization (what the relay knows of it)."""

    device_id: str
    tenant_id: str
    principal_id: str


@dataclass(frozen=True)
class DeviceConnection:
    """An accepted device connect: who it is, and the token it connects with next."""

    identity: DeviceIdentity
    next_token: str


def _logical(*parts: str) -> str:
    """A registry row's key without its tenant: ``device_registry:{parts}``."""
    return ":".join((FAMILY, *parts))


def _keys_logical(device_id: str) -> str:
    return f"devices:keys:{device_id}"


def _rules_logical(device_id: str) -> str:
    return f"devices:rules:{device_id}"


def _tenant_key(tenant_id: str, logical: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, logical)


# The full locator pass (every tenant, every locator) runs at most this often across the platform's members.
LOCATOR_RECONCILE_EVERY_SECONDS = 600
_RECONCILE_BATCH = 500


def reconcile_device_locators(client: Any, *, tenant_ids: Optional[List[str]] = None) -> Dict[str, int]:
    """Make the platform's token locators match the registries: written for every live device, dropped for none.

    With ``tenant_ids`` (a tenant just restored), only those tenants' live
    devices get their missing locators back. Without, every tenant is walked
    and every locator whose device row is gone is deleted, at most once per
    ``LOCATOR_RECONCILE_EVERY_SECONDS`` (a gate key; a later call returns
    ``{"skipped": 1}``). Reads and writes go in batches.
    """
    from motet.core.distributed.tenant_keys import product_key
    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant
    from motet.core.tenancy.tenant_projection import for_each_tenant

    if tenant_ids is None and not client.set(product_key(_logical("reconcile_gate")), "1", nx=True,
                                             ex=LOCATOR_RECONCILE_EVERY_SECONDS):
        return {"written": 0, "dropped": 0, "skipped": 1}
    tenants = list(tenant_ids) if tenant_ids is not None else list(for_each_tenant(client))
    counts = {"written": 0, "dropped": 0}
    for tenant_id in tenants:
        try:
            live = _live_hashes(client, tenant_id)
        except Exception as exc:
            # Not read this pass (asleep since the tenants were listed, or not answering): its locators stand.
            if tenant_ids is not None or not skipped_tenant(exc, what="device locators", tenant_id=tenant_id):
                raise
            continue
        if live:
            pipe = client.pipeline(transaction=False)
            for hashed in live:
                pipe.set(product_key(_logical("token", hashed)), tenant_id, nx=True)
            counts["written"] += sum(1 for ok in pipe.execute() if ok)
    if tenant_ids is None:
        prefix = product_key(_logical("token", ""))
        batch: List[str] = []
        for raw in client.scan_iter(match=f"{prefix}*", count=_RECONCILE_BATCH):
            batch.append(_text(raw))
            if len(batch) >= _RECONCILE_BATCH:
                counts["dropped"] += _drop_orphan_locators(client, batch, prefix)
                batch = []
        if batch:
            counts["dropped"] += _drop_orphan_locators(client, batch, prefix)
    if counts["written"] or counts["dropped"]:
        logger.info("device_locators_reconciled", **counts)
    return counts


def _live_hashes(client: Any, tenant_id: str) -> List[str]:
    """The token hashes, offered ones included, of every device of the tenant that is not revoked."""
    device_ids = sorted(_text(d) for d in (client.smembers(_tenant_key(tenant_id, _logical("all"))) or set()))
    if not device_ids:
        return []
    pipe = client.pipeline(transaction=False)
    for device_id in device_ids:
        pipe.hmget(_tenant_key(tenant_id, _logical("meta", device_id)), "token_hash", "offered", "revoked")
    return [h for current, offered, revoked in pipe.execute() if _text(revoked) != "true"
            for h in _device_hashes({"token_hash": _text(current), "offered": _text(offered)})]


def _drop_orphan_locators(client: Any, locators: List[str], prefix: str) -> int:
    """Delete the locators in ``locators`` whose tenant's token row is gone; the number deleted.

    The rows of a tenant whose Valkey sleeps or does not answer are not read (``pipelined_by_valkey``), so its
    locators stay.
    """
    from motet.core.distributed.plane_router import pipelined_by_valkey

    pipe = client.pipeline(transaction=False)
    for locator in locators:
        pipe.get(locator)
    tenants = [_text(t) for t in pipe.execute()]
    rows = [_tenant_key(tenant_id, _logical("token", locator[len(prefix):]))
            for locator, tenant_id in zip(locators, tenants) if tenant_id]
    present = iter(pipelined_by_valkey(client, rows, lambda pipe, key: pipe.exists(key), what="device locators"))
    # The reply for a row that was not read is not a 0: only a row read as gone makes an orphan.
    orphans = [loc for loc, tenant_id in zip(locators, tenants) if not tenant_id or next(present) == 0]
    if orphans:
        client.delete(*orphans)
    return len(orphans)


def _offered(meta: Dict[str, str]) -> List[str]:
    """The hashes of the tokens handed out to a device and not used yet, oldest first."""
    try:
        hashes = json.loads(meta.get("offered") or "[]")
    except ValueError:
        return []
    return [str(h) for h in hashes if h] if isinstance(hashes, list) else []


def _device_hashes(meta: Dict[str, str]) -> List[str]:
    """Every token hash a device answers to: its token and the ones handed out next."""
    current = meta.get("token_hash") or ""
    return ([current] if current else []) + _offered(meta)


def _age_seconds(stamp: str, now: datetime) -> float:
    try:
        then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    return (now - then).total_seconds()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _now() -> str:
    return _stamp(datetime.now(timezone.utc))


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value or "")


# A revoke retried this many times when a rule changes under it.
_REVOKE_ATTEMPTS = 5


class DeviceRegistry:
    """Registration, token checks, keys and revocation for people's devices."""

    def __init__(self, client: Any = None) -> None:
        if client is None:
            from motet.core.distributed.redis_manager import get_sync_redis_client

            client = get_sync_redis_client("device_registry")
        self._r = client

    # --- keys ---

    @staticmethod
    def _key(tenant_id: str, *parts: str) -> str:
        return _tenant_key(tenant_id, _logical(*parts))

    @staticmethod
    def _locator(token_hash: str) -> str:
        from motet.core.distributed.tenant_keys import product_key

        return product_key(_logical("token", token_hash))

    @staticmethod
    def keys_key(tenant_id: str, device_id: str) -> str:
        return _tenant_key(tenant_id, _keys_logical(device_id))

    # --- registration ---

    def register(self, *, principal_id: str, tenant_id: str, device_name: str, public_key: str) -> tuple:
        """Register a device; ``(DeviceRecord, token)``. The token is returned once and stored only hashed.

        Raises:
            ValueError: ``public_key`` is not a base64 X25519 key.
        """
        decode_public_key(public_key)
        device_id = str(uuid.uuid4())
        token = f"{DEVICE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        hashed = _token_hash(token)
        record = DeviceRecord(device_id=device_id, principal_id=principal_id, tenant_id=tenant_id,
                              device_name=device_name, public_key=public_key, created_at=_now(), revoked=False)
        from motet.core.records import change_log

        meta = {
            "device_id": device_id, "principal_id": principal_id, "tenant_id": tenant_id,
            "device_name": device_name, "public_key": public_key, "created_at": record.created_at,
            "revoked": "false", "token_hash": hashed, "offered": "[]", "last_seen_at": record.created_at,
        }
        keys = json.dumps({"public_key": public_key, "principal_id": principal_id})
        pipe = self._r.pipeline(transaction=True)
        pipe.hset(self._key(tenant_id, "meta", device_id), mapping=meta)
        change_log.put_hash(pipe, tenant_id, _logical("meta", device_id), meta, family=CHANGE_FAMILY)
        pipe.set(self._key(tenant_id, "token", hashed), device_id)
        change_log.put_string(pipe, tenant_id, _logical("token", hashed), device_id, family=CHANGE_FAMILY)
        for set_logical in (_logical("index", principal_id), _logical("all")):
            pipe.sadd(_tenant_key(tenant_id, set_logical), device_id)
            change_log.add_member(pipe, tenant_id, set_logical, device_id, family=CHANGE_FAMILY)
        pipe.set(self.keys_key(tenant_id, device_id), keys)
        change_log.put_string(pipe, tenant_id, _keys_logical(device_id), keys, family=CHANGE_FAMILY)
        pipe.execute()
        # The platform's locator last: a token is checkable only once every row of its device is there.
        self._r.set(self._locator(hashed), tenant_id)
        logger.info("device_registered", device_id=device_id, principal_id=principal_id, tenant_id=tenant_id)
        return record, token

    def _meta(self, tenant_id: str, device_id: str) -> Dict[str, str]:
        raw = self._r.hgetall(self._key(tenant_id, "meta", device_id)) or {}
        return {_text(k): _text(v) for k, v in raw.items()}

    @staticmethod
    def _record(meta: Dict[str, str]) -> DeviceRecord:
        return DeviceRecord(
            device_id=meta.get("device_id", ""), principal_id=meta.get("principal_id", ""),
            tenant_id=meta.get("tenant_id", ""), device_name=meta.get("device_name", ""),
            public_key=meta.get("public_key", ""), created_at=meta.get("created_at", ""),
            revoked=meta.get("revoked") == "true", last_connected_at=meta.get("last_connected_at") or None,
        )

    # --- the relay ---

    @staticmethod
    def _replaced(token_hash: str) -> str:
        from motet.core.distributed.tenant_keys import product_key

        return product_key(_logical("replaced", token_hash))

    def connect(self, token: str, device_id: str, *, now: Optional[datetime] = None) -> Optional[DeviceConnection]:
        """Accept a device's connect: its identity and the next token, or None.

        None for a token that is unknown, not this device's or of a revoked
        device or a disabled organization. A replaced token revokes its
        device; so does a device no relay has held for ``DEVICE_IDLE_SECONDS``.
        A token handed out next becomes the device's token and replaces the
        one before it; every accepted connect hands out a new next token.
        """
        from motet.core.distributed.tenant_valkey_sleep import waking

        if not token or not token.startswith(DEVICE_TOKEN_PREFIX) or not device_id:
            return None
        moment = now or datetime.now(timezone.utc)
        hashed = _token_hash(token)
        replaced = _text(self._r.get(self._replaced(hashed)))
        if replaced:
            tenant_id, _, owner_device = replaced.partition(":")
            with waking(tenant_id):
                meta = self._meta(tenant_id, owner_device)
                if meta and meta.get("revoked") != "true":
                    logger.warning("device_token_reused", device_id=owner_device, tenant_id=tenant_id)
                    self.revoke(tenant_id, meta.get("principal_id", ""), owner_device)
            return None
        tenant_id = _text(self._r.get(self._locator(hashed)))
        if not tenant_id:
            return None
        with waking(tenant_id):  # a device of the tenant connecting is the tenant's use
            found = _text(self._r.get(self._key(tenant_id, "token", hashed)))
            meta = self._meta(tenant_id, found) if found else {}
            if (not meta or found != device_id or meta.get("revoked") == "true"
                    or hashed not in _device_hashes(meta)):
                return None
            from motet.core.tenancy.tenant_status import tenant_disabled

            if tenant_disabled(tenant_id):
                logger.info("device_tenant_disabled", device_id=device_id, tenant_id=tenant_id)
                return None
            principal_id = meta.get("principal_id", "")
            if _age_seconds(meta.get("last_seen_at") or "", moment) > DEVICE_IDLE_SECONDS:
                logger.warning("device_idle_revoked", device_id=device_id, tenant_id=tenant_id,
                               last_seen_at=meta.get("last_seen_at"))
                self.revoke(tenant_id, principal_id, device_id)
                return None
            next_token = f"{DEVICE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
            self._rotate(tenant_id, device_id, meta, presented=hashed, next_hash=_token_hash(next_token),
                         at=_stamp(moment))
        identity = DeviceIdentity(device_id=device_id, tenant_id=tenant_id, principal_id=principal_id)
        return DeviceConnection(identity=identity, next_token=next_token)

    def _rotate(self, tenant_id: str, device_id: str, meta: Dict[str, str], *, presented: str, next_hash: str,
                at: str) -> None:
        """Make ``presented`` the device's token if it was handed out next, and hand out ``next_hash``."""
        from motet.core.records import change_log

        current = meta.get("token_hash", "")
        offered = _offered(meta)
        retired: List[str] = []
        replaced = ""
        if presented != current:  # a handed-out token used: it is the device's now
            replaced, current = current, presented
            retired = [current_hash for current_hash in [replaced] + offered if current_hash and current_hash != presented]
            offered = []
        offered.append(next_hash)
        while len(offered) > MAX_OFFERED_TOKENS:
            retired.append(offered.pop(0))
        updated = {**meta, "token_hash": current, "offered": json.dumps(offered),
                   "last_connected_at": at, "last_seen_at": at}
        meta_key = _logical("meta", device_id)
        pipe = self._r.pipeline(transaction=True)
        pipe.hset(self._key(tenant_id, "meta", device_id), mapping=updated)
        change_log.put_hash(pipe, tenant_id, meta_key, updated, family=CHANGE_FAMILY)
        pipe.set(self._key(tenant_id, "token", next_hash), device_id)
        change_log.put_string(pipe, tenant_id, _logical("token", next_hash), device_id, family=CHANGE_FAMILY)
        for hashed in retired:
            pipe.delete(self._key(tenant_id, "token", hashed))
            change_log.delete(pipe, tenant_id, _logical("token", hashed), family=CHANGE_FAMILY,
                              kind=change_log.KIND_STRING)
        pipe.execute()
        # The platform's rows after the tenant's: a reused replaced token is recognized before its locator goes.
        self._r.set(self._locator(next_hash), tenant_id)
        if replaced:
            self._r.set(self._replaced(replaced), f"{tenant_id}:{device_id}", ex=DEVICE_IDLE_SECONDS)
        if retired:
            self._r.delete(*[self._locator(h) for h in retired])

    def mark_seen(self, tenant_id: str, device_id: str) -> None:
        """The relay: the device was held until now (it went); its idle time counts from here."""
        from motet.core.distributed.tenant_valkey_sleep import waking
        from motet.core.records import change_log

        at = _now()
        with waking(tenant_id):  # the tenant's use: its device was connected
            if not self._r.exists(self._key(tenant_id, "meta", device_id)):
                return
            pipe = self._r.pipeline(transaction=True)
            pipe.hset(self._key(tenant_id, "meta", device_id), "last_seen_at", at)
            change_log.put_field(pipe, tenant_id, _logical("meta", device_id), "last_seen_at", at,
                                 family=CHANGE_FAMILY)
            pipe.execute()

    # --- the broker ---

    def public_key(self, tenant_id: str, principal_id: str, device_id: str) -> Optional[bytes]:
        """The static public key a live device of ``principal_id`` registered with, else None."""
        raw = self._r.get(self.keys_key(tenant_id, device_id))
        if not raw:
            return None
        row = json.loads(_text(raw))
        if row.get("principal_id") != principal_id:
            return None
        return decode_public_key(str(row.get("public_key") or ""))

    # --- the person ---

    def get(self, tenant_id: str, device_id: str) -> Optional[DeviceRecord]:
        """One device of the organization by id (no secret), or None."""
        meta = self._meta(tenant_id, device_id)
        return self._record(meta) if meta else None

    def _records(self, tenant_id: str, index_key: str) -> List[DeviceRecord]:
        """The records of the devices an index set holds, read in one round trip."""
        ids = sorted(_text(d) for d in (self._r.smembers(index_key) or set()))
        pipe = self._r.pipeline(transaction=False)
        for device_id in ids:
            pipe.hgetall(self._key(tenant_id, "meta", device_id))
        metas = pipe.execute() if ids else []
        return [self._record({_text(k): _text(v) for k, v in raw.items()}) for raw in metas if raw]

    def list_devices(self, tenant_id: str, principal_id: str) -> List[DeviceRecord]:
        """The person's live devices, by name."""
        records = self._records(tenant_id, self._key(tenant_id, "index", principal_id))
        return sorted(records, key=lambda r: (r.device_name, r.device_id))

    @classmethod
    def organization_key(cls, tenant_id: str) -> str:
        """``{T}:device_registry:all``: the organization's live devices."""
        return cls._key(tenant_id, "all")

    def list_organization_devices(self, tenant_id: str) -> List[DeviceRecord]:
        """Every live device in the organization (its admin's view), by owner then name."""
        records = self._records(tenant_id, self.organization_key(tenant_id))
        return sorted(records, key=lambda r: (r.principal_id, r.device_name, r.device_id))

    def rule_counts(self, tenant_id: str, device_ids: List[str]) -> Dict[str, int]:
        """How many command rules each device's owner keeps, in one round trip."""
        pipe = self._r.pipeline(transaction=False)
        for device_id in device_ids:
            pipe.hlen(rules_key(tenant_id, device_id))
        counts = pipe.execute() if device_ids else []
        return {device_id: int(count or 0) for device_id, count in zip(device_ids, counts)}

    # --- the person's rules ---

    def _owned(self, tenant_id: str, principal_id: str, device_id: str) -> Dict[str, str]:
        meta = self._meta(tenant_id, device_id)
        if not meta or meta.get("principal_id") != principal_id or meta.get("revoked") == "true":
            raise LookupError(f"no device {device_id!r} of yours")
        return meta

    def rules(self, tenant_id: str, principal_id: str, device_id: str) -> List[DeviceRule]:
        """The person's rules for their device; LookupError when it is not theirs."""
        self._owned(tenant_id, principal_id, device_id)
        return device_rules(tenant_id, device_id, self._r)

    def add_rule(self, tenant_id: str, principal_id: str, device_id: str, *, pattern: str,
                 effect: Effect) -> DeviceRule:
        """Add a rule to the person's device; the existing one when the pattern and effect are there already.

        Raises:
            LookupError: The device is not theirs.
            ValueError: Not a command pattern, an effect a person's rule cannot have, or too many rules.
        """
        self._owned(tenant_id, principal_id, device_id)
        chosen = Effect(effect)
        if chosen not in PERSON_EFFECTS:
            raise ValueError(f"a rule for your device allows, asks or denies; {chosen.value} is your organization's")
        value = validate_pattern(pattern)
        current = device_rules(tenant_id, device_id, self._r)
        for rule in current:
            if rule.pattern == value and rule.effect is chosen:
                return rule
        if len(current) >= MAX_RULES_PER_DEVICE:
            raise ValueError(f"a device keeps at most {MAX_RULES_PER_DEVICE} rules; remove one first")
        # The id is the pattern's and effect's own, so two saves of the same rule at once write one.
        rule_id = hashlib.sha256(f"{chosen.value}\0{value}".encode("utf-8")).hexdigest()[:12]
        rule = DeviceRule(rule_id=rule_id, pattern=value, effect=chosen, created_at=_now())
        from motet.core.records import change_log

        value = json.dumps({"pattern": rule.pattern, "effect": rule.effect.value, "created_at": rule.created_at})
        pipe = self._r.pipeline(transaction=True)
        pipe.hset(rules_key(tenant_id, device_id), rule.rule_id, value)
        change_log.put_field(pipe, tenant_id, _rules_logical(device_id), rule.rule_id, value, family=CHANGE_FAMILY)
        pipe.execute()
        logger.info("device_rule_added", device_id=device_id, principal_id=principal_id, rule_id=rule.rule_id,
                    effect=rule.effect.value)
        return rule

    def remove_rule(self, tenant_id: str, principal_id: str, device_id: str, rule_id: str) -> bool:
        """Remove one rule from the person's device; False when there is no such rule. LookupError: not theirs."""
        from motet.core.records import change_log

        self._owned(tenant_id, principal_id, device_id)
        pipe = self._r.pipeline(transaction=True)
        pipe.hdel(rules_key(tenant_id, device_id), rule_id)
        change_log.delete(pipe, tenant_id, _rules_logical(device_id), family=CHANGE_FAMILY, member=rule_id,
                          kind=change_log.KIND_FIELD)
        removed = bool(pipe.execute()[0])
        if removed:
            logger.info("device_rule_removed", device_id=device_id, principal_id=principal_id, rule_id=rule_id)
        return removed

    def revoke(self, tenant_id: str, principal_id: str, device_id: str) -> bool:
        """Revoke one of the person's devices: its token, key and presence go, its record says revoked.

        False if the device is not theirs.
        """
        from redis.exceptions import WatchError

        from motet.core.devices.presence import offers_key, online_key, refused_key
        from motet.core.records import change_log

        meta = self._meta(tenant_id, device_id)
        if not meta or meta.get("principal_id") != principal_id:
            return False
        hashes = _device_hashes(meta)
        if hashes:
            # The platform's locators first: from here on the tokens check as nothing, whatever follows.
            self._r.delete(*[self._locator(h) for h in hashes])
        rules = rules_key(tenant_id, device_id)
        for attempt in range(_REVOKE_ATTEMPTS):
            with self._r.pipeline(transaction=True) as pipe:
                try:
                    # The rule ids are read under WATCH: a rule added before EXEC retries the revoke,
                    # so every rule the revoke deletes has its record row tombstoned with it.
                    pipe.watch(rules)
                    rule_ids = [_text(r) for r in (pipe.hkeys(rules) or [])]
                    pipe.multi()
                    pipe.hset(self._key(tenant_id, "meta", device_id), "revoked", "true")
                    change_log.put_hash(pipe, tenant_id, _logical("meta", device_id), {**meta, "revoked": "true"},
                                        family=CHANGE_FAMILY)
                    for hashed in hashes:
                        pipe.delete(self._key(tenant_id, "token", hashed))
                        change_log.delete(pipe, tenant_id, _logical("token", hashed), family=CHANGE_FAMILY,
                                          kind=change_log.KIND_STRING)
                    pipe.delete(self.keys_key(tenant_id, device_id))
                    change_log.delete(pipe, tenant_id, _keys_logical(device_id), family=CHANGE_FAMILY,
                                      kind=change_log.KIND_STRING)
                    pipe.delete(rules)
                    for rule_id in rule_ids:
                        change_log.delete(pipe, tenant_id, _rules_logical(device_id), family=CHANGE_FAMILY,
                                          member=rule_id, kind=change_log.KIND_FIELD)
                    for set_logical in (_logical("index", principal_id), _logical("all")):
                        pipe.srem(_tenant_key(tenant_id, set_logical), device_id)
                        change_log.delete(pipe, tenant_id, set_logical, family=CHANGE_FAMILY, member=device_id,
                                          kind=change_log.KIND_MEMBER)
                    # No turn shows its tools again: what it offered and its place among the
                    # person's online devices go too.
                    pipe.delete(offers_key(tenant_id, device_id))
                    pipe.delete(refused_key(tenant_id, device_id))
                    pipe.zrem(online_key(tenant_id, principal_id), device_id)
                    pipe.execute()
                    break
                except WatchError:
                    if attempt == _REVOKE_ATTEMPTS - 1:
                        raise
        logger.info("device_revoked", device_id=device_id, principal_id=principal_id, tenant_id=tenant_id)
        return True


__all__ = ["DEVICE_IDLE_SECONDS", "DEVICE_TOKEN_PREFIX", "DeviceConnection", "DeviceIdentity", "MAX_OFFERED_TOKENS", "DeviceRecord", "DeviceRegistry", "DeviceRule", "MAX_RULES_PER_DEVICE",
           "PERSON_EFFECTS", "PERSON_SOURCE", "device_rules", "reconcile_device_locators", "rules_from", "rules_key"]
