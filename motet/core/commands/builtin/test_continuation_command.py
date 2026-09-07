"""
Motet - Test Continuation Command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-04

Description:
    Test command exercising journaled re-entry (resumable commands) against a
    live distributed stack. The body waits on two sequential children and an
    optional fan-out batch; with ``suspend=True`` in the input each wait
    releases the worker slot, the slice ends, and the body re-enters when the
    children complete. The result reports the resume epoch observed on the
    final slice so tests can assert that suspension actually happened
    (parked control runs report epoch 0).

Dependencies:
    - motet.core.commands.decorator: @motet.command decorator and MotetContext
    - motet.core.commands.builtin.test_decorator_command: cheap child command

Usage:
    from motet.core.commands.builtin.test_continuation_command import (
        test_continuation_command, TestContinuationData
    )

    cmd = test_continuation_command(
        task_id="t1",
        data=TestContinuationData(message="hello", fanout=3, suspend=True),
    )

Notes:
    - suspend=True requires a live Taskiq slice (a transport waiter); calls
      outside a worker fall back to parked waits.
    - The body follows the resumable authoring contract: side effects go
      through child commands and composition-call order is stable.
"""

from typing import Any, Dict, List

from pydantic import Field

from motet import motet
from motet.core.commands.base_command_data import BaseCommandData
from motet.core.commands.builtin.test_decorator_command import test_decorator_command
from motet.core.commands.decorator import get_motet_context


class TestContinuationData(BaseCommandData):
    """Input data for the resumable continuation test command."""

    message: str = Field(default="continuation", description="Seed message for child commands")
    fanout: int = Field(default=3, ge=0, le=10, description="Batch size for the apply() barrier (0 skips it)")
    suspend: bool = Field(default=True, description="Use suspend=True waits (False runs the parked control)")
    child_delay_seconds: float = Field(
        default=0.0, ge=0.0, le=60.0,
        description="Per-child sleep, so a worker can be stopped mid-suspension",
    )
    child_target_worker_id: str = Field(
        default="",
        description="Pin children to a specific worker (durability scenarios)",
    )
    use_maybe: bool = Field(
        default=False,
        description="Add a maybe() wait after the sequential children (one extra suspension when suspend=True)",
    )


@motet.command(
    timeout_seconds=180,
    resumable=True,
    description=(
        "Test-only resumable command that exercises journaled re-entry "
        "(suspend=True waits) in CI and local stacks."
    ),
)
def test_continuation_command(data: TestContinuationData) -> Dict[str, Any]:
    """
    Exercise suspend=True waits: two sequential children and one apply barrier.

    Returns the child results plus the resume epoch of the final slice.
    With ``suspend=True`` and ``fanout > 0`` the command suspends three times,
    so the final slice reports ``final_resume_epoch == 3``; the parked control
    (``suspend=False``) completes in one slice and reports 0.
    """
    ctx = get_motet_context()

    child_kwargs: Dict[str, Any] = {}
    if data.child_target_worker_id:
        child_kwargs["target_worker_id"] = data.child_target_worker_id

    first = ctx.do(
        test_decorator_command,
        data={
            "message": data.message, "count": 1, "test_motet_call": False,
            "delay_seconds": data.child_delay_seconds,
        },
        suspend=data.suspend,
        **child_kwargs,
    )
    second = ctx.do(
        test_decorator_command,
        data={
            "message": f"{first['repeated_message']}-2", "count": 2,
            "test_motet_call": False,
            "delay_seconds": data.child_delay_seconds,
        },
        suspend=data.suspend,
        **child_kwargs,
    )

    maybe_message = ""
    if data.use_maybe:
        maybe_result, maybe_error = ctx.maybe(
            test_decorator_command,
            data={
                "message": "maybe", "count": 1, "test_motet_call": False,
                "delay_seconds": data.child_delay_seconds,
            },
            suspend=data.suspend,
            **child_kwargs,
        )
        if maybe_error is None and maybe_result:
            maybe_message = maybe_result.get("repeated_message", "")

    batch: List[Dict[str, Any]] = []
    if data.fanout > 0:
        batch = ctx.apply(
            test_decorator_command,
            inputs=[
                {
                    "message": f"item-{i}", "count": 1, "test_motet_call": False,
                    "delay_seconds": data.child_delay_seconds,
                }
                for i in range(data.fanout)
            ],
            suspend=data.suspend,
            **child_kwargs,
        )

    # Resume epoch of the slice that ran to completion (0 = never suspended).
    command = ctx._command
    final_epoch = int(
        getattr(command.distributed_context, "resume_epoch", 0) or 0
    ) if command is not None else 0

    return {
        "test": "continuation_journaled_reentry",
        "first_message": first["repeated_message"],
        "second_message": second["repeated_message"],
        "maybe_message": maybe_message,
        "batch_messages": [b.get("repeated_message") for b in batch],
        "final_resume_epoch": final_epoch,
        "suspend_requested": data.suspend,
    }


# Register the command type for data class
from motet.core.commands.command_data_classes import COMMAND_DATA_CLASSES
COMMAND_DATA_CLASSES["test_continuation_command"] = TestContinuationData

# Not pytest items, despite the Test*/test_* names (they ship as a CI command).
TestContinuationData.__test__ = False  # type: ignore[attr-defined]
test_continuation_command.__test__ = False  # type: ignore[attr-defined]


__all__ = [
    "test_continuation_command",
    "TestContinuationData",
]
