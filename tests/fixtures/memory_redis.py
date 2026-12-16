"""
Motet - In-memory Redis for unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    A small synchronous stand-in for a decoded redis-py client
    (``decode_responses=True``) covering strings, hashes, lists, sets and
    sorted sets with TTLs (``ZRANGEBYSCORE`` and ``ZREVRANGEBYSCORE`` take ``(n`` open bounds, the first ``withscores``), ``LPOP`` / ``BLPOP``, ``RPUSH`` / ``LLEN`` / ``LTRIM`` / ``LINDEX``,
    ``DECR``, streams (``XADD``, ``XRANGE``, ``XDEL``, ``XLEN``, ``XTRIM``, ``XINFO STREAM``, and consumer
    groups: ``XGROUP CREATE``, ``XREADGROUP``, ``XACK``, ``XAUTOCLAIM``, ``XINFO GROUPS``), glob SCAN, ``SET NX``, the distributed-lock
    release and renew scripts and the records fill script: enough for unit
    tests of code that stores a few keys, without a
    server or an extra dependency. ``TYPE`` names a key that holds stream
    entries ``stream``. Unknown commands raise ``AttributeError``
    so a test never passes against a silent no-op.

Dependencies:
    - fnmatch / threading / time (stdlib); the lock keeps list push and pop
      whole when a test waits in one thread and wakes it from another

Usage:
    from tests.fixtures.memory_redis import MemoryRedis
    redis = MemoryRedis()
    redis.hset("k", mapping={"a": "1"}); redis.expire("k", 60)

    # Back every get_sync_redis_client caller in a test:
    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_sync_redis_client",
        lambda *_a, **_k: redis,
    )

    # Pin the whole redis_manager (sync and on-portal async clients) so a
    # decorated command run through ``_do_execute`` never reaches a server:
    from tests.fixtures.memory_redis import pin_redis_manager
    pin_redis_manager(monkeypatch, redis)

Notes:
    - ``ttl`` answers -2 for a missing key and -1 for a key without a TTL,
      like Redis. Values are stored as ``str``. ``pipeline()`` queues calls
      and runs them in order on ``execute``. With ``raise_on_error=False`` a call that fails
      leaves its error in the replies, as redis-py does.
    - ``xautoclaim`` answers the claimed ids alone with ``justid=True`` and
      ``[cursor, entries, deleted ids]`` without it, as redis-py does. It
      takes any entry idle long enough, the caller's own included, and
      drops from the pending list (naming it among the deleted ids) an
      entry the stream no longer holds, as Valkey does.
    - A stream keeps Valkey's counts: ``entries-added`` (every entry it was
      given), ``max-deleted-entry-id`` (``XDEL`` only) and, for a group,
      ``entries-read`` and ``lag``. A trim (``XTRIM``, ``XADD`` with
      ``maxlen``) moves none of them, so after one that took entries a
      group had not read its lag is still a number; the group's next read
      takes its count from the stream again. The lag is None only where
      Valkey cannot tell it (an ``XDEL`` of an unread entry). These rules
      were fitted to Valkey 8.1 and 9.1 command for command.
    - ``blpop`` pops from the first non-empty list in key order, like Redis,
      and polls until its timeout (``0`` waits forever).
    - ``set(..., nx=True)`` answers ``None`` when the key exists, like
      redis-py. ``eval`` runs ``RELEASE_LOCK_SCRIPT`` from
      ``motet.core.distributed.redis_manager`` (compare-and-delete), the
      renew script, and ``motet.core.records.cache.FILL_SCRIPT`` (fill a
      row's copy only at the generation the reader saw) and ``PROJECT_SCRIPT``
      (apply a projection only at a newer revision), the seat registry's
      ``CAS_SCRIPT`` / ``CAD_SCRIPT`` (compare-and-swap, compare-and-delete),
      and raises ``NotImplementedError`` for any other script.
    - ``pin_redis_manager`` patches ``UnifiedRedisManager.get_sync_client`` /
      ``get_client`` and the module-level ``get_sync_redis_client`` /
      ``get_redis_client`` in one go. The manager methods are the seam every
      caller shares (a module that imported a getter by name never sees a
      patch on the redis_manager attribute alone); the async side is
      ``AsyncMemoryRedis``, the same store behind awaited calls, which is
      what the portal facade uses while a command portal is open.
"""

from __future__ import annotations

import copy
import fnmatch
import pickle
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple


class _SortedSet(dict):
    """Member -> score; a distinct type so ``type()`` can tell it from a hash."""


class MemoryRedis:
    """Strings, hashes, sets and sorted sets with TTLs; the subset of redis-py the unit tests use."""

    def __init__(self) -> None:
        self._data: Dict[str, Any] = {}
        self._expires: Dict[str, float] = {}
        self._lists_lock = threading.Lock()
        # stream key -> group -> {"last": the last delivered id, "pending": {id: [consumer, delivered at]},
        # "read": the group's place in the stream's count of entries ever added (None while it has none)}
        self._groups: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._stream_seq = 0
        # Each stream's last generated id (``XINFO STREAM``), which ``XSETID`` may move forward.
        self._stream_last: Dict[str, str] = {}
        # Each stream's count of entries ever added, and the highest id an ``XDEL`` removed (a trim moves neither).
        self._stream_added: Dict[str, int] = {}
        self._stream_max_deleted: Dict[str, str] = {}

    # --- keys ---

    def _alive(self, key: str) -> bool:
        deadline = self._expires.get(key)
        if deadline is not None and time.time() >= deadline:
            self._data.pop(key, None)
            self._expires.pop(key, None)
        return key in self._data

    def exists(self, *keys: str) -> int:
        return sum(1 for k in keys if self._alive(k))

    def unlink(self, *keys: str) -> int:
        return self.delete(*keys)

    def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if self._alive(key):
                removed += 1
            self._data.pop(key, None)
            self._expires.pop(key, None)
            # A stream's groups and last id go with it, as in Valkey.
            self._groups.pop(key, None)
            self._stream_last.pop(key, None)
            self._stream_added.pop(key, None)
            self._stream_max_deleted.pop(key, None)
        return removed

    def flushdb(self) -> bool:
        self._data.clear()
        self._expires.clear()
        self._groups.clear()
        self._stream_last.clear()
        self._stream_added.clear()
        self._stream_max_deleted.clear()
        return True

    def expire(self, key: str, seconds: int) -> bool:
        if not self._alive(key):
            return False
        self._expires[key] = time.time() + int(seconds)
        return True

    def expireat(self, key: str, when: int, nx: bool = False, gt: bool = False) -> bool:
        if not self._alive(key):
            return False
        held = self._expires.get(key)
        if nx and held is not None:
            return False
        if gt and (held is None or float(when) <= held):
            return False  # like Valkey: a key with no expiry counts as never expiring
        self._expires[key] = float(when)
        return True

    def persist(self, key: str) -> bool:
        if not self._alive(key):
            return False
        return self._expires.pop(key, None) is not None

    def ttl(self, key: str) -> int:
        if not self._alive(key):
            return -2
        deadline = self._expires.get(key)
        return -1 if deadline is None else max(0, int(round(deadline - time.time())))

    def pttl(self, key: str) -> int:
        if not self._alive(key):
            return -2
        deadline = self._expires.get(key)
        return -1 if deadline is None else max(0, int(round((deadline - time.time()) * 1000)))

    def dump(self, key: str) -> Optional[bytes]:
        """A serialized copy of the key's value (this fixture's own format, read back only by ``restore``)."""
        return pickle.dumps(copy.deepcopy(self._data[key])) if self._alive(key) else None

    def restore(self, key: str, ttl: int, value: bytes, replace: bool = False, **_kwargs: Any) -> bool:
        if self._alive(key) and not replace:
            raise ValueError("BUSYKEY Target key name already exists.")
        self._data[key] = pickle.loads(value)
        self._expires.pop(key, None)
        if int(ttl) > 0:
            self._expires[key] = time.time() + int(ttl) / 1000.0
        return True

    def type(self, key: str) -> str:
        if not self._alive(key):
            return "none"
        value = self._data[key]
        if isinstance(value, _SortedSet):
            return "zset"
        if isinstance(value, list):
            return "stream" if value and isinstance(value[0], tuple) else "list"
        return "hash" if isinstance(value, dict) else "set" if isinstance(value, set) else "string"

    def scan_iter(self, match: str = "*", count: Optional[int] = None, **_kwargs: Any) -> Iterator[str]:
        for key in list(self._data):
            if self._alive(key) and fnmatch.fnmatchcase(key, match):
                yield key

    def scan(self, cursor: int = 0, match: str = "*", count: Optional[int] = None,
             **_kwargs: Any) -> Tuple[int, List[str]]:
        """One pass: every matching key and cursor 0."""
        return 0, list(self.scan_iter(match=match))

    def rename(self, src: str, dst: str) -> bool:
        if not self._alive(src):
            raise KeyError(f"no such key {src!r}")
        self._data[dst] = self._data.pop(src)
        self._expires.pop(dst, None)
        if src in self._expires:
            self._expires[dst] = self._expires.pop(src)
        return True

    def pipeline(self, transaction: bool = True) -> "_Pipeline":
        return _Pipeline(self)

    def ping(self) -> bool:
        return True

    # --- strings ---

    def get(self, key: str) -> Any:
        value = self._data.get(key) if self._alive(key) else None
        return value if isinstance(value, (str, bytes)) else None

    def mget(self, keys: List[str]) -> List[Optional[str]]:
        return [self.get(k) for k in keys]

    def set(self, key: str, value: Any, ex: Optional[int] = None, nx: bool = False,
            exat: Optional[int] = None) -> Optional[bool]:
        if nx and self._alive(key):
            return None
        self._data[key] = bytes(value) if isinstance(value, (bytes, bytearray)) else str(value)
        self._expires.pop(key, None)
        if ex:
            self.expire(key, ex)
        if exat:
            self.expireat(key, exat)
        return True

    def setex(self, key: str, seconds: int, value: Any) -> bool:
        return self.set(key, value, ex=seconds)

    def incr(self, key: str, amount: int = 1) -> int:
        value = int(self.get(key) or 0) + int(amount)
        self._data[key] = str(value)
        return value

    def decr(self, key: str, amount: int = 1) -> int:
        return self.incr(key, -int(amount))

    def incrbyfloat(self, key: str, amount: float = 1.0) -> float:
        value = float(self.get(key) or 0.0) + float(amount)
        self._data[key] = repr(value)
        return value

    # --- hashes ---

    def _hash(self, key: str) -> Dict[str, str]:
        if not self._alive(key):
            self._data[key] = {}
        return self._data[key]

    def hset(self, key: str, field: Optional[str] = None, value: Any = None,
             mapping: Optional[Dict[str, Any]] = None) -> int:
        target = self._hash(key)
        items = dict(mapping or {})
        if field is not None:
            items[field] = value
        added = sum(1 for f in items if f not in target)
        target.update({str(f): (bytes(v) if isinstance(v, (bytes, bytearray)) else str(v)) for f, v in items.items()})
        return added

    def hsetnx(self, key: str, field: str, value: Any) -> int:
        target = self._hash(key)
        if str(field) in target:
            return 0
        target[str(field)] = bytes(value) if isinstance(value, (bytes, bytearray)) else str(value)
        return 1

    def hget(self, key: str, field: str) -> Optional[str]:
        return (self._data.get(key) or {}).get(field) if self._alive(key) else None

    def hmget(self, key: str, *fields: Any) -> List[Optional[str]]:
        names: List[str] = []
        for field in fields:
            names.extend(field if isinstance(field, (list, tuple)) else [field])
        row = self.hgetall(key)
        return [row.get(str(name)) for name in names]

    def hgetall(self, key: str) -> Dict[str, str]:
        return dict(self._data.get(key) or {}) if self._alive(key) else {}

    def hlen(self, key: str) -> int:
        return len(self._data.get(key) or {}) if self._alive(key) else 0

    def hdel(self, key: str, *fields: str) -> int:
        if not self._alive(key):
            return 0
        target = self._data[key]
        removed = sum(1 for f in fields if target.pop(f, None) is not None)
        if not target:
            self.delete(key)
        return removed

    def hincrby(self, key: str, field: str, amount: int = 1) -> int:
        target = self._hash(key)
        value = int(target.get(field) or 0) + int(amount)
        target[field] = str(value)
        return value

    def hincrbyfloat(self, key: str, field: str, amount: float = 1.0) -> float:
        target = self._hash(key)
        value = float(target.get(field) or 0) + float(amount)
        target[field] = repr(value)
        return value

    def hexists(self, key: str, field: str) -> bool:
        return self.hget(key, field) is not None

    def hkeys(self, key: str) -> List[str]:
        return list(self.hgetall(key))

    # --- lists ---

    def lpush(self, key: str, *values: Any) -> int:
        with self._lists_lock:
            if not self._alive(key):
                self._data[key] = []
            target = self._data[key]
            for value in values:
                target.insert(0, str(value))
            return len(target)

    def lpop(self, key: str) -> Optional[str]:
        with self._lists_lock:
            if not self._alive(key):
                return None
            items = self._data[key]
            value = items.pop(0) if items else None
            if not items:
                self._data.pop(key, None)
                self._expires.pop(key, None)
            return value

    def blpop(self, keys: Any, timeout: float = 0) -> Optional[Tuple[str, str]]:
        names = [keys] if isinstance(keys, str) else list(keys)
        deadline = time.time() + float(timeout) if timeout else None
        while True:
            for key in names:
                value = self.lpop(key)
                if value is not None:
                    return key, value
            if deadline is not None and time.time() >= deadline:
                return None
            time.sleep(0.005)

    def lrange(self, key: str, start: int, stop: int) -> List[str]:
        items = list(self._data.get(key) or []) if self._alive(key) else []
        stop = len(items) - 1 if int(stop) == -1 else int(stop)
        return items[int(start):stop + 1]

    def rpush(self, key: str, *values: Any) -> int:
        with self._lists_lock:
            if not self._alive(key):
                self._data[key] = []
            target = self._data[key]
            target.extend(str(v) for v in values)
            return len(target)

    def llen(self, key: str) -> int:
        return len(self._data.get(key) or []) if self._alive(key) else 0

    def lset(self, key: str, index: int, value: Any) -> bool:
        with self._lists_lock:
            items = self._data.get(key) if self._alive(key) else None
            if items is None or not -len(items) <= int(index) < len(items):
                raise ValueError("index out of range")
            items[int(index)] = str(value)
            return True

    def lindex(self, key: str, index: int) -> Optional[str]:
        items = list(self._data.get(key) or []) if self._alive(key) else []
        try:
            return items[int(index)]
        except IndexError:
            return None

    def ltrim(self, key: str, start: int, stop: int) -> bool:
        with self._lists_lock:
            if not self._alive(key):
                return True
            items = self._data[key]
            n = len(items)
            lo = int(start) if int(start) >= 0 else max(0, n + int(start))
            hi = int(stop) if int(stop) >= 0 else n + int(stop)
            kept = items[lo:hi + 1]
            if kept:
                self._data[key] = kept
            else:
                self._data.pop(key, None)
                self._expires.pop(key, None)
            return True

    # --- sets ---

    def _set(self, key: str) -> Set[str]:
        if not self._alive(key):
            self._data[key] = set()
        return self._data[key]

    def sadd(self, key: str, *members: str) -> int:
        target = self._set(key)
        added = sum(1 for m in members if m not in target)
        target.update(str(m) for m in members)
        return added

    def srem(self, key: str, *members: str) -> int:
        if not self._alive(key):
            return 0
        target = self._data[key]
        removed = sum(1 for m in members if m in target)
        target.difference_update(members)
        if not target:
            self.delete(key)
        return removed

    def sismember(self, key: str, member: str) -> bool:
        return self._alive(key) and member in self._data[key]

    def smembers(self, key: str) -> Set[str]:
        return set(self._data.get(key) or set()) if self._alive(key) else set()

    # --- sorted sets ---

    def _zset(self, key: str) -> _SortedSet:
        if not self._alive(key):
            self._data[key] = _SortedSet()
        return self._data[key]

    def zadd(self, key: str, mapping: Dict[str, float], nx: bool = False, xx: bool = False) -> int:
        target = self._zset(key)
        added = 0 if xx else sum(1 for m in mapping if str(m) not in target)
        target.update({str(m): float(score) for m, score in mapping.items()
                       if not (nx and str(m) in target) and not (xx and str(m) not in target)})
        if not target:
            self.delete(key)
        return added

    def zrem(self, key: str, *members: str) -> int:
        if not self._alive(key):
            return 0
        target = self._data[key]
        removed = sum(1 for m in members if target.pop(str(m), None) is not None)
        if not target:
            self.delete(key)
        return removed

    def zscore(self, key: str, member: str) -> Optional[float]:
        return (self._data.get(key) or {}).get(member) if self._alive(key) else None

    def zcard(self, key: str) -> int:
        return len(self._data[key]) if self._alive(key) else 0

    def _zslice(self, key: str, start: int, stop: int, reverse: bool) -> List[str]:
        if not self._alive(key):
            return []
        ordered = [m for m, _ in sorted(self._data[key].items(), key=lambda kv: (kv[1], kv[0]), reverse=reverse)]
        stop = len(ordered) + stop if stop < 0 else stop
        return ordered[start : stop + 1]  # Redis ranges include ``stop``

    def zrange(self, key: str, start: int, stop: int, withscores: bool = False) -> Any:
        members = self._zslice(key, int(start), int(stop), reverse=False)
        if not withscores:
            return members
        return [(m, self.zscore(key, m)) for m in members]

    def zrevrange(self, key: str, start: int, stop: int) -> List[str]:
        return self._zslice(key, int(start), int(stop), reverse=True)

    # --- streams (append and read back; no consumer groups) ---

    def xadd(self, key: str, fields: Dict[str, Any], maxlen: Optional[int] = None, **_kw: Any) -> Optional[str]:
        alive = self._alive(key)  # an expired stream is gone; XADD starts a new one with no TTL
        if _kw.get("nomkstream") and not alive:
            return None  # NOMKSTREAM: nothing is added to a stream that does not exist
        entries = self._data.setdefault(key, [])
        self._stream_seq += 1
        entry_id = str(_kw.get("id") or "")
        if not entry_id or entry_id == "*":
            entry_id = f"{int(time.time() * 1000)}-{self._stream_seq}"
            last = self._stream_last.get(key)
            if last and self._id_key(last) >= self._id_key(entry_id):
                ms, _, seq = last.partition("-")
                entry_id = f"{ms}-{int(seq or 0) + 1}"
        entries.append((entry_id, {str(k): str(v) for k, v in fields.items()}))
        self._stream_last[key] = entry_id
        self._stream_added[key] = self._stream_added.get(key, 0) + 1
        if maxlen is not None and len(entries) > int(maxlen):
            del entries[: len(entries) - int(maxlen)]
        return entry_id

    def xrange(self, key: str, min: str = "-", max: str = "+", count: Optional[int] = None) -> List[Any]:
        entries = list(self._data.get(key) or []) if self._alive(key) else []
        return entries[:count] if count else entries

    def xdel(self, key: str, *ids: str) -> int:
        entries = self._data.get(key) or []
        kept = [entry for entry in entries if entry[0] not in ids]
        self._data[key] = kept
        gone = [entry[0] for entry in entries if entry[0] in ids]
        if gone:
            top = max(gone + [self._stream_max_deleted.get(key, "0-0")], key=self._id_key)
            self._stream_max_deleted[key] = top
        return len(gone)

    def xlen(self, key: str) -> int:
        return len(self._data.get(key) or []) if self._alive(key) else 0

    def xtrim(self, key: str, maxlen: int, **_kw: Any) -> int:
        """Drop the oldest entries past ``maxlen``. Like Valkey, a trim changes no count: not the stream's, not a group's."""
        entries = self._data.get(key) or []
        drop = max(0, len(entries) - int(maxlen))
        if drop:
            self._data[key] = entries[drop:]
        return drop

    def xinfo_stream(self, key: str) -> Dict[str, Any]:
        """The stream's length, ids and counts, as ``XINFO STREAM`` names them."""
        entries = (self._data.get(key) or []) if self._alive(key) else []
        return {"length": len(entries), "last-generated-id": self._stream_last.get(key, "0-0"),
                "entries-added": self._stream_added.get(key, 0),
                "max-deleted-entry-id": self._stream_max_deleted.get(key, "0-0"),
                "recorded-first-entry-id": entries[0][0] if entries else "0-0",
                "first-entry": entries[0] if entries else None, "last-entry": entries[-1] if entries else None}

    def _read_count_at(self, key: str, entry_id: str) -> Optional[int]:
        """An id's place in the stream's count of entries ever added, where Valkey can tell it; None where it cannot.

        The last id's place is the count; an id before the first entry sits
        just under the entries the stream holds, and the first entry's is
        one more, when no ``XDEL`` left a hole among them. Anything else
        (an id before a deleted entry, or between the first and the last)
        is unknown.
        """
        added = self._stream_added.get(key, 0)
        entries = self._data.get(key) or []
        at, last = self._id_key(entry_id), self._id_key(self._stream_last.get(key, "0-0"))
        max_deleted = self._id_key(self._stream_max_deleted.get(key, "0-0"))
        if not added:
            return 0
        if not entries and at <= last:
            return added
        if at != (0, 0) and at < max_deleted:
            return None
        if at == last:
            return added
        if at > last:
            return None
        first = self._id_key(entries[0][0])
        if max_deleted == (0, 0) or max_deleted < first:
            if at < first:
                return added - len(entries)
            if at == first:
                return added - len(entries) + 1
        return None

    def _counts_on(self, key: str, state: Dict[str, Any], delivering: bool = False) -> bool:
        """Whether Valkey goes by the group's own read count: it has one, and no ``XDEL`` reached its last id or past it.

        When ``delivering`` an entry the count is also set aside once the
        stream's first entry is past the group's last id (the entries
        between were trimmed, or deleted), which is what puts a group's
        count right on its first read after a trim.
        """
        entries = self._data.get(key) or []
        if state.get("read") is None:
            return False
        last = self._id_key(state["last"])
        max_deleted = self._id_key(self._stream_max_deleted.get(key, "0-0"))
        if entries and max_deleted != (0, 0) and last <= max_deleted:
            return False
        return not (delivering and entries and last < self._id_key(entries[0][0]))

    def execute_command(self, *args: Any) -> Any:
        """The raw commands the runtime sends without a client method: ``XSETID``."""
        name = str(args[0]).upper()
        if name == "XSETID":
            key, new_id = str(args[1]), str(args[2])
            if self._id_key(new_id) < self._id_key(self._stream_last.get(key, "0-0")):
                raise ValueError("ERR The ID specified in XSETID is smaller than the target stream top item")
            self._stream_last[key] = new_id
            return True
        raise NotImplementedError(f"MemoryRedis does not run {name}")

    def xinfo_groups(self, key: str) -> List[Dict[str, Any]]:
        """Each group's name, last-delivered-id, pending count, entries-read and lag, as Valkey answers them.

        ``lag`` is the stream's count of entries added less the group's
        place in it. After a trim past entries the group had not read it
        stays a number (the group's place does not move); it is None only
        where the place cannot be told, as after an ``XDEL`` of an unread
        entry.
        """
        added = self._stream_added.get(key, 0)
        out = []
        for name, state in (self._groups.get(key) or {}).items():
            read = state.get("read") if self._counts_on(key, state) else self._read_count_at(key, state["last"])
            out.append({"name": name, "last-delivered-id": state["last"], "pending": len(state["pending"]),
                        "entries-read": state.get("read"),
                        "lag": 0 if not added else None if read is None else added - read})
        return out

    @staticmethod
    def _id_key(entry_id: str) -> Tuple[int, int]:
        ms, _, seq = str(entry_id).partition("-")
        return int(ms or 0), int(seq or 0)

    def xgroup_create(self, key: str, group: str, id: str = "$", mkstream: bool = False) -> bool:
        if key not in self._data:
            if not mkstream:
                raise RuntimeError("ERR The XGROUP subcommand requires the key to exist")
            self._data[key] = []
        groups = self._groups.setdefault(key, {})
        if group in groups:
            raise RuntimeError("BUSYGROUP Consumer Group name already exists")
        # A new group has no place in the stream's count until its first read.
        last = self._stream_last.get(key, "0-0") if id == "$" else "0-0" if id == "0" else str(id)
        groups[group] = {"last": last, "pending": {}, "read": None}
        return True

    def xreadgroup(self, group: str, consumer: str, streams: Dict[str, str], count: Optional[int] = None,
                   **_kw: Any) -> List[Any]:
        out = []
        for key, start in streams.items():
            state = (self._groups.get(key) or {}).get(group)
            if state is None:
                raise RuntimeError("NOGROUP No such key or consumer group")
            entries = {eid: fields for eid, fields in (self._data.get(key) or [])}
            items: List[Any] = []
            if str(start) == ">":
                last = self._id_key(state["last"])
                for eid, fields in self._data.get(key) or []:
                    if self._id_key(eid) > last:
                        items.append((eid, dict(fields)))
                        state["pending"][eid] = [consumer, time.time()]
                        # The group's count goes up by one while Valkey trusts it, and is taken from the
                        # stream otherwise: a read past a trim or a deletion puts it right, or leaves it unknown.
                        if self._counts_on(key, state, delivering=True):
                            state["read"] += 1
                        elif self._stream_added.get(key, 0):
                            state["read"] = self._read_count_at(key, eid)
                        state["last"] = eid
                        if count and len(items) >= int(count):
                            break
            else:
                after = self._id_key(start)
                mine = sorted((eid for eid, (owner, _t) in state["pending"].items()
                               if owner == consumer and self._id_key(eid) > after), key=self._id_key)
                for eid in mine[: int(count) if count else None]:
                    items.append((eid, dict(entries[eid]) if eid in entries else {}))
            if items:
                out.append((key, items))
        return out

    def xack(self, key: str, group: str, *ids: str) -> int:
        pending = ((self._groups.get(key) or {}).get(group) or {}).get("pending") or {}
        return sum(1 for eid in ids if pending.pop(eid, None) is not None)

    def xautoclaim(self, key: str, group: str, consumer: str, min_idle_time: int, start_id: str = "0-0",
                   count: Optional[int] = None, justid: bool = False) -> List[Any]:
        """Give ``consumer`` the pending entries idle for ``min_idle_time`` ms, from ``start_id``, ``count`` at most.

        Like Valkey: whoever holds an entry, the caller included; an entry
        the stream no longer holds is dropped from the pending list instead
        and named in the reply's third part, and counts toward ``count``
        all the same. The cursor is the next pending id when the call
        stopped at its count, ``0-0`` when it reached the end.
        """
        state = (self._groups.get(key) or {}).get(group) or {"pending": {}}
        entries = {eid: fields for eid, fields in (self._data.get(key) or [])}
        now, claimed, deleted, cursor = time.time(), [], [], "0-0"
        for eid, (_owner, at) in sorted(state["pending"].items(), key=lambda kv: self._id_key(kv[0])):
            if self._id_key(eid) < self._id_key(start_id) or (now - at) * 1000 < int(min_idle_time):
                continue
            if count and len(claimed) + len(deleted) >= int(count):
                cursor = eid
                break
            if eid in entries:
                state["pending"][eid] = [consumer, now]
                claimed.append(eid)
            else:
                del state["pending"][eid]
                deleted.append(eid)
        # redis-py answers the claimed ids alone for JUSTID, and [cursor, entries, deleted ids] otherwise.
        if justid:
            return claimed
        return [cursor, [(eid, dict(entries[eid])) for eid in claimed], deleted]

    def zrangebyscore(self, key: str, low: Any, high: Any, start: Optional[int] = None,
                      num: Optional[int] = None, withscores: bool = False) -> List[Any]:
        """Members scored from ``low`` up to ``high``; a bound written ``(n`` leaves ``n`` out."""
        def _bound(value: Any) -> Tuple[float, bool]:
            text = str(value)
            open_bound = text.startswith("(")
            text = text.lstrip("(")
            number = float("-inf") if text == "-inf" else float("inf") if text in ("+inf", "inf") else float(text)
            return number, open_bound

        (lo, lo_open), (hi, hi_open) = _bound(low), _bound(high)
        members = (self._data.get(key) or {}) if self._alive(key) else {}
        found = [(m, score) for m, score in sorted(members.items(), key=lambda kv: (kv[1], kv[0]))
                 if (lo < score if lo_open else lo <= score) and (score < hi if hi_open else score <= hi)]
        if start is not None and num is not None:
            found = found[int(start):int(start) + int(num)]
        return found if withscores else [m for m, _score in found]

    def zrevrangebyscore(self, key: str, high: Any, low: Any, start: Optional[int] = None,
                         num: Optional[int] = None) -> List[str]:
        """Members scored from ``high`` down to ``low``; a bound written ``(n`` leaves ``n`` out."""
        def _bound(value: Any) -> Tuple[float, bool]:
            text = str(value)
            open_bound = text.startswith("(")
            text = text.lstrip("(")
            number = float("-inf") if text == "-inf" else float("inf") if text in ("+inf", "inf") else float(text)
            return number, open_bound

        (hi, hi_open), (lo, lo_open) = _bound(high), _bound(low)
        members = (self._data.get(key) or {}) if self._alive(key) else {}
        found = [m for m, score in sorted(members.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
                 if (lo < score if lo_open else lo <= score) and (score < hi if hi_open else score <= hi)]
        if start is not None and num is not None:
            found = found[int(start):int(start) + int(num)]
        return found

    def zremrangebyscore(self, key: str, low: Any, high: Any) -> int:
        stale = self.zrangebyscore(key, low, high)
        return self.zrem(key, *stale) if stale else 0

    # --- scripts ---

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        from motet.core.distributed.redis_manager import RELEASE_LOCK_SCRIPT, RENEW_LOCK_SCRIPT
        from motet.core.records.cache import FILL_SCRIPT, PROJECT_SCRIPT

        if script == PROJECT_SCRIPT:
            rev_key, targets = keys_and_args[0], list(keys_and_args[1:int(numkeys)])
            revision, *rest = keys_and_args[int(numkeys):]
            if int(self.get(rev_key) or 0) >= int(revision):
                return 0
            for key in targets:
                kind, count, rest = rest[0], int(rest[1]), rest[2:]
                values, rest = rest[:count], rest[count:]
                if kind == "h":
                    self.delete(key)
                    if values:
                        self.hset(key, mapping=dict(zip(values[0::2], values[1::2])))
                elif kind == "d":
                    self.delete(key)
                elif kind == "s":
                    self.set(key, values[0])
                elif kind == "S":
                    self.delete(key)
                    if values:
                        self.sadd(key, *values)
                elif kind == "z":
                    self.delete(key)
                    if values:
                        self.zadd(key, {m: float(sc) for sc, m in zip(values[0::2], values[1::2])})
                elif kind == "+":
                    self.sadd(key, *values)
                elif kind == "-":
                    self.srem(key, *values)
                elif kind == "f":
                    self.hset(key, mapping=dict(zip(values[0::2], values[1::2])))
                elif kind == "x":
                    self.hdel(key, *values)
            self.set(rev_key, str(revision))
            return 1
        if script == FILL_SCRIPT:
            generation, targets = keys_and_args[0], list(keys_and_args[1:int(numkeys)])
            seen, ttl, *rest = keys_and_args[int(numkeys):]
            if (self.get(generation) or "") != str(seen):
                return 0
            for key in targets:
                kind, count, rest = rest[0], int(rest[1]), rest[2:]
                values, rest = rest[:count], rest[count:]
                self.delete(key)
                if kind == "h":
                    if values:
                        self.hset(key, mapping=dict(zip(values[0::2], values[1::2])))
                else:
                    self.set(key, values[0])
                if int(ttl) > 0:
                    self.expire(key, int(ttl))
            return 1
        from motet.core.distributed.seats.registry import CAD_SCRIPT, CAS_SCRIPT

        if script == CAS_SCRIPT:
            key, (expected, value, ttl) = keys_and_args[0], keys_and_args[int(numkeys):int(numkeys) + 3]
            current = self.get(key)
            if (current is not None) if expected == "" else (current != str(expected)):
                return 0
            self.set(key, value, ex=int(ttl) if str(ttl) else None)
            return 1
        if script == CAD_SCRIPT:
            key, expected = keys_and_args[0], keys_and_args[int(numkeys)]
            if self.get(key) != str(expected):
                return 0
            return self.delete(key)
        from motet.core.distributed.seats.keep_awake import HOLD_CAS_SCRIPT

        if script == HOLD_CAS_SCRIPT:
            import json

            key, (seat, hold_id, value) = keys_and_args[0], keys_and_args[int(numkeys):int(numkeys) + 3]
            raw = self.hget(key, seat)
            try:
                held = json.loads(raw) if raw is not None else None
            except ValueError:
                held = None
            if not isinstance(held, dict) or held.get("hold_id") != hold_id:
                return 0
            if value == "":
                self.hdel(key, seat)
            else:
                self.hset(key, seat, value)
            return 1
        if script not in (RELEASE_LOCK_SCRIPT, RENEW_LOCK_SCRIPT):
            raise NotImplementedError(
                "MemoryRedis.eval runs only RELEASE_LOCK_SCRIPT, RENEW_LOCK_SCRIPT, the records FILL_SCRIPT / PROJECT_SCRIPT, "
                "the seat registry's CAS_SCRIPT / CAD_SCRIPT and the keep-awake's HOLD_CAS_SCRIPT"
            )
        key, token = keys_and_args[0], keys_and_args[int(numkeys)]
        if self.get(key) != str(token):
            return 0
        if script == RENEW_LOCK_SCRIPT:
            return int(self.expire(key, int(keys_and_args[int(numkeys) + 1])))
        return self.delete(key)


class _Pipeline:
    """Queues calls and runs them in order on ``execute`` (no isolation needed in tests).

    ``watch`` puts it in immediate mode, as redis-py does: calls answer at once until
    ``multi``. A test that wants a conflict sets ``watch_error`` to the number of
    executes that raise ``redis.exceptions.WatchError``.
    """

    watch_error = 0

    def __init__(self, redis: MemoryRedis) -> None:
        self._redis = redis
        self._calls: List[Any] = []
        self._immediate = False

    def __enter__(self) -> "_Pipeline":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.reset()

    def watch(self, *keys: Any) -> None:
        self._immediate = True

    def multi(self) -> None:
        self._immediate = False

    def reset(self) -> None:
        self._calls, self._immediate = [], False

    def __getattr__(self, name: str):
        method = getattr(self._redis, name)
        if self._immediate:
            return method

        def _queue(*args: Any, **kwargs: Any) -> "_Pipeline":
            self._calls.append((method, args, kwargs))
            return self

        return _queue

    def execute(self, raise_on_error: bool = True) -> List[Any]:
        calls, self._calls = self._calls, []
        if _Pipeline.watch_error > 0:
            from redis.exceptions import WatchError

            _Pipeline.watch_error -= 1
            raise WatchError("Watched variable changed.")
        replies: List[Any] = []
        for method, args, kwargs in calls:
            try:
                replies.append(method(*args, **kwargs))
            except Exception as exc:
                if raise_on_error:
                    raise
                replies.append(exc)  # as redis-py: an error reply stands in the list
        return replies


class _AsyncPipeline:
    """The async client's pipeline: buffers like the sync one, awaits on ``execute``."""

    def __init__(self, pipe: _Pipeline) -> None:
        self._pipe = pipe

    def __getattr__(self, name: str):
        queue = getattr(self._pipe, name)

        def _chain(*args: Any, **kwargs: Any) -> "_AsyncPipeline":
            queue(*args, **kwargs)
            return self

        return _chain

    async def execute(self) -> List[Any]:
        return self._pipe.execute()


class AsyncMemoryRedis:
    """Async facade over a ``MemoryRedis``: every command is awaited, the store is shared."""

    def __init__(self, redis: MemoryRedis) -> None:
        self._redis = redis

    def pipeline(self, transaction: bool = True) -> _AsyncPipeline:
        return _AsyncPipeline(self._redis.pipeline(transaction))

    def __getattr__(self, name: str):
        sync_op = getattr(self._redis, name)

        async def _call(*args: Any, **kwargs: Any) -> Any:
            return sync_op(*args, **kwargs)

        return _call


def pin_redis_manager(monkeypatch: Any, redis: MemoryRedis) -> AsyncMemoryRedis:
    """Make ``redis`` the only Redis the redis_manager hands out for the test.

    Patches the manager's ``get_sync_client`` / ``get_client`` (the seam every
    caller shares) and the module-level ``get_sync_redis_client`` /
    ``get_redis_client`` (for callers that resolve them late). Returns the
    async facade so a test can hand it to an async caller directly.
    """
    from motet.core.distributed import redis_manager

    async_redis = AsyncMemoryRedis(redis)
    monkeypatch.setattr(redis_manager.UnifiedRedisManager, "get_sync_client", lambda self, client_id="default": redis)
    monkeypatch.setattr(redis_manager.UnifiedRedisManager, "get_client", lambda self, client_id="default": async_redis)
    monkeypatch.setattr(redis_manager, "get_sync_redis_client", lambda client_id="default": redis)
    monkeypatch.setattr(redis_manager, "get_redis_client", lambda client_id="default": async_redis)
    return async_redis




# The tenants unit tests use: a test that is not about a lost Valkey marks them whole.
TEST_TENANTS = ("acme", "globex", "a", "operator", "platform")


def mark_records_whole(redis: "MemoryRedis", *tenant_ids: str) -> "MemoryRedis":
    """Mark each tenant's working state whole (its ``{T}:kv:built`` marker set), as it is from the tenant's
    creation on; revocation and tombstone checks fail closed without it."""
    from motet.core.records.change_log import mark_built

    for tenant_id in tenant_ids or TEST_TENANTS:
        mark_built(redis, tenant_id)
    return redis


__all__ = ["AsyncMemoryRedis", "MemoryRedis", "TEST_TENANTS", "mark_records_whole", "pin_redis_manager"]
