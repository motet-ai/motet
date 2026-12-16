# Test a bundle

For a developer testing a bundle's commands and tools. You will call a command with a mock context, stub the commands it calls, and test what it does when one of them fails. It is done on your machine with `pytest`, which you install beside the SDK (`pip install pytest`); no worker and no stack is needed.

## Call the command with a mock context

A bundle test imports `motet_sdk` and the bundle's own modules, and needs no worker and no runtime: under the SDK, `@motet.command` leaves the function as written, so the test calls it directly.

```python
"""Tests for text analysis command."""

import pytest
from unittest.mock import Mock
from motet_sdk.testing import MockMotetContext

from commands.text_analysis import TextAnalysisData, text_analysis

@pytest.fixture
def mock_motet():
    """Create mock motet context."""
    return MockMotetContext(
        command_id="test-command-id",
        task_id="test-task-id",
        tools=Mock(),
    )

def test_text_analysis_basic(mock_motet):
    """Test basic text analysis."""
    data = TextAnalysisData(text="This is a test sentence.")

    result = text_analysis(data, mock_motet)
    
    assert result["word_count"] == 5
    assert result["char_count"] == 24
    assert "sentiment" in result

def test_text_analysis_keeps_history(mock_motet):
    """Test that each analysis is added to the user's history in state."""
    text_analysis(TextAnalysisData(text="This is a test."), mock_motet)
    result = text_analysis(TextAnalysisData(text="And another one."), mock_motet)

    # state is an in-memory store on the mock: read back what the command kept
    assert result["previous_analyses"] == 1
    assert len(mock_motet.state.get("analyses", scope="user")) == 2

def test_text_analysis_empty_text(mock_motet):
    """Test text analysis with empty text."""
    data = TextAnalysisData(text="")
    
    with pytest.raises(ValueError, match="Text cannot be empty"):
        text_analysis(data, mock_motet)
```

`MockMotetContext` gives a command only the resources the test passes in. A command that reaches for one it was not given fails in the test. `state` is the exception: it is an in-memory store with the runtime's scopes and rules.

`motet.do()` is synchronous, so these tests are plain `def`, not `async def`. The response envelope is applied by the runtime, not in the test, so assert on your returned data rather than on a `status` field.

## Stub the commands it calls

`MockMotetContext` raises `NotImplementedError` from `do`, `join`, `apply` and `dispatch` until the test stubs them. Test command composition with a stubbed `motet.do()`:

```python
def test_command_composition(mock_motet):
    """Test command composition."""
    # Stub motet.do() to return expected results
    mock_motet.do = Mock(side_effect=[
        {"result": "extracted"},
        {"result": "processed"},
        {"result": "stored"}
    ])
    
    result = my_composed_command(data, mock_motet)
    
    # Verify composition
    assert mock_motet.do.call_count == 3
    assert result["status"] == "complete"
```

## Test what it does when a call fails

```python
def test_error_handling(mock_motet):
    """Test error handling."""
    # Simulate error
    mock_motet.tools.execute = Mock(side_effect=Exception("Tool error"))
    
    with pytest.raises(Exception):
        my_command(data, mock_motet)
    
    # Verify error was logged
    # (check logs or mock logger)
```

A child command that fails raises `CommandExecutionError` in the caller. Stub the call to raise, and assert on what your command does next:

```python
from unittest.mock import Mock

from motet_sdk import BaseCommandData, CommandExecutionError, MotetContext, motet
from motet_sdk.testing import MockMotetContext

class HeadlinesData(BaseCommandData):
    topic: str

@motet.command()
def headlines(data: HeadlinesData, motet: MotetContext) -> dict:
    """Headlines for a topic; none when the news bundle fails."""
    try:
        articles = motet.commands.run("get-news.fetch_articles", {"topic": data.topic})
    except CommandExecutionError:
        articles = []
    return {"articles": articles}

def test_headlines_are_empty_when_the_child_fails():
    failure = CommandExecutionError(
        error_type="TimeoutError",
        message="upstream timed out",
        details={},
        recoverable=True,
        command_type="get-news.fetch_articles",
        command_id="test-child",
    )
    context = MockMotetContext(commands=Mock(run=Mock(side_effect=failure)))

    result = headlines(HeadlinesData(topic="ai"), context)

    assert result["articles"] == []
```

## Test a fan-out

The command under test applies `text_analysis` to every text it is given, as `commands/analyze_batch.py`:

```python
from typing import Any, Dict, List

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet

from commands.text_analysis import text_analysis


class BatchData(BaseCommandData):
    """Input for analyzing several texts."""

    texts: List[str] = Field(..., description="Texts to analyze, one analysis each")


@motet.command(timeout_seconds=120)
def analyze_batch(data: BatchData, motet: MotetContext) -> Dict[str, Any]:
    """Analyze each text with text_analysis, in parallel."""
    analyses = motet.apply(text_analysis, inputs=[{"text": t} for t in data.texts])
    return {"analyses": analyses}
```

The test stubs `motet.apply` to run the command body on each input:

```python
from commands.analyze_batch import BatchData, analyze_batch
from commands.text_analysis import TextAnalysisData


def test_fan_out():
    """The command applies text_analysis to every input."""
    from unittest.mock import Mock
    from motet_sdk.testing import MockMotetContext

    motet = MockMotetContext()
    # motet.apply fans out one command over many inputs, in parallel.
    # The stub runs the command body on each input in turn.
    motet.apply = Mock(side_effect=lambda command, inputs, **kwargs: [
        command(TextAnalysisData(**item), motet) for item in inputs
    ])

    result = analyze_batch(BatchData(texts=[f"Text {i}" for i in range(10)]), motet)

    assert len(result["analyses"]) == 10
```

## Share fixtures between tests

```python
"""Common test fixtures."""

import pytest
from unittest.mock import Mock
from motet_sdk.testing import MockMotetContext

@pytest.fixture
def mock_motet():
    """Create mock motet context."""
    motet = MockMotetContext(
        command_id="test-command-id",
        task_id="test-task-id",
        conversation_id="test-conversation-id",
        tenant_id="test-tenant-id",
        principal_id="test-principal-id",
        memory=Mock(),
        tools=Mock(),
        vault=Mock(),
        models=Mock(infer=Mock(return_value={"content": "mock response"})),
    )
    motet.do = Mock(return_value={"result": "mock result"})
    return motet

@pytest.fixture
def test_motet():
    """A context with no resources: only state, streaming and identity work."""
    return MockMotetContext()
```

## Run the whole bundle as a seat runs it

To run the whole bundle as a seat runs it (its manifest, its permissions, its own process), use `LocalRuntime` from `motet_sdk.testing` ([SDK reference: Testing](./sdk-reference.md#testing)). `motet bundle run NAME [PATH]` does the same from the shell.

## The limits

- `MockMotetContext` gives a command only the resources the test passes in. `state` is the exception: an in-memory store with the runtime's scopes and rules.
- `do`, `join`, `apply` and `dispatch` raise `NotImplementedError` until the test stubs them.
- The response envelope is applied by the runtime, not in the test. A bundle test gets the function's data back, never a `status` field.
- A mock context checks nothing of the manifest. What the bundle may reach is checked by `LocalRuntime` and by a stack.
- Tests of a workflow's execution, or of a whole stack, use the runtime and are runtime code: the [Contributing Guide](./contributing-guide.md#runtime-tests) has them.

## Where to go next

- [SDK reference: Testing](./sdk-reference.md#testing): `MockMotetContext`, `LocalRuntime` and the resume check
- [From your machine to production](./from-your-machine-to-production.md): what a local test proves and what only a stack does
- [Best Practices](./best-practices.md): what to test for (retries, failure paths)
- [Compose commands](./command-composition-patterns.md): the helpers these tests stub
