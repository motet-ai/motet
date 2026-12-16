# Current-law architecture

This tree is **what Motet is**: names, paths, invariants, and mermaid. It has no decision history, no Status field, and no “superseded by.”

A published snapshot includes **this tree only** from `docs/architecture/`. Decision records, design notes, audits, and other architecture history stay in the private canonical repository.

Agents and humans start here. Load **this index plus the one chapter you need**. Do not glob this folder.

This tree is the **runtime contract**. Onboarding (`docs/developer_onboarding/`) is the **product surface** (how to build and operate). Package READMEs and Python headers are module-facing. Do not copy the same essay into all three. A missing chapter is not a missing system — read the matching onboarding page, then the code. Do not infer absence from the index.

## Topology

```mermaid
graph TB
    Client["Chat Explorer / Manage / API clients"] --> API["motet-api (FastAPI)<br/>vault API: /resolve · /store · /delete"]
    API --> IdP["Identity provider (JWT)"]
    API --> V[("Valkey<br/>broker · state · memory · vectors · vault copy")]
    API --> PG[("Postgres<br/>audit record · vault rows")]
    Sched["Scheduler"] --> V
    PW["Platform worker<br/>seat lifecycle · deploy · idle sweep · audit ingest"] --> V
    PW --> PG
    PW -->|"/lifecycle · /shelf"| HA

    subgraph Host["Firecracker host (main instance or seat host)"]
        HA["Host agent<br/>motet-firecracker"]
        GW["Valkey gateway<br/>per-seat rules"]
        subgraph Seats["Seats (one role each; Docker containers on a Docker stack)"]
            WS["Worker seats"]
            BS["Bundle seats<br/>+ sandboxed bundle process"]
            MCS["MCP server seats"]
            WKS["Workspace seats"]
        end
        HA -->|"start · hibernate · restore"| Seats
    end

    WS -->|"seat id + lease"| GW
    BS -->|"seat id + lease"| GW
    MCS -->|"seat id + lease<br/>own stream link only"| GW
    GW --> V
    WS -->|"vault lease"| API
    BS -->|"vault lease"| API
    WS -->|"stream link (through the gateway)"| MCS
    WS -->|link| WKS
    WS -->|HTTP| Emb["embedding-server"]
    WS --> Prov["LLM providers (adapters)"]
    WS --> Art[("Artifact store<br/>S3-compatible")]
    Dev["People's devices<br/>(motet-device)"] -->|"TLS, device token"| Relay["device relay"]
    Relay -->|"channel (Noise link inside)"| DBS["device broker seat"]
```

Commands travel as Valkey streams. The API, the platform worker and the other platform services connect to Valkey directly; seats (when the host runs the gateway: the EC2 default, and required for bundle and MCP server seats), and local Compose workers go through the Valkey gateway as themselves; a person's device reaches only the device relay, which links it to its organization's device broker seat ([hosting-edge.md](./hosting-edge.md#devices)) ([workers-redis.md](./workers-redis.md)). Seats hold no database credential; the platform worker and the API hold least-privilege audit and vault logins. In lease mode (the default) a seat reads the vault through the API's `/api/v1/vault/resolve` with its lease; an MCP server seat holds a lease only the gateway accepts and a workspace seat none: each gets only what a worker hands it over its link ([seat-access.md](./seat-access.md)). The platform worker starts, hibernates and wakes seats through the host agent ([seat-orchestration.md](./seat-orchestration.md), [firecracker-host.md](./firecracker-host.md)); a hosted stack runs tenant work only on Firecracker seats, and the local stack runs Docker seats instead ([hosting-edge.md](./hosting-edge.md)).

Life of a chat turn:

1. A client calls `/api/v1` with a JWT; the API stamps `tenant_id` / `principal_id` on the command and enqueues `agent_turn` ([commands.md](./commands.md), [auth-oauth.md](./auth-oauth.md)).
2. The tenant's Core seat, which serves the `core` component, picks it up (a released tenant's seat is woken first); the turn gate and agentic loop run there ([agent-turn.md](./agent-turn.md), [workers-redis.md](./workers-redis.md)).
3. From the loop, model calls go through canonical adapters to providers ([llm-protocol.md](./llm-protocol.md)); tool calls run as commands — built-ins on workers, MCP on the server's own seat, which the calling worker starts and reaches over a stream link ([mcp.md](./mcp.md)), device tools on the organization's device broker seat, each leaf on the person's device ([hosting-edge.md](./hosting-edge.md#devices)).
4. Memory and artifacts persist ([memory-artifacts.md](./memory-artifacts.md)), usage becomes cost ([cost.md](./cost.md)), and events stream back to the client over SSE.

## Two clocks

| Surface | Job | When it updates |
|---|---|---|
| **This tree** | What the system is | Same PR as the code. Ships with each `vX.Y.Z` snapshot |
| **Decision archive** | Why we chose it | Private canonical repository only. Not published |

This tree on `main` describes HEAD toward the next snapshot. The export copies these files as they stand at cut. Do not maintain parallel version novels.

If a chapter and the code disagree, the chapter is wrong. Fix it in the same PR.

## Chapters

| Topic | Read |
|---|---|
| Commands / envelope | [commands.md](./commands.md) |
| Agent / turn | [agent-turn.md](./agent-turn.md) |
| LLM protocol | [llm-protocol.md](./llm-protocol.md) |
| Tools / discovery | [tools.md](./tools.md) |
| Skills | [skills.md](./skills.md) |
| Bundles / SDK | [bundles.md](./bundles.md) |
| Workflows | [workflows.md](./workflows.md) |
| Execution / workspaces | [execution-workspaces.md](./execution-workspaces.md) |
| Memory / artifacts | [memory-artifacts.md](./memory-artifacts.md) |
| Privacy: who reads a person's content | [privacy.md](./privacy.md) |
| Embeddings / RAG | [embeddings-rag.md](./embeddings-rag.md) |
| Cost / budget | [cost.md](./cost.md) |
| Scheduling | [scheduling.md](./scheduling.md) |
| Observability | [observability.md](./observability.md) |
| MCP | [mcp.md](./mcp.md) |
| Workers / Redis | [workers-redis.md](./workers-redis.md) |
| Hosting and devices | [hosting-edge.md](./hosting-edge.md) |
| Seats (Firecracker, Docker): roles, protocol | [seats.md](./seats.md) |
| Seat access: vault, Valkey gateway, egress | [seat-access.md](./seat-access.md) |
| Seat orchestration: ensure, idle, wake | [seat-orchestration.md](./seat-orchestration.md) |
| Seat registry and operator surface | [seat-registry.md](./seat-registry.md) |
| Firecracker host agent | [firecracker-host.md](./firecracker-host.md) |
| Performance targets | [performance.md](./performance.md) |
| Auth / OAuth | [auth-oauth.md](./auth-oauth.md) |
| Versioning / FSL | [versioning-fsl.md](./versioning-fsl.md) |

## Size

Keep the index plus all chapters small enough that an agent can load the index and one chapter. Add a chapter only for a new system; do not grow a chapter into a novel. Decision diaries stay private.

## Not here

- Decision records, design notes, and architecture audits (private canonical repository)
- `docs/developer_onboarding/` — how to build with Motet
- Agent process rules (tests, headers, wire-name checklists) — private canonical repository only
