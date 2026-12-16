"""
Motet - A command's content: its data and result, wherever they are still kept

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    What "Show inputs and result" reads, after the access check let the
    reader through: a command's working state (``cmd:data``, kept two
    times its timeout and at least five minutes, and its result from
    ``cmd:outcome``, kept as long; both sealed) while it lasts, else the activity
    record's entry for it (kept while a case's diagnostics part recorded
    its scope, seven days past the part's end). Each part that is stored
    but does not open is named in ``read_errors``, never shown as absent.

Dependencies:
    - motet.core.distributed.redis_command_data_manager: the working state
    - motet.core.activity.store: the activity record's entries

Usage:
    from motet.core.activity.content import command_content

    content = command_content("acme", "default", "cmd-1")
    content["source"]   # working_state | activity_record | none

Notes:
    - The tenant and project come from the command's own record (the audit
      row or its ``cmd:meta``), never from the blob: the envelope is opened
      under the identity the command ran as.
"""

from __future__ import annotations

from typing import Any, Dict

SOURCE_WORKING_STATE = "working_state"
SOURCE_ACTIVITY_RECORD = "activity_record"
SOURCE_NONE = "none"
UNREADABLE = "record_unreadable"


def working_state(tenant_id: str, project_id: str, command_id: str) -> Dict[str, Any]:
    """The command's data and result from its working state: ``{"data", "result", "read_errors"}``."""
    from motet.core.distributed.redis_command_data_manager import (
        CommandDataMissing, CommandResultMissing, get_redis_command_data_manager,
    )
    from motet.core.security.record_errors import RecordUnreadable

    manager = get_redis_command_data_manager()
    out: Dict[str, Any] = {"data": None, "result": None, "read_errors": {}}
    try:
        out["data"] = manager.retrieve_command_data(f"cmd:data:{command_id}", tenant_id=tenant_id,
                                                    project_id=project_id)
    except CommandDataMissing:
        pass
    except RecordUnreadable:
        out["read_errors"]["data"] = UNREADABLE
    try:
        envelope = manager.find_command_wait_outcome(command_id, tenant_id=tenant_id, project_id=project_id)
        if isinstance(envelope, dict):
            out["result"] = envelope.get("result")
    except CommandResultMissing:
        pass
    except RecordUnreadable:
        out["read_errors"]["result"] = UNREADABLE
    return out


def command_content(tenant_id: str, project_id: str, command_id: str) -> Dict[str, Any]:
    """The command's data and result from its working state, else its activity entry; where they came from."""
    from motet.core.activity.store import command_entries, open_entry, public_part
    from motet.core.security.record_errors import RecordUnreadable

    state = working_state(tenant_id, project_id, command_id)
    if state["data"] is not None or state["result"] is not None or state["read_errors"]:
        return {"source": SOURCE_WORKING_STATE, "kept_until": None, **state}
    entries = command_entries(tenant_id, command_id)
    if not entries:
        return {"source": SOURCE_NONE, "kept_until": None, "data": None, "result": None, "read_errors": {}}
    # A command may have a diagnostics and an actions entry; one with its content sealed in answers.
    entry = next((e for e in entries if e.get("sealed")), entries[0])
    read_errors: Dict[str, str] = {}
    opened: Dict[str, Any] = {}
    try:
        opened = open_entry(entry)
    except RecordUnreadable:
        read_errors["entry"] = UNREADABLE
    return {"source": SOURCE_ACTIVITY_RECORD, "kept_until": entry.get("expires_at"), "entry": public_part(entry),
            "data": opened.get("data"), "result": opened.get("outcome"), "read_errors": read_errors}


__all__ = ["SOURCE_ACTIVITY_RECORD", "SOURCE_NONE", "SOURCE_WORKING_STATE", "command_content", "working_state"]
