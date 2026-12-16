"""
Motet - Seat guest: warm the Redis client paths in the golden without Valkey

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    A worker golden sends nothing to Valkey before its cut: it holds no
    credential for the gateway. But the Redis client code a seat runs on
    wake (connect, AUTH, SELECT, registration writes, stream groups, the
    event bus ping) builds one-time state the first time it runs, and when
    that first time is the wake, the user waits for it (about 0.2 s per
    reconnect step on dev). This module runs that code before the cut
    against a throwaway in-process RESP server on the guest's loopback,
    then shuts the server down: the snapshot keeps the warmed code state,
    no socket and no credential, and the gateway never sees the golden.

Dependencies:
    - motet.core.valkey_gateway.resp: RESP framing for the loopback server
    - socket / threading (stdlib)

Usage:
    from motet.core.seat.redis_warmup import warm_redis_paths

    warm_redis_paths(run)   # run() is the wake's reconnect path; env points at the loopback meanwhile

Notes:
    - The server answers every command with a reply of the right type
      (``+OK``, an integer, an empty array, a nil) and never blocks.
    - The environment's Redis URLs are restored afterwards; the caller's
      quiesce drops every client the run built.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from typing import Callable, Dict, List, Optional

from motet.core.valkey_gateway import resp

_URL_VARS = ("MOTET_REDIS_URL", "MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL", "MOTET_TASKIQ_BROKER_URL")
_INTEGER = {
    "hset", "hsetnx", "hdel", "hincrby", "sadd", "srem", "sismember", "exists", "del", "unlink", "expire",
    "pexpire", "publish", "incr", "incrby", "decr", "llen", "xlen", "xack", "zadd", "zrem", "rpush", "lpush",
    "setnx", "persist", "ttl", "pttl",
}
_EMPTY_ARRAY = {"hgetall", "smembers", "keys", "hkeys", "hvals", "lrange", "zrange", "xrange", "xrevrange", "mget",
                "hmget", "scan", "xinfo", "command"}
_NIL = {"get", "hget", "lpop", "rpop", "getdel"}
_NIL_ARRAY = {"xreadgroup", "xread", "blpop", "brpop", "xautoclaim"}


def _hello(args: List[bytes]) -> bytes:
    """A server's HELLO answer, flat pairs for RESP2 or a map for RESP3."""
    proto = 3 if len(args) > 1 and args[1] == b"3" else 2
    pairs = [(b"server", resp.bulk(b"valkey")), (b"version", resp.bulk(b"9.0.0")), (b"proto", resp.integer(proto)),
             (b"id", resp.integer(1)), (b"mode", resp.bulk(b"standalone")), (b"role", resp.bulk(b"master")),
             (b"modules", resp.array([]))]
    if proto == 3:
        return f"%{len(pairs)}\r\n".encode() + b"".join(resp.bulk(k) + v for k, v in pairs)
    return resp.array([item for k, v in pairs for item in (resp.bulk(k), v)])


_MAP = {"hgetall"}
_SET = {"smembers"}


def _reply(args: List[bytes], proto: int = 2) -> bytes:
    """A reply of the right type for ``args``, in the connection's protocol (2 or 3)."""
    name = args[0].decode("utf-8", errors="replace").lower() if args else ""
    null = b"_\r\n" if proto == 3 else None
    if name == "hello":
        return _hello(args)
    if name == "ping":
        return resp.simple("PONG")
    if name == "scan":
        return resp.array([resp.bulk(b"0"), resp.array([])])
    if name in _INTEGER:
        return resp.integer(1 if name in ("hset", "sadd", "expire", "setnx", "hsetnx") else 0)
    if proto == 3 and name in _MAP:
        return b"%0\r\n"
    if proto == 3 and name in _SET:
        return b"~0\r\n"
    if name in _EMPTY_ARRAY or name in _MAP or name in _SET:
        return resp.array([])
    if name in _NIL:
        return null or resp.bulk(None)
    if name in _NIL_ARRAY:
        return null or b"*-1\r\n"
    return resp.simple("OK")


class _LoopbackRedis:
    """A throwaway RESP server on 127.0.0.1 that answers without storing anything."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        self._conns: List[socket.socket] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True, name="golden-redis-warmup")
        self._thread.start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        parser = resp.command_parser()
        proto = 2
        try:
            while not self._stop.is_set():
                data = conn.recv(65536)
                if not data:
                    return
                parser.feed(data)
                replies = []
                for args in parser.commands():
                    if args and args[0].lower() == b"hello" and len(args) > 1:
                        proto = 3 if args[1] == b"3" else 2
                    replies.append(_reply(args, proto))
                out = b"".join(replies)
                if out:
                    conn.sendall(out)
        except OSError:
            return
        finally:
            conn.close()

    def close(self) -> None:
        self._stop.set()
        for conn in list(self._conns):
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self._sock.close()
        self._thread.join(timeout=2)


def warm_redis_paths(run: Callable[[], None], log: Optional[Callable[[str], None]] = None) -> float:
    """Run ``run`` with the Redis URLs pointed at a loopback server; restore them; return seconds."""
    server = _LoopbackRedis()
    saved: Dict[str, Optional[str]] = {name: os.environ.get(name) for name in _URL_VARS}
    url = f"redis://golden:warmup@127.0.0.1:{server.port}/0"
    t0 = time.perf_counter()
    try:
        for name in _URL_VARS:
            os.environ[name] = url
        run()
    except Exception as exc:  # the warm-up is an optimization; the golden goes on without it
        if log:
            log(f"REDIS_WARMUP_WARN {type(exc).__name__}: {exc}")
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        server.close()
    seconds = time.perf_counter() - t0
    if log:
        log(f"REDIS_PATHS_WARMED seconds={seconds:.3f}")
    return seconds


__all__ = ["warm_redis_paths"]
