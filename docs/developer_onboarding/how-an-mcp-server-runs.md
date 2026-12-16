# How an MCP server runs

For a developer or an operator who wants to know what happens between an agent's tool call and an MCP server's answer. Motet runs each MCP server in a seat of its own and reaches it over a stream link, so a server's tools are found and run the same way from every worker.

The picture shows one tool call: the worker asks the platform for the server's seat, starts the server in it, and sends the call over the link.

```mermaid
sequenceDiagram
    participant Agent as Agent Loop
    participant Worker as Worker
    participant Platform as Platform worker
    participant Seat as MCP server seat
    participant Server as MCP Server

    Agent->>Worker: core.tool_execution
    Worker->>Platform: core.ensure_mcp_server_seat
    Platform-->>Worker: seat id and link secret
    Worker->>Seat: spawn (command, environment, sealed)
    Seat->>Server: start
    Worker->>Seat: MCP request on the link's request stream
    Seat->>Server: MCP call (stdio or HTTP)
    Server-->>Seat: MCP response
    Seat-->>Worker: answer on the link's response stream
```

## Where a server runs

Each MCP server runs in its own **MCP server seat**: a microVM on a Firecracker host, a container of the server's pinned image on local compose. The seat serves a **stream link**: a pair of Valkey streams in the organization's own Valkey that carry MCP requests to the server and its answers back. The seat has no owner seat and no exposed port.

## How a call reaches it

The worker that runs a tool call starts the server. It asks the platform for the server's seat (`core.ensure_mcp_server_seat`), reads the server's credential from the vault, and sends the seat a sealed `spawn` with the command and environment to run. The seat starts the server (a stdio process, an HTTP server on its own loopback, or the bridge to a remote server) and answers calls from the link. Several workers can hold a link to the same seat. A hosted bundle's `mcp.*` tool calls run on one of the organization's workers the same way.

## Which tools a server has

An organization runs the `mcp` bundle versions it installed, and nothing else. Each version's tool list was taken once, when the version was published, and is stored with it: workers register the server's tools from that list, and a seat starts only when a call needs it.

## When a seat stops

The platform stops a seat: when the server sat unused past its timeout, when it was uninstalled, disabled or restarted, when a credential its callers share was replaced, and when the organization's seats are released. Operators see each server's state on Manage's **MCP Servers** page or `GET /api/v1/mcp/servers`.

## The limits

- A worker restart does not stop MCP server seats.
- One server failing leaves every other server's tools working.
- Nothing starts before a call: a seat starts only when a call needs it.

## Where to go next

- [Add an MCP server](./add-an-mcp-server.md): connecting a server for your organization
- [Package an MCP server as a bundle](./mcp-integration.md): publishing a server for a whole stack
- [Worker System & Routing](./worker-system-routing.md): how a command finds a worker
- [Isolation and encryption](./isolation-and-encryption.md): what keeps one organization's seats from another's
