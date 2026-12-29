# Seat access

What a seat holds and what it may reach: no database credential, egress
by role, the link secret, vault leases and the Valkey gateway. Roles and
the seat protocol are in [seats.md](./seats.md).

## Database and egress

A seat holds no database credential: the host agent forwards no
database URL into identity or resume, egress opens no database port
from one, and a guest that is handed a `postgres_url` ignores it
(`IDENTITY_POSTGRES_URL_IGNORED`).

Egress is by role (ADR-0154 §11, `motet_firecracker/egress.py`): a
chain in the slot namespace allows a worker its identity endpoints, DNS,
the internet and the seat fabric (its workspace seats' links), a bundle
seat or a media seat its identity endpoints, DNS and the internet but not
the fabric (they own no seats), a device broker seat its identity
endpoints, DNS and each device relay's broker port
(`MOTET_FC_GUEST_DEVICE_RELAYS`; no other role reaches it) but neither the
internet nor the fabric, a workspace seat DNS and the internet only, an
MCP server seat DNS, the internet and the Valkey gateway its stream link
is served through, and nothing else of the platform, and a tenant Valkey
seat nothing at all, DNS included; IMDS, the agent port, the private
ranges and the shared range `100.64.0.0/10` are denied to all past those
allows. An MCP server seat's slot and a tenant
Valkey's are no fabric peers: no seat of their tenant (or any other)
reaches them. Only the host
itself connects to its port 6379 on the slot uplink (the start's
`service`), which egress rules never filter. DNS is the host's resolvers
(`MOTET_FC_EGRESS_DNS`, else `/etc/resolv.conf` without loopback, else
systemd-resolved's upstream list when that file names only the
`127.0.0.53` stub); the guest writes the same list to its `resolv.conf`.
**A seat's own host.** Every IPv4 address the host holds is denied past
the role's allows, so a service on the main host's public address is not
reached because a seat runs there: the host firewall accepts what arrives
from a seat's veth. A role's allows come first (the gateway, the embedding
server, the vault URL, a device relay's broker port, link ports for a
worker). A role with the internet also reaches its host's ports 80, 443
and 6395 (`HOST_PUBLIC_PORTS`: the web server and the preview relay a
workspace dials), which the whole internet reaches. The addresses are read
when a seat starts and when an agent adopts it; a host whose addresses
cannot be read starts no seat. On EC2 the public (Elastic IP) address is on
no interface, and the security group decides what answers there. The slot
routes no IPv6. The build registry, which asks for no password, is
published on the host's loopback only
([hosting-edge.md](./hosting-edge.md)). An operator's own service on a seat
host, or in the shared range, is reached only when
`MOTET_FC_EGRESS_ALLOW_<ROLE>` names it
(`MOTET_MODEL_ENDPOINT_PRIVATE_RANGES` names the worker's).

`MOTET_FC_EGRESS_POLICY` is `enforce`
on deployed hosts (the deployer's default) and `log` for an agent started
without it (deny lines in the kernel log, nothing dropped). A workspace
seat receives no Redis URL, no embedding or artifact endpoint and no
artifact-store keys in its identity or wake payloads. An MCP server seat
receives one platform address, in its wake only: the Valkey gateway under
its own seat id and lease (`stream_link.redis_url`), which opens its own
link's streams and nothing else (Valkey gateway, below). No seat receives
the platform's artifact-store keys: with a seat artifact role, a worker or
bundle seat gets temporary credentials for its own tenant's objects from
`POST /api/v1/artifacts/seat-credentials` with its lease
([memory-artifacts.md](./memory-artifacts.md)).
A seat link is authenticated by a per-life secret the host mints
(`link.secret` in the start answer, `link_secret` in the wake payload);
the registry strips it. A workspace's owner and the seat prove they hold
it in a TLS 1.3 handshake keyed on it before the owner sends anything, so
it never crosses the TCP link (`motet/core/seat/link.py`); the link answer
names that protocol (`proof: "tls-psk"`, which the registry keeps with the
address), and an owner dials no link that does not. A gated Docker
workspace's secret is its gate's alone.
The platform reaches a workspace it did not start (the keep-awake
renewal) through `running_workspace_link(tenant_id, seat_id)`
(`seats/lifecycle.py`): the seat's record must be that tenant's
workspace seat, and the host the record names answers its link while it
runs (`SeatBackend.running_link`; a Firecracker host's
`GET /seats/{seat_id}/link` under the agent token,
[firecracker-host.md](./firecracker-host.md#api)). The platform dials the
host's `routable` address when it has one, else the slot address; a
Docker host answers the container's or its gate's address on the
workspaces bridge. The secret comes from the host's memory of the running
seat (a Docker container's environment), never from the registry. A seat
that is not running, starting or stopping, or a host that does not
answer, is None: asking never starts or wakes a seat.
An MCP server seat's link is carried on Valkey streams: the seat and each
worker that calls it derive the link's key from the secret and the
instance key (`stream_link.derive_link_key`), and every entry of the link
is sealed under that key, never under the organization's
([mcp.md](./mcp.md)). A seat woken once from `MOTET_SEAT_WAKE` (no host
agent) holds its link secret and its gateway lease in its initial
environment, so its MCP server child runs as another, unprivileged uid
and cannot read them
([seats.md](./seats.md#the-one-shot-wake-no-host-agent)).

The local Docker stack has no per-role egress chain, and it does not
isolate organizations from each other (ADR-0202 decision 13). It serves
many organizations and users, but it fits organizations that trust each
other, such as a developer's own test organizations. Isolating
organizations is the Firecracker backend's job, where every seat is its
own VM on its slot network. A Docker
seat cloned from a template joins its template's networks (the Compose
network, and `motet_workspaces` for a worker). An MCP server seat's
container joins the network the Valkey gateway is on
(`MOTET_LIFECYCLE_DOCKER_VALKEY_NETWORK`, local Compose's own network),
every tenant's on the one network with the platform's services. The
network is not an isolation boundary: a server's code can open a
connection to any service on it, and `host.docker.internal` (kept for
model servers on the host) reaches every port the stack publishes on the
host. What a server holds is what limits it: no platform credential is in
its environment, the seat's lease opens only its own link's streams at
the gateway (in `enforce` mode; the local gateway's default `log` mode
records a refusal and lets the command through), and another
organization's link is sealed under a key derived from a secret it never
sees.

On Docker the container keeps an MCP server away from the seat runtime
beside it: the server runs under its own unprivileged uid, so it cannot
read the runtime's environment (the wake, with its link secret and its
gateway lease) or memory, and the container holds no Docker socket and no
vault credential.
The Docker socket is the host's root. MCP server seats and bundle seats
hold none. The platform holds it, and so do
worker, media and device broker seats, which keep the binds of the
Compose service they are cloned from (`worker-1`, `media-1`); that is
accepted on a stack whose organizations trust each other.

## Vault

Every seat start carries a lease of the seat's own, and the host agent
refuses a start without one before it restores anything. No seat, host
agent or wake holds the platform's vault master key, and no setting
changes that. What a wake carries for the vault:

| Seat | Receives |
|---|---|
| Worker, media, device broker | `vault_lease` + `vault_resolve_url` |
| Bundle | `vault_lease` + `vault_resolve_url` only |
| MCP server | no vault secret: its lease is in its gateway address only, and the API refuses it |

An MCP server seat's lease is minted for a role with no vault access
(`role_gets_lease`, not `role_has_vault_access`): the Valkey gateway
accepts it and every API route that takes a seat lease refuses it
(`interfaces/api/shared/auth.py`), so the seat reads no vault. Its
server's credentials arrive sealed in the `spawn` a calling worker sends
on the link ([auth-oauth.md](./auth-oauth.md)). The host starts a
stream-link seat only with the Valkey gateway configured, a lease and a
tenant.

No wake carries a model provider key (only the optional GitHub token,
`MOTET_FC_GUEST_GITHUB_PERSONAL_ACCESS_TOKEN`, rides a worker wake). A worker seat's model call resolves its tenant's
`provider:{p}` row over `/resolve`, and, only when the tenant has none
and its provider policy allows the platform's key, the platform's
`{p}_api_key`: `/resolve` checks the policy in the record (403 for an
own-keys-only tenant or a used-up `refuse` allowance) and answers from
the `motet` row or the API's own configuration. A Docker seat holds the same:
its template's provider keys and platform secrets are left out of its env
([seat-orchestration.md](./seat-orchestration.md)).

`vault_resolve_url` (and the grant exchange beside it) is the host's
`MOTET_FC_GUEST_VAULT_RESOLVE_URL`: the EC2 deployer's default is the
stack's public HTTPS URL when the stack has a public name (the seat's
egress then allows it on 443), else the platform's port 8000 over the VPC,
in which case the host takes no bundle seats.

A bundle seat runs author-chosen packages (role `vault_access="lease"`):
it never gets the platform's provider keys or master key, and `/resolve`
refuses it the platform-shared credentials
(`PLATFORM_VAULT_CREDENTIAL_IDS`) and the tenant's own provider keys
(`provider:*`) even as itself. Its model calls are commands routed to the
tenant's worker seats, which read the tenant's `provider:*` row over
`/resolve` as themselves.


## Valkey gateway

With `MOTET_FC_GUEST_REDIS_GATEWAY_URL` set, the
`redis_url` of a seat that runs the worker runtime, in its identity and
every wake, is the Valkey
gateway with the seat's id and lease as credentials
(`redis://<seat_id>:<lease>@<host>:6390/<db>`), and its egress policy
allows the gateway's address instead of Valkey's; the guest logs the URL
with the lease masked. A golden gets the bare gateway URL and sends
nothing on it: it holds no credential, and the gateway's `log` mode
records any command sent before `AUTH` (`unauthenticated <command>`),
which `enforce` would refuse. The EC2 deployer runs the gateway as the
`motet-valkey-gateway` unit on every Firecracker host, at the host's own
private address (`MOTET_SEAT_REDIS_GATEWAY`, on by default; mode
`MOTET_VALKEY_GATEWAY_MODE`, `enforce` by default), from the `worker-base` image at the stack's tag (the gateway imports only the `base` group). A
seat's Valkey traffic stays on its host up to the gateway; only the
gateway's upstream, over TLS as the stack's gateway user, crosses the VPC. A seat
host (no Compose) installs Docker for the unit and pulls the image
`add-seat-host` reads from the main instance, with the main instance's
on/off and mode; re-running `add-seat-host` after a deploy moves its
gateway to the new image.

**Two upstreams.** Each tenant's keys are in that tenant's own Valkey, so
a tenant seat's connection reaches two: its tenant keys go to its tenant's
Valkey, and the few platform-plane things a seat touches (an `XADD` to the
`worker.platform` lanes, a blank seat's unprefixed rows and stream,
`SUBSCRIBE motet:events:channel`) to the platform's (the gateway's own
upstream, `MOTET_VALKEY_GATEWAY_UPSTREAM_URL`, else `MOTET_REDIS_URL`).
The tenant upstream is the tenant's own Valkey on the gateway's host: the
host agent (on Docker seats, the platform's Docker backend) writes one owner-only file per tenant Valkey it runs into
`MOTET_FC_HOST_TENANT_VALKEY_DIR` (`/run/motet-tenant-valkeys/{T}.json`:
the slot address and the password), when the seat serves. When the seat
hibernates, or stops with its volume kept, the file is marked asleep and
keeps the password, so the gateway holds the tenant's commands and asks
the platform to wake it; the file is removed only when the seat is
discarded or ends any other way. The gateway reads that directory,
mounted read-only (`valkey_gateway/handoff.py`), for its seats and for its
own tenant-plane reads. A tenant with no file has no Valkey on this host,
and its connection is refused, never sent to another Valkey (on the Docker
test stack alone, whose tenants all live on one instance,
`MOTET_TENANT_VALKEY_TEST_INSTANCE`, a tenant with no file is sent there); the fleet's
placement keeps a tenant's seats on its Valkey's host
([seat-orchestration.md](./seat-orchestration.md)). The gateway never holds
the master key, the tenant Valkey seal key or another host's tenant Valkey passwords. AUTH reads the
platform's seat registry only, never a tenant's own Valkey: a lease gives
the connection its seat, tenant and rule role (`worker` for a worker,
media or device broker seat, `bundle` with its bundle and namespace,
`mcp_server`; a workspace's role has no Valkey access and is refused).
Every command is placed by
the classifier the routing client uses (`planes.wire_planes`):

- keys by their family's plane; search indexes by theirs; channels and
  patterns by theirs; keyless commands to the seat's own Valkey;
- `SCRIPT LOAD`/`FLUSH`, `FUNCTION LOAD`/`FLUSH`/`DELETE` and `FT._LIST`
  to both Valkeys, the tenant one's reply kept, so an `EVALSHA` finds its
  script wherever its keys are;
- a key no family covers, a tenant key on a connection with no tenant
  Valkey (a blank seat, an unregistered claim), and a command whose keys
  are on both planes are refused in every mode, never sent to a default.

`MULTI` is answered by the gateway and goes upstream when the transaction
binds: to the plane of its `WATCH`, else of its first keyed command;
keyless commands before that wait with it (answered `QUEUED`). A command
on the other plane is refused and the transaction aborts (`EXECABORT`);
`EXEC`, `DISCARD`, `UNWATCH` and `RESET` end the `WATCH`. `RESET` goes to
each open upstream and the gateway re-authenticates each. Replies come
back in command order; a subscription on both planes reports one count.
A claim whose seat finds its tenant is answered with an error asking it
to reconnect. The gateway's own lookups (the lease, the dispatch check)
use the routing client. The Docker test stack runs two instances: `redis`,
the platform's, and `redis-tenant`, the test instance every tenant shares.

**Append-only streams.** A worker or bundle seat may send `XADD` and
nothing else to its tenant's audit, activity, approval-request,
check-outcome, cost, change-log and event streams (the rows limited to
`xadd` in `rules.WORKER_RULES`), to another worker of its tenant and to the
platform role's lanes (`worker.platform`, `worker.platform:wake`, which
every tenant's requests share). On those streams the `XADD` only appends
(`RuleEngine._append_refusal`, reading the command as the server does,
`dispatch_stamp.xadd_shape`): the entry id is `*`, since an id at the
maximum refuses every later append; `MINID` is refused; and `MAXLEN` is no
shorter than the row's cap, the length the stream's own writer passes with
each `XADD` (audit `MOTET_AUDIT_STREAM_MAXLEN`, 50,000; activity 50,000;
approval requests 10,000; check outcomes 50,000; cost 100,000; the change
log 1,000,000; events `MOTET_EVENT_STREAM_MAXLEN`, 20,000). A worker's
stream and the platform lanes have no cap, so any trim there is refused. A
seat cannot shorten a record before the platform ingests it, nor empty or
block the lane other tenants' requests wait on. The gateway reads the two
settings in its own environment: a stack that changes
`MOTET_AUDIT_STREAM_MAXLEN` or `MOTET_EVENT_STREAM_MAXLEN` sets it for the
gateway and the seats alike, or the gateway refuses the seats' appends that
pass the lower number (audit emission logs the refusal and the command
goes on; an event is published and not kept for handlers). The seat's own
stream and its tenant's working set take any `XADD`. `log` mode records
such an `XADD` and forwards it, as it does every refusal.

**An MCP server seat's rules.** The `mcp_server` role skips the worker's
rule table (`RuleEngine._stream_link_seat`): it may run stream reads
and writes and their bookkeeping (`MCP_SERVER_COMMANDS`; the keyless
`MCP_SERVER_FREE` commands such as `PING` too) on keys under its own
seat id in its tenant
(`{T}:mcp:{S}:*`, and `{T}:discovery:mcp:{S}:*` for a publish's listing
seat), and nothing else: no other seat's streams, no worker stream (the
dispatch check that lets a worker write another worker's stream never
applies), no pub/sub, no script. Its `XADD` may not carry the dispatch
stamp. A seat with no tenant reaches no key.

**Fleet logins.** The platform's own processes (the API, the platform workers, the scheduler, the relays) reach
a tenant's Valkey through the gateway of the host it runs on, never its
slot: the map's fleet URL is that gateway, with the user `fleet:<T>` and
the tenant Valkey's password. The gateway checks the password against its
hand-off for `T`, in constant time, and refuses a tenant whose Valkey is
not on its host, the platform tenant, and every fleet login on a gateway
with no tenant Valkeys. A fleet connection has one upstream, `T`'s Valkey:
a platform key or channel on it is refused in every mode, and so is another
tenant's key, even on a Valkey tenants share. It skips the rule table (it
is the platform's code, which holds the password), but not the server's
controls (`rules.FLEET_REFUSED`: `CONFIG SET`, `SHUTDOWN`, `DEBUG`,
`MONITOR`, replication, `MODULE`, `ACL`, and the like). Its `XADD` to a
worker stream goes up as sent, with no stamp: the platform's own dispatch.
Its connection is re-checked like a lease, so a Valkey that left the host
closes its fleet connections there. On a host whose link address is not
its own (an ovh host's mesh address) the gateway also listens on the link
address (`MOTET_VALKEY_GATEWAY_FLEET_LISTEN`), which the host agent names
in a tenant Valkey's start answer (`service.gateway`). Nothing else reaches
a tenant Valkey's port. `fleet-nowake:<T>` is the same login for the
platform's sweeps: it never wakes a sleeping Valkey (below).

**The front.** On a stack whose tenant Valkeys sleep, the gateway is the
front of those on its host (`valkey_gateway/front.py`). The agent's hand-off
for a hibernated tenant Valkey says asleep and keeps the password. A wake
that fails leaves it so, and the gateway goes on holding the tenant's logins
and asking for the next one (`FirecrackerHost._retire_seat`); a first start
that fails, a discard and a Valkey whose VM exited leave no hand-off, and the
gateway refuses the tenant's logins. The answer check finds an exited one by
that refusal. A move hands a sleeping Valkey's hand-off to the host it moved
to and withdraws it from the one it left ([seat-registry.md](./seat-registry.md)). The hand-offs are in `/run`, so a host's reboot removes them
all. The host names the tenants it has one for (`valkey_handoffs` on `/shelf`), and the platform
hands off again each Valkey whose record says it sleeps there and that is missing
(`FirecrackerSeatFleet._restore_hand_offs`): within seconds of the host's agent answering, when the
observation (every 3 s) names fewer tenants than the one before, and on every reconcile (two minutes)
for any it missed. Until then the gateway refuses that tenant's logins and asks for no wake. A Valkey that
ran when the host went down is recorded as running until the answer check restarts it or the reconcile
records it as stopped; it is handed off in that same pass. A
connection that needs a sleeping or quiescing tenant's Valkey waits; the
gateway pushes the tenant onto `motet:tenant_valkey_wakes` at most once
every 5 s while anyone waits, and lets the waiters on when the hand-off
says awake (or at once on the agent's `awake`). A platform worker pops the
request and wakes the Valkey on its wake pool
(`MOTET_TENANT_VALKEY_WAKE_THREADS` threads a worker, 8 by default; a wake
past that waits for a thread, `tenant_valkey_sleep.WakeListener`). A seat
start asks for the same wake itself a few milliseconds before the gateway
does, so each tenant is asked for twice; the platform workers share a
claim on a tenant's wake (`motet:tenant_valkey_waking:{T}`, held for the
wake and at most 10 s past its start), and the worker that pops the second
request drops it. A sweep's login is answered
`ASLEEP`, and a wake that takes longer than
`MOTET_VALKEY_GATEWAY_WAKE_TIMEOUT_SECONDS` (30 s) is an `ASLEEP` error
reply; the connection stays open either way. `SCRIPT LOAD` for a tenant
whose Valkey does not serve is answered with the script's SHA1 and wakes
nothing. Every command from a waking login, and every waking connection
holding a subscription or a reply in flight, keeps `motet:tenant_valkey_front:{T}`
alive (written every 5 s, expiring after the sleep grace); a sweep's
connection and one whose client is gone never do. **A listener keeps no
Valkey awake.** A waking fleet connection whose tenant link holds only
subscriptions (the API's event hub, for its open event streams) is not use,
and its subscribes do not renew the key
(`motet/core/valkey_gateway/parking.py`; `MOTET_VALKEY_GATEWAY_PARK_SUBSCRIPTIONS`,
on by default). At a quiesce it is parked: after every other link is
detached, the gateway sends it a `PING` and waits up to 1 s for the answer
(what the Valkey had already sent has reached the client by then), closes
the link and keeps the client's connection and the names it is subscribed
to. While parked, the gateway answers its `PING` and its (un)subscribes
itself, with a Valkey's counts, and a subscribe to a sleeping tenant parks
at once; none of it wakes the Valkey. When the hand-off says awake, the
gateway subscribes every parked connection of the tenant again and waits
for the Valkey's confirmations (3 s) before it lets any waiter on, so the
first message published after a wake is delivered; the client sees no
second confirmation. A Valkey that woke with nobody waiting at this gateway
has its listeners restored within 5 s, and one that no longer runs on this
host has them closed, so they reconnect through the map. A connection whose
park or restore fails is closed and its client subscribes anew. A seat's
subscription, a sweep's, and a fleet connection that holds anything beside
its subscriptions are not parked. A publisher that may not wake
(`fleet-nowake`) is answered `ASLEEP`, so its message reaches no listener
of a sleeping tenant: a page that follows `records.changed` catches up at
its fallback refetch. Before the agent
hibernates a tenant Valkey it asks the gateway on its control socket
(`MOTET_VALKEY_GATEWAY_CONTROL_SOCKET`, `/run/motet-valkey-gateway/control.sock`,
root-only): the gateway holds the tenant's new connections, waits up to
3 s for replies in flight (a sweep's too), and detaches the idle tenant
links (their clients stay connected; its answer counts them as `detached`,
the listeners as `parked`). After the wait, a sweep's connection
still holding the link (a blocking read, a subscription, MULTI or WATCH) is
closed: a sweep never keeps a Valkey awake, and its client reconnects and is
answered `ASLEEP`. A waking connection still in use makes it answer busy,
naming each holder (its login, what it holds, its last command; logged as
`valkey_gateway_quiesce_busy`), unless the quiesce is forced (a step-up),
which closes that connection. A command already sent runs in the Valkey
whether or not its client stays, so a sleep never cuts a write in flight. The
idle links are taken away together, right after the check that found them
owing nothing, so a command sent from then on waits for the wake. A link
still opening when the quiesce began is closed unused once it opens, and
its command waits the same way; a link taken away while it still owes its
client a reply closes that client, which reconnects. Listeners are parked
all at once, each waiting up to 1 s for its `PING`'s answer. The gateway
answers a control operation within 8 s in all, inside the agent's own
10 s wait: a quiesce that cannot finish by then, or whose asker hung up
first, is let go (`valkey_gateway_quiesce_let_go`): the tenant is not held,
the links it detached open again at their next command, and the listeners
it parked are restored at once. `asleep`, `resume` and `awake` are carried
out whether or not the agent still waits. A
seat whose lease is revoked has its connection aborted, so a client that
stopped reading leaves no session behind.
`asleep` or `resume` (the hibernate wrote no version) ends the quiesce,
and drops the gateway's cached hand-off for the tenant (it caches each for 1 s),
so a connection made just after the sleep reads the file the sleep rewrote and
is held for a wake, never sent to the stopped Valkey.
A tenant link that fails to open on a cached address anyway (the Valkey moved,
or a delete removed it) drops the cache, reads the hand-off again and waits once
more before it answers an error.

**What a command costs a process.** Every gateway process, and the
parent, runs on uvloop's event loop. The two framers that read every byte
it carries are compiled C (the `motet-resp` package): one finds where each
upstream reply ends and passes on its original bytes without building its
values, the other splits a client's stream into commands. The rule check,
routing, the reply order, the front and the counts are Python. A framer
closes the connection on bytes that are not RESP, a bulk string over
512 MiB, an aggregate or a command over 1,048,576 items, or a line over
64 KiB with no end yet. There is no Python framer: each image that runs
the gateway or a seat (`worker-base` and the images built on it,
`seat-runtime`, the test runner) compiles `motet-resp` in a build stage
of its own and installs the wheel, and a gateway started without it fails
at start. In the cost-per-command harness on the owner's Mac a process
spends about 18 us a command, against about 30 us on asyncio's loop with
the framers in Python.

**Several processes.** One gateway process serves a host from one core.
`MOTET_VALKEY_GATEWAY_PROCESSES` (at most 64) is how many serve it
(`valkey_gateway/processes.py`). The gateway's own default is 1, and the
local stack's; the deployer writes 8 on every Firecracker host unless the
deploying shell or the env's stack file names a count, which holds about
0.7 GiB of memory on a host against about 0.2 GiB for one. With 2 or more
the unit's
process is a parent that starts that many gateway processes in the same
container, numbered from 0, and serves no command itself:

- **Placement.** The parent owns the listen sockets. It reads a new
  connection until one whole command has arrived, finds the first login
  among the whole commands it holds (`AUTH`, or `HELLO` with `AUTH`),
  names its tenant and passes the connection's descriptor, with the bytes
  it read, to the process the tenant is placed on. A lease's tenant is the
  seat registry's, a `fleet:<T>` or `fleet-nowake:<T>` login's is the one
  it names, a claim's the one routing trusts. The parent never writes to
  a client.
- **By load.** A tenant with no placement is placed, at its first
  connection, on the least loaded process that serves: the processor time
  each process reports every second (half the last report plus half the
  one before), plus 0.4 of a core for each tenant woken on it in the last
  10 s, counted in tenths of a core; then the fewest busy tenants; then
  the fewest tenants placed; then the lowest number. A tenant is busy when
  its round trips through the gateway average 25 a second or more over
  about the last 2 minutes (each process reports each tenant's round trips
  with its load; an awake, idle organization makes about 12), or when it
  was placed in the last 10 s, so tenants placed at once spread before
  their traffic shows. A sleeping tenant that a platform sweep places and
  forgets is not busy. A connection whose first command is no login (an
  unauthenticated `PING`, a golden's bare URL, bytes that are no command),
  a lease or claim with no tenant and a login that fails go to the least
  loaded process and place nothing.
- **How long.** A tenant stays where it is placed while it has a
  connection there, or a quiesce there that no `asleep`, `resume` or
  `awake` (or a quiesce answered not `ok`) has ended. When its process has
  neither it says so (`idle`) and the parent forgets the placement, unless
  a connection of the tenant was handed since (each handed connection and
  each `own` carries a number, and `drop` names the one it answers).
- **A move at the wake.** The platform's pooled connections and parked
  listeners keep most tenants connected through every sleep, so a tenant
  is placed again where it matters: at its wake. A waking connection that
  finds its tenant's Valkey asleep asks the parent once per wake, before
  it asks for the wake. When the tenant's process used at least 0.3 of a
  core more processor time than the least loaded process (measured: the
  0.4 a fresh wake counts for placing never moves a tenant) and the
  tenant was placed or last moved at least 10 s ago, the tenant moves
  there. The
  old process closes every session of the tenant, which holds no link
  while the Valkey sleeps (a process that finds one, or a quiesce, keeps
  the tenant), and sends no reply to the commands its waiters held: none
  reached the Valkey, and the client sends it again on a new connection
  (redis-py retries a command once at once on a lost connection; the
  10 s rule keeps that retry from being closed by a second move). Its
  parked listeners reconnect and subscribe again, parked at once while the
  Valkey sleeps; one back after the wake has missed what was published
  meanwhile, and the API's event hub tells its pages to refetch
  (`RESYNC`). The old process then tells the parent, which places the
  tenant on the new process (`own`) and only then hands it the tenant's
  connections; connections and control operations for a tenant being
  moved wait at the parent, and a move the old process does not answer
  within 12 s leaves the tenant where it was. Nothing else moves a tenant:
  one woken another way (a schedule, a migration, a wake the platform
  starts first) or whose process gets busy after its wake stays until its
  next sleep, so two busy organizations can still share a process, and a
  process busy only with tenants it just woke moves none of its tenants
  away until its processor time shows it.
- **A process** is the whole gateway for its tenants and nobody else's:
  its own sessions, front, hand-off cache, rule matchers, dispatch cache,
  refusal log and summary line (which counts its `tenants`). It replays
  the bytes the parent read, so it authenticates the login itself; the
  parent's lookup places a connection and admits nothing. It learns its
  tenants from the parent: each handed connection names its tenant, `own`
  places one with no connection (a quiesce, a move), `drop` takes one
  away. Every connection of a tenant is in one process, so the front's
  order holds as written: parked listeners are subscribed again before any
  waiter or publisher is let on.
- **A tenant that is not its own is refused.** A login that authenticates
  for a tenant not placed on the process is answered with an error asking
  the client to reconnect, and the connection is closed; the parent places
  the new connection by its login. That is a login sent after another
  command, a lease whose tenant changed between the parent's lookup and
  the process's, and a claim that finds its tenant. A login must therefore
  be a connection's first command; with one process a later one is served
  in place.
- **Control.** The agent asks on the one control socket, which the parent
  serves. It passes `quiesce`, `asleep`, `resume` and `awake` to the
  process the tenant is placed on and returns that process's answer,
  which names it (`process`, `processes`). A quiesce for a tenant with no
  placement places it first, so the connections that arrive during it are
  held there. `asleep`, `resume` and `awake` for a tenant with no
  placement are `ok` at the parent (`{"ok": true, "processes": K}`): no
  process holds anything of it. An operation for a tenant being moved
  waits for the move. A quiesced tenant is never moved or forgotten. The
  whole operation, a move's settling and a placement included, takes at
  most 8 s; the process is given what is left less 0.5 s as its quiesce's
  limit (`limit` in the request), so its answer, or its letting go, comes
  first. The answer is not `ok` when the process is not running, when it
  does not answer in that time, when no time is left to ask it, and when a
  process is asked about a tenant that is not its own, so a hibernate never
  goes ahead on a quiesce nobody performed. A quiesce whose process did not
  answer in time, or whose asker hung up, is called off there with a
  `resume` (`valkey_gateway_quiesce_called_off`), so nobody stays held.
- **Lifecycle.** The parent listens once every process has loaded its
  command table. A process that exits is started again after 1 s and its
  connections closed with it. Its tenants are placed again at their next
  connection on a running process. A tenant with a quiesce there stays:
  its new connections wait at the parent up to 15 s, and when the process
  serves again the parent quiesces the tenant there again before handing
  it anything. The processes exit when the parent does, so nothing serves
  a client while nobody listens on the control socket. Changing the count
  restarts the gateway and every connection on the host reconnects.
- **Limits.** One organization is on one process, so on one core: the
  count raises what a host serves, never one organization's ceiling. A
  short turn costs its process 0.035 to 0.037 core-seconds with the
  organization alone (measured on dev-ovh), so one organization stops at
  about 27 to 28 turns a second at the gateway; its own `small` Valkey VM
  (1 vCPU) stops it first, at about 22. Nothing warns when a process stays
  at a full core (G428). An
  awake organization never moves. `off` mode has no login to place a
  connection by and runs one process; a larger count with `off` is
  refused at start. Each new connection costs two more reads of the
  platform's Valkey (the parent's lookup and the process's) and one
  descriptor passed. The parent logs each placement
  (`valkey_gateway_tenant_placed`) and move (`valkey_gateway_tenant_moved`),
  and every summary interval each process's load and tenants
  (`valkey_gateway_placement`).

On the local stack the gateway is the `valkey-gateway` service, in `log`
mode by default. Docker seats reach it as themselves, with their leases.
A claim (a seat id with the password `claim`, which proves nothing) is
accepted in `log` and `off` mode only; no seat uses one. A
claim by a seat id whose record is an MCP server seat's gets the
`mcp_server` role for the record's tenant, never a worker's.

## Reading and writing the vault from a seat

A host needs `MOTET_FC_GUEST_VAULT_RESOLVE_URL`, or it refuses to start a
seat that reads the vault; the deployer points it at the stack's public HTTPS URL (or the API on the
host's own address for a stack without a public name) and the lab
scripts at the Compose host.

The guest reads the vault through
`POST /api/v1/vault/resolve` with the lease as bearer; on-behalf-of is
allowed only inside the lease's tenant. A lease gets its own tenant's KEK and the shared `discovery-tenant` one
(a bundle seat's lease only its own tenant's: it runs no MCP discovery;
an MCP server seat's lease none, the API refusing it);
any other KEK, `platform` and `default-tenant` included, is 403. What the
platform sends a seat and what a seat asks of the platform run under the
seat's tenant (`workers-redis.md`, seat to platform).

The guest writes the vault through the resolve URL's siblings,
`POST /api/v1/vault/store` and `POST /api/v1/vault/delete`
(`motet.vault.store_credential` / `delete_credential` on a seat). The
tenant is the lease's. A lease
writes for one of its tenant's principals as a resolve reads for it: with
the running command's user grant, under the same check. Every seat is
refused tenant KEKs (its own
included), `platform:` credentials, and the platform-shared ids
(`PLATFORM_VAULT_CREDENTIAL_IDS`, stored in the platform's rows whatever
the writer's tenant), the tenant's provider keys (`provider:*`, set
only through `/api/v1/providers`) and its webhook signing secrets
(`webhook:*`, which no seat resolves either) and the device broker key
(`device_broker:*`, which only the organization's device broker seat
resolves), and may store only `principal` or
`tenant` scope.
A write drops the guest's cached reads of that key.
