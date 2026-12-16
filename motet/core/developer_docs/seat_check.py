"""
Motet - Developer docs seat check: a worker seat lists the pages this build ships

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    An agent reads Motet's documentation with ``core.docs_read``, which runs
    on a worker seat and reads the pages from the seat's own files. A seat
    is not made from the same files on every backend (a Firecracker seat's
    ``/app`` is the host's code tree, a Docker seat's the worker image), so
    a build can ship the pages and a seat still hold none: the tool then
    answers "Developer docs not available" and every search finds nothing.

    This check asks a real seat. It runs in the platform container, which
    carries the pages itself: it lists them here (``pages_here``), runs
    ``core.docs_read`` with no arguments on a worker seat of the operator
    organization (``pages_on_seat``; the command is routed like any tool
    call, so it starts a seat when the organization has none running), and
    passes when the seat lists every page listed here. The report is one
    JSON line after ``DOCS_SEAT_CHECK``, which the deploy reads.

Dependencies:
    - motet.core.developer_docs.corpus: the pages this container holds
    - motet.core.commands.builtin.tool: ``core.tool_execution``, the command that runs the tool on the seat
    - motet.core.workers.command_invoker: dispatch from the platform container
    - motet.core.workers.platform_request: ``unwrap_command_data`` (the answer's data, or its error raised)
    - motet.core.security.system_principals: the principal the check runs as

Usage:
    python -m motet.core.developer_docs.seat_check            # the operator organization
    python -m motet.core.developer_docs.seat_check --tenant acme

    from motet.core.developer_docs.seat_check import check_seat_docs
    report = check_seat_docs()
    assert report["ok"], report["problem"]

Notes:
    - Exit status: 0 when the seat lists every page, 1 when it does not,
      2 when the check could not run (the report then carries ``error``).
    - The operator organization's Valkey is kept awake, so the check wakes
      no sleeping organization. Another ``--tenant`` is the caller's to
      keep awake.
    - A page only the seat lists is not a failure: the seat reads what it
      was given, and the check is that nothing this build ships is missing.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from typing import Any, Dict, List, Optional

import structlog

from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID
from motet.core.security.system_principals import SYSTEM_PRINCIPAL_DEPLOY_CHECK

logger = structlog.get_logger(__name__)

REPORT_MARKER = "DOCS_SEAT_CHECK"
DOCS_TOOL = "core.docs_read"
# A seat started for the call restores from a snapshot or a golden first.
TIMEOUT_SECONDS = 120
# How many missing pages the report names.
NAMED_PAGES = 5


def pages_here() -> List[str]:
    """The ids of the pages this container holds, sorted."""
    from motet.core.developer_docs.corpus import list_all_docs

    return sorted(meta.id for meta in list_all_docs())


def catalog_ids(data: Dict[str, Any]) -> List[str]:
    """The page ids in a ``core.tool_execution`` answer of ``core.docs_read`` with no arguments; raises on another shape.

    The tool's own answer sits under ``result.result``: ``mode`` ``list``
    and one item per page. An error answer (no pages on the seat for a
    page read) or a refused call is raised with what the seat said.
    """
    outcome = data.get("tool_outcome")
    if isinstance(outcome, dict) and outcome.get("status") not in (None, "success"):
        raise RuntimeError(f"{DOCS_TOOL} did not run on the seat: outcome {outcome.get('status')!r} "
                           f"({outcome.get('code') or 'no code'})")
    wrapped = data.get("result")
    answer = wrapped.get("result") if isinstance(wrapped, dict) else None
    if not isinstance(answer, dict):
        raise RuntimeError(f"{DOCS_TOOL} answered no catalog: {str(wrapped)[:300]}")
    if answer.get("status") == "error" or answer.get("error"):
        raise RuntimeError(f"{DOCS_TOOL} answered an error: {str(answer.get('error') or answer)[:300]}")
    items = answer.get("items")
    if answer.get("mode") != "list" or not isinstance(items, list):
        raise RuntimeError(f"{DOCS_TOOL} answered no catalog: {str(answer)[:300]}")
    return sorted(str(item.get("id")) for item in items if isinstance(item, dict) and item.get("id"))


def pages_on_seat(tenant_id: str = OPERATOR_TENANT_ID) -> Dict[str, Any]:
    """Run ``core.docs_read`` with no arguments on a worker seat of ``tenant_id``: the page ids it lists and the seat.

    Raises when the command fails or the tool answers anything but its catalog.
    """
    from motet.core.commands.builtin.tool import tool_execution
    from motet.core.commands.command_data_classes import ToolExecutionData
    from motet.core.workers.command_invoker import new_global_invoker
    from motet.core.workers.platform_request import unwrap_command_data

    task_id = str(uuid.uuid4())
    command = tool_execution(
        task_id=task_id, conversation_id=f"docs-seat-check-{task_id[:8]}", tenant_id=tenant_id,
        principal_id=SYSTEM_PRINCIPAL_DEPLOY_CHECK, data=ToolExecutionData(tool_name=DOCS_TOOL, parameters={}),
        timeout_seconds=TIMEOUT_SECONDS,
    )
    new_global_invoker.initialize()
    result = new_global_invoker.execute_command(command)
    worker_id = str(result.get("worker_id") or "") if isinstance(result, dict) else ""
    return {"ids": catalog_ids(unwrap_command_data(result)), "worker_id": worker_id}


def compare(here: List[str], on_seat: List[str]) -> Dict[str, Any]:
    """Whether the seat lists every page listed here, and in words what is wrong when it does not."""
    missing = sorted(set(here) - set(on_seat))
    problem = ""
    if not here:
        problem = "this container holds no documentation pages, so there is nothing to hold the seat to"
    elif not on_seat:
        problem = (f"the seat lists no documentation pages ({len(here)} here): {DOCS_TOOL} cannot answer on it. "
                   "The seat's files do not carry docs/developer_onboarding")
    elif missing:
        named = ", ".join(missing[:NAMED_PAGES]) + (f" and {len(missing) - NAMED_PAGES} more" if len(missing) > NAMED_PAGES else "")
        problem = f"the seat lists {len(on_seat)} of the {len(here)} documentation pages here; missing: {named}"
    return {"ok": not problem, "pages_here": len(here), "pages_on_seat": len(on_seat), "missing": missing[:NAMED_PAGES],
            "missing_count": len(missing), "problem": problem}


def check_seat_docs(tenant_id: str = OPERATOR_TENANT_ID) -> Dict[str, Any]:
    """The check's report: ``ok``, the two page counts, the first missing pages, the seat and ``problem`` in words."""
    here = pages_here()
    seat = pages_on_seat(tenant_id)
    report = {"tenant_id": tenant_id, "worker_id": seat["worker_id"], **compare(here, seat["ids"])}
    if report["ok"]:
        logger.info("docs_seat_check_passed", tenant_id=tenant_id, worker_id=seat["worker_id"], pages=report["pages_on_seat"])
    else:
        logger.error("docs_seat_check_failed", tenant_id=tenant_id, worker_id=seat["worker_id"],
                     pages_here=report["pages_here"], pages_on_seat=report["pages_on_seat"], problem=report["problem"])
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="motet.core.developer_docs.seat_check",
                                     description="Check that a worker seat lists the documentation pages this build ships.")
    parser.add_argument("--tenant", default=OPERATOR_TENANT_ID,
                        help=f"the organization whose worker seat is asked (default: {OPERATOR_TENANT_ID})")
    args = parser.parse_args(argv)
    try:
        report = check_seat_docs(args.tenant)
    except Exception as exc:
        logger.error("docs_seat_check_could_not_run", tenant_id=args.tenant, error=str(exc), exc_info=True)
        print(f"{REPORT_MARKER} " + json.dumps({"tenant_id": args.tenant, "ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        return 2
    print(f"{REPORT_MARKER} " + json.dumps(report))
    return 0 if report["ok"] else 1


__all__ = ["DOCS_TOOL", "REPORT_MARKER", "catalog_ids", "check_seat_docs", "compare", "main", "pages_here", "pages_on_seat"]


if __name__ == "__main__":
    sys.exit(main())
