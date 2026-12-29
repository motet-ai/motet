# Seat registry

The seat registry (intent), the host observation (what each host runs),
leases, and the operator surface over both, across one or more hosts.
Roles are in [seats.md](./seats.md); the host agent the registry is
reconciled against is in [firecracker-host.md](./firecracker-host.md).

## Registry and leases

Redis, family `motet:seats` (`product_key`), behind `SeatRegistryStore`
(`RedisSeatStore`, `MemorySeatStore`). A seat id starts with the role the
seat serves, and that is all the prefix says: `core_<hex8>` for a worker
seat (the `core` component), `media_<hash>`, `bundle_<hash>`, `mcp_<hash>`
(an MCP server seat),
`broker_<hash>` (the device broker), `workspace_<key>`, `valkey_<hash>` (the
tenant's Valkey, `valkey_seat_id`); a platform member
is `platform_<name>` and is not a seat (`motet.core.workers.worker_utils.ROLE_PREFIXES`;
`is_valid_worker_id` accepts those shapes and nothing else, so the role
address `platform` can never be a worker's). The deterministic ones (a
bundle seat per tenant and bundle, an MCP server seat per tenant and
instance key, media and broker seats per tenant) are minted by
`seats/tenant.py`. One `SeatRecord` per seat:
`seat_id, role, tenant_id, host_id, owner, service_id, instance_key,
snapshot=(host, id), link, size_class, slots, state
(starting|running|hibernated|stopped), generation, lease`. A released
seat is `hibernated` (its memory kept as a version on the shelf) or
`stopped` (its compute gone, its named volume kept: a workspace or a
tenant Valkey; no version); `is_released` and `RELEASED_STATES` name
both. Every reader treats a `stopped` record as released: the lost-host
pass and the observed state, a move (its volume pushed, the record
re-homed), placement (it wakes on the host its record names), the tenant
Valkey's asleep check, the workspace retire TTL, storage metering and the
usage stream (a run it ended closes as `stopped`). A discarded seat has
no record. The writes say which outcome they record:
`record_release(seat, "hibernated", snapshot_id=)` keeps the record on
the version it names; `record_release(seat, "stopped", fields=)` keeps it
with no snapshot (a Docker seat names its stopped container in
`fields["container"]`); `record_discard(seat, stop=)` drops it; and
`mark_stopped(seat, expected)` turns a hibernated record whose memory file
was dropped into a stopped one. A stopped record names no disk: both
writes drop `fields["bundle_disk"]`, since the seat wakes from its role's
golden and its start names (and records again) the disk it runs on; so a
disk only a stopped workspace last ran on is in use by nothing, and the
runtime bucket's retention may remove it
([firecracker-host.md](./firecracker-host.md)). Each returns the running
seats the seat owned, for the caller to release. Migrations 0035 (expand) and 0036
(contract, after the roll) rewrite records written as `hibernated` that
keep no memory: a volume seat naming a golden, or a Docker container, is
`stopped`; any other Docker seat is discarded. Index sets by
tenant, host and owner. Seat records live in Valkey; each hibernated
version is also in the snapshot inventory (below). Every write of a record
is a compare-and-swap on the JSON Valkey holds (`SeatRegistryStore.cas` /
`cad`, one Lua script per write on `RedisSeatStore`): a writer reads the
record, changes it and writes it back only while nothing else wrote in
between, else reads again and reapplies its change (`SeatRegistry._update`,
`CAS_ATTEMPTS` 5, then `SeatRegistryConflict`). Four processes write records
(the platform's lifecycle and reconcile; the lease slides of
`verify_lease` from the API, the Valkey gateway and the device relay), so a
slide that lands after a `record_discard` never brings the record back (the
slide is one script, `EXTEND_LEASE_SCRIPT`, that changes only
`lease_expires_at`, never past the hard cap, and only for a live lease whose
hash matches on a starting or running seat; it edits the JSON in place at
the record's own `lease_hash` entry, so nothing else of the record changes;
the in-memory store runs its Python twin), a stop never
deletes a record a restart has replaced (it stops the new run instead), and
a restore from the snapshot inventory never overwrites a live record. Side
effects (usage entries, the lease lookup key, the index sets) follow a
write that landed, never one that lost. The host table
(`SeatHost`: `host_id, agent_url, state, substrate, offers, fence, hardware,
capacity, stamp, updated_at, silent_since`) is named by the operator:
`MOTET_LIFECYCLE_FC_BASE_URL` with `MOTET_FC_HOST_ID` names one host,
`MOTET_LIFECYCLE_FC_HOSTS` names more as `id=url` pairs, and
`POST /api/v1/seats/hosts` adds or re-addresses one at runtime. Listing
the hosts is a read of two round trips whatever their number
(`SeatRegistry.list_hosts`: the id set, then every row at once), and
every placement lists them, several times a seat start. The fleet
backend compares the hosts the environment names with the rows it just
read and writes only when one is missing or has another address
(`FirecrackerSeatFleet.hosts`), so a configured row that was removed is
back at the next listing. A row's
`stamp` (per-role rootfs digests, guest overlay,
Firecracker version, kernel) and `capacity` (the admission report) are
what the host's own `/shelf` answered, written by the reconcile; a warm
snapshot restores only on a host with the same stamp. `draining` takes
no new seats. `hardware` (CPU model, logical CPUs, cores, sockets, memory,
shelf disk, kernel), `substrate` (what runs the host's seats, `firecracker`;
the fleet builds the host's backend by it, `HOST_BACKENDS` in
`seats/backends_fleet.py`) and `offers` (what the host has for seats that
need it, `gpu` and the like, from `MOTET_FC_HOST_OFFERS` on the host) are
what the host's agent reports on `/shelf`; the reconcile copies them onto
the row. A role names what it needs (`SeatRoleSpec.needs`,
[seat-orchestration.md](./seat-orchestration.md)), and a start of that role
is placed only on a host whose `offers` cover it; no role needs anything
today, so every host takes every role.

A host's durable fields (`host_id, agent_url, state, fence, hardware`) are
also recorded in Postgres, `catalog.seat_hosts`
(`seats/host_record.py`, migration 0013): `upsert_host` writes the record
first whenever one of them changes, and an observed change (`capacity`,
`stamp`, silence) stays in Valkey. An operator's write (the API's add and
state routes, the deployer's registration) fails when Postgres does not
take it; the registry's own (lost, unfenced, a configured URL, hardware)
log and go on. The platform worker's `imf.catalog.project` (every 15 s)
rebuilds when `motet:catalog:projected:seat_hosts` is missing: a Valkey
row for each recorded host Valkey lacks, a record row for each Valkey host
the record lacks, then the sentinel. A Valkey that loses the hosts has them
back within 15 s, with their drain state and fence.

The snapshot inventory, `catalog.seat_snapshots` (`seats/snapshot_record.py`,
migration 0014), holds one row per copy of a warm version, keyed by
(snapshot id, host id), the bucket being host `""`: alias, tenant, role, the
seat's identity (seat id, owner, service, instance key, fields, size class),
`size_bytes` (the agent's allocated bytes), `created_at`, `pushed_at`,
`gone_at`. `fields` carry the seat's wrapped shelf key (`shelf_key`, from
the record, or for a bucket copy from the version's manifest `sealed`
block) and, for a workspace or tenant Valkey, a copy of its volume's seal
generations (`volume_seal`; the live ones are per volume), so a record rebuilt from a row opens its sealed versions. Every
change of a volume's generations (a release's push, a host's confirm, both after the release wrote its row) is set on each
of the volume's live rows that holds an earlier one, and a rebuilt record takes the latest any of the volume's live rows
holds, so a rebuilt registry expects the copy the bucket has (G542); the
inventory's listings leave it out ([auth-oauth.md](./auth-oauth.md), Seat
shelf keys). `record_release(seat, "hibernated")` records the host's new version
with the seat's identity; a failure is logged, never raised. The fleet
reconcile (every 2 minutes) syncs it with what the answering hosts' shelves
hold (the observation's `warm_snapshots`, not cached) and what the bucket
lists (`shelf/<alias>/<id>/manifest.json` under `MOTET_FC_RUNTIME_S3`,
through the artifact store's S3 transport): a copy without a row gets one
(from the registry record when it has one, else from the shelf's metadata
or the manifest, without a seat id); a copy an answering host or the bucket
no longer has is marked gone; pushed versions get `pushed_at`; gone rows
older than `MOTET_SEAT_SNAPSHOT_RETENTION_DAYS` (30) are deleted. A host that
did not answer is left as it was. When the sentinel
`motet:catalog:projected:seat_snapshots` is missing, `imf.catalog.project`
(after the hosts' rebuild) writes a hibernated record for the newest live
version of each alias Valkey has none for: on a non-lost host that holds
it, else, for a version only the bucket has, on the first active host
(marked pushed, so placement pulls it). A row without a seat id is rebuilt
only for a worker (a new id), a tenant Valkey (its id follows from the
tenant) or a side seat (bundle, media, device broker: its id is in the
alias). Running records and leases are not
rebuilt. A seat a host still runs has no lease, so the vault refuses its
reads and the gateway admits no new connection of it
([seat-access.md](./seat-access.md)), and its tenant's next wake starts
from the rebuilt records (a worker under a new id). The fleet's reconcile
stops such seats as strays (below).

**Strays.** A stray is a seat in a host's observation that is not a start
any platform member has in flight (`motet:seats:inflight:{host}`), that no
record of that host names unless released, and that the same pass did not
stop as an orphan: a seat left running after the platform Valkey was lost,
a start the platform abandoned that the host finished late, or a start whose
answer the platform never recorded (its process killed while the start was
in flight). The fleet's
reconcile (`FirecrackerSeatFleet._stop_strays`, every pass of
`imf.seats.reconcile`) notes each stray's first sighting in
`motet:seats:strays:{host}` (seat id to epoch, kept a day) and stops it on a
pass at least `RECONCILE_GRACE_SECONDS` (120) after that sighting; a stray
gone by then is forgotten, so a seat released between the observation and
the registry read is never stopped.

- **What is done.** A seat id whose role cannot be told is left running,
  reported (`unknown_role`) and logged at error
  (`seat_fleet_strays_unknown_role`). Every other stray is settled; the
  seat's record is read again first, and a record that names it running
  on this host keeps it (the host index can lag a record).
- **A workspace or tenant Valkey** keeps state on its volume, so how it is
  settled follows where the volume's newest copy is: the host its
  `VolumeCopy` names, else the host its released record names
  (`shelf_keys.newest_copy_host`). The record alone does not say: a start
  whose answer was lost left it on the host of the last release.
  - On this host (a start whose answer the platform never
    recorded, a record rebuilt after the platform Valkey was lost): taken
    back (`FirecrackerSeatBackend.take_back`, `taken_back`). The host's
    `describe` answers as a start of a running seat would and never starts
    one; the answer is recorded as that start is (below), so the seat's idle
    release hibernates it, memory matched to its volume, and uploads the
    volume. Nothing it wrote is lost. A seat gone since answers
    `not_running` and nothing is recorded.
  - No record: stopped as the fence stops one (below), its volume held
    and uploaded and the upload noted on its seal (`kept`).
  - On another host: a fork, stopped without a hold or an upload
    and logged at error (`forked`).
- **Any other role** is stopped by its host alone
  (`FirecrackerSeatBackend.stop_stray`): a record under the same id, such
  as a version rebuilt as hibernated or a replacement on another host, is
  left as it is, and so is the roster (the ghost-row pass removes a row
  once the host no longer runs its seat).
- **A stop that keeps a volume drops the seat's memory.** Only a hibernate
  writes memory that matches the volume. A seat with a volume that ends
  any other way (a stop with `keep_volume`, a VMM that exited) loses its
  warm versions on the host and in the bucket, and its next start is its
  class's golden with the volume.
- **How many.** At most `STRAYS_STOPS_PER_PASS` (4) a host each pass. When
  `STRAYS_HOLD_AT` (3) or more strays are most of what a host runs, none
  is stopped and `seat_fleet_strays_held` is logged at error: a lost
  platform Valkey and a process reading the wrong one look the same from
  the reconcile, so an operator decides.
- **When it cannot tell.** A registry, in-flight set or strays store that
  cannot be read stops nothing. A fenced host is handled by the fence
  instead (below).
- **Taken back by a start.** A start the host answers `already_running`
  (or a `describe` it answers so) for a seat whose record is released on
  that host (a volume seat: whose newest copy was there before the start),
  or that has no record, records a start there (`seat_registry_running_adopted` at warning when a
  record existed), so the seat's idle release puts it to sleep and uploads
  its volume. A seat that reserves its record before the start (a worker,
  an MCP server) keeps its `starting` reservation, which the reconcile
  promotes. A record released on another host is only touched, and logged
  at error (`seat_registry_running_unrecorded`), and a volume's entry stays
  as it was before that start. A stray with a stable id
  taken back this way keeps the lease it started with.

Every start of every role is in the in-flight set before the host is
asked, so a start the platform's process did not live to record is never
taken for a stray while it is in flight, and is settled here once it is
not.

The report is the host's `strays` (`seen`, `stopped`, `kept`, `forked`,
`taken_back`, `failed`, `unknown_role`, and `held` when held), logged as
`seat_fleet_strays`.

Seat usage is metered per run (`seats/usage.py`; the record and its reads
are `cost.md`'s). A run is one seat serving one tenant; a record carries its
`run_started_at`, `mem_mib` and `wake` (how the run began: `warm` from the
seat's own snapshot, `cold` from a golden, `claim` for a claimed blank). The registry appends to the platform's
`platform:seats:usage:platform` stream, each entry naming the run's tenant, when a run opens (`record_start`, with the
wake kind and seconds the host reported; `set_tenant`, which closes a blank's
`platform` run as `claimed` and opens the tenant's as `claim`; a reservation
the reconcile promotes) and when it closes (`record_release` or
`record_discard` of a running record: `hibernated`, `stopped`, `terminated`,
or `orphaned` when the reconcile retires
it or its host is lost; a `record_start` over an open run: `restarted`). A
reservation that never ran and a hibernated record being retired append
nothing. Every seat's entries are on that one stream, a tenant Valkey's
too: its stop is recorded once it sleeps, so metering never waits on a
tenant's own Valkey. An append that fails is logged, never raised. The fleet reconcile
closes runs in `audit.seat_usage` that no stop reached (`close_lost_runs`).

The Firecracker lifecycle backend is a fleet
(`backends_fleet.FirecrackerSeatFleet`): one per-host backend for every
host row, behind the same capabilities. An action on a seat goes to the
host its record names; a start goes to the host holding the snapshot it
restores from, else to the least loaded active host; the reconcile runs per
host and refreshes each row. Load is, in order: memory-file writes
running and queued on the host's hibernate gate; its CPU demand per vCPU,
the running seats plus the tenants whose worker version is on its shelf
(`admission.tenant_versions`: a tenant wakes where its version is, so
those are wakes still to come) over its cores (`admission.host_cpus`; a
wake burst is CPU-bound, so a host with half the cores takes about half
the share, and versions spread the same way); committed class memory
against RAM; seat count; then host id. A host's seats include the starts any
platform member has sent it that its shelf does not list yet: one sorted
set per host in Valkey (`motet:seats:inflight:{host}`, each seat id scored
by when its entry lapses), added before the call to the host agent and
removed when it answers. Ranking and that reservation run under the
cross-member lock `lock:platform:seats:placement` (milliseconds; a placement waits
at most 2 s for it and then goes ahead), so the seats of one burst spread
instead of all landing on whichever host looked emptiest before the burst,
whichever member places them. Without Valkey the count is the member's own
starts. Memory is the host's own hard limit (a
start past its admission caps is refused and passed to the next host),
not a placement weight. The per-host backend writes the registry
on every start, stop and hibernate;
terminating a seat terminates the seats it owns. `reserve()` mints a
lease before the start for roles with `vault_access == "tenant"`; an MCP
server seat's start mints one too (`role_gets_lease`: its role serves a
stream link), which the Valkey gateway alone accepts
([seat-access.md](./seat-access.md)), and a second worker's ensure of a
seat its host already runs under a live lease mints none, since a new
lease would drop the one the seat reads its streams with.
`verify_lease` slides the idle expiry (`lease_idle_ttl_seconds`, 1 h)
under a hard cap (`lease_hard_ttl_seconds`, 24 h); a release or discard drops
it. The scheduled task `reconcile_seat_registry` runs every two minutes
against the host's `/shelf`: it slides the live lease of every seat the
host runs, so an unused seat's lease does not lapse while it runs; it
revokes leases of seats the host is not running; and it reports the
rest. A lapsed lease is never revived. Only a start mints a lease, so
the idle sweep cycles a tenant whose running seat's lease is dead or
near its cap (see [seat-orchestration.md](./seat-orchestration.md), Idle policy). A seat on a dead lease can run
commands but not seal their results (the tenant KEK read is 401); the
first refusal marks its worker `unhealthy` (once per lease,
`seat_vault_client._report_lease_rejected`), which takes it out of the
ready set until a fresh start.

The scheduled task `observe_seat_hosts` (`imf.seats.observe`, every
`MOTET_SEAT_OBSERVE_SECONDS`, default 3 s, on the lifecycle worker)
records every non-lost host's `/shelf` summary as its observation, so a
seat that dies without retiring leaves routing within one interval: the
platform's router skips a minted seat's roster row that the latest fresh
observation does not list, and the roster publisher leaves it out of its
tenant's roster (seats cannot read observations); an observation that no
longer lists a seat the previous one did publishes the rosters at once. A seat whose registry
record changed after its host's observation (started or reserved since)
counts as running until the next one. A host that does not answer keeps
its last observation, which ages into `unknown` after
`OBSERVATION_FRESH_SECONDS` (30); unknown trusts the roster. The reconcile
retires the record and removes the row later.

## Operator surface

Every surface reads the seat registry joined with the **host
observation** the observer and the reconcile cache (`SeatRegistry.record_observation`,
key `motet:seats:host:{host}:observation`: running seat ids, per-seat
shelf/slot/class, snapshot counts, `cpu_shares`,
`admission`, `observed_at`). `motet/core/distributed/seats/views.py` is the
read side. A seat's `observed` is `running` / `missing` / `unknown` when
the registry says it is up, and its state (`hibernated`, `stopped`) when
it says it is released;
`unknown` means no observation or one older than
`OBSERVATION_FRESH_SECONDS` (30; hosts are observed every few seconds)
and is never read as missing. No
surface calls a host.

API (`motet/interfaces/api/v1/seats.py`), every route for a platform
admin and two for a tenant admin of the tenant (below). Each seat row
carries `label` (the name Manage shows: Core, Operator for the `operator`
organization's chat seats, Media, Bundle, Device broker, MCP server,
Workspace, Valkey), `live` (the seat's readiness row joined by seat id:
state, load, the components it serves, heartbeat, version; null for a
seat with none) and, on a device broker seat, `devices` (the
organization's devices a relay holds now, `presence.online_in_tenant`)
(`motet/core/distributed/seats/views.py`).
`GET /api/v1/seats?tenant_id&host_id&role&state`, `GET /api/v1/seats/hosts`
(with each host's `hardware`),
`GET /api/v1/seats/platform` (each platform member's status row: heartbeat,
lanes, backlog, loop lag, memory, command check; and per role stream the
entries no member has read and those delivered and not acknowledged,
`platform_member.platform_streams`),
`GET /api/v1/seats/snapshots?host_id&tenant_id&role&include_gone&limit` (the
snapshot inventory, newest first; `host_id=` empty for the bucket's copies),
`GET /api/v1/seats/snapshots/summary` (live versions and bytes per host and
role, per tenant over host copies, and the bucket's count),
`GET /api/v1/seats/hosts/{host_id}/drain` (the host's versions and the ones
no other host or the bucket holds: the wakes that would be cold if it went),
`POST /api/v1/seats/hosts` (`host_id`, `agent_url`, `state`),
`PATCH /api/v1/seats/hosts/{host_id}` (`state`: `active` | `draining`),
`GET /api/v1/seats/{seat_id}` (with `owned`),
`GET /api/v1/tenants/{id}/seats` (seats by role, `idle_since`,
`idle_for_seconds`, effective `idle_ttl_seconds`, desired versus ready
workers), `POST /api/v1/tenants/{id}/seats/ensure` and
`POST /api/v1/tenants/{id}/seats/release` (`keep`, `reason`),
`POST /api/v1/tenants/{id}/seats/move` (`host_id`, `reason`,
`push_wait_seconds`). The verbs go
through `shared/lifecycle_dispatch.run_lifecycle_command`, the one path
from the API to the platform worker (`core.ensure_tenant_seat`,
`core.release_tenant_seats`, `core.move_tenant_seats`), which
`POST /api/v1/workers/ensure-seat` also uses. A tenant admin reads its own
tenant's seats (`GET /api/v1/tenants/{id}/seats`, another tenant's is
403) without hosts, snapshots, links, vault leases or the domain record
(`views.redact_for_tenant`), and ensures them
(`POST /api/v1/tenants/{id}/seats/ensure`) as the tenant asking for
itself: naming a seat is 403. Release, move and every
other route need the platform role.

A move (`tenant_idle.move_tenant`) releases the tenant, puts its own
Valkey to sleep last under the same lock (waiting up to 60 seconds for
the release's trailing work), has each seat's
host push the version it names and a volume role's volume
(`POST /shelf/push`, all of the tenant's at once, up to eight calls open;
each host waits for the pushes asked of it, not for other tenants'
queued there), and re-homes the released
(hibernated or stopped) records to the target (`SeatRegistry.rehome`: `host_id` and
`snapshot_host` become the target, `snapshot_pushed` is set); the next
ensure wakes there with the version as its `snapshot_hint` and the host
pulls it. A move is all or nothing: a push not in the bucket within the
move's wait (`push_wait_seconds`), a seat whose host is not
registered, a Valkey that does not sleep (kept awake by its plan, a hold,
undrained streams) or any other seat still running re-homes no record (`note: not_moved`, `not_moved` and
`errors` name the seats), so a tenant's workers never wake on one host
while its Valkey is on another. A seat that wakes during the move leaves
the records already re-homed put back; one retired during it (a worker's
record whose version a later one replaced) is left out. Running the move again re-homes
what is in the bucket by then. Once the pushes are in the bucket, the
target fetches the Valkey's version, root file system and volume
(`POST /shelf/pull`, up to 120 seconds; the move's `valkey_pull` says how it
went), so the first login there waits for a restore and not for a download,
which can outlast the 30 seconds a gateway holds a login. A fetch that fails
or runs out of time stops nothing: the wake then pulls the files. The move
takes that much longer (18 to 22 seconds on dev-ovh), and it needs the tenant
quiet for all of it: a login that comes before the records are re-homed wakes
the Valkey where it was, is answered there, and the move ends `not_moved`.
Workers' and workspaces' files are
pulled on their own wakes. A tenant Valkey that wakes on another host for
lack of room on its own still downloads during the wake (G606). A copy
fetched for a move that did not happen is never opened in place of a newer
one: every start checks the volume's generation. A moved tenant Valkey is handed off
before any record names the target: the target's gateway is told it
sleeps there (`POST /tenant-valkey/handoff`, its password in the body),
so it holds the tenant's logins and asks for the wake as for one that
hibernated there; a target that refuses moves nothing. Once re-homed, the
record's `gateway_host`, `gateway_port` and `gateway_db` are the target's
gateway (from that answer), and the host it left drops its hand-off, so
its gateway refuses the tenant's logins at once. A Valkey that wakes on
another host than the one it slept on (the fall-through below) has the
host it left told the same. A record's `snapshot_pushed` is also set by the reconcile from
the host's `pushed_snapshot_ids`; the fleet then lets a wake fall
through to every other active host, by load and with the hint, when the
snapshot's host refuses for capacity, does not answer (every call to a
host agent connects within ten seconds or fails as `host_unreachable`; a
start the agent took but did not answer in time is `timed_out`, never
passed to another host, and its reservation stays until the reconcile
finds the seat running and promotes it or retires it past the grace),
or is draining. Those other hosts are ranked (a shelf read each) only
when the snapshot's host passes the start on, or is not a candidate at
all; a wake its own host takes reads no shelf. The same holds for a
workspace's hosts behind its owner's. Every seat of a tenant the map
names starts on its Valkey's host (its
host's gateway reaches only the tenant Valkeys there): a blank placed by
load for it included, a version elsewhere restored there with its hint,
and a seat that runs keeps its host; the tenant's Valkey is placed by load
(`FirecrackerSeatFleet._candidates`, `_tenant_valkey_host`). Placement
fails closed: a registry read it needs (the seat's record, the tenant's
hibernated records, a host's observation, a workspace's owner, a lost
host's pushed versions) that fails raises `SeatPlacementUnavailable`
before any start is sent. The ensure then fails at once with that error
(`tenant_wake_failed` to the waiting command), and the next one retries.
A failed read is never "no record", which would place a running seat by
load and start a second copy, and never "no snapshot", which would wake a
blank over the tenant's version. A start reads the seat's record once for
both decisions and a workspace's owner once for placement and its link. A tenant move
pushes the volume of every role whose state is its volume (a workspace, a
tenant Valkey).

**Where a volume's newest copy is.** The state of a workspace or tenant
Valkey is a volume, which several hosts and the bucket can hold copies of.
The registry store keeps one entry per volume (`shelf_keys.VolumeCopy`): the
bucket's confirmed generation, a pending one, and `host`, the host whose own
copy may be newer than the bucket's. A start writes its host there before it
is sent (`claim_volume`); a release's queued push leaves it, and the host's
confirmation that the push landed clears it. A start that ran nothing (no
room, host unreachable) puts back what the entry said. A seat's first start
also writes its record before it is sent (`record_first`: `stopped`, with its
volume and shelf key), so a start whose answer is lost can still be found and
its volume asked for.

- **On the host it names**, a start opens that host's own file.
- **On another host** the start is refused (`volume_elsewhere`) while the named
  host is known and not lost. The fleet then has that host upload the volume
  (and the version that pairs with it), waits up to 120 seconds
  (`VOLUME_WAIT_S`) and asks once more. So a wake on another host can wait,
  usually seconds; one whose newest copy is on a host that does not answer
  fails until that host is declared lost.
- **When the named host is lost** the start opens the bucket's copy, logged at
  error as `volume_newest_copy_lost`: what that host had not uploaded is not
  in it. The claim reserves a higher generation, so an upload the lost host
  still lands ranks below what the new seat writes. A tenant Valkey opened
  from that older copy is not filled up from Postgres
  ([memory-artifacts.md](./memory-artifacts.md), Durability).
- **An entry that cannot be read** fails the start
  (`volume_seal_unavailable`).

What the host does with a file of its own that is not the newest copy is in
[firecracker-host.md](./firecracker-host.md). The reconcile also asks for the
upload of up to eight released volumes a pass whose copy is on one host only
(`_push_unreleased`), and finishes a move that was cut off between its
records and its hand-off (`left_host` on the Valkey's record). It has each
host drop the copies it still holds of volumes that live on another host now
(`_drop_left_copies`, `POST /shelf/left`): a volume no record on that host
names, whose newest copy is not that host's, that no start there is opening,
and that the bucket has a confirmed copy of
([firecracker-host.md](./firecracker-host.md)).

A host that stops answering is noticed by the reconcile (every two
minutes) and by a start that could not reach it; its row keeps
`silent_since`. Silent past `MOTET_SEAT_HOST_LOST_AFTER_SECONDS` (300)
while another active host answered the same pass, it is declared
`lost`: its running and starting records are retired as terminated
(a workspace's or tenant Valkey's stays, as `stopped` on that host: its
volume is there, `SeatRegistry.record_lost`; so it does when a host answers
again without the seat, after a reboot), their roster rows removed, and running seats elsewhere that they owned
(a worker seat's workspaces) stopped; its released records stay, a
version in the bucket wakes on another host and one that never left the
lost host's disk leaves its tenant waking from a blank. A lost host
takes nothing and answers no shelf question except for versions in the
bucket, and counts as running nothing (a roster row one of its seats
still advertises is a ghost). A host's stop retires only a record that
names that host: seat ids are stable, so after a fail-over the record
under an id may be the replacement's. Its row carries `fence`: when it answers again, every seat it
runs that the registry does not know is stopped (`FirecrackerSeatFleet._fence`),
and only then does it go back to `active`; a stop that fails keeps the
fence up. Each is stopped by the host alone
(`FirecrackerSeatBackend.stop_stray`): no record is written, so a saved
version's record under the same id stays. A workspace's or tenant Valkey's
volume goes to the volume's next owner:

- **No record under the id, or the newest copy is this host's**
  (`newest_copy_host`, `kept`): nothing has woken the seat elsewhere since
  the loss. The stop sends `keep_volume`: the host holds the volume and
  queues its push, and the push is noted on the volume's seal. The
  seat's next wake opens this copy, from this host's disk or pulled from
  the bucket on another host. A push the host could not queue (no key)
  leaves the copy held on this host only, logged at error as
  `seat_fleet_fence_volume_not_pushed`, and records this host as the
  newest copy's: a wake elsewhere waits until it is uploaded.
- **The newest copy is another host's** (`forked`): a replacement woke from the
  bucket's copy and owns the volume. This copy is a fork, stopped
  without a hold or a push, and no start opens it. It is logged at error as
  `seat_fleet_fence_volume_forked` with the volume id, and the host's
  volume gc drops it after `MOTET_FC_VOLUME_ORPHAN_GRACE_S` (a day)
  unless an operator takes it first.
- **Not covered.** A one-call workspace cannot be told from a kept one
  without its record, so its volume is held too and stays on the host.
  A replacement that wakes between the fence's record read and its stop
  is not seen; whichever release pushes first takes the next generation.

The fence's report is the host's `fenced` (`stopped`, `failed`, `kept`,
`forked`, `lifted`), logged as `seat_fleet_host_fenced`. With no other
active host answering, a silent host is never declared lost.

A stack that ran its seats in Docker and was switched to Firecracker has a
host row for the Docker daemon (`docker-local`, `DOCKER_HOST_URL`), which
nothing answers for. It is declared lost like any other, and the same
reconcile then removes it once no seat record names it
(`FirecrackerSeatFleet._forget_docker_host`, `SeatRegistry.forget_host`: the
`catalog.seat_hosts` row first, then Valkey's). A stopped workspace or tenant
Valkey that ran there keeps it listed: its data is in a Docker volume on that
host, and no Firecracker host can open it. No other host is ever removed: a
Firecracker host taken out of service stays listed as `lost` (G510).

Every seat of a tenant with its own Valkey, a workspace included, starts
on that Valkey's host (above), so one tenant's workspaces do not spread
over hosts (G273). For a tenant with no Valkey of its own, a workspace
seat, which its owning worker seat dials, goes to its owner's host first
and to other hosts, by load, only when both the owner's host and the other
host report `links.routable`; a workspace
whose snapshot is on a host the owner cannot reach restores on the
owner's host with the hint. A workspace is placed by its own saved memory
only (its `workspace_key`): another workspace of the tenant that sleeps with
its memory kept neither draws it to that host nor gives it a hint. When a workspace runs on another host than
its owner, the fleet hands the owner the `routable` address and records
it on the seat (never the secret). An MCP server seat has no owner seat
and no port: the workers that call it reach it on its stream link through
Valkey, so it is placed as any seat of its tenant is (where its version
is, else by load, on its tenant Valkey's host). Links between seat hosts are
unencrypted at the application layer: on AWS they ride the VPC, and the
EC2 deployer refuses an instance type without in-transit encryption
between instances when the link range is on; on OVH they ride the env's
WireGuard mesh (a host's link address is its mesh address). A host that did not answer is tried last, and its shelf
is not read for load, for the next minute: one wake past a stopped host
pays the connect timeout once, not once per seat.
A hibernated record whose snapshot its host's shelf lacks is retired by
the reconcile unless the version is pushed and the record is the newest
of its alias (another host pulls it from the bucket). The fleet reconcile
lists the bucket once a pass, for the snapshot inventory and for the
records: a hibernated record whose version is on no answering host's
shelf and not in that listing is retired too
(`SeatRegistry.retire_hibernated_without_copy`, past the reconcile's
grace; reported as `hibernated_without_copy`), so a version a host
dropped with its bucket copy (one cut from an older build, or an MCP
server seat past its idle TTL) leaves no record naming it. The seat then
has no record: its next start is an ordinary one from the golden. When
the bucket cannot be listed, or the record's host did not answer, the
record is left as it is. A role whose state is its volume (`SeatRoleSpec.volume_state`:
a workspace) is not judged by its snapshot: its record names the golden it
last started from, a deploy's recut removes that golden, and its wake
restores the stack's current golden with the volume. Its record goes only
by a reset, its conversation's delete or the retire TTL, each of which
discards the volume ([execution-workspaces.md](./execution-workspaces.md)).

CLI: `motet-cli seats list [--tenant --host --role --state] [--json]`,
`seats get <seat_id>`, `seats hosts`, `seats host-add <id> <url>`,
`seats host-state <id> active|draining`, `seats tenant <tenant>`,
`seats release <tenant> [--keep N] [--include-valkey] [--yes]`, `seats release <seat_id> [--yes]` (an argument with a seat role's prefix is a seat; `--tenant` says it is a tenant), `seats ensure <tenant>`,
`seats move <tenant> [--host <id>] [--yes]`,
`seats snapshots [--host --tenant --role --gone] [--summary] [--json]`,
`seats drain <host>`, `seats platform`.

Manage: the Seats page is the one view of the machines that run work
(`/manage/seats`, the landing page; `/manage/workers` goes there). For a
platform admin: seats with their kind label, live state and load,
`observed`, filters by kind and registry state, and a device broker row
listing its linked devices; a
Platform workers card (each member's heartbeat, lanes, backlog, loop lag,
memory and command check, and what waits on the role's streams); the
selected tenant's ready/desired workers, idle TTL and quiet time with Ensure and
Release; and the hosts with their cached observation and its age. For a
tenant admin: its own seats (kind, live state, `observed`, service; no
host, snapshot or lease), ready/desired workers, idle TTL and quiet time, and Ensure. Across hosts it shows each host's state
(`active`, `draining`, `lost`) with its fence, how long it has been
silent, whether its links cross hosts, its push queue to the bucket and
its bake stamp (with a warning when hosts differ, and an error banner
while a host is lost); each hibernated seat is marked in the bucket or on
its host only, and a workspace seat shows the address its owner was handed.
Each host row shows its hardware; a Snapshots card sums the inventory per
host and role, per tenant, and for the bucket
(`/api/v1/seats/snapshots/summary`, every minute).
