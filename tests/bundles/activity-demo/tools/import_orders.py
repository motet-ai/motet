"""
activity-demo tool: ``import_orders`` shows what it is doing while it runs
(``motet.tool_output``): a progress line per batch on stdout, spaced so the
context sends them in more than one piece, and one warning on stderr. The
client shows them on the tool call's card; the model gets only the result.
"""
from __future__ import annotations

from typing import Any, Dict

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet
from motet_sdk.concurrency import worker_sleep


class ImportParams(BaseModel):
    """How many batches to pretend to import."""

    batches: int = Field(default=3, ge=1, le=20, description="Batches to import, one progress line each")


@motet.tool(
    description=(
        "Pretend to import orders in batches and show progress while it runs (activity-demo test bundle). "
        "Use only to check live tool output; do not use for real data. Returns the number of batches imported."
    ),
    name="import_orders",
    schema=ImportParams,
    category="testing",
)
def import_orders(params: Dict[str, Any]) -> Dict[str, Any]:
    """Import the batches, writing a progress line for each."""
    ctx = get_motet_context()
    parsed = ImportParams(**(params or {}))
    for batch in range(1, parsed.batches + 1):
        ctx.tool_output(f"imported batch {batch} of {parsed.batches}\n")
        worker_sleep(0.3)
    ctx.tool_output("2 orders had no customer email\n", stream="stderr")
    return {"imported": parsed.batches}
