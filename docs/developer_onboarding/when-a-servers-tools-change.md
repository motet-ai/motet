# When a server's tools change

An MCP server can change its tools after you turned it on. This page is for an organization's admin: it says what your agents are offered when that happens, and what you choose.

```mermaid
graph LR
    A[The server changes its tools] --> B{Do you trust it to change?}
    B -->|No, the default| C[Agents keep what you reviewed]
    C --> D[The server reads Needs review]
    B -->|Yes| E[Agents get the change at once]
    E --> F[A call to a new tool asks an approver first]
```

Unless you say otherwise, your review holds: agents keep the tools you reviewed until you review again. You can instead trust one server to change, and then its changes reach agents at once.

## Held to your review

This is how every server starts.

- A tool the server **adds** is not offered.
- A tool whose **parameters changed** is held: it is not offered, and calls to it are refused.
- A tool the server **stopped listing** is gone.
- A tool whose **description changed** is still offered, with the description you reviewed.

This holds while the server runs. When a server announces that its tools changed, Motet lists it again and applies the same rule. A server that changes without announcing it is listed the next time it starts.

The server's row in Manage then reads **Needs review**, and Home lists it. **Review changes**, or `motet mcp server review example`, lists the tools again with each change marked. Turning it on publishes the new review.

## Trusting a server to change

For a server whose tools are meant to change while it runs, turn on **Trust this server to change its tools** in its review. It is off for every server until you turn it on, and it is your organization's choice, not the publisher's.

| The running server | Held to your review | Trusted to change |
|---|---|---|
| removes a tool | the tool is gone | the tool is gone |
| changes a tool's parameters | the tool is held until you review it | offered with the new parameters |
| changes a tool's description | your reviewed description stays | the server's description is used |
| adds a tool | not offered | offered at once; a call to it asks an approver first |

```bash
motet mcp server review example --trust-changes --yes
motet mcp gallery add weather --no-trust-changes --yes
```

What a trusted server changes is still recorded: its row reads **Tools changed**, with the list. Tools you turned off stay off.

Nobody reviewed a tool the server added. So a call to it waits for an approver, until a tool policy rule names the tool or the server and allows or denies it: `mcp.weather.new_tool`, or `mcp.weather.*` for all of its tools.

Turning the setting on or off is recorded in the audit record, with who did it.

## When the publisher updates a gallery server

A gallery install stays on the version you reviewed. When the publisher publishes a newer one, the server reads **Update to review**, with what its tools changed against your review. A tool new since then starts off. **Review update**, or `motet mcp gallery add <id>` again, installs the new version with your new review.

## Questions from a server

A server can ask the person a question in the middle of a tool call: which environment, which account. The person whose call it is sees the question in the chat, under the server's name and in the server's own words, and may answer or decline. The agent is not shown it. A run with nobody there, such as a schedule, declines by itself.

To keep a server from asking, turn off **Let this server ask people questions** in its review, or:

```bash
motet mcp server review example --no-questions --yes
```

## The limits

- **Trust the publisher before you trust the server.** A trusted server decides, without your review, which tools your agents are offered and what their descriptions tell the model.
- **A review limits what agents are offered and read, not what a server does** behind a tool's name. Approvals, automatic checks and the action record still apply.

## Where to go next

- [Add an MCP server](./add-an-mcp-server.md): connect a server and review its tools
- [Tool policy and approvals](./tool-policy-and-approvals.md): the rule that allows or denies a tool a trusted server added
- [MCP servers: reference](./mcp-servers-reference.md#when-tools-change): how a trusted server behaves for each person, and the settings by name
