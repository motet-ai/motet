# Performance targets

The latencies Motet holds on a Firecracker host, the conditions each is
measured under, and the benchmark that checks them. A change that touches
the wake path, routing, MCP, the Valkey gateway or the seat guest runs the
benchmark and puts its table in the PR. A number past its target is a
regression until the PR explains it or moves the target here, with the
new measurement. The benchmark's light run is a go/no-go pass over a
subset of the metrics; it never stands in for the full run that table
comes from.

## Targets

Environment: one Firecracker host, the Valkey gateway in `enforce`, one
tenant with its MCP server seats, and the `hosted-demo` test
bundle (`tests/bundles/hosted-demo`) published for it as a hosted bundle
(`MOTET_BENCH_BUNDLE` names another), its code running in the seat's bundle
process. The bundle metrics hold for a TypeScript bundle too: with
`hosted-demo-ts` (`tests/bundles/hosted-demo-ts`, `runtime: node26`, the same
commands and tool) published and named, the same targets apply, and a
TypeScript bundle that misses them is a regression. A sample is the wall time the platform's invoker waits (dispatch,
the seat's work, the reply); the upcall samples are timed inside the bundle
process and the guest-side wake sample is read from the seat log.
**Target** gates the run; **goal** is where the metric should get to.
Turns include model latency and gate on the median of several runs.
Their MCP tool is a local server, so no third-party API is in the number.
A sample counts only when the work it times succeeded: a command whose
envelope is an error, a tool whose result reports an error (its recorded
outcome, an MCP `isError`, a `status: "error"` result) and a turn whose
stop reason is an error are failed samples, and `turn_bundle_tool` and
`turn_mcp` also fail when the turn never called their tool (the bundle's,
the echo server's) or a tool call in it failed: an MCP call nothing
answers times out at 30 s and the turn still completes, so without the
check it would count as a 36 s sample.

| Metric | Condition | Gate on | Target (s) | Goal (s) |
|---|---|---|---|---|
| `resume_to_listen` | Guest side of an isolated single-worker wake, the memory file it restores from in the host page cache: `RESUME_SEEN` to `LISTEN_GROUPS_READY` | median | 0.30 | 0.25 |
| `resume_to_listen_cold` | The same wake with that memory file dropped from the page cache first (a tenant woken after its file was evicted) | median | 0.40 | 0.30 |
| `wake_single_worker` | `ensure_tenant_seat` with the tenant at one desired worker and that seat stopped, MCP server seats running, the memory file in the page cache | median | 3.0 | 2.5 |
| `wake_single_worker_cold` | The same wake with the memory file dropped from the page cache first; reported, not gated | median | — | — |
| `wake_bootstrap` | `ensure_tenant_seat` with every seat stopped and the tenant's hibernated worker records retired (the first wake after a recut), the tenant's own Valkey awake (woken first, checked with `asleep_now`) | max | 10.0 | 5.0 |
| `wake_bootstrap_valkey_asleep` | The same wake with the tenant's own Valkey put to sleep first (the per-seat release, checked with `asleep_now`): the ensure wakes it beside the seats | max | 12.0 | 6.0 |
| `mcp_call_first_after_bootstrap` | First MCP call on a woken worker: the worker ensures the instance's MCP server seat, restored from the instance's own snapshot with the server running, and opens its stream link (three samples: after the bootstrap wake, then twice after the tenant's MCP server seats are released, the worker kept; each MCP server seat hibernates warm and restores from its own snapshot) | median | 3.0 | 1.5 |
| `mcp_call_first_cold` | The same call when the MCP server seat restores from the service's golden and starts the server first: the first call to an instance, and to each instance after a deploy (whose own snapshots are stale). The bench files each first-call sample by the seat's `wake`; reported, not gated | median | — | — |
| `wake_burst` | Many tenants waking at once: 30 bench tenants (one worker each, released to zero) on every active seat host, all sent `ensure_tenant_seat` together, then a pinned `core.current_time`; a sample is one tenant's time from the burst's start to that reply | max | 25.0 | 10.0 |
| `wake_burst_mcp` | The same tenants with an MCP echo as each one's first reply (`MOTET_BENCH_BURST_MCP=1`): a worker and the MCP server seat it starts per tenant; reported, not gated | max | — | — |
| `tenant_move` | The bench tenant released with its Valkey, moved to another active seat host and read there: from the release to the first read, which wakes the Valkey through that host's gateway. A key or a workspace file written before the move that does not read back fails the run, and so does a full run with no result from this step. Two seat hosts or more (skipped with one); its time is reported, not gated | max | — | — |
| `tenant_move_back` | The same tenant moved back to the bench host: both keys and both lines of the workspace's file, one written before the first move and one on the other host, read back; its time is reported, not gated | max | — | — |
| `builtin_tool` | `core.current_time`, pinned, warm worker seat | median | 0.30 | 0.10 |
| `mcp_call_warm` | `mcp.everything_http_test.echo`, pinned, instance already created | median | 0.40 | 0.20 |
| `tool_list` | `core.tool_list` (about 200 tools), pinned | median | 0.60 | 0.40 |
| `turn_hi_cold` | The first "hi" turn after the section's wakes: the seat's first turn pays the claim and the restore | median | - | - |
| `turn_hi` | Agent turn, fresh conversation, "hi": no tool loop, one model call; the three turns after the cold one | median | 5.0 | 3.0 |
| `turn_time` | Agent turn, fresh conversation, one `current_time` call and a sentence | median | 9.0 | 6.0 |
| `turn_mcp` | Agent turn, fresh conversation, one call to the local echo MCP server and its result | median | 9.0 | 6.0 |
| `release_to_zero` | `release_tenant` for two workers and eight MCP server seats | median | 12.0 | 6.0 |
| `turn_wake_on_demand` | The time turn sent to a tenant released to zero | median | 12.0 | 8.0 |
| `bundle_command_warm` | A hosted bundle's command (`hosted-demo.format_table`), unpinned, to the tenant's awake bundle seat | median | 0.30 | 0.10 |
| `bundle_tool_warm` | `core.tool_execution` of the hosted bundle's tool (`hosted-demo.table_tool`), unpinned, awake bundle seat | median | 0.30 | 0.10 |
| `bundle_upcall_round_trip` | One upcall from the bundle process to the seat's runtime and back (`hosted-demo.upcall_bench` reads `motet.replaying` 50 times, the median), the seat awake | median | 0.01 | 0.002 |
| `bundle_upcall_state_get` | An upcall that reads the bundle's state (`motet.state.get` through the runtime and the Valkey gateway), median of 50 inside the process | median | 0.03 | 0.005 |
| `bundle_wake_warm` | The bundle seat hibernated; one unpinned command wakes it on demand from its warm snapshot and returns | median | 3.0 | 2.5 |
| `bundle_wake_cold` | The same with the warm snapshot dropped: the bundle golden, its packages disk mounted, the bundle process started and the bundle loaded | max | 5.0 | 3.5 |
| `bundle_first_wake_guest` | Guest side of that cold wake: `RESUME_SEEN` to `BUNDLE_SEAT_LOADED` (the packages disk mounted, the process started under bubblewrap, the bundle imported and described, its commands registered) | max | 3.0 | 2.0 |
| `turn_bundle_tool` | Agent turn, fresh conversation, one call to the hosted bundle's tool and its result | median | 9.0 | 6.0 |
| `workspace_first_call` | A fresh conversation's first `core.code_shell`: mints its conversation workspace from the `code` stack's golden with a new volume | max | 6.0 | 3.0 |
| `workspace_call_warm` | The same conversation's next calls to its awake workspace seat | median | 0.60 | 0.30 |
| `workspace_call_after_release` | A cold release of that workspace, then its next call: the seat restores with its volume and `/scratch` intact | max | 6.0 | 3.0 |
| `workspace_fresh` | A fresh workspace's call, as its owning worker seat lives it: `core.ensure_workspace_seat` with a `call_id` on the `code` stack (a blank volume, the stack's golden), one `echo` over the seat's link, and `core.discard_workspace_seat` started (the call does not wait for the stop; the bench waits after it, reports that as `discard_s` and fails on a record left behind) | median | 1.0 | 0.5 |
| `workspace_fresh_round_trip` | Of that ensure: its wall time less the host's start (dispatch to the platform worker, the seat lock, the registry); reported, not gated | median | — | — |
| `workspace_fresh_volume` | Of that ensure: the host making the blank volume from the role's template, never looked for in the bucket (`timings.volume_s`); reported, not gated | median | — | — |
| `workspace_fresh_restore` | Of that ensure: the rest of the host's start (slot, rootfs copy, spawn, restore, listen; `start_s` in the sample's host steps is the whole start on the host); reported, not gated | median | — | — |
| `workspace_fresh_burst` | 10 fresh calls sent at once in one tenant: each call's time from the burst's start to its discard being sent; reported, not gated | max | — | — |
| `workspace_process_start` | A managed process's start in an awake fresh workspace on the `code` stack: the link's `process` request starting `python3 -m http.server` with `ready_port`, from the request to its answer once the port accepts a connection; reported, not gated until a target is set | median | — | — |
| `device_call_warm` | `core.device_file_read` on a device behind the relay, unpinned, through the tenant's awake device broker seat (platform to broker seat, relay, device and back) | median | 0.30 | 0.15 |
| `device_wake_warm` | The device broker seat hibernated; one unpinned `core.device_file_read` wakes it from its warm snapshot, the broker dials the relay, the device links and describes itself, then the call runs | median | 3.0 | 1.5 |
| `device_wake_cold` | The same with the warm snapshot dropped: the host restores the device broker golden | max | 5.0 | 2.5 |
| `dead_seat_routing` | A seat hard-stopped without retiring, until the platform's routing drops it (hosts observed every 3 s) | max | 4.0 | 2.0 |
| `dead_seat_roster` | The same stop, until the tenant roster seats route from drops it (the observation that misses it publishes the roster) | max | 9.0 | 6.0 |

A metric with no target is reported, not gated, until it is measured.

## Conditions that change the numbers

- **Isolated vs burst.** A wake that restores only a worker measures the
  worker path. A wake with every seat of the host stopped, and the first
  MCP call after it (which starts the server's seat), are their own
  metrics.
- **First after a recut.** A recut replaces the goldens, so the next wake
  has no tenant snapshot, and the first call to each MCP server starts its
  seat from the service's golden (`mcp_call_first_cold`). Later wakes
  restore warm snapshots and skip that. Hard stops keep the snapshots; the
  benchmark retires the tenant's hibernated worker records to reproduce
  the first wake.
- **The tenant's own Valkey.** On a stack whose tenant Valkeys sleep, a
  quiet tenant's Valkey sleeps after the idle sweep's grace (300 s with
  nothing running), so a wake measured after a quiet spell also wakes it.
  The bench sets it before the bootstrap wake rather than inheriting it:
  `wake_bootstrap` with it awake (woken first if it slept, checked with
  `asleep_now`), `wake_bootstrap_valkey_asleep` with it put to sleep first
  through the per-seat release (`POST /api/v1/seats/{seat_id}/release`'s
  path, checked the same way). A Valkey's own wake took 1.1 s warm and
  1.8 s cold from its volume on dev-ovh (2026-11-04); the ensure asks for
  it beside the seat, so it should add at most that. Its target is
  `wake_bootstrap`'s plus that wake, rounded up (12 s; goal 6 s), and is
  set from those numbers. Its first run on dev-ovh (2026-11-06) took
  3.69 s beside `wake_bootstrap`'s 4.39 s: the Valkey's wake overlaps
  the seats' and adds nothing visible. **First wake after a
  deploy with the Valkey asleep** is a third condition, which the bench
  does not reproduce (it needs a deploy): a Valkey asleep since before the
  deploy's contract step, its snapshot older than the recut goldens and
  the new guest, took 35.4 s for the same bootstrap that day, and is
  being looked into. Right after a release `sleep_now` answers
  `undrained` for about 30 s before the sleep succeeds. After the fresh
  bootstrap's hard stops the release also refuses while a stopped seat's
  record still reads running: a host reconcile retires it only once the
  record is past the registry's 120 s grace, and the scheduled reconcile
  runs every two minutes, so the wait ran from 87 s to past three minutes
  on dev-ovh (2026-11-06). The bench therefore waits for that precondition
  itself (up to 240 s, running the host's reconcile once a record is past
  the grace) before it asks for the sleep, which then waits up to two
  minutes for the drain. A sleep still refused is a failed sample, and the
  bench wakes the tenant again, untimed, before the next one; any other
  step that fails and may leave the tenant without a worker does the
  same. The woken worker starts an MCP server's seat at the first call to
  it, so the turns after it are answered. The asleep bootstrap runs after the first MCP calls and warm tool
  samples, which are pinned to the awake bootstrap's seat. The bundle, device broker and
  workspace wakes release their seat through the same per-seat release
  first, so they do not depend on what an earlier section left.
- **Seats per tenant.** A tenant with two desired workers wakes both in
  parallel, which slows each; the isolated wake sets the tenant to one
  worker for its runs. Release time grows with the MCP server seats it
  lets go.
- **Installed bundles.** A worker seat's claim syncs every bundle its
  tenant has installed (`bundle_sync_complete reason=claim` in the seat
  log; `bundle_catchup` in `worker_claimed_for_tenant`'s `step_seconds`),
  so the isolated wake grows with the bench tenant's installs. It fetches
  and loads only the `app` bundles' packages: `tools`, `mcp` and `skills`
  bundles register from the catalog read with the install (`source:
  catalog`, about 0.004 s each), and a skills bundle's files are fetched
  the first time a skill's files are read, not at the claim. On dev-ovh
  (2026-11-04, acme's 21 installs: 5 app, 5 mcp, 2 skills, 9 tools) the
  claim's sync took 0.97 s when it fetched all 21 packages and 0.44 s
  after: the five app packages' fetch (0.18 s, one batch, largest first,
  six in flight on the portal's pooled client, `bundle_packages_prefetched`)
  and their loads (0.14 s) are most of what is left, and
  `wake_single_worker` went from 2.94 / 3.06 s to 2.69 / 2.56 s. The API
  serves a package it served lately from memory rather than the artifact
  store. A fresh connection from a just-restored guest costs 0.05 to
  0.35 s, so the batch rides the connection the claim's tenant key
  resolve opened plus a few more.
- **Page cache.** A hot host serves memory files from the page cache; a
  cold one faults a restored guest's memory in from the volume as it
  touches it. The isolated worker wake is measured both ways: with the
  memory file it restores from read into the page cache first
  (`resume_to_listen`, `wake_single_worker`) and dropped from it first
  (`resume_to_listen_cold`, gated; `wake_single_worker_cold`, reported).
  The burst is cold by design: before it, every active seat host drops
  the bench tenants' versions from its page cache (`POST /shelf/drop-cache`;
  a host that does not answer fails the run). Every other metric runs on
  whatever the steps before it left in the cache.
- **Collector pauses.** A worker or bundle seat's heap is frozen at its
  snapshot, so its wake should show no `GC_PAUSE` line on the console.
  One that appears inside a wake is time every thread of the seat stood
  still. A bundle seat's bundle process settles its own heap on the
  `quiesce` request before the session closes.
- **Console output.** A seat's stdout goes through journald to its
  serial console (`StandardOutput=journal+console`), which drains about
  87 KB/s on dev-ovh (4 KiB, then about 46 ms). Past that the guest
  process blocks in its write while holding structlog's print lock, so
  every thread that logs waits, whatever it is doing. A wake path does
  not log per item in bulk work: the MCP watcher's catch-up after a claim
  logs one line per service, not one per tool, so the claim's completion
  (`claim_s`) does not wait behind the console.
- **The bundle process.** A hosted bundle's command pays the session round
  trip on top of the queue (`bundle_command_warm`), and each helper call
  inside its code pays one upcall (`bundle_upcall_round_trip`). A cold
  bundle wake starts the process and imports the bundle
  (`bundle_first_wake_guest`); a warm wake reconnects the process that the
  snapshot holds. The seat log's `BUNDLE_SEAT_LOADED` line carries the
  runtime's and the process's resident sets.
- **Many tenants at once.** `wake_burst` wakes every bench tenant
  (`MOTET_BENCH_BURST`, default 30, one worker seat each, each
  released with a current snapshot: the setup wakes and releases again a
  tenant whose snapshot a host reports stale after a recut, which would
  otherwise restore the blank golden, 12-13 s instead of 4-5 s on dev-ovh) at
  the same moment, with every seat host active (the only condition not
  on one host). The platform's wake lane takes them all (128 slots), so
  the time is the hosts': the bench evicts the tenants' memory files from
  the main host's page cache first (a seat host's are evicted there by
  hand), so each restore reads its whole file (about 330 MiB for a worker
  seat) from the host's volume, and the restores share its throughput. A
  Firecracker stack's volume is provisioned at 500 MiB/s (the deployer's
  default); at gp3's baseline 125 MiB/s the same burst took three times as
  long. Each host admits starts against its memory caps (a worker seat
  commits its 2 GiB class against 2.5 x RAM): a burst larger than the
  hosts can hold fails its samples (`no_capacity`) rather than queueing.
  The setup provisions a bench tenant that has no Valkey of its own yet
  and leaves one whose Valkey sleeps asleep (it is provisioned).
  `latency_bench.py burst --valkeys-asleep` puts every bench tenant's
  Valkey to sleep first (`release_tenant` with its Valkey, no sleep grace)
  instead of expecting them asleep, and `latency_bench.py sleep --count N`
  does the same on its own; a Valkey that stays up is named with the
  reason. A 100-tenant burst holds connections to every tenant's Valkey,
  past Docker's default soft limit of 1024 open files, so the fleet
  processes that reach tenants (the API, both platform workers, the
  scheduler and the device and preview relays) run with
  `nofile=65536:65536` in the stack's Compose file, the limit the Valkey
  gateway's unit sets; the bench also raises its own open-files limit to
  the hard limit.
  `wake_burst_mcp` (`MOTET_BENCH_BURST_MCP=1`) runs the same tenants
  again with an MCP echo as the first reply, so the MCP server seat the
  woken worker ensures and the stream link it opens are on every tenant's
  path (two restores per tenant, their memory files evicted). Its setup
  makes one MCP call per tenant before the release, so an MCP server seat
  starts from its own snapshot when the release kept one, else from the
  service's golden. It is reported until it has a measured baseline.
- **Model latency.** Turns move by a few seconds between runs with the
  provider; compare medians, not single turns.
- **Shelf pushes.** With a runtime S3 prefix, a hibernate's version is
  pushed to the bucket after the release. While a seat starts or a
  hibernate writes memory, the push yields the disk (its commands are
  stopped and continued after), so neither the release nor a wake right
  after it is slowed by the upload; `/shelf`
  reports the seconds it yielded (`shelf_sync.yielded_to_starts_s`).
  What goes to the bucket is sealed under the seat's shelf key: a push
  adds the seal of the compressed file (about 80 ms for a 90 MB memory
  file, on a push thread after the release), and a pull that brings a
  version from the bucket opens it inside the same pipeline as its
  decompress, with no staged plaintext (no slower than the plaintext pull
  in a local measurement). A start from a version on the host's own shelf
  does no sealing work. Every start of a tenant's seat unwraps its shelf
  key on the platform (microseconds, the tenant KEK cached) and reads the
  seat's record; the first start of a workspace or tenant Valkey that no
  record holds a key for also reads its volume's manifest from the bucket.

## Running the benchmark

The benchmark runs on a Firecracker host from the host tooling, which the
published snapshot does not include.

## Memory per tenant

Memory per awake tenant decides how many tenants a seat host carries. It
has no target yet. It is taken on the host from the host side of each
seat VM: the proportional set size (PSS) of its Firecracker process. PSS
is used rather than the resident set because seats restored from the same
memory file share that file's page cache, and only PSS adds up to the
host's memory. A seat is matched to its tenant and role through the seat
record the host agent keeps for each slot. Each seat is read several times
and its median is kept. A tenant's figure is the sum over the seats it has
running on that host. The per-role figure is the median and the maximum
over the seats of that role. A comparison is the same reading taken again
on the same host with the same tenants awake, compared per role and per
tenant. Guest-side figures come only from lines the seat already prints
on its console: the seat runtime's and the bundle process's resident sets
when a bundle seat loads its bundle, the objects frozen at the last
snapshot, and garbage-collection pauses of 0.1 s or more.

## Many tenants at once

The latency targets time one request at a time. The scale bench measures
the platform under many tenants: a set of bench tenants of which a stated
share is awake and loaded (a pinned tool call every few seconds each, and
agent turns when asked) while the rest sleep with their Valkeys asleep.
It reports the wake of the awake ones together, the load's reply times,
each periodic platform job's longest pass (from its pass lines and
summaries), the platform members' loop lag and memory, the audit ingest's
oldest unwritten entry and its passes, the platform role streams' unread
and unacknowledged entries, a sample of worker seats' loops
(`core.loop_sample`), the open files and memory of every fleet process,
and each awake tenant's seats' proportional memory on the host.

Its capacity test loads one tenant at one, two and four workers with
steps of simultaneous turns until the median reply passes twice the first
step's, and samples every worker seat's loop, CPU and memory at each
step, so the step where a worker runs out shows whether processor or
memory went first.

## Scale targets

Environment: two Firecracker hosts (a main host and a seat host, 48
cores and 125 GiB each), the stack's bench tenants (`wb-*`, one worker
each) for the scale runs, the bench tenant for the capacity test, and a
small model for turns. A scale run's targets apply at the awake count they
name or more; a capacity target applies to the capacity test. A target
with no limit is reported, not gated. The report names how many targets
it judged; a run at a smaller point judges none.

| Target | Condition | Run | Gate | Limit |
|---|---|---|---|---|
| `job.imf.audit.ingest.worst_s` | Longest audit ingest pass (every 2 s) while the tenants are awake and loaded | 100 awake | max | 3.0 |
| `job.imf.seats.observe.worst_s` | Longest seat observer pass (every 3 s) | 100 awake | max | 4.5 |
| `job.imf.events.match.worst_s` | Longest event matching pass (every 2 s) | 100 awake | max | 2.0 |
| `job.imf.seats.reconcile.worst_s` | Longest seat reconcile pass (every 120 s) | 100 awake | max | 60.0 |
| `scale_wake.worst_s` | The awake tenants woken together (memory files left in the page cache), each one's time from the start to its first reply | 100 awake | max | 25.0 |
| `scale_wake_300.worst_s` | The same with 300 tenants; reported, not gated | 300 awake | max | — |
| `memory.per_awake_tenant_mib` | Proportional memory of an awake tenant's seats on the main host (its worker and its Valkey), the median over the tenants there | 100 awake | max | 512.0 |
| `host.awake_tenants` | Awake tenants running on the main host with no refusal | 100 awake | min | 50.0 |
| `scale_tool.median_s` | A pinned `core.current_time` from the platform under the load | 100 awake | max | 0.3 |
| `capacity.1_workers.per_s` | Short `no_tools` turns a second one worker answers at its best step before its median reply passes twice its first step's | capacity | min | 1.5 |

**What these targets accept.** At 100 awake tenants the audit ingest and
the seat observer may run back to back (their limits are one and a half
times their intervals): audit rows and the pages that show them can lag
one extra 2 s pass, and a dead seat can leave routing one observer pass
(3 s) later. A tenant's seats may grow by about a fifth before the memory
target fails. Short turns are planned at about 2 a second per worker, the
capacity test's figure; in a burst one worker served about 7.4 (dev-ovh,
2026-12-03). One tenant alone at 4 workers levels off at about 22 a
second, where its own Valkey VM is at a full core (G425). A tenant's
worker count is set by hand and does not follow load (G424).

**Not built:** a stack with 300 bench tenants, so the 300-tenant wake is
not measured (G387); until then only the 100-tenant point is gated.

Planning figures from the same runs: an awake tenant's seats hold about
0.4 GiB and 0.08 cores under this load, two seat slots each. A host has
1023 seat slots (`MOTET_FC_HOST_MAX_SLOT`, less the golden slots), so on a
125 GiB, 48-core host memory runs out first, at about 280 awake tenants
with one worker each, fewer with MCP server seats or workspaces. Measured:
50 awake tenants a host with no refusal. **Not built:** a run with more
than 127 awake tenants on one host, so a host's cost per seat past about
250 seats is not known (G365). The Valkey gateway holds about 28 open files per awake tenant
on its host.

