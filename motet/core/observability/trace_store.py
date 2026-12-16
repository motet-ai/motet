"""
Motet - Trace Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Request traces for local debugging. With ``MOTET_TRACE_ENABLED`` on, the
    HTTP middleware records a start and an end event for every API request
    (chat adds its final reply), one JSONL file per trace under
    ``MOTET_TRACE_DIR`` (default ``traces``), or one Redis list per trace
    when ``MOTET_TRACE_BACKEND=redis``. ``GET /api/v1/debug/traces.json``,
    ``GET /api/v1/debug/traces/{trace_id}.json`` and ``motet traces``
    read them back.

Dependencies:
    - redis (optional): the Redis backend
    - motet.core.workers.concurrency_primitives: the background prune thread
    - structlog: prune results and failures
    - motet.core.utils.env: the enable flag and the retention settings

Usage:
    from motet.core.observability import trace_store as tracing

    tracing.start_trace(trace_id, {"path": "/api/v1/chat"})
    tracing.record_event(trace_id, {"kind": "chat_final", "content_len": 42})
    tracing.end_trace(trace_id, {"status": 200})
    recent = tracing.list_traces(limit=10)
    events = tracing.load_trace(trace_id)

Notes:
    - Retention: a trace older than ``MOTET_TRACE_RETENTION_HOURS`` (default
      24) is removed, and beyond ``MOTET_TRACE_MAX_TRACES`` (default 5000)
      the oldest go first. A write starts a background prune at most once a
      minute per process (never two at once), so a stack recording every
      request stays bounded and no request waits on the filesystem.
    - A Redis write that fails falls back to the file backend.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

import structlog

from motet.core.utils.env import env_flag, env_float, env_int

logger = structlog.get_logger(__name__)

# How often one process starts a background prune of old traces.
_PRUNE_INTERVAL_SECONDS = 60.0
_last_prune = 0.0
_pruning = False


def _trace_dir() -> Path:
    directory = os.getenv("MOTET_TRACE_DIR") or "traces"
    p = Path(directory)
    p.mkdir(parents=True, exist_ok=True)
    return p


def enabled() -> bool:
    return env_flag("MOTET_TRACE_ENABLED")


def _trace_path(trace_id: str) -> Path:
    return _trace_dir() / f"{trace_id}.jsonl"


def _backend() -> str:
    return (os.getenv("MOTET_TRACE_BACKEND") or "file").lower()


def _retention_seconds() -> float:
    return max(0.0, env_float("MOTET_TRACE_RETENTION_HOURS", 24.0)) * 3600.0


def _max_traces() -> int:
    return max(1, env_int("MOTET_TRACE_MAX_TRACES", 5000))


# --- Redis backend helpers (optional) ---
_redis_client = None


def _get_redis():
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    url = os.getenv("MOTET_TRACE_REDIS_URL") or os.getenv("MOTET_REDIS_URL")
    if not url:
        return None
    try:
        import redis  # type: ignore

        _redis_client = redis.Redis.from_url(url)
        return _redis_client
    except Exception:
        return None


def _redis_prefix() -> str:
    return os.getenv("MOTET_TRACE_REDIS_PREFIX") or "motet:trace:"


def _redis_key(trace_id: str) -> str:
    return f"{_redis_prefix()}{trace_id}"


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def start_trace(trace_id: str, metadata: Dict[str, Any]) -> None:
    if not enabled():
        return
    record_event(trace_id, {"kind": "start", "metadata": metadata})


def end_trace(trace_id: str, summary: Optional[Dict[str, Any]] = None) -> None:
    if not enabled():
        return
    record_event(trace_id, {"kind": "end", "summary": summary or {}})


def record_event(trace_id: str, event: Dict[str, Any]) -> None:
    if not enabled():
        return
    payload = {"ts": time.time(), **event}
    if _backend() == "redis":
        r = _get_redis()
        if r is not None:
            try:
                rs = cast(Any, r)
                rs.rpush(_redis_key(trace_id), json.dumps(payload, ensure_ascii=False))
                rs.zadd(_redis_prefix() + "idx", {trace_id: time.time()})
                _maybe_prune()
                return
            except Exception:
                pass  # fallback to file backend
    # default file backend
    path = _trace_path(trace_id)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    _maybe_prune()


def _maybe_prune() -> None:
    """Start a background prune at most once per interval, never two at once.

    The write path runs on the API's event loop; a prune lists and deletes
    files, which over a bind mount can take seconds, so it never runs inline.
    """
    global _last_prune, _pruning
    now = time.time()
    if _pruning or now - _last_prune < _PRUNE_INTERVAL_SECONDS:
        return
    _last_prune = now
    _pruning = True
    _start_prune(now)


def _start_prune(now: float) -> None:
    from motet.core.workers.concurrency_primitives import WorkerThread

    WorkerThread(target=_prune_in_background, args=(now,), daemon=True).start()


def _prune_in_background(now: float) -> None:
    global _pruning
    try:
        removed = prune_traces(now)
        if removed:
            logger.info("trace_store_pruned", removed=removed, backend=_backend())
    except Exception as e:
        logger.warning("trace_store_prune_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
    finally:
        _pruning = False


def prune_traces(now: Optional[float] = None) -> int:
    """Remove traces past the retention window, then the oldest beyond the cap; return how many."""
    now = time.time() if now is None else now
    cutoff = now - _retention_seconds()
    keep = _max_traces()
    if _backend() == "redis":
        r = _get_redis()
        if r is not None:
            try:
                return _prune_redis(cast(Any, r), cutoff, keep)
            except Exception:
                pass  # fallback writes land in the file backend; prune it instead
    return _prune_files(cutoff, keep)


def _prune_files(cutoff: float, keep: int) -> int:
    entries = []
    with os.scandir(_trace_dir()) as it:
        for entry in it:
            if not entry.name.endswith(".jsonl"):
                continue
            try:
                entries.append((entry.stat().st_mtime, entry.path))
            except FileNotFoundError:
                continue  # another process removed it
    entries.sort(reverse=True)
    doomed = [path for rank, (mtime, path) in enumerate(entries) if rank >= keep or mtime < cutoff]
    for path in doomed:
        Path(path).unlink(missing_ok=True)
    return len(doomed)


def _prune_redis(rs: Any, cutoff: float, keep: int) -> int:
    idx = _redis_prefix() + "idx"
    doomed = {_text(tid) for tid in rs.zrangebyscore(idx, "-inf", cutoff)}
    doomed.update(_text(tid) for tid in rs.zrevrange(idx, keep, -1))
    if doomed:
        rs.delete(*(_redis_key(tid) for tid in doomed))
        rs.zrem(idx, *doomed)
    return len(doomed)


def list_traces(limit: int = 10) -> List[Dict[str, Any]]:
    """Return up to limit recent traces with basic metadata (mtime & size)."""
    if _backend() == "redis":
        r = _get_redis()
        if r is not None:
            try:
                rs = cast(Any, r)
                ids = [_text(tid) for tid in rs.zrevrange(_redis_prefix() + "idx", 0, limit - 1)]
                out: List[Dict[str, Any]] = []
                for tid in ids:
                    try:
                        n = rs.llen(_redis_key(tid))
                        out.append({"trace_id": tid, "bytes": int(n or 0), "modified": 0})
                    except Exception:
                        continue  # skip individual trace metadata on error
                return out
            except Exception:
                pass  # fallback to file backend
    # file fallback
    if not _trace_dir().exists():
        return []
    files = sorted(_trace_dir().glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: List[Dict[str, Any]] = []
    for p in files[:limit]:
        try:
            stat = p.stat()
            out.append({"trace_id": p.stem, "bytes": stat.st_size, "modified": stat.st_mtime})
        except Exception:
            continue  # skip unreadable trace file
    return out


def load_trace(trace_id: str) -> List[Dict[str, Any]]:
    if _backend() == "redis":
        r = _get_redis()
        if r is not None:
            try:
                rs = cast(Any, r)
                items = rs.lrange(_redis_key(trace_id), 0, -1)
                out: List[Dict[str, Any]] = []
                for b in items:
                    try:
                        out.append(json.loads(_text(b)))
                    except Exception:
                        continue  # skip malformed trace event
                return out
            except Exception:
                pass  # fallback to file backend
    # file fallback
    path = _trace_path(trace_id)
    if not path.exists():
        return []
    events: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


__all__ = [
    "enabled",
    "start_trace",
    "end_trace",
    "record_event",
    "list_traces",
    "load_trace",
    "prune_traces",
]




# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    global _redis_client
    client, _redis_client = _redis_client, None
    if client is None:
        return False
    try:
        client.close()
    except Exception:
        pass
    return True


register_snapshot_unsafe("trace_redis", _drop_for_snapshot)
