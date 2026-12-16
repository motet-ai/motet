"""
activity-demo commands: ``lookup_orders`` is labelled, so the runtime writes
its activity row ("Looking up orders", source ``activity-demo``) when it
starts and ends; ``count_orders`` is not and writes none. Both try to write
one of Motet's own frames (``end``) and report the ``PermissionError`` the
bundle's context raises, and write their own ``orders_counted`` event.
"""
from __future__ import annotations

from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class OrdersData(BaseCommandData):
    """How many orders to pretend to look up."""

    count: int = Field(default=3, description="Orders to report")


def _orders(data: OrdersData, motet: MotetContext) -> Dict[str, Any]:
    refused = ""
    try:
        motet.stream_event("end", content="A bundle may not end the turn.")
    except PermissionError as exc:
        refused = str(exc)
    motet.stream_event("orders_counted", count=data.count)
    return {"orders": data.count, "refused": refused}


@motet.command(timeout_seconds=30, activity="Looking up orders")
def lookup_orders(data: OrdersData, motet: MotetContext) -> Dict[str, Any]:
    """Report how many orders were found; shows as a row while it runs."""
    return _orders(data, motet)


@motet.command(timeout_seconds=30)
def count_orders(data: OrdersData, motet: MotetContext) -> Dict[str, Any]:
    """Report how many orders were found; shows no row."""
    return _orders(data, motet)
