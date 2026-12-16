# Core Concepts Overview

For a developer about to build on Motet who wants the whole system on one page first. Five ideas carry most of the system: commands, workers, events, identity, and the context object that ties them together. Everything else is detail built on these.

```mermaid
graph TB
    A[Client] --> B[API Server]
    B --> C[Distributed Orchestrator]
    C --> D[Command Router]
    D --> E[Worker Router]
    E --> F[Workers, each in a tenant's seat]
    F --> GW[Valkey gateway]
    GW --> G[Valkey]
    B --> G
    B --> H[Postgres]
    P[Platform worker] --> G
    P --> H
    F --> I[MCP Servers]
```

## How a request moves through it

A request enters through the FastAPI server, which hands it to the orchestrator. The orchestrator decides what work is needed; the routers decide which worker does it. Workers execute and reach Valkey for coordination, working state and vectors, and MCP servers for external tools. Postgres is the record, written by the API and the platform worker; a worker holds no database credential, and on a deployed stack it reaches Valkey only through the gateway, as its seat.

The part worth noticing is that the orchestrator never picks a worker. It says what needs doing and the router matches that against what workers advertise, which is why adding a worker requires no change anywhere else.

## What a command is

A command is a typed function that runs on a worker, and it is the only unit of work. Model inference, tool calls, memory writes, and your own code are all commands, which is why they compose without adapters between them.

The families you will meet are the [agent loop](./agent-loop.md), which is the tool-using loop (`core.agent_loop`; chat turns enter through `agent_turn`); tool commands, which execute built-ins, MCP tools, or bundle tools; memory commands; model commands for inference and embeddings; and workflow commands for multi-step compositions.

A command is created, routed, queued in Redis, run on a worker and its result written back ([Distributed Command System](./distributed-command-system.md) draws the path). That round trip through Redis is also the cost. A command hop is milliseconds to tens of milliseconds, which is cheap next to a model call and expensive next to a function call.

## Where a command runs

Every command belongs to one **component**: `core` for most core commands and tools, `core.media` for the video commands that run `ffmpeg`, `core.device` for the tools that act on a person's machine, `mcp` for MCP tool calls, `platform` for seat lifecycle and deploys, and `bundle:<id>` for each hosted bundle. A worker's image fixes the components it **implements**, and its kind fixes the ones it **serves**. Routing sends a command to a worker that serves its component.

This matters because placement follows from the command, not from your code. A tenant's Core seat serves `core` and `mcp`, its media seat `core.media`, a bundle's seat that bundle, and its device broker seat `core.device`, running each device tool on a person's connected machine. When nothing serves a component, the platform wakes the seat that does. You never write code that names a worker.

Workers keep their components, current load, health, and readiness in Redis, so routing decisions are made against live state rather than a static config.

One distinction is worth carrying forward: every worker runs in the deployment, while a person's own machine connects as a **device** that runs device tools' leaf work under the allowlists its owner sets. See [Worker System & Routing](./worker-system-routing.md#devices).

**Where a datacenter worker runs.** On a deployed stack a worker is a **seat**: one microVM running one role for one tenant, started and stopped by the platform worker. A tenant's seats wake from that tenant's snapshot when a command arrives, so a quiet tenant holds no running process at all, and are released again once the tenant has been idle for its TTL. Each MCP server, a hosted bundle and a conversation's workspace are seats of their own roles. On the local Compose stack a seat is a container the platform starts for the tenant, and routing does not know the difference.

## How parts hear about each other

Components publish events rather than calling each other.

```mermaid
graph LR
    A[Command Execution] --> B[Event Bus]
    B --> C[Event Subscribers]
    C --> D[UI Updates]
    C --> E[Logging]
    C --> F[Metrics]
```

Commands emit started, completed, and failed events; workflows emit per-step events; workers emit registration and health events. A UI subscribes to get live updates without the orchestrator knowing it exists, which is the same mechanism that makes token streaming and progress indicators possible.

## Who a command runs as

Every command carries a principal ID and a tenant ID, derived from a verified JWT rather than from anything a caller supplies. They travel automatically, so a command several hops deep still knows who asked, and Valkey keys are namespaced by tenant so separation is physical rather than a filter. On a deployed stack it is also a process boundary: a tenant's commands run in that tenant's own seats, and the Valkey gateway refuses a seat any key outside its tenant.

Roles are the exception and are worth stating clearly, because it is an easy wrong assumption: roles live on the `Principal` at the API boundary and do **not** travel on the command context. There is no `motet.roles`. Check permissions where the request arrives, and pass what a command needs as ordinary input.

For how far the isolation goes on each stack, and which modes the deployer sets, read [Isolation and encryption](./isolation-and-encryption.md) before serving untrusted tenants.

## Where state lives

Two stores, with one rule between them. **Valkey** is the broker and the working set: command streams, worker rosters, conversation transcripts and memory with their vector indexes, the vault's read-through copy, and the projections seats read. **Postgres** is the record: vault rows and tenant encryption keys, tenants and their compute domains, schedules, budgets, bundle registries, the spend and seat-time rows, the command audit, and the change log that conversations, memory, vectors and bundle state are rebuilt from. Only platform services (the API, the platform worker, vault-init) hold a database login. Catalog and vault writes go to Postgres first and are projected into Valkey; conversation, memory and vector writes land in Valkey and are appended to a change log the platform worker ingests into Postgres. Either way a flushed Valkey is rebuilt from the record and loses at most the changes not yet ingested. Artifacts are the exception: their record is the object store, each payload beside a metadata sidecar.

## What your code holds: `MotetContext`

Every command receives a `motet` argument that is its whole interface to the runtime. Resources hang off it: `motet.memory`, `motet.tools`, `motet.vault`, `motet.artifact_store`, `motet.events`, plus helpers like `motet.models`, `motet.agents`, and `motet.workflows`. Identity and correlation come from the same object through `motet.task_id`, `motet.conversation_id`, `motet.principal_id`, and `motet.tenant_id`.

Composition lives there too — `motet.do` for one command, `motet.join` for several in parallel, `motet.apply` for one command over many inputs.

Note the plural: `motet.agents` is the helper for listing and invoking agents. There is no `motet.agent` and no `motet.llm`; model access goes through the model commands.

## How it talks to models

Orchestration speaks a canonical request and stream protocol, and per-vendor adapters translate at the boundary. Your code stays on the same commands and types when you switch provider or model profile, and the adapter absorbs the difference in wire format, tool-call encoding, and streaming events.

See [Supported Models](./supported-models.md) for the catalog, [Canonical LLM Protocol](./canonical-llm-protocol.md) for the protocol, and [API Reference](./api-reference.md) for request and response shapes.

## What each choice buys and costs

Six decisions shape how Motet is built. Each one buys something and costs something, and knowing the cost is what tells you when to follow the principle and when to step around it.

| Principle | What it buys | What it costs |
|---|---|---|
| Commands are the unit of work | Scaling is an operational change, not a rewrite; a failure stays in the command that was running | A queue hop: milliseconds to tens of milliseconds, plus wait time under load |
| Components talk through events | A live UI attaches without touching orchestration; observability is a subscriber | Indirection: a stack trace does not span an event boundary |
| Failures are expected | Timeouts, retries and circuit breakers; a failing dependency sheds load | Retries make non-idempotent commands dangerous |
| Observable by default, traced by choice | Logs with correlation IDs, and metrics without configuration | Tracing is off by default; what a command decided and why is yours to log |
| Security is structural | Identity from a verified JWT travels with every command | On the hosted service the boundary between organizations is the virtual machine; on a Docker stack you run yourself it is scoping and defense in depth, not a hardened boundary between hostile tenants |
| One authoring pattern | Resources arrive through one object; a test calls a function with a mock context | Input must be a Pydantic model and the return serializable |

Principles are guidelines. Deviate when performance genuinely requires it, when an external system dictates the shape, or when you are exploring something new — and write down why, so the next person reads a decision rather than an accident.

## The limits

- A command hop costs milliseconds to tens of milliseconds: cheap next to a model call, expensive next to a function call.
- You never write code that names a worker.
- Roles do not travel on the command context. There is no `motet.roles`.
- There is no `motet.agent` and no `motet.llm`; model access goes through the model commands.
- A worker holds no database credential, and on a deployed stack it reaches Valkey only through the gateway, as its seat.

## Where to go next

- [Distributed Command System](./distributed-command-system.md): commands in depth
- [Agent Loop](./agent-loop.md): the tool-using loop
- [Worker System & Routing](./worker-system-routing.md): how routing decides
- [Why Motet](./why-motet.md): how Motet compares to other frameworks
