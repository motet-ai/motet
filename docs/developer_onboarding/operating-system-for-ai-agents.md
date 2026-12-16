# Operating System for AI Agents

For a developer meeting Motet for the first time who wants one analogy to hang the parts on. Motet is a pre-1.0 **runtime operating system for AI agents**: the layer that schedules work, owns I/O and memory, and runs your agents and bundles. Think of Motet the way you think of an OS for agent workloads:

| OS idea | In Motet |
|---|---|
| Processes / syscalls | **Commands** (`@motet.command`) |
| Scheduler | **Workers** (Taskiq, routing by component) |
| Devices / I/O | **Tools** and **MCP** (a seat per server, reached over a stream link) |
| Filesystem | **Memory**, **artifacts**, and **artifact RAG** (opt-in retrieval into the turn) |
| Users | **Principal** and **tenant** context |
| Applications | **Bundles** (and workflows) |
| Kernel API | **MotetContext** (`do`, `join`, tools, memory, …) |
| Cron / daemons | **Scheduled commands** and `motet.dispatch` (work off the chat turn) |
| Included shell | **Chat Explorer** (`/chat/`) and **Manage** (`/manage/`) |

## How work runs

Work runs as **distributed commands** on Taskiq workers:

- An **agent turn** is an LLM loop that stays on one worker
- **Model calls, tool calls, and workflows** are commands that may run on other workers
- **MCP** servers each run in a seat of their own; workers call them over a stream link in the organization's Valkey
- **Bundles** hot-load your commands, tools, and workflows without forking core
- **Several agents** coexist in a registry, can hand work to one another, and can run in parallel from a workflow — see [Several agents on one problem](./advanced-concepts.md)

A typical compose stack is API + workers + Redis/Valkey + Postgres + identity (Keycloak in the default local setup).

## Ideas you will keep seeing

- **Commands.** A command is a typed unit of work (`@motet.command`, Pydantic input, `MotetContext`). Tools, memory, model inference, and deploy are commands. The agentic **loop** stays on one worker and dispatches those children.
- **Workers.** Workers dequeue Taskiq tasks. They stay relatively thin because MCP servers are not embedded in each process. Every worker runs in the deployment. A person's own machine connects as a **device** (`motet device`): it runs a small device runtime, not a worker, and device tools reach it through the organization's device broker. See [Worker System & Routing](./worker-system-routing.md#devices).
- **MotetContext.** Injected into every command. Tools, memory, vault, models, agents, workflows, conversations, and `motet.do` / `motet.join` / `motet.apply` live here.
- **Models.** Orchestration speaks a **canonical** protocol. Adapters translate at the provider boundary. See [Supported Models](./supported-models.md) for the catalog and [Canonical LLM Protocol](./canonical-llm-protocol.md) for the request shape.
- **Tools.** Three registries, one namespace: built-in `core.*`, MCP `mcp.server.tool`, bundle `{bundle_id}.*`. See [Tools reference](./tool-ecosystem.md).
- **Workflows and bundles.** Workflows compose commands. Bundles package agents, tools, workflows, and config. See [Your first bundle](./your-first-bundle.md) and [SDK Reference](./sdk-reference.md). For inspectable planning, see the [`plan-mode`](../../motet-sdk/examples/bundles/plan-mode/) example.
- **Reasoning.** Every turn runs the agentic loop. When work splits into independent parts, the loop fans out to parallel sub-agents by calling a tool. See [Reasoning](./reasoning.md).

## The limits

- Motet is pre-1.0.
- An agent turn's loop stays on one worker. Its model calls, tool calls and workflows are the commands that may run on other workers.
- A person's own machine is a device, not a worker.

## Where to go next

- [Why Motet?](./why-motet.md): decide whether it fits
- [Quick Start Guide](./quick-start-guide.md): boot the stack and run a turn
- [Core Concepts Overview](./core-concepts-overview.md): the vocabulary, once things are running
