## Package: core.utils

**Small cross-cutting runtime helpers.** Intentionally minimal—heavy logic stays in owning domains (workers, orchestration, tools).

### Purpose

- **Async bridging in sync workers**: Run coroutines safely from synchronous command bodies without assuming a particular pool type.
- **Environment variables and flags**: One reading of `MOTET_*` flags and numbers, and the same flag rule for stored or request values.
- **Redis replies**: One way to turn `bytes` keys, values and stream fields into text.
- **Timestamps**: One spelling of "now" for records that store UTC time as text.

### Core components

#### `async_helpers.py`

**`run_async_safe`** awaits a coroutine on the Taskiq command portal, or on this thread's reused loop when there is no portal.

**`run_blocking_io`** runs a sync callable on `asyncio.to_thread` when a portal is open, and inline otherwise. Portal helpers load on first portal use so slim siblings (embedding-server) can import this module without Redis.

#### `env.py`

**`env_flag(name, default=False)`** is true for `1` / `true` / `yes` / `on` and false for `0` / `false` / `no` / `off` (trimmed, any case); unset, blank or anything else is `default`. **`parse_flag(value, default=False)`** applies the same rule to any value (a stored hash field, a JWT claim, a request extra): a `bool` is itself, bytes decode, `0` / `1` are false / true, and any other number or type is `default`; pass `default=None` to keep "not given" apart from false. **`env_int`** and **`env_float`** return the default for an unset or blank value, and log `env_value_invalid` and return it for one that does not parse. Every read is live, so tests can flip a variable with `monkeypatch`.

#### `tool_environment.py`

**`tool_environment(extra=None)`** is the environment for a program that is not Motet's (git, docker, cosign): this process's, without Motet's own variables, database and identity-provider settings or provider keys. A platform process holds the vault master key; pass this as `env=` to any such child process.

#### `timestamps.py`

**`utcnow_iso()`** is the current UTC time in ISO 8601 with whole seconds and an explicit offset (`2026-10-05T18:41:24+00:00`). The tenant, tenant-domain and surface registries stamp `created_at` / `updated_at` with it. The module is named `timestamps` so it never shadows the stdlib `time` module in an import.

#### `redis_decode.py`

**`redis_text`** (`None` → `""`, bytes → UTF-8 with replacement, else `str()`), **`decode_bytes`** (bytes → str, anything else unchanged), **`stream_field` / `stream_field_text`** (a stream entry field by `str` or `bytes` key) and **`normalize_redis_mapping` / `normalize_redis_str_mapping`** (hash replies). It imports nothing from Motet, so the Valkey gateway uses it too.

### Usage

```python
from motet.core.utils.async_helpers import run_async_safe, run_blocking_io

result = run_async_safe(some_async_function())
payload = run_blocking_io(open, path, "rb").read()
```

```python
from motet.core.utils.env import env_flag, env_int
from motet.core.utils.redis_decode import normalize_redis_mapping

if env_flag("MOTET_DEBUG_MODE"):
    ...
max_age_hours = env_int("MOTET_MCP_DRAFT_MAX_AGE_HOURS", 24)
fields = normalize_redis_mapping(redis.hgetall("some:key"))
```

### Notes

`run_async_safe` lives in `motet.core.utils.async_helpers`; bundle code imports it from `motet_sdk.concurrency`.
