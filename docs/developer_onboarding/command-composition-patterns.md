# Compose commands

For the builder whose command needs other commands: one after another, several at once, the same one over a list, or in the background. This page shows the five calls that do it and when to release your worker while you wait.

For a single operation (run one tool, store one memory, ask one model) use the helper for it, such as `motet.tools.execute` or `motet.models.infer`. Use the calls on this page when you combine commands. When the steps are fixed and you would rather declare them than code them, [build a workflow](./building-workflows.md).

## Choose the call

| Call | Runs | Gives you | When a command fails |
|---|---|---|---|
| `motet.do(command, data)` | One command, and waits | Its result | Raises `CommandExecutionError` |
| `motet.join([(command, data), ...])` | Different commands at the same time | Their results, in the order you listed them | Raises `GatherExecutionError`, with `partial_results` |
| `motet.apply(command, inputs)` | One command over many inputs at the same time | One entry for each input: its result, or `{_error: True, ...}` if it failed | Raises `ApplyExecutionError` only when every input fails |
| `motet.maybe(command, data)` | One command, and waits | `(result, error)`, one of them `None` | Does not raise |
| `motet.dispatch([(command, data), ...])` | Commands you do not wait for | Their command ids | Nothing reaches you |

Every result is the command's own data, already unwrapped. The first argument is a command function of your bundle, or a handle from `motet.commands.get("<name>")` for a core command or another bundle's.

## One after another

```python
from motet_sdk import CommandExecutionError

@motet.command()
def sequential_workflow(data: WorkflowData, motet: MotetContext) -> Dict[str, Any]:
    """Extract, process, then store."""
    try:
        extracted = motet.do(extract_data, data=ExtractData(source=data.source))
        processed = motet.do(process_data, data=ProcessData(input_data=extracted, format=data.format))
        stored = motet.do(store_data, data=StoreData(data=processed["result"], destination=data.destination))
    except CommandExecutionError as e:
        logger.error("Sequential workflow failed", error=str(e))
        raise
    return {"stored": stored}
```

Each `do` returns before the next starts, so a step can use the one before it. One `try` around the chain is enough: the first failure raises and the rest do not run.

## Several at once

```python
results = motet.join([
    (scrape_reviews, ProductData(product_id=data.product_id)),
    (scrape_pricing, ProductData(product_id=data.product_id)),
    (scrape_specs, ProductData(product_id=data.product_id)),
])
reviews, pricing, specs = results
```

`join` returns results in the order you submitted the commands, not the order they finished, with one entry for each. That is what makes unpacking by position safe when the commands finish at different times on different workers. On a failure, `GatherExecutionError.partial_results` holds each command's data or `{_error: True, ...}`.

## The same command over a list

```python
results = motet.apply(
    extract_text,
    inputs=[{"file": f"doc{i}.pdf"} for i in range(100)],
    command_template={"format": "markdown"},   # merged into every input
    batch_size=10,                             # at most 10 at a time
)
```

The list has one entry for each input. An input that failed is there as a dict with `_error: True`, so count those before you call the batch a success:

```python
failed = [r for r in results if isinstance(r, dict) and r.get("_error")]
```

## A step that may fail

```python
cached, error = motet.maybe(get_cache, data=CacheData(key=data.key))
if error:
    logger.info("Cache miss, computing fresh data", error=error.get("message"))
    cached = compute_fresh_data(data.key)
```

## Without waiting

```python
task_ids = motet.dispatch([
    (send_email, EmailData(to="user@example.com", subject="Welcome")),
    (update_analytics, AnalyticsData(event="user_registered")),
])
```

Your command returns at once. The ids are all you get: read a dispatched command's outcome from the command history.

## Release the worker while you wait

By default a wait parks: your command keeps its worker slot while the children run. In a command declared `@motet.command(resumable=True)`, pass `suspend=True` to `do`, `join`, `apply` or `maybe` to give the slot up. When the children finish, the body runs again from the top and the calls already completed are replayed from a journal, so no work is done twice. A suspended command survives worker restarts and deploys.

```python
@motet.command(resumable=True)
def enrich_batch(data: BatchData, motet: MotetContext) -> Dict[str, Any]:
    """Fan out slow scrapes without holding a worker slot."""
    config = motet.do(load_config, data=ConfigData(key=data.config_key))   # fast: park
    pages = motet.apply(
        scrape_page,
        inputs=[{"url": u} for u in config["urls"]],
        suspend=True,                                                      # minutes: release
    )
    return {"pages": pages}
```

Suspend for child work that takes seconds to minutes, such as model calls, scrapes or a wide fan-out. Keep the default for fast children: resuming costs more than a short wait.

Because the body runs again, a resumable command has rules: side effects go through commands, and the control flow between waits is stable. They are in [Suspending waits](./distributed-command-system.md#suspending-waits-resumable-commands), and `run_resume_check` in the [SDK reference](./sdk-reference.md) tests a command against them.

## The limits

- `dispatch` never takes `suspend`, and nothing tells the caller how a dispatched command ended.
- `batch_size` is not applied when `apply` is called with `suspend=True`.
- `apply` does not raise while one input succeeds. A failed input is an `_error` entry in the list, and code that only counts the list misses it.
- `suspend=True` works only inside a command declared `resumable=True`.

## Where to go next

- [Build a workflow](./building-workflows.md): the same steps declared in a file an agent can find and call.
- [Commands, in depth](./distributed-command-system.md#composition): how a call becomes a command on a worker, and the rules for resumable commands.
- [Common patterns](./common-patterns.md): longer examples built from these calls.
- [Test a bundle](./testing-strategies.md): test a command that composes others.
