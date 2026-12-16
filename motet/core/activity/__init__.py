"""
Motet - The activity record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    What agents did, recorded in the public and sealed type: entries
    written from seats and workers to the tenant's activity stream
    (``record``), ingested into ``audit.activity_entries`` and read back
    (``store``), and a command's content as "Show inputs and result" reads
    it (``content``).

Dependencies:
    - motet.core.privacy.sealed_record: the sealed part

Usage:
    from motet.core.activity.record import diagnostics_for, record_command
    from motet.core.activity.content import command_content

Notes:
    - Modules are imported by name; this package exports nothing itself.
"""
