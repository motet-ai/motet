## Package: distributed

**Core distributed infrastructure** for coordinating AI operations across multiple workers with intelligent routing and state management.

### Purpose
- **Execution Tracking**: Monitor and track distributed command execution across workers
- **State-Aware Routing**: Intelligent command routing based on the components a worker serves and its state
- **Worker Coordination**: Manage worker state, served components, and health across the distributed system
- **MCP server seats**: start one MCP server's seat when a worker asks at a call, and release it with its tenant or when idle

### Core Components

#### Execution observability
Live worker/task views use Motet Redis keys:
- **Workers**: `[{tenant}:]worker:registered` + `[{tenant}:]worker:registration:{id}` (counts only) + `[{tenant}:]worker:tools:{id}` (detailed roster) / readiness via `/api/v1/workers`; a tenant's seat's keys carry its tenant first, a blank-pool or platform worker's are unprefixed (`seat_key`, `worker_scope`)
- **Commands**: `cmd:data:` / `cmd:outcome:` / `cmd:meta:` (tenant-prefixed). Parent wait and gather/map fan-in read `cmd:outcome:`, which holds the command's result whatever its size, kept two times the command's timeout and at least five minutes. A read has three answers: absent (`find_*` None, `retrieve_*` `CommandResultMissing` / `CommandDataMissing`), unreadable (`RecordUnreadable`: not MsgPack, a malformed envelope, a failed tag; the AAD is bound to the command id in the key read and to the tenant and project the caller passes, never the blob's plaintext metadata; every read takes `tenant_id` and `project_id`, and a blank one with encryption on raises `ValueError`), and an outage (`EncryptionError` for a KEK that could not be fetched), which propagates.
- **Tasks**: ephemeral `{tenant}:task:live:{task_id}` + `{tenant}:tasks:live:{principal}` for `/api/v1/tasks`
- **Debug**: `/api/v1/debug/commands/{command_id}` (a developer stack in debug mode) reads one command's `cmd:meta` row, data and result; it answers `read_errors` (`record_unreadable` per part) when a part is stored but does not decrypt. A task's flow is read from the command audit record, not from these keys.

#### Routing
Worker selection lives in `motet/core/workers/routing/` (`WorkerRouter` and its strategies); see that package's README.

#### State Registry (`state_registry.py`)
Distributed worker state management and coordination:
- **EphemeralStateRegistry**: Redis-based registry for tracking ephemeral worker state
- **Worker State Tracking**: Monitor the components each worker serves, its load, and availability
- **State Synchronization**: Coordinate state updates across distributed workers
- **Component Tracking**: Record what each worker implements and serves

#### Redis Manager (`redis_manager.py`)
Unified Redis connection management:
- **UnifiedRedisManager**: Centralized Redis connection pooling for all services. `health_check_sync` asks the manager's own Valkey only.
- **Idle addresses** (`idle_addresses.py`): the manager and the task broker drop the pools of a tenant Valkey's URL that nothing in the process has used for ten minutes; a connection in use is never closed, and the next use opens the pools again
- **Event-Loop Safe**: Automatic async/sync client management
- **Service-Specific Clients**: Isolated clients for different services
- **Distributed Locks**: `DistributedLock` for coordination across workers
- **Routing by plane** (`plane_router.py`): every client the manager hands out is a `RoutingClient` that sends each call to the Valkey its keys live on (the platform's, or the tenant's own from the map, `tenant_valkeys.py`) and raises `CrossPlaneOperation` for a unit of work that spans two. A call is read as the wire line redis-py would send, classified by `valkey_gateway.planes.wire_planes` (the gateway's classifier too); a call whose keys cannot be read raises `UnroutableCommand`. When the tests' shared instance (`MOTET_TENANT_VALKEY_TEST_INSTANCE`) is the platform's own Valkey, the clients are the plain ones. `tenant_valkey_url(tenant)` is the one place a tenant maps to its Valkey (`TenantValkeyUnmapped` for a tenant the map does not name), `plane_url(plane)` the URL of a plane. `tenant_valkeys.provision_missing` maps a Valkey for each known tenant that has none (the platform's catalog pass runs it). Every start of a tenant Valkey (`provision_tenant_valkey`) passes its fence, then runs the tenant's pending `at_wake` stored-data migrations (`data_migrations.at_wake`), carried by the fence's reads; when they fail it parks the Valkey again and raises `TenantWakeMigrationFailed`.
- **Structured Data Storage**: Type-safe data operations with format consistency. `*_sync` helpers and lock `*_sync` await the async client when a command portal is open; `get_sync_client()` stays redis-py off-loop.
- **Valkey GLIDE** (`glide_backend.py`): opt-in Rust-core client via `MOTET_VALKEY_CLIENT=glide`. The packages are the `glide` dependency group, which no image installs; asking for GLIDE without them raises. Application get/set/hash/zset/BLPOP/FT.* use a redis-py-shaped adapter. Pub/Sub objects and pipelines stay on redis-py. SCAN cursors are sent as bytes (GLIDE rejects ``int``); the adapter still returns an int cursor to redis-py callers. Sync adapters share one process-wide GLIDE client; adapter `close()` drops only the redis-py fallback so a health-check eviction cannot kill every later GET. Default request timeout is 30s (`MOTET_VALKEY_GLIDE_TIMEOUT_MS`) and inflight limit is 128 (`MOTET_VALKEY_GLIDE_INFLIGHT`) so a SCAN or large HGETALL does not starve chat GET/EXISTS. Live set/get/hash/zset coverage is `tests/integration/core/distributed/test_glide_live.py` (needs the GLIDE wheels in the test-runner image).

#### Search errors (`search_errors.py`)
- **`SearchIndexNotProvisioned`**: a tenant Valkey Search index (memory vectors, artifact chunks) does not exist; the platform creates it. HTTP routes map it to 503.
- **`is_missing_index_error`**: classifies a Valkey Search / RediSearch reply as "index does not exist" (`Index with name … not found`, `no such index`, `Unknown Index name`).

#### Valkey Search plumbing (`valkey_search.py`)
- What the tool catalog, artifact chunk and memory vector indexes share: `ValkeySearchClient` (portal-aware `call` / `execute`), `float32_bytes`, `hash_index_create_args` (a HASH index's schema fields, then the HNSW `embedding` field), `knn_search_args` (KNN `FT.SEARCH` with `LIMIT 0 k`, since `FT.SEARCH` returns 10 rows by default), `parse_search_rows`, `row_distance`, `escape_tag_value` and `creates_indexes` (the platform creates indexes, a seat never). Each index keeps its own schema, filters and row mapping. `row_pipeline` is the write path for an indexed row: a plain pipeline (never MULTI/EXEC, which valkey-search queues until the next search and which an AOF load turns into a save abort) with the indexed write last (core Valkey 9.1.1 strands a command that arrives in part while that write blocks its client). `drain_multi_queues` runs one empty TAG search per index, only with no fork child alive; the platform's index pass at boot calls it. `PortalRedisClient.pipeline(transaction=False)` keeps that through the portal facade.

#### Tenant keys (`tenant_keys.py`)
Leading `{tenant_id}:` prefix for application keys. `normalize_tenant_id` (strip, lower case) is the one spelling of a tenant id; every compare, key and lookup uses it.
- **`tenant_key`**: write and read `{tenant_id}:{family}:…` (no inner tenant)
- **`product_key`**: shared control-plane reads and writes `motet:{family}:…` only
- **`event_bus_channel`**: tenant EventBus `{tenant_id}:events:channel`; no usable tenant → platform `motet:events:channel` (issue #233). Tenant workers `SUBSCRIBE` their tenant's channel and the platform's; the API `PSUBSCRIBE`s `*:events:channel` on the platform's Valkey and subscribes a tenant's channel while it keeps that tenant's vault rows; SSE subscribes to the caller tenant only
- **`task_response_stream` / `task_control_key` / `task_waiters_key` / `task_live_key` / `tasks_live_index_key`**: Motet task streams and join keys `{tenant}:task:…` (issue #228 slice B). No usable tenant → unprefixed shape.
- **`stable_aad_logical_key`**: the name bound into an encrypted payload's AAD, the key without its tenant prefix.
- **Id-only lookups**: service-account tokens, device token hashes and live task ids write a `motet:` locator at create time; vault credential ids and service-account references fill theirs (`motet:vault:locate:{id}`, `motet:auth:service_account:{ref}`) from the Postgres record on a miss. Resolve is `GET` locator then the tenant key. Callers that have a tenant use `tenant_key`.
- **Vault listing**: the vault's record (Postgres `vault.credentials`) lists credential ids; Valkey holds only read-through copies of rows (`{tid}:vault:…` / `motet:vault:…`, guarded by a generation key) and the locator.
- **`command_id_from_cmd_key` / `tenant_id_from_cmd_key`**: writers store `{tenant}:cmd:meta:{id}`; the key's tenant prefix is the tenant its data and result are read under. Work across tenants reads each tenant in turn (`tenant_projection.for_each_tenant` / `scan_each_tenant`), never one SCAN over every tenant
- **`TENANT_SCOPED_PREFIXES` / `SHARED_KEY_PREFIXES`**: live families only (`{family}:…`; shared `motet:…`, `worker:` / `lock:`). `SHARED_KEY_PREFIXES` derives `RESERVED_TENANT_IDS`; the Valkey gateway inventory test checks both lists against its key families. User workflows are `{tenant}:user_wf:{id}` / `{tenant}:user_wf:index` (issue #234). Vault KEKs (`encryption:tenant:{tid}`) prefix; platform vault stays shared as `motet:vault:…`. `imf` is a reserved tenant id.

#### Tenant Valkey sleep and the deploy window (`tenant_valkey_sleep.py`, `deploy_window.py`)
- A quiet tenant's own Valkey hibernates (`MOTET_TENANT_VALKEY_SLEEP`). A platform login wakes it only inside that tenant's own work (`waking(tenant)`: a request's principal's tenant and, for a platform admin's change, the tenant its path or `tenant_id` query names, a command's envelope tenant or, for the platform's own command, the tenants its data names, a schedule's fire, a preview or a device of the tenant); any other login is `fleet-nowake:<T>`, which a sleeping Valkey answers `ASLEEP`. A pass over tenants leaves out the sleeping ones whose work it is not (`asleep_not_woken`), and a waking connection is used only in its tenant's work (`usable_here`: the commands sent to every instance skip the rest).
- Platform work that must reach a sleeping tenant wakes it directly and names why: `wake_if_asleep`, `wake_asleep`, or `held_awake` (hold, wake, put it to sleep again when the block ends).
- Every wake is logged with its cause (`wake_cause`; the capped stream `motet:tenant_valkey_wake_log`, read with `wakes_since`).
- The asleep set `motet:tenant_valkey_asleep` is a hint the platform's catalog pass rebuilds from the Valkey seats' records every 15 s (`reconcile_asleep_hint`). A sleep marks the tenant before it goes to sleep inside `falling_asleep(tenant)`, whose falling-asleep key (`motet:tenant_valkey_parking:{T}`) keeps the rebuild from taking the mark out while the record still reads `running`; the rebuild writes under `WATCH`, so a start or sleep between its read and its write is not undone.
- `asleep_strict()` counts a tenant the asleep set or its Valkey seat's record names as asleep, and raises when either cannot be read: the deploy's stored-data migration run records those tenants as pending.
- `deploy_window.py`: the deploy window (`motet:deploy:window`) holds when a deploy began and the tenants asleep then; `python -m motet.core.distributed.deploy_window report --close` names each one woken since for a cause other than the installed-bundles check (`base_check`) and the migration catch-up.

#### A tenant Valkey that does not answer (`tenant_valkey_reach.py`)
- Work that is not the tenant's own is refused at once (`require`, called by `PlaneRouter.url_of`; `TenantValkeyUnreachable`): the Valkey's address is asked for a connection for 2 s at most, and the verdict serves every tenant behind it for a few seconds. The tenant's own work (`waking(tenant)`) waits on its Valkey as usual.
- A pass over every tenant goes on without a tenant that sleeps or does not answer: `except Exception as exc: if not skipped_tenant(exc, what="my_pass", tenant_id=t): raise` (`tenant_valkey_sleep.py`), or `pipelined_by_valkey(..., what="my_pass")`, whose reply for a key that was not read is a `TenantNotRead`.
- Not read is not empty: an unreachable tenant may run workers, so a pass removes nothing on its account, and a question about one tenant raises.

#### Dispatch stamp (`dispatch_stamp.py`)
- The field the Valkey gateway appends to a seat's XADD to a worker stream (`[{tenant}:]worker.*`; `motet_stamp`: tenant, seat id, role), its parsing for the gateway (`xadd_shape`, which reads an XADD's options, entry id and trims as the server does, `xadd_field_start`, `carries_stamp`, `stamp_xadd`) and for the receiver (`stamped_message_data`, `current_stamp`, `envelope_refusal`). A stamped command runs only under the stamp's tenant.

#### Worker Readiness (`worker_readiness.py`)
Worker health and registration:
- **Worker Readiness Registry**: Redis-based registry for tracking worker state
- **Fleet index**: `SMEMBERS` of each scope's registered set (unprefixed, then every tenant's) then `HGETALL` per registration (no keyspace scan). The ready set is ready-only. A fleet listing leaves out a tenant whose Valkey does not answer and names it in the caller's set (``get_all_workers(unread=...)``); a listing of one tenant raises. A claimed blank moves its rows under its tenant (`move_to_tenant`).
- **Health Monitoring**: Comprehensive health checks and status reporting
- **Component Tracking**: Each registration records the worker's `serves` and `implements` lists
- **Lifecycle Management**: Worker startup, heartbeat, and termination handling. Stale cleanup keeps a worker whose registration key still has a positive Redis TTL so a lagged guest clock after snapshot restore is not treated as death.
- **Active commands**: occupancy moves on slice start/end in one round trip: the readiness script (`readiness_scripts.py`; only on an existing row, never below zero) in one pipeline with the worker's own id added to its registered set. Heartbeat and other registration rewrites omit `active_commands` so a stale snapshot cannot stick Manage Active after work finishes.
- **Conversation inbox scripts** (`inbox_scripts.py`): the Lua scripts `motet.core.conversations.inbox` runs. The Valkey gateway lists them while it loads its settings, so the module imports nothing: a Valkey client opened that early would read the platform's Valkey alone.
- **Product version**: each registration stores ``motet_version`` for ``GET /api/v1/version`` (API also probes the configured embedding-server health endpoint)
- **Tenant assignment**: registration records ``assigned_tenant_id`` (tenant slug, ``platform``, or ``unassigned`` for blank-pool workers) for tenant routing; every worker has one (a worker with none refuses to boot). The hash stores None as ``"None"`` and ``WorkerInfo`` reads it back as None, so a row with no assignment is in no roster group and routes nowhere; ``update_worker_assignment`` rewrites it when a blank worker is claimed. Lifecycle start also stamps ``lifecycle_backend`` / shelf / snapshot / slot; re-registration preserves those fields.

#### Tenant Roster (`tenant_roster.py`)
The platform worker publishes the roster in groups that routers read instead of the full roster: ``{tenant}:roster`` and ``motet:roster:_platform``, with trusted tenants applied and dead seats left out. Each tenant also gets a copy of the platform group (``{tenant}:roster:platform`` and its version), written with its own group; a tenant's seat reads that copy, so every roster key it reads is its tenant's.
- Each group has a version (``{tenant}:roster:ver``, ``motet:roster:ver:_platform``) that moves when what routing reads of it changes; ``RosterReader`` re-reads a group only when its version moved or its copy passed ``MOTET_ROSTER_MAX_AGE_SECONDS`` (5).
- A fleet process routes a command from its tenant's and the platform's groups (``routing_groups``); a seat from its tenant's and the platform's copy.
- ``publish_rosters`` runs when a fleet process's roster write bumps ``motet:roster:changes`` (polled every 0.1 s, at most every 0.25 s), every 5 s otherwise, and through ``publish_now`` right after the platform wakes or releases a seat or a host observation loses one.
- A tenant whose Valkey does not answer is left out of a full publish: every other tenant's roster is written, and its own stands until it expires or is read again.
- A change to one tenant's seats (a start, a release, a retire, a roll, of a worker, bundle, media or device seat) publishes that tenant alone (``publish_tenant_roster``): its group and its copy of the platform group, built from that tenant's workers and the platform's (``WorkerReadinessService.get_tenant_workers``, two scopes), and deleted when the tenant has no worker left. The seat code reads the same listing to find the tenant's seats, so neither grows with the number of awake tenants. The host-observation publish and the publisher's own passes write every group.

#### Command Reclaim (`command_reclaim.py`)
No command waits on a worker that will never read it:
- ``reclaim_undelivered(worker_id, waiter_id)`` runs one Lua script on the worker's stream (``[{tenant}:]worker.{id}``): it deletes the caller's entry only if the consumer group has not delivered it. A waiting caller runs it when ``target_unroutable(worker_id)`` says the worker left routing, then routes the command again.
- ``fail_delivered_commands`` gives each delivered, unacknowledged command a failed outcome and acknowledges it: the platform for a seat that died, a hibernating seat for what its drain gave up on.
- ``fail_worker_commands`` fails everything still open on a retired seat's stream and deletes the stream. Acknowledged entries are never failed.

#### Worker Tenancy (`worker_tenancy.py`)
A worker writes its own registration, so its tenant is a claim. The router and the roster publisher replace them with the platform's records:
- ``routing_tenants`` takes a seat's tenant from the seat registry (``motet:seats:rec:{id}``); a roster that disagrees routes as ``MISMATCH``, which no tenant or platform work matches.
- ``apply_trusted_identity(rows)`` sets each roster row's ``assigned_tenant_id`` from those records.

#### Seat Lifecycle Backends (`seats/backends*.py`)
One contract (`SeatBackend` in `seats/backends.py`), selected by `MOTET_LIFECYCLE_BACKEND` and checked when built: `start_seat(SeatStart)` for any role (the role table is `seats/roles.py`: id prefix, Manage label, shelf, component, start fields), the outcome verbs, each answering the `outcome` that happened: `hibernate_seat` (memory kept on the shelf, `Capability.HIBERNATE`), `stop_seat` (compute gone: a seat with a named volume, a workspace or tenant Valkey, is `stopped`; any other is `discarded`) and `discard_seat` (the seat, its snapshots and its volume gone), plus `restart_seat`, `seat_capabilities` (what the seat's own host provides), the shelf questions and the host observation. Release is policy: `release_on_backend` (`seats/tenant.py`) hibernates a seat when its caller wants its memory kept (`keep_memory`) and its host can, and stops it otherwise. A backend declares its `capabilities` (`HIBERNATE`, `HOST_OBSERVATION`, `SEAT_LOGS`, `BUNDLE_DISK`, `PLACE_BY_LOAD`, `MULTI_HOST`); a method behind one it does not declare raises `SeatBackendUnsupported`, and no caller probes for a method.
- **`docker`** (default, `seats/backends_docker.py`): same-host Docker daemon; resolves a seat id to a container via its labels, mints seats by cloning a role's reference container; a stop removes a worker's or side seat's container (`discarded`) and stops a workspace's or tenant Valkey's, which wakes as itself with its volume (`stopped`). An MCP server seat is a container of the server's pinned image with the seat runtime mounted from a volume packed once from the seat runtime image, the Compose service `seat-runtime`'s (`MCP_SEAT_RUNTIME_SERVICES`, `seats/docker_seat_runtime.py`), booted from a one-shot wake and discarded at release. Declares `HOST_OBSERVATION` only: no shelf, no seat logs, no bundle disk, one host.
- **`firecracker`** (`seats/backends_firecracker.py`): hibernated Firecracker inventory on self-hosted KVM. Delegates to the host agent (CLI `motet-firecracker`, `MOTET_LIFECYCLE_FC_BASE_URL`; not part of the published snapshot). Local compose selects it with `motet local up --worker-backend firecracker`. `start_seat` restores or CoW-clones a seat from its role's shelf (blank golden, the tenant's warm version, a side seat's own version), `stop_seat` terminates (holding a workspace's or tenant Valkey's volume), and `hibernate_seat` snapshots a seat into its warm version so the next start wakes it (or N clones of a tenant version) without a second claim. Declares `HIBERNATE`, `HOST_OBSERVATION`, `SEAT_LOGS` and `BUNDLE_DISK`; the fleet (`seats/backends_fleet.py`, one backend per registered host, the one object orchestration holds) adds `PLACE_BY_LOAD` and `MULTI_HOST` and routes each start to the host that holds what the seat restores from; a registry read placement needs that fails raises `SeatPlacementUnavailable` and sends no start, so the ensure fails and the next one retries. Shelf handles live on the seat registry record (`motet:seats:rec:{id}`: snapshot id per worker and manager) so stop/restart is never a guess. Seat restores block until the guest logs listen-ready, so `MOTET_LIFECYCLE_FC_TIMEOUT` defaults to 300 s. The host agent puts the seat's vault lease and resolve URL (never the vault master key) and optional provider API keys on every resume, never in the golden identity. Every start of a tenant's seat also carries the seat's shelf key (`seats/shelf_keys.py`: one per seat identity, minted on its first start, wrapped under the tenant KEK on the record's `fields["shelf_key"]`), which the host seals the bucket copy of the seat's warm snapshot under; the host never holds a KEK. Each start carries a lease the seat registry reserved, and the host refuses one without.
- **Workspace stack disks** (`seats/stack_disks.py`): a Firecracker workspace on an image stack's own pinned image binds that image's disk. Every platform member, at boot, has the host export the disk of each pinned stack (`build_bundle_disk`, a backend with `BUNDLE_DISK`), and `ensure_workspace_seat` asks again before a start on a stack whose disk this process has not seen built. A deploy that re-pins a stack restarts the platform, which builds the new disk. Each ask holds a Redis lock per disk, so members booting together wait for one export.
- **Keeping a workspace awake** (`seats/keep_awake.py`): a conversation's owner keeps one of its workspaces running while a program runs in it, for a choice held to the organization's cap (8 hours by default, at most 24). The record (who, when, until when, the conversation) and the hold it keeps fresh (its id and origin, never a value) are in the tenant's Valkey; the seat registry keeps the time it ends (`SeatRegistry.keep_awake`), which the idle pass reads without waking that Valkey. The idle release leaves a kept-awake workspace running while the workers, side seats, MCP server seats and the tenant's Valkey go, and ends the keep-awake once the workspace's last call ran no program or its end time came (`end_lapsed`, from the platform's marks alone while the tenant's Valkey sleeps). Every ending goes through `keep_awake.stop` with its reason, which writes the Audit row and keeps how it ended beside the seat (`note_ending`, a week) for the chat's one line on the person's return.
- **Renewing what a kept-awake workspace holds** (`seats/keep_awake_renewal.py`, `imf.seats.keep_awake_renew` every 30 s on a platform worker): about 240 s before the earliest sign-in a kept-awake workspace's proxy holds expires, the platform reads the hold again in-process through `Lockbox.use` (the hold's person, consumer and credentials; an audit row each naming the keep-awake; no user grant) and pushes it over the workspace's running link (`lifecycle.running_workspace_link`) on a request the seat takes only while that hold is in force. The hold sits in the tenant's Valkey, which its worker seats write (bundle seats are refused it), so it is held to what the platform wrote: its person, project and conversation to the keep-awake's mark (`SeatRegistry.keep_awake`, set by the API), its consumer and certificate authority to the seat's record, its proxy parts to the service's or the installed bundle version's; it may not be a schedule's fire's. A hold that fails is not read and writes an Audit row (`workspace.keep_awake_hold_refused`). A disabled person or the organization's keep-awake setting off sends the hold with no value. No two tries of one seat are closer than a minute, a try that does not renew backs off, and a pass stops starting seats inside its job lock. The seat registry keeps when each is next due (`keep_awake_renewal`, a time only), so a sleeping tenant's Valkey is woken only for a renewal that is due, and put back to sleep after (`tenant_valkey_sleep.held_awake`). A workspace that runs no program any more ends its keep-awake; one that holds another request's hold is no longer renewed.
- **Sleeping the tenants that own given seats** (`seats/host_sleep.py`, `python -m motet.core.distributed.seats.host_sleep <seat ids>`): for a seat host whose agent is about to restart on other seat addresses, which ends the seats built on the ones before. Each tenant that owns a named seat is put to sleep through `tenant_idle.sleep_tenant` (every seat released on its usual path, its own Valkey last, under one hold of its seat lock) and a blank is discarded; the report names every seat that still runs with why. Each tenant wakes at its next command; one whose plan keeps its Valkey awake is slept too, named in the report's `wake_after`, and woken by `--wake <tenant ids>` once the host's agent is back.
- **The roll** (`seats/roll.py`, `imf.seats.roll` every 15 s): after a deploy re-bakes the hosts, each host reports the running seats on its previous build (`stale_seat_ids`), and the roll replaces them once their running commands ended or have had 300 s: a worker gets a replacement, leaves routing (`leave_routing_for_roll`) and is drained when idle (`drain_worker_seat`), bundle seats are drained and woken again on the same streams (`drain_and_rewake_bundle_seat`), workspace and MCP server seats are released when their tenant has no command in flight, blanks are terminated. The contract migrations (removals of what the previous build read) run after it.

- All backends return `{ success, method?, container?, snapshot_id?, slot?, shelf?, error?, note? }`; readiness state transitions stay in `SeatLifecycleService` (`seats/lifecycle.py`). Successful start/restart stamps `lifecycle_backend` (and shelf / snapshot / slot when present) on the readiness row. A claimed Firecracker restart with a tenant snapshot restores that snapshot; without one it restores blank. `ensure_tenant_seat` (`seats/tenant.py`) wakes a Firecracker seat or claims a running blank. A new worker seat mints `core_{uuid8}`. `ensure_mcp_server_seat` starts the seat of one MCP instance, which a worker of the tenant asks for at a call.
- `running_link(seat_id)` on every backend answers a running workspace seat's link (`{host, port, secret}`, and `routable` from a Firecracker host with a link port base) and None for anything else; it never starts or wakes a seat. The fleet asks only the host the seat's record names. `running_workspace_link(tenant_id, seat_id)` (`seats/lifecycle.py`) is how the platform reaches a workspace it did not start: it checks the record is that tenant's workspace seat and returns `{host, port, secret, host_id}`, the routable address when the host has one, or None.

#### Task Control (`task_control.py`)
Task-level cooperative cancel:
- **Sticky cancel**: `{tenant}:task:control:{scope_id}` via UnifiedRedisManager JSON blobs (task id, root command id, or workflow_run_id)
- **`cancel_scopes`**: each command inherits a small list and honors with one variadic `EXISTS`; key existence is the signal
- **A schedule's fire**: a fire's command also carries `schedule:<schedule_id>:<digest>` among its scopes (`carry_schedule_fire`, `fire_mark`), so every command it dispatches can tell that a schedule started the work, which schedule, and the digest of what the fire runs (`fired_by_schedule`, `fire_of` for a command's context, `fire_parts`)
- **Per-waiter BLPOP wake**: `{tenant}:wake:{waiter_id}:cancel` / `{tenant}:wake:{waiter_id}:result` and `{tenant}:result:done:{waiter_id}` (the command's tenant; the waiter id hash-tagged); cancel fans out via `{tenant}:task:waiters:{scope_id}`
- **Result signal**: store Motet `cmd:outcome:{command_id}` then `signal_command_result`. Unary wait and gather/map fan-in load `cmd:outcome` after the wake. Leftover gather waits and outcome reads run concurrently via `portal_run_many` (portal gather, `WorkerExecutor` otherwise; one hash-tagged BLPOP per waiter). Events are observability, not the composition join.
- **Wait path**: 15s BLPOP chunks. On a command portal the wait awaits the Taskiq loop; otherwise it is sync BLPOP. Redis probe errors are tri-state (`unknown` backs off, honor points fail closed)
- **Live index**: ephemeral `{tenant}:task:live:{task_id}` + `{tenant}:tasks:live:{principal}` for `/api/v1/tasks`
- **Honor points**: `WorkerCommunicator` (pre-send + BLPOP wait) and `process_distributed_command` gate
- **Auto-writers**: a command that gives up cancels `own_cancel_scope` if set (roots also write `task_id`; nested leaves are a no-op). A decorated command that raises defers that cancel (`defer_own_scope_cancel`); `persist_command_wait_outcome` stores its error outcome, signals its waiter, then runs it (`cancel_deferred_own_scope`)
- **Outcome wins over cancel**: a waiter that sees a sticky cancel and its own result-done reports completed, so a failing command's caller reads the command's error while the rest of its scope is cancelled
- **Workflow bridge**: `request_task_cancel` cancels runs in `{tenant}:workflow_runs:by_task:{task_id}`; workflow cancel also writes the shared control key
- **A tenant is required**: every task key (`task:control`, `task:waiters`, `task:live`, the task response stream) is built under a tenant, and a helper called without one raises. A cancel resolves its tenant from the caller or the live-task locator and is refused without one. Honor points build their keys before their fail-closed Redis probe, so a missing tenant is an error, not a silent "cancelled". The communicator checks each command's own tenant.

### Usage Examples

#### Execution observability
```python
# Live views are HTTP APIs over Motet keys.
# GET /api/v1/workers
# GET /api/v1/tasks
# GET /api/v1/audit/tasks/{task_id}  (a task's flow, from the audit record)
```

#### Worker State Management
```python
from motet.core.distributed.state_registry import register_worker_state, find_workers_with_state

# Record that this worker holds a warm state type, then find workers that hold it
register_worker_state(worker_id="worker-123", worker_pid=4242, state_type="browser_session", ttl_seconds=300)
holders = find_workers_with_state("browser_session", limit=5)
```

#### MCP Server Coordination

MCP tool registration is **event-driven**: `ensure_mcp_watcher_started(worker_id, tool_registry)` is called from `initialize_worker_unified`, and the watcher registers the tools of the tenant's installed servers (the installed-servers projection, `{tenant}:mcp:installed`) and subscribes to the tenant's signal channel (`{tenant}:mcp:signals`) for `service_ready` / `service_removed`. No manual registration call is required: the platform announces each change to the tenant's installs there, and a server's seat starts on its first call. Catch-up discovery runs in parallel across services (`MOTET_MCP_WATCHER_DISCOVERY_MAX_WORKERS`; default `min(4, cpu_count)` so small hosts are not saturated, explicit override uncapped), and readiness writes are debounced (`MOTET_MCP_READINESS_WRITE_MIN_INTERVAL_SECONDS`, default 2 s) so a burst of ready services produces a leading write plus one trailing flush rather than a full tool-roster write per service. `stop_mcp_watcher` bumps a watcher generation; watcher and discovery threads that outlive a stop (including threads preserved inside a VM snapshot) are generation-fenced and discard their work instead of registering tools or retrying against dead streams.

### Key Features
- **Distributed-First**: All components designed for multi-worker distributed execution
- **Fault Tolerant**: Graceful handling of worker failures and state inconsistencies
- **Observable**: Comprehensive monitoring and metrics for distributed operations
- **Scalable**: Efficient coordination across large numbers of workers

### Configuration

#### Environment Variables
- `MOTET_REDIS_URL`: Redis connection for state registry and coordination
- `MOTET_OPERATOR_MCP_SERVERS`: Path to the operator's MCP server catalog file (default: `/app/config/operator_mcp_servers.yaml`); its `services:` are the operator's servers the deploy publishes as `mcp` bundles

#### API Endpoints
- `GET /api/v1/workers` - Worker readiness and registration
- `GET /api/v1/tasks` - Live tasks for the current principal
- `GET /api/v1/debug` - Task-flow / debug inspection (`MOTET_DEBUG_MODE`)

### Integration Points
- **Eventing System**: Integrates with command invoker and routing infrastructure
- **Orchestration**: Provides routing and state management for distributed orchestrator
- **Tools**: starts and releases the MCP server seats tool calls run on
- **Observability**: Provides metrics and monitoring data for system health

### Performance Considerations
- **Redis-Based State**: Efficient state synchronization using Redis data structures
- **Intelligent Routing**: Minimize command execution latency through optimal worker selection
- **State Caching**: Cache worker state and served components to reduce coordination overhead
- **Batch Operations**: Efficient batch processing of state updates and queries
