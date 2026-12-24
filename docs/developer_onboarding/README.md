# Motet documentation

Build the agent, not the platform: Motet runs your team's AI agents, each organization on machines of its own. Motet is pre-1.0.

Start at [Home](./home.md), which sends each reader to their own way in, or with [What Motet is](./what-motet-is.md). This page is the full index, by section.

## Understand

- **[What Motet is](./what-motet-is.md)** — what you build, what your agents get, what Motet runs
- **[Why Motet?](./why-motet.md)** — the case for it, what it costs, and when something lighter fits
- **[What Motet decides for you](./what-motet-decides-for-you.md)** — each decision a library leaves open, Motet's answer, and where the answers stop
- **[What an agent has on day one](./what-an-agent-has.md)** — models, tools, a workspace, memory, integrations, other agents
- **[How a turn works](./how-a-turn-works.md)** — from a message to a reply and its record
- **[How organizations are kept apart](./how-organizations-are-kept-apart.md)** — machines, a data store and a key for each organization

## Build agents

1. **[Build agents](./build-agents.md)** — the promise, the path and the guides
2. **[Get started](./get-started.md)** — the CLI, a sign-in and a first reply
3. **[Build your first agent](./build-your-first-agent.md)** — instructions, a model and tools, published and answering
4. **[Connect it to your systems](./connect-your-systems.md)** — a tool, an MCP server or a skill
5. **[From your machine to production](./from-your-machine-to-production.md)** — run, test and check locally, then CI, staging and production, what each step proves, and the way back
6. **[See what your agent did](./see-what-it-did.md)** — each turn's steps and cost, and where to look when one goes wrong
7. **[Put it in front of people](./put-it-in-front-of-people.md)** — Chat Explorer, the API, your own app, a schedule

## Guides for builders

- **[Your first bundle](./your-first-bundle.md)** — a command and a tool of your own, run locally, published and called
- **[Building your first command](./building-your-first-command.md)** — end to end, with tests
- **[Write a tool](./write-a-tool.md)** — the function, the description a model reads, the schema, who is calling
- **[How an agent finds a tool](./how-an-agent-finds-a-tool.md)** — search and call, and an agent that starts with few tools
- **[Tools reference](./tool-ecosystem.md)** — names, every built-in tool, calling a tool from code
- **[Write a skill](./write-a-skill.md)** — instructions and scripts an agent loads only when they apply
- **[When a server's tools change](./when-a-servers-tools-change.md)** — what agents are offered, trusting a server to change, questions from a server
- **[Credentials for an MCP server](./mcp-oauth-credentials.md)** — whose credential a server uses, and how it is handed over
- **[Workflows reference](./workflow-system.md)** — every field of a workflow file, loops, conditions and the `motet.workflows` calls
- **[Build a workflow](./building-workflows.md)** — write the steps as a file, run it, let an agent call it
- **[When a workflow pauses](./when-a-workflow-pauses.md)** — questions, approvals, and workflows that call workflows
- **[Run work on a schedule](./scheduled-commands.md)** — create a schedule, give it an end, find out why one stopped
- **[Memory](./memory-management.md)** — what is kept about a person: the layers, facts, what a turn sees, background extraction
- **[Artifacts and Multimodal Context](./artifacts-and-multimodal-context.md)** — how an upload or a tool's result reaches the model
- **[Workspaces](./workspaces.md)** — a conversation's `/scratch` on its own seat: the four kinds, what persists, what it cannot reach
- **[Connect your machine as a device](./connect-your-machine-as-a-device.md)** — let your agents work with files, programs and the clipboard on your own machine, and what to do when a device tool is missing
- **[Several agents on one problem](./advanced-concepts.md)** — a workflow that fixes the cast, or an agent that picks it
- **[Reasoning](./reasoning.md)** — the agent loop and parallel sub-agents
- **[Compose commands](./command-composition-patterns.md)** — `do`, `join`, `apply`, `maybe`
- **[Test a bundle](./testing-strategies.md)** — a mock context, stubbed calls, failures, fan-out
- **[Publish and install a bundle](./bundle-scoping-and-visibility.md)** — publish, install for an organization, check it can be seen and run
- **[Example Bundles](./example-bundles.md)** — complete builds
- **[Common Patterns](./common-patterns.md)** — reusable shapes
- **[Best Practices](./best-practices.md)** — including retry-safe command design
- **[Identity and authorization in your code](./identity-and-authorization.md)** — who a command runs for, where role checks belong, reading a credential
- **[Observability & Debugging](./observability-debugging.md)** — traces, events, diagnosis

## Add agents to your app

1. **[Add agents to your app](./agents-in-your-app.md)** — the promise, its limits and the path
2. **[Add an agent to your app](./add-an-agent-to-your-app.md)** — your own sign-in, `@motet/client` and `@motet/react`, and a sample app
3. **[Conversations, agents and what a turn asks](./conversations-agents-and-asks.md)** — conversations, an agent picker, approvals, questions and sign-ins, and the rest of the client
4. **[Draw a turn](./draw-a-turn.md)** — what the agent is doing, its sub-agents and failures, on the message
5. **[Errors and retries](./errors-and-retries.md)** — every failure an app can meet and what to do
6. **[Each user's data](./each-users-data.md)** — what a user can see and remove, and what needs an admin
7. **[The OpenAI-compatible endpoint](./openai-compatible-endpoint.md)** — when the client you already have is enough

## Run your organization

1. **[Run your organization](./run-your-organization.md)** — the promise, its limits and the path
2. **[A tour of Manage](./tour-of-manage.md)** — the admin console, group by group
3. **[People and roles](./people-and-roles.md)** — invite, give roles and duties, remove
4. **[Model keys](./model-keys.md)** — whose key each provider's calls use
5. **[Model endpoints](./model-endpoints.md)** — your own model server or gateway
6. **[Integrations and packages](./integrations-and-packages.md)** — MCP servers and bundles, reviewed before they are on
7. **[Add an MCP server](./add-an-mcp-server.md)** — connect a server at a URL, from an image, a package or the gallery, with no code
8. **[Tool policy and approvals](./tool-policy-and-approvals.md)** — allow, needs approval, deny; approvers; automatic checks
9. **[What agents did](./what-agents-did.md)** — the record of what ran, the action record and its reviewers
10. **[Spend and budgets](./spend-and-budgets.md)** — what drives cost, who spent it, four limits
11. **[Your people's data](./your-peoples-data.md)** — what is private, the privacy setting, deleting a person's data, retention, who read what
12. **[Cases and support requests](./cases-and-support-requests.md)** — reading a person's data: a case, a reason, or what they sent to support
13. **[Credentials](./credentials.md)** — where secrets live and who can use them
14. **[When something goes wrong](./when-something-goes-wrong.md)** — where to look, what you can stop, who to reach

## Security and trust

For the person who reviews Motet before the purchase: one page to read once and cite.

- **[Security and trust at Motet](./security-and-trust.md)** — how organizations are kept apart, what is encrypted and with which key, what leaves, who can read your data, the record, retention and deletion, each with its limits

## Reference

- **[API Reference](./api-reference.md)** — the HTTP API an app or a script calls: chat, conversations, files, workflows, errors
- **[Admin API reference](./admin-api-reference.md)** — organizations and projects, user grants, cost and budgets, provider keys, the vault
- **[MCP servers: reference](./mcp-servers-reference.md)** — every setting, the address rules and the routes for the servers an admin adds
- **[Schedules reference](./schedules-reference.md)** — every keyword, status, limit, route and command for schedules
- **[Authentication](./authentication.md)** — tokens, service accounts, the sign-in flows, an application's own sign-in
- **[Organizations, projects and admin roles](./organizations-and-projects.md)** — how a request names them, the catalog, what each admin role may do
- **[Streaming Responses](./streaming-responses.md)** — SSE, WebSocket, attribution
- **[Chat stream reference](./chat-stream-reference.md)** — every event of a chat turn's stream and its fields
- **[Conversations](./conversations.md)** — chat sessions and scoping
- **[CLI Reference](./motet-cli-reference.md)** — every `motet` group, the common jobs, sign-in and machine-readable output
- **[CLI reference for admins](./cli-for-admins.md)** — the groups that govern an organization: people, policy, people's data, health and keys
- **[SDK Reference](./sdk-reference.md)** — the public API for bundle authors
- **[MotetContext at a glance](./motetcontext-at-a-glance.md)** — what a command reaches through `motet`, in short
- **[Workspace tools](./workspace-tools-reference.md)** — the shells, the file, process and preview tools, and the routes behind them
- **[Skills reference](./skills-reference.md)** — importing skills, image stacks, a skill's network and credentials
- **[The Lockbox](./lockbox.md)** — a person's sign-ins and tokens, the organization's own entries, what an admin sees
- **[Permissions, credentials and identity in a bundle](./sdk-permissions-and-credentials.md)** — manifest permissions, the bundle's credentials, a person's Lockbox entry, service principals
- **[Memory reference](./memory-reference.md)** — a fact's record, recall, the memory policy, the agent's tools, the commands, the CLI and the API
- **[Memory and conversation search in a bundle](./sdk-memory-and-search.md)** — `motet.memory` and `motet.conversations.search`
- **[Events and event handlers](./sdk-events.md)** — publishing, the event catalog, `@motet.on`
- **[The bundle manifest, exec configuration and image](./bundle-manifest-and-image.md)** — `manifest.yaml`, `config/exec.yaml`, and the image a hosted bundle runs on
- **[Bundle packages: reference](./bundle-packages-reference.md)** — publishers, withdrawn versions, what Manage's Packages tab shows
- **[Artifacts reference](./artifacts-reference.md)** — artifact kinds, every `/api/v1/artifacts` route, the store in code
- **[Agents reference](./agents-reference.md)** — an agent's YAML, turn hooks, structured output, handoffs, `AgentData`
- **[Concurrency Primitives](./concurrency-primitives.md)** — locks, events, semaphores and executors for code inside one command
- **[TypeScript bundles](./typescript-bundles.md)** — a tools bundle written in TypeScript with `@motet/sdk`
- **[Supported Models](./supported-models.md)** — providers, flagship ids, and the live catalog
- **[Chat Explorer](./chat-explorer.md)** — what each part of the reference chat UI does
- **[Chat Explorer's code and the shared UI library](./chat-explorer-code.md)** — how it is built, the packages it shares, the APIs it calls

## Run it yourself

The whole stack runs on your machine with Docker (`motet local up`) for development and evaluation. Running Motet for your own company is allowed under the FSL; offering it to others as a service is not. These pages cover the local stack; a production deployment of your own is not documented (`hello@motet.dev`).

- **[Run it yourself](./run-it-yourself.md)** — what you take on, what leaves the stack, and the path
- **[Quick Start](./quick-start-guide.md)** — boot the stack and talk to an agent
- **[Local Development Setup](./local-development-setup.md)** — the Docker workflow
- **[Configuration Reference](./configuration-reference.md)** — every setting
- **[Secure your stack](./secure-your-stack.md)** — TLS, the network, the vault's settings, what is logged, a production checklist
- **[Set up sign-in to Google and GitHub](./set-up-sign-in-services.md)** — the platform's own client with each provider
- **[Package an MCP server as a bundle](./mcp-integration.md)** — publish a server for every organization on your stack
- **[Troubleshooting](./troubleshooting-guide.md)** — when something is wrong

## How it works

- **[Operating System for AI Agents](./operating-system-for-ai-agents.md)** — how the runtime is put together
- **[Core Concepts](./core-concepts-overview.md)** — the vocabulary the rest of these docs assume
- **[Distributed Command System](./distributed-command-system.md)** — the unit of work
- **[Agent Loop](./agent-loop.md)** — the tool-using loop
- **[Isolation and encryption](./isolation-and-encryption.md)** — how organizations' data and compute are kept apart, and encryption at rest
- **[Worker System & Routing](./worker-system-routing.md)** — components, load, and placement
- **[Worker Targeting](./worker-targeting-guide.md)** — pinning work to specific workers
- **[How an MCP server runs](./how-an-mcp-server-runs.md)** — a seat per server and the stream link
- **[Canonical LLM Protocol](./canonical-llm-protocol.md)** — provider-agnostic requests and streams
- **[Device link](./device-link.md)** — the contract between a person's device and their organization's device broker
- **[Project Structure](./project-structure.md)** — navigating the codebase
- **[Contributing Guide](./contributing-guide.md)** — feedback and pilots welcome; no unsolicited PRs; style and tests for this tree
- **[Extending the CLI](./extending-the-cli.md)** — sibling product CLIs

## Find it by topic

| Looking for | Go to |
|---|---|
| Commands | [Command system](./distributed-command-system.md), [First command](./building-your-first-command.md), [Composition](./command-composition-patterns.md) |
| Agents and chat | [Agent Loop](./agent-loop.md), [Agents reference](./agents-reference.md), [Conversations](./conversations.md), [Chat Explorer](./chat-explorer.md), [Add an agent to your app](./add-an-agent-to-your-app.md) |
| Tools and MCP | [Tools reference](./tool-ecosystem.md), [Add an MCP server](./add-an-mcp-server.md), [MCP servers reference](./mcp-servers-reference.md), [MCP credentials](./mcp-oauth-credentials.md), [the Lockbox](./lockbox.md) |
| Models and streaming | [Supported models](./supported-models.md), [Model endpoints](./model-endpoints.md), [Canonical protocol](./canonical-llm-protocol.md), [Streaming](./streaming-responses.md) |
| Memory and artifacts | [Memory](./memory-management.md), [Artifacts](./artifacts-and-multimodal-context.md), [Workspaces](./workspaces.md) |
| Workers and routing | [Worker system](./worker-system-routing.md), [Targeting](./worker-targeting-guide.md) |
| Extending without forking | [First bundle](./your-first-bundle.md), [Publish and install](./bundle-scoping-and-visibility.md), [To production](./from-your-machine-to-production.md), [SDK](./sdk-reference.md) |
| Security and tenancy | [Isolation and encryption](./isolation-and-encryption.md), [Authentication](./authentication.md), [Identity and authorization in your code](./identity-and-authorization.md), [Your people's data](./your-peoples-data.md) |
| Something is broken | [Troubleshooting](./troubleshooting-guide.md), [Observability](./observability-debugging.md) |

## Getting help

We are always looking for feedback and folks who want to pilot Motet — email `hello@motet.dev`. Collaborating on Motet itself is invite-only (same address). We are not accepting unsolicited pull requests. To extend the runtime, write a [bundle](./your-first-bundle.md). Style and test conventions for people working in this tree are in the [Contributing Guide](./contributing-guide.md).

---

**Last Updated**: 2026-10-26

**Status**: Pre-1.0
