"""
Motet - Fixtures of the orchestration tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Makes the fixtures of ``tests.fixtures.inbox_turns`` available to
    the tests here: a Valkey, a conversation of the test's own, and the
    commands a release resumed.

Dependencies:
    - tests.fixtures.inbox_turns: the fixtures

Usage:
    def test_it(conversation: str, woken: List[str]) -> None: ...

Notes:
    - A test module that defines a fixture of the same name uses its own
"""

from tests.fixtures.inbox_turns import conversation, valkey, woken  # noqa: F401
