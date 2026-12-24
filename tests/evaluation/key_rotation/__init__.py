"""
Motet - Key rotation evaluation package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Search before and after an organization's key is rotated, on the Docker
    test stack: ``run`` seeds an organization's files, facts and
    conversations (some shelved), asks every question, rotates the key
    (routine, then emergency twice) and asks again.

Dependencies:
    - tests.evaluation.key_rotation.run: the runner

Usage:
    python -m tests.evaluation.key_rotation.run

Notes:
    - See README.md in this folder.
"""
