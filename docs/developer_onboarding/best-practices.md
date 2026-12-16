# Best Practices

For a developer writing a bundle's commands and tools. Ten conventions worth following, and the reason behind each. Where a rule has a real cost, that is stated too.

## Give a command typed data

Use the decorator, annotate both parameters, and make the data model a `BaseCommandData`. These travel together: the decorator reads the type hints to build the command, and the Pydantic model is what makes the data serializable across a queue and validated on arrival.

```python
# ✅ Types are load-bearing, not decoration
from typing import Any, Dict

from motet_sdk import BaseCommandData, MotetContext, motet
from pydantic import Field

class MyData(BaseCommandData):
    value: str = Field(..., min_length=1, max_length=100)
    optional: int = Field(default=0, ge=0, le=100)

@motet.command()
def my_command(data: MyData, motet: MotetContext) -> Dict[str, Any]:
    """Process the validated value."""
    return {"result": process(data.value)}

# ❌ Untyped: no validation, and the decorator cannot infer the data model
@motet.command()
def my_command(data, motet):
    """Process the value, unvalidated."""
    return {"result": data["value"]}
```

A plain `Dict[str, Any]` is the trap, because it fails at the far end of a queue on another machine rather than at the call site.

## Write descriptions that can be discovered

Tool and command descriptions — and `Field(..., description="...")` on data models — are indexed for semantic search, so they are how users' natural-language requests find your code. Write them task-oriented. See [Tool Ecosystem — Descriptions are indexed for discovery](./tool-ecosystem.md#descriptions-are-indexed-for-discovery).

## Design for at-least-once delivery

Commands may be retried after timeouts, worker restarts, reconnects, or transient failures. Treat execution as **at-least-once**, never exactly-once. This is the item on this page most likely to cause a real incident, because the failure is invisible in testing and shows up as duplicate charges or duplicate emails in production.

- Your command may run more than once for the same logical request.
- Side effects (writes, external API calls, notifications) should be idempotent where practical.
- Use stable dedupe keys (`command_id`, `task_id`, or a domain idempotency key) for operations that must not apply twice.

```python
# ✅ Idempotent write with a dedupe key
@motet.command()
def create_invoice(data: CreateInvoiceData, motet: MotetContext) -> Dict[str, Any]:
    """Create an invoice once per idempotency key."""
    existing = db.get_invoice_by_idempotency_key(data.idempotency_key)
    if existing:
        return {"invoice_id": existing.id, "deduped": True}

    invoice = db.create_invoice(
        customer_id=data.customer_id,
        amount=data.amount,
        idempotency_key=data.idempotency_key,
    )
    return {"invoice_id": invoice.id, "deduped": False}
```

```python
# ❌ Duplicate side effect on retry
@motet.command()
def send_welcome_email(data: WelcomeEmailData, motet: MotetContext) -> Dict[str, Any]:
    """Send the welcome email."""
    email_provider.send(to=data.email, template="welcome")  # can send twice
    return {"sent": True}
```

Practical checklist: deterministic IDs or unique constraints for created records, idempotency keys checked before side effects, provider-supported idempotency keys on external calls, and returning the prior result for a duplicate rather than failing.

## Run independent work in parallel

Independent work should not run in a loop. A sequential loop costs the sum of every item; `apply` dispatches concurrently, so wall time falls to roughly the slowest item per batch.

```python
# ❌ Sequential when the items are independent
for item in data.items:
    results.append(motet.do(process_item, data=ItemData(item=item)))

# ✅ Parallel, with a bound on concurrency
results = motet.apply(
    process_item,
    inputs=[{"item": item} for item in data.items],
    batch_size=10
)
```

`inputs` is a list of **dicts**, not command data models — each dict merges with `command_template` to build one command's data.

The ceiling is `batch_size` and the number of free workers, so measure rather than assuming a multiplier. `batch_size` exists for the case where unbounded fan-out would exhaust a downstream resource — a rate-limited API or a connection pool — and there the smaller batch is faster overall.

Use `motet.join()` for a handful of *different* commands in parallel, `motet.apply()` for the *same* command over many inputs, and `motet.maybe()` when a failure is acceptable:

```python
# Cache lookups should not fail the command
result, error = motet.maybe(get_cache, data=CacheData(key="expensive_op"))
if error:
    result = expensive_operation()
    motet.do(store_cache, data=StoreCacheData(key="expensive_op", value=result))
return result
```

## Reach for workflows when steps outgrow a function

Chained `motet.do()` calls are fine for two or three steps. Past that, a workflow gives you dependency ordering, per-step retries, and state that survives a worker restart — none of which you get from a Python function that dies with its worker. A bundle declares its workflows in YAML; the Python form below is runtime code.

```python
workflow = Workflow(
    workflow_id="complex_process",
    steps={
        "step1": WorkflowStep(step_id="step1", name="Step 1", ...),
        "step2": WorkflowStep(step_id="step2", name="Step 2", dependencies=["step1"], ...),
        "step3": WorkflowStep(step_id="step3", name="Step 3", dependencies=["step2"], ...),
    }
)
```

## Memory is facts about the person

`motet.memory` is the person's long-term memory: one-sentence facts about them, written to them ("You prefer email contact"), which the agent recalls in their later conversations and which they read and edit in their memory panel. Store a fact only when it is about the person and worth keeping; a command's scratch values, reports and progress belong in `motet.state` or the artifact store, where they do not crowd the person's recall.

```python
motet.state.set("last_calculation", {"total": 42}, scope="conversation")
motet.memory.store("You prefer email contact", kind="preference", subject="contact channel",
                   source="user_stated")
```

Give a fact a `subject` when a later fact should replace it (a new phone number supersedes the old one), and leave it out when facts add up (a second pet).

## Log with context and re-raise

Log with context and re-raise. A bare `except` that swallows the exception is worse than no handler, because the command reports success.

```python
try:
    result = risky_operation()
    return {"result": result}
except Exception as e:
    logger.error(
        "operation_failed",
        error=str(e),
        command_id=motet.command_id,
        exc_info=True
    )
    raise
```

Include `command_id` and `task_id` in log events. In a distributed system this is what lets you reconstruct one request across several workers; without it you have lines from many interleaved requests.

Raise an ordinary exception to fail. Its class name crosses the wire as the error's `type`, and a caller that used `motet.do` catches it as a `CommandExecutionError` carrying that type:

```python
raise ValueError("items is empty")
```

## Reach models through the runtime

Calling a provider SDK directly inside a command skips routing, cost tracking, and budget enforcement, and the spend becomes invisible:

```python
# ❌ WRONG: bypasses routing, cost tracking, and budgets
def process_data(data):
    result = model.infer(data)
    return result

# ✅ CORRECT: goes through the runtime
@motet.command()
def process_data(data: ProcessData, motet: MotetContext):
    """Answer the messages with a model."""
    result = motet.models.infer("openai", "gpt-4o-mini", data.messages)
    return result
```

## Take identity from the context

Take identity from the context, never from the payload. `motet.principal_id` and `motet.tenant_id` come from a verified JWT; the same fields in a request body are attacker-controlled.

```python
# ✅ Verified
tenant_id = motet.tenant_id

# ❌ Spoofable
tenant_id = request.json["tenant_id"]
```

Tenant scoping on memory is automatic and has no override parameter, so the thing to avoid is querying a *foreign* store — your own database — without scoping it yourself:

```python
# ❌ Your own tables are not scoped for you
return database.query(data.query)

# ✅ Either use motet.memory, or scope the query with motet.tenant_id
return database.query(data.query, tenant_id=motet.tenant_id)
```

Roles are not on `MotetContext`. Enforce them at the API boundary where the token is verified, and see [Identity and authorization in your code](./identity-and-authorization.md) for the full picture.

## Call the command function in its tests

Call the command function directly. `MockMotetContext` from `motet_sdk.testing` supplies the context, with the resources the test passes in:

```python
from unittest.mock import Mock

import pytest
from motet_sdk.testing import MockMotetContext

def test_my_command():
    result = my_command(data=MyData(value="test"), motet=MockMotetContext())
    assert result["result"] == "success"

def test_error_handling():
    mock = MockMotetContext(tools=Mock(execute=Mock(side_effect=Exception("Error"))))
    with pytest.raises(Exception):
        my_command(data=MyData(value="test"), motet=mock)
```

Test the failure paths specifically. Most command bugs are in the error branch, which never runs in a happy-path test.

## Name and document a command for its readers

Name commands for what they do to what (`analyze_customer_feedback`, not `process`), since command names appear in traces, logs, and the tool list an LLM chooses from — a vague name costs you at every one of those.

Docstrings should carry the argument contract, what comes back, what it raises, and an example:

```python
@motet.command()
def analyze_text(data: TextAnalysisData, motet: MotetContext) -> Dict[str, Any]:
    """
    Analyze text for sentiment, entities, and key phrases.

    Args:
        data: Text to analyze plus optional model selection
        motet: Motet context for resource access

    Returns:
        Dict with sentiment, entities, and phrases

    Raises:
        ValueError: When text is empty

    Example:
        result = motet.do(analyze_text, data=TextAnalysisData(text="..."))
    """
```

## The limits

- Execution is at-least-once, never exactly-once: a command may run more than once for the same logical request.
- `apply` is as fast as `batch_size` and the number of free workers allow, so measure rather than assuming a multiplier.
- Chained `motet.do()` calls die with their worker. Per-step retries and state that survives a restart take a workflow.
- Tenant scoping is automatic on memory and has no override parameter. A store of your own is scoped only if you scope it.
- Roles are not on `MotetContext`.

## Where to go next

- [Test a bundle](./testing-strategies.md): a mock context, stubbed calls and failures in full
- [Compose commands](./command-composition-patterns.md): `do`, `join`, `apply` and `maybe`
- [Errors and retries](./errors-and-retries.md): what a failure looks like to a client
- [Identity and authorization in your code](./identity-and-authorization.md): who a command runs as
- [Contributing Guide](./contributing-guide.md): the checks, headers and READMEs a change to Motet itself needs
