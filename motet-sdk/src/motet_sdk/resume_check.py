"""
Motet SDK - Resume check harness for resumable commands.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    ``run_resume_check`` verifies that a resumable command body honors the
    authoring contract: every ``suspend=True`` composition call is forced
    through a real suspend/resume cycle in memory, the body is re-entered
    from the top each time, and the journal fails closed on any divergence
    in composition-call order or a child executed twice. It is the resumable
    analogue of the on-loop blocking check: run it in the bundle's unit
    tests so a contract violation fails in CI instead of stranding a
    suspended command in production.

    Usage:
        from motet_sdk import run_resume_check

        def test_my_command_is_resume_safe():
            report = run_resume_check(
                my_command,
                MyCommandData(topic="x"),
                child_results={"fetch_page": {"content": "..."}},
            )
            assert report.resume_count >= 1

    The command function must accept the context as its second parameter
    (``def my_command(data, motet)``), which is how the harness injects its
    recording context without a runtime.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from motet_sdk.models import CommandExecutionError
from motet_sdk.testing import MockMotetContext


class ResumeCheckError(AssertionError):
    """The command body violated the resumable authoring contract."""


@dataclass
class ResumeCheckReport:
    """Outcome of a successful resume check.

    ``resume_count`` is the number of suspend/resume cycles forced (one per
    ``suspend=True`` call reached live). ``journal_entries`` is the recorded
    composition-call count; ``child_executions`` counts child bodies actually
    executed (each exactly once regardless of how many replays observed it).
    ``result`` is the command's return value from the final re-entry.
    """

    resume_count: int
    journal_entries: int
    child_executions: int
    result: Any


class _SimulatedSuspend(Exception):
    """Internal: a suspend=True call reached live execution."""


def _command_label(command: Any) -> str:
    """Stable label for journal matching (mirrors runtime journaling)."""
    label = getattr(command, "__command_type__", None)
    if label:
        return str(label)
    return getattr(command, "__name__", type(command).__name__)


def _body_callable(command: Any) -> Callable[..., Any]:
    """Unwrap a runtime-decorated command to its original function."""
    wrapped = getattr(command, "__wrapped__", None)
    return wrapped if callable(wrapped) else command


class _HarnessContext:
    """Recording context: journals composition calls, forces suspends.

    Implements ``do`` / ``join`` / ``apply`` / ``maybe`` / ``dispatch`` with
    the same journal semantics the runtime uses for resumable bodies. Every
    other attribute is delegated to the wrapped base context (a
    ``MockMotetContext`` by default) so bodies that touch ``motet.tools`` or
    identity fields keep working.
    """

    def __init__(self, harness: "_Harness", base: Any):
        self._harness = harness
        self._base = base

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    @property
    def replaying(self) -> bool:
        """True while this re-entry is fast-forwarding recorded calls.

        Mirrors the runtime property: glue between two recorded calls ran in
        an earlier slice, so effects gated on this (event emission, external
        writes) are skipped instead of duplicated. Use the check in the body
        and assert on side-effect counts in the test.
        """
        return self._harness.cursor < self._harness.loaded_count

    # -- composition helpers --------------------------------------------------

    def do(self, command: Any, data: Any = None, suspend: bool = False,
           **kwargs: Any) -> Any:
        entry = self._harness.step("do", _command_label(command), suspend,
                                   [(command, data)])
        payload = entry["payloads"][0]
        if payload.get("status") == "error":
            err = payload.get("error") or {}
            raise CommandExecutionError(
                error_type=str(err.get("type") or "ChildError"),
                message=str(err.get("message") or "child failed"),
                details=dict(err.get("details") or {}),
                recoverable=bool(err.get("recoverable", False)),
                command_type=entry["command_type"],
                command_id="resume-check-child",
            )
        return payload.get("data")

    def maybe(self, command: Any, data: Any = None, suspend: bool = False,
              **kwargs: Any) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
        try:
            return self.do(command, data=data, suspend=suspend, **kwargs), None
        except CommandExecutionError as exc:
            return None, {
                "type": exc.error_type,
                "message": exc.message,
                "details": exc.details,
                "recoverable": exc.recoverable,
                "retry_recommended": False,
            }

    def join(self, commands: List[Any], suspend: bool = False,
             **kwargs: Any) -> List[Any]:
        pairs = []
        for item in commands:
            if isinstance(item, tuple):
                pairs.append((item[0], item[1]))
            else:
                pairs.append((item, None))
        label = "+".join(_command_label(c) for c, _ in pairs)
        entry = self._harness.step("join", label, suspend, pairs)
        return self._unwrap_batch(entry, "join")

    def apply(self, command: Any, inputs: List[Any],
              command_template: Optional[Dict[str, Any]] = None,
              batch_size: Optional[int] = None, suspend: bool = False,
              **kwargs: Any) -> List[Any]:
        pairs = [(command, item) for item in inputs]
        entry = self._harness.step("apply", _command_label(command), suspend,
                                   pairs)
        return self._unwrap_batch(entry, "apply")

    def dispatch(self, commands: List[Any], **kwargs: Any) -> List[str]:
        pairs = []
        for item in commands:
            if isinstance(item, tuple):
                pairs.append((item[0], item[1]))
            else:
                pairs.append((item, None))
        entry = self._harness.step("dispatch", "core.dispatch", False, pairs,
                                   fire_and_forget=True)
        return list(entry.get("dispatched") or [])

    @staticmethod
    def _unwrap_batch(entry: Dict[str, Any], helper: str) -> List[Any]:
        failed = [
            p for p in entry["payloads"]
            if isinstance(p, dict) and p.get("status") == "error"
        ]
        if failed and len(failed) == len(entry["payloads"]):
            first = failed[0].get("error") or {}
            raise CommandExecutionError(
                error_type=str(first.get("type") or "GatherExecutionError"),
                message=f"All {helper} children failed in resume check",
                details={"failed": len(failed)},
                recoverable=False,
                command_type=entry["command_type"],
                command_id="resume-check-batch",
            )
        return [
            p.get("data") if isinstance(p, dict) else p
            for p in entry["payloads"]
        ]


class _Harness:
    """In-memory journal + child execution ledger shared across re-entries."""

    def __init__(self, child_executor: Callable[[Any, Any], Any],
                 error_types: Tuple[type, ...]):
        self._child_executor = child_executor
        self._error_types = error_types
        self.journal: List[Dict[str, Any]] = []
        self.cursor = 0
        self.loaded_count = 0
        self.resume_count = 0
        self.child_executions = 0
        self._executed_indices: set[int] = set()
        self._dispatch_counter = 0

    def begin_run(self) -> None:
        self.cursor = 0
        # Entries recorded before this re-entry are the replay prefix; the
        # context's ``replaying`` property is True until the cursor passes it.
        self.loaded_count = len(self.journal)

    def step(self, helper: str, command_type: str, suspend: bool,
             pairs: List[Tuple[Any, Any]],
             fire_and_forget: bool = False) -> Dict[str, Any]:
        index = self.cursor
        self.cursor += 1

        if index < len(self.journal):
            entry = self.journal[index]
            if entry["helper"] != helper or entry["command_type"] != command_type:
                raise ResumeCheckError(
                    f"journal mismatch at call #{index}: recorded "
                    f"{entry['helper']}:{entry['command_type']}, re-entry "
                    f"executed {helper}:{command_type}. Composition-call "
                    f"order must be stable across re-entry (no branching on "
                    f"wall clock, randomness, or out-of-journal state)."
                )
            return entry

        # Live call: execute children exactly once, record the entry.
        if index in self._executed_indices:
            raise ResumeCheckError(
                f"call #{index} ({helper}:{command_type}) executed twice — "
                f"double-run side effect"
            )
        self._executed_indices.add(index)

        entry: Dict[str, Any] = {
            "index": index,
            "helper": helper,
            "command_type": command_type,
        }
        if fire_and_forget:
            ids = []
            for command, data in pairs:
                self._execute_child(command, data)
                self._dispatch_counter += 1
                ids.append(f"resume-check-dispatch-{self._dispatch_counter}")
            entry["dispatched"] = ids
            entry["payloads"] = []
        else:
            entry["payloads"] = [
                self._execute_child(command, data) for command, data in pairs
            ]
        self.journal.append(entry)

        if suspend and not fire_and_forget:
            raise _SimulatedSuspend()
        return entry

    def _execute_child(self, command: Any, data: Any) -> Dict[str, Any]:
        self.child_executions += 1
        try:
            result = self._child_executor(command, data)
        except self._error_types as exc:
            return {
                "status": "error",
                "data": None,
                "error": {
                    "type": type(exc).__name__,
                    "message": str(exc),
                    "details": {},
                    "recoverable": False,
                },
            }
        return {"status": "success", "data": result, "error": None}


def _default_child_executor(
    child_results: Optional[Dict[str, Any]],
) -> Callable[[Any, Any], Any]:
    """Executor: canned result by label when provided, else call the body."""

    def execute(command: Any, data: Any) -> Any:
        label = _command_label(command)
        name = getattr(command, "__name__", label)
        if child_results is not None:
            for key in (label, name):
                if key in child_results:
                    canned = child_results[key]
                    return canned(data) if callable(canned) else canned
        body = _body_callable(command)
        sig = inspect.signature(body)
        if len(sig.parameters) >= 2:
            return body(data, MockMotetContext())
        return body(data)

    return execute


def run_resume_check(
    command: Callable[..., Any],
    data: Any,
    *,
    child_results: Optional[Dict[str, Any]] = None,
    child_executor: Optional[Callable[[Any, Any], Any]] = None,
    base_context: Any = None,
    max_resumes: int = 50,
) -> ResumeCheckReport:
    """Force every ``suspend=True`` wait through a suspend/resume cycle.

    Runs *command*'s body in memory: each ``suspend=True`` composition call
    that reaches live execution completes its children, aborts the run (the
    simulated worker death), and re-enters the body from the top against the
    recorded journal — exactly the runtime's journaled re-entry discipline.

    Fails with :class:`ResumeCheckError` when re-entry diverges from the
    recording (unstable call order) or a child would execute twice.

    Args:
        command: The resumable command function (decorated or plain). Must
            accept the context as its second parameter.
        data: Command input (model instance or dict, passed through).
        child_results: Optional canned results keyed by child command label
            (``__command_type__`` or function name); values may be callables
            taking the child data.
        child_executor: Full override — ``(command, data) -> result`` —
            for executing children; exceptions become child error envelopes.
        base_context: Context object receiving non-composition attribute
            access from the body (default: a fresh ``MockMotetContext``).
        max_resumes: Safety bound on suspend/resume cycles.

    Returns:
        :class:`ResumeCheckReport` with the resume count, journal size,
        child execution count, and the command's return value.
    """
    body = _body_callable(command)
    sig = inspect.signature(body)
    if len(sig.parameters) < 2:
        raise ResumeCheckError(
            "run_resume_check requires the command function to accept the "
            "context as its second parameter (def my_command(data, motet))"
        )

    executor = child_executor or _default_child_executor(child_results)
    harness = _Harness(executor, error_types=(Exception,))
    base = base_context if base_context is not None else MockMotetContext()
    ctx = _HarnessContext(harness, base)

    for _ in range(max_resumes + 1):
        harness.begin_run()
        try:
            result = body(data, ctx)
        except _SimulatedSuspend:
            harness.resume_count += 1
            continue
        return ResumeCheckReport(
            resume_count=harness.resume_count,
            journal_entries=len(harness.journal),
            child_executions=harness.child_executions,
            result=result,
        )

    raise ResumeCheckError(
        f"command did not complete within {max_resumes} suspend/resume "
        f"cycles — suspected unbounded suspend loop"
    )
