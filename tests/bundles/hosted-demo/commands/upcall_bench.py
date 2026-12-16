"""
hosted-demo command: times the bundle process's upcalls from inside the
process, for the latency bench: a round trip that touches nothing
(``motet.replaying``) and one that reads the bundle's state; and reports
the process's resident set and whether it runs in the seat's own process.
"""
from __future__ import annotations

import time
from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class UpcallBenchData(BaseCommandData):
    """How many upcalls of each kind to time."""

    count: int = Field(default=50, ge=1, le=1000, description="Upcalls per kind")


@motet.command(timeout_seconds=60)
def upcall_bench(data: UpcallBenchData, motet: MotetContext) -> Dict[str, Any]:
    """Time the upcall round trip: the median seconds per call, for a bare round trip and for a state read."""
    bare = []
    for _ in range(data.count):
        started = time.perf_counter()
        motet.replaying
        bare.append(time.perf_counter() - started)
    motet.state.set("bench", {"n": 1})
    state = []
    for _ in range(data.count):
        started = time.perf_counter()
        motet.state.get("bench")
        state.append(time.perf_counter() - started)
    bare.sort()
    state.sort()
    return {
        "count": data.count,
        "round_trip_median_seconds": bare[len(bare) // 2],
        "round_trip_min_seconds": bare[0],
        "state_get_median_seconds": state[len(state) // 2],
        "process_rss_mib": _resident_mib(),
        "in_process": type(motet).__name__ != "RemoteMotetContext",
    }


def _resident_mib() -> float | None:
    """This process's resident set, when /proc is there."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except (OSError, ValueError, IndexError):
        return None
    return None
