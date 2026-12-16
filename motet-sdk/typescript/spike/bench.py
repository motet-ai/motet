"""
Motet SDK - TypeScript bundle SDK spike bench: the Node host next to the Python host

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    Phase 0 measurement for the TypeScript bundle SDK design note. Starts
    ``LocalRuntime`` (``plain`` launcher) against the TypeScript fixture
    (``fixture/hosted-demo-ts``, through ``MOTET_LOCAL_BUNDLE_HOST``) and
    against ``tests/bundles/hosted-demo`` on the Python host, and reports for
    each: cold start (spawn to ``ready`` answered, and to ``describe``
    answered), resident set after the session opens, the runtime-side round
    trip of a ``call`` to ``format_table``, and the in-process upcall round
    trip from ``upcall_bench`` (``context.replaying`` and ``state.get``).
    It also checks the cancel path on both hosts: a call past its deadline
    gets ``cancel``, and the stand-in records any late reply as a violation.

Dependencies:
    - motet_sdk.local_runtime: the stand-in runtime and its ``plain`` launcher
    - node on PATH (or ``--node``), the spike's ``src/host.ts``

Usage:
    PYTHONPATH=motet-sdk/src python motet-sdk/typescript/spike/bench.py --runs 10 --calls 100
    PYTHONPATH=motet-sdk/src python motet-sdk/typescript/spike/bench.py --node ~/.nvm/versions/node/v22.23.1/bin/node
    node motet-sdk/typescript/spike/strip.mjs /tmp/tsstrip && \
        PYTHONPATH=motet-sdk/src python motet-sdk/typescript/spike/bench.py --stripped /tmp/tsstrip --skip-python

Notes:
    - Run from the repository root; the socket directory is under /tmp (an
      AF_UNIX path is at most 104 bytes on macOS).
    - RSS is read with ``ps`` from the pid the process sent in ``ready``.
    - The Python host's cancel check uses a throwaway bundle written to a
      temporary directory, since hosted-demo has no slow command.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from motet_sdk import local_runtime
from motet_sdk.local_runtime import ENV_LOCAL_BUNDLE_HOST, LocalRuntime

# The stand-in starts its session reader right after it answers ready: that instant is "ready".
_READY_AT: List[float] = []
_session_start = local_runtime._Session.start


def _timed_start(self: Any) -> None:
    _READY_AT.append(time.perf_counter())
    _session_start(self)


local_runtime._Session.start = _timed_start  # type: ignore[method-assign]

SPIKE = Path(__file__).resolve().parent
TS_FIXTURE = SPIKE / "fixture" / "hosted-demo-ts"
PY_FIXTURE = SPIKE.parents[2] / "tests" / "bundles" / "hosted-demo"

PY_SLOW = '''
import time
from pydantic import Field
from motet_sdk import BaseCommandData, MotetContext, motet


class SlowData(BaseCommandData):
    seconds: float = Field(default=3)


@motet.command(timeout_seconds=120)
def slow(data: SlowData, motet: MotetContext) -> dict:
    time.sleep(data.seconds)
    motet.state.get("runs")
    return {"upcall_after": "ok"}
'''


def _rss_mib(pid: int) -> Optional[float]:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return round(int(out) / 1024.0, 1) if out else None


HOST_SCRIPT = SPIKE / "src" / "host.ts"


def _host_env(node: Optional[str]) -> Dict[str, str]:
    if node is None:
        return {}
    return {ENV_LOCAL_BUNDLE_HOST: f"{node} --disable-warning=ExperimentalWarning {HOST_SCRIPT}"}


class _Env:
    def __init__(self, values: Dict[str, str]) -> None:
        self.values = values
        self.saved: Dict[str, Optional[str]] = {}

    def __enter__(self) -> None:
        for key in (ENV_LOCAL_BUNDLE_HOST,):
            self.saved[key] = os.environ.pop(key, None)
        os.environ.update(self.values)

    def __exit__(self, *_: Any) -> None:
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _median(values: List[float]) -> float:
    return round(statistics.median(values), 6)


def measure(label: str, bundle: Path, node: Optional[str], runs: int, calls: int) -> Dict[str, Any]:
    starts, readies, rss = [], [], []
    call_rtt: List[float] = []
    bench: List[Dict[str, Any]] = []
    violations: List[str] = []
    with _Env(_host_env(node)):
        for run in range(runs):
            rt = LocalRuntime(bundle, launcher="plain", fresh=True, egress=False)
            started = time.perf_counter()
            rt.start()
            starts.append(time.perf_counter() - started)
            readies.append(_READY_AT[-1] - started)
            rss.append(_rss_mib(int(rt.ready["pid"])) or 0.0)
            rt.call("format_table", {})  # first call: lazy imports on the Python side
            for _ in range(calls):
                t = time.perf_counter()
                result = rt.call("format_table", {})
                call_rtt.append(time.perf_counter() - t)
                assert result.ok, result.error
            b = rt.call("upcall_bench", {"count": 200})
            assert b.ok, b.error
            bench.append(b.data)
            violations += rt.report()["violations"]
            rt.stop()
    return {
        "host": label,
        "runs": runs,
        "cold_start_to_ready_s_median": _median(readies),
        "cold_start_to_describe_s_median": _median(starts),
        "cold_start_to_describe_s_min": round(min(starts), 6),
        "rss_mib_median": _median(rss),
        "call_round_trip_ms_median": round(_median(call_rtt) * 1000, 3),
        "call_round_trip_ms_p90": round(sorted(call_rtt)[int(len(call_rtt) * 0.9)] * 1000, 3),
        # upcall_bench's per-run medians (200 upcalls each), then the median across runs
        "upcall_round_trip_us_median": round(_median([b["round_trip_median_seconds"] for b in bench]) * 1e6, 1),
        "upcall_round_trip_us_range": [round(min(b["round_trip_median_seconds"] for b in bench) * 1e6, 1),
                                        round(max(b["round_trip_median_seconds"] for b in bench) * 1e6, 1)],
        "state_get_us_median": round(_median([b["state_get_median_seconds"] for b in bench]) * 1e6, 1),
        "violations": violations,
    }


def cancel_check(label: str, bundle: Path, node: Optional[str]) -> Dict[str, Any]:
    with _Env(_host_env(node)):
        with LocalRuntime(bundle, launcher="plain", fresh=True, egress=False) as rt:
            timed_out = rt.call("slow", {"seconds": 1.5}, timeout=0.5)
            time.sleep(2.0)  # past the body's end: a late reply would land now
            after = rt.call("slow", {"seconds": 0})
            report = rt.report()
    return {"host": label, "timed_out": (timed_out.error or {}).get("name"), "next_call_ok": after.ok,
            "violations": report["violations"]}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--calls", type=int, default=100, help="format_table calls timed per run")
    parser.add_argument("--node", default="node")
    parser.add_argument("--stripped", default="", help="a tree strip.mjs wrote: run its host.js and fixture")
    parser.add_argument("--skip-python", action="store_true")
    args = parser.parse_args()
    global HOST_SCRIPT, TS_FIXTURE
    if args.stripped:
        root = Path(args.stripped) / "motet-sdk" / "typescript" / "spike"
        HOST_SCRIPT, TS_FIXTURE = root / "src" / "host.js", root / "fixture" / "hosted-demo-ts"
    node_version = subprocess.run([args.node, "--version"], capture_output=True, text=True).stdout.strip()
    out: Dict[str, Any] = {"node": node_version, "measure": [], "cancel": []}
    label = f"typescript ({node_version}{', stripped .js' if args.stripped else ''})"
    out["measure"].append(measure(label, TS_FIXTURE, args.node, args.runs, args.calls))
    out["cancel"].append(cancel_check(label, TS_FIXTURE, args.node))
    if args.skip_python:
        print(json.dumps(out, indent=2))
        return
    out["measure"].append(measure("python", PY_FIXTURE, None, args.runs, args.calls))
    with tempfile.TemporaryDirectory(prefix="py-slow-", dir="/tmp") as tmp:
        bundle = Path(tmp) / "py-slow"
        (bundle / "commands").mkdir(parents=True)
        (bundle / "manifest.yaml").write_text(textwrap.dedent('''
            format_version: "1"
            type: tools
            namespace: "py-slow"
            name: "py-slow"
            version: "0.0.1"
            permissions: {}
        '''))
        (bundle / "commands" / "slow.py").write_text(PY_SLOW)
        out["cancel"].append(cancel_check("python", bundle, None))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
