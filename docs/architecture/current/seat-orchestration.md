# Seat orchestration

How the platform worker starts, releases and wakes seats, on both
substrates. Roles and the seat protocol are in [seats.md](./seats.md);
the registry the orchestration writes is in
[seat-registry.md](./seat-registry.md).

## Ensure and release

**Seat locks.** Every decision that starts, wakes, places or releases a
seat runs under a lock. A tenant's worker seats take the
tenant's lock, `lock:platform:seats:ensure:{tenant}` (`_TenantSeatLock`):
`ensure_tenant_seat`, `release_tenant_seats`, `move_tenant_seats`, the idle
release and `core.worker_lifecycle` on a seat that serves a tenant. A
bundle, MCP server or workspace seat's ensure, release, discard and roll
drain take the seat's own lock, `lock:platform:seats:lock:{seat}` (wait up to
120 s; a bundle seat's ensure waits its own timeout): what races there is
one seat, so a tenant's bundle and MCP server seats start in parallel
without waiting behind each other or behind the tenant's release. A
release under the tenant lock that releases workspace or side seats takes
each seat's lock inside it (the order is always tenant, then seat); the
side seat release takes it without waiting and leaves a seat whose ensure is
under way running (`kept`), for the idle sweep. The idle retire of a
hibernated workspace takes its seat's lock without waiting and skips a
seat that is busy. A lock that stays busy past its wait raises
`SeatLockBusy`. On a platform member a lock carries the member's token, so a member
that takes over drops the locks of members that are lost
(`workers-redis.md`).

`ensure_tenant_seat(tenant_id)` (command `core.ensure_tenant_seat`,
API `POST /api/v1/workers/ensure-seat`) takes a per-tenant lock, checks
the readiness roster for a live worker seat (ghost-checked against the
backend's `running_seat_ids`), else starts a worker. It starts no MCP
server seat: a worker starts each at the first call that needs it (MCP
server seats, below). The seats up to the
domain record's `desired_workers` (capped by
`MOTET_FC_MAX_SEATS_PER_TENANT`, default 4) are clones of the same
snapshot, their ids minted before anything starts, and they start
together with the first: a two-worker tenant's wake costs one seat's
start. When the first seat's guest dies under the wake (its VMM exits
before the guest listens, which the host agent reports at once, or the
seat is lost or leaves routing while its claim is on the way), the ensure
starts it once more with a fresh id. When every host that can restore the
tenant's version refuses for capacity (`no_capacity`: its host is full and
the version is not yet in the bucket), the ensure wakes a blank placed by
load alone (`start_worker(by_load=True)`) and claims it; the version is
kept, and the next release writes a newer one where the seat ran. A
version the host no longer has falls back to a blank too, and its handle is
forgotten. Any other failure fails the ensure.
An ensure's answer and its `ensure_tenant_seat_completed` log carry
`timings`: `start_s` (the host's start of the seat), `stamp_s`, and on a claim `wait_unassigned_s`, `wait_ready_s`,
`claim_s` and `wait_assigned_s`; on a tenant restore `wait_assigned_s`.
`release_tenant_seats(tenant_id, keep=0)` hibernates one seat
and discards the rest, all at once (a discard needs no quiesce and no
memory-file write); `keep > 0` discards only the extras. Going to zero
also discards the tenant's **unlisted** worker seats
(`unlisted_tenant_seats`): seats the seat registry records `running` for
the tenant and the host's `running_seat_ids` confirms, which the roster
does not list for it (a row whose claim was overwritten with
`unassigned`). They have no row to trust, so none is hibernated as the
tenant's snapshot; they are discarded on either backend.
The release logs `tenant_seat_release_unlisted_seats` and lists them under
`unlisted`. A record the host does not run, or a host that cannot say,
leaves them alone. A Compose worker routed to the tenant is not a seat (no
minted-seat stamp, and the backend's `running_seat_ids` does not list it):
the release leaves it up and in routing, lists it under `static`, and keeps
the tenant's MCP server seats up beside it, since it may still call them. A leaving seat whose release failed and that
the host still runs goes back to ready (`returned`), so a failed release
never leaves a live worker out of routing.

**Releasing one seat.** `tenant_idle.release_seat(seat_id)` (command
`core.release_seat`, platform only; API `POST /api/v1/seats/{seat_id}/release`,
platform admins; `motet-cli seats release <seat_id>`) releases one seat
with its role's usual outcome, under its tenant's seat lock, through the
idle release's own paths: `release_tenant_seats(seat_id=...)` for a
worker (the others stay, as with `keep`),
`release_workspace_seat`, `release_side_seats` with the seat's role and
the seat named, `release_mcp_server_seat` with `keep_memory` from the
service's `x-seat.warm` (recorded on the seat at its ensure as
`fields["warm"]`; `mcp_server_keeps_memory`, true when unrecorded), so a
`warm: false` server is discarded, and for the tenant's own Valkey
`sleep_tenant_valkey` (`sleep_now`, no sleep grace). It never wakes a
sleeping tenant Valkey (it runs in `sweeping()`). **Release** and **wake**
are the policy verbs, **sleep** is said only of the tenant Valkey, and a
released seat ends **hibernated** (its memory snapshot kept), **stopped**
(the VM gone, or the container stopped; its named volume kept, and on
Docker its stopped container) or **discarded** (VM or container, snapshots
and volume gone, record gone). A stop with nothing to keep is a discard:
only a seat with a named volume (a workspace, a tenant Valkey) is ever
`stopped`. That is the answer's `outcome` for every role, the tenant's
Valkey included, as the backend answered it (`release_on_backend`). The
Valkey's answer also carries `valkey`, whose `status: asleep` is the state
the platform acts on: its gateway holds the clients that need it and asks
for a wake, and passes over every tenant leave it out (`asleep_now`). A
seat's VM or container says how it was put away; only the Valkey's says
nothing about whether its tenant has a store:

| Role | Firecracker | Docker | Refused while |
|---|---|---|---|
| Worker, the tenant's last | hibernated (`tenant-{id}`); its quiesce finishes its commands | discarded (its lease dies with the release; the next ensure mints a seat) | on Docker, it runs a command |
| Worker, another | discarded (the tenant's version is shared) | discarded | it runs a command: a discard does not wait for it |
| Worker the roster does not list | discarded | discarded | it runs a command |
| MCP server seat | hibernated (its own warm snapshot, its server kept) when its service keeps memory (`x-seat.warm`), else discarded; the next call's ensure starts it again | discarded (its container removed; every start is cold); the next call's ensure starts it again | a newer ensure superseded it (`unchanged`) |
| Workspace, kept | hibernated with managed processes running (the memory file and its volume on the version), else stopped (its volume held) | stopped (its container stopped, its volume kept) | a newer ensure superseded it (`unchanged`) |
| Workspace, fresh | discarded | discarded | — |
| Bundle, media, device broker seat | hibernated (`{role}-{seat_id}`) | discarded (both containers of a bundle seat) | its ensure is under way, or a command reached it while it was released (it is woken again to run it) |
| Tenant Valkey | hibernated, its memory file kept (`valkey-{volume}`), stopped once that is dropped (7 days); `valkey.status` asleep | stopped behind its gateway (needs the gateway's control socket); `valkey.status` asleep | another seat of the tenant runs, its plan keeps it awake (`valkey_keep_awake`), a hold, undrained entries or handler work, a busy gateway, or sleep is off |

One rule covers Docker: a role with no volume is discarded at release. A
stopped container's lease is revoked, so a seat found stopped is minted
again, never started as it was; a wake costs one container creation, a few
seconds.

A seat already released answers its outcome with `changed: false` (a
sleeping Valkey with `valkey.status` asleep); a seat
starting is refused; a seat with no record is unknown. The API answers 404
for an unknown seat, 409 with the reason for a refusal (and for another
change to the tenant still holding its lock after 60 s), and 503 when the
release failed: nothing is assumed released. Undrained entries, a busy
gateway and the records of seats just stopped are what a release leaves for
a while: about 30 s of undrained entries after a release on dev-ovh, and
87 s after hard stops, whose records read `running` until the host
observation retires them. So a Valkey's sleep asks again every 2 s for up
to `valkey_wait_seconds` (120 s by default, at most 300; the CLI's
`--valkey-wait-seconds` likewise) before it refuses, and a refusal after
the wait says what still kept it up and for how long; the tenant's lock
is held meanwhile. Every release logs `seat_released` and the API's `admin_audit`
line names the admin who asked.

`release_tenant(include_valkey=True)` (`include_valkey` on
`POST /api/v1/tenants/{id}/seats/release`, platform admins;
`motet-cli seats release <tenant> --include-valkey`) releases the tenant to
zero and then puts its Valkey to sleep last, under the same lock, with no
sleep grace; `keep` must be 0 (422). Its report's `valkey` is `asleep`,
`refused` with the reason, or `failed`, and the CLI exits 1 unless it is
asleep.

**The backend contract.** Every seat backend keeps one contract
(`SeatBackend` in `motet/core/distributed/seats/backends.py`), checked
when the selected backend is built: `start_seat(SeatStart)` for any
role, the outcome verbs (`hibernate_seat`, `stop_seat`, `discard_seat`),
`restart_seat`, `seat_capabilities` (what the seat's own host provides), the
shelf questions (`tenant_snapshot_id`,
`forget_snapshot`, `forget_tenant_snapshot`, `push_snapshot`), the host
(`running_seat_ids`, `shelf_status`, `observe_host`,
`observe_seat_hosts`, `reconcile_seat_registry`, `seat_log_tail`,
`build_bundle_disk`) and many hosts (`backends`, `move_tenant`). Roles are
data: a `SeatStart` names the role, the seat, the tenant, its sizing and
the role's own fields, checked against the role table
(`motet/core/distributed/seats/roles.py`) before any host is asked.

The backend's verbs are the seat's outcomes, and every answer carries the
`outcome` that happened:
- `hibernate_seat(seat, tenant, force=)` keeps the seat's memory on the
  shelf (`hibernated`). A workspace with no managed processes is kept
  without a memory file (`stopped`: the host answers `workspace_terminated`,
  and a host that also answers `outcome` says `stopped`); a guest that
  never quiesced is ended without a snapshot (`discarded`), except a
  workspace or tenant Valkey, whose state is its volume: the host keeps and
  pushes the volume and the record stays `stopped`
  (`quiesce_timeout_stopped`), so the next start is on its data: what was
  written before the host asked (the guest syncs as soon as it sees the
  request), less what was written afterwards and not yet synced; a tenant Valkey
  its gateway's clients still use answers `busy` unless `force`. It needs
  `HIBERNATE`.
- `stop_seat(seat, tenant_id=, force=)` ends the seat's compute. A seat
  with a named volume is `stopped` (on Firecracker the host holds the
  volume when asked with `keep_volume` and answers `outcome: stopped`; a
  host that does not is recorded as a discard; before it ends the VM the
  Firecracker host has the guest quiesce, which writes its disks, and goes
  on without it after 30 s ([seats.md](./seats.md), Invariants); on Docker
  its container is stopped and kept, the record naming it in
  `fields["container"]`); any
  other seat is `discarded`, its record going and the seats it owned with
  it. On Docker a Compose worker, which has no seat record, is
  `docker stop`-ped as Compose would and answers `discarded` with note
  `compose_service`.
- `discard_seat(seat, volume_id="")` stops the seat, forgets every
  snapshot of it (never a golden) and its volume, and drops the record
  (`discarded`). The volume is the record's (`roles.volume_for`:
  `fields["volume_id"]`, a tenant Valkey's seat id); `volume_id` names it
  when the record is gone. When the volume is not forgotten the record
  stays, so a second discard finishes.

Release is policy, not a backend verb. `release_on_backend(backend, seat,
tenant, keep_memory=)` in `seats/tenant.py` calls `hibernate_seat` when
the caller wants the seat's memory kept and the seat's own host declares
`HIBERNATE` (`seat_capabilities`, the fleet asking that host), and
`stop_seat` otherwise, and passes the backend's answer on as it came.
The caller's wish is `keep_memory` all the way from the sender:
`core.release_workspace_seat` takes `keep_memory` (true by default) from
its sender, the worker's workspace client. An MCP server seat is released
by the platform, never by a worker: the tenant's release, the idle sweep
and one seat's release pass the service's `x-seat.warm` as the seat's
record holds it (`mcp_server_keeps_memory`), so `x-seat: {warm: false}`
says no; the roll says no for every MCP server seat, whose old build's
snapshot is useless. A stdio server's seat, an HTTP server's and a remote
server's all release the same way.
What a backend provides beyond the verbs is a declared set, never a
method probed for:

| Capability | Meaning |
|---|---|
| `HIBERNATE` | `hibernate_seat` keeps a seat's memory on the backend's shelf (`tenant_snapshot_id`); without it a release stops or discards the seat |
| `VALKEY_SLEEP` | a tenant's Valkey can sleep: something holds its clients while it is down (a Firecracker host's gateway; on Docker, the gateway's control socket) |
| `HOST_OBSERVATION` | `observe_seat_hosts` and `reconcile_seat_registry` are real: routing drops a minted seat the host does not list, the reconcile makes the registry true |
| `SEAT_LOGS` | `seat_log_tail` serves a seat's live tenant log |
| `BUNDLE_DISK` | `build_bundle_disk` exports a bundle's pinned image into its packages disk |
| `PLACE_BY_LOAD` | a blank may be placed by host load rather than where the tenant's version is |
| `MULTI_HOST` | the backend spans hosts: `backends()` lists them, `move_tenant` re-homes a tenant |

Docker declares `HOST_OBSERVATION`, and `VALKEY_SLEEP` when its gateway's
control socket is set; one Firecracker host adds `HIBERNATE`,
`SEAT_LOGS`, `BUNDLE_DISK` and `VALKEY_SLEEP`; the fleet adds `PLACE_BY_LOAD` and
`MULTI_HOST`. The fleet builds each host's backend by the host row's
`substrate` (`HOST_BACKENDS`: `firecracker` today) and places a start only
on hosts whose `offers` cover the role's `needs`
(`SeatRoleSpec.needs`, empty for every role today), so a host that runs
its seats another way, or offers a GPU, is a row naming that and a role
naming what it needs ([seat-registry.md](./seat-registry.md)). A method behind a capability the backend does not declare
raises `SeatBackendUnsupported` naming it. Orchestration asks one
question, whether the seat's host can hibernate
(`Capability.HIBERNATE in backend.seat_capabilities(seat)`): whether a
release keeps a seat's memory, and whether a release to zero keeps the
tenant's warm version.

| Verb | Firecracker | Docker |
|---|---|---|
| mint worker | restore `tenant-{id}`, else `blank` + one-way `claim_tenant_worker` | `docker run` clone of `MOTET_LIFECYCLE_DOCKER_TEMPLATE_WORKER` (default: the `worker-1` service of the platform's own Compose project, a running container first, else a stopped one; `MOTET_LIFECYCLE_DOCKER_COMPOSE_PROJECT` names the project), assigned in env |
| release | hibernate one worker (`hibernate_seat`), discard the rest, then release the tenant's MCP server seats (hibernated warm; discarded for `warm: false`) | `docker rm -f` (discard) every worker, side and MCP server seat; `docker stop` a workspace or tenant Valkey, kept with its volume |
| wake | restore, seconds | a new `docker run`, cold; a stopped workspace or tenant Valkey `docker start` |
| MCP server seats | one per MCP instance, the generic golden of its class with the version's disk | one per MCP instance, a container of the version's pinned image on the Valkey gateway's network with the seat runtime mounted read-only, booted once from `MOTET_SEAT_WAKE` (below) |
| registry and reconcile | yes (host `fc-host-1`) | yes (host `docker-local`, observation from `docker ps`) |
| leases | worker and side seats; an MCP server seat holds one the Valkey gateway alone accepts | worker and side seats: reserved at mint, the vault read over `MOTET_DOCKER_SEAT_VAULT_RESOLVE_URL`, never the master key. An MCP server seat holds a gateway-only lease |
| user grant mode and keys | in every start request, so every wake sets them | in the seat's environment at mint (`MOTET_USER_GRANT_MODE`, `MOTET_USER_GRANT_JWKS`; the template's own values are never copied); a stopped seat whose tenant's mode or the keys changed is minted again instead of started |

Docker seats carry `motet.seat.id`, `motet.seat.role`,
`motet.seat.tenant` labels and are not Compose-managed. Seat ids, and so
container and volume names (`motet-seat-<id>`, a tenant Valkey's
`valkey_<hash>` volume), are the same in every stack on one Docker daemon,
so every seat container and volume also carries `motet.seat.stack` (the
Compose project). A backend lists, observes, stops, re-mints and removes
only its own stack's seats and ones minted without the label; a tenant
Valkey whose container name or volume another stack holds is refused
(`docker_valkey_seat_held_by_other_stack`), and a discard keeps another
stack's volume of the same name. A seat's env is its
template's less what a Firecracker wake never carries
(`backends_docker._seat_secret_drop`): every model provider key (the
platform's `MOTET_{P}_API_KEY` and a vendor's own `{P}_API_KEY`), database
and Keycloak credentials, the host agent token, `HF_TOKEN`, the Google
OAuth client secret, the vault master key, and for a bundle seat the GitHub
tokens. Model calls on a Docker seat resolve keys
over the vault, as on a Firecracker seat ([seat-access.md](./seat-access.md)). A bundle seat is
a **container pair**: the runtime container clones the worker template
(its image, network, binds and command) with `MOTET_WORKER_BUNDLE_ID` and
without the Docker socket, and the bundle container
(`motet-seat-<id>-bundle`, role label `bundle_process`, not a seat in the
observation) runs the bundle's pinned image (label `motet.seat.image_ref`;
a seat on another pin is re-minted, running or stopped, by `docker rm -f` of
the pair and a fresh mint; a Firecracker bundle seat keeps the same rule,
[seats.md](./seats.md)) as an unprivileged
user with every capability dropped, a read-only root, tmpfs `/tmp` and
`/home`, no checkout, no Docker socket, no lease and none of the runtime's
environment. Its limits are the seat's size class's (the start's
`size_class`, `medium` when it names none or a class bundles do not run
in): the bundle process's memory, the class's less the runtime's 512 MiB as
on a Firecracker seat (`--memory` and `--memory-swap`, and
`MOTET_BUNDLE_PROCESS_MEMORY_MIB`, which a Node bundle's heap follows), the
class's CPUs and `MOTET_BUNDLE_PROCESS_PIDS_MAX`; the runtime container
keeps its template's. Both containers are labelled `motet.seat.size`, a
start on another class re-mints the pair, running or stopped (`reminted:
class_changed`), and the seat's record carries the class and its memory
(`size_class`, `mem_mib`), so it counts as a Firecracker bundle seat
does. The two share the session socket on a per-seat volume
(`motet-seat-<id>-run` at `/run/motet/bundle`) and the code the runtime
unpacked (its `/tmp/imf_bundles` bind, read-only at `/bundle`); the bundle
container's init (the bundle's own SDK's `motet_sdk/process/init.py`, run
as a file from the image's packages; `bundle_runtimes.container_init_argv`)
starts the bundle process and starts it again when it exits (at once after
a `reload`, with a growing pause after a crash). The bundle container runs
only what its image holds: nothing of the runtime container's SDK or
checkout is mounted into it. The pair starts and goes (`docker rm -f` of
both and the volume, at a release or a discard) as one seat. A leased Docker
seat reaches Valkey through the Valkey gateway as itself
(`redis://<seat_id>:<lease>@valkey-gateway:6390/<db>`,
`MOTET_DOCKER_SEAT_GATEWAY_URL`) whatever its template used. A Docker worker,
bundle, media or device broker seat runs its template's command, not the
seat protocol, and a workspace runs the workspace link server; a Docker
MCP server seat runs the seat runtime (`motet.core.seat.entry`, role
`mcp_server`), woken once from `MOTET_SEAT_WAKE` (MCP server seats,
below).

**The local stack's templates.** On the local Compose stack the worker
and media templates and the seat runtime template (`worker-1`, `media-1`,
`seat-runtime`) are in
the Compose profile `seat-templates`: `motet-cli local up` creates them and
leaves them stopped, so none runs as a tenant's worker and none belongs to
a tenant (no assigned tenant or published port). An MCP server seat is
not a clone of `seat-runtime`: it takes that template's image (the seat
runtime it mounts) and its checkout binds, and nothing else. Every
tenant's seats, the seeded `acme`'s and `operator`'s alike, are made by
`ensure_tenant_seat` (or wake on demand) from them; `local up` ensures
`acme`'s once the platform serves (`motet.core.distributed.seats.warm`,
skipped with `--no-warm`). A clone keeps its template's binds, so the
checkout's live mount reaches every seat; a code change needs new seats:
`motet-cli local restart` stops every running seat but each tenant's own Valkey, which holds data and runs no checkout code, and warms `acme` again,
and the others are re-minted when next needed. The platform does not see
those stops; a seat's roster row says what it is, since every Docker
Taskiq seat is started with `MOTET_SEAT_LIFECYCLE_BACKEND=docker` and its
own registration carries that stamp, as a Firecracker guest's does from
its wake payload. A stamped row whose container is not running is a
ghost: the warm's ensure removes it and mints a seat, the roster
publisher leaves it out of the groups routing reads ([workers-redis.md](./workers-redis.md)),
and the reconcile removes it. A seat is never restarted
in place: a stopping seat retires itself and its lease ends, so a
restarted container would hold a dead credential. `motet-cli local down` removes the
templates with the stack, then the stack's seat containers (label
`motet.seat.role`, MCP server seats included): those whose
`motet.seat.stack` names the stack's Compose project
(`COMPOSE_PROJECT_NAME`, else the compose file's `name`) and those
minted without the label. Another stack's seats on the same daemon stay,
as they do for `local restart`, `status` and `logs`. Named volumes stay
unless it is run with `-v`. A bare `docker compose down` leaves seats
attached to the networks.

## Seat budget

An organization's **seat budget** is the class memory its running seats
may hold at once (`seat_budget.py`): the operator's plan
(`seat_budget_gib` on the domain record, set at provision or with the
plan editor below; else the tier's `MOTET_SEAT_BUDGET_GIB_BY_TIER`,
`tier=GiB` pairs; else 16 GiB),
or the tenant admin's lower limit (`seat_budget_limit_gib`,
`PUT /api/v1/tenants/{id}/seat-budget`, refused above the plan or below
the seats that always run). Every role counts while its seat is starting
or running, at its record's committed MiB, else its class's, else its
role's default (`ROLE_DEFAULT_CLASS`: a Docker worker clone has no class
of its own and counts as `large`); a released seat counts nothing. The
tenant Valkey counts at its current class while it is awake.

Only seats started on demand by a call are refused: an MCP server seat,
a workspace (fresh ones included) and a tools package's extra bundle
seats (index 1 and up). Their ensures take `budget_claim` under the
seat's own lock: under a per-tenant budget lock
(`lock:platform:seats:budget:{tenant}`, held only for the count) it sums
the tenant's holding seats and live claims, refuses with
`SeatBudgetFull` when the seat would pass the budget, and otherwise
writes a claim for the seat's class memory (`motet:seats:budget:...`,
expiring after `CLAIM_TTL_SECONDS`) that holds it until the start
returns; a seat with both a claim and a record counts once. A seat
already starting or running passes without a check. A refusal's message
begins `seat_budget_full:` (so a turn recognizes it as text,
`budget_notice`), names the budget, what the seats hold, what the seat
needed and a Valkey grown past `small`, is logged
(`seat_budget_full`) and is appended to the platform stream
`motet:seats:budget:refusals`. An extra bundle seat that does not fit
is not started and is reported in the ensure's `errors`; the package
runs on fewer seats. While a package's seats start side by side, its
first seat holds a claim taken without a check (`refuse=False`), so the
extras count it before its record exists (a Docker seat has none until
it is up). A package's first seat is never refused; it starts when the
package is called, is released when idle, and counts while it runs.
Worker seats, media seats, the device broker and the tenant
Valkey always start, the Valkey's step up included.

Those always-running seats are the **fixed seats**
(`fixed_seats_mib`: `desired_workers` worker seats, `media_seats` media
seats, the broker, the Valkey at its class). A package's seats are not among them: an
organization with many packages runs only those it calls. An install or
a `core.set_bundle_seats` change is refused when the package's own seats
(count × class, `package_seats_mib`) and the fixed seats would pass the
budget together and the change adds to them (`fixed_budget_problem`); one
that lowers them is not, so an organization already past a lowered budget
can still shrink a package. At the budget an MCP server seat's ensure
and a workspace's are refused with nothing released for them: the call
that asked for the seat fails with the refusal's text.

**The operator's plan editor.** The plan (`tier`, `seat_budget_gib`,
`max_size_class`, `max_package_seats`) is the operator's: the organization
pays for it, so its admin may only lower the budget. A platform admin
changes it alone with `PATCH /api/v1/tenants/{id}/plan`
(`TenantDomainRegistry.set_plan`; Manage's Organizations › Plan,
`motet tenants plan`): a field left out keeps its value (0 or "" is the
tier's) and nothing else on the domain record moves, unlike a provision,
which re-states the tier, worker count, slots and request budget.
Manage's Organizations shows each organization's plan in a Plan column
before the editor opens, from `GET /api/v1/tenants/plans`, which reads
the stored record (`stored_domains`), so a sleeping organization is
listed and not woken. `GET …/plan` answers the plan as it applies (`seat_settings.plan_values`),
what the fixed seats hold and each tier's values (`plan_tiers`,
`tier_plan`: the tiers the three `tier=value` settings name, `standard`
always). A change that lowers the budget below the fixed seats is refused,
as the admin's limit is; raising it never is. An admin's limit above the
new plan is cleared (the plan applies, and a later larger plan is not held
to an old limit) and the answer's `notes` say so. Seats and install
settings already made keep running; the next claim, install or settings
change is held to the new plan.

An organization's admin (or a platform admin) reads the budget, what holds
it by role and package, and the last week's refusals at
`GET /api/v1/tenants/{id}/seats/budget` (`budget_view`, `recent_refusals`;
the seats that always run are not counted while its Valkey sleeps, since a
read does not wake it). Manage shows it on Seats and Cost › Compute time;
Seats' budget card also sets the admin's limit (`PUT .../seat-budget`) or
puts it back on the plan, saying first why a value would be refused;
Home lists the week's refusals and the packages whose seats ran out of
memory or came within 10% of what their code may use
(`seat_settings.size_suggestion`: a bundle seat's process limit, the class
otherwise), with the class to raise them to.

## The roll after a deploy

A deploy re-bakes the seat hosts; the seats running then keep their build
(the agent adopts them). Each host reports them: Firecracker as running
seats marked `bake_stale`, Docker as running containers on an older
template image, both as `stale_seat_ids` in the observation, which the
registry reads from fresh observations of live hosts
(`observed_roll_hosts`). A host's seats roll only once its goldens are cut
from its new disks: a re-bake changes the disks first, restarts the agent
and recuts the goldens after, and a seat drained or restored in between
meets an agent mid-change or the previous build. The observation's
`stale_goldens` says so (Docker reports none); a host that lists any, or
does not report them, waits, and the roll status names it and why.
A seat built on other slot addresses than the host's new agent gives its
slot is not kept through the agent's restart: the agent ends it
([firecracker-host.md](./firecracker-host.md), Size classes, slots and
admission). The deploy reads the host for such seats before it installs
the agent and has the platform sleep their tenants
(`python -m motet.core.distributed.seats.host_sleep <seat ids>`: each
owning tenant through `tenant_idle.sleep_tenant`, every seat released on
its usual path and its Valkey last, under one hold of its seat lock;
blanks discarded; a Valkey its plan keeps awake sleeps too, and the deploy
wakes it again when the host step ends, failed or not). It reads the host
again and stops, the host untouched, when one still runs or a seat's record
cannot be read; the install script asks the installed agent once more
right before the restart (`motet-firecracker seats-off-layout`). Nothing
holds a slept tenant asleep, and a seat's record is written at the end of
its start, so a seat still starting at that last check is ended.

`imf.seats.roll` (platform worker, every 15 s,
`motet/core/distributed/seats/roll.py`) replaces them, per tenant, once
their running commands ended or have had 300 s (`BUSY_WAIT_S`, the time
limit of a model call and of a tool call):

| Seat | How it rolls |
|---|---|
| Worker | Surge, then drain: a new worker is ensured first (it starts on the host's build: the tenant's snapshot is stale, so a blank is claimed), then the old one leaves routing (`terminating`), and once it runs no command its hibernate drains it (`MOTET_FC_DRAIN_TIMEOUT`); its record goes, since its snapshot is the older build. One replacement started per tenant per pass; one that cannot start keeps the old worker |
| Bundle seat | At a moment it runs no command (it stays in routing until then: nothing stands in for it), drained by its hibernate and started again, from the golden; commands that arrive meanwhile wait on its stream. A drain that fails puts the seat back in routing when its host still runs it; when the host cannot say, the seat stays out, and the next ensure of it (a call for the bundle) drains and starts it again rather than waiting for a row |
| Media seat | At such a moment, drained by its hibernate (`drain_side_seat`) and not started again: the next media command wakes it on the host's build, from the golden |
| Device broker seat | Drained the same way; its devices stay connected to the relay, and the next device call wakes it |
| Workspace seat | Once its tenant has no command in flight, since a stop ends the call it runs at once (which command uses a workspace is not recorded): released with `keep_memory` (hibernated with managed processes running, else stopped); it wakes on the host's build at its next use, its volume kept |
| MCP server seat | Once its tenant has no command in flight, with no limit to the wait: released with `keep_memory` false (discarded: its snapshot is the older build's). The next call's ensure starts it on the host's build, from the golden |
| A seat of a role this build does not run | Stopped and its record retired (`seat_roll_unknown_role_discarded`): a record written by an earlier build for a role with no guest runtime |
| Blank | Terminated; the pool refills from the new golden |

**The wait.** A pass does not sit through it: a busy seat is reported
`waiting` and the next pass looks again, so one tenant's long command holds
up no other tenant. What a seat runs is its roster row's live count
(`active_commands`). When a wait began is kept in the registry for the
seat's run (`begin_roll_wait`, one hour), so a platform restart goes on with
it, and a worker that is already waiting gets no second replacement. A
waiting worker's commands count as its tenant's (`tenant_activity`), so the
idle sweep leaves the tenant alone. At most 8 workers wait at once on the
whole fleet (`MAX_WAITING_WORKERS`), each beside its replacement; past that,
a busy worker serves on the older build until one is done or it is idle. A command still running when the wait ends
(`seat_roll_wait_ended_busy`) has the seat's own drain left (60 s), then
fails; in a workspace it is ended at once. A forced release has no such wait.

A drain that gives up on a command fails and acknowledges it, as an idle
hibernate does. The replacement worker is `core.ensure_tenant_seat` sent as
`system:seat-roll` (it claims the blank it restores). The job holds a
10-minute job lock (`platform_job`): after a platform restart that killed a
pass, the new members drop the lost member's lock within seconds and the
roll resumes at its next firing. An ensure that fails after
its seat started (no assignment, a failed claim) stops that seat. On Docker a seat's drain is its release (`docker rm -f`, or `docker stop` with a 10 s grace for a seat with a volume),
shorter than the Firecracker drain; Docker bundle seats run their
pin's own image and are not rolled. Removals of what the previous build
read (the contract migrations) wait until the roll is done.

## Idle policy

`motet/core/distributed/tenant_idle.py`, run by the platform worker every
minute (`imf.seats.idle_release`). A tenant is **quiet** when no ready
worker seat on its roster has `active_commands > 0`. Its unlisted worker
seats count as running (a tenant with only those is not "nothing
running"), and a row they still have counts its commands in flight. The sweep stores
when it first saw the tenant quiet (`SeatRegistry.mark_idle`, key
`motet:seats:idle_since:{tenant}`) and counts the quiet from then, or from
the last time a command started or finished on one of the tenant's workers
when that came later (`last_command_at`, written on the worker's readiness
row with each command's slot count; `tenant_idle.quiet_for`): a command
that starts and ends between two sweeps, which no sweep sees in flight,
still counts. Once that quiet reaches the
tenant's TTL, calls `release_tenant(tenant)` under the tenant seat lock:
workspaces, then the side seats in `release_order` (bundle, media, device
broker; One release loop for side seats, below), then
`release_tenant_seats(keep=0)` and the tenant's running MCP server seats
(`_release_mcp_server_seats`: each through `release_mcp_server_seat`
under its own lock, with `keep_memory` from its recorded `warm`, all at
once) side by side, then clears the marker. The MCP server seats' release
starts as soon as no leaving worker can call them: every leaving worker
seat has stopped or drained (a hibernating guest retires its own roster
row after its drain, before its memory file is written), so their
quiesces and memory-file writes overlap the worker's write
(`ReleaseProgress`). A worker that fails to leave keeps them up
(`mcp_servers.note`: `kept: a worker did not release`) and the marker
set; a release with `keep > 0` leaves them up too, for the workers that
stay. The report lists them under `mcp_servers` (`released`, `errors`),
and its `timings`
give each step's seconds (workspaces, `bundles`, `media`,
`device_broker`, workers, `mcp_servers`, total) and `workers.hibernate_timings` the hibernated worker's
host-side steps (`quiesce_s`, `console_quiet_s`, `gate_wait_s`,
`write_s`); the host writes at most two memory files at once
([firecracker-host.md](./firecracker-host.md)). Busy, empty, always-warm and mid-wake tenants
are skipped; `platform` is never swept. A workspace its person keeps
awake (`seats.keep_awake`: its mark, `SeatRegistry.kept_awake_until`,
the time it ends, in the platform's Valkey) is not something running:
`tenant_activity` leaves it out of `workspaces` and names it under
`kept_awake`, so it keeps neither the workers nor the tenant's Valkey up.
The release releases the workspaces, side seats, workers and MCP server
seats as above and leaves it running (`workspaces.kept_awake` in the
report; a move releases it too), and a tenant whose only running seat it
is then has its Valkey considered for sleep as one with nothing running:
the Valkey's sleep leaves kept-awake workspaces out of the seats that keep
it up (`tenant_valkey_sleep._other_seats`). Each pass over a tenant whose
Valkey is awake ends the keep-awake of a running workspace whose last
call reported no program running (`keep_awake.sweep`; the report's
`keep_awake_ended`). A keep-awake that reached its end time (its mark is
kept a day past it, lapsed) is ended by the pass too, through
`keep_awake.stop` with `LAPSED`, its Audit row and the chat's end-of-job
line: by `sweep` while the Valkey is awake, by `keep_awake.end_lapsed`
from the platform's marks alone while it sleeps (`keep_awake_ended` in
the report either way). A
workspace whose keep-awake ended is released once the tenant has been
quiet for its TTL, as any other. The listing of domains the pass walks
leaves out a tenant whose Valkey sleeps, so after the tenants the pass
finds those from the workspace seat records it reads once for the
workspaces' ageing (below): each tenant left out with a running workspace
whose Valkey seat's record says it sleeps (`valkey_asleep`) is handled
from the platform alone (`_sweep_asleep_tenant`). Its lapsed keep-awakes
are ended (`end_lapsed`, `tenant_valkey=False`; each Audit row goes to the
platform's stream for tenants' rows, [observability.md](./observability.md));
a running workspace no one keeps awake starts the idle marker and is
released after the TTL (`lapsed_workspaces_released`), the TTL read from
the domain's stored record (`TenantDomainRegistry.stored_domains`) and only
when there is such a workspace. The release needs only the platform: the
seat registry, the seat's lock and its host (`release_workspace_seat`). A
sleeping tenant with nothing running costs no read of its own; none of this
wakes its Valkey. The report names such a tenant under `idle` while its
TTL runs, and `its Valkey sleeps` under `skipped` otherwise. The platform's
renewal of what a kept-awake workspace's proxy holds
(`imf.seats.keep_awake_renew`) wakes a sleeping tenant's Valkey only for
a renewal that is due, about once a token's life, under a hold, and puts
it back to sleep after (cause `keep_awake_renewal`;
[execution-workspaces.md](./execution-workspaces.md), A sign-in's expiry).
A **held** tenant is busy too:
`SeatRegistry.hold_tenant(tenant, holder, ttl)` marks work no roster
counts (a publish listing an mcp bundle version in a seat of the listing
tenant holds it from before the seat starts until the seat is discarded);
the sweep and a
quiet-only lease renewal leave it up until `release_hold` or the TTL.

After the tenants, the same pass ages what released seats left behind:
workspaces past their life and parked memory files
([execution-workspaces.md](./execution-workspaces.md)), and MCP server
seats, in two steps. First the hibernated ones
(`retire_idle_mcp_server_seats`). An MCP server seat hibernated
longer than `MOTET_MCP_SERVER_SNAPSHOT_TTL_S` (seven days; 0 keeps it) is
discarded under its own lock: its snapshot goes from its host and the
bucket and its record is retired, and a call that comes later starts a
seat from the golden. An instance per conversation is the case: once the
conversation is left nothing hibernates that seat again, so nothing
would replace its snapshot. A seat an ensure is waking, or one that woke
since the pass read it, is left alone. The report lists them as
`mcp_server_seats_retired`.

Then the sweep of the seats that should not be there
(`sweep_stream_link_seats`; the report's `mcp_link_seats_ended`). No
worker stops an MCP server seat, so this pass is what ends one outside a
tenant's release. For every running or hibernated MCP server seat it
reads the tenant's installed entry for the server, the server's
seats-end moment, the person's lockbox use and the newest entry of the
seat's response stream, and gives one verdict
(`stream_link_seat_verdict`). A seat whose record carries the revision
of a person's lockbox entry (`fields["entry_revision"]`, kept by the
ensure) and that no other verdict discards has that entry read, when its
check is due,
from its row in the vault (`Lockbox.state`: the state and the revision,
never the value), for the `replaced` verdict:

| Verdict | When | What happens |
|---|---|---|
| `listing_left` | a publish's listing seat (a discovery instance) older than 15 minutes | discarded |
| `uninstalled` | the server is not in the tenant's installed servers (uninstalled, or disabled, which leaves it out of them) | discarded |
| `ended` | the seat started before the server's seats-end moment (`server_control.end_seats`: a restart, a disable, a shared credential replaced, a seat class change) | discarded |
| `revoked` | a server that acts as each person, and the seat's person no longer allows it their lockbox entry | discarded |
| `replaced` | a server that acts as each person with a token, and the person saved another token since the seat's server was started | discarded |
| `idle` | running, and neither started nor answered for the server's idle timeout (`instance_timeout`, one hour by default; ten minutes for an instance per conversation left at the default; 0 never) | released with the service's `warm` |

A discard takes the seat's lock without waiting and removes its warm
snapshot with it; a seat whose lock is held (an ensure or a release under
way) is the next pass's. A tenant whose Valkey sleeps is never woken for
the sweep (its seats were released with it) and one whose working set
cannot be read is read again on a later pass. A lockbox entry that
cannot be read keeps its seat, with a warning, and the rest of the pass
goes on, and the entry is read again next pass. The entry read is one
`Lockbox.state` for each such seat every
`MOTET_MCP_SERVER_ENTRY_CHECK_INTERVAL_S` (two hours; 0 reads every
pass), counted from the time the pass keeps on the seat's record
(`fields["entry_checked_at"]`); a seat not read for yet, or left unread
through a longer sleep, is due at once, and one pass reads at most
`ENTRY_CHECKS_PER_PASS` (1000) rows. Each read is one to four vault row
reads, as the lockbox looks for the project's own entry before the one
for every project, and two Valkey reads. An idle release names the
generation the pass read, so a seat a worker ensured again meanwhile is
left running. A server unused for its timeout does not hold its tenant
awake, and a seat the sweep put away is started again by the next call's
ensure.

Lease renewal comes first, whatever the TTL, "never" included:
`SeatRegistry.lease_renewal_due(tenant)` names running seats whose
lease is `dead` (lapsed or past the hard cap) or `expiring` (the hard
cap within `MOTET_SEAT_LEASE_RENEW_MARGIN_SECONDS`, default 1 h, at
most a quarter of the cap). A dead lease releases the tenant at once,
busy or not; an expiring one releases it with `require_idle` (a busy
tenant is tried again next minute). The next command wakes it with
fresh leases.

TTL: `TenantDomainRecord.idle_ttl_seconds` (`--idle-ttl-seconds` at
provision; `0` = platform default `MOTET_TENANT_IDLE_TTL_SECONDS`,
default 1800, `0` there disables the sweep; negative = never).
`effective_idle_ttl_seconds(record)` is what the sweep reads. "Never"
keeps a tenant's running seats from an idle release, not its Valkey from
sleep: a never tenant with nothing running has its Valkey considered for
sleep like any other (its plan's `valkey_keep_awake` still keeps it up),
and the report's reason starts `never; ` (`never; nothing running; its
Valkey: asleep`). With something running, or with sleep off, its reason
is `never`.

**Wake on demand** (`motet/core/workers/tenant_wake.py`): when the
executor reports a routing failure ("No workers passed filtering") for a
product tenant whose domain is enforced and the dispatch is not pinned,
`DistributedInvokerNode.execute_command` dispatches the ensure of the
seat that serves the command's component (`seat_to_wake`:
`components.wake_kind`) under the tenant being woken to the platform
worker (which accepts a tenant's own wake), waits for it and retries
the dispatch once. `core` and `mcp` work wakes the tenant's Core seats
(`core.ensure_tenant_seat`), `core.media` work its media seats
(`core.ensure_media_seat`), `core.device` work its device broker seat
(`core.ensure_device_broker_seat`), a `bundle:<id>` command or tool call that
bundle's seat (`core.ensure_bundle_seat`); `platform` and
`runtime` work wakes nothing; the ensure publishes the roster groups before it
returns, so the retry's version check sees the woken seat. Never for
`platform`/`unassigned`, for `core.ensure_*`, `core.release_*`,
`core.claim_tenant_worker`, `core.provision_tenant`, or for execution
errors. `MOTET_TENANT_WAKE_ON_DEMAND=0` disables;
`MOTET_TENANT_WAKE_TIMEOUT_SECONDS` (default 180, floor 30) bounds one
wake. A suspended composition wait
([commands.md](./commands.md)) routes each child itself and runs the same
wake, in the suspending slice, before it writes its continuation node.
A gather, dispatch or map ([commands.md](./commands.md)) routes each child
itself too and runs the same wake for children with no worker, once per
tenant and seat, then routes them again. A schedule's fire wakes through
`execute_command` like any dispatch; `core.schedule`'s immediate dispatch
hands an unroutable target to that fire instead of waiting
([scheduling.md](./scheduling.md)). A resume slice whose seat is released
wakes it with `route_waking` before it is enqueued; the continuation
sweeper only sends the ensure (`request_wake`) and routes on a later sweep.

**Bundle seats** (ADR-0157; `ensure_bundle_seat` in
`motet/core/distributed/seats/tenant.py`, command `core.ensure_bundle_seat`
on the platform worker, a `SEAT_REQUEST_COMMANDS` member). As many
seats per tenant per hosted bundle as its install runs
(`seat_settings.installed_seat_count`: 1, or a `tools` package's chosen
count up to its `max_seats`), ids from `bundle_seat_ids`: index 0 is
`bundle_{sha256(tenant:bundle)[:10]}`, index *i* hashes `tenant:bundle:i`,
so a higher count adds seats and never renames one. Each has role
`bundle` in the registry with `bundle_id` and `image_ref` in its fields
(recorded at `reserve`, before the seat can present its lease) and its own
warm snapshot (`bundle-{seat_id}`). The seats start side by side from the
image pinned in the bundle's catalog (`exec.worker_image_ref`), each under
its own lock, and the ensure waits until each is ready and serves
`bundle:<id>`. Index 0 must start; an extra that does not is reported in
the answer's `errors` and the package runs on the seats that did. Seats
past the count (a lower count was chosen) are retired by the ensure
(`retire_surplus_bundle_seats`), each under its own lock. Each seat reads
its own stream (`worker.{id}`), so the router's choice is what spreads
the work: an unpinned `bundle:<id>` command takes the `seat_spread`
strategy, as all of a tenant's unpinned work does (workers-redis.md); a
bundle's
event-handler concurrency is counted by the platform's delivery pass, not
in a seat. Release, the roll's drain and rewake, the re-mint on a new pin
or class and retire on undeploy act on every seat by its own id. A seat the host answers `already_running` but
whose roster row is missing or not ready is not on its way up (under the
seat's lock nothing else is changing it): the ensure drains it with its
hibernate and starts it again, and fails at once when that drain fails.
Publish ensures them for each targeted tenant (and for each follower
with any of its seats running) before it notifies the workers; wake on
demand ensures them on a routing failure. Bundle seats are not the tenant's worker seats
(`tenant_ready_seats` and the already-seated check skip them) and are
released before the workers when the tenant is (`release_side_seats`).
A bundle seat is a `start_seat` of role `bundle` with the bundle id and
its pinned image. A Firecracker host starts a bundle seat only when allowed
(`MOTET_FC_HOST_BUNDLE_SEATS`; the EC2 deployer writes 1 only with the
seat gateway on and enforcing, user grants enforcing, and an HTTPS
`MOTET_FC_GUEST_VAULT_RESOLVE_URL`; a host without the setting allows it).
A release hibernates a bundle seat on Firecracker (`hibernate_seat`)
and discards it on Docker, both containers with it.

**Media seats** (ADR-0182; `ensure_media_seats` in
`motet/core/distributed/seats/tenant.py`, command `core.ensure_media_seat`
on the platform worker's wake lane, a `SEAT_REQUEST_COMMANDS` member). A
tenant's media seats run the `media` image (the worker image plus ffmpeg,
and Whisper when built with `MOTET_MEDIA_INSTALL_WHISPER=1`) and serve only
`core.media`, so ordinary work never lands on a seat busy with video. The
tenant record's `media_seats` (default 1, capped by
`MOTET_MAX_MEDIA_SEATS_PER_TENANT`, default 4) names how many; their ids
are stable, `media_{sha256(tenant:media:i)[:10]}`, role `media` in the
registry. The ensure starts them side by side, each under its own lock,
and waits until each serves `core.media`; it fails only when none does. A
seat runs `MOTET_MEDIA_SEAT_JOBS` (default 2, its vCPUs) media jobs at once
and the rest wait on its stream. The wake payload names the worker kind
and the tenant (`motet.core.seat.media`); its warm snapshot is its own
(`media-{seat_id}`). Media seats are not the tenant's worker seats and are
released after bundle seats when the tenant is (`release_side_seats`). A
`start_seat` of role `media`: Docker clones the local `media-1`
Compose seat template, Firecracker restores the `media` golden.

**The device broker seat** (ADR-0183; `ensure_device_broker_seat` in
`motet/core/distributed/seats/tenant.py`, command
`core.ensure_device_broker_seat` on the wake lane, a
`SEAT_REQUEST_COMMANDS` member). One per tenant, id
`broker_{sha256(tenant:device_broker:0)[:10]}`, role `device_broker` in
the registry, a lease like a worker's. It serves only `core.device`
(`MOTET_WORKER_KIND=device_broker`). Before it takes work the worker reads
the tenant's broker key through its lease, dials each relay's broker port
(`MOTET_DEVICE_RELAYS`) and holds the tenant's device links
(`motet/core/devices/`); it registers the device tools with
forwarding stubs and drops any other `core.device` tool from its registry
([hosting-edge.md](./hosting-edge.md#devices)). A call that arrives before
a device the relay holds has linked again waits for it (at most the ready
timeout, never past the call's deadline), so the call that woke the broker
finds its device. It is released with the tenant, last of the side seats
(`release_side_seats`); its devices stay connected to the relay meanwhile.

On Firecracker the role runs the bundle role's disk (`worker-base`) with
its own `device_broker` golden per host, which names no tenant. A start
(`shelf=device_broker`, `instance_key` = the seat id) carries
`worker_kind=device_broker`, `assigned_tenant_id` and the host's relays
(`device_relays`, from `MOTET_FC_GUEST_DEVICE_RELAYS`; a host without them
refuses the start); the guest (`motet/core/seat/device_broker.py`) applies
them on each wake, starts the broker on the listen loop and stops it before
the loop closes, so a snapshot holds no live link. It hibernates to
`device_broker-{seat_id}`, and the fleet wakes it where that version is.
Docker clones the local `worker-1` seat template with the broker kind and
`MOTET_DEVICE_RELAYS` (`MOTET_DOCKER_SEAT_DEVICE_RELAYS`, default
`device-relay:6394`), starts the broker at worker startup, and releases the
seat where Firecracker hibernates it.

Media and the device broker are the on-demand roles of the role table
(`ON_DEMAND_ROLES` in `motet/core/distributed/seats/roles.py`: the
component, the tenant's seat ids and the start's sizing). One ensure
and drain (`drain_side_seat`) path serves both, and the wake picks each
kind's ensure command from one table (`tenant_wake.wake_command`).

**One release loop for side seats.** `release_side_seats(tenant, backend,
role=, seat_id=)` walks the side roles of the role table in
`release_order` (bundle 10, media 20, device broker 30;
`SIDE_RELEASE_ROLES`) and runs the same release for each:
`release_on_backend` under the seat's own lock, taken without waiting.
A seat whose ensure is under way stays up (`kept`), and a seat that a
command reached while it was released is woken again by its role's start
(the bundle start, else the on-demand start; `rewoken`). Its report has
one entry per role, filed in the tenant release under the role's
`report_key` (`bundles`, `media`, `device_broker`), each listing
`released` and each seat's `outcomes`, and one timing per role. A new
side role is a row in the table and its rewake. Workspaces and the
worker set with its MCP server seats keep their own steps.

**Leaving routing before stopping.** A release or side seat release first
marks each leaving seat `terminating` and publishes the rosters: routing
skips it from the next route on, its heartbeat keeps the state (a
removed row would be re-registered by the seat's next heartbeat), and it
keeps reading its stream until the stop. The row is removed after the
stop (a Firecracker guest also retires its own at quiesce). If a bundle
seat's stream then still holds commands its consumer group never
delivered (`unread_commands`), the release wakes the seat again, which
keeps its id and runs them (`rewoken` in the result). A tenant release
reports such commands on its worker seats as `stranded`
(`tenant_seat_release_stranded_commands`); normally their callers have
pulled them back already (workers-redis.md).

**A leaving worker finishes its own work.** During a release the leaving
worker is often its tenant's only one, and the commands it runs still send
children (a model call, a memory write). A child that found no worker
would ask for a wake, and the wake waits on the tenant's seat lock, which
the release holds until the drain ends. So a Firecracker worker seat takes
what its own commands send: when no other worker passes, routing offers
the process its own `terminating` row (`WorkerRouter._own_leaving_seat`;
never another seat's, never a pinned command), and after `hibernate.json`
the seat keeps reading its stream until no command runs in it for 0.25 s
(`motet/core/workers/own_work.py`), then stops reading and drains. The
finishing wait and the receiver's drain share `MOTET_FC_DRAIN_TIMEOUT`. A
seat with nothing running stops at once. What a leaving worker's command
sends to a hosted bundle's seat the release has already released wakes that
seat at once: its ensure takes the seat's own lock, not the tenant's. A
Compose worker that
stops never reads its stream again and is not offered its own children.

A hibernating seat fails and acknowledges the commands its drain
(`MOTET_FC_DRAIN_TIMEOUT`) gave up on before it quiesces, so their callers
stop waiting and the stream never re-runs them. When an observation no longer lists a seat the
previous one did, the platform fails what the seat was delivered and
never acknowledged ("worker lost"); when the reconcile retires a seat,
it fails whatever is left on its stream and deletes the stream.

## MCP server seats

Every MCP server runs in an MCP server seat of its own, on Firecracker
and on Docker; no setting picks another way ([mcp.md](./mcp.md)). The
seat serves its own **stream link**: it reads its instance's streams in
the tenant's Valkey through the gateway and runs the MCP proxy beside the
server. It has no owner seat and no exposed port, and the workers that
call the instance share it. A worker starts it and the platform stops it.

```mermaid
sequenceDiagram
    participant W as Worker seat
    participant P as Platform worker
    participant H as Seat host
    participant S as MCP server seat
    participant V as Tenant Valkey (through the gateway)
    W->>W: read the server's credential (no seat for a caller with none)
    W->>P: core.ensure_mcp_server_seat
    P->>H: start_seat (role mcp_server, stream_link)
    H->>S: wake: service, disk, link secret, gateway address under its lease
    S->>V: read the link stream, write state "open"
    H-->>P: link secret
    P-->>W: seat id, link secret
    W->>V: spawn (command, environment), sealed under the link's key
    V->>S: spawn
    S->>S: start the server, or keep the one it runs
    S->>V: ready
    W->>V: MCP requests
    S->>V: answers
```

**Ensure.** A worker's first call to an instance runs
`stream_link_client.ensure_stream_link`: it reads the server's
credential first (`motet/core/mcp/credentials.py`;
[auth-oauth.md](./auth-oauth.md)), so a caller with none to use starts no
seat, then dispatches `core.ensure_mcp_server_seat(service_id,
instance_key, tenant_id, bundle_publisher, bundle_version, warm)` to the
platform worker, which accepts it from the platform and from a worker
seat of that tenant. Every server is an installed `mcp` bundle version;
the installed entry carries `bundle_publisher` and `bundle_version` (set
by the platform, refused in `server.yaml`), and an ensure that names no
version is refused, as is one for a server disabled for the tenant
(`server_control.refuse_disabled`). The platform names the disk from the
version's stored catalog (`bundle_disk_name` of `server.exec_image`, the
image publish pinned and exported) and its size class from the
tenant's install (`seat_settings.effective_seat_size`: its choice at or
above the version's `resources.min_size`; `tenant.mcp_server_version`,
which also returns the pinned image), only for a tenant
that installed that version or lists its publish, and refuses a version
with no pinned image. The ensure runs under the seat's own lock and takes
`budget_claim` ([Seat budget](#seat-budget)). `warm` is the service's
`x-seat.warm`, recorded on the seat for its releases. The answer carries
the seat's id, its generation, `link` with this life's secret, `attach`
(the seat came back from its own warm snapshot) and the host's timings.
A second worker's ensure of a seat that runs finds it as it is: the host
answers `already_running` with the same secret, the record takes a new
generation, and no new lease is minted.

**On Firecracker** the host restores the generic golden of the seat's
class (`mcp-server.small`, `mcp-server.medium`, `mcp-server.large`: one
per class on every host, the bundle placeholder drive attached, no server
running) or the instance's warm snapshot, pulls the disk from the bundle
bucket when it lacks it and binds it over the placeholder, and mints the
life's link secret. The start carries `stream_link` and a lease minted
for the seat (`_stream_link_lease`): the wake names the service, the
disk, the instance and `stream_link` (the host's Valkey gateway address
under the seat's id and lease, and the tenant), and the seat's egress
allows the gateway. The answer's `link` is the secret alone; the host
exposes no port. The guest mounts the disk at `/opt/motet/server` and
runs the server from its `rootfs/` under bubblewrap, with the proxy in
the same guest. A warm snapshot is restored only for the disk it ran, so
a new version always starts cold; a running seat asked for another server
(a new version) is refused by the host (`BundleChangedError`), and the
backend stops it first (`stop_mcp_server_on_another_disk`). A released
seat whose record names another size class than the start asks (its
organization changed the package's class) is discarded before the start,
so it starts cold on the new class
(`tenant._discard_released_seat_of_another_class`). The fleet places the
seat as any seat of its tenant: where its version is, else by load, on
its tenant Valkey's host ([seat-registry.md](./seat-registry.md)).

A remote server's version ([mcp.md](./mcp.md#remote-servers)) has no
image and no disk. `mcp_server_version` names its marker,
`remote:<version>` (`remote_servers.seat_marker`), where an image
version names its disk, under the same install check. The host checks
the marker's form (`is_remote_server_marker`) and binds no disk: the
golden's placeholder is bound over itself, since the VMM's view needs the
file its drive names to restore. Because the marker stands where the disk
does, the warm-snapshot and running-seat checks above treat a new remote
version as another server. The guest mounts nothing and starts only the
platform's bridge (`python -m motet.core.mcp.remote_bridge`, no working
directory; any other command is refused), from its own root bound
read-only at `/` under bubblewrap (`rootfs_stdio.start_mcp_stdio_seat_root`),
with the seat's own interpreter and library path (the guest's runtime is
in `/opt/motet/runtime`, not on a default `PATH`).
That root is the `seat-runtime` image's Motet and Python, so a bridge fix
ships with the release's goldens.

**On Docker** (`DockerSeatBackend._start_mcp_server_seat`) an MCP server
seat is a container of the version's pinned image (`exec_image` in the
start, from `mcp_server_version`), pulled when the daemon lacks it. The
seat runtime is the `seat-runtime` image's, taken from the Compose
service of that name or the container
`MOTET_LIFECYCLE_DOCKER_TEMPLATE_SEAT_RUNTIME` names:
`docker_seat_runtime.ensure_seat_runtime`
packs that image's Python, the libraries its ELF files load from outside
`/usr/local` (glibc and the loader included) and Motet's code into a volume
named `<project>-seat-runtime-<12 hex of the image id>`, once per image
(a stdlib-only script run in a networkless container of the `seat-runtime`
image, manifest written last under a lock in the volume; the project's
runtime volumes of other images are removed after a pack, which takes
about 3 s). The seat mounts it
read-only at `/opt/motet` and runs `motet.core.seat.entry` through the
volume's own loader (`ld-linux --library-path`), so it runs on any libc,
musl included. On a stack whose `seat-runtime` template binds a checkout at
`/app`, the seat gets the checkout's `motet/`, `motet-sdk/src/`, `config/`
and `pyproject.toml` (`SEAT_APP_MEMBERS`), each bound read-only over the
volume's app; never the checkout's root and never a dotfile, since the
server's code can read what is mounted. A remote version's seat runs the
bridge in a container of the `seat-runtime` image, on that image's own
Python, with the same binds at `/app/<path>`.

The seat boots once from `MOTET_SEAT_WAKE` ([seats.md](./seats.md#the-one-shot-wake-no-host-agent)):
its identity, a link secret minted for this life, the service, instance,
disk or marker, `exec_root: "image"`, the image's config (env,
working directory, user) and `stream_link` (the local Valkey gateway's
address under the seat's id and a lease reserved for it, and the tenant).
It runs on the network the gateway is on
(`MOTET_LIFECYCLE_DOCKER_VALKEY_NETWORK`), with `--init`, no Docker
socket, `--cap-drop ALL` plus
`SETUID`, `SETGID`, `KILL` and `DAC_OVERRIDE` (the root runtime switches to
the child's uid, signals it and enters the image's working directory), no
new privileges, a read-only root with a 256 MiB `/tmp` tmpfs (the child's
`HOME` when its own home cannot be written), its size class's memory, CPUs
and processes (default `small`) and no restart policy. The start waits for
`MCP_SERVER_SERVING` (60 s) and answers `link` with the life's secret
alone, as the Firecracker host does. A
seat that runs is found as it is, its secret read back from its own wake.
Any other start is cold (`snapshot_id` ""): an earlier container of the
seat is removed first, and a start that fails drops the reservation and
its lease. The record names no owner; a release discards the container
(Docker declares no `HIBERNATE`). A running seat is never reported stale
for running its own image.

**The link** ([mcp.md](./mcp.md) has the wire protocol;
`motet/core/mcp/stream_link.py`). The link's streams are the instance's
MCP streams, named with the seat's id as their routing prefix
(`{tenant}:mcp:{seat_id}:…`): `link`, `requests`, `responses` and
`state`. Both ends derive the link's key from the life's secret and the
instance key, and every entry but the state entry is sealed under it,
bound to the stream, message type, request id, tenant, project and
service; the organization's key is never used for a link.

- The worker sends `motet/link.spawn` on the link stream: the installed
  version's `command`, `args` and `working_dir`, the server's environment
  with its credentials, the credential's `revision`, the version's review,
  `http_url` for an HTTP server, and the worker's data key for the
  server's output lines (`log_key`; the seat holds no key of its own and
  seals those lines for the tenant's seat log with it). The seat starts
  the server and the proxy and answers `ready` with `already: false`, its
  pid and its serving life. A `spawn` that names the same command and
  environment as the server it runs (`seat_stdio.spawn_digest`) is
  answered `already: true` without touching the server, so every worker
  that shares the instance sends the same one; one that names another (a
  refreshed credential, a new revision) replaces the server. A `spawn`
  for the running server that carries another review swaps the proxy's
  hold in place and is answered `already: true` too: a changed review
  never restarts a server ([mcp.md](./mcp.md#when-a-running-server-changes-its-tools)). Each `spawn`
  entry is acknowledged and deleted once read, so the environment does
  not rest in the stream. A `spawn` nobody reads fails after about 5 s
  with "its seat does not read its stream link" rather than waiting out
  its timeout.
- An HTTP server is one its seat starts (`start_server: true`, a
  `base_url` on the seat's loopback): the seat starts it the same way,
  waits for its port (`MOTET_MCP_SERVER_HTTP_LISTEN_TIMEOUT`, 60 s) and
  reaches it through a bridge shaped like a stdio child
  (`motet/core/seat/mcp_http_child.py`). No port leaves the seat. An HTTP
  server that is only a URL runs in no seat and is refused
  (`in_seat_http_url`; lint and publish refuse it too).
- **Which life serves.** A stream gives a worker no "connection refused",
  so the seat keeps one unsealed entry on the state stream, `{life,
  state}`, written at each start and resume and again every 10 s while it
  serves, and `closed` before a snapshot. Once its server has said its
  tools changed the entry also carries `tools`, the moment of the last
  announcement, which a worker acts on off the call's path
  ([mcp.md](./mcp.md#when-a-running-server-changes-its-tools)). A worker checks it before it
  uses a link it kept (`StreamLink.is_open`): another life, `closed`, a
  seat whose reader last asked Valkey for its link's entries more than
  5 s ago (it asks about once a second while it serves) or, where the
  readers cannot be read, an entry older than 35 s, and the worker
  ensures the seat again. A worker also ensures again when the installed
  version changed, the caller's lockbox entry has another revision, or
  the token the server was started with is due.
- A worker drops its links and their keys before its own snapshot
  (`mcp_stream_links` in `snapshot_state`); its next life ensures each
  again.

**Across a snapshot.** On Firecracker an MCP server seat hibernates to
its own warm snapshot (`mcp-server-{service}-i-<hash>`) unless its
service says `x-seat: {warm: false}`. At quiesce the seat writes
`closed`, stops its readers (a `spawn` under way finishes first), closes
every Valkey client and takes the gateway address, lease included, out of
its environment; the server process, its pipes and its MCP session stay.
The seat flushes its guest's outbound TCP before the quiesce marker and
again on resume, so a server's connections from before the snapshot
error at once instead of hanging. The next start restores the snapshot
under a new secret and a new lease: the seat resumes the link it kept
(`MCP_SERVER_STREAM_LINK_RESUMED … child_kept=True`), an HTTP server's
bridge reconnects to it, and a new serving life is announced. The
worker's `spawn` that follows is answered `already` when the command and
environment are the ones the kept server runs, and replaces it when they
are not (a credential refreshed or a key changed while it slept). A wake
that names another instance than the one the process served keeps
nothing of it. Each release carries the generation of the ensure it
belongs to, so a stale release cannot put away a seat a worker ensured
again.

A seat restores cold from its size class's golden for an instance's
first call, and for each instance's first call after a deploy, whose own
snapshots no longer match the bake; the server's own start time is then
part of that call. The registry record says which (`wake`: `warm` or
`cold`), and [performance.md](./performance.md) holds the targets
(`mcp_call_first_after_bootstrap`, `mcp_call_first_cold`).

**Who ends a seat.** Never a worker. The tenant's release releases its
running MCP server seats after its workers (Idle policy); the idle
pass's sweep ends a seat that is idle past its server's timeout,
uninstalled, disabled, restarted, revoked or left by a publish listing,
and retires a snapshot nobody came back to (Idle policy); the roll
releases one on an older build ([The roll after a deploy](#the-roll-after-a-deploy));
an operator releases one seat (`core.release_seat`); a publish's listing
discards the seat it listed in (`motet/core/bundles/mcp_listing.py`); and
a conversation's delete discards the seats scoped to it (below). A seat
whose server process dies keeps serving its link: the proxy in the seat
starts the server again, up to its restart limit (three).

**Deleting a conversation discards its MCP server seats.**
`core.discard_conversation_workspaces`, which a conversation's delete
sends for the conversation and its isolated descendants, also discards
each of the tenant's MCP server seats whose instance key ends
`:conversation:{conversation_id}` for one of them, running or hibernated:
`discard_mcp_server_seat` takes the seat's own lock (waiting up to 15 s,
as the workspace discard does), then the backend's `discard_seat` stops
the seat and forgets its warm snapshot, on the host and in the bucket, and
retires its record; a seat the registry no longer knows is already gone.
A browser's warm snapshot holds that chat's pages, cookies and signed-in
sessions, so it goes with the chat. Other conversations' seats and
instances not scoped to a conversation are left alone. A discard that
fails (its lock held past the wait, the host refusing) is named in the
command's `errors` under the seat id and logged at error
(`conversation_workspaces_discard_failed`, and `clear_workspaces_incomplete`
by the delete); the delete stands, and no idle pass retries an MCP server
seat from the tombstone. A worker that still holds a link to a discarded
seat finds no life reading it at its next call and ensures a seat again.
