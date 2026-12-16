# Contributing Guide

For a maintainer, or someone Motet has invited to work in this repository. You will make a change the way the tree expects: a branch, the checks CI runs, tests, file headers, READMEs and a conventional commit. It is done in a clone of the repository.

## If you have not been invited

Thanks for wanting to help. Motet is always looking for **feedback** and for
people who want to **pilot** it. Email `hello@motet.dev`.

If you want to collaborate on Motet itself — bugs, docs, design, or a future
patch — write that address too. People are invited case by case.

Motet is **not accepting unsolicited pull requests**. Contributor terms for the
FSL runtime are not in place yet, so outside code is not merged until they
are.

The way to extend Motet today is a **bundle** on the Apache 2.0 SDK, not a
fork of `motet/`. See [Your first bundle](./your-first-bundle.md) and the
[SDK Reference](./sdk-reference.md).

The rest of this guide is for maintainers and anyone Motet has invited to work
in this repository.

## Make a change

### 1. Clone

```bash
git clone https://github.com/motet-ai/motet.git
cd motet
```

### 2. Create branch

```bash
# Create feature branch
git checkout -b feature/my-feature

# Or bugfix branch
git checkout -b fix/bug-description
```

**Branch Naming**:

- `feature/` - New features
- `fix/` - Bug fixes
- `docs/` - Documentation
- `refactor/` - Code refactoring

### 3. Make changes

Follow these guidelines:

- **Follow Code Style**: PEP 8 and type hints; pass the checks CI runs ([Code style](#code-style))
- **Write Tests**: Add tests for new features
- **Update Documentation**: Update READMEs and docstrings
- **Follow Patterns**: Use established patterns (see onboarding docs)
- **Add File Headers**: Include standardized file headers

### 4. Test changes

```bash
# Run unit tests locally, in parallel (tests that use Valkey reach it on localhost:6379)
pytest tests/unit/ -n auto

# Run specific test file
pytest tests/unit/test_my_feature.py

# Run with coverage
pytest --cov=motet tests/unit/

# The checks CI runs
uv run flake8 --select=F,E9 .
```

### 5. Commit changes

Use conventional commit format:

```bash
git commit -m "feat: add new feature

- Detailed description of changes
- Reference issue numbers (#123)
- Link to relevant public documentation or issues when applicable
"
```

**Commit Types**:

- `feat:` - New feature
- `fix:` - Bug fix
- `docs:` - Documentation
- `style:` - Code style (formatting)
- `refactor:` - Code refactoring
- `test:` - Tests
- `chore:` - Maintenance

### 6. Share the change

```bash
git push origin feature/my-feature
```

Open an internal review the way the team already does. Do not treat a public
fork-and-PR as the contribution path.

## Code style

### Formatting

The tree is not formatted with Black or isort, and CI does not enforce style. Do not run a formatter over `motet/`: it rewrites files you did not change. Follow PEP 8 in what you write, with lines up to 120 columns.

### Linting

CI runs flake8's bug class and two ratchets, not the full flake8 or mypy output:

```bash
# Undefined and unused names, redefinitions, syntax
uv run flake8 --select=F,E9 .
```

The ratchets hold the count of mypy errors and the count of broad `except` handlers that neither raise nor log: a change may lower either, never raise it. [Local Development Setup](./local-development-setup.md#linting) has the commands.

### File headers

All Python files must include standardized headers:

```python
"""
Motet - [Module Name]

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2025-11-26

Description:
    [Detailed description]

Dependencies:
    - [Key dependencies]

Usage:
    [Usage examples]

Notes:
    [Important notes]
"""
```

## Tests

### Write tests

```python
# A unit test calls the function itself with a mock context.
# The function returns its own data; the envelope is added by the decorator.
def test_my_command(mock_motet):
    result = my_command.__wrapped__(data=MyData(...), motet=mock_motet)
    assert result["result"] == "success"

# Integration tests run against the real stack, in Docker only:
#   docker-compose -f tests/docker-compose.test.yml run --rm test-runner
```

### Runtime tests

Test workflow execution. This test uses the workflow registry and executor, so it is runtime code:

```python
@pytest.mark.integration
def test_workflow_execution():
    """Test workflow execution."""
    from motet.core.workflow import WorkflowRegistry, WorkflowExecutor
    from motet_sdk.testing import MockMotetContext
    
    workflow = WorkflowRegistry.get("document_analysis")
    executor = WorkflowExecutor()
    motet = MockMotetContext()
    
    workflow.context = {
        "document_path": "/test/path",
        "document_type": "test"
    }
    
    result = executor.execute_workflow(workflow, motet)
    
    assert result["status"] == "completed"
    assert "extract" in result["steps"]
    assert "analyze" in result["steps"]
```

Test complete workflows end-to-end. `MotetStack` belongs to the runtime, so this test is runtime code:

```python
"""E2E tests for complete workflows."""

import pytest
from motet.core.stack import MotetStack
from motet.core.types import Message

@pytest.mark.e2e
async def test_document_analysis_e2e():
    """Test document analysis end-to-end."""
    stack = MotetStack()
    
    # Execute complete workflow
    response = await stack.chat([
        Message(
            role="user",
            content="Analyze the document at /test/document.pdf"
        )
    ])
    
    assert response.content is not None
    assert "analysis" in response.content.lower()
```

A bundle test calls the function and gets its data back, never an envelope. These helpers are for a runtime test that reads the response envelope the runtime wraps around a command's data:

```python
"""Test utilities."""

def create_mock_command_result(data: dict, status: str = "success"):
    """Create a mock response envelope."""
    return {
        "status": status,
        "data": data,
        "error": None,
        "metadata": {
            "command_id": "test-command-id",
            "command_type": "my-bundle.my_command",
            "execution_time_ms": 100,
        },
        "warnings": [],
    }

def assert_command_success(result: dict):
    """Assert command succeeded."""
    assert result["status"] == "success"
    assert "data" in result

def assert_command_error(result: dict, error_type: str = None):
    """Assert command failed."""
    assert result["status"] == "error"
    assert "error" in result
    if error_type:
        assert result["error"]["type"] == error_type
```

### Test coverage

- **New Features**: Must have tests
- **Bug Fixes**: Must have regression tests
- **Coverage**: Maintain or improve coverage
- **All Tests Pass**: Ensure all tests pass before sharing a change

## Documentation

### Update READMEs

Update the README in the directory you changed, and check the parent one too — a new command usually belongs in both. Before committing, check and update READMEs:

1. **Check Parent README**: Read README in parent directory
2. **Update if Needed**: Update to reflect code changes
3. **Verify Examples**: Ensure examples work with current code
4. **Update Architecture**: Update architecture references if needed

### Add docstrings

```python
def my_function(param: str) -> Dict[str, Any]:
    """
    Function description.
    
    Args:
        param: Parameter description
    
    Returns:
        Return value description
    
    Raises:
        ValueError: When parameter is invalid
    """
    pass
```

### Update documentation

- Update relevant documentation sections
- Add examples for new features
- Update architecture diagrams if needed
- Link to relevant docs when applicable

## Before you share a change

Use this when a change is invited (maintainers, or a patch Motet asked for).
Unsolicited external pull requests are not accepted.

### The checklist

1. All tests pass
2. The checks CI runs pass (file headers, `flake8 --select=F,E9`, the two ratchets)
3. No formatter run over files you did not change
4. Documentation updated
5. File headers added/updated (`Last Modified` only — no `Created:`)
6. READMEs checked and updated

### Change notes

1. **Clear Description**: Explain what and why
2. **Testing Notes**: Explain how to test
3. **Breaking Changes**: Note any breaking changes

### What a reviewer checks

Reviewers check:

- Code follows style guidelines
- Tests are comprehensive
- Documentation is updated
- No breaking changes (or documented)
- Follows established patterns
- Security considerations addressed

## The limits

- Unsolicited pull requests are not accepted, and outside code is not merged until contributor terms for the FSL runtime are in place.
- The way to extend Motet is a bundle on the Apache 2.0 SDK, not a fork of `motet/`.
- CI does not enforce style, and the tree is not formatted with Black or isort. Do not run a formatter over `motet/`.
- The two ratchets may be lowered by a change, never raised.

## Where to go next

- [Project Structure](./project-structure.md): where things are in the tree
- [Local Development Setup](./local-development-setup.md): the stack, the tests and the checks on your machine
- [Core Concepts Overview](./core-concepts-overview.md): the product-level map
- [Troubleshooting Guide](./troubleshooting-guide.md#getting-help): where to ask, and what to include
