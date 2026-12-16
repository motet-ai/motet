"""
Motet - Command audit record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-25

Description:
    A durable, access-controlled history of what ran: which command, for
    which tenant and principal, where, when, and how it ended. Workers
    append events to their tenant's audit stream (``events``); a platform
    consumer folds them into one Postgres row per command (``ingest``,
    ``store``); the schema is an Alembic migration (``migrate``).

Dependencies:
    - Valkey streams (``{tid}:audit:events``) for the write path
    - Postgres (``audit.command_events``) for the record

Usage:
    from motet.core.audit.events import emit_dispatched, CommandAuditRecorder
    from motet.core.audit.ingest import ingest_once

Notes:
    - Payloads, results, prompts, tool arguments and credentials are never
      recorded.
"""
