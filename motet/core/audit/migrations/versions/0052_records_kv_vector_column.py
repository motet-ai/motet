"""
Motet - Platform migration 0052: the change log's vectors as pgvector vectors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Enables the ``vector`` extension (pgvector) and turns
    ``records.kv.embedding`` from bytea (the little-endian float32 bytes
    Valkey holds) into ``vector`` (no fixed length: vectors of several
    embedding models live side by side), so the search over shelved
    conversations ranks rows in Postgres (``<=>``) instead of reading every
    vector out. Every stored vector is converted once, exactly: each value
    is written as the double it widens to, which pgvector reads back to the
    same float32. A vector with a NaN or an infinity, or bytes that are not
    float32 values, is left with no vector (pgvector refuses them).

Dependencies:
    - alembic (op.execute, the bind's psycopg connection)
    - pgvector, installed in the Postgres image (``CREATE EXTENSION vector``)

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - On the ``expand`` branch, in the migration's transaction: the ingest
      waits for the conversion (changes stay queued in the tenants'
      streams). From the commit until the new platform starts, the
      previous build's ingest fails its batches of vector rows (it sends
      bytes) and retries them, and its restores and shelved-conversation
      reads fail; the new platform's ingest writes the queued changes.
    - The migrator's login creates the extension: it owns the database.
"""

import math
import struct
from array import array
from typing import Any, Callable, Optional

from alembic import op

revision = "0052_records_kv_vector_column"
down_revision = "0051_records_kv_partitioned"
branch_labels = None
depends_on = None

_BATCH = 1000


def _literal(raw: bytes) -> Optional[str]:
    if not raw or len(raw) % 4:
        return None
    values = struct.unpack(f"<{len(raw) // 4}f", raw)
    if not all(math.isfinite(v) for v in values):
        return None
    return "[" + ",".join(map(repr, values)) + "]"


def _bytes(sent: bytes) -> bytes:
    (dim,) = struct.unpack_from(">H", sent)
    values = array("f")
    values.frombytes(sent[4:4 + 4 * dim])
    values.byteswap()
    return values.tobytes()


def _convert(select_sql: str, update_sql: str, convert: Callable[[bytes], Any]) -> None:
    conn = op.get_bind().connection.driver_connection
    if conn is None:
        raise RuntimeError("migration 0052 needs the bind's psycopg connection")
    with conn.cursor(name="kv_vectors") as rows, conn.cursor() as write:
        rows.execute(select_sql)
        while True:
            batch = rows.fetchmany(_BATCH)
            if not batch:
                break
            write.executemany(update_sql, [(convert(bytes(vector)), tenant, key, member)
                                           for tenant, key, member, vector in batch])


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("ALTER TABLE records.kv ADD COLUMN embedding_vector vector")
    _convert("SELECT tenant_id, key, member, embedding FROM records.kv WHERE embedding IS NOT NULL",
             "UPDATE records.kv SET embedding_vector = %s::vector WHERE tenant_id = %s AND key = %s AND member = %s",
             _literal)
    op.execute("ALTER TABLE records.kv DROP COLUMN embedding")
    op.execute("ALTER TABLE records.kv RENAME COLUMN embedding_vector TO embedding")


def downgrade() -> None:
    op.execute("ALTER TABLE records.kv ADD COLUMN embedding_bytes bytea")
    _convert("SELECT tenant_id, key, member, vector_send(embedding) FROM records.kv WHERE embedding IS NOT NULL",
             "UPDATE records.kv SET embedding_bytes = %s WHERE tenant_id = %s AND key = %s AND member = %s",
             _bytes)
    op.execute("ALTER TABLE records.kv DROP COLUMN embedding")
    op.execute("ALTER TABLE records.kv RENAME COLUMN embedding_bytes TO embedding")
