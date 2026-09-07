"""
Motet - on_loop Decorator Flag Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    on_loop is stored on DecoratedCommandConfig and serialized on the envelope.

Dependencies:
    - pytest
    - motet.core.commands.decorator
"""

from __future__ import annotations

import json
from typing import Any, Dict
from unittest.mock import patch

from pydantic import Field

from motet.core.commands.base_command_data import BaseCommandData
from motet.core.commands.decorator import distributed_command, MotetContext


class _FlagData(BaseCommandData):
    value: str = Field(default="x", description="unused")


@distributed_command(on_loop=True)
def _on_loop_command(data: _FlagData, motet: MotetContext) -> Dict[str, Any]:
    return {"ok": True}


@distributed_command()
def _default_command(data: _FlagData, motet: MotetContext) -> Dict[str, Any]:
    return {"ok": True}


def test_on_loop_flag_on_instance() -> None:
    cmd = _on_loop_command(task_id="t1", data=_FlagData())
    assert cmd._get_on_loop() is True
    assert cmd.distributed_context.on_loop is True


def test_on_loop_default_false() -> None:
    cmd = _default_command(task_id="t1", data=_FlagData())
    assert cmd._get_on_loop() is False
    assert cmd.distributed_context.on_loop is False


def test_on_loop_serialized_on_envelope() -> None:
    cmd = _on_loop_command(task_id="t1", data=_FlagData())
    with patch.object(cmd, "_should_use_redis_storage", return_value=False):
        transport = json.loads(cmd.serialize_for_transport())
    assert transport["envelope"]["on_loop"] is True
    assert transport["envelope"]["command_type"].endswith("_on_loop_command")
