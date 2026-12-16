"""
Motet - The API's check that a conversation is the caller's own

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    ``own_conversation`` answers the caller's (project, tenant, principal)
    when the conversation is theirs, and 404 otherwise: another person's
    conversation and an unclaimed one look the same as none. Admins get no
    standing here. The workspaces and previews routes use it for "the
    person's own" endpoints.

Dependencies:
    - motet.core.conversations.ownership: ``authorize_conversation_access_sync`` (no claim)
    - ..shared.get_principal_context: the caller's ids

Usage:
    from motet.interfaces.api.shared.ownership import own_conversation

    project_id, tenant_id, principal_id = await own_conversation(principal, "conv-1")

Notes:
    - The check runs off the event loop (the ownership read is blocking).
"""

from __future__ import annotations

import asyncio
from typing import Tuple

from fastapi import HTTPException

from ....core.types import Principal


async def own_conversation(principal: Principal, conversation_id: str) -> Tuple[str, str, str]:
    """The caller's (project, tenant, principal) when the conversation is theirs; 404 otherwise."""
    from ....core.conversations.ownership import ConversationAccessDenied, authorize_conversation_access_sync
    from . import get_principal_context

    project_id, tenant_id, principal_id = get_principal_context(principal)
    try:
        await asyncio.to_thread(authorize_conversation_access_sync, project_id=project_id, tenant_id=tenant_id,
                                principal_id=principal_id, conversation_id=conversation_id, bind_if_unclaimed=False)
    except (ConversationAccessDenied, ValueError):
        raise HTTPException(status_code=404, detail=f"No conversation {conversation_id} of yours in this project")
    return project_id, tenant_id, principal_id


__all__ = ["own_conversation"]
