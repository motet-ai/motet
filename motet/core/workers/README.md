## Package: workers

**Distributed worker coordination system** for executing AI operations across Taskiq workers with intelligent routing.

### Purpose
- **Distributed Command Execution**: Core system for executing commands across workers
- **Worker-to-Worker Communication**: Seamless command routing and execution
- **Worker placement**: asyncio (default Taskiq loop), fork for CPU work, threads when a command must not share the loop
- **Concurrency Primitives**: Stable names (`WorkerLock`, `worker_sleep`, …). Locks are threading; `WorkerLocal` is contextvars. `worker_sleep` / `run_async_safe` await when a command portal is open
- **Event Streaming**: Real-time event emission for UI integration
- **State Management**: Distributed state tracking and coordination
- **Parent Process Coordination**: MCP server management in parent process

### Core Components

#### Worker Router (`routing/worker_router.py`)
The heart of distributed command routing:
- **Unified Routing Engine**: Filter-then-select pattern with pluggable strategies
- **Worker Coordination**: Intelligent routing based on capabilities and load
- **Circuit Breakers**: Fault tolerance and graceful degradation
- **Pool Type Preference**: Soft preferences for optimal pool selection
- **Edge Capability Guard**: Commands requiring `EDGE_*` capabilities are restricted to `edge_*` workers

#### Routing Strategies (`routing/strategies/`)
Pluggable routing algorithms:
- **Load-Based**: Round-robin, least-loaded, weighted strategies
- **Performance-Based**: Fastest response, state-aware routing
- **Capability-Based**: Capability-optimized worker selection
- **Geographic**: Proximity-based routing for latency optimization

#### Concurrency Primitives (`concurrency_primitives.py`)
Stable names; threading locks and contextvars `WorkerLocal`:
- **WorkerLock/WorkerRLock**: Mutual exclusion
- **WorkerEvent**: Cross-thread signaling
- **WorkerSemaphore**: Resource pooling with bounded concurrency
- **WorkerLocal**: Per-task storage (`contextvars`) so nested portal children stay isolated
- **worker_sleep**: Delay; awaits the Taskiq loop when a command portal is open
- **WorkerExecutor**: `ThreadPoolExecutor`

#### Command transport (`taskiq_app.py` / `command_tasks.py` / `sync_portal.py`)
Distributed task execution infrastructure:
- **process_distributed_command**: `async def` Taskiq task. `core.*` and `on_loop=True` bundle commands open a sync portal so sync `motet.do` can await BLPOP on the Taskiq loop. Other bundle commands run on a dedicated thread pool (`MOTET_BUNDLE_THREAD_POOL`). `batch_process` and `retry` stay portal'd. In-process `_run_process_command` opens a portal when the caller has none so adapter streams stay on one loop. A loop-lag watchdog logs `command_blocked_loop` when the portal stalls. Writes Motet `cmd:outcome:{command_id}` then wakes the parent. Unary `motet.do` and gather/map `join` / `apply` load that key after the wake. Large results stay in `cmd:result`; retrieve hydrates `{_redis_result_key}` pointers. Leftover gather waits, outcome hydrates, and independent workflow levels use `portal_run_many` (portal gather, `WorkerExecutor` otherwise). Provider adapters await official async SDKs on that portal (`await_sdk`). Sibling embedding-server calls use `portal_request`. Command-path Redis (`*_sync` store/retrieve/locks, stream `XADD`, local inference `XREAD`, MCP `XREADGROUP`, `cmd:result` GET, EventBus `PUBLISH`, vector-store queries **and** writes/index admin) awaits the async client. Official SDK clients are cached per credentials on a command portal (one Taskiq loop). `run_blocking_io` (`asyncio.to_thread`) is only for sync libraries with no async client (host bridges; artifact store operations; memory `RedisStore` envelope encrypt/decrypt; discovery manifest WATCH/MULTI; `subprocess.run` waits; Docker Engine socket calls).
- **Enqueue**: `enqueue_process_command` kicks onto `worker.{worker_id}` (Valkey streams). On a command portal the kick wait yields via `asyncio.wrap_future`; `enqueue_process_commands` issues N `kiq`s in one kick-loop gather.

#### Sync command portal (`sync_portal.py`)

Command bodies are plain `def` functions, but they execute on the Taskiq
asyncio loop thread. The portal (greenback) is the bridge between the two:
`imf.commands.process` opens a portal around each command body, and any
wait inside that body can then suspend the whole sync call stack and
`await` on the loop instead of blocking it. From the author's view the
call blocks and returns; from the loop's view the command is a normal
async task that yields while waiting. The same helpers all fall back to
real blocking calls when no portal exists (API threads, unit tests, fork
workers), so call sites stay single-source.

Which helper to use:

| Helper | Module | Reach for it when |
|---|---|---|
| `has_command_portal()` | `sync_portal` | Branching by hand: "can this stack await the Taskiq loop?" Prefer the wrappers below over open-coding the branch. |
| `portal_await(awaitable)` | `sync_portal` | You have one awaitable and want its result from sync code. Portal: `greenback.await_` on the loop. Off-portal: this thread's reused loop (or a shared off-portal loop if one is already running). |
| `portal_call(async_fn, sync_fn)` | `sync_portal` | Dual-path call sites where the async and sync branches genuinely differ (`store_structured_data_sync`, locks). For a plain Redis op, prefer `portal_redis_call`. |
| `portal_redis_call(op, client_id=..., binary=..., sync_client=...)` | `distributed/redis_manager` | One Redis op from sync command code, written once as `lambda client: ...` — async client awaited on the portal, sync client otherwise (stream `XADD`/`XREADGROUP`, BLPOP wakes, lineage, `cmd:result` GET). |
| `get_portal_redis_client(client_id, sync_client=...)` | `distributed/redis_manager` | Preferred for command-path Redis: a redis-py-shaped facade whose every method is portal-aware, so call sites write ordinary client code (no lambdas). `pipeline()` buffers and replays as one round trip on `execute()`. Helpers that take a client (`hgetall_first`, `smembers_union`, `first_existing_key`) become portal-aware when handed this facade. `MotetContext` wraps its injected client in this facade, so `motet.redis` is portal-aware for command authors. Not for pubsub, `*scan_iter`, or WATCH/MULTI. |
| `run_command_body(fn, command_data)` | `sync_portal` | Taskiq `imf.commands.process` placement: portal for `core.*` / `on_loop`, dedicated bundle pool otherwise. |
| `run_sync_command_with_portal(fn, ...)` | `sync_portal` | You are an `async def` entry point that must run a sync body on the portal (`batch_process`, `retry`, in-process `_run_process_command`). |
| `portal_run_many(fn, arg_rows)` | `sync_portal` | Run one sync function over many rows concurrently. Portal: nested portal per row + `asyncio.gather`. Off-portal: `WorkerExecutor`. Used by gather leftover waits, outcome hydrates, and parallel workflow levels. |
| `worker_sleep(seconds)` | `concurrency_primitives` | Any delay in worker code. Portal: `asyncio.sleep`. Off-portal: `time.sleep`. |
| `run_async_safe(coro)` | `utils/async_helpers` | Run an arbitrary coroutine from sync code (SDK bundles see the same name via `motet_sdk.concurrency`). |
| `run_blocking_io(fn, ...)` | `utils/async_helpers` | A sync library with no async client must be called from a command body. Portal: `asyncio.to_thread` so the loop keeps running. Off-portal: direct call. |
| `await_sdk` / `iter_sdk_stream` / `sdk_stream_scope` | `models/adapters/async_sdk` | Provider adapters calling official async SDKs (`AsyncOpenAI`, `AsyncAnthropic`, Gemini `client.aio`) from sync `complete` / `stream` bodies. |
| `portal_request(...)` | `tools/portal_http` | HTTP from a sync tool `run` body (`core.http_get`, `core.http_post`, Instant Answers, image downloads). |

The rule these helpers enforce: **every wait inside a portal-side command
body must go through the portal.** `core.*` and `@motet.command(on_loop=True)`
run there. Other bundle commands run on the dedicated pool — a raw blocking
call costs that thread, not the worker loop. On the portal, `requests.get`,
sync redis-py, `time.sleep`, or a `WorkerLock` held across a park stalls
every in-flight command on that worker. Author-facing guidance lives in
[Concurrency Primitives](../../docs/developer_onboarding/19-concurrency-primitives.md).
- **Worker Initialization**: Automatic MCP server discovery and setup
- **State Registration**: Worker capability and state management
- **Function discovery index**: On worker context creation, calls
 `FunctionDiscoveryVectorStore.ensure_shared_index` so the shared Valkey
 index is adopted or rebuilt under a distributed writer lock.
 MCP add/remove callbacks retry that same lock and update the index
 incrementally; they must not drop tools on contention.

#### Function discovery coordination
The discovery index (tools, workflows, commands for `core.tools_search`) is
shared across workers in Valkey. Rebuilding it is destructive, so workers
coordinate rather than each clearing and repopulating from a partial catalog:

- **Manifest in Redis** — entry metadata (including descriptions used by the
 keyword half) is published next to the index; `persist_dir` is only a
 per-container cache.
- **`ensure_shared_index`** — adopt a published index if current; otherwise
 lock, re-check, rebuild once; waiters adopt the winner.
- **Incremental merge** — MCP and bundle updates merge into the shared
 manifest so one worker cannot evict another’s tools from the entry map.

See `motet/core/tools/README.md` and for details.

#### Parent Coordinator (`parent_coordinator.py`)
Parent process coordination:
- **Worker Registration**: Tracks worker lifecycle and capabilities in Redis (`worker:registered` + `worker:registration:{id}`)
- **Ready Guard**: Does not mark workers ready with empty/fallback capabilities (#151)
- **Readiness Rewrite**: `publish_worker_readiness_from_context` rewrites Redis after successful context rebuild (`worker_initialization.py`)
- **Health Monitoring**: Heartbeat, health check, and cleanup threads

#### Observers (`observers.py`)
Distributed event monitoring and analysis:
- **DistributedExecutionObserver**: Monitors command execution across workers
- **WorkerObserver**: Tracks worker health and performance
- **CommandRoutingObserver**: Analyzes routing decisions and performance

### Usage Examples

#### Distributed Command Execution
```python
from motet.core.workers import global_invoker
from motet.core.commands.builtin.tool import tool_execution, ToolExecutionData

# Execute command across distributed workers (decorator-based API)
global_invoker.initialize
command = tool_execution(data=ToolExecutionData(tool_name="web_search", parameters={"query": "AI"}),
 task_id="task-123",
 conversation_id="conv-456",)
result = global_invoker.execute_command(command)
```

#### Concurrency
```python
from motet.core.workers.concurrency_primitives import WorkerLock, worker_sleep

lock = WorkerLock()
with lock:
    shared_resource.update(data)

worker_sleep(0.1)
```

#### Worker Routing
```python
from motet.core.workers.routing import WorkerRouter

# Route command to optimal worker
router = WorkerRouter
worker = await router.route_command(command)
```

### Key Features
- **Distributed-First**: All operations designed for multi-worker execution
- **Worker placement**: asyncio, threads, and fork
- **Stable concurrency names**: threading locks; contextvars `WorkerLocal`; portal-aware sleep and async helpers
- **Fault Tolerant**: Circuit breakers, retries, and graceful degradation
- **Event-Driven**: Real-time event streaming and coordination
- **State-Aware**: Dynamic routing based on worker capabilities
- **Parent Process MCP**: All workers share MCP servers for 10x scalability
- **Observable**: Comprehensive monitoring and metrics

### Related Documentation



- [Tools package (discovery ranking / coordination)](../tools/README.md)
- [Concurrency Primitives Guide](../../docs/developer_onboarding/19-concurrency-primitives.md)
- [Worker Pool Configuration](../../docs/operations/worker-pool-configuration.md)

