"""
Motet - Memory Prompt Section

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    The system prompt section that tells an agent how memory works in its
    turn, chosen by the organization's memory policy. With background
    extraction on, remembering and forgetting happen after the turn without
    a tool, so the agent only acknowledges them; with extraction off, the
    agent stores and forgets through the memory tools. Either way it is
    told to search the user's earlier conversations when they refer to one.
    With memory off there is no section.

Dependencies:
    - motet.core.memory.policy: ResolvedMemoryPolicy (``memory``, ``extraction``)

Usage:
    from motet.core.memory.prompt import with_memory_section

    system_prompt = with_memory_section(agent_prompt, policy)

Notes:
    - Agent turns add the section to the agent's own system prompt
      (``agent_turn``), so a bundle agent's prompt gets it too.
    - Tool names are canonical; ``model.py`` rewrites them to wire form in
      authored system prompts. A ``tool_name`` value passed to
      ``core.tool_call`` is quoted and stays canonical.
    - The section names how to call ``core.conversation_search`` and the
      memory tools through ``core.tool_call``, so a turn reaches them without
      a ``core.tools_search`` round trip.
"""

from __future__ import annotations

from typing import Any, Optional

_AUTOMATIC = (
    "Memory: after each turn Motet saves what the user tells you about themselves and "
    "forgets what they ask it to forget; you do not need a tool for that. When the user "
    "asks you to remember or forget something, say you will and carry on."
)
_BY_TOOL = (
    "Memory: Motet keeps only what you save. When the user asks you to remember something, "
    "call core.tool_call with tool_name \"core.memory_store\" and parameters "
    "{\"content\": the fact}; when they ask you to forget something, call core.tool_call "
    "with tool_name \"core.memory_forget\" and parameters {\"description\": what to forget}."
)
_RECALLED = "What Motet remembers about the user arrives in a system message before their latest message."
_EARLIER_CONVERSATIONS = (
    "Earlier conversations: you see only this conversation. When the user refers to "
    "something from another conversation (what you told them, what was decided, an "
    "earlier plan) and it is not here, look it up before you answer: call core.tool_call "
    "with tool_name \"core.conversation_search\" and parameters {\"query\": the user's "
    "question}. Do not say you cannot see earlier chats without searching."
)


def memory_prompt_section(policy: Optional[Any]) -> str:
    """The memory section for a turn under ``policy``; empty when memory is off or the policy is unknown."""
    if policy is None or not getattr(policy, "memory", False):
        return ""
    how = _AUTOMATIC if getattr(policy, "extraction", False) else _BY_TOOL
    return f"{how} {_RECALLED}\n\n{_EARLIER_CONVERSATIONS}"


def with_memory_section(system_prompt: str, policy: Optional[Any]) -> str:
    """``system_prompt`` with the policy's memory section after it."""
    section = memory_prompt_section(policy)
    if not section:
        return system_prompt
    return f"{system_prompt.rstrip()}\n\n{section}" if system_prompt.strip() else section
