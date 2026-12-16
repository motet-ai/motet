"""
Motet - Event-loop sampler tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    ``motet.core.workers.loop_sampler`` and ``core.loop_sample``: an idle
    loop reads idle, a loop blocked by Motet code reads busy at that line
    with its lag, the sample runs only inside a command body, only a
    platform process may ask a seat for one, and a profile charges each
    thread's CPU to the stack it was in.

Dependencies:
    - pytest, greenback (the command portal a command body runs in)
    - motet.core.workers.loop_sampler, motet.core.commands.builtin.diagnostics

Usage:
    pytest tests/unit/workers/test_loop_sampler.py -q

Notes:
    - The busy case blocks the loop with ``time.sleep`` inside a task: the
      sampler must see the lag it caused and file it at this file's line
      once this file counts as application code.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from motet.core.workers import loop_sampler

pytestmark = pytest.mark.unit


def _run_in_portal(seconds: float, *, block_s: float = 0.0) -> dict:
    import greenback

    async def main() -> dict:
        await greenback.ensure_portal()

        async def blocker() -> None:
            await asyncio.sleep(0.1)
            _block_the_loop(block_s)

        task = asyncio.create_task(blocker()) if block_s else None
        report = loop_sampler.sample_loop(seconds, every_ms=2, probe_ms=20)
        if task is not None:
            await task
        return report

    return asyncio.run(main())


def _block_the_loop(seconds: float) -> None:
    time.sleep(seconds)


def test_an_idle_loop_reads_idle_with_no_lag() -> None:
    report = _run_in_portal(0.6)
    assert report["samples"] > 50
    assert report["busy_share"] < 0.2
    assert report["lag_ms"]["p50"] < 20
    assert report["lag_ms"]["n"] > 10
    assert {"rss_mib", "open_files", "threads", "loop_tasks", "process_cpu_share"} <= set(report)


def test_a_blocked_loop_reads_busy_with_its_lag_and_the_line_it_is_in(monkeypatch) -> None:
    # This file is not Motet's own code: the block is filed under no Motet frame, unless the app files include it.
    report = _run_in_portal(1.0, block_s=0.5)
    assert report["busy_share"] > 0.3
    assert report["lag_ms"]["max"] >= 300
    assert report["top_sites"][0]["site"] == loop_sampler.NO_SITE
    monkeypatch.setattr("motet.core.workers.loop_blocking.is_app_file", lambda name: name.endswith(__file__.rsplit("/", 1)[-1]))
    sites = [row["site"] for row in _run_in_portal(1.0, block_s=0.5)["top_sites"]]
    assert any(site.startswith("test_loop_sampler.py:") and "_block_the_loop" in site for site in sites), sites


def test_the_sample_runs_only_inside_a_command_body() -> None:
    with pytest.raises(RuntimeError, match="command portal"):
        loop_sampler.sample_loop(0.5)


def test_idle_is_the_selector_wait_and_anything_else_is_busy() -> None:
    assert loop_sampler.classify([("/usr/lib/python3.14/selectors.py", 452, "select")]) is None
    assert loop_sampler.classify([]) is None
    assert loop_sampler.classify([("/usr/lib/python3.14/json/decoder.py", 1, "decode")]) == loop_sampler.NO_SITE


def test_percentiles_of_nothing_are_zero_and_of_values_are_ordered() -> None:
    assert loop_sampler.percentiles([])["max"] == 0.0
    stats = loop_sampler.percentiles([float(v) for v in range(1, 101)])
    assert stats["p50"] <= stats["p95"] <= stats["p99"] <= stats["max"] == 100.0
    assert stats["n"] == 100


def test_a_seat_cannot_ask_another_seat_for_a_sample(monkeypatch) -> None:
    from motet.core.commands.builtin.diagnostics import loop_sample
    from motet.core.commands.command_data_classes import LoopSampleData
    from motet.core.distributed import dispatch_stamp as ds
    from motet.core.distributed.dispatch_stamp import DispatchStamp

    body = loop_sample.__wrapped__
    monkeypatch.setattr(loop_sampler, "sample_loop", lambda seconds, top=15, connections=False, commands=False, profile=False: {"seconds": seconds})
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_1234abcd")
    assert body(LoopSampleData(seconds=1), motet=SimpleNamespace(tenant_id="acme")) == {
        "seconds": 1.0, "worker_id": "core_1234abcd"}
    ds.set_current_stamp(DispatchStamp(tenant_id="acme", seat_id="core_other", role="worker"))
    try:
        with pytest.raises(PermissionError, match="core.loop_sample"):
            body(LoopSampleData(seconds=1), motet=SimpleNamespace(tenant_id="acme"))
    finally:
        ds.set_current_stamp(None)


def test_the_sample_is_bounded() -> None:
    from pydantic import ValidationError

    from motet.core.commands.command_data_classes import LoopSampleData

    with pytest.raises(ValidationError):
        LoopSampleData(seconds=31)
    assert LoopSampleData().seconds == 10.0


def _valkey_url() -> str:
    import os

    return os.environ.get("MOTET_REDIS_URL") or os.environ.get("REDIS_URL") or "redis://localhost:6379/15"


def test_connection_tracking_counts_real_opens_and_closes_and_restores_redis() -> None:
    import redis
    import redis.asyncio
    import redis.asyncio.connection as async_conn
    import redis.connection as sync_conn

    before = (sync_conn.AbstractConnection.connect_check_health, async_conn.AbstractConnection.disconnect)
    with loop_sampler.ConnectionTracker() as tracker:
        client = redis.Redis.from_url(_valkey_url())
        client.ping()
        client.connection_pool.disconnect()

        async def async_use() -> None:
            aclient = redis.asyncio.Redis.from_url(_valkey_url())
            await aclient.ping()
            await aclient.connection_pool.disconnect()

        asyncio.run(async_use())
    report = tracker.report(5)
    assert report["opened"] == 2 and report["closed"] == 2
    assert report["opened_sites"][0]["site"] == loop_sampler.NO_SITE  # this test file is not Motet's own code
    assert sum(report["peers"].values()) == 2
    assert (sync_conn.AbstractConnection.connect_check_health, async_conn.AbstractConnection.disconnect) == before


def test_only_one_window_tracks_connections_at_a_time() -> None:
    with loop_sampler.ConnectionTracker():
        with pytest.raises(RuntimeError, match="already tracking"):
            loop_sampler.ConnectionTracker().__enter__()
    with loop_sampler.ConnectionTracker():
        pass


def test_a_sample_with_connections_reports_them() -> None:
    import greenback

    async def main() -> dict:
        await greenback.ensure_portal()
        return loop_sampler.sample_loop(0.5, connections=True)

    report = asyncio.run(main())
    assert set(report["connections"]) == {"opened", "closed", "opened_sites", "closed_sites", "peers"}
    assert "connections" not in _run_in_portal(0.5)


def test_command_names_reads_single_commands_and_pipelines() -> None:
    from redis.connection import PythonRespSerializer

    pack = PythonRespSerializer(1000, lambda v: v if isinstance(v, bytes) else str(v).encode()).pack
    assert loop_sampler.command_names(b"".join(pack("GET", "k"))) == ["GET"]
    pipeline = [part for args in (("MULTI",), ("HSET", "h", "f", "v"), ("EXPIRE", "h", 60), ("EXEC",))
                for part in pack(*args)]
    assert loop_sampler.command_names(pipeline) == ["MULTI", "HSET", "EXPIRE", "EXEC"]
    assert loop_sampler.command_names(b"*1\r\n$x\r\n") == ["?"]


def test_command_names_reads_what_hiredis_packs() -> None:
    """With hiredis installed redis-py packs commands in C; the names read the same."""
    pytest.importorskip("hiredis")
    from redis.connection import HiredisRespSerializer

    pack = HiredisRespSerializer().pack
    assert loop_sampler.command_names(pack("GET", "k")) == ["GET"]
    pipeline = [part for args in (("MULTI",), ("HSET", "h", "f", "v"), ("EXEC",)) for part in pack(*args)]
    assert loop_sampler.command_names(pipeline) == ["MULTI", "HSET", "EXEC"]


def test_command_tracking_counts_round_trips_waits_and_restores_redis() -> None:
    import redis
    import redis.asyncio
    import redis.asyncio.connection as async_conn
    import redis.connection as sync_conn

    before = (sync_conn.AbstractConnection.send_packed_command, async_conn.AbstractConnection.read_response)
    with loop_sampler.CommandTracker() as tracker:
        client = redis.Redis.from_url(_valkey_url())
        client.set("loop-sample-test", "1", ex=5)
        pipe = client.pipeline(transaction=True)
        pipe.get("loop-sample-test").expire("loop-sample-test", 5)
        pipe.execute()
        client.connection_pool.disconnect()

        async def async_use() -> None:
            aclient = redis.asyncio.Redis.from_url(_valkey_url())
            await aclient.get("loop-sample-test")
            await aclient.connection_pool.disconnect()

        asyncio.run(async_use())
    report = tracker.report(20)
    trips = report["round_trips"]
    # redis-py may send a handshake (CLIENT SETINFO / HELLO) on each new connection; the work is three round trips
    assert trips >= 3 and report["commands"] >= 6
    assert report["names"]["GET"] == 2 and report["names"]["EXEC"] == 1 and report["names"]["SET"] == 1
    assert report["sites"][0]["site"] == loop_sampler.NO_SITE and report["wait_ms"] > 0
    assert sum(p["round_trips"] for p in report["peers"].values()) == trips
    assert (sync_conn.AbstractConnection.send_packed_command, async_conn.AbstractConnection.read_response) == before


def test_command_and_connection_tracking_run_together_one_window_each() -> None:
    with loop_sampler.CommandTracker(), loop_sampler.ConnectionTracker():
        with pytest.raises(RuntimeError, match="already tracking"):
            loop_sampler.CommandTracker().__enter__()

    import greenback

    async def main() -> dict:
        await greenback.ensure_portal()
        return loop_sampler.sample_loop(0.5, connections=True, commands=True)

    report = asyncio.run(main())
    assert set(report["commands"]) == {"round_trips", "commands", "wait_ms", "names", "sites", "peers"}
    assert "connections" in report


def test_where_names_motet_package_and_stdlib_modules() -> None:
    assert loop_sampler.where("/app/motet/core/workers/loop_sampler.py") == "motet.core.workers.loop_sampler"
    assert loop_sampler.where("/usr/local/lib/python3.14/site-packages/pydantic/main.py") == "pydantic.main"
    assert loop_sampler.where("/usr/local/lib/python3.14/json/decoder.py") == "json.decoder"
    assert loop_sampler.where("/opt/motet/runtime/lib/python3.14/asyncio/streams.py") == "asyncio.streams"
    assert loop_sampler.where("<frozen importlib._bootstrap>") == "<frozen importlib._bootstrap>"


def test_thread_groups_drop_numbers() -> None:
    assert loop_sampler.thread_group("ThreadPoolExecutor-0_3") == "ThreadPoolExecutor"
    assert loop_sampler.thread_group("ThreadPoolExecutor-12_0") == "ThreadPoolExecutor"
    assert loop_sampler.thread_group("MainThread") == "MainThread"


def test_a_profile_charges_each_package_and_motet_function_once_per_stack() -> None:
    profile = loop_sampler.Profile()
    stack = [  # innermost first; json appears twice and must count once
        ("/usr/lib/python3.14/json/encoder.py", 1, "iterencode"),
        ("/usr/lib/python3.14/json/__init__.py", 2, "dumps"),
        ("/app/motet/core/a.py", 3, "store"),
        ("/app/motet/core/a.py", 4, "store"),
        ("/app/motet/core/b.py", 5, "turn"),
    ]
    profile.add("event loop", stack, 0.5)
    profile.add("ThreadPoolExecutor", [], 0.25)
    report = profile.report(5, process_cpu_s=1.0, sampler_cpu_s=0.01)
    assert report["cpu_s"] == 0.75 and report["process_cpu_s"] == 1.0
    assert {r["thread"]: r["cpu_s"] for r in report["threads"]} == {"event loop": 0.5, "ThreadPoolExecutor": 0.25}
    assert report["leaf"][0] == {"function": "json.encoder:iterencode", "cpu_s": 0.5}
    assert {r["package"]: r["cpu_s"] for r in report["packages"]} == {"json": 0.5, "motet": 0.5}
    assert {r["function"]: r["cpu_s"] for r in report["motet"]} == {"motet.core.a:store": 0.5, "motet.core.b:turn": 0.5}
    assert report["stacks"][0]["stack"].startswith("motet.core.b:turn;motet.core.a:store")
    assert report["stacks"][0]["stack"].endswith("json.encoder:iterencode")


def test_the_thread_profiler_charges_cpu_spent_since_the_last_step_and_keeps_its_own_apart(monkeypatch) -> None:
    import threading

    me = threading.current_thread()
    cpu = {me.native_id: 1_000_000_000}
    monkeypatch.setattr(loop_sampler, "thread_cpu_ns", lambda native_id: cpu.get(native_id))
    profiler = loop_sampler.ThreadProfiler(own_ident=-1)
    profiler.step(loop_ident=me.ident)          # baseline only
    assert profiler.profile.cpu_s == 0.0
    cpu[me.native_id] += 300_000_000
    profiler.step(loop_ident=me.ident)
    assert round(profiler.profile.cpu_s, 3) == 0.3
    assert profiler.profile.threads["event loop"] == pytest.approx(0.3)
    profiler.step(loop_ident=me.ident)          # no CPU since: nothing charged
    assert round(profiler.profile.cpu_s, 3) == 0.3
    profiler.own_ident = me.ident
    cpu[me.native_id] += 100_000_000
    profiler.step(loop_ident=0)
    assert round(profiler.sampler_cpu_s, 3) == 0.1 and round(profiler.profile.cpu_s, 3) == 0.3


def _spin(stop: float) -> None:
    while time.monotonic() < stop:
        sum(range(1000))


def test_a_sample_with_profile_finds_the_busy_thread_or_says_it_cannot() -> None:
    import threading

    assert "profile" not in _run_in_portal(0.5)  # only when asked for
    worker = threading.Thread(target=_spin, args=(time.monotonic() + 1.2,), name="spinner-7")
    worker.start()
    try:
        import greenback

        async def main() -> dict:
            await greenback.ensure_portal()
            return loop_sampler.sample_loop(1.0, every_ms=5, profile=True)

        profile = asyncio.run(main())["profile"]
    finally:
        worker.join()
    if not loop_sampler.ThreadProfiler.available():
        assert profile == {"available": False}
        return
    threads = {row["thread"]: row["cpu_s"] for row in profile["threads"]}
    assert threads.get("spinner", 0) > 0.5, profile["threads"]
    assert any(row["function"].endswith(":_spin") for row in profile["leaf"][:3]), profile["leaf"]
