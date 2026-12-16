# Build agents

Build the agent, not the platform. You write what your agent knows and what it can do. Motet runs it.

```mermaid
graph LR
    subgraph yours [Your work]
        I[Instructions]
        T[Tools and skills]
        W[Workflows]
    end
    subgraph motet [Motet's work]
        L[The agent loop]
        F[Finding tools]
        H[Conversation history]
        M[Memory, files, a workspace]
        R[Running it, recording it, metering it]
    end
    yours -->|publish| motet
```

## What you can count on

- **You write the tool, the instructions and the workflow.** How the agent finds its tools, runs its loop, keeps a conversation's history and fits it into the model's context is Motet's.
- **Your agent starts with a computer, memory, files and the web.** You wire none of it ([What an agent has on day one](./what-an-agent-has.md)).
- **You see what it did and what it cost, turn by turn** ([See what your agent did](./see-what-it-did.md)).

And with a limit you should know first:

- **You connect it to your company's systems without holding their credentials.** It cannot reach a system on a private network.
- **You are not tied to one model vendor.** When a provider declines a request the turn ends; nothing retries it elsewhere.
- **You test on your own machine and publish with one command.** A release of Motet can change the SDK, and a bundle that used what changed has to be published again.

## The path

| # | Page | What you have at the end |
|---|---|---|
| 1 | [Get started](./get-started.md) | The CLI installed, signed in to your organization, a first reply |
| 2 | [Build your first agent](./build-your-first-agent.md) | An agent of your own, with its instructions, model and tools, answering in chat |
| 3 | [Connect it to your systems](./connect-your-systems.md) | The right choice between a tool, an MCP server and a skill |
| 4 | [From your machine to production](./from-your-machine-to-production.md) | Tests, a published version, staging, production, and a way back |
| 5 | [See what your agent did](./see-what-it-did.md) | Each turn's steps and cost, and where to look when one goes wrong |
| 6 | [Put it in front of people](./put-it-in-front-of-people.md) | Your agent in Chat Explorer, behind the API, or in your own app |

New to Motet? Read [What Motet is](./what-motet-is.md) first. It takes five minutes and the path assumes it.

## Guides

Read these when you need them.

| To | Read |
|---|---|
| Write a tool or a command | [Your first bundle](./your-first-bundle.md), [Building your first command](./building-your-first-command.md), [Write a tool](./write-a-tool.md), [Tools reference](./tool-ecosystem.md) |
| Add an MCP server | [Add an MCP server](./add-an-mcp-server.md), [Credentials for an MCP server](./mcp-oauth-credentials.md) |
| Write a skill | [Write a skill](./write-a-skill.md), [Skills reference](./skills-reference.md), [Workspaces](./workspaces.md) |
| Run fixed steps as a workflow | [Workflows reference](./workflow-system.md), [Build a workflow](./building-workflows.md) |
| Run on a schedule or when something happens | [Run work on a schedule](./scheduled-commands.md), [Events and event handlers](./sdk-events.md#event-handlers) |
| Use memory and files | [Memory](./memory-management.md), [Memory reference](./memory-reference.md), [Artifacts](./artifacts-and-multimodal-context.md) |
| Use several agents | [Several agents on one problem](./advanced-concepts.md), [Reasoning](./reasoning.md) |
| Compose commands | [Compose commands](./command-composition-patterns.md) |
| Learn from complete examples | [Example Bundles](./example-bundles.md), [Common Patterns](./common-patterns.md), [Best Practices](./best-practices.md) |
