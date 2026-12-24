"""
Motet - Vault Rekey: every vault row sealed again under another master key

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Replaces the vault master key's hold on what is stored. ``reseal`` opens
    every row of ``vault.credentials`` with one key, seals it again with
    another, opens the result to check it, and writes all rows in one
    Postgres transaction: they are all under the new key or none is. Rows
    already under the new key are opened and left as they are, so a second
    run finishes what a first one began. ``sign_everyone_out`` ends what
    else the master key seals: every sign-in session, here and at the
    identity provider.

    Organizations' content is sealed under their own keys, which are vault
    rows; their values do not change, so no content is touched.

Dependencies:
    - motet.core.security.vault_service: ``VaultEncryption`` and the rows' binding
    - motet.core.security.vault_record: the table and its row shape
    - motet.core.security.sign_in_sessions, keycloak_organizations: the sign-outs
    - psycopg: one connection for the one transaction

Usage:
    The keys arrive on stdin as JSON, never in the arguments or the
    environment; the last line says what happened, without any value:

        echo '{"from": "...", "to": "..."}' | python -m motet.core.security.vault_rekey check
        echo '{"from": "...", "to": "..."}' | python -m motet.core.security.vault_rekey apply
        python -m motet.core.security.vault_rekey status < /dev/null
        python -m motet.core.security.vault_rekey sign-out < /dev/null

Notes:
    - Run ``apply`` with every process that holds the master key stopped. One
      that still runs could not read the rows, and what it writes would be
      under the old key; the table lock keeps it from writing meanwhile.
    - Valkey's copies of rows are not touched: the vault service reads past a
      copy sealed under a key it does not hold.
    - ``updated_at`` stays as it was: the credential-id locator orders by it.
    - Needs ``MOTET_VAULT_DATABASE_URL``: run it in a one-off platform container.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional

import structlog

from motet.core.security.vault_record import TABLE, VaultRecordUnavailable, row_from_db
from motet.core.security.vault_service import StoredRow, VaultEncryption, sealing_key_id

logger = structlog.get_logger(__name__)

MARKER = "VAULT_REKEY"
ACTIONS = ("status", "check", "apply", "sign-out")
BATCH_ROWS = 1000
LOCK_TIMEOUT = "30s"
# Rows named in a refusal; the count says how many there are.
NAMED_ROWS = 20

_ROWS_SQL = f"SELECT home, credential_id, encrypted_data, metadata, expires_at FROM {TABLE} ORDER BY home, credential_id"
_WRITE_SQL = (
    f"UPDATE {TABLE} AS c SET encrypted_data = n.encrypted_data "
    "FROM unnest(%s::text[], %s::text[], %s::text[]) AS n(home, credential_id, encrypted_data) "
    "WHERE c.home = n.home AND c.credential_id = n.credential_id"
)
_KEY_IDS_SQL = f"SELECT split_part(encrypted_data, '.', 2), count(*) FROM {TABLE} GROUP BY 1 ORDER BY 1"


class RekeyRefused(RuntimeError):
    """The rows were left as they are: one does not open, or the transaction did not end as it must."""


def _connect(dsn: Optional[str]) -> Any:
    import psycopg

    dsn = (dsn or os.environ.get("MOTET_VAULT_DATABASE_URL") or "").strip()
    if not dsn:
        raise VaultRecordUnavailable("MOTET_VAULT_DATABASE_URL is not set on this process")
    return psycopg.connect(dsn, connect_timeout=10)


def rows_by_key(dsn: Optional[str] = None) -> Dict[str, int]:
    """How many vault rows name each key id."""
    with _connect(dsn) as conn:
        return {str(key_id): int(count) for key_id, count in conn.execute(_KEY_IDS_SQL).fetchall()}


def reseal(source: VaultEncryption, target: VaultEncryption, *, write: bool, dsn: Optional[str] = None) -> Dict[str, Any]:
    """Open every row with ``source`` or ``target``; with ``write``, leave every one sealed under ``target``.

    ``RekeyRefused`` names the rows that open under neither, and nothing is
    written. Returns the counts and the two key ids.
    """
    resealed = already = 0
    refused: List[str] = []
    with _connect(dsn) as conn:
        if write:
            conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
            conn.execute(f"LOCK TABLE {TABLE} IN SHARE ROW EXCLUSIVE MODE")
        with conn.cursor(name="vault_rekey") as rows:
            rows.execute(_ROWS_SQL)
            while batch := rows.fetchmany(BATCH_ROWS):
                homes, ids, sealed = [], [], []
                for values in batch:
                    row = row_from_db(values)
                    binding = StoredRow.of(row.home, row.credential_id, row.metadata, row.encrypted_data).binding
                    under_target = sealing_key_id(row.encrypted_data) == target.key_id
                    try:
                        data = (target if under_target else source).decrypt_credential(row.encrypted_data, binding)
                    except RuntimeError as exc:
                        logger.error("vault_rekey_row_unreadable", home=row.home, credential_id=row.credential_id,
                                     error=str(exc))
                        refused.append(f"{row.home}/{row.credential_id}")
                        continue
                    if under_target:
                        already += 1
                        continue
                    text = target.encrypt_credential(data, binding)
                    if target.decrypt_credential(text, binding) != data:
                        raise RekeyRefused(f"{row.home}/{row.credential_id} did not open as it was sealed")
                    homes.append(row.home)
                    ids.append(row.credential_id)
                    sealed.append(text)
                resealed += len(ids)
                if write and ids and not refused:
                    written = conn.execute(_WRITE_SQL, (homes, ids, sealed)).rowcount
                    if written != len(ids):
                        raise RekeyRefused(f"{written} of {len(ids)} rows were written")
        if refused:
            shown = ", ".join(refused[:NAMED_ROWS]) + (", ..." if len(refused) > NAMED_ROWS else "")
            raise RekeyRefused(f"{len(refused)} vault rows do not open, so nothing was changed: {shown}")
        if write:
            left = {str(k): int(n) for k, n in conn.execute(_KEY_IDS_SQL).fetchall() if k != target.key_id}
            if left:
                raise RekeyRefused(f"rows would be left under other keys ({left}), so nothing was changed")
        conn.commit()
    return {"rows": resealed + already, "resealed": resealed if write else 0, "already": already,
            "from_key": source.key_id, "to_key": target.key_id}


def sign_everyone_out() -> Dict[str, Any]:
    """End every sign-in session: Motet's, whose refresh tokens the old key sealed, and Keycloak's.

    ``identity_provider`` is False when the stack has no Keycloak account to
    end its sessions with. Tokens of an organization's own identity provider
    are only checked here, never stored, and stay as they are.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.security import sign_in_sessions
    from motet.core.security.keycloak_organizations import platform_client

    ended = sign_in_sessions.end_all(get_sync_redis_client("vault_rekey"))
    keycloak = platform_client()
    if keycloak is not None:
        keycloak.end_every_session()
    return {"sign_ins_ended": ended, "identity_provider": keycloak is not None}


def run(action: str, keys: Dict[str, str]) -> Dict[str, Any]:
    """One action's report; raises when it did not happen."""
    if action == "status":
        return {"keys": rows_by_key(), "stack_key": VaultEncryption().key_id}
    if action == "sign-out":
        return sign_everyone_out()
    if action not in ACTIONS:
        raise ValueError(f"the action must be one of {', '.join(ACTIONS)}, got {action!r}")
    if not keys.get("from") or not keys.get("to"):
        raise ValueError('the keys arrive on stdin as {"from": "...", "to": "..."}')
    return reseal(VaultEncryption(keys["from"]), VaultEncryption(keys["to"]), write=action == "apply")


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    action = args[0] if args else "status"
    try:
        raw = sys.stdin.read().strip() if action in ("check", "apply") else ""
        report = {"ok": True, **run(action, json.loads(raw) if raw else {})}
    except Exception as exc:
        logger.error("vault_rekey_failed", action=action, error=str(exc), error_type=type(exc).__name__, exc_info=True)
        report = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(f"{MARKER} {json.dumps(report, sort_keys=True)}", flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
