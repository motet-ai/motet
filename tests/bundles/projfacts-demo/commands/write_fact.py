"""
projfacts-demo commands: ``write_fact`` writes one project fact through
``motet.memory.store(scope="project")`` and returns the store's answer. A
bundle's project fact is held (``status: held``) until a tenant admin
approves it; only then does a turn in the project see it.
"""
from __future__ import annotations

from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class WriteFactData(BaseCommandData):
    """The project fact to write."""

    text: str = Field(..., description="The fact, one sentence about the project")
    kind: str = Field(default="knowledge", description="The fact's kind")
    subject: str = Field(default="", description="What the fact is about; empty for none")


@motet.command(timeout_seconds=60)
def write_fact(data: WriteFactData, motet: MotetContext) -> Dict[str, Any]:
    """Write one project fact and return the store's answer."""
    result = motet.memory.store(data.text, kind=data.kind, subject=data.subject or None, scope="project")
    return result if isinstance(result, dict) else result.model_dump()
