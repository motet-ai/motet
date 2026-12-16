"""
hosted-demo tool: formats rows as a text table with tabulate (only in the
bundle's worker image).
"""
from __future__ import annotations

import os
from typing import Any, Dict, List

from pydantic import BaseModel, Field

from motet_sdk import motet


class TableToolParams(BaseModel):
    """Input for table_tool."""

    rows: List[List[Any]] = Field(default_factory=lambda: [["a", 1], ["b", 2]], description="Table rows")
    headers: List[str] = Field(default_factory=lambda: ["name", "value"], description="Column headers")


@motet.tool(
    description="Format rows as a plain-text table (hosted-demo bundle).",
    name="table_tool",
    schema=TableToolParams,
    category="formatting",
    keywords=["table", "format", "tabulate"],
)
def table_tool(params: Dict[str, Any]) -> Dict[str, Any]:
    """Format rows as a plain-text table and report the worker's bundle."""
    from tabulate import tabulate

    parsed = TableToolParams(**(params or {}))
    return {
        "table": tabulate(parsed.rows, headers=parsed.headers),
        "worker_bundle": os.environ.get("MOTET_WORKER_BUNDLE_ID", ""),
    }
