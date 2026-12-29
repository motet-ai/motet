# Seats

A **seat** is one guest running exactly one **role** for one tenant,
started and stopped by a platform worker (the `platform` role) through a seat backend.
Two substrates run seats: **Firecracker** microVMs on a KVM host
(snapshot and restore) and **Docker** containers (clone of a reference
Compose service). The orchestration is the same, and so is the backend
contract (`SeatBackend`, [seat-orchestration.md](./seat-orchestration.md));
what differs is a declared capability set.

Names: `motet-firecracker` (host agent; not in the published snapshot),
`motet/core/seat/` (guest runtime), `motet/core/distributed/seats/tenant.py`
(orchestration), `motet/core/distributed/seats/registry.py` (registry),
`motet/core/distributed/seats/backends*.py` (backends),
`motet/core/mcp/stream_link_client.py` (a worker's end of an MCP server
seat's stream link).

This chapter is the seat model: roles, the protocol a guest keeps, and
the invariants. The rest of the seat system:

| Topic | Read |
|---|---|
| Secrets, vault, Valkey gateway, egress | [seat-access.md](./seat-access.md) |
| Ensure, release, idle policy, wake on demand, bundle and MCP server seats, Docker seats | [seat-orchestration.md](./seat-orchestration.md) |
| Seat registry, leases, host observation, operator surface, multi-host | [seat-registry.md](./seat-registry.md) |
| Firecracker host agent: API, shelf, size classes, namespaces, admission | [firecracker-host.md](./firecracker-host.md) |
| Skill execution and workspaces on a seat | [execution-workspaces.md](./execution-workspaces.md) |

## Roles

| Role | Identity role | Image | Golden | Warm snapshot | Vault | Markers (golden / serving / quiesce) |
|---|---|---|---|---|---|---|
| `worker` | `""` | `worker` | `blank` | `tenant-{id}` | lease | `QUIESCED sockets_closed` / `taskiq_worker_startup` / `TENANT_QUIESCED sockets_closed` |
| `mcp_server` | `mcp_server` | `seat-runtime` | `mcp-server.{class}` (one per size class; the start binds the mcp bundle version's disk) | `mcp-server-{service}-i-{key}` | none; a lease the Valkey gateway alone accepts | `MCP_SERVER_GOLDEN_READY` / `MCP_SERVER_SERVING` / `MCP_SERVER_QUIESCED sockets_closed` |
| `bundle` | `bundle` | `worker-base` | `bundle.{class}` (one per class the operator offers bundle seats, `MOTET_FC_BUNDLE_CLASSES`, default `medium,large`) | `bundle-{seat_id}` | lease | the worker's |
| `media` | `media` | `media` | `media` | `media-{seat_id}` | lease | the worker's |
| `device_broker` | `device_broker` | `worker-base`, the bundle role's disk (Docker: a `worker` clone) | `device_broker` | `device_broker-{seat_id}` | lease | the worker's |
| `workspace` | `workspace` | `seat-runtime` | `workspace.{class}` | `workspace-{volume_id}` | none | `WORKSPACE_GOLDEN_READY` / `WORKSPACE_SERVING` / `WORKSPACE_QUIESCED sockets_closed` |
| `valkey` | `valkey` | `seat-runtime` plus the pinned `valkey/valkey-bundle` | `valkey.{class}` (`xsmall` through `xlarge`) | `valkey-{volume_id}` | none | `VALKEY_GOLDEN_READY` / `VALKEY_SERVING` / `VALKEY_QUIESCED sockets_closed` |

The `bundle` role is a hosted bundle's worker (ADR-0157): identity role `bundle`, the worker runtime and markers, a lease like a worker's, its seat id as its Taskiq worker id. The Valkey gateway maps its lease to the `bundle` rule role: a worker's keys except MCP discovery streams, and of its tenant's bundle registry only its own bundle's rows and the generation. On Firecracker it bakes from `worker-base` (`rootfs-bundle.ext4`) with one `bundle` golden per host that names no bundle or tenant; the bake takes worker-base's interpreters for bundles to the same paths in the guest, so they are patched with each release's goldens: `/opt/node` (the platform's Node, one build per major: `/opt/node/26`), where a Node runtime's bundle process runs, and `/opt/python` (one root per Python minor: `/opt/python/3.14`), where a Python runtime's does. A Python root carries the interpreter, its standard library and the shared libraries it loads, found by `RUNPATH`, so it needs only the guest's glibc and CA certificates and nothing of it rides the runtime's own library path. The rootfs gives a bundle its interpreter and nothing it imports: the seat runtime's own Python, site-packages and SDK are the runtime's alone ([bundles.md](./bundles.md), A hosted bundle's runtime). Node 26 loads `libatomic`, which the bake installs from the seed's distribution (`libatomic1`). A start (`shelf=bundle`, `instance_key` = the seat id) binds the bundle's packages disk (the bundle worker image's `/opt/bundle`, exported at publish, `bundle_packages_disk_name`) over the golden's placeholder drive, and the wake payload carries `bundle_id`, `assigned_tenant_id` and `bundle_disk` (that disk's name). On each wake the guest (`motet/core/seat/bundle.py`) sets `MOTET_WORKER_BUNDLE_ID` and `MOTET_BUNDLE_PACKAGES_DISK`, adopts the tenant, mounts the disk at `/opt/motet/bundle`, names the bundle process launcher (bubblewrap, the disk's `rootfs/opt/bundle` as the process's packages, which hold the bundle's own SDK; a seat with no packages starts no process) and serves `bundle:<id>`; its first wake from the golden starts the bundle process and registers what it describes ([bundles.md](./bundles.md), The bundle process). The bundle's code runs only in that process, on its runtime's interpreter with its packages the only thing importable beside the standard library, sandboxed under bubblewrap with no lease, key or Valkey connection; the runtime serves its upcalls. Before the seat's snapshot the runtime has the process settle its heap and closes the session socket with its other sockets; on a warm wake the process the snapshot holds reconnects. It hibernates to `bundle-{seat_id}`, which is restored only while it ran the same packages disk (a new pin starts from the golden).

The `media` role is a tenant's media seat (ADR-0182): the worker runtime and markers on the `media` image (the worker image plus ffmpeg; `rootfs-media.ext4`, apt `ffmpeg` from the seed, no browser), a lease like a worker's, its seat id as its Taskiq worker id, the `large` size class. The Valkey gateway maps its lease to the `worker` rule role. One `media` golden per host names no tenant; a start (`shelf=media`, `instance_key` = the seat id) carries `worker_kind=media` and `assigned_tenant_id` in the wake payload, and the guest (`motet/core/seat/media.py`) sets `MOTET_WORKER_KIND=media`, adopts the tenant and recomputes what it serves: `core.media` only. It hibernates to `media-{seat_id}`.

The `device_broker` role is a tenant's device broker seat (ADR-0183): the worker runtime and markers serving only `core.device`, a lease like a worker's (the only lease that resolves the tenant's `device_broker:key`), its seat id as its Taskiq worker id. The Valkey gateway maps its lease to the `worker` rule role. On Firecracker it runs the bundle role's disk (`rootfs-bundle.ext4`, `disk_of` in the host table: one bake and one published base disk for both) without a packages drive, with one `device_broker` golden per host that names no tenant. A start (`shelf=device_broker`, `instance_key` = the seat id) carries `worker_kind=device_broker`, `assigned_tenant_id` and `device_relays` (the host's `MOTET_FC_GUEST_DEVICE_RELAYS`) in the wake payload; the guest (`motet/core/seat/device_broker.py`) sets the kind and relays, adopts the tenant and serves `core.device` only, starts the broker on the listen loop and stops it before the snapshot. Its egress reaches its identity endpoints, DNS and each relay's broker port, no internet and no fabric; no other role reaches a relay's broker port. It hibernates to `device_broker-{seat_id}` ([seat-orchestration.md](./seat-orchestration.md), The device broker seat).

The `valkey` role is a tenant's own Valkey (ADR-0201 step 5). The host bakes it from the `seat-runtime` guest layer plus valkey-server, its search, JSON and bloom modules and the libraries the image built them against, taken from the pinned valkey-bundle (`VALKEY_BUNDLE_IMAGE` in the host table, held equal to Compose's `MOTET_VALKEY_IMAGE`) into `/opt/valkey` (`rootfs-valkey.ext4`; the seed's glibc 2.39 is the newest the modules need). Its seats follow the pin, not the build: a running or warm `valkey` seat goes stale only when the pin changes (the disk's bake record carries `pinned`, the host's current bake `pinned_valkey`), so a Motet deploy recuts its goldens but leaves running tenant Valkeys alone, and the deploy's roll skips them. It has one golden per class, `valkey.{xsmall,small,medium,large,xlarge}` (`xsmall` is 256 MiB and 1 vCPU, `xlarge` 3 GiB and 4), each cut against a volume of 1, 2, 4, 8 or 16 GB. A tenant's Valkey starts in `small` (512 MiB, `maxmemory` about 295 MiB); `xsmall` leaves an AOF rewrite's fork too little room at its limit, and no organization's first Valkey is started in it (one the map records as `xsmall` keeps that class until it steps up). It grows by class (`tenant_valkeys.check_tenant_valkeys`, the platform job `imf.tenant_valkeys.check`, every 5 minutes): past 80% of its room (its memory against `maxmemory`, or its AOF against half its volume, the room a rewrite needs) it steps up a class at its tenant's next idle moment, when no other seat of the tenant runs, and past 95% at once (`step_up`: put to sleep, then started on the next class's golden with its volume grown, where Valkey reloads its AOF; its clients reconnect within seconds). The map entry names the new class before the sleep, so the wake the gateway asks for while the step-up runs starts the new class too; a start that names no class keeps the class the entry names. A full `xlarge` is an alarm (`tenant_valkey_full`), never a step. One seat per tenant (`valkey_seat_id`, `valkey_` prefix) holds no lease and reads no vault: a start (`shelf=valkey`) names its tenant, its volume (the seat id) and `valkey_password`, which rides the wake payload only and never the identity file or the registry record. On each wake the guest (`motet/core/seat/valkey.py`) steps its clock, mounts the volume at `/data` and, from the golden, starts valkey-server cold on it (AOF `everysec`, no RDB saves, `maxmemory` 60% of the guest with `noeviction`, `requirepass`); a warm wake finds Valkey running and sets a changed password on it. It prints `VALKEY_SERVING` once the AOF is loaded and, on a cold start, every search index has backfilled (up to 120 s, after which it serves anyway and marks `VALKEY_INDEX_BACKFILL_LATE`), and starts Valkey again if it exits. At quiesce it closes every client and syncs, and its marker names `processes=1`, so the host keeps its memory file (`valkey-{volume_id}`) and the next wake resumes Valkey where it was; the idle pass drops that file after `MOTET_VALKEY_MEMORY_TTL_S` (default seven days). Its egress reaches nothing, DNS included, and it is no fabric peer: no seat reaches its slot. The host exposes its port 6379 on the slot uplink for its own gateway and answers a start with it (`service`) and with that gateway's address for the platform's processes (`service.gateway`: the host's link address, the gateway's port and database), which the registry record keeps (`service_host`, `service_port`, `gateway_host`, `gateway_port`, `gateway_db`). A Docker seat backend runs it as a container of the pinned valkey-bundle (`MOTET_VALKEY_IMAGE`) on its volume. A Valkey that exits inside its running seat (a kill for memory, a crash) is started again there from its AOF (`VALKEY_EXITED`, then `VALKEY_RESTARTED`; a restart that fails is tried again after 1, 2, 5, 10 and then every 30 seconds). The answer check (`check_tenant_valkeys_answer`, the platform job `imf.tenant_valkeys.answer`, every 30 seconds) is the second line: it sends each Valkey whose record says it runs one `PING` and waits 2 seconds. A Valkey that does not answer (its gateway cannot connect to it, the wait runs out, or its gateway no longer knows its password because its VM is gone) is noted; one that does not answer the next pass either raises the `tenant_valkey_not_answering` alarm and is restarted (`restart_not_answering`: its seat put to sleep by force, then started in its class; its clients wait for it), at most three Valkeys a pass, so an organization whose Valkey died waits 30 to 60 seconds plus the restart. What the forced sleep does depends on the guest, which gets 15 seconds to quiesce (`SILENT_QUIESCE_WAIT_S`, sent to its host as the hibernate's `quiesce_wait_seconds`) instead of the host's 180: one that answers is hibernated with its memory and resumes where it was, so a Valkey that was only slow loses nothing; one that does not answer is stopped by its host with the volume kept; and a VM already gone leaves its record `stopped` with its host and its shelf key (never discarded), so the start finds the volume. A Valkey whose host does not answer fails its restart and is an error of the pass. A tenant's encryption key is read from the stored record while its Valkey sleeps or has no seat record, so the start that brings a Valkey back can open its sealed volume. The idle pass never releases it with the tenant's seats; on a stack whose tenant Valkeys sleep it hibernates on its own.

**A tenant Valkey sleeps** when its tenant is quiet (`motet/core/distributed/tenant_valkey_sleep.py`, on with `MOTET_TENANT_VALKEY_SLEEP`, which the deployer writes as `1` on a Firecracker stack unless its env says `0`; off by default in local Compose). The idle sweep, for a tenant with no seat running, whatever its idle TTL (a tenant whose TTL is "never" included: its seats can be down for another reason, released by hand or by a deploy, or never started), puts its Valkey to sleep (`maybe_sleep`) when it runs, the tenant has no hold, no seat of the tenant is starting, its gateway's activity key `motet:tenant_valkey_front:{T}` has expired (no client used it for `MOTET_TENANT_VALKEY_SLEEP_GRACE_SECONDS`, 300 s by default, and it was not woken in that time: a wake writes the key itself, `mark_in_use`, before the Valkey starts), the streams the ingest drains from it are empty, no artifact waits in its reindex queue (`{T}:artifacts:reindex`), and its event handlers hold no work (its event stream is empty and no handler has a batch queued for its window, in flight, a retry not yet due or one held while its seat wakes: the handler pass skips a sleeping tenant, so that work would wait for the next wake). A Valkey just woken for a seat start is kept up by those two checks until the seat is ready and at the gateway: the gateway writes the activity key only for what its clients do, on a flush every few seconds, so without them a sweep in that gap put the Valkey back to sleep under the start that woke it, and the seat failed waiting for it (dev-ovh, 2026-11-19). An event written while it sleeps wakes it, since whoever writes it logs in to wake. A listener does not keep it awake: a platform connection that only subscribes (the API's event hub, while browser tabs hold event streams open) is parked at the gateway when the Valkey sleeps and subscribed again on its wake, before anyone publishes ([seat-access.md](./seat-access.md), The front). On a Firecracker host the host agent first asks the tenant's gateway to quiesce it, and on Docker seats the platform's Docker backend does, over the gateway's control socket in a volume they share (`MOTET_LIFECYCLE_DOCKER_VALKEY_CONTROL_SOCKET`; its sleep stops the container and marks the hand-off asleep, its wake is `docker start`). A Docker tenant Valkey's start answers the gateway the platform reaches it through (`MOTET_LIFECYCLE_DOCKER_VALKEY_GATEWAY_URL`, local Compose's `valkey-gateway`) as `service.gateway`, so fleet traffic is held there while the container is stopped; without it the platform reaches each container directly and its tenant Valkeys never sleep ([seat-access.md](./seat-access.md), The front); a gateway whose clients still use it answers `front_busy` and the Valkey stays up (`outcome: busy`), while a step-up's sleep is forced. A sleeping Valkey's hand-off says asleep. A client that needs it waits at the gateway, which pushes the tenant onto `motet:tenant_valkey_wakes`; a thread on every platform worker pops each request and starts the Valkey again at its class (`wake`, which restores its memory file, or its volume cold once the file is dropped), and the gateway lets the waiters on when the hand-off says awake. **A login wakes a tenant's Valkey only inside that tenant's own work.** A platform process logs in to tenant `T` as `fleet:<T>` (a login that wakes) only when the context is `T`'s work, `waking(T)` (`wakes_for`); anywhere else it logs in as `fleet-nowake:<T>`, which a sleeping Valkey answers `ASLEEP`, is passed over and never woken, and whose reads never count as use. Each piece of tenant work names its tenants: an API request its principal's tenant, and a platform admin's change (any method but GET, HEAD and OPTIONS) also the tenant it names in a tenant route's path (`/api/v1/tenants/{T}/...`) or in `tenant_id` in the query (`request_named_tenant` in `interfaces/http.py`, the one place a request's tenants are named; a read of another tenant wakes no one, and the `api.platform_action` row is written as its tenant's work); a command its envelope's tenant, and a command of the platform's own (envelope tenant `platform`) the tenants its data names (`tenant_id`, `tenant_ids`, `targeting.tenant_ids`: ensure acme's seat, propagate a bundle to acme), so one that names none (a shared publish) wakes no one, and a tenant's command never wakes another tenant whatever its data names; a schedule's fire its schedule's tenant; a preview relay request the preview's tenant (`PreviewStore`); a device's connection its tenant (the registry's token check and last-connected stamp, the presence writes); a migration catch-up and an at-wake migration their tenant; a stack's migration run every awake tenant (sleeping ones are recorded, not woken), and an operator's run the tenants it names. Work for one tenant started inside another's replaces the scope rather than adding to it. So every pass over other tenants, whoever runs it (the ingest, the idle sweep, the step-up check, the roster publisher, the platform jobs, a publish's fleet listing and registry reads), keeps them asleep without marking anything, and a tenant the asleep set missed is still reached with a login that does not wake. A pass over tenants (`for_each_tenant`, `awake_only`, the per-Valkey pipelines, the projections' revision reads) leaves out the sleeping tenants whose work it is not (`asleep_not_woken`). A waking connection pool, opened in `T`'s work, is used only in `T`'s work (`usable_here`): the commands sent to every instance (`SCRIPT LOAD`, `FT._LIST`, a pattern subscription) and the platform's health check never reach another tenant's (reconnecting one after a gateway restart would wake that tenant), and a tenant Valkey answering `ASLEEP` to the health check is up. A read across every tenant inside tenant work (an admin listing across every tenant) runs in `sweeping()`, which turns waking off for its span. Platform work that must reach a sleeping tenant on purpose says so, names why (`wake_cause`) and wakes it directly: `wake_if_asleep` (a schedule's fire, a purge, `operator`'s boot), `wake_asleep` (an operator's migration run), or `held_awake`, which holds the tenants from the idle sweep, wakes them and sleeps them again when its block ends (the installed-bundles check, the operator MCP publish's test tenants). A write to a sleeping tenant's bundle registry writes the record and skips its Valkey projection (`ASLEEP`, logged at info), which the catalog pass brings up to date after the wake; a read of a sleeping publisher's package versions in other work (a publish's namespace and server id checks, the package listing, the MCP gallery) is answered from the record (`bundle_record.packages`), so it neither wakes the publisher nor leaves it out; a shared publish skips sleeping tenants, whose next seat start installs it (`ensure_shared_installs`). **Platform upkeep that writes into every tenant wakes none, from any process.** The copies of platform data each tenant holds (`tenancy/platform_copies.py`: the preview relay's announcement, the platform's workflows, the discovery blob) are written in `sweeping()` whoever writes them, even inside one tenant's work (a tenant's command that publishes a workflow to every tenant): the preview relay announces itself at each start. The tenants in the asleep set are left out and one that answers `ASLEEP` is skipped (`skipped_tenant`), so the gateway, not the set, decides and a set that is wrong or unread wakes no one; the catalog pass's `reconcile_copies` brings a woken tenant's copies up to date within 15 s. **A daily platform job keeps a minimum gap** (`platform_job(min_gap_seconds=...)`, the last finished run's start in `motet:platform_job:last_run:{job}`): the scheduler fires every interval job once when it starts, so without it each deploy would rerun it. The bundle reaudit (`imf.bundles.reaudit`) keeps its interval less 5 minutes; a firing too soon, or one whose last run cannot be read, is skipped. The reaudit wakes no one: it reads each publisher's package versions and images from the bundle record and writes its audit through it ([bundles.md](./bundles.md), Scheduled re-audit). **Every wake is logged with its cause** (`wake_cause`; the capped stream `motet:tenant_valkey_wake_log`, about 5,000 entries, `wakes_since`): `wake_request` (the wake listener: a gateway holding a waking login, or a seat start), `base_check`, `bundle_rebuild`, `operator_mcp`, `migration_catch_up`, `schedule`, `data_migrations` (an operator's run for named tenants), `tenant_purge`, `operator_boot`, `latency_bench`, `unnamed` otherwise; a log that cannot be written does not fail the wake. One wake can be timed from the platform's log: `tenant_valkey_wake_requested` when a seat start asks for it, `tenant_valkey_wake_taken` when a platform worker's listener begins it (with `running`, how many that worker has under way, of `max_workers`), `tenant_valkey_seat_ensured` with the wait for the seat's lock and the backend's start (`lock_wait_ms`, `start_ms`), `tenant_valkey_provisioned` with each step's time in order (`steps_ms`: the password, the start, the fence, a restart when the copy was stale, the awake mark and the migration catch-up), and `tenant_valkey_woken` with the whole. A seat start asks for the wake before it reads the tenant's own Valkey, and reads the tenant's domain record with the portal-aware client (`seats/tenant.py` `_tenant_domain`), so the wait for the wake is not the platform worker's event loop's and the other starts on that member go on. Every seat start reads the domain there: a tenant's worker seat (`ensure_tenant_seat`, which then makes its shared-bundles check portal-aware too), a bundle seat, the media and device seats, and a released seat started again. The domain read is the first read of the tenant's Valkey and was measured as the one that mattered: on a blocking client it held the loop about 0.4 s for each tenant of a burst, so starts began one after another. A seat's start, release, retire or roll then lists its own tenant's workers and the platform's, not the fleet's, and publishes that tenant's roster alone (`current/workers-redis.md`): with the fleet's listing and a full publish in each worker seat start, a burst of 30 listed and rewrote every awake tenant 30 times over on the platform workers' loops (measured on dev-ovh on 2026-11-18: the slowest of 30 replies went from about 8 to 9 s to under 6 s). A new seat's id is checked against the seat registry's record of it, so no part of a start reads the whole fleet. A deploy reads it ([hosting-edge.md](./hosting-edge.md), Deploy phases: the deploy window). A tenant whose Valkey sleeps is skipped by the idle sweep and the step-up check, and the ingest's housekeeping passes over it. A pass with its own list of tenants (the bundle name index, transcript retention, the fleet's worker listing, the roster publisher) drops the tenants in the asleep set (`awake_only`) and takes an `ASLEEP` answer from one that fell asleep since as a skip, logged `tenant_pass_skipped_asleep` at info (`skipped_tenant`), never as its failure; the first pass after the tenant wakes does its work. The bundle name index and the installed MCP servers are written from the tenant's own installs (`registry_views.installs(own=True)`, `installs_for(required=...)`), never from a read that left its registry out: a tenant in the asleep set that is still falling asleep (its Valkey still answering) reads `ASLEEP` and is skipped, so the memory file its sleep keeps never holds an index or MCP projection with only the platform's shared installs (its wake would register only the shared installs' MCP tools until the next full pass). **A stored-data migration run wakes no sleeping tenant.** A run over every tenant (a deploy's) reads which tenants sleep once under its lock (`asleep_strict`: the asleep set and the Valkey seats' records, a tenant either names counting as asleep, either unread failing the run), runs each migration that reaches tenant Valkeys (`reaches_tenant_valkeys`, the default) and the search index check over the awake tenants and the platform's own (`ctx.tenants` names them, and `leaving_asleep` keeps the sleeping ones out of every pass over tenants, `for_each_tenant` and the scans built on it), records the migration for the stack and gives each sleeping tenant a pending row for it (`catalog.data_migration_pending`); the index check is pending for a sleeping tenant only when the code's index schema fingerprint changed since the last run (the record's `search_index_schema` row). A dry run over every tenant (`plan`) reaches the same tenants, records nothing and names the sleeping ones it did not look at; a plan or an apply for named tenants wakes those that sleep. A migration of platform data only runs over every tenant. The run ends by writing the stack's migration generation (`motet:data_migrations:generation`, a hash of the applied ids and the index fingerprint) and stamping it on each awake tenant Valkey with no pending row (`{T}:tenant_valkey:migrations`); a stamp is only a hint for a waking tenant, so one that fails (a host gateway still on the previous build refuses the key) is logged and the run still succeeds. The generation itself is written either way (a run that cannot write it fails), and a rerun that leaves sleeping tenants pending salts it, so a tenant whose stamp equals the stack's generation has nothing pending. A run an operator limits to named tenants wakes those that sleep and records nothing. **A tenant that slept through a run is caught up later.** The platform job `imf.tenant_valkeys.migrate_asleep` (every minute, under its job lock; `motet/core/data_migrations/catch_up.py`) takes the stack's migration lock when no run holds it (`try_locked`; a run that starts meanwhile waits for the pass, and a pass that finds a run does nothing), then picks up to K tenants with pending rows, asleep or woken by use since, least recently tried first (`motet:data_migrations:catch_up_tried`, a sorted set by time), and catches them up side by side. K is `MOTET_TENANT_VALKEY_MIGRATE_BATCH` (8): each is a resident Valkey for its span, and the pass reads no host-memory signal. Each tenant's catch-up (`catch_up_tenant`) takes its migration lease `lock:platform:tenant_migrate:{T}` (a second migrator skips the tenant; a lost platform member's is dropped by the others' sweep within seconds), runs as the tenant's work (`waking()`), wakes its Valkey if its record says it sleeps, runs its pending migrations in registry order over that tenant only through the run's own per-migration path (`run_checked`), then the index check when it is pending, and clears each row as it succeeds. It reaches that tenant's Valkey and the platform's and no other tenant's (`plane_router.covering`: the passes over tenants and the index listing a migration makes name this tenant alone), so tenants caught up side by side, one going back to sleep while another is read, cannot fail each other. Why a tenant's last catch-up failed is kept in `motet:data_migrations:catch_up_failed` until one succeeds. With nothing left it stamps the stack's generation on the tenant. A tenant that slept goes back to sleep at once (`sleep_now`: no sleep grace, since its own catch-up renewed the activity key, but every other check of `maybe_sleep` holds, and a seat of the tenant that started meanwhile keeps it up for the idle sweep); one woken by use (which ran its `at_wake` rows at that wake) is left awake. A tenant that fails keeps the rows of the migration that failed and those after it, logs `tenant_valkey_migration_failed` at error and is tried again on a later pass behind the others; the other tenants go on. A pending id the build's registry does not hold fails the tenant and keeps its row. The pass is off with `MOTET_TENANT_VALKEY_MIGRATE_ASLEEP=0`, held to UTC hours with `MOTET_TENANT_VALKEY_MIGRATE_HOURS` (`1-6`, or `22-4` across midnight; a malformed value stops it, logged at error), and does nothing when tenant Valkeys do not sleep. `python -m motet.core.data_migrations catch-up [--tenant T] [--accept-unreadable ID]` runs the same catch-up now, under the stack's lock (every tenant with pending rows when none is named); `status` lists the pending rows by tenant, and `behind` prints them as one JSON line with whether the pass runs now, at a later hour or never (`pass_state`). A deploy's contract phase waits until no tenant has a pending row ([hosting-edge.md](./hosting-edge.md), Deploy phases). **A tenant woken before the pass reaches it runs its `at_wake` migrations first** (`motet/core/data_migrations/at_wake.py`, `catch_up_at_wake`). Each stored-data migration says how a tenant that slept through it gets it (`catch_up`): `at_wake`, the default (milliseconds a tenant), or `background` (a per-tenant cost a first message would feel: 0005, 0008, 0011, 0015, 0017, 0019 and 0020, which embed, re-embed or rewrite every chunk or vector), which only the pass runs and whose format the runtime reads until it has; an `at_wake` migration never needs a `background` one before it. The search index check is `at_wake`. So is an emergency key rotation's re-key step (`tenant_key_rekey`, recorded for its tenant alone with the tenant's stamp deleted), which runs before every other pending row, so no seat starts on search half moved ([auth-oauth.md](./auth-oauth.md), Organization keys and their rotation). The catch-up runs in two places on the platform, before anything reads the tenant's data: every start of a tenant Valkey (`provision_tenant_valkey`, after the fence: a wake by the gateway's request, a schedule's `wake_if_asleep`, a step-up, on every seat backend, a Firecracker restore or a Docker `docker start` alike), and the restore gate at every start of a tenant's seat (`gate_tenant`). Each compares the tenant's stamp with the stack's generation, carried by a read the start makes anyway: the fence's `MGET` on the platform (fence and generation) and its pipeline on the tenant Valkey (epoch and stamp), and at a seat start the gate's read of the built marker, which becomes one `MGET` of the marker and the stamp, against the generation cached in the process for 5 s (a stamp that differs from the cached value is checked against a fresh read first). Equal: nothing more is read and no lease is taken. Behind (or no stamp): it reads the tenant's pending rows; with none it stamps the generation, with only `background` rows (or ids the build does not hold) it leaves them for the pass and does not stamp, and otherwise it takes the tenant's migration lease, waiting while the pass or another wake holds it (up to `MOTET_TENANT_VALKEY_WAKE_MIGRATE_WAIT_SECONDS`, 120 s), reads the rows again, runs the `at_wake` ones in registry order through the pass's own per-tenant path (`catch_up.run_tenant_pending`), clearing each row, and stamps only when no row at all is left. The pass's own catch-up, which holds the lease and wakes its tenant, runs nothing at that wake (`catching_up`). It fails closed: a migration that fails, a lease not freed in time, or a record or Valkey that cannot be read logs `tenant_valkey_migration_failed` (`at=wake`) at error and raises `TenantWakeMigrationFailed` (`tenant_wake_failed`, retryable), the tenant keeping the rows not run. At a Valkey start the Valkey is put to sleep again first (forced, the tenant back in the asleep set), so its gateway holds the tenant's clients and asks for the wake again; at a seat start the seat does not start, and the command that asked for it answers `tenant_wake_failed`. With sleep off it does nothing: no tenant sleeps through a run, and the gate keeps its one `EXISTS`. Clients the gateway held for the wake are let on when the hand-off says awake, which a start writes before the platform's catch-up runs: a request that was waiting on the wake can reach the tenant's data in the milliseconds the `at_wake` migrations take; a seat never does. **An operator puts it to sleep on demand**: releasing the Valkey seat (`POST /api/v1/seats/{seat_id}/release`, `motet-cli seats release valkey_…`) or a tenant release with `include_valkey` calls `sleep_now` under the tenant's seat lock, with every check but the grace and a bounded wait for undrained entries ([seat-orchestration.md](./seat-orchestration.md), Releasing one seat). **A tenant's plan can keep its Valkey awake**: its domain's `valkey_keep_awake` (platform admin only: the provision API field, `motet-cli tenants domain provision --valkey-keep-awake` or `--valkey-may-sleep`; off by default) means the idle sweep never asks it to sleep (`kept awake by its plan` in the sweep's report). Its seats still start on demand and are released by the idle policy. `operator` is seeded with it on: its boot wakes operator's Valkey if it sleeps, then sets the plan back on when it is off, as it does the grant mode. A seeded product tenant (`MOTET_SEED_TENANT_DOMAINS`) whose Valkey sleeps is left as it is at boot. Every start of a tenant Valkey (`tenant_valkeys.provision_tenant_valkey`: a wake, a step-up, a move) passes a fence (`advance_fence`): it is counted in the Valkey (`{T}:tenant_valkey:epoch`) and then on the platform (`motet:tenant_valkey_fence:{T}`), so every copy pushed later holds the count of the start it was taken after. A start that finds its Valkey's count behind the platform's came up on an older copy (its host was lost, awake or asleep, before a newer copy reached the bucket); it discards the Valkey, starts it again on a blank volume and raises `tenant_valkey_stale_copy`, and the restore gate at the next seat start rebuilds the tenant from its records rather than serve stale rows and rows deleted since. The blank start never looks in the bucket (`fresh_volume`), and the discard leaves the volume's bucket copy and generation where they are (`keep_volume_history`): the new Valkey's first push goes up at the next generation and replaces that copy. Until it does, a wake elsewhere that pulls the old copy is refused by the fence again.

**A platform job and a sleeping tenant: three rules.** (1) **A job works from always-on state**: Postgres, the platform Valkey, S3 and the hosts. The facts it needs about a tenant live there (a tenant's stored domain record, an approval's `seen_at` and `notified_at`). When its work is in the tenant's own Valkey it skips a sleeping tenant (`awake_only`, then `skipped_tenant` for one that fell asleep since; `scan_each_tenant` and an `FT._LIST` over every Valkey pass over such a tenant themselves, and raise its `ASLEEP` only when the work is its own) and the work waits for the wake: memory summaries, conversation-search retention, stream trim, the continuation sweep, the device locators, the artifact reindex queue, approval expiry (`waiting_asleep`) and the approval notice to a device. An unguarded read of a tenant key in a job is a defect. (2) **Work that must happen on time while a tenant sleeps keeps its time on the platform, and the platform wakes the tenant on purpose** inside `waking(T)`: a schedule's fire, keep-awake renewal and the migration catch-up. A job never wakes a tenant to look for work. (3) **Sleep strands nothing.** The check before sleep (`_undrained`) counts every queue a platform job drains from the tenant's Valkey: the ingest's streams, the event stream, event handler work and the artifact reindex queue (`{T}:artifacts:reindex`). A platform write about a sleeping tenant goes to a platform-side place the tenant's data is filled from: an audit row to `platform:audit:events:tenants`, which the ingest folds in.

**A tenant whose Valkey does not answer** (its host is down, its gateway is, its guest died) **holds up no other tenant** (`motet/core/distributed/tenant_valkey_reach.py`). A platform process reads such a tenant in two kinds of work, told apart by the scope that already says whose work wakes a Valkey (`waking`). Work that is the tenant's own is unchanged: it waits on its Valkey and reports its error. In any other work the read fails at once instead of waiting out the client's timeouts and retries (20 s for a dead host, two minutes for a hung guest): `PlaneRouter.url_of` asks the address (the host's gateway) for a TCP connection, waits 2 s at most, and raises `TenantValkeyUnreachable` when it gets none. One verdict serves every tenant behind the address, for 1 s when it answered, half a second when it refused and 10 s when it said nothing. A pass over every tenant then goes on without that tenant (`skipped_tenant`, the same call that passes over a sleeping one), logged `tenant_pass_skipped_unreachable` once a minute for each pass and tenant; `tenant_valkey_unreachable` and `tenant_valkey_reachable_again` mark the change. An error from a tenant whose Valkey does answer is the pass's failure, as any error is.

An unreachable tenant is not a sleeping one: a sleeping tenant runs no worker, an unreachable one may. So **a pass removes nothing because it could not read it** (its roster, ready set, worker rows, device locators and catalog copies stand until a pass reads it again), and **a question about that one tenant fails** (`get_tenant_workers`, `routing_workers` for it, a read or write of named tenants through `pipelined_by_valkey` without `what`): "not read" is never answered as "none". A fleet listing says which tenants it left out (`get_all_workers(unread=...)`). A platform worker's own health check asks no organization's Valkey, so its heartbeat goes on. What waits is that tenant's own upkeep, done by the first pass after its Valkey answers. **Not built:** a guest that hangs while its gateway still takes connections is found only by the first read that waits for it, once in each process (two minutes: 30 s, four tries); the passes after that skip it at once (G562).

**Four records of a sleeping Valkey, one job each.** Whether a tenant Valkey sleeps is its seat record's state (released: `hibernated` with its memory file, `stopped` with only its volume): the truth, which the sleep and every start write and which `valkey_asleep`, `maybe_sleep`, `wake_if_asleep` and the step-up check read. The asleep set `motet:tenant_valkey_asleep` is a hint, the record's copy for passes over every tenant (`for_each_tenant` in a sweep, the pipelines per Valkey, the projections' revision reads) and, with the records, for the stored-data migration runner's list of sleeping tenants (`asleep_strict`, since a set one pass behind would have the run wake a tenant): a sleep adds the tenant before it goes to sleep and takes it out when the sleep does not happen, every start takes it out, and the platform's catalog pass (`imf.catalog.project`, every 15 s) rebuilds it from the Valkey seats' records (`reconcile_asleep_hint`: a tenant left in it while its Valkey runs comes out, a sleeping one left out goes in, logged `tenant_valkey_asleep_hint_repaired`). The rebuild undoes neither a sleep nor a wake in flight: a sleep holds a falling-asleep key `motet:tenant_valkey_parking:{T}` from its mark until its sleep has answered (`parking`, 240 s TTL, longer than a sleep can hold its seat lock), and the rebuild keeps the mark of a tenant whose key is there although its record still reads `running`; and the rebuild writes under `WATCH` of the set and of the records and falling-asleep keys of the tenants it changes, so a start or sleep between its read and its write aborts the write, which it computes again from a fresh read (three tries, then the next pass). It may be one pass behind; a sweep that reaches a sleeping Valkey anyway is answered `ASLEEP` and wakes nothing, and a seat start that finds no mark lets the gateway ask for the wake. The hand-off file is the host's view (`awake`, `asleep` with its password kept, or absent), written by the host agent (on Docker seats, the platform's Docker backend), which the gateway acts on: it serves, holds and asks for a wake, or refuses. The activity key `motet:tenant_valkey_front:{T}` is use, not state: the gateway renews it for each command a waking client (a seat, or a `fleet:<T>` login) sends the Valkey and while such a connection holds a subscription or a reply in flight there (`PING` and `ECHO` do not count, a sweep's connection never does), and `maybe_sleep` waits for it to expire.

**A bundle seat runs one pin and one size class for its life.** Its class is the organization's install choice (`seat_settings.effective_seat_size`, at or above the version's `resources.min_size`; `medium` by default), which `ensure_bundle_seat` names on the start: the host restores that class's golden or the seat's warm snapshot only when it is of that class, and the bundle process gets the class's memory less the runtime's 512 MiB (`roles.bundle_process_memory_mib`, sent as `seat_config.bundle_process_memory_mib`; medium 512, large 1536, xlarge 2560). A start of another class than the seat's record names re-mints it as a new pin does (`remint_bundle_seat_on_new_pin`, reason `class_changed`; on Docker seats the pair is re-minted at the class's limits, [seat-orchestration.md](./seat-orchestration.md)), and an install settings change re-mints a package's running seats and starts them on the new class at once (`deploy._restart_bundle_seats` through `ensure_bundle_seat`; released ones wait for their next start). A `tools` package may run several seats (its install's count, up to `resources.max_seats`); each is its own seat with its own warm snapshot, and every rule here applies to each. A start on the packages disk the seat holds keeps it: a running seat answers `already_running` and reloads the new code in place (a code-only release), a released one restores its warm snapshot. A start on another disk (a dependency release, an install or rollback of a version on another image) re-mints the seat, running or released, as a Docker seat on another image is re-minted (seat-orchestration.md): `start_bundle_seat` compares the disk the seat's registry record names (`fields.bundle_disk`) with the one the start needs and, when they differ, discards the seat on its own host (`remint_bundle_seat`, a `discard_seat`: its compute gone, not hibernated; the warm snapshot its record names forgotten; record and lease removed), fails at once what it was delivered and never finished ("worker lost"; what it was never delivered stays on its stream for the new seat, which keeps the id), removes its roster row so the ensure waits for the new seat, and starts it from the golden on the new disk under a fresh lease; the answer carries `reminted`. The fleet does this on the seat's host before it places the start. The host never answers `already_running` for a running bundle seat bound to another disk than the start names: it refuses with `note=bundle_changed` and the disk it holds in `bundle`, and the platform re-mints the seat the same way, so a missing or wrong record cannot keep the old packages. The guest refuses, in turn, to load a version pinned to another image than its disk (`packages_disk_refusal`, `bundle_sync_packages_disk_mismatch`): it keeps the version it holds and reports the new one failed, so a deploy's converge never counts a seat on the old pin. When its bundle is undeployed every one of its seats is discarded (`discard_bundle_seat`), running or hibernated: its compute stops, its warm snapshot is forgotten, and its registry record and lease are removed.

Roles are named by purpose. The linked roles (`mcp_server`, `workspace`)
are the ones a worker uses over a **link**: the host mints a secret for
each life of the seat, and the seat's start answers it to whoever ensured
the seat. A link has two carriers.

```mermaid
graph LR
    W1[Worker seat] -- "TCP link, one owner" --> WS[Workspace seat]
    W1 -- "stream link, sealed entries" --> GW[Valkey gateway]
    W2[Worker seat] -- "stream link, sealed entries" --> GW
    GW --> V[(Tenant Valkey)]
    MS[MCP server seat: seat runtime, proxy and server] -- "reads its own link's streams" --> GW
```

- **TCP**, for a workspace: one owner (its worker seat) dials the seat
  and moves bytes. `LinkServer` (`motet/core/seat/link.py`, stdlib only)
  first runs the link's proof: TLS 1.3 keyed on the per-life secret as an
  external pre-shared key (`LINK_PROOF`, `tls-psk`), so both ends prove
  they hold it before the owner sends anything and all that follows is
  encrypted (a failed handshake is refused and logged with the role's
  label; the secret never crosses the wire). It then admits one owner at
  a time, reads the first header line within 1 MiB (`bad header`) and at
  quiesce stops admitting and drops every connection, the listening socket
  kept bound across the snapshot so the port is never free in the guest; `WorkspaceLinkServer`
  (`motet/core/seat/workspace_server.py`) implements `dispatch`, what
  follows the header. The owner's end is `workspace_seat_client`
  (`link.open_owner_link`, then `link.encode_header`), which dials only a
  link that names `proof: "tls-psk"`. The seat's serving marker names the
  proof, and the host answers it in `link`
  ([execution-workspaces.md](./execution-workspaces.md)). The link port is
  `SEAT_LINK_PORT` (7788, `MOTET_SEAT_LINK_PORT`); the host keeps its own
  equal constant.
- **Valkey streams**, for an MCP server: any number of the tenant's
  workers write to the instance's streams in the tenant's Valkey, and the
  seat reads them itself, through the gateway, and runs the MCP proxy
  beside the server (`McpStreamLinkServer` in
  `motet/core/seat/mcp_stream_link.py`; the workers' end is
  `motet/core/mcp/stream_link_client.py`; [mcp.md](./mcp.md),
  [seat-orchestration.md](./seat-orchestration.md#mcp-server-seats)). The
  seat has no owner seat, listens on no port, and the host exposes none
  for it. Its runtime (`McpServerLinkServer` in
  `motet/core/seat/mcp_server.py`) gives the golden cycle its listen
  (serve the stream link, then print `MCP_SERVER_SERVING`) and its
  quiesce; the host knows the seat serves by that marker alone.

Both run the same golden cycle (`run_golden_cycle` in
`motet/core/seat/entry.py`), which on every wake sets the guest clock from
the resume's `unix_time` and applies the lifecycle stamps (the tenant log
is on only with them). The `workspace` role (one conversation's `/scratch` on a volume, calls under bubblewrap in the bundle's exec image root) is built on all three sides and accepted on dev: a worker seat's `core.code_shell` mints its conversation workspace, `/scratch` persists across a conversation's calls and across a cold release, and it reaches the internet but not the platform, the host agent, Valkey or the instance metadata service.

Guest table: `motet/core/seat/roles.py` (`SeatRole`: markers, `preload`,
`run`, `vault_access`). Host table: the host agent's
`bake/roles.py`
(`RoleProfile`: image, rootfs name, extraction profile, apt set, golden
alias, warm kind, default size class). Platform table:
`motet/core/distributed/seats/roles.py` (`SeatRoleSpec`: the id prefix,
Manage's label, the shelf a start names, the component, whether the role
is a Taskiq worker, a side seat or started on demand, the fields its
start takes, where a tenant's release takes a side role (`release_order`,
`report_key`), whether its state is a volume, and what its warm snapshot
alias looks like). Whether a release keeps a seat's memory is not a role
fact: the caller says (`keep_memory`) and the seat's host decides whether
it can ([seat-orchestration.md](./seat-orchestration.md)). `tests/unit/seat/test_seat_roles.py` and
`tests/unit/distributed/test_seat_backend_contract.py` keep the three
equal. A seat's id is its `seat_id` (ADR-0153), and it
starts with the role the seat serves: `core_<hex8>` for a worker seat,
`media_`, `bundle_`, `mcp_`, `broker_`, `workspace_`, `valkey_`
(`ROLE_PREFIXES` in `motet/core/workers/worker_utils.py`; the prefix says
the role and nothing else, and Manage shows a worker seat's kind as
**Core**). A worker
seat's id is also its Taskiq `worker_id`; an MCP server seat is addressed
by `(tenant, service_id, instance_key)` and has no `owner`: the workers
that call it share it. Its seat id (`mcp_<hash of tenant and instance key>`)
and its warm snapshot (`mcp-server-{service}-i-<hash of tenant and
instance key>`) both carry the tenant: some instance keys, the discovery
instances', are the same in every tenant. An installed `mcp` bundle
version's server runs on the generic golden of its size class with the
version's own disk ([seat-orchestration.md](./seat-orchestration.md#mcp-server-seats)).

## The seat protocol (Firecracker)

`motet.core.seat.entry.main`: poll `identity.json` → `role.preload()`
→ apply identity → `role.run(identity)`.

The host names the seat (`seat_id`) in every identity and every resume. A
`worker_id` is a worker seat's Taskiq identity, never a seat id. An
identity or resume with no `seat_id` fails the seat before anything is
applied: a restored snapshot would otherwise keep the id it was cut under.

1. **Preload** imports warm and binds nothing: no Redis or broker
   socket, no identity, no secret. The golden is cut here. A worker
   golden also builds its worker context (`warm_worker_unified`) without
   touching Valkey: it registers nothing, declares no stream group and
   starts no coordination thread. The seat does all three after the wake,
   under its own id. An MCP server golden imports the helper that starts a
   server in its root and starts no server: its command and environment
   arrive in a worker's `spawn` after the wake. `entry.main` first stubs Taskiq's admin middleware
   (`motet.core.workers.taskiq_slim`) so `aiohttp` never loads in a seat.
2. **Golden marker**, then block on `resume.json`. The poll (`_poll_json`)
   runs while the host snapshots, so a restore can resume a fetch that was
   in flight at the cut, whose TCP state is gone. Each fetch's timeout
   starts at 20 ms (`POLL_TIMEOUT_MIN_S`) and doubles only on a timeout in
   a row, up to 1 s; any answer, the 404 before the payload is written
   included, drops it back. So a frozen fetch costs a restore 20 ms, not
   a fixed timeout, whatever the bake timing.
3. **Bind on wake**: set the clock from `unix_time`; apply `seat_id`,
   role identity, endpoints (`redis_url`, embedding,
   artifact store), `slots`, the lifecycle stamp
   (`lifecycle_backend`, `lifecycle_shelf`, `lifecycle_snapshot_id`,
   `lifecycle_slot`), and wake-only secrets; re-scope tenant state;
   print the serving marker. Nothing built before the wake keeps the
   golden's endpoints: the worker graph's embedding service (built at the
   golden from identity) is retargeted in place when the wake names another
   embedding endpoint (`WAKE_EMBEDDING prev=… next=…`), so the worker
   context, the discovery store and the commands call the wake's address;
   Valkey clients reconnect from the wake's `redis_url`; the artifact store
   is dropped at every quiesce and rebuilt from the wake's env. A golden pulled by another host, or woken after the platform's
   address changed, therefore calls the endpoints its current host hands it.
   Once a woken worker seat listens it adopts its tenant's discovery
   catalog as published now, on a background thread (`CATALOG_ADOPTED_AFTER_WAKE`):
   a `discovery` notice sent while it was released never reached it.
   An MCP server seat's wake names its service, its version's disk, its
   instance and its stream link (the gateway address under the seat's own
   lease, and its tenant): the seat starts reading its link stream before
   it prints `MCP_SERVER_SERVING`, so a seat that cannot reach its streams
   fails its start instead of leaving a worker's `spawn` unread.
4. **Quiesce** on `hibernate.json`: retire roster rows, stop watchers,
   close every socket (children included; a linked role's golden cycle
   runs `ss -K` on the child's outbound TCP), drop every registered snapshot-unsafe
   singleton (`motet.core.distributed.snapshot_state`; the owning module
   registers its reset, a guard test catches an unregistered one; a holder
   of a Redis client either registers, asks the Redis manager on every
   use (the encrypted payload store, the tenant discovery store and its
   vector retriever), or is replaced on every wake (the worker context's
   `redis` client and `observer_manager`), so nothing presents the
   identity or the lease the snapshot was cut with after a claim or a
   wake), and
   drop them again once the event observer's consumer has closed its
   pub/sub socket (the drop interrupts its message wait and the quiesce
   waits for the close, 1.2 s at most; `OBSERVERS_CLOSED seconds=` or
   `OBSERVERS_CLOSE_TIMEOUT`; a thread that touched Valkey meanwhile
   reopened a client, and `SNAPSHOT_UNSAFE_REDROPPED` names the live
   threads), scrub secrets, print the quiesce marker, block on
   the next wake. The scrub drops the wake secrets from the process env,
   the vault clients and the warm stack config (past assignment validation
   when a typed field refuses None). It raises `WakeSecretsNotScrubbed`,
   naming the fields and never their values, when one is still held. The
   process then fails (`FC_WORKER_FAIL`) before the quiesce marker, and the
   host terminates the seat without a snapshot. The version the seat last
   wrote stays the one the next wake restores. A worker or bundle seat settles its Python heap just
   before its snapshot marker, golden included
   (`motet.core.seat.heap.settle_heap_for_snapshot`, console line
   `HEAP_SETTLED`): one collection, then every tracked object frozen. A
   restored guest faults its memory in page by page, and a full
   collection over an unfrozen heap writes to all of it with every thread
   stopped; frozen, a collection covers only what the process allocated
   after the restore. Each settle unfreezes first, so the frozen set does
   not grow with every hibernate. A collection that holds the process
   0.1 s or longer prints `GC_PAUSE generation=... seconds=...`
   (`MOTET_FC_GC_PAUSE_LOG_S`).
   Then every seat (worker, bundle, MCP server, workspace, golden
   included) prints the marker with its `/proc/meminfo` in MiB
   (`cached_mib=…`). The guests boot with `init_on_free=1`, so pages they
   free are zeros the host leaves out of the version's memory file. With
   `MOTET_FC_DROP_CACHE_AT_QUIESCE=1` a seat also drops its page cache
   before the marker (`sync`, then `1` to `/proc/sys/vm/drop_caches`;
   console `PAGE_CACHE_DROPPED`, or `PAGE_CACHE_DROP_FAILED` and the
   quiesce goes on). It is off by default: a version shrinks by a fifth and
   a cold burst gets faster, but every single wake reads back what the drop
   took out (0.2–1 s on dev, a bundle seat's the most).

A marker is printed on the console and posted to the slot's identity
server (`POST /marker` → `markers.log` in the slot directory); the host
waits on either, because a restored VM's console can wedge. Failure is
read from the console only. Guest side `motet.core.seat.entry._mark`,
host side `vm_support._wait_marker`. The guest's console is a queue a
writer thread drains (observability.md, "The guest's console"); markers
are never dropped from it for the log cap. A golden or quiesce marker
waits up to `MOTET_FC_SNAPSHOT_CONSOLE_WAIT_S` (2 s) for the queue to
empty before it is posted, so a run's console ends with its quiesce
marker rather than printing the lines before it after the restore. The
other markers are posted at once. At exit the process waits up to 5 s for
the queue, so `FC_WORKER_FAIL` reaches the console.

Payloads are served per slot by the host's identity server inside the
seat's network namespace. It answers `identity.json`, `resume.json` and
`hibernate.json` by name and nothing else in the slot's directory, where the
host keeps its own records (`seat.json` holds the link secret and marker
key), since any process in the guest can ask it. An agent that adopts a
running seat starts the slot's server again. `resume.json` is unlinked once
the guest listens. A snapshot holds no established TCP socket and no secret.

## The one-shot wake (no host agent)

A seat with no golden and no host agent (a Docker MCP server seat) is
woken once, at boot, from its environment: `MOTET_SEAT_WAKE` holds
`{"identity": {...}, "resume": {...}}`. `entry._wait_identity` reads it,
takes it out of the process environment, and hands the resume to the
role's loop on the identity (`ONE_SHOT_KEY`); a payload of any other shape
fails the seat (`RuntimeError`) rather than waiting for a host that will
never answer. The linked role then prints no golden marker, polls nothing
and arms no hibernate: it serves this one life, and its release removes
the container.

The wake rides the environment, and the kernel keeps a process's initial
environment in `/proc/<pid>/environ` for its life, so the rule is the
child's uid: an MCP server seat's runtime runs as root and starts the
server (`start_mcp_stdio_in_root`, `motet/core/mcp/proxy/rootfs_stdio.py`)
as the image's own non-root user, or uid and gid 10001 when the image
names root or no user, with no supplementary groups. The child cannot
read the runtime's environment. The wake carries no vault secret: an MCP
server seat has `vault_access="none"`, and the payload's secrets are the
link secret and, in the stream link's gateway address, the seat's lease,
which the Valkey gateway alone accepts. A resume with `exec_root: "image"` and
the image's `image_config` (env as `K=V` strings, `working_dir`, `user`)
starts the server in the seat's own root, which is the server's image;
the seat runtime there is mounted read-only and started through its own
loader.

## Invariants

- One role per seat; a role is looked up, never branched on.
- A golden holds no identity, secret, socket or tenant.
- RAM survives a hibernate; the disk is reset to the recorded base
  image. Roles that write durably after startup need a volume: a role
  with a `VolumeSpec` gets one sparse ext4 per identity (`volume_id` on
  the start), attached and never copied; its warm snapshot records the
  volume and restores only with it, a golden pairs with any; `gc`
  keeps a volume a kept snapshot or a running seat holds and drops an
  unreferenced one after a day (`MOTET_FC_VOLUME_ORPHAN_GRACE_S`).
- A hibernate, and a stop that keeps a volume, have the guest write its
  disks before the VM is ended. Ending a VM is a kill: what the guest
  holds only in its page cache is not on the volume. Both ask for the
  quiesce first, whose sync puts it there; the stop waits for the quiesce
  marker at most its `timeout_seconds` (30 s) and then goes on. The guest
  of a volume role also syncs the moment it sees the request, before the
  rest of the quiesce, so a quiesce that stalls still leaves on the volume
  what was written before the host asked. What is written after that and
  not yet synced is lost when the host gives up waiting. What the guest
  had not written is lost too when its VM exits on its own, and when a
  restarted agent ends a seat it cannot adopt, which it does not ask. A host
  that shuts down, loses power or is lost asks no guest either
  ([firecracker-host.md](./firecracker-host.md), What a host's own failure
  keeps).
- A warm snapshot of a role with no volume is disposable: a host drops
  one cut from another build than its current golden, at the start that
  passes it over or in its collector, with the bucket copy
  ([firecracker-host.md](./firecracker-host.md), Stale warm snapshots),
  and the seat starts from the golden. A workspace's and a tenant
  Valkey's version is never dropped for its build.
- Worker seats of one tenant are interchangeable clones of one snapshot.
- Checkout is one-way: a claimed seat never returns to the blank shelf.
- Every MCP server runs in an MCP server seat of its own and nowhere
  else. The seat holds its own service's credentials, which a calling
  worker sends sealed on the link, and a lease the Valkey gateway alone
  accepts for its own link's streams; it holds no vault key and no
  organization key, and no process stands between a calling worker and
  the seat.
- A worker starts an MCP server seat and the platform stops it: a worker
  asks the control plane for the seat (and for a workspace), never the
  host; the tenant's release, the idle pass's sweep, the roll and a
  conversation's delete end it.
- A hosted bundle seat never calls an MCP server itself: its `mcp.*`
  tool calls run on one of the tenant's worker seats as
  `core.tool_execution`.
- Docker seats do not snapshot. A released worker, side or MCP
  server seat is discarded (a leased seat's lease dies with the release,
  so its next start mints it; an MCP server seat starts cold every time);
  a workspace or tenant Valkey is stopped and keeps its container and
  volume. A stopped seat whose image the role's template no longer runs (a
  deploy happened) is re-minted at wake rather than restarted; running
  seats on an old image are reported as `stale_seat_ids` in the host
  observation and roll at their next release. A seat cloned from a template inherits its
  restart policy (`unless-stopped` on EC2); an MCP server seat has none.
- A bundle seat runs one pin for its life, on either backend: a start on
  another pin re-mints it, running or released; a start on the same pin
  keeps it and it reloads in place.
- The seat registry owns intent; the host's `/shelf` owns observation.
- An organization's running seats hold at most its seat budget of class
  memory; only seats started on demand by a call (MCP server seats,
  workspaces, a package's extra bundle seats) are refused at it, and the
  seats that always run are held under it when they are set
  ([seat-orchestration.md](./seat-orchestration.md#seat-budget)).
- Nothing on the path to a seat's serving marker waits on the control
  plane: the control plane's ensure is what waits on the marker.
- A snapshot of an MCP server seat keeps its server process and its MCP
  session and nothing of Valkey: before the quiesce marker the seat says
  `closed` on its link's state stream, stops its readers, closes every
  Valkey client and drops its gateway address, lease included, from its
  environment. The next life reads again under its own secret and lease.
- Idle is a tenant-level state; a tenant's MCP server seats are released
  with it, after its workers and never while a worker seat stays. An MCP
  server seat also goes on its server's own idle timeout and never holds
  a tenant awake. A released tenant wakes on its next command.
