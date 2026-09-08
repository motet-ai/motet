# Workers / Redis

Work is enqueued on Redis/Valkey and executed on Taskiq workers. Routing matches a command’s required capabilities to what workers advertise. Callers do not pick a worker by id.

```mermaid
graph TB
    API[API / invoker] --> Redis
    Redis --> W1[Worker]
    Redis --> W2[Worker]
    Redis --> Mgr[MCP manager]
    W1 -->|streams| Mgr
    W2 -->|streams| Mgr
```

## Pools

- **asyncio**: default for I/O (model calls, HTTP, Redis, most tools). The Taskiq worker runs this pool.
- **fork**: CPU-bound work that must not block an event loop
- **threads**: available for work that should not share the Taskiq loop

Advertised capacity (`max_concurrency`) is the slot ceiling routing and Manage use: `--max-async-tasks` / `MOTET_WORKER_CONCURRENCY` on asyncio and threads; process count on fork. Manage Active is `{active_commands} / {max_concurrency}`. The counter moves only by `HINCRBY` on slice start/end; heartbeat and other registration rewrites omit the field so a stale snapshot cannot stick the display after the slice ends. A parked `motet.do` still occupies one slot. Local compose and EC2 default `MOTET_TURN_SUSPEND_WAITS` and `MOTET_WORKFLOW_SUSPEND_WAITS` on, so a turn's model / tool-batch / spawn-join wait and a workflow's step waits suspend and hold zero slots (`0` / `off` parks).

Concurrency in worker code comes from `motet.core.workers.concurrency_primitives` (`WorkerLock`, `WorkerEvent`, `WorkerExecutor`, `worker_sleep`, …). Locks are threading. `WorkerLocal` (MotetContext and other per-task pointers) is contextvars with copy-on-write so concurrent portal children on one thread stay isolated. `worker_sleep` and `run_async_safe` await the Taskiq loop when a command portal is open. SDK bundles see the same names via `motet_sdk.concurrency`.

## Redis

Always include a database number in Redis URLs (`redis://localhost:6379/0`).

Use `UnifiedRedisManager` — `store_structured_data` / `retrieve_structured_data` (async) and the `_sync` variants. Default format is `"hash"`; use `"json_string"` only when required.

Distributed coordination uses `DistributedLock` (`create_distributed_lock`, `acquire_distributed_lock`, sync variants). Always release in `try`/`finally`. TTL typically 30–300s.

Worker registration and readiness keys follow the worker key hierarchy (`worker:registration:*`, readiness hashes). Do not invent a second key vocabulary for the same facts.

Commands enqueue onto `worker.{worker_id}` (Valkey streams via Taskiq). Sync kicks (API and nested `motet.do`) use a dedicated publisher loop and a publisher-only broker so the listen worker’s Redis pool stays on the Taskiq loop. On a command portal the kick wait is `asyncio.wrap_future` via `portal_await`; `join` / `apply` / `dispatch` issue N `kiq`s in one kick-loop gather. Off-portal stays `Future.result()`. Product wait is Motet `cmd:outcome` plus BLPOP, not the Taskiq result backend.

Resumable commands (ADR-0150) add `cmd:continuation:{command_id}` (node: barrier, status, waiter id, `resume_epoch`, deadline from `timeout_seconds`) and `cmd:journal:{command_id}` — both tenant-prefixed like `cmd:outcome`. A suspended slice holds **zero** slots; child `cmd:outcome` / `cmd:result` TTLs are extended to the node deadline for journal hydration. Resume routing requires a fresh worker heartbeat. The continuation sweeper runs on the parent-coordinator cleanup thread under a distributed lock: it fails expired nodes closed (error outcome + waiter wake), re-claims resumes whose target worker heartbeat went stale (epoch bump drops the zombie delivery at the slice epoch guard), recovers lost enqueue handoffs, and cleans cancelled nodes. The sweeper's SCAN uses the sync client (the portal facade exposes no `scan_iter`).

`imf.commands.process` is `async def`. `core.*` commands and bundle commands that set `@motet.command(on_loop=True)` open a sync portal so sync `motet.do` can await the park on the Taskiq loop. Other bundle commands run on a dedicated thread pool with no portal — blocking I/O costs that thread, not the worker loop. The pool defaults to the advertised `--max-async-tasks` so a pool full of parents parked on bundle children cannot starve those children of threads; `MOTET_BUNDLE_THREAD_POOL` > 0 overrides. In-process `_run_process_command`, `batch_process`, and `retry` stay portal'd. `join` / `apply` leftover waits, outcome hydrates, and independent workflow levels use `portal_run_many` (portal gather so each child awaits the Taskiq loop; `WorkerExecutor` off-loop). Long I/O on that portal yields the Taskiq loop: official async provider SDKs (`AsyncOpenAI`, `AsyncAnthropic`, Gemini `client.aio`) via `await_sdk`; `core.http_get` / `core.http_post` / `core.oauth_download_url_with_token` / Instant Answers / image URL downloads / sibling embedding-server (`HttpEmbeddingServiceClient`) / `openai_api` video transcription via `httpx.AsyncClient`; command-path Redis (`store_structured_data_sync` / `retrieve_structured_data_sync`, lock `*_sync`, stream `XADD`/`EXPIRE`, local inference `XREAD`, MCP `XADD`/`XREADGROUP`/`XACK`, `cmd:result` GET, conversation lineage parentage / children index, EventBus `PUBLISH`, cost-tracking usage `XADD`, rollup pipelines, and summary reads, budget-enforcement checks and usage rollups, workflow/turn checkpoint TTL / index / cancel-control ops, task-control probes / waiter registry / wakes / live-task index, workspace-container-registry lookup / bind / touch / activity ops, vault credential locate / index / cache / audit ops, memory KV hashes and indices, S3 artifact Redis indexes, and all vector-store Valkey I/O — memory, artifact-RAG, and function-discovery queries plus `HSET` writes, index create/drop, and deletes) via the async Redis client. S3 artifact object hops on the obstore driver use `put_async` / `get_async` / `get_range_async` / `delete_async` via `run_async_safe`. Command-path Redis in sync code is written against the portal-aware client facade (`get_portal_redis_client` — redis-py-shaped; `pipeline()` buffers into one round trip) or the `portal_redis_call` primitive it wraps. `MotetContext.__init__` wraps the worker's injected sync client in the same facade, so `motet.redis` is portal-aware for command authors (pubsub, `scan_iter` iterators, and WATCH/MULTI are not exposed on it). `get_sync_client()` stays redis-py for off-loop callers (boot, health, tests). Advertised `--max-async-tasks` is the in-flight ceiling (a parked parent is still one slot). Each parked BLPOP holds one async Redis pool connection for up to 15s. `MOTET_REDIS_MAX_CONNECTIONS` (default 1250) must be at least `--max-async-tasks` + `REDIS_PARK_HEADROOM` (32). Worker boot warns when the shared async/sync command pools are below that. Compose asyncio workers advertise 1000 slots (1250 ≥ 1032). Callers with no portal (API thread, unit tests, thread-side bundle commands) keep sync BLPOP and `WorkerExecutor` for leftover fan-in. Sync I/O that has no async client uses `run_blocking_io` (`asyncio.to_thread`) — host edge bridges (shell, process control, clipboard), Redis artifact store operations (`put` / `get` / `get_range` / `get_metadata` / `update_metadata` / `list` / `delete` — sync Redis payload I/O plus envelope CPU), S3 envelope encrypt/decrypt, memory `RedisStore` envelope encrypt/decrypt (hashes and indices use the portal facade), the function-discovery shared-manifest read/publish (WATCH/MULTI has no async-client twin), vault SCAN walks (index keys, cache invalidation), the file tool FS bodies (`core.file_read` / `file_write` / `file_edit` / `file_search` walk), `subprocess.run` waits (worker exec backend, `core.file_grep` ripgrep, ffmpeg/ffprobe media derivation), and Docker Engine Unix-socket calls (`docker_request`) go through that hatch. Edge vault resolution uses `portal_request` (httpx); `portal_request` caches its `httpx.AsyncClient` per (event loop, limits) so keep-alive connections are reused. Off-portal callers (API download/stream) run those methods inline. Bundle-origin tools without `@motet.tool(on_loop=True)` are wrapped in `run_blocking_io` at `_execute_tool_only`. Unconverted blocking calls and `WorkerLock` held across a park on the portal stall or deadlock the worker loop. A loop-lag watchdog logs `command_blocked_loop` with the running command id and loop stack (`MOTET_LOOP_WATCHDOG_THRESHOLD_MS`, default 400). Portal helpers are runtime internals; command authors reach them only through `motet.redis` (SDK protocol documents the surface).

## Datacenter vs device

Most tasks run on **datacenter workers** (same deployment as the API and shared state).

A **device / edge worker** runs on a registered machine (laptop, workstation, app-builder host). Tools bound to the host (`core.file_read`, `core.file_write`, host exec) route there. Attach with `motet-cli device`.

Location-aware routing as a general policy is **not** shipped. Edge affinity exists for registered devices; there is no location dimension on artifacts.

## Cancel

Product cancel is the **task**. Honor uses inherited `cancel_scopes`. Cooperative checks live at loop heads and wait paths.

## Paths

- Invoker / tasks: `motet/core/workers/command_invoker.py`, `command_tasks.py`
- Transport: `motet/core/workers/taskiq_app.py`
- Sync portal: `motet/core/workers/sync_portal.py`
- Loop watchdog: `motet/core/workers/loop_watchdog.py`
- Router: `motet/core/workers/worker_router.py`
- Redis: `motet/core/distributed/redis_manager.py`
- Concurrency: `motet/core/workers/concurrency_primitives.py`
- Cancel: `motet/core/distributed/task_control.py`
- Continuation / sweeper: `motet/core/commands/continuation.py`, `motet/core/workers/parent_coordinator.py`
