# Motet

Build the agent, not the platform: Motet runs your team's AI agents, each organization on machines of its own.

You write agents, commands and tools in Python or TypeScript with the Motet SDK (Apache 2.0), add skills that teach your agents how you work, test it all on your machine, and publish it with `motet deploy`. Motet runs them: each organization's work runs in its own seats, small virtual machines that wake when work arrives and sleep when it is done, with memory, sandboxed workspaces for running code, MCP connections, a credentials vault, cost tracking and traces already in place. Your agents use your model keys and reach your systems through MCP; your apps call them over a REST and streaming API.

Prefer to host it yourself? The whole stack runs on Docker with `motet local up`, and running it for your own company is allowed under the FSL: see [Run it yourself](#run-it-yourself).

Motet is the layer agents run *on*. Commands are the unit of work, workers are the scheduler, built-in tools and MCP are I/O, memory and artifacts are storage, and **bundles are how you extend it**: installable packages of commands, tools, skills, and workflows, written against the Apache-licensed SDK and deployed without touching the runtime.

Motet is built to coordinate agents working together. **Multi-agent orchestration is a first-class promise of the runtime**, not a special mode: a registry holds many agent configurations, any agent can hand work to another, and a workflow can fan several out in parallel and synthesize the results. See [Advanced Motet Concepts](docs/developer_onboarding/advanced-concepts.md).

**Status:** pre-1.0.

**Docs:** [docs.motet.dev](https://docs.motet.dev) ([`llms.txt`](https://docs.motet.dev/llms.txt) for agents)

**SDK:** `pip install "motet-sdk[cli]"` · `npm create motet-bundle`

**License (split):** The runtime under `motet/` is **Functional Source License, Version 1.1 (FSL-1.1-ALv2)** or a commercial license — see [LICENSE-FSL](LICENSE-FSL) and [COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md). The **Motet Developer Kit** in `motet-sdk/` is **Apache 2.0** — see [motet-sdk/LICENSE](motet-sdk/LICENSE) — and so are the two packages an app of your own installs, [`@motet/client`](motet/interfaces/frontend/packages/motet-client/README.md) and [`@motet/react`](motet/interfaces/frontend/packages/motet-react/README.md), with the [sample app](motet/interfaces/frontend/examples/app-on-motet/README.md) that uses them. The documentation in `docs/` is **CC BY 4.0**, published at [docs.motet.dev](https://docs.motet.dev). The licensor is Cantina Consulting, Inc. Third-party licenses: [NOTICES](NOTICES).

## What you do not have to decide

A library will beat Motet to a demo — the first `local up` pulls the published snapshot images. What Motet saves is the second week. From a clean clone, two decisions stand between you and an agent that calls a tool and remembers the answer: supply a model credential, and log in.

These were already made for you: where memory lives (Valkey as the working set, with vector search, and a Postgres change log it is rebuilt from), which embedding model runs and where (baked into a sibling image at build time), how responses stream (SSE and WebSocket), how tools are defined (`@motet.tool`, MCP, more than 50 built-ins registered), how spend is measured (automatic, with pricing for 54 cloud models), who the caller is (Keycloak realm and JWT), where credentials live (an encrypted vault whose record is Postgres), what runs work outliving a request (Taskiq workers), where a tenant's work runs on a deployed stack (that tenant's own seats: microVMs that wake from a snapshot and release when idle), where it runs in production (on seat hosts, each tenant in its own Firecracker microVMs), and how portable you are across providers (seven cloud vendors, plus local and mock adapters, switched by setting).

These are stack defaults rather than library defaults. On the local Compose stack tenancy is scoping on plain workers; on a deployed Firecracker stack each tenant's commands run in that tenant's own seats behind a Valkey gateway. [Why Motet](docs/developer_onboarding/why-motet.md) has the full table and where it stops.

## Run it yourself

The whole stack runs on Docker (`motet local up`): on your machine for development and evaluation, and it is the stack you host yourself. Running Motet for your own company is allowed under the FSL; offering it to others as a service is not. On Docker each organization's seats are containers, not virtual machines, and the Valkey gateway, the egress policy and user grants stay at their code defaults until you turn them on ([Deploying](#deploying)). A production setup of your own (TLS, backups, upgrades) is yours to build; it is not documented.

Python 3.14, [uv](https://docs.astral.sh/uv/), Docker and a C compiler (Xcode Command Line Tools, or `build-essential`) required. Put `MOTET_ANTHROPIC_API_KEY` in `.env` before `local up`: the default model is Claude Haiku 5.5. [`.env.example`](.env.example) lists the other providers' names. Details: [Quick Start](docs/developer_onboarding/quick-start-guide.md#model-api-key).

```bash
uv sync && source .venv/bin/activate   # runtime + SDK from uv.lock, editable

motet local up
```

With the stack up:

| App | URL | Role |
|---|---|---|
| **Chat Explorer** | `/chat/` | Reference chat: agents, conversations, artifacts, streaming |
| **Manage** | `/manage/` | Full admin console: live worker fleet, bundle deploys, schedules, artifacts, spend, and per-task trace visualization |

*Chat Explorer — conversations per project, thinking, the turn's steps in the Activity rail, and per-turn cost.*

![Chat Explorer](docs/images/chat-explorer.png)

*Manage — the seats that run every organization's work, with their live state and load, the platform workers and the hosts, from the first `local up`.*

![Manage](docs/images/manage-seats.png)

Administration and monitoring are part of the runtime, not an add-on: Manage gives you a comprehensive window into what your agents are doing — which seats and workers are healthy, what a task actually executed (rendered as a command graph), where the time and money went — from the first `local up`. Both apps ship with the runtime. Build your own surfaces on the same APIs (`@motet/ui-common` is the shared UI kit). Details: [Chat Explorer](docs/developer_onboarding/chat-explorer.md), [Observability](docs/developer_onboarding/observability-debugging.md).

`motet local up` pulls each Motet image as `ghcr.io/motet-ai/<image>:v<version>`, where `<version>` is the `pyproject.toml` version of this tree. The images are public, so there is no `docker login`. A pre-release version (`.dev`, `rc`) has no published images, so `local up` builds them from this tree, as it does any image the registry does not have. Use `motet local up --build` when you are changing Motet itself.

- **[Developer onboarding](docs/developer_onboarding/README.md)** — concepts, commands, bundles, MCP
- **[Architecture](docs/architecture/current/README.md)** — topology and runtime invariants; read the index plus the one chapter you need
- **[Quick start](docs/developer_onboarding/quick-start-guide.md)** — env, first command, local chat
- **[Local development](docs/developer_onboarding/local-development-setup.md)** — Docker workflow
- **[Your first bundle](docs/developer_onboarding/your-first-bundle.md)** — write an extension: package commands and tools, deploy to the running stack, no core changes

## Capabilities

### Agents and conversations
- **Agent command**: tool-using loop for chat and sub-agents. The loop runs on the agent worker; model, tool, and workflow steps are distributed commands.
- **Conversations**: list, rename, clear, register; scope by agent and surface.
- **Steer a running turn**: send a message while the agent works and it joins the turn. The agent reads it before its next step and answers in the same reply. You can queue it for a turn of its own instead, and you can steer a sub-agent from its own chat.
- **Agents working together**: an agent can run sub-agents and tool calls in the background, message a running sub-agent, give a finished one more work, and ask the agent in another of your chats. If you didn't @-mention that chat, it asks you first.
- **New chat from a chat**: ask to take something up separately and the agent drafts a brief. Your click creates the chat.
- **Details:** [Agent Loop](docs/developer_onboarding/agent-loop.md), [Conversations](docs/developer_onboarding/conversations.md)

### Commands and workers
- **Commands** are the unit of work. Authors write `@motet.command` functions; the runtime routes them to Taskiq workers with task, conversation, and principal context.
- **Routing** sends each command to a worker that serves its component (core, media, platform, a bundle), then by load. The agentic loop stays on one worker; children are dispatched as commands.
- **Resumable commands**: `@motet.command(resumable=True)` bodies can pass `suspend=True` to `do`/`join`/`apply`/`maybe` — the worker slot is released while children run, and the command resumes and survives worker restarts and deploys.
- **Details:** [Distributed command system](docs/developer_onboarding/distributed-command-system.md), [Composition patterns](docs/developer_onboarding/command-composition-patterns.md)

### Tools and MCP
- **MCP** servers each run in their own MCP server seat, started by the first call. Workers talk to a server over Valkey streams, so each worker stays thin.
- **Tools** come from three places: built-in (`core.*`), MCP (`mcp.server.tool`), and bundles (`{bundle_id}.*`).
- **Details:** [How an MCP server runs](docs/developer_onboarding/how-an-mcp-server-runs.md), [Tools reference](docs/developer_onboarding/tool-ecosystem.md)

### Workspaces
- **Agents run code** in a sandboxed workspace for each conversation: a container on the local Docker stack, a microVM on a Firecracker host. Python, Node, git, `gh`, LibreOffice and pandoc are included. Files stay between calls, and results can be saved as artifacts.
- **Isolation:** code in a workspace cannot reach Motet's platform, its data or its credentials, another conversation's workspace or the host. It reaches the public internet; a skill can be held to named hosts.
- **More than one command:** file editing, long-running processes, preview addresses for a web app, and a personal workspace you can attach to several conversations.
- **Details:** [Workspaces](docs/developer_onboarding/workspaces.md), [Workspace tools](docs/developer_onboarding/workspace-tools-reference.md)

### Skills
- **Skills** teach an agent how to do a job: a `SKILL.md` with instructions, plus any scripts it needs. The model sees a short catalog and loads a skill's instructions only when they apply.
- **Bring your own**: skills use the public Agent Skills format, so `motet bundle init my-skills --type skills --from <git URL, zip or folder>` imports published ones.
- **Details:** [Write a skill](docs/developer_onboarding/write-a-skill.md), [Skills reference](docs/developer_onboarding/skills-reference.md)

### Models
- Orchestration uses a **canonical, provider-agnostic** request/stream protocol. Adapters map OpenAI, Anthropic, Gemini, and local APIs.
- Your agentic flows are **model-agnostic**: swap providers by configuration and A/B model performance with little to no additional effort — no rewriting commands.
- **Details:** [Canonical LLM protocol](docs/developer_onboarding/canonical-llm-protocol.md)

### Cost and budgets
- **Usage accounting**: token counts normalized across providers and converted to estimated USD from per-model pricing, on streaming and non-streaming calls alike.
- **Spend budgets**: daily and monthly per-tenant limits checked *before* the provider call, so an over-budget tenant is blocked rather than billed and warned afterward.
- **Spend record**: every priced call is a row in Postgres, kept 400 days by default, with rollups by tenant, principal, and conversation; per-turn `cost_usd` is handed to `after_finalize` hooks for export.
- **Operator surface**: `/api/v1/cost/*`, the Cost tab in Manage, and `motet cost`.
- Costs are estimates for control and attribution, not billing records. Infrastructure cost is not tracked.
- **Details:** [Cost and usage API](docs/developer_onboarding/admin-api-reference.md#cost-and-usage-api)

### Memory, artifacts, workflows
- **Memory**: working / short-term / long-term with hybrid retrieval. Consolidation is opt-in (command or API).
- **Artifacts**: uploads and tool outputs, including multimodal context.
- **Artifact RAG**: chunk and index artifacts; the agent searches the person's files, reads pages or sections, and cites file and page. On by default; `MOTET_ARTIFACT_RAG_ENABLED=false` turns it off.
- **Workflows**: declarative multi-step command compositions; some built-ins are exposed to the LLM as `workflow_*` tools.
- **Details:** [Memory](docs/developer_onboarding/memory-management.md), [Artifacts](docs/developer_onboarding/artifacts-and-multimodal-context.md), [Workflows](docs/developer_onboarding/workflow-system.md)

### Reasoning
- Every turn runs one **agentic loop**. Modes are `auto` (default), `agentic`, and `no_tools`. Parallel work is `core.spawn_agents` from inside the loop — not a second executor.
- **Details:** [Reasoning](docs/developer_onboarding/reasoning.md)

### Bundles, schedules, streaming
- **Bundles** are Motet's extensibility mechanism — think extensions for the runtime. A bundle packages commands, tools, skills, workflows, and config, and installs onto the running stack with lint, deploy, reload, and rollback. New capabilities reach every worker through this first-class path; you never rewrite workers to get a need met.
- **Schedules**: cron, delayed, and recurring commands — work that continues without a live chat turn (`motet.schedules`, `motet.dispatch`).
- **Streaming**: SSE for chat and UI events.
- **Details:** [First bundle](docs/developer_onboarding/your-first-bundle.md), [Schedules](docs/developer_onboarding/scheduled-commands.md), [Streaming](docs/developer_onboarding/streaming-responses.md)

### OpenAI-compatible API
- Optional `/v1` facade (`chat/completions`, `responses`, `models`) for Cursor, Open WebUI, and OpenAI SDKs.
- Off by default (`MOTET_OPENAI_COMPAT_ENABLED`). Modes: `passthrough`, `hosted_tools`, or full Motet `agent`.
- **Details:** [The OpenAI-compatible endpoint](docs/developer_onboarding/openai-compatible-endpoint.md)

### Security, tenancy, observability
- JWT / principal context on commands. Tenant and principal come from the verified token, never from the request body; every key and API call is scoped by them.
- **Seats**: on a Firecracker host, a tenant's commands run in that tenant's own seats, one role per microVM (worker, MCP server, bundle, workspace). A seat wakes from a snapshot, holds no database credential, reaches Valkey only through a gateway under its own lease (every key checked against its tenant), reads the vault through the API with that lease and can open only its own tenant's encryption key, and is released to zero when the tenant has been idle for its TTL. The next command wakes it.
- **Bundles in their own seat**: a tenant's bundle runs in its own seat, and the bundle's code in a sandboxed process inside it that holds no key, no lease and no Valkey connection. Its model calls route to the tenant's worker seats.
- **Record and working set**: Postgres is the record (vault rows and tenant keys, tenants, schedules, budgets, spend, the command audit, and the change log that conversations, memory and vectors are rebuilt from). Valkey is the broker and the working set; a flushed Valkey is rebuilt from the record.
- Task streams, structured events, and the Manage app for traces, worker state and the seat fleet.
- **Details:** [Isolation and encryption](docs/developer_onboarding/isolation-and-encryption.md), [Observability](docs/developer_onboarding/observability-debugging.md)

## MCP

An MCP server is an `mcp` bundle: a manifest whose name is the server id, and a `server.yaml` with the image it runs and its settings. Publishing a version pins the image by digest and stores the server's tool list once; an organization's workers register the tools of the versions it installed, each server runs in its own seat from the first call, and workers stay thin. Only the platform publishes `mcp` bundles today. The stack's own servers (`playwright`, `google_workspace` and others) are published from `config/operator_mcp_servers.yaml` by the deploy and by `motet local up`.

```yaml
# server.yaml
transport: "stdio"
exec_image: "motet-weather-mcp:local"
command: "mcp-weather"
env:
  ACCUWEATHER_API_KEY: "${ACCUWEATHER_API_KEY}"
state_model: "stateless"
visibility: "project"
```

Bundle and command authors call tools by name through `motet.tools` or `tool_execution`. See the [Tools reference](docs/developer_onboarding/tool-ecosystem.md).

## Deploying

`motet local up` runs the stack on your machine with Docker Compose. That
stack is the one this repository runs end to end.

A deployed stack is a main host with Docker Compose, a managed or
self-run Valkey and Postgres, and Firecracker seat hosts so each tenant's commands run in that tenant's own
seats, with the Valkey gateway, the egress policy and user grants set to
`enforce`. Its deploy tooling and the Firecracker host agent are not part of
the published snapshot. The settings a deployed stack turns on, and what the
local stack leaves at its code defaults, are in
[Isolation and encryption](docs/developer_onboarding/isolation-and-encryption.md).

## Project layout

```
.
├── motet/                      # Runtime (FSL / commercial)
│   ├── core/                   # Commands, workers, models, tools, memory, …
│   ├── interfaces/             # FastAPI + Chat Explorer / ops frontend
│   ├── cli/                    # Thin motet entry (implementation in SDK)
│   └── services/
├── motet-sdk/                  # Bundle-author SDK + CLI (Apache 2.0)
├── tests/
├── docs/developer_onboarding/  # Developer guides
├── config/
├── docker/
├── docker-compose.distributed.yml
├── pyproject.toml              # Dependencies and image dependency groups
└── uv.lock                     # Pins every one of them
```

## Development

Python 3.14. CI (`.github/workflows/ci.yml`) holds the tree to file headers, flake8's bug class and two ratchets, the mypy error count and the count of broad `except` handlers that neither raise nor log; style formatting is not enforced.

We are always looking for feedback and folks who want to pilot Motet — email `hello@motet.dev`. Collaborating on Motet itself is invite-only (same address). We are not accepting unsolicited pull requests. To extend the runtime, write a [bundle](docs/developer_onboarding/your-first-bundle.md). Style and tests for people working in this tree: [Contributing](docs/developer_onboarding/contributing-guide.md).

## License and docs

- **Onboarding:** [docs/developer_onboarding/](docs/developer_onboarding/README.md)
- **Architecture:** [docs/architecture/current/](docs/architecture/current/README.md)
- **Security:** [SECURITY.md](SECURITY.md)
- **Commercial terms:** [COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md)

Runtime (`motet/`): FSL-1.1-ALv2 or commercial. SDK (`motet-sdk/`) and client packages (`@motet/client`, `@motet/react`) with their sample app: Apache 2.0. See [NOTICES](NOTICES) for third-party licenses.
