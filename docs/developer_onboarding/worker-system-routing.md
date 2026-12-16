# Worker System & Routing

For a developer or an operator who wants to know where a command runs, and why one is waiting. Workers execute commands. Routing decides which worker gets which command, and you never make that choice directly — every command belongs to a component, and the router sends it to a worker that serves that component.

```mermaid
graph TB
    A[API Server] --> B[Redis]
    B --> C[Worker 1]
    B --> D[Worker 2]
    B --> E[Worker 3]
    C --> G[MCP server seats]
    D --> G
    E --> G
```

## What decides where a command runs

For how routing follows from a command's component when writing runtime commands and tools, and how a bundle's commands reach its own seat, see the [Worker Targeting Guide](worker-targeting-guide.md).

Every command belongs to one **component**: `core` (most core commands and tools), `core.media` (the two `ffmpeg` commands), `core.device` (the device tools), `mcp` (`mcp.<server>.<tool>` calls), `platform` (seat lifecycle, deploys, schedules), `bundle:<id>` (one hosted bundle) and `runtime` (the `join` / `apply` coordinators). Each worker records what its image **implements** and what its kind **serves**, and the router matches the command's component against them.

What is in each of the six a command author meets, and what serves it:

| Component | What is in it | Served by |
|---|---|---|
| `core` | Most core commands and tools: turns, models, memory, embeddings, workflows | The tenant's Core seat |
| `core.media` | The video commands that run `ffmpeg` | The tenant's media seat |
| `core.device` | Device tools (`core.device_file_*`, clipboard, `core.device_shell`, `core.device_process_control`) | The organization's device broker seat, each leaf on the person's device |
| `mcp` | `mcp.<server>.<tool>` calls | The tenant's Core seat |
| `platform` | Seat lifecycle, deploys, provisioning, schedules | Platform workers |
| `bundle:<id>` | One hosted bundle's commands, tools and handlers | That bundle's seat |

A bundle is its own component: its commands run on the bundle's seat. Bundle code reaches another component by calling the core tool or command in it, such as `motet.tools.execute("core.device_shell", ...)` for the person's device or a media command the manifest lists under `permissions.commands`.

When nothing serves a component for a tenant, the dispatch wakes the seat kind that does (a Core seat, a media seat, a bundle seat) and retries. This is how a fleet specializes: `ffmpeg` lives only in the media image, host tools only on devices, and command authors never learn the topology.

## What a worker serves

A worker's components are **fixed by its image and kind**, not probed or declared on the command line. Each image target of the worker Dockerfile writes its name to `/etc/motet/image-target`, and that name sets what the worker **implements**:

| Image target | Implements |
|---|---|
| `worker` | `runtime`, `core`, `mcp`, `core.device` |
| `media` | `runtime`, `core`, `mcp`, `core.media` |
| `worker-base` | `runtime`, `core.device`, and on a bundle seat the seat's bundle |
| `platform` | `runtime`, `platform` |

The worker's kind sets what it **serves**: a Core seat serves `core` and `mcp` (and `core.media` on the `media` image), a media seat `core.media`, the device broker seat `core.device`, a bundle seat its bundle, and a platform worker `platform`.

```bash
# Platform worker: seat lifecycle, bundle deploys and schedules (the platform role)
export MOTET_WORKER_ASSIGNED_TENANT_ID=platform
```

The image build runs `python -m motet.core.workers.components check`, which fails when a target lacks what its components need (`ffmpeg` and `ffprobe` for `core.media`, the LLM SDKs for `core`), so a worker never claims a component it cannot run.

## How the router picks a worker

```mermaid
graph LR
    A[Command] --> B[WorkerRouter]
    B --> C[Filters]
    C --> D[Strategies]
    D --> E[Selected Worker]
```

Routing runs in two stages. **Filters** remove workers that must not receive the command; **strategies** choose among those that remain.

The filters are readiness, component, tenant, platform trust, circuit breaker, and worker targeting. A composite filter chains them. The circuit breaker one matters most in practice: a worker that keeps failing is taken out of rotation rather than being handed more work.

The router picks one of six strategies from the routing context: `specific_worker` (a target worker), `seat_spread` (a tenant: spread over that tenant's seats), `fastest_response` (critical priority), `geographic_proximity` (a preferred region), `cost_optimized` (a cost cap), and otherwise `least_loaded`. Component matching happens in the filters, so a command never declares where it runs: an unpinned command goes to a worker that serves its component, and a pinned one to a worker that implements it. When no worker serves the component for the tenant, the dispatch wakes the seat kind that does (a Core seat, a media seat or the bundle's seats) and retries.

Custom strategies are a supported extension point of the runtime. This sample is runtime code; a bundle's commands are always routed to its own seat. Subclass `RoutingStrategy` and implement both abstract methods:

```python
from motet.core.workers.routing.strategies.base import RoutingStrategy

class CustomRoutingStrategy(RoutingStrategy):
    def select_worker(self, workers, context):
        # workers: the dicts the filters left; context: the RoutingContext
        return min(workers, key=lambda w: w.get("current_load", 1.0)) if workers else None

    def get_strategy_name(self) -> str:
        return "custom"
```

To pin specific work to specific workers, prefer command-level targeting (`target_worker_id`, `preferred_worker_ids`, `worker_affinity`, `avoid_worker_ids`) over writing a strategy.

Alongside what it implements and serves, each worker keeps its current load, health, readiness, and location in Redis, so routing decisions are made against live state rather than a static config:

```python
# Worker state stored in Redis
{
    "worker_id": "worker-1",
    "serves": ["core", "mcp"],
    "implements": ["runtime", "core", "mcp"],
    "load": 0.75,
    "health": "healthy",
    "readiness": "ready",
    "location": "us-east-1"
}
```

Readiness is worth calling out separately, because a worker that is running is not necessarily ready. It moves through `starting` and `warming` before `ready`, and the router skips it until then — which is why a freshly started stack can look idle while tasks queue.

## How workers reach each other

Workers reach each other through commands, events and shared Redis state. In practice that means calling a command:

```python
@motet.command()
def worker_a(data: DataA, motet: MotetContext):
    """Call worker B's command and return its result."""
    # Worker A calls Worker B via command
    result = motet.do(worker_b_command, data=DataB(...))
    return result
```

You are not choosing worker B's host — you are asking for work that some worker serving the command's component will pick up.

## Why MCP servers are not in a worker

Each MCP server runs in a **seat of its own**, apart from every worker. The worker that runs a tool call asks the platform for the server's seat, starts the server there and calls it over a stream link: Valkey streams in the organization's own Valkey.

- **Thin workers**: A worker's memory does not grow with the number of MCP servers, so worker density is not bounded by MCP
- **Shared resources**: Every worker of an organization reaches the same seat for an instance rather than running a copy each
- **Fault isolation**: A worker restart does not stop MCP server seats; one MCP server crash does not take down the others
- **Faster worker start**: No MCP server starts on the worker startup path; a seat starts when a call needs it

How a call reaches a server's seat is on [How an MCP server runs](./how-an-mcp-server-runs.md).

## Devices

Every worker runs in the deployment: they handle model calls, most tool execution, memory, MCP and so on.

A **device** is a person's own machine, registered with `motet device`. It is not a worker: it runs a small device runtime that dials the deployment's device relay, and the organization's **device broker** seat holds its link. The device tools (`core.device_file_read`, `core.device_file_write`, `core.device_file_edit`, `core.device_file_search`, `core.device_file_grep`, the clipboard, `core.device_shell`, `core.device_process_control`) belong to the `core.device` component, which only the device broker serves: the broker validates each call, runs its leaf on the person's device under the allowlists they set, and presents the result. A turn offers a device tool only while a device of that person that offers it is connected; see [Tools reference](./tool-ecosystem.md).

To connect your machine, see [Connect your machine as a device](./connect-your-machine-as-a-device.md).

## What a worker costs

A worker's footprint depends mostly on its **pool type**, which you choose per worker:

- **`asyncio`** is the default Taskiq pool and the cheapest per unit of concurrency for I/O-bound work — model calls, HTTP, Redis, most tool execution.
- **`threads`** is available when you want a multi-threaded process without an event loop as the worker scheduler.
- **`fork`** costs the most per process because each child carries a full interpreter and imported stack. Use it for CPU-bound work that must not block an event loop.

Independently of pool choice, keeping MCP servers out of the worker means the footprint stays flat as you attach more MCP servers. Adding a tenth MCP server does not make every worker larger.

Measure on your own workload before sizing a fleet; per-worker memory varies with which bundles and models a worker loads.

## How capacity is added

An organization's workers are seats the platform starts for it, so capacity is a property of the organization, set by a platform admin:

```bash
# How many dedicated workers the organization's pool runs
motet tenants domain provision <tenant_id> --desired-workers 4
```

Nothing in a command body changes when you do this, which is the payoff of never addressing a worker directly.

## How to see what workers are doing

```bash
motet workers health       # health of the fleet
motet workers readiness    # who is ready to take work
motet workers managers     # local-inference managers and their health
motet mcp list             # MCP servers: state, tools and running seats
motet version              # API + worker + sibling Motet versions (skew if mixed)
```

The same data is available at `/api/v1/workers/health`, `/api/v1/workers/readiness`, and `/api/v1/version`. `/api/v1/workers/readiness` answers without sign-in with the worker counts only, at most ten seconds old; signed in, it lists each worker's state and health. A platform admin also sees which organization each worker serves, how its seat was started and its tools; an organization's tenant admin sees only the workers and seats serving that organization, with the same detail. Manage's Seats page shows each seat with its live state and load, and lists workers that are not seats apart; a tenant admin sees their own organization's seats there and can ensure them (`motet seats tenant <tenant>` and `motet seats ensure <tenant>` do the same from a terminal). For terminating or restarting a specific worker, `motet workers terminate|start|stop|restart` maps to the corresponding endpoints. `motet workers claim` checks out a running blank worker; `motet workers ensure-seat <tenant_id>` wakes a Firecracker seat (or claims a running blank on Docker) so chat can route to that tenant. A restored guest reads vault credentials with its seat lease through `/api/v1/vault/resolve`, so the Firecracker host agent needs `MOTET_FC_GUEST_VAULT_RESOLVE_URL`. A seat calls models with its organization's own provider key or, when the organization's provider policy allows it, the platform's, which the API serves over the same endpoint from its vault row or its own configuration (`MOTET_OPENAI_API_KEY` and the rest on the API).

An MCP server's seats are listed on Seats with the organization's other seats; Manage's MCP Servers page (`motet mcp list`) shows each server's state, tools and running seats.

Workers log with structured fields, so filtering by `worker_id` or `task_id` is the fastest way to follow one task across the fleet:

```python
logger.info(
    "worker_task_started",
    worker_id="worker-1",
    task_id="task-123",
    command_type="model_inference"
)
```

## When a command waits

**Tasks queued but not executing.** Usually readiness or no worker serving the command's component. Check `motet workers readiness` first — a warming-up worker takes no tasks. If workers are ready, a routing failure names the filter that removed the last worker and the component and tenant it looked for; compare that component with the `serves` list of the tenant's workers.

**Workers overloaded.** Add workers to the organization, or split the work: a command in a tools bundle runs on that bundle's own seats, so it stops competing with the Core seat's latency-sensitive traffic.

**Workers crashing or unhealthy.** Check logs for the failing command first. A worker that dies repeatedly on the same command type is usually hitting memory limits from a `fork` pool or a bundle that loads a large model, not a fault in the worker itself.

## The limits

- You never address a worker directly. A command belongs to a component, and the router sends it to a worker that serves that component.
- A worker's components are fixed by its image and kind, not probed or declared on the command line.
- A worker that is running is not necessarily ready. The router skips it until it is `ready`, which is why a freshly started stack can look idle while tasks queue.
- An organization's capacity is set by a platform admin.
- A device is not a worker.
- A custom routing strategy is runtime code. A bundle's commands are always routed to its own seat.

## Where to go next

- [Worker Targeting Guide](./worker-targeting-guide.md): components and targeting when writing commands
- [How an MCP server runs](./how-an-mcp-server-runs.md): tool servers, each in a seat of its own
- [Troubleshooting Guide](./troubleshooting-guide.md#worker-not-receiving-tasks): a worker that takes no tasks
- [Distributed Command System](./distributed-command-system.md): what a command is before it is routed
