# Firecracker host agent

The host agent (`motet-firecracker`) runs seats
on a KVM host: its API, the shelf of snapshots, size classes, slots and
admission. Roles and the seat protocol are in [seats.md](./seats.md); the
platform side of the host table is in [seat-registry.md](./seat-registry.md).
The host agent's source is not part of the published snapshot; this
chapter is the contract the platform holds it to.

## API

`POST /lifecycle` fields: `seat_id, action (start|stop|restart),
timeout_seconds, shelf (blank|tenant|mcp_server|workspace|bundle|media|device_broker|valkey), snapshot_id,
snapshot_hint, tenant_id, service_id, instance_key, size_class, bundle, bundle_id,
cpu_weight, vault_lease, stream_link, grant_jwks, grant_mode, seat_config, concurrency, volume_id, fresh_volume,
valkey_password, shelf_key, volume_local, volume_seal_gen, volume_seal_pending, hibernate, keep_volume, force_front`. `shelf_key` (`{key_id, key, wrapped}`:
the seat's shelf key, base64 of 32 bytes, and its wrapped form) rides every start of a tenant's seat; the agent keeps it
with the running seat in memory only (never in `seat.json`, `/shelf` or a log), and a malformed one refuses the start
without naming its value. `volume_seal_gen` and `volume_seal_pending` (a workspace or tenant Valkey; 0 for none) are the
volume's confirmed sealed generation and the one a push is going up at, which the platform keeps per volume, and
`volume_local` says that the volume's newest copy is this host's own file, not the bucket's. A release of a seat with a volume answers `volume_push` (`{state: queued |
unchanged | no_key, volume_id, gen}`) (Sealed in the bucket, below). `stream_link` marks an MCP server seat's start: the seat
serves its own link from Valkey streams, so its wake carries the host's Valkey gateway address under the seat's
id and `vault_lease` (`stream_link.redis_url`) and its tenant, and its egress allows the gateway; the host refuses
it for any other role, and without the gateway, the lease or the tenant. `fresh_volume` marks a fresh workspace's volume: the start makes it blank from the role's
template every time, never asks the runtime S3 prefix for it and refuses a warm snapshot. A workspace's
`stop` with `hibernate` writes a memory file only when its quiesce marker names running managed processes
(`processes=N`): the warm version `workspace-<volume_id>-<ts>` paired with the volume, and the answer
carries `processes`; otherwise it writes none and names the golden. Either way the volume is held.
The host reads the marker line whole (it waits up to 2 s for the line's newline, the marker file first:
`vm._quiesce_line`). A tenant's Valkey seat always names its count and keeps its memory unless the line
says `processes=0`; a line with no count is never read as an empty seat (`vm._released_without_memory`).
`/shelf/forget` of such a version alone (the platform's memory-file clock) keeps the volume and answers
the role's `golden`. `grant_mode` (the seat's tenant's mode, on every leased start, `off` included) and
`grant_jwks` (the user grant public keys, when grants are on) reach the guest
in its resume payload as `user_grant_mode` / `user_grant_jwks` and become
`MOTET_USER_GRANT_MODE` (a wake without one sets `off`) and
`MOTET_USER_GRANT_JWKS`. `seat_config` (the non-secret Config fields the control plane runs with,
`motet/core/seat_config.py`: its `artifact_rag_*` settings and, with a seat
artifact role, its `artifact_store_*` settings without keys and
`artifact_store_s3_credential_source=seat_lease`; on every worker, bundle and media
start) reaches the seat's resume payload as `seat_config`; each wake sets the
matching `MOTET_*` env and the warm stack's config, and a wake without it
leaves the seat as it was ([embeddings-rag.md](./embeddings-rag.md),
[memory-artifacts.md](./memory-artifacts.md)). Response: `success, method, error, note, snapshot_id, slot,
shelf, link, service, timings, outcome, volume_id, bundle, guest_mem_mib, mem_file_mib, oom_kills`; a start also gives `size_class`, `mem_mib` (the memory
committed to the seat: its class or explicit size) and `warm` (restored from the tenant's own version, not
a golden), which the control plane meters. `GET /shelf`:
`snapshots` (each with `bake_stale`, `pushed`, and for a warm version `size_bytes`, its allocated bytes on disk), `seats`
(each with `bake_stale`: it runs a build older than the host's, the bake it was restored from against
`current_bake()` by its role's disk and the guest overlay, `inventory.running_seat_is_stale`; a seat up
through a re-bake keeps its build, since the agent adopts running VMs at its restart), `stale_goldens`
(the host goldens, `HOST_GOLDEN_KINDS`, whose newest version is not cut from the current disks: a
re-bake under way; read from the same listing as `snapshots`, no second pass over the shelf), `volumes,
bundles, cpu_shares, stamp, admission, hardware, substrate, offers, shelf_sync`
(`shelf_sync.sealed`: since the agent started, the sealed pushes, the pushes skipped for no key, and the pulls refused
as `unreadable` or `not_sealed`, and the plaintext volumes read)
(`hardware`: the host's CPU model, logical CPUs, cores, sockets, memory,
shelf disk and kernel, read once per agent process; `substrate`:
`firecracker`; `offers`: what the host has for seats that need it,
`MOTET_FC_HOST_OFFERS`, comma separated, e.g. `gpu`)
(`valkey_handoffs`: the tenants whose Valkey this host's gateway has a hand-off for, awake or asleep; empty after a reboot).
`POST /shelf/gc`, `POST /shelf/forget` (`snapshot_id`, `volume_id`, and `fresh_volume`: the
volume's bucket copy is dropped only when this host's sync marker says it pushed one), `POST /shelf/push`
(`snapshot_id`, `volume_id`, `wait_seconds`, and the seat's `shelf_key` with the volume's `alias` and `volume_seal_gen`:
the confirmed generation, with `volume_seal_pending` the one going up;
without a key nothing is pushed and the answer says `no_key`; the volume named, or else the one the version pairs with,
is planned before anything is queued, a version carries it at that generation, and the answer's `volume_push` names it;
a push while that version is still queued with its key answers the version's generation and queues nothing more),
`POST /shelf/pull` (`volume_id`, the `snapshot_id` saved on it, `alias`, `shelf_key`, `volume_seal_gen`, `volume_seal_pending`:
fetches both from the bucket and starts nothing, what a move asks its target for; refused while a seat here holds the volume;
a version that cannot be had leaves the volume fetched alone),
`POST /tenant-valkey/handoff` (`tenant_id`, `asleep`, and `password` for an asleep one: a tenant Valkey sleeps
here, moved here or missing since a reboot, or it left; refused while it runs here; the answer's `gateway` is this host's gateway address),
`POST /shelf/drop-cache` (the page cache of the versions whose alias
matches the given patterns: their next restore reads from disk; the latency
bench's cold burst), `POST /bundles/build`. A linked role's start mints a link secret for the
seat's life and answers it in `link`. A workspace seat's `link` is `{host, port, secret, proof?}`, where the seat
listens for its owner on the slot network and `proof` is what its serving marker named this life
(`WORKSPACE_SERVING port=7788 proof=tls-psk`, read once the host has waited for it, kept as `link_proof` in the
seat's record across an agent restart; an owner never dials a link without it).
A workspace's wake payload also carries a marker key of its life's own (`marker_key`, kept as `marker_key` in the
seat's record, never on `/shelf`): its markers count only signed under it (`_marker_verified`), the proof is read
only from a signed serving marker, and a quiesce marker counts only when written after the host asked for the
hibernate (`_log_offsets`). Only a signed serving marker ends the start's wait, and a seat that signs none fails
its start. Any process in a guest can post a marker, so the slot's marker file is capped: past 256 KiB its server
takes only a marker signed under the life's key, up to 512 KiB, answers 429 for the rest, and the agent logs `seat
marker file full` once. A flooded seat with no marker key has only its console left to say it has quiesced; an MCP server seat's `link` is `{secret}` alone, since it serves its link
from Valkey streams and the host exposes no port for it. With `MOTET_FC_HOST_LINK_PORT_BASE` set a workspace
seat's `link` also carries `routable` (`host`, `port` on the
host's link address, a fixed port per slot of the two the slot holds, DNATed to the slot) and
`/shelf` reports `links.routable`. `GET /seats/{seat_id}/link` answers a running workspace seat's link from
the host's seat table: `{running: true, link: {host, port, secret, proof?, routable?}}`, the same addresses and this
life's secret its start answered, once that start has answered (a seat adopted across an agent restart counts)
and while no stop of it is under way; otherwise `{running: false, note}` with `note` one of `not_running` (no
such seat, or its VMM exited), `not_a_workspace`, `starting`, `stopping` or `no_link`. It is a read: it never
starts, wakes or restores a seat and adds or replaces no rule. It takes the agent token, never a seat's link
secret, and is how the platform reaches a workspace it did not start (the keep-awake renewal); a seat's own
secret stays off `/shelf` and the registry. `GET /healthz` is open and answers only `{"status": "ok"}`; `GET /status` (whether the vault key, resolve URL, gateway and guest secrets are configured, no values) and the rest need
`MOTET_FC_HOST_TOKEN` (the platform worker sends
`MOTET_LIFECYCLE_FC_TOKEN`).

**The substrate contract.** These routes are what the platform's seat
backend speaks to a host (`motet/core/distributed/seats/backends_firecracker.py`),
and the role rides as data: every start is `POST /lifecycle` with
`action: start`, the role's `shelf` and the role's fields, every hibernate
a `stop` with `hibernate: true`, and every other stop a `stop` (with
`keep_volume` for a seat that keeps its volume, which the host answers
`outcome: stopped`). A host that runs seats some other way keeps the
same routes and answers, reports its own `substrate` and `offers` on
`/shelf`, and is a host row naming that substrate; the platform's side of
it is one entry in `HOST_BACKENDS` ([seat-registry.md](./seat-registry.md)).

**A stop that keeps a volume asks the guest first.** For a `stop` with
`keep_volume` of a running seat with a volume, the agent clears the wake
payload, serves `hibernate.json` and waits for the role's quiesce marker
(signed, for a seat with a marker key) before it ends the VM, so what the
guest accepted is on the volume. It waits at most the request's
`timeout_seconds` (30 by default; the platform sends 30): a guest that does
not answer is logged (`seat stopped without its guest's quiesce`, and a
`stop_unsynced` line on the seat's log) and stopped all the same. A seat
still starting, or whose VMM has exited, is not asked, and neither is a seat
whose volume is being discarded. For a tenant Valkey the agent first has its
gateway quiesce the tenant, closing the connections still in use, so no write
is taken after the guest's sync; a gateway that answers no does not hold the
stop. A hibernate whose memory file cannot be written resumes its VM with the
guest quiesced, and a tenant Valkey there takes writes again. Such a guest
answers each newer `hibernate.json` (`entry._await_wake`): it writes its disks
and posts its marker again, so the next stop is as quick and keeps as much as
the first would have.

**What a host's own failure keeps.** Only a stop or a hibernate asks a guest.
A host that shuts down or reboots kills its VMs, and what a guest had not
written to its volume is lost: by Linux's writeback defaults about a
workspace's last half minute, and about a tenant Valkey's last second
(`appendfsync everysec`). Volume drives use Firecracker's default cache type,
`Unsafe`, which offers the guest no flush: a guest's `sync` or `fsync` reaches
the host's memory and not its disk, so a host that loses power or crashes can
lose about the last half minute even of synced writes. A volume's copy in the
bucket is made when its seat stops or hibernates, not while it runs: a lost
host takes what was written since.

**Connections.** The agent keeps an idle client connection open 5 s
(`KEEP_ALIVE_SECONDS`, uvicorn's `timeout_keep_alive`). The platform's
calls to a host share one pool whose idle connections expire after 2 s
(`AGENT_KEEPALIVE_SECONDS`), so no request goes out on a connection the
agent is closing; at equal values a start met a reset and no answer
(G402). The pool's keep-alive stays at least 2 s under the agent's, and a
unit test holds the two apart. A call that still raises is logged with
its type, the root of its exception chain and the traceback
(`lifecycle_firecracker_backend_exception`), and is not retried.

## Shelf

Shelf: one directory per snapshot version, `{alias}-{unix_ts}`,
`metadata.json` written last as the completion marker; an alias resolves
to its newest complete version. A record carries kind, tenant, kernel
and Firecracker stamps, rootfs image version, bake
stamp, drive path, size class. Kind, kernel, rootfs image, drive path
and the bake's `rootfs` stamp and `role` are required: a record without
one is never listed or restored (naming it by id is refused) and `gc`
collects it, and a golden is cut only from a baked disk. A restore
needs the kernel and Firecracker stamps to equal the host's (an empty
one is a mismatch). A running seat carries those disk fields
from the snapshot it was restored from (`seat.json` keeps them across an
agent restart), and its warm record is written from the seat, never
from a shelf lookup: a golden collected while the seat runs cannot
leave a record no restore can bind. A role's disk carries its image's
interpreter, CPython 3.14: the bake moves the image's `/usr/local` to
`/opt/motet/runtime` and the image's Debian `libssl`, `libcrypto`, `libz`
and `libzstd` into its `lib` (`bake/roles.py` `IMAGE_PYTHON_MEMBERS`), and
the guest unit runs `/opt/motet/runtime/bin/python` with
`LD_LIBRARY_PATH` naming that directory. Every other library the
interpreter loads (libffi, SQLite, bz2, lzma, readline, ncurses, uuid) is
the seed's Ubuntu 24.04 one. A new Python is therefore a new role image,
a new `rootfs` stamp, a rebake and new goldens, and a warm snapshot cut
on the old disk is stale.

**Base disks hold no Motet code.** A role's base disk is its
dependencies: the seed, the image's runtime without the installed
`motet_sdk`, the role's data and pinned members, its apt set and the
guest unit; `/app` is an empty directory on it. Its `rootfs` stamp is
over those alone. The runtime input is a content digest of what the bake
takes from the role's image (the packed tarball's hash in the lab), never
the image's id, so a build that changes only code moves no base stamp,
and a disk whose sidecar manifest carries the stamp is not baked and not
mounted: its bytes and its mtime stay. Motet's code is the host's **code
tree** (`<agent base>/code`: `motet/`, `config/`, `pyproject.toml`, the
documentation in `docs/developer_onboarding/` that a worker seat's
`core.docs_read` and `core.help` read, the
SDK and its `dist-info`, with the bytecode the image compiled), stamped
over its sources (the SDK's package and its version; what the installer
wrote inside the `dist-info` is not code). The worker role's bake writes it; every other role's
bake holds its own image to the same code and fails the provision when
it carries other code (images from two builds). In the dev loop
(`provision --src`) the checkout is every role's code: a role baked from
an image there takes the image's dependencies, its installed SDK
included, and the image's `/app` is not read. A role whose bake is
skipped while the host has a disk of it held to other code (or one that
still holds its own) fails the provision before any golden is cut; with
no disk of the role, its golden is cut from the worker disk or not cut,
as before. Each disk's sidecar
records that code stamp (`code.stamp`); it is not inside the disk. **A
golden cut installs the code**: before the guest boots, the cut writes
the tree into the golden's own copy of the disk (`/app`, and the SDK
into the disk's `site-packages`), then the host's seat package
(`MOTET_FC_HOST_GUEST_ENTRY_SRC`). A cut refuses a
tree whose stamp is not the one its disk's sidecar records, and a disk
that still holds its own code. The golden
records the **overlay stamp**: the code stamp joined with the seat
package's digest, one value per host (`current_bake()["overlay"]`, read
from the worker disk's sidecar, so a host that pulled its disks agrees
with the one that cut the goldens). A code change therefore bakes no
disk, cuts every golden again (a tenant Valkey's too, though its seats
follow only its pin) and marks running seats and warm snapshots stale.
The cut is the only place code is written: every start restores a
golden or a warm snapshot, and a restore overlays nothing. A restore
copies the image its snapshot records; when that image is not on the
host, a base disk without code never stands in for it and the start is
refused.

**A delta is bound to its base disk's bytes.** A bake is not
reproducible: baking the same inputs again gives the same `rootfs` stamp
and other bytes. Each bake therefore hashes the disk once it is
unmounted and writes the sha256 on the sidecar (`content.sha256`, the
disk's content id); the id is taken off before the disk's bytes change
(a bake, a pull that replaces the disk) and a sidecar without one gets
it at the next provision. `host_stamp()` carries the ids (`base`), so
the published stamp id names the bytes. A warm version's image pushed
as a delta records the content id of the base it was cut over (`base`),
and its object's key carries it; it is rebuilt only on a host whose
base disk of that role has that id. Any other host, and a delta that
names no id, refuses the pull as a stamp mismatch and the start takes
the golden, which also covers a role that follows its pin and is not
stale by its disk. A base disk with no content id gets no delta: its
images are pushed whole.

**Golden cuts.** A provision decides which goldens to cut from one
listing of the shelf, taken before the first cut, and cuts them through
the agent's `create_golden`. A cut boots in a reserved golden slot, never
a seat's: `MOTET_FC_HOST_GOLDEN_SLOT` (250), and with
`MOTET_FC_HOST_GOLDEN_PARALLEL` (1 by default, up to 8) that many slots
counting down from it, one per concurrent cut. The serving agent keeps
seats out of the same range, so it runs with the same value; a cut
refuses a slot outside the range or one where a VM answers on its API
socket (a socket file nothing listens on is a killed cut's, and the next
cut replaces it). What
concurrent cuts share on the host (network rules, set up and torn down,
the bundle placeholder, volume templates, the disk copy and its
overlays) is handled one cut at a time; the boot, the wait for the golden marker and
the snapshot run side by side. The first failed cut fails the provision:
no further cut starts, the running ones finish, and a failed cut removes
its own version, so no half-written golden is the newest of its alias.

Goldens are `Full` snapshots of a
booted VM, hole-dug at write (`MOTET_FC_HOST_GOLDEN_DIFF` cuts a `Diff`
of the booted VM instead, the same allocated size), cut with the host's
CPU template when `MOTET_FC_HOST_CPU_TEMPLATE` names one. A fleet bakes
once: with `MOTET_FC_BAKE_MODE=publish` a host publishes its base disks,
and the newest current golden per alias with its image under `<MOTET_FC_RUNTIME_S3>/bake/<stamp>/`; with
`MOTET_FC_BAKE_MODE=pull` a host fetches that set instead of baking and
cutting, refusing a stamp whose Firecracker, kernel or CPU template
differ from its own. Both move `MOTET_FC_BAKE_PARALLEL` files at once
(4 by default, 1 to 16), each through its own single-threaded `zstd`,
so a republish puts up the same bytes at any setting and the bucket's
checksum skip holds; the owner of an object several paths share is
claimed in bundle order, so the manifest is the same too. A file that
has not changed since an earlier stamp's publish (same size, mtime and
inode: a base disk after a code-only deploy) is not compressed or
uploaded again; its object is copied inside the bucket from that stamp's
prefix, so every prefix is complete, and a host that already holds the
file skips it by its `.pulled` checksum. The stamp id is a digest of
the host's stamp, base disk content ids included, so a disk baked again
to the same `rootfs` stamp publishes under another id: the base disks
under a prefix never change, and a base disk without a content id is
not published. A pull lands
in four waves, each whole before the next starts: the base disks,
their bake manifests, then every other file (a golden's image is
rebuilt from its delta only over a base whose `.pulled` marker holds
the object the manifest names), then each golden's `metadata.json`. A
file lands under a `.pulling` name and is moved into place before its
`.pulled` marker is written; a failed file leaves neither, and the
first failure fails the publish (before its manifest and `current`)
or the pull (before the next wave). Every host on the same stamp
restores each other's snapshots. **The shelf beyond one host** (`shelf_sync.py`): with
`MOTET_FC_RUNTIME_S3` set, the agent pushes each warm version after the
hibernate answers, on threads of its own and never on the release's path
(and never against a start or a hibernate's memory write: while either
runs, the pushes start no new command, their running `zstd` / `aws` are stopped and continued after,
and the image delta waits between chunks),
under `<prefix>/shelf/<alias>/<id>/` (the two files zstd-compressed,
a manifest with the record and the host's stamp), the rootfs image the
version names once under `shelf/images/` as a delta over the role's
base disk (keyed by the image and that disk's content id), and a workspace's volume under `shelf/volumes/<volume_id>/`;
the bucket keeps the newest version per alias, and a workspace
release, a `forget` and a retire drop from it what they drop locally.
Up to `MOTET_FC_HOST_SHELF_PUSH_PARALLEL` pushes run at once (4; at
least 1). A job holds its alias and the volume it reads or deletes while
it runs, so one alias's or one volume's pushes and deletes run one at a
time, in the order they were queued, and jobs of other aliases overlap. A
push a request waits for (`POST /shelf/push` with `wait_seconds`: a move, a
start on another host) runs before the queued ones no request waits for. A
rootfs image several versions name is uploaded once: the other pushes
wait for it and find it in the bucket. `/shelf` reports `running`,
`parallel` and the running jobs in `busy`.
The push queue holds one version per alias: a queued version whose
alias has a newer one submitted is skipped, and a version the
hibernate's gc collected before or during its push is skipped with no
manifest written (not a failure; objects it already uploaded sit under
an older id, which the alias's next push prunes).
A start carrying `snapshot_hint` restores that version, pulling it
first when the shelf lacks it (image, volume, files, `metadata.json`
last, every object verified, a foreign stamp refused); a hint that
cannot be had, is stale, or pairs with another volume falls back to
the alias; for a workspace or tenant Valkey it falls back to its class's
golden with its volume, never to an older version on this shelf, whose
memory is older than the volume. A start of a workspace or tenant Valkey says whether the volume's
newest copy is this host's own (`volume_local`,
[seat-registry.md](./seat-registry.md)), and the host settles its file before
it opens anything (`ShelfSync.settle_volume`). Its own newest copy is opened as it is.
Otherwise the file serves only as the bucket's newest copy, unwritten since
its push or pull; any other file is deleted when the bucket has it, or set
aside when it holds writes no push took (renamed `<volume>.aside-<time>`,
logged at error as `shelf_volume_set_aside`, deleted after a day), and the
bucket's is pulled. With no copy anywhere, one is made from the template
(a `fresh_volume` always is, and is never pulled). A version's memory runs
only on the volume it was written with: its directory keeps the file's time
and size from then (`.volume`), and a version whose volume is another one now
gives way to the golden with the volume. A version pushed after its seat ran
again says so in its manifest (`paired`), so the host that pulls it takes the
golden too. A push of a volume the platform confirmed at a later generation
than this host's copy uploads nothing (`superseded`), and one a seat holds is
refused (`volume_in_use`): its release pushes it. Each
snapshot and volume on `/shelf` says whether it is `pushed`. A restore loads with dirty-page tracking on, and a
hibernate of a tracked seat writes a `Diff` (the pages changed since the
restore) and builds the version's memory file from its base and that
diff in one sequential pass, inside the hibernate gate: an ordinary full
file, contiguous, its own blocks, hot from the write, `base` on the
record. The write is the version's allocated size (a worker's is about
450 MiB against its 2 GiB class), not the diff's, because a file that
shares the base's blocks is fragmented and cold for the wake. A restore
reads its memory file once more before the load for the case where it
went cold. A seat restored without tracking, or a failed build, writes
`Full` and digs its holes. A file pulled from the bucket (a bake set's
goldens and images, a version from another host) is decompressed through
`write_sparse`: only the 4 KiB pages that hold data are written, into a
file kept sized ahead of the writes, so it takes the disk the host that
cut it spends. (`zstd --sparse` on XFS leaves the speculative preallocation
of each extending write inside the file as unwritten extents, which take
disk and which `fallocate -d` cannot see.) An image rebuilt from a delta is
written over a full-size copy of its base and dug with `fallocate -d`.

**Stale warm snapshots.** A warm snapshot is stale when its bake differs
from the host's current one (`inventory.bake_is_stale` against
`current_bake()`): the `rootfs` stamp of its role's disk, or the
overlay stamp (Motet's code and the seat package) when the host has one;
a tenant Valkey follows its image pin instead of either. It is the test `/shelf` reports as
`bake_stale` and the one a start applies. `/shelf` also reports stale a
version whose recorded disk image is not on the host when the role's base
disk cannot stand in for it (a seat that ran past the cleanup of its image
and hibernated after): a start passes over it the same way and takes the
golden with the seat's volume. `motet-firecracker gc` with no agent listening
(its timer fires while the agent restarts) keeps what every seat recorded on
the host was restored from, and sweeps nothing when a record cannot be read. A start never restores a
stale version: it takes the role's golden. The host keeps no stale
version it can drop:

- **At the start that passes it over** (`_restorable_warm`, every role's
  branch of `_resolve_snapshot`): the version's shelf entry and files go,
  and its bucket copy through the push queue (`delete_version`), so the
  seat's next hibernate starts clean.
- **In the collector** (`gc_shelf`, `Inventory.gc`), for the versions no
  start visits: an instance per conversation nobody reopened, a seat
  whose id changed, a tenant that never came back. The collector also
  keeps, per alias, only the newest version, removes directories that
  never completed, then the `rootfs-*.ext4` images no kept record names
  (a stale version pins the image of the build it was cut on, so the
  images go in the same pass), volumes nothing holds, and `.pulled`
  markers: one goes with the image it marks, and a marker in the
  snapshots root whose file is absent is removed. A staging folder under
  `shelf-stage/` that no running push or pull holds and that has not
  changed for ten minutes goes too (`ShelfSync.gc_stage`); the agent's
  start removes every one, since nothing holds them yet. `dry_run` answers the same lists (`deleted`,
  `stale`, `markers`, `volumes_deleted`, `stage_deleted`) and removes
  nothing, on the host or in the bucket.

Both drop only a tenant's version of a role with no volume (worker,
MCP server, bundle, media, device broker), never one a running
seat was restored from, and only while a golden of the version's role on
this host is cut from the current bake: between a re-bake and its recut,
or on a host that cannot read its own stamps, nothing is judged. A
workspace's and a tenant Valkey's version pairs with a volume and is
never dropped for its build; the platform's idle sweep retires those
([seat-orchestration.md](./seat-orchestration.md), Idle policy). The
collector runs when a provision that changed a disk or a golden ends,
daily from the host's `motet-fc-gc.timer`, and on `POST /shelf/gc`; a
hibernate collects only its own alias's older versions. The platform
follows the shelf: the reconcile marks the dropped copies gone in the
snapshot inventory and retires a hibernated record whose version no
shelf and not the bucket holds ([seat-registry.md](./seat-registry.md)),
and a start whose hint names a version the host no longer has resolves
the alias and restores the golden.

**A copy whose seat left.** A workspace or a tenant Valkey that moved to, or
woke on, another host leaves its volume and versions here. The platform's
reconcile names those volumes with the generation the bucket has confirmed
(`POST /shelf/left`, `drop_left_volumes`). A copy not written since it was
synced, at that generation or an older one, goes with every version saved on
it. One written since is set aside for a day, as above: it lost to a newer
copy. One a seat
holds, a start is opening, or newer than the bucket's, stays. The bucket is not
touched. A host that was down while the workspace or organization was deleted
keeps its copy when it returns: nothing names the volume any more, so no pass
judges it.

**Deleted objects.** Every install turns the artifact bucket's versioning on
and sets its one lifecycle rule (`s3_bootstrap.ensure_artifact_bucket`): a
deleted or replaced object's old version stays for 7 days, when it can be
restored, then goes.

**The runtime bucket's retention** (`bucket_gc.py`, `motet-firecracker
bucket-gc`). What the bucket gains outside any alias's push, no host's
collector reaches: a bake set per publish, an image per version an
alias's push pruned, a version whose push never finished, versions of a
removed role, and bundle disks. One host per prefix removes them, the one
that publishes the bake set (`MOTET_FC_HOST_BUCKET_GC`: `off`; `dry_run`,
which only reports; `on`), from the daily `motet-fc-gc.timer` after the
shelf's own collect. The deployer writes the setting
(`firecracker_host._bucket_gc_mode`): `off` on every other host, and on that
one what the env says, else `on` when the bucket's versioning is on and
`dry_run` when it is not (a delete there would be final) or cannot be read. It judges by two kinds
of record under `<prefix>/retention/`:

- `hosts/<host>.json`, which every agent writes as it comes up and at each
  collect that is not a dry run: its bake stamp id (`stamp_id` of
  `host_stamp()`), the goldens on its shelf, the versions its running
  seats were restored from, and the bundle disks its seats and shelf
  records bind (`host_usage`). A record more than 14 days old names
  nothing.
- `bundle-disks.json`, which the platform writes hourly
  (`imf.seats.bundle_disks`, `motet.core.bundles.disk_retention`): every
  disk a package version in any owner's bundle registry names (its exec
  image, an `mcp` version's server image, a hosted bundle's worker
  packages), whether or not an install runs it, and each pinned image
  stack's.

It keeps, of the bake sets: `bake/current`, each stamp a host record
names, each set whose manifest lists a golden a host record holds or a
running seat was restored from, and for a rollback the newest three
complete sets or every complete set published in the last seven days
(`BAKE_KEEP_SECONDS`), whichever is more; a set with no manifest is an unfinished publish. Every set's
objects are complete on their own (an unchanged file is copied inside
the bucket at publish), so removing one never breaks another. Of the
shelf: every version with a manifest whose kind is not retired
(`RETIRED_KINDS`, the MCP manager's `manager`), every image such a
version's manifest names, an alias while it has a version, and the
volumes (the platform retires those). Of the bundle disks at the
prefix's root: those the platform's list or a host record names. A
stopped workspace needs neither to name a disk: it has no seat or version
on the host, and its next start names its stack's (or bundle's) current
disk, which the platform's list names. A hibernated workspace's version
names the disk it ran on, which its host's record keeps. Nothing
changed within a day is removed (a bundle disk: two days), since a
publish or a push writes its objects before the manifest that names
them. Manifests go before the objects they name, so a pull never starts
on a set or version part way gone. Each part fails closed: a listing that
fails stops the run; a manifest that cannot be read keeps its set or
version and stops the image prune; a host record that cannot be read, or
a `bake/current` naming no listed set, stops the bake prune; no platform
list, one more than two days old, or one naming nothing stops the bundle
prune. A version whose image went between a push's existence check and
its manifest pulls without it and the start takes the golden; the
alias's next push uploads the image again. As the agent comes up it
queues its local bundle disks for the bucket, less those the platform's
list leaves out that are two days old or more, so the retention's work is
not undone. The retention never touches a host's local files.

**Sealed in the bucket.** What a push sends to the bucket is sealed under
the seat's shelf key (`shelf_seal.py`); the host's own shelf is not. The
platform mints one random 256-bit key per seat identity the first time
it starts a seat of it, wraps it under the seat's tenant KEK (a tenant
Valkey's own start reads that KEK from the vault record while the
Valkey sleeps) and sends it unwrapped with each start ([auth-oauth.md](./auth-oauth.md), Seat shelf
keys); the agent never holds a KEK and never asks for a key. The memory
file, the machine state and a volume are compressed, then sealed: a
header (`MSHELF1`, a random 16-byte salt, the chunk size), and AES-256-GCM
over 1 MiB chunks under a subkey per object,
`HKDF-SHA256(key, salt, "motet-shelf-v1|<alias>|<object path under shelf/>")`,
each chunk's nonce an 11-byte counter and a last-chunk flag, each chunk
bound to the header. A truncated, reordered, spliced or extended object,
another key, another alias or another object's path fails a tag. Rootfs
images are not sealed. The manifest (a version's and a volume's) records
`sealed: {v, key_id, wrapped}`: the key's id and wrapped form, never the
key; each file's `sha256` is the sealed object's, which the bucket's
checksum skip and the pull's content check use as before. A push
compresses into one staged file and seals it into another (the gate is
offered a pause per chunk); a pull downloads the sealed object, verifies
it, and opens it straight into `zstd -d` and the sparse writer, with no
staged plaintext. A hibernate hands the seat's key to its push queue
entry, which drops it when the push ends; a pull uses the key of the
start that asked for it.

**Signed boot manifests.** A host boots nothing from the runtime bucket
that the platform has not signed (`motet_firecracker/boot_signing.py`).
The bake set's manifest (`bake/<stamp>/manifest.json`: the base disks and
goldens) and each bundle disk's (`bundle-<hex>.sqsh.manifest.json`) carry
an ECDSA P-256 signature beside them (`<manifest>.sig`), made in AWS KMS
with the stack's boot-signing key (`alias/<prefix>-boot-signing`) over the
manifest's canonical JSON (keys sorted, no spaces, sent as its SHA-256
digest). The key never leaves KMS and no host holds it: the deployer signs
the bake set right after the main host publishes it at a golden cut
(at `enable-firecracker`, before any seat
host pulls it), and the platform workers sign each bundle disk the host
pushes when the platform publishes it (`motet/core/security/boot_signing.py`,
`build_bundle_disk`), as the IAM user `<prefix>-boot-signer`, which may only
`kms:Sign` with that key and whose access key only the platform workers'
Compose services get (`/opt/imf/boot-signing.env` on the main host). Every
host has the public key at `/etc/motet/boot-signing.pub`
(`MOTET_FC_HOST_BOOT_SIGNING_KEY`). A pull checks the signature before it
uses the manifest, and the bake pull also that the manifest is the stamp
it asked for; a missing key file, a missing signature or one that does not
verify refuses the pull and nothing from it reaches the shelf. The
manifest names each file's SHA-256, which the pull checks as before. A
publish the platform cannot sign (no key configured, KMS refusing) fails.
A warm version's manifest (its record, files, rootfs image and volume)
carries a MAC under the seat's shelf key instead
(`HMAC-SHA256(HKDF(shelf_key, "", "motet-shelf-v1|<alias>|manifest.json"))`
over its canonical JSON, `manifest_mac`), since every host writes those at
hibernate: a pull refuses a version whose MAC is missing or wrong before it
downloads anything, and the start takes the golden. **What this costs.**
A compromised main host can still sign (it runs the platform workers); a
seat host, a stolen host key or anyone else who can write the bucket
cannot change what a host boots. Every deploy and golden cut signs; a host
with a bad or missing signature starts nothing from that bake set or disk
until it is signed again, and a disk built by hand for a test needs the
platform to sign it too. The key costs about $1 a month and $0.15 per
10,000 signatures.

A sealed object that does not open is never treated as absent
(`ShelfUnreadable`, logged at error as `shelf_version_unreadable` or
`shelf_volume_unreadable` with the alias, the version or volume, the
key id and the cause): a start without a key, a key id other than the
manifest's, or a failed tag. A version is refused and the start takes the
golden: a warm version is a cache. A volume fails the start: it may be
the only copy of a workspace's files, and a blank volume in its place
would read as data loss. A version in the bucket without `sealed` is
refused too (`not_sealed`, warning). A volume manifest that cannot be
read (any S3 error but a 404, or a body that is not a JSON object) fails
the pull (`manifest_unreadable`, error) and so the start; only a missing
manifest is `absent`, which makes a new volume from the template.

**A volume's generation.** A volume's sealed copy has a generation, in its
manifest (`generation`) and in its subkey's name
(`<object path>@g<generation>`), so a copy cannot be opened as another
generation. The platform keeps two generations per volume, whatever seat
record holds it ([auth-oauth.md](./auth-oauth.md), Seat shelf keys): the
confirmed one, which a host has reported as the bucket's copy, and a
pending one, which a release's push is going up at. Every start sends both
(`volume_seal_gen`, `volume_seal_pending`). A pull refuses a copy outside
that range (an older copy put back: `another generation`) and, with one
confirmed, a copy with no seal (`seal stripped`), both before anything is
downloaded; with none recorded it takes the generation the manifest names.
A push that never lands (it failed, or its host died) leaves the bucket at
the confirmed generation, which every host still accepts: no failed push
loses the last good copy. A release plans its volume's push before it
answers (`ShelfSync.plan_volume_push`): `unchanged` when this host's copy
is already in the bucket sealed at the generation it was given (its sync
marker names the key id and generation), else `queued` above it. `/shelf`
reports each volume whose local copy is the bucket's sealed copy, not
written since, as `sealed_gen`, and the platform's observation of it
confirms that generation.

A volume with no seal and no generation confirmed is read until the
plaintext cutoff (`shelf_volume_plaintext_read`, warning), and its sync
marker then names no key, so its next push seals it even when unchanged.
The cutoff is the fleet's, one value in the bucket
(`<prefix>/shelf/plaintext-until.json`, `{"until": "YYYY-MM-DD"}`, inclusive)
that every agent reads when it starts and again every 5 minutes, so a
running agent follows a change without a restart. The bucket's value wins.
Only a fleet with none (its first sealing agent's start) gets one written:
the deploy's `MOTET_FC_HOST_SHELF_PLAINTEXT_VOLUMES_UNTIL` when it is a
date, else that start plus seven days. A deploy value that differs from the
bucket's is logged at warning and ignored; the fleet's date changes only
with `motet-firecracker shelf-plaintext --set-until <date>`. A host added or
rebuilt later reads the fleet's value and opens no new window. A date
already past ends plaintext reads; a bucket that cannot be read, a value
that is not a date, or a value gone from the bucket (a running agent never
seeds one) leaves no cutoff, which ends them too.
None of these stops the agent. `/shelf` reports it
(`shelf_sync.plaintext_until`). Past the cutoff, a sealed volume whose
start names no generation (the platform lost the volume's entry) is
refused as well (`no generation recorded`), rather than taken at whatever
generation the bucket holds; a host that holds the copy confirms its
generation again through `sealed_gen`.

A seat that ran without a key (the platform could not unwrap one, or the
agent adopted it across a restart: the key was in the old agent's memory)
restores a local copy as usual, and its pushes push nothing
(`shelf_push_no_key`, `shelf_volume_push_no_key`, warning): its version
stays on its host, and the release answers `volume_push: no_key`, which
the platform pushes again through `/shelf/push` with the record's key. A
re-ensure of a running seat that carries a key gives it to the seat. `motet-firecracker shelf-plaintext` lists the bucket's
versions and volumes whose manifest has no `sealed` (and the manifests it
could not read); `--delete-versions` deletes those versions and keeps the
volumes.

**What survives an agent restart.** A push lives in the agent's memory,
with the seat's key, so the queue does not survive the agent. What does
survive is the record that the push is owed. Every version or volume queued for the bucket is
owed until its push ends: one file per push under `<base>/shelf-owed/`
(`shelf_owed`), holding the version or volume, the seat that released it,
the alias, the planned volume generation, the key id, when it was queued,
and whether the push had begun writing its manifest (`phase`). The file
holds no key material, is written whole (fsynced, renamed, folder fsynced),
and is named only from a kind (`version`, `volume`) and a plain identifier.
A push that lands, is skipped, or is superseded removes it; one that fails
keeps it.

- **At the start** (`ShelfSync.recover_owed`, after the adoption and before
  anything is served) the agent empties `shelf-stage/`, removes temporary
  owed files a dead agent never renamed, and reads the owed files. It
  settles each from local records alone, and never reads the bucket: a
  version gone from the shelf or a volume gone from the host, a volume a
  running seat writes (that seat's release queues its own push), and a push
  whose marker (`.pushed`, or the volume's sync marker at the owed
  generation) says the bucket has it. It logs
  `shelf_push_owed_at_start count=N seats=…` (warning when N > 0).
- **What is left waits for the seat's key.** `/shelf` lists it under
  `shelf_sync.owed` (`count`, `waiting_for_key`, `due`, `at_start`, and 50
  `entries`, the due ones first, each with its seat id and `submitted_at`).
  The platform's host observation answers every due one from a released
  seat record on this host: it sends the record's key through `/shelf/push`
  (with `seat_id`) and counts it sent only when the host queued the push
  (`queued_now`, `already_queued`) or found it in the bucket. A push no
  record can key is dropped with `POST /shelf/owed/drop`, carrying the
  `submitted_at` it decided on; the host refuses a drop of a push queued
  again since (`note=changed`). No record can key a push when there is no
  record, the seat runs again, the record is on another host, it names
  another version or volume, or it has no key stored. The local copy stays.
  A push that fails, or a key that does not come or does not open, waits
  30 s, then twice as long each time, up to 15 minutes. A seat adopted
  without a key whose hibernate pushes nothing is owed the same way.
- **`/shelf/push` holds an owed push to what it was queued with.** It
  refuses a key whose id is not the owed one, or a seat id other than the
  owed one (`note=mismatch`). It queues nothing for a push already queued
  with its key (`already_queued`: a second platform process). Before
  planning, a push that had begun its manifest is settled from the bucket
  (`settle_from_bucket`, one manifest read on the request): one that landed
  plans as already there.
- **An interrupted push is safe to run again.** A version's manifest is
  written last, so objects without one are not a version (`not_published`).
  A version whose manifest landed before its marker is settled when it runs
  again, and its alias is pruned then. A volume's object is overwritten in
  place before its manifest, so a pull in between fails its checksum
  (`verify_failed`) and writes nothing until the retry lands. A volume copy
  in the bucket at the push's own generation, under its key, from bytes not
  written since (`mtime` at or before the manifest's `pushed_at`) is this
  host's: the marker is written and nothing is uploaded. Push commands run
  under `setpriv --pdeathsig KILL` (probed once per agent; a fallback is
  logged as `shelf_push_no_death_signal`), so an upload never outlives the
  agent (`KillMode=process` stops only the agent) to overwrite the retry's
  object.
- **A volume a seat holds is never pushed** (`VolumeInUse`, settled). A
  running or starting seat on this host (a start's placeholder is in the
  seat table) holding the volume when the push starts, or again after it
  read the volume, or a file whose mtime changed across the read, means
  nothing is uploaded. That seat's release pushes it.
- **A push the bucket has moved past is not made** (`ShelfSuperseded`,
  `shelf_push_superseded`, warning; `shelf_sync.sealed.superseded`). That is
  a version whose alias's `current` names a newer one, or a volume sealed
  above the push's generation, or at it under another key or from other
  bytes (another host took the confirmed copy and pushed since). This
  host's copy stays as it is. A version refused so still sends its volume,
  which its own generation judges; `/shelf/push` answers
  `version_note: superseded`.
- **An orderly stop** (the unit's stop or restart) takes no further job and
  leaves the queue owed (`shelf_push_stop`, warning): a deploy does not
  wait on uploads. The push in progress dies with the agent and runs again
  after the start.

## Size classes, slots and admission

Size classes (fixed at golden cut, `bake/roles.py`): `xsmall` 256 MiB/1
vCPU (a tenant Valkey: `maxmemory` 150 MB leaves its AOF rewrite's fork
room), `small` 512 MiB/1, `medium` 1024/2, `large` 2048/2, `xlarge` 3072/4. A role's class is
sized to its peak, not its quiet footprint, because it is the memory file
every hibernate writes: the worker is `large` (Chromium for
`http_get_browser` is the peak), MCP servers `small`
unless the server's `server.yaml` names its class with `x-seat.size_class`.
An MCP server seat's goldens are one per class in
`MCP_SERVER_GENERIC_CLASSES` (`small`, `medium`, `large`), cut on every
host; a start that names no mcp bundle version disk, or a class outside
those, is refused. A workspace's and a tenant Valkey's goldens are one per
class too (`class_volumes`: `workspace.{small,medium,large}`,
`valkey.{xsmall,small,medium,large,xlarge}`), each cut against a volume of the class's
size. A bundle seat's goldens are one per class with no volume
(`size_classes`: `bundle.{class}`), cut for the classes the operator offers
bundle seats (`MOTET_FC_BUNDLE_CLASSES`, default `medium,large`; `xlarge`
when added); a bundle start in a class the host does not offer is refused.
The device broker runs the bundle's disk on its own `device_broker` golden,
in `medium`. No golden attaches a shared drive: a role's drives
are its root, its volume and its bundle placeholder, and the guest finds
a volume and a bundle disk by type and label, never by device name. CPU share is a transient
systemd scope per Firecracker process (`motet-seat-N.scope`,
`CPUWeight=` from `cpu_weight`, tier weights in
`MOTET_FC_TIER_CPU_WEIGHTS`), made by `systemd-run --scope` at launch and
outside the agent's unit cgroup so seats outlive the agent (ADR-0154 §12).
The agent's unit and the Valkey gateway's container set their open-file
limit (65536) instead of inheriting the distribution's: the gateway holds
two descriptors per seat connection, and every MCP server seat keeps
connections of its own to it, which passes Ubuntu's default 1024 in a wake
burst. `enable-firecracker` writes the gateway's env
(`/etc/motet-valkey-gateway.env`): `MOTET_REDIS_URL`, its login to the
platform Valkey (a seat host's points at the main host's mesh address),
the hand-off directory the agent names each tenant Valkey in
(`MOTET_VALKEY_GATEWAY_TENANT_VALKEY_DIR`, `/run/motet-tenant-valkeys`),
the control socket the agent quiesces one through
(`MOTET_VALKEY_GATEWAY_CONTROL_SOCKET`) and how many gateway processes
the unit's container runs (`MOTET_VALKEY_GATEWAY_PROCESSES`: the deploying
shell's or the stack file's, else 8; a seat host takes the main host's;
about 0.7 GiB of memory at 8 against about 0.2 GiB at 1); seats' tenant
keys go to their tenant's Valkey ([seat-access.md](./seat-access.md), Two
upstreams; Several processes). The open-file limit applies to each
gateway process.

Each seat gets a network namespace `motet-fc-{slot}` reproducing the
snapshotted guest address, a veth uplink with NAT (slot `n` holds the /30
at offset `4n` of `10.{octet}.0.0/16`: the host end, then the namespace
end; a host runs seats in slots 1 to `MOTET_FC_HOST_MAX_SLOT`, 1023 by
default and at most 16383, less the golden slots, and refuses a start
with none free as `no_capacity`; an agent that starts ends a running seat
whose namespace does not hold its slot's address), a private mount namespace, and a reflink copy of its role's disk
bound over the baked path. Concurrent hibernates pass a gate
(`MOTET_FC_HOST_HIBERNATE_CONCURRENCY`, default 2; a role a caller may
wait on, such as a worker, ahead of the linked roles, MCP server and
workspace, whose releases nobody waits on). A hibernate's answer carries its `timings`: `quiesce_s`
(the guest's drain to its marker), `console_quiet_s`, `gate_wait_s` and
`write_s` (pause and memory file), and the answer carries
`guest_mem_mib` (the guest's `/proc/meminfo` at quiesce, from its quiesce
marker) and `mem_file_mib` (the memory file's allocated MiB, after its zero
pages are dug out). A start's `timings` carry
`prepare_s` (a stop in flight, the snapshot, admission), `volume_s` for a role with a volume,
`slot_s`, `identity_s`, `rootfs_copy_s`, `spawn_s`, `restore_s`, `listen_s`, `link_s` for a linked
seat and `start_s` (the whole start on the host, from the request), with
`gate_s` (the wait for the push gate before the start ran), the parts of
`prepare_s` (`stop_wait_s`, `resolve_s`, `admit_s`) and of the copy
(`unlink_s`, `clone_s`), and `queued_s`, how long the request waited at
the agent before its handler ran: the token check and the handler are
synchronous and each takes one of the server's 40 worker threads, which
a start holds until its seat is ready, so a burst of starts larger than
the pool waits there, outside `start_s`. The agent's `seat started` line
carries every step and `start_s`, and a `lifecycle start` line
`queued_s`. The timings also carry
`overlay_s` (the overlays, inside `rootfs_copy_s`: 0 on a start, since
only a golden cut overlays, and the cut logs and returns its own
`overlay_s` and `cut_s`). `rootfs_copy_s` is a clone of the image the
seat's snapshot names, and clones of one file run one at a time, each
for a time that grows with the number of extents the file is in; a burst
of starts from one golden queues there. So a golden cut puts its disk on
the shelf as a full copy written in one pass (`_shelve_golden_image`,
logged and returned as `image` `rewritten` and `image_s`), not as the
disk its boot wrote, which is a clone of the base disk rewritten block
by block: on dev-ovh a worker image was in 4,144 extents as cut and 46
as a full copy, and a clone of it held the next one for 0.20 s against
0.10 s. The copy shares no blocks with its base disk, so a golden takes
its full allocated size on the shelf; when it cannot be made the disk is
kept as cut (`image` `moved`, a warning). A host that pulls an image
rebuilds it in one pass already. An overlay's unmount writes its filesystem back, never
the whole host, and a busy unmount is retried for about 2 s. The seat
package overlay writes only files whose bytes differ (a
module the seat package replaces loses the code tree's bytecode, which
is unchecked against its source), and a restore overlays nothing: the
snapshot's disk already holds the code it was cut with, and a rewrite
under the restored guest would leave its cached inodes on freed blocks (a module first imported after the wake read as
NUL bytes on dev, 2026-10-03). A seat whose VMM exits on its own after its start answered is retired by
the agent within `MOTET_FC_HOST_REAP_S` (2 s; console `seat VMM exited; seat
retired` with the VMM's last words), so it gives back its slot and its class
memory; a seat starting or stopping is left to that call. The same pass bounds each VM's console file (`console_file.py`): one that holds
over 16 MiB has all but its newest 8 MiB freed in place, its length and every reader's offset unchanged (on XFS a file still
being written takes up to about twice what it holds, in space set aside past its end). The
limit is checked once a pass, and not while no agent runs. The agent reads at most the last 1 MiB of a console for a marker or an
exit, and the seat log collector at most its newest 8 MiB a read. When the exited seat's state is a volume (a workspace, a tenant Valkey), the agent holds the volume, deletes the seat's warm versions and queues the volume's push: a memory file from before the volume's last writes is never resumed on it, and the next start is the golden with the volume. A guest whose seat process ends, however it ends (an error that leaves the listen, a kill for memory), restarts itself (`FailureAction` and `SuccessAction` `reboot-force` on its unit, `bake/driver.py`), which ends its VMM, so a seat with nothing serving in it is retired the same way and the platform starts another when work asks for one. A start or
hibernate that waits for its guest's marker ends at once when the seat's
VMM exits (a KVM entry failure after a restore), naming its last console
lines, instead of waiting out the timeout. The snapshots live on the
host's root volume: on EC2 a gp3 volume provisioned at 500 MiB/s and 6000
IOPS, which a cold restore reads and a hibernate writes at. After each hibernate the alias's older versions are
collected; orphan slot disks are swept at `serve` when no Firecracker
process is alive. `admission` on `/shelf` reports committed class memory
against host RAM and the host's vCPU count (`host_cpus`), which the fleet
ranks hosts by (seat-registry.md).

A start past the host's admission caps (committed 2.5 x RAM, resident
55 % of RAM by default) is refused with `note=no_capacity` (ADR-0154 §8).
The check runs on every start and asks only what the caps bound
(`vm_admission._load`): each running seat's class is on the seat, so
committed memory is a sum in memory, and what the seats hold is one
`/proc` read a seat. It does not build the `admission` report, which
also reads every shelf entry for the tenant versions and the disk for
its free space; built on every start, that took 0.2 to 0.6 s a start in
a 50-tenant burst and more the more seats the host ran (`admit_s`,
dev-ovh, 2026-11-20). A refusal carries the report.
With `MOTET_FC_HOST_JAILER=1` (the EC2 deployer's default) the agent
launches each seat through the jailer: an unprivileged user in a chroot
per slot (`jail.py`).
