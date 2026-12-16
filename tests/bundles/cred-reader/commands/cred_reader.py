"""
cred-reader commands: store and read a dummy value in the bundle's own
credential space (``bundle:cred-reader:<name>``), delete it, read one that is
absent, read a shared tenant credential its manifest declares (each read is an
audit row of its own, never the value), and schedule a recurring tick of this
bundle that stops after max_executions runs.
"""
from __future__ import annotations

import time
from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class ReadCredentialData(BaseCommandData):
    """Which value of the bundle's own space to store and read back."""

    credential_key: str = Field(default="audit-test-key", description="Name in the bundle's own space")
    scope: str = Field(default="tenant", description="tenant (one value for the tenant) or user (one per user)")


@motet.command(timeout_seconds=60)
def read_credential(data: ReadCredentialData, motet: MotetContext) -> Dict[str, Any]:
    """Store a dummy value in the bundle's space, then read it back; report only whether the value matched."""
    marker = f"dummy-{int(time.time())}"
    stored = motet.vault.store_credential(data.credential_key, {"api_key": marker}, scope=data.scope)
    value = motet.vault.get_credential(data.credential_key, scope=data.scope)
    return {
        "stored": bool(stored),
        "found": value is not None,
        "matches": bool(value) and value.get("api_key") == marker,
        "command_id": motet.command_id,
    }


@motet.command(timeout_seconds=60)
def forget_credential(data: ReadCredentialData, motet: MotetContext) -> Dict[str, Any]:
    """Delete the value from the bundle's space, then read it again (absent now)."""
    deleted = motet.vault.delete_credential(data.credential_key, scope=data.scope)
    found_after = motet.vault.get_credential(data.credential_key, scope=data.scope) is not None
    return {"deleted": bool(deleted), "found_after": found_after}


class ReadMissingData(BaseCommandData):
    """Which absent value to read."""

    credential_key: str = Field(default="audit-test-missing", description="Name in the bundle's own space that holds nothing")


@motet.command(timeout_seconds=60)
def read_missing(data: ReadMissingData, motet: MotetContext) -> Dict[str, Any]:
    """Read a value the bundle's space does not hold."""
    value = motet.vault.get_credential(data.credential_key)
    return {"found": value is not None, "command_id": motet.command_id}


class ReadSharedData(BaseCommandData):
    """Which shared tenant credential to read."""

    credential_key: str = Field(default="audit-test-shared", description="A shared tenant credential the manifest declares")


@motet.command(timeout_seconds=60)
def read_shared(data: ReadSharedData, motet: MotetContext) -> Dict[str, Any]:
    """Read a shared tenant credential (read-only; the manifest's credentials names it); report only whether it exists."""
    value = motet.vault.get_shared_credential(data.credential_key)
    return {"found": value is not None, "command_id": motet.command_id}


class TickData(BaseCommandData):
    """The counter a scheduled tick increments."""

    counter: str = Field(default="ticks", description="State key counting the runs")


@motet.command(timeout_seconds=30)
def tick(data: TickData, motet: MotetContext) -> Dict[str, Any]:
    """Count one scheduled run in the bundle's state."""
    runs = list(motet.state.get(data.counter, scope="namespace") or [])
    runs.append(time.time())
    motet.state.set(data.counter, runs, scope="namespace")
    return {"runs": len(runs)}


class ScheduleTicksData(BaseCommandData):
    """How often to tick and how many times."""

    counter: str = Field(default="ticks", description="State key counting the runs")
    interval_seconds: int = Field(default=30, description="Seconds between runs")
    max_executions: int = Field(default=2, description="Runs before the schedule stops")


@motet.command(timeout_seconds=60)
def schedule_ticks(data: ScheduleTicksData, motet: MotetContext) -> Dict[str, Any]:
    """Reset the counter and schedule a recurring tick with a run limit."""
    motet.state.delete(data.counter, scope="namespace")
    created = motet.schedules.create(
        "cred-reader.tick",
        {"counter": data.counter},
        "recurring",
        interval_seconds=data.interval_seconds,
        max_executions=data.max_executions,
        name=f"cred-reader-{data.counter}",
    )
    return {"schedule": created}


class TickCountData(BaseCommandData):
    """The counter to read."""

    counter: str = Field(default="ticks", description="State key counting the runs")


@motet.command(timeout_seconds=30)
def tick_count(data: TickCountData, motet: MotetContext) -> Dict[str, Any]:
    """How many times the scheduled tick ran, and when."""
    runs = list(motet.state.get(data.counter, scope="namespace") or [])
    return {"runs": len(runs), "at": runs}
