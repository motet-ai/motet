"""
hosted-demo command: formats rows as a text table with tabulate, a package only
the bundle's worker image carries, and reports the worker that ran it. Its
lifecycle hooks log when the seat hibernates and wakes; the command prints a
line and logs a warning, which reach the tenant's seat logs under its command.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class FormatTableData(BaseCommandData):
    """Rows to format."""

    rows: List[List[Any]] = Field(default_factory=lambda: [["a", 1], ["b", 2]], description="Table rows")
    headers: List[str] = Field(default_factory=lambda: ["name", "value"], description="Column headers")


@motet.command(timeout_seconds=30)
def format_table(data: FormatTableData, motet: MotetContext) -> Dict[str, Any]:
    """Format rows as a plain-text table."""
    from tabulate import tabulate

    print(f"format_table: {len(data.rows)} rows, {len(data.headers)} headers", flush=True)
    logging.getLogger("hosted_demo").warning("formatting %d rows with tabulate", len(data.rows))
    return {
        "table": tabulate(data.rows, headers=data.headers),
        "worker_bundle": os.environ.get("MOTET_WORKER_BUNDLE_ID", ""),
    }


@motet.on_hibernate
def log_hibernate() -> None:
    """Runs before the bundle seat's process state stops being live."""
    print(f"HOSTED_DEMO_HIBERNATE worker={os.environ.get('MOTET_WORKER_ID', '')}", flush=True)


@motet.on_wake
def log_wake() -> None:
    """Runs before the bundle seat takes work."""
    print(f"HOSTED_DEMO_WAKE worker={os.environ.get('MOTET_WORKER_ID', '')}", flush=True)

