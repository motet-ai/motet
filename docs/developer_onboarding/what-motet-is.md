# What Motet is

Motet is an operating system for AI agents, run for you as a hosted service. Read it the way you would read any operating system: the programs you write, the services they call, and the system that runs them.

```mermaid
graph TB
    subgraph you [What you build]
        A[Agents]
        T[Tools]
        S[Skills]
        W[Workflows]
        C[Commands]
        G[Triggers]
    end
    subgraph gets [What your agents get]
        M[Models]
        B[Built-in tools]
        K[A workspace]
        Y[Memory and files]
        I[Integrations]
        O[Other agents]
    end
    subgraph runs [What Motet runs]
        N[Isolation per organization]
        D[Identity and roles]
        V[Credentials]
        P[Spend]
        R[Records and approvals]
        X[The API and streams]
    end
    you -->|call| gets
    gets -->|run on| runs
```

| Layer | What is in it | Whose job |
|---|---|---|
| What you build | Agents, tools, skills, workflows, commands, and what triggers them | Yours |
| What your agents get | Models, built-in tools, a workspace, memory and files, integrations, other agents | Already there |
| What Motet runs | Isolation, identity, credentials, spend, records and approvals, the API | Motet's |

## What you build

| You build | What it is | Where it starts |
|---|---|---|
| **Agents** | A named agent: its instructions, its model settings and the tools it may use | `agents/agents.yaml` ([Agent Loop](./agents-reference.md#configuring-agents-in-a-bundle-yaml)) |
| **Tools** | A function the model can call, in Python or TypeScript | `@motet.tool` ([Tools reference](./tool-ecosystem.md)) |
| **Skills** | Instructions, and optionally scripts, that the model loads only when they are relevant | `skills/<name>/SKILL.md` ([Write a skill](./write-a-skill.md)) |
| **Workflows** | Steps in YAML that the model or the API runs as one call | `workflows/*.yaml` ([Build a workflow](./building-workflows.md)) |
| **Commands** | The unit of work under all of the above: typed input, a timeout, and composition | `@motet.command` ([Building your first command](./building-your-first-command.md)) |
| **Triggers** | What starts work without a person typing: a schedule, an event handler, a webhook | `motet.schedules`, `@motet.on` ([Run work on a schedule](./scheduled-commands.md), [Events and event handlers](./sdk-events.md#event-handlers)) |

You ship them as a **bundle**: a versioned package you publish with `motet deploy` and an organization installs. A bundle is packaging, the way a container image is. What you design is the agent and what it can do ([Your first bundle](./your-first-bundle.md)).

What you do not write: how the agent finds its tools, how its loop runs, how a conversation's history is kept and fitted into the model's context. Those are the next two layers.

## What your agents get

Models from seven vendors, more than 50 built-in tools, a workspace to run code in, memory and files, integrations, and other agents to hand work to. An agent in a new organization has all of it on its first turn, except the integrations, which an admin installs. [What an agent has on day one](./what-an-agent-has.md) goes through each.

## What Motet runs

Each organization's work runs on machines of its own, with its own data store and its own encryption key. Around that, Motet keeps who is asking on every request, holds credentials in a vault, meters what every turn costs, records what agents did, and puts a person's approval in front of the actions an organization marks as risky. Your apps reach all of it through one REST and streaming API.

## Why "operating system"

The comparison is exact enough to be useful. Commands are the unit of work, the way processes are. Workers schedule them. Tools and MCP servers are the I/O. Memory and files are the storage. Identity travels with every call, the way a user does. Bundles are how you install something new. [Operating System for AI Agents](./operating-system-for-ai-agents.md) follows the comparison down into how the runtime is put together.

## The limits

- **Your data and your agents' work live on the service**, not on your machines.
- **A quiet organization's machines sleep.** The first turn after that waits for them to start.
- **Motet is pre-1.0.** A release can change the SDK, and a bundle that used what changed has to be republished.

[Why Motet?](./why-motet.md#what-it-costs) has the rest of what this costs, and when something lighter is the better choice.

## Where to go next

- [How organizations are kept apart](./how-organizations-are-kept-apart.md): the isolation, in one picture
- [How a turn works](./how-a-turn-works.md): one request, followed through all three layers
- [What Motet decides for you](./what-motet-decides-for-you.md): each decision this layer makes for you
- [Why Motet?](./why-motet.md): the case for it, what it costs, and when something lighter is the better choice
