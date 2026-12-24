## Package: workers

**Distributed worker coordination system** for executing AI operations across Taskiq workers with intelligent routing.

### Purpose
- **Distributed Command Execution**: Core system for executing commands across workers
- **Worker-to-Worker Communication**: Seamless command routing and execution
- **Worker placement**: asyncio (default Taskiq loop), fork for CPU work, threads when a command must not share the loop
- **Concurrency Primitives**: Stable names (`WorkerLock`, `worker_sleep`, …). Locks are threading; `WorkerLocal` is contextvars. `worker_sleep` / `run_async_safe` await when a command portal is open
- **Event Streaming**: Real-time event emission for UI integration
- **State Management**: Distributed state tracking and coordination
- **Parent Process Coordination**: readiness registration, heartbeats and health checks from the worker's parent process

### Core Components

#### Worker Router (`routing/worker_router.py`)
The heart of distributed command routing:
- **Unified Routing Engine**: Filter-then-select pattern with pluggable strategies
- **Component routing**: An unpinned command goes to a worker that serves its component, a pinned one to a worker that implements it (`components.py`, `routing/filters/component.py`); placement then weighs tenant, health and load
- **Circuit Breakers**: Fault tolerance and graceful degradation
- **Pool Type Preference**: Soft preferences for optimal pool selection
- **Device work**: The `core.device` tools run only on the organization's device broker seat (`MOTET_WORKER_KIND=device_broker`), which runs each leaf on the person's device
- **Tenant Compute Domains**: `TenantDomainFilter` (`routing/filters/tenant.py`) routes a product tenant's commands only to that tenant's workers (fail-closed, domain or not); a row with no assignment or `unassigned` is never selected; platform workers take lifecycle / admin / no-tenant work, including the platform's own tenant `platform`. A platform worker serves only the `platform` component and is excluded from product-tenant commands except a tenant's own seat request (`lifecycle_worker_allowed_for_command`). Explicitly targeted commands (`target_worker_id`) bypass the tenant filter

#### Worker Assignment (`worker_assignment.py`)
Process-level tenant assignment for tenant compute domains:
- Resolved once from `MOTET_WORKER_ASSIGNED_TENANT_ID` (tenant worker or `platform`) or `MOTET_WORKER_BLANK_POOL=1` (warm pool). A worker with neither refuses to boot (`require_worker_assignment`, called from the Taskiq startup and `worker_boot`); a process with neither that is not a worker (the API, the scheduler) serves the whole fleet. Local compose sets `platform` on the platform worker; a Docker seat gets its tenant at mint (the `worker-1` template carries none and never runs).
- `claim_tenant_assignment` converts a blank worker to a tenant worker in place (one-way): readiness hash, event channels, tenant discovery store, bundle catch-up, discovery reconcile, then sets `MOTET_MCP_ENABLED=true` and starts the tenant MCP watcher last so its background catch-up does not contend with bundle loading for CPU
- `worker_event_channels()` gives the EventBus subscription set: tenant workers subscribe to `{tenant}:events:channel` plus the platform channel; blank / platform workers get the platform channel only; only a fleet process that is not a worker (the API) uses the wildcard `PSUBSCRIBE *:events:channel`, which reaches the platform's Valkey; on a stack with tenant Valkeys the API also subscribes `{tenant}:events:channel` for each tenant whose vault rows it keeps (`EventObserverManager.hears_tenant`), confirmed before it keeps one, and leaves a tenant after ten idle minutes

#### Routing Strategies (`routing/strategies/`)
The router picks one of five strategies per command from the routing context:
- **specific_worker**: the command names a target worker
- **seat_spread**: the command carries a tenant id (the least loaded of the tenant's seats, tied seats in turn, so several seats share its work)
- **geographic_proximity**: a preferred region
- **cost_optimized**: a max cost
- **least_loaded**: otherwise (the default)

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
- **process_distributed_command**: `async def` Taskiq task. `core.*` commands open a sync portal so sync `motet.do` can await BLPOP on the Taskiq loop. Every other command (a bundle seat's forwarding stubs, proxies) runs on a dedicated thread pool (`MOTET_BUNDLE_THREAD_POOL`). A loop-lag watchdog logs `command_blocked_loop` when the portal stalls. Writes Motet `cmd:outcome:{command_id}` then wakes the parent. Unary `motet.do` and gather/map `join` / `apply` load that key after the wake. The outcome holds the result, whatever its size. Leftover gather waits, outcome reads, and independent workflow levels use `portal_run_many` (portal gather, `WorkerExecutor` otherwise). Provider adapters await official async SDKs on that portal (`await_sdk`). Sibling embedding-server calls use `portal_request`. Command-path Redis (`*_sync` store/retrieve/locks, stream `XADD`, MCP `XREAD`/`XREADGROUP`, `cmd:outcome` GET, EventBus `PUBLISH`, vector-store queries **and** writes/index admin) awaits the async client. Official SDK clients are cached per credentials on a command portal (one Taskiq loop). `run_blocking_io` (`asyncio.to_thread`) is only for sync libraries with no async client (host bridges; artifact store operations; memory `RedisStore` envelope encrypt/decrypt; discovery manifest WATCH/MULTI; `subprocess.run` waits; Docker Engine socket calls).
- **Queues**: every worker reads its own stream (`{tenant}:worker.{worker_id}` for a tenant's seat, `worker.{worker_id}` otherwise; a claimed blank moves to its tenant's, `move_listen_stream`); only the platform worker also reads the shared queues (`command_processing` and the rest of `SHARED_QUEUE_NAMES`, via `shared_streams_for_this_worker`). Tenant and blank workers, seats included, read only their own stream, and a product tenant's command is strictly routed rather than falling back to `command_processing`.
- **Running entries**: a worker keeps the stream entries it has been handed and not yet acknowledged, re-claims them every `HELD_REFRESH_S` (60 s) and drops one its dead-consumer claim hands back, so a command that runs longer than the broker's idle time (10 minutes) is never started twice
- **Platform role** (`worker_utils.PLATFORM_TARGET`): work for the platform is addressed to the role `platform`, never to a member; a platform member (assignment `platform`, `is_platform_worker()`) has its own worker id like any worker.
- **Platform lanes** (`platform_lanes.py`): the role's lane streams are `worker.platform` (control) and `worker.platform:wake`, read by every member in one consumer group; `kick_process_command` puts every `core.ensure_*` seat wake addressed to the role on the wake stream. The two lanes split its `--max-async-tasks` (192: `MOTET_PLATFORM_WAKE_SLOTS`, default 128, for wakes; the rest for control work); the listen loop reads a lane only while it has a free slot, and `LaneReceiver` (the platform's `--receiver`) hands the slot back when a command ends. The platform refuses to start without it.
- **Platform members** (`platform_member.py`): every member serves at once and reads only under its own lease (`lock:platform:member:<member>`); one that cannot renew it stops reading and exits. At boot a member fails what its own consumer was delivered in an earlier life; every few seconds each member sweeps lost members (lease gone): what is left on a lost member's own stream is failed and its seat locks dropped, and its role entries are reclaimed by the live members. Each member writes a status row (`motet:platform:members`) that `/health` and `/metrics` read.
- **Platform commands** (`platform_commands.py`): `PLATFORM_COMMANDS` are the seat lifecycle and bundle deploy commands. A member registers every command at boot and checks the set on each status row (`commands_ok`, `missing_commands`, `registry_size`, `boot_id`); a member missing one logs `platform_commands_missing` at error, makes the platform status `degraded` and `motet_platform_members_missing_commands` non-zero, and answers that command with `UnknownCommandTypeError` at once. The router refuses a platform command every live member lacks. A restart of the member is the fix.
- **Dispatch stamp**: the listen broker is `StampedStreamBroker`. The Valkey gateway's `motet_stamp` entry field (the sending seat's tenant, id and role) becomes the `motet_stamp` label and `dispatch_stamp.current_stamp()` in the task. A stamped entry runs only `imf.commands.process`, and only when the envelope names the stamp's tenant; otherwise it is dropped or refused before decryption.
- **A leaving seat's own work** (`own_work.py`): the Taskiq entry counts the commands running in the process. A Firecracker worker seat marks itself as finishing its own work when it leaves: after `hibernate.json` it keeps reading its stream until the count has stayed at zero, within `MOTET_FC_DRAIN_TIMEOUT`, and routing offers it the children of its own commands while it is `terminating` (routing/README.md).
- **Enqueue**: `enqueue_process_command` kicks onto the target's stream (`worker_stream_for`: `[{tenant}:]worker.{worker_id}`). On a command portal the kick wait yields via `asyncio.wrap_future`; `enqueue_process_commands` issues N `kiq`s in one kick-loop gather.
- **Command audit record**: `kick_process_command` appends a `dispatched` event to `{tid}:audit:events` after each successful kick; `_process_distributed_command_sync` wraps the body and appends `started` and a final event (completed, failed, cancelled, suspended). `imf.audit.ingest` on the platform worker folds the streams into Postgres every 30 s (`motet/core/audit/`), and in the same pass each tenant's cost stream into the spend record, then rebuilds a tenant's budget counters if Valkey lost them. `MOTET_AUDIT_ENABLED=false` turns emission off.
- **Bundle event handlers**: `EventBus.publish` appends every triggerable event to the tenant's `{tenant}:events:stream` in the same round trip as its PUBLISH; `imf.events.match` (platform worker, every 2 s, job lock) matches the streams to the tenants' handlers, settles finished deliveries from their stored outcome and sends new batches as `core.event_handler_invoke` without waiting (`motet/core/event_handlers/`). `core_events.py` publishes the `core.*` catalog events that are not command lifecycle (conversation created, artifact created, bundle installed); command lifecycle events come from `command_tasks.py` and carry no results.
- **Bundle re-audit**: `imf.bundles.reaudit` (platform worker, every `MOTET_BUNDLE_REAUDIT_HOURS`, default 24) audits each publisher's pinned hosted bundle images against OSV and records the findings (`motet/core/bundles/reaudit.py`). It reads each publisher from the bundle record and wakes no sleeping tenant. It keeps a minimum gap of its interval less 5 minutes since its last run (`platform_job(min_gap_seconds=...)`): the scheduler's start at a deploy does not rerun it.
- **Bundle disks in use**: `imf.seats.bundle_disks` (platform worker, hourly, job lock) writes every bundle disk a package version in any owner's registry or a pinned image stack names to the runtime bucket (`retention/bundle-disks.json`), which the bake publisher's bucket retention reads before it removes a disk (`motet/core/bundles/disk_retention.py`). It reads the bundle record and wakes no tenant.
- **Unused build images**: `imf.bundles.registry_images` (platform worker, daily, job lock) removes the images in the stack's build registry that no package version, image index entry or pinned stack has named for 7 days, and has the registry free their layers; pushes wait while it does (`motet/core/bundles/registry_images.py`). It reads the bundle record and wakes no tenant.
- **MCP server drafts**: `imf.mcp.drafts.sweep` (platform worker, hourly, job lock) deletes the drafts a tenant admin's review published and left, once older than `MOTET_MCP_DRAFT_MAX_AGE_HOURS` (24) and named by no install, with their package bytes (`motet/core/mcp/tenant_server_admin.py`, `sweep_drafts`). It reads the bundle record and skips a tenant whose Valkey sleeps.
- **Sleeping tenants' stored-data migrations**: `imf.tenant_valkeys.migrate_asleep` (platform worker, every minute, job lock) catches up to `MOTET_TENANT_VALKEY_MIGRATE_BATCH` (8) tenants whose Valkey slept through a stored-data migration run: each wakes, runs the migrations it missed over its own Valkey alone and goes back to sleep at once (`motet/core/data_migrations/catch_up.py`). A tenant woken by use before the pass reaches it runs its pending `at_wake` migrations at that wake, before its seats start (`motet/core/data_migrations/at_wake.py`); its `background` ones (re-embeds, rewrites of every chunk) wait for the pass. `MOTET_TENANT_VALKEY_MIGRATE_ASLEEP=0` turns it off and `MOTET_TENANT_VALKEY_MIGRATE_HOURS` holds it to UTC hours; it does nothing when tenant Valkeys do not sleep.
- **Periodic job passes** (`job_passes.py`): every pass of the 31 interval tasks in `schedule_tasks.py` is measured by its wrapper (`platform_job`, or `reported_job` for `imf.audit.ingest`, which takes no job lock). A pass that did work, was skipped by its job lock or minimum gap, or failed logs `platform_job_pass` (job, `duration_ms`, `outcome` `ran`/`skipped`/`failed`, `reason` or `error_type`, the result's nonzero `counts`, and `saw`/`did`/`deferred`); one longer than the job's interval (read from its task's `schedule` label) logs `platform_job_pass_over_interval` instead, and one longer than its lock TTL `platform_job_pass_over_lock`. A fast pass that did nothing writes no line. Each job logs `platform_job_summary` every 5 minutes per process (passes by outcome, `median_ms`, `worst_ms`, count totals). `platform_job(..., saw=..., deferred=...)` names which of a job's result counts were only looked at and which were left for a later pass.
- **A schedule's fire** (`imf.commands.schedule`, `schedule_tasks.schedule_distributed_command`): runs the schedule's target through the invoker and records the run on the schedule. Whether the run failed is read from the target's own envelope (`_target_error`): the transport's `completed` says only that the command ended. A failed run adds to `consecutive_failures` and keeps the target's error as `last_error`; a one-time schedule whose target ran and failed ends `failed`, since a fire's target is never run twice.
- **Stopped schedules** (`imf.schedules.mail_stopped`, every minute): the run that ends a schedule `failed` publishes `core.schedule_stopped` and queues a mail in the platform Valkey; this job mails each waiting owner (or, for a bundle's schedule, the organization's admins) at most once every 10 minutes through the stack's mail server (`scheduling/stop_notices.py`).
- **Platform requests**: `platform_request.ask_platform` sends a command pinned to the platform worker and waits for its answer; the schedule and admin cost tools use it from seats (the gateway stamps the seat, the command checks it).
- **Stream retention**: `imf.streams.trim` (platform worker, every 10 min) drops `worker.*`, each tenant's `{tenant}:worker.*` (one tenant at a time) and `command_processing` entries older than `MOTET_COMMAND_STREAM_RETENTION_SECONDS` (24 h default, 1 h floor) by age, only where the audit record is ingested (`stream_retention.py`).

#### Where the loop is held (`loop_watchdog.py` / `loop_blocking.py`)

A call on a blocking client holds the worker's one event loop, and every other command on the worker, while it waits. Two things say where:

- **The watchdog** logs `command_blocked_loop` when the loop has missed its heartbeat for `MOTET_LOOP_WATCHDOG_THRESHOLD_MS` (400): the running command, the loop's innermost stack frames, and `caller`, the line of Motet's own code under them.
- **The loop sampler** (`loop_sampler.py`) answers `core.loop_sample`, a command the platform pins to a seat: for up to 30 s it reads the loop thread's stack every 5 ms from a side thread (idle in the selector, or busy at a line of Motet's code) and times a callback handed to the loop every 50 ms (its lag), while the command's own wait yields the loop. It returns the busy share, the lag's percentiles, the busiest lines, the process's and the machine's CPU share, memory, open files, threads and the loop's tasks; with `profile`, the CPU every Python thread used, charged to the stack it was in (read from `/proc/self/task/<id>/schedstat`). A Firecracker seat, which no profiler attaches to, is sampled this way under load (the scale bench's capacity test).
- **The blocking-call record** is a diagnostic for a measured run, on with `MOTET_LOOP_BLOCKING_TRACE`. It times every wait the blocking Valkey client makes on the loop thread (a connect, and each wait for a reply) and totals them by the line of Motet's code that made the call. Every 5 s it logs one `loop_blocking_valkey` line per call site: the number of waits, their total and longest, the commands' names and the instances they went to. It keeps no key and no value. A blocking call on a thread of its own holds no loop and is not counted.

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
| `get_portal_redis_client(client_id, sync_client=...)` | `distributed/redis_manager` | Preferred for command-path Redis: a redis-py-shaped facade whose every method is portal-aware, so call sites write ordinary client code (no lambdas). `pipeline()` buffers and replays as one round trip on `execute()`. Helpers that take a client (`hgetall_or_empty`, `smembers_ids`, `first_existing_key`) become portal-aware when handed this facade. `MotetContext` wraps its injected client in this facade, so `motet.redis` is portal-aware for command authors. Not for pubsub, `*scan_iter`, or WATCH/MULTI. |
| `run_command_body(fn, command_data)` | `sync_portal` | Taskiq `imf.commands.process` placement: portal for `core.*`, dedicated bundle pool otherwise. |
| `run_sync_command_with_portal(fn, ...)` | `sync_portal` | You are an `async def` entry point that must run a sync body on the portal (`imf.commands.process`). |
| `portal_run_many(fn, arg_rows)` | `sync_portal` | Run one sync function over many rows concurrently. Portal: nested portal per row + `asyncio.gather`. Off-portal: `WorkerExecutor`. Used by gather leftover waits, outcome hydrates, and parallel workflow levels. |
| `worker_sleep(seconds)` | `concurrency_primitives` | Any delay in worker code. Portal: `asyncio.sleep`. Off-portal: `time.sleep`. |
| `run_async_safe(coro)` | `utils/async_helpers` | Run an arbitrary coroutine from sync code (SDK bundles see the same name via `motet_sdk.concurrency`). |
| `run_blocking_io(fn, ...)` | `utils/async_helpers` | A sync library with no async client must be called from a command body. Portal: `asyncio.to_thread` so the loop keeps running. Off-portal: direct call. |
| `await_sdk` / `iter_sdk_stream` / `sdk_stream_scope` | `models/adapters/async_sdk` | Provider adapters calling official async SDKs (`AsyncOpenAI`, `AsyncAnthropic`, Gemini `client.aio`) from sync `complete` / `stream` bodies. |
| `portal_request(...)` | `tools/portal_http` | HTTP from a sync tool `run` body (`core.http_get`, `core.http_post`, Instant Answers, image downloads). |

The rule these helpers enforce: **every wait inside a portal-side command
body must go through the portal.** `core.*` commands run there. Every
other command runs on the dedicated pool — a raw blocking
call costs that thread, not the worker loop. On the portal, `requests.get`,
sync redis-py, `time.sleep`, or a `WorkerLock` held across a park stalls
every in-flight command on that worker. Author-facing guidance lives in
[Concurrency Primitives](../../../docs/developer_onboarding/concurrency-primitives.md).
- **Worker Initialization**: builds the worker's context and starts the MCP tool watcher. ``adopt_prewarmed_worker_graph`` reuses a MotetStack built in-process before Taskiq listen. A usable cached context is kept (parent coordination already built it); blank checkout-pool workers skip bundle catch-up and user-workflow hydrate until claim. Startup Redis cleanup drops this worker's ready keys and does not register a worker that serves nothing. Cleanup is skipped when unified init already ran so a quiesced snapshot restore does not un-ready the worker.

- **State Registration**: The worker's `serves` and `implements` lists and its state
- **Function discovery index**: On worker context creation, a tenant seat
 opens its tenant-scoped store and adopts its tenant's catalog
 (`FunctionDiscoveryVectorStore.ensure_tenant_index`); a blank seat builds
 it on claim, and the platform worker builds none. Workers do not index
 incrementally: MCP servers, bundles and user workflows publish their own
 source snapshots, and workers adopt the published catalog.

#### Function discovery coordination
The discovery index (tools, workflows, commands for `core.tools_search`) is
shared in Valkey, one catalog per tenant plus the platform's. Workers adopt
it and never rebuild it from their own registry:

- **Manifest in Redis** — entry metadata (including descriptions used by the
 keyword half) is published next to the index; `persist_dir` is only a
 per-container cache.
- **`ensure_tenant_index`** — adopt the tenant's published catalog, wait
 briefly for the platform to write it, and on a platform process write it.
- **Source snapshots** — bundle deploys and user-workflow
 changes publish one source's documents at a time
 (`publish_source_snapshot`), so no worker evicts another source's tools.

See `motet/core/tools/README.md` for details.

#### Invoker, executor and communicator (`command_invoker.py`, `command_executor.py`, `routing/worker_communicator.py`)
`global_invoker.execute_command` routes, sends and waits. A dispatch that returns no result raises `CommandDispatchError` with `code` (`no_worker_route`, `tenant_waking` after a wake whose retry still found no worker, `tenant_wake_failed` when the wake failed — including a seat ensure that ran and answered an error — carrying the wake's own error, `circuit_open`, `command_timeout`, `task_cancelled`, `command_failed` with `error_type`, `communication_error` — also what a roster that cannot be read answers, and never a reason to wake a tenant); `motet.core.commands.public_errors.public_error_for` maps it to what a client sees. The executor's circuit breaker is per tenant (`TenantCircuitBreakers`): 10 consecutive worker faults open it for 15 s for that tenant only; routing refusals, cancels and commands that raised do not count. A stored outcome that does not decrypt answers `command_failed` with `error_type` `RecordUnreadable` (a client sees `record_unreadable`), never "outcome not found". When the communicator's wait wakes on a cancel a failing command made of its own scope, it waits up to 2 s for that command's outcome and otherwise answers `command_failed` with the type and message from the cancel reason.

#### Parent Coordinator (`parent_coordinator.py`)
Parent process coordination:
- **Worker Registration**: Tracks worker lifecycle, `serves` and `implements` in Redis (`[{tenant}:]worker:registered` + `[{tenant}:]worker:registration:{id}`)
- **Ready Guard**: Does not mark a worker ready when it serves nothing (a fallback context, #151)
- **Readiness Rewrite**: `publish_worker_readiness_from_context` rewrites Redis after successful context rebuild (`worker_initialization.py`). `resume_parent_coordination` touches ready membership when the registration hash still exists; otherwise it republishes from the cached context.
- **Health Monitoring**: Heartbeat, health check, and cleanup threads. Cleanup leaves a worker in place when its registration key still has a Redis TTL, even if `last_heartbeat` looks old (guest clock lag after snapshot restore).

#### Observers (`observers.py`)
Distributed event monitoring and analysis:
- **DistributedExecutionObserver**: Monitors command execution across workers
- **WorkerObserver**: Tracks worker health and performance
- **CommandRoutingObserver**: Analyzes routing decisions and performance

#### Boot check (`boot_check.py`)
`python -m motet.core.workers.boot_check` runs the worker boot path offline (no Redis,
Taskiq or network): the seat preload, the in-process `MotetStack` warm-up, a
generated bundle without code loaded through the bundle loader, and the proxies a
worker registers for a hosted bundle's command and tool. The `worker-base` image build runs
it, and `tests/unit/workers/test_image_profiles.py` runs it with every package
outside the `base` dependency group blocked, so a new module-level import of FastAPI,
croniter, an LLM SDK or similar on the boot path fails the unit suite.

#### Firecracker seat runtime (`motet/core/seat/`)
The guest process for Firecracker seats is `motet.core.seat`. `motet.core.seat.entry`
boots the guest (identity, wake secrets, loop watchdog) and dispatches on the seat's
role; `motet.core.seat.worker` is the Taskiq worker runtime (golden, wake, listen,
hibernate); `motet.core.seat.mcp_server` is the MCP server seat runtime, which serves
its server's stream link. A worker seat carries `MOTET_WORKER_ID`; an MCP server
seat carries no worker identity.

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
- **State-Aware**: Dynamic routing by component, readiness and load
- **Thin workers for MCP**: each MCP server runs in its own seat; a worker registers its tools and reaches it over Valkey streams
- **Observable**: Comprehensive monitoring and metrics

### Related Documentation



- [Tools package (discovery ranking / coordination)](../tools/README.md)
- [Concurrency Primitives Guide](../../../docs/developer_onboarding/concurrency-primitives.md)

