## Package: core.utils

**Small cross-cutting runtime helpers.** Intentionally minimal—heavy logic stays in owning domains (workers, orchestration, tools).

### Purpose

- **Async bridging in sync workers**: Run coroutines safely from synchronous command bodies without assuming a particular pool type.

### Core components

#### `async_helpers.py`

**`run_async_safe`** awaits a coroutine on the Taskiq command portal, or on this thread's reused loop when there is no portal.

**`run_blocking_io`** runs a sync callable on `asyncio.to_thread` when a portal is open, and inline otherwise. Portal helpers load on first portal use so slim siblings (embedding-server) can import this module without Redis.

### Usage

```python
from motet.core.utils.async_helpers import run_async_safe, run_blocking_io

result = run_async_safe(some_async_function())
payload = run_blocking_io(open, path, "rb").read()
```

### Notes

**`motet.utils`** (top-level package) **re-exports** selected symbols (**`run_async_safe`**) for external MCP servers and existing import paths (**`from motet.utils import run_async_safe`**). **Inside Motet**, prefer **`motet.core.utils`** so dependency direction stays clear.
