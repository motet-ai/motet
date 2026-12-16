# Why Motet?

Build the agent, not the platform. Motet is an **operating system for AI agents**, run for you as a hosted service: a scheduler, I/O, memory, identity, and a place to run bundles, with an agent loop on top. You write the agents and publish them; Motet runs them, each organization on machines of its own. The same stack also runs on Docker if you would rather host it yourself ([Run it yourself](./run-it-yourself.md)). [What Motet is](./what-motet-is.md) lays out what you build, what your agents get and what Motet runs; this page is the case for it, and against it.

## The honest comparison

If you are building a demo this afternoon, a library wins. `pip install` and twenty lines of Python will produce a tool-using agent faster than you can publish your first bundle to Motet.

What changes is the second week. A library hands you the loop and leaves the rest open: where conversation memory lives, which embedding model runs and where, how spend is measured, who the caller is, where API keys are kept, what happens to work that outlives the request. Each is a fork in the road. None is individually hard. The cost is that you cannot settle one without touching the others, so they arrive as a single knot somewhere between the demo and the first real user.

Motet has already untied it, and on the hosted service it also runs the result.

[What Motet decides for you](./what-motet-decides-for-you.md) is the list: sixteen decisions a library leaves open, Motet's answer to each, and where the answers stop.

## Where your data goes

On the hosted service your organization's data rests on the service, not on your machines: the working set in your organization's own Valkey, the record in Postgres, files in object storage. Conversations, memory and files are encrypted under your organization's own key ([Isolation and encryption](./isolation-and-encryption.md#tenant-isolation-through-encryption)), and what an organization's admins can read of its people's data is in [Your people's data](./your-peoples-data.md).

[Security and trust](./security-and-trust.md#what-leaves-motet-and-to-whom) lists what leaves the service, and who receives it.

## What it costs

- **Your data and your agents' work live on the service**, in your organization's own seats and Valkey, not on your machines
- **Latency per command hop** (milliseconds to tens of milliseconds, plus queue time)
- **A wake on the first request**: a quiet organization's seats sleep, and the first turn after that waits for them to start (the API answers `tenant_waking` with a time to retry)
- **A contract for your code**: a bundle runs in its own process, imports only the SDK, and reaches only what its manifest's permissions name
- **Pre-1.0**: a release can change the SDK, and a bundle that used what changed has to be republished
- A learning curve: commands, bundles, MCP name formats

A smaller toolkit is enough if you only need an in-process agent loop.

## When Motet fits

Motet is aimed at agents that have to survive contact with production: support and sales agents that call real systems, research agents that gather and synthesize, code review agents, and document pipelines that chunk, index, and answer over uploads.

The common thread is that these need more than a loop. They need to know who is asking, remember across sessions, spend within a limit, stream to a UI, and keep running when one worker dies. That is the problem Motet is shaped around.

- You want agents in production for your company **without building or running the platform under them**
- You want **agents, their tools and integrations, and the record of what they did** in one system
- Several people will build agents, tools and skills against the SDK
- You want a way out: the SDK is Apache-licensed, and the stack your bundles run on also runs on Docker

A provider SDK or a lighter agent library is a better starting point for a single-app chatbot, hard real-time paths, or work that cannot wait on a queue. If your data may not rest on someone else's infrastructure, [host it yourself](./run-it-yourself.md).

## Versus common alternatives

Tools and memory are not the dividing line — every agent library has both. The difference is what they are underneath.

| If you want… | Typical pick | What you get here instead |
|---|---|---|
| A graph you draw and run in-process | LangGraph | Steps run on a worker fleet behind one command API, so work can outlive the request that started it |
| To sketch multi-agent roles in a single file | CrewAI / similar | Agents are registry entries — callable over the API, schedulable, and shipped in a bundle you can hot-deploy |
| Durable workflows as the core abstraction | Temporal + an LLM wrapper | The unit is the **command**, with timeouts, routing by component, and traces attached; workflows compose commands on top |
| Tools and memory that behave the same from every process | Wiring a library's stores and tool registry into a queue yourself | Both are services: memory writes carry the verified caller, and heavy MCP servers are hosted once and shared |
| Hosted agents from one model vendor | A cloud agent product | Hosted too, without the vendor: seven model providers behind one protocol, your own keys, your code in bundles written against an Apache SDK, and a stack you can also run yourself on Docker |

## Where to go next

- **[Operating System for AI Agents](./operating-system-for-ai-agents.md)** — how the runtime is put together underneath
- **[What an agent has on day one](./what-an-agent-has.md)** — what is there before you write anything
- **[Supported Models](./supported-models.md)** — providers and flagship ids
- **[Quick Start](./quick-start-guide.md)** — run the stack on your machine and talk to an agent
- **[Core Concepts](./core-concepts-overview.md)** — vocabulary
