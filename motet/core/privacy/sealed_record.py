"""
Motet - The public and sealed record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    The one type every producer of a record fills in two parts: its
    public part (metadata: ids, names of commands and tools, timing,
    outcome, error codes; readable by the admins it concerns) and its
    sealed part (content: a command's data and result, a person's words,
    output of code Motet does not write; sealed under the tenant's key,
    bound to the record's key, tenant, project and principal). Nothing else
    is stored. ``seal`` turns a record into what is stored; ``open_content``
    gives the content back to a reader the access check let through.

Dependencies:
    - motet.core.security.encrypted_payload_store: the envelope under the tenant's key

Usage:
    from motet.core.privacy.sealed_record import SealedRecord, open_content

    stored = SealedRecord(public={"command_id": "c1", "status": "completed"},
                          content={"data": {...}, "result": {...}}).seal(
        key="acme:activity:e1", tenant_id="acme", project_id="default", principal_id="ada")
    content = open_content(stored["sealed"], key="acme:activity:e1", tenant_id="acme",
                           project_id="default", principal_id="ada")

Notes:
    - A seat seals with the key its lease resolves; the API opens with the
      platform's. The sealed part's labels (tenant, project, principal) are
      checked on open against the reader's expectation.
    - ``MAX_CONTENT_BYTES`` caps the sealed part: a larger content is
      replaced by a note of its size, so one record never carries a whole
      file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

#: The largest content one record seals (as JSON); larger is replaced by a note of its size.
MAX_CONTENT_BYTES = 256 * 1024
_SERVICE = "sealed_record"


def _store() -> Any:
    from motet.core.security.encrypted_payload_store import get_sync_encrypted_payload_store

    return get_sync_encrypted_payload_store(_SERVICE)


def _isolation(tenant_id: str, project_id: str, principal_id: str) -> Any:
    from motet.core.security.encrypted_payload_store import IsolationContext

    return IsolationContext(tenant_id=tenant_id, principal_id=principal_id or None, project_id=project_id or None)


def _bounded(content: Dict[str, Any]) -> Dict[str, Any]:
    size = len(json.dumps(content, default=str, separators=(",", ":")).encode("utf-8"))
    if size <= MAX_CONTENT_BYTES:
        return content
    return {"omitted": f"content of {size} bytes is over the record's {MAX_CONTENT_BYTES}-byte cap"}


@dataclass(frozen=True)
class SealedRecord:
    """A record's public part and its content; ``seal`` gives what is stored."""

    public: Dict[str, Any]
    content: Optional[Dict[str, Any]] = field(default=None)

    def seal(self, *, key: str, tenant_id: str, project_id: str, principal_id: str) -> Dict[str, Any]:
        """``{"public": ..., "sealed": mapping or None}``: the content sealed under the tenant's key at ``key``."""
        from motet.core.security.encryption_contexts import EncryptionContext

        sealed = None
        if self.content is not None:
            sealed = _store().seal_json(key=key, payload=_bounded(json.loads(json.dumps(self.content, default=str))),
                                        isolation=_isolation(tenant_id, project_id, principal_id),
                                        context=EncryptionContext.ACTIVITY_RECORD.value)
        return {"public": dict(self.public), "sealed": sealed}


def open_content(sealed: Dict[str, Any], *, key: str, tenant_id: str, project_id: str,
                 principal_id: str) -> Dict[str, Any]:
    """The content of a sealed part; raises ``RecordUnreadable`` when it does not open, ``PermissionError`` when its
    labels are not the expected tenant, project and principal."""
    from motet.core.security.encryption_contexts import EncryptionContext

    opened = _store().decrypt_json(key=key, data=sealed, isolation=_isolation(tenant_id, project_id, principal_id),
                                   context=EncryptionContext.ACTIVITY_RECORD.value)
    return opened if isinstance(opened, dict) else {"value": opened}


__all__ = ["MAX_CONTENT_BYTES", "SealedRecord", "open_content"]
