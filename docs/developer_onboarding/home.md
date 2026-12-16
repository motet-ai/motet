# Motet documentation

Build the agent, not the platform: Motet runs your team's AI agents, each organization on machines of its own.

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

You write the top row. The middle row is there on an agent's first turn. The bottom row is Motet's job, not yours. [What Motet is](./what-motet-is.md) goes through each.

## Find your way in

| You want to | Start with |
|---|---|
| Build an agent for your company | [Build agents](./build-agents.md) |
| Put an agent inside your own app | [Add agents to your app](./agents-in-your-app.md) |
| Set up and run your organization on Motet | [Run your organization](./run-your-organization.md) |
| Review Motet's security before your organization uses it | [Security and trust at Motet](./security-and-trust.md) |
| Run the stack yourself | [Run it yourself](./run-it-yourself.md) |

## Understand Motet

Six pages that everything else leans on.

1. **[What Motet is](./what-motet-is.md)**: the three layers in the picture above
2. **[Why Motet?](./why-motet.md)**: the case for it, what it costs, and when something lighter is the better choice
3. **[What Motet decides for you](./what-motet-decides-for-you.md)**: sixteen decisions a library leaves open, and Motet's answer to each
4. **[What an agent has on day one](./what-an-agent-has.md)**: models, tools, a workspace, memory, integrations, other agents
5. **[How a turn works](./how-a-turn-works.md)**: from a person's message to a reply and its record
6. **[How organizations are kept apart](./how-organizations-are-kept-apart.md)**: machines, a data store and a key for each organization

Motet is pre-1.0. The full list of pages, by section, is in the sidebar.
