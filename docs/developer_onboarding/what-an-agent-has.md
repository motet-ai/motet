# What an agent has on day one

You build none of this. An agent in a new organization has all of it on its first turn, except the integrations, which an admin installs.

```mermaid
graph LR
    Agent((Your agent))
    Agent --> Models[Models<br/>seven vendors, your keys]
    Agent --> Tools[Built-in tools<br/>web, files, images, schedules]
    Agent --> Workspace[A workspace<br/>a computer for the conversation]
    Agent --> Memory[Memory and files<br/>kept across conversations]
    Agent --> Integrations[Integrations<br/>your systems, each person's sign-in]
    Agent --> Others[Other agents<br/>hand off, or run several at once]
```

## Models

Seven cloud vendors behind one protocol: OpenAI, Anthropic, Gemini, xAI, Meta, DeepSeek and Moonshot. An agent names its model in its settings, and calls run on your organization's own keys ([Supported Models](./supported-models.md)).

The limit: when a provider declines a request, the turn ends there. Nothing retries it on another provider.

## Built-in tools

More than 50 tools are registered before you write one. They cover web search, fetching a page over HTTP or in a browser, generating images, running code, reading and storing memory, creating schedules, finding and reading files, searching past conversations, and starting other agents ([Tools reference](./tool-ecosystem.md)).

The agent does not carry all of them in every request. It searches the catalog and calls what it finds, so a tool you add, or an integration an admin installs, is found the same way.

Most work with no setup. The rest need a connected device, a provider key, or an integration.

## A workspace

A computer for the conversation, on a seat of its own: a shell, files that are still there on the next call, long-running processes, and a preview address for a server the agent started. A skill's scripts run in a workspace of their own, and a person can keep one across conversations ([Workspaces](./workspaces.md)).

Nothing in a workspace can reach the platform's data or credentials. What goes in and what comes out is carried by the platform, file by file.

## Memory and files

The agent remembers what a person tells it, across conversations: facts about them, and instructions on how they want it to work. Each turn sees the facts that match the message. Facts are kept by person, project and organization, and a person can see and remove their own ([Memory](./memory-management.md)).

Uploads and the files tools produce are kept, and the agent can search and read them ([Artifacts](./artifacts-and-multimodal-context.md)).

## Integrations

A gallery of MCP servers is ready to install, GitHub, Google Workspace and a browser among them. An admin installs one, or adds any hosted MCP server by its URL, and reviews its tools before agents can use them ([MCP Integration](./mcp-integration.md)).

Each person signs in to an outside service themselves, so an agent acts there as that person and no one else ([The Lockbox](./lockbox.md)).

The limit: a server added by URL must be on a public address. An agent cannot reach a system on your private network.

## Other agents

An agent can hand a conversation to another agent, or start several at once and gather what they return. A workflow can do the same with fixed steps ([Several agents on one problem](./advanced-concepts.md)).

## Where to go next

- [How a turn works](./how-a-turn-works.md): what happens when someone sends your agent a message
- [What Motet is](./what-motet-is.md): the three layers this is the middle of
