"""
Motet - Bundle Lint Command Decorator Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Unit tests for the bundle lint rule that ``@motet.command`` is the one
    command decorator. A ``distributed_command`` decorator or import is a lint
    error that names ``@motet.command``, and the bundle catalog only lists
    functions decorated with ``@motet.command``.

Dependencies:
    - pytest
    - motet.core.bundles.bundle_lint: _lint_python_file
    - motet.core.bundles.bundle_catalog: _extract_bundle_catalog

Usage:
    pytest tests/unit/core/orchestration/test_bundle_lint_command_decorator.py -q

Notes:
    - Pure unit tests: synthetic source strings, no Docker, Redis, or network.
"""

import textwrap

from motet.core.bundles.bundle_lint import _lint_python_file
from motet.core.bundles.bundle_catalog import _extract_bundle_catalog


def _decorator_errors(src: str):
    errors = _lint_python_file("commands/cmd.py", textwrap.dedent(src))
    return [e for e in errors if "is not a Motet decorator" in e.message]


def test_motet_command_is_clean():
    errors = _decorator_errors('''\
        from motet_sdk import motet

        @motet.command(timeout_seconds=30)
        def my_cmd(data, motet):
            """Do the thing."""
            return {}
    ''')
    assert errors == []


def test_distributed_command_call_decorator_errors():
    errors = _decorator_errors('''\
        from motet_sdk import motet

        @distributed_command(timeout_seconds=30)
        def my_cmd(data, motet):
            """Do the thing."""
            return {}
    ''')
    assert len(errors) == 1
    assert errors[0].severity == "error"
    assert "my_cmd" in errors[0].message
    assert "@motet.command" in errors[0].message


def test_distributed_command_bare_and_attribute_decorators_error():
    errors = _decorator_errors('''\
        import motet_sdk

        @distributed_command
        def bare(data, motet):
            """Bare form."""

        @motet_sdk.distributed_command()
        def attr(data, motet):
            """Attribute form."""
    ''')
    assert sorted(e.line for e in errors) == [4, 8]  # the def lines


def test_distributed_command_import_errors():
    errors = _decorator_errors('''\
        from motet_sdk import distributed_command, MotetContext
    ''')
    assert len(errors) == 1
    assert errors[0].line == 1
    assert "@motet.command" in errors[0].message


def test_catalog_lists_only_motet_command_functions():
    files = {
        "manifest.yaml": b"type: tools\nnamespace: demo\nname: demo\nversion: 0.1.0\n",
        "commands/cmd.py": textwrap.dedent('''\
            from motet_sdk import motet

            @motet.command(timeout_seconds=30)
            def good(data, motet):
                """Good command."""

            @distributed_command()
            def old(data, motet):
                """Not a Motet command."""
        ''').encode(),
    }
    catalog = _extract_bundle_catalog("demo", files)
    assert catalog["commands"] == ["demo.good"]
