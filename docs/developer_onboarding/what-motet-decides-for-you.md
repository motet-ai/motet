# What Motet decides for you

A library gets you a tool-using agent in an afternoon. The cost arrives in the second week, when memory, spend, identity and credentials all have to be settled at once ([Why Motet?](./why-motet.md#the-honest-comparison)). This page is the list of what Motet settled, and where the list ends.

## What the service runs

This is the second week, already done. Two decisions stand between a new organization and an agent that calls a tool and remembers the answer: supply a model credential, and sign in. Everything below was chosen for you, and on the hosted service it is also run for you.

| Decision a library leaves open | Motet's answer |
|---|---|
| Where conversation memory lives | Your organization's own Valkey as the working set, with vector search, and a Postgres change log it is rebuilt from |
| Where the record lives | Postgres: vault rows and tenant keys, tenants, schedules, budgets, spend, the command audit. Valkey holds the working set, and a flushed Valkey is rebuilt from the record |
| Which embedding model, running where | EmbeddingGemma 2 (multilingual; one space for text, images and audio), run by the stack itself, never by an embedding provider |
| How responses stream, and how your app calls in | SSE and WebSocket with one event shape, a REST API, and an OpenAI-shaped door for clients that already speak it |
| How tools are defined and called | `@motet.tool`, MCP, and more than 50 built-ins already registered |
| How a model reaches hundreds of them | It searches the catalog and calls what it finds, rather than carrying every schema in every request |
| How spend is measured | Automatically, with per-model pricing shipped for registered cloud chat and reasoning models |
| Who the caller is | A Keycloak realm, JWT, and principal and tenant context on every hop |
| Where credentials are kept | An encrypted vault with its record in Postgres. Each organization's rows are its own, and every row is encrypted under the platform's key |
| What runs work that outlives a request | Workers behind one command API |
| Where agent-written code runs | A workspace: a seat of its own with no path to the platform's data or credentials |
| Who says yes to a risky action | A tool policy per tool or group (allow, needs approval, deny), with approvers in your organization |
| What an agent did, afterwards | The command audit record and each task's trace, in Manage |
| Where an organization's work runs | In that organization's own seats: microVMs that wake from a snapshot when work arrives and release when idle. On a Docker stack you host yourself, in its own Docker seats, made on demand |
| Who runs it in production | The hosted service does: the seat hosts, the upgrades and the stack under your agents are not yours to operate |
| How locked in you are to one provider | Seven cloud vendors (OpenAI, Anthropic, Gemini, xAI, Meta, DeepSeek, Moonshot) plus any server or gateway that answers Chat Completions or Responses — [Supported models](./supported-models.md) |

None of this is exotic. It is the list most teams rebuild, in roughly that order, and the reason the second week costs more than the first.

Cost accounting is the one worth singling out, because it is the least expected: metering works with no configuration at all, since per-model pricing ships with the runtime. It is the kind of thing nobody chooses up front and everybody wants by the time the first invoice arrives.

Tool disclosure is the other. Sending every tool's schema on every request is fine at ten tools and untenable at two hundred, and it leaves anything registered at runtime — an MCP server, a tenant's bundle — permanently out of reach. Motet's default is the other way round: the agent is given the means to search and invoke, and finds the rest when it needs them.

## The limits

The list above is only useful if you can check it, so here is where it ends:

- **Your machine is a stand-in, not the service.** `motet bundle run` and `motet bundle test` run your bundle in its own image beside a local runtime stand-in: state in a file, stub models unless you opt in with your own key. They prove your code, not the platform ([From your machine to production](./from-your-machine-to-production.md)).
- **MCP servers are bundles, not magic.** Each one is an `mcp` bundle that names its image and settings, and an organization runs the servers it installed. A tenant admin adds a hosted server by its URL and reviews its tools before agents can use them; a server that runs from an image is published by the platform.
- **Tenancy is a seat boundary on the hosted service and scoping on a Docker stack.** On the hosted service each organization's commands run in that organization's own seats. A seat reaches Valkey only through a gateway that checks every key against the seat's organization, reads the vault with a lease that opens only its own organization's encryption key, and holds no database credential; the gateway, the host's egress policy and user grants are set to `enforce`. A Docker stack runs organizations' workers as plain containers behind the gateway in `log` mode (refusals recorded, nothing dropped) and enforces user grants. The code defaults are the gateway in `log` mode and user grants off, so a stack assembled by hand is scoping until you set the modes ([Isolation and encryption](./isolation-and-encryption.md#compute-isolation-seats)). No seat is handed a model provider key: a worker seat uses its organization's own key, or asks for the platform's when the organization's provider policy allows it; bundle code never receives either.
- Most of the built-in tools work with no further setup. The rest need a connected device, a provider key, or MCP.

## Where to go next

- [Why Motet?](./why-motet.md): the case for all of this, what it costs, and when something lighter is the better choice
- [How organizations are kept apart](./how-organizations-are-kept-apart.md): the isolation, in one picture
- [Run it yourself](./run-it-yourself.md): the same stack on Docker, and what you take on
