# Connect it to your systems

An agent reaches your company's systems in one of three ways. Pick by what you already have.

```mermaid
graph TD
    Q{What do you have?}
    Q -->|A system that already has an MCP server| M[Add the MCP server]
    Q -->|An API, and logic of your own around it| T[Write a tool]
    Q -->|A procedure, or a script that works on files| S[Write a skill]
```

| | A tool | An MCP server | A skill |
|---|---|---|---|
| What it is | A function you write, in Python or TypeScript | A server that already speaks MCP, yours or a vendor's | Instructions in a `SKILL.md`, with scripts if it needs them |
| Reach for it when | The logic is yours: several calls, a calculation, a rule about your data | The system already offers one, or each person must act as themselves | The agent needs to know how to do something, or to run a script over files in the conversation |
| Who adds it | You publish it in a `tools` bundle | An admin adds it by its URL, or installs it from the gallery | You publish it in a `skills` bundle |
| Where it runs | In your bundle's own process, on a seat of its own | In a seat of its own, one per server | Its scripts run in a workspace, apart from the platform's data |
| Whose credentials | A credential your bundle's manifest names, read from the vault | Each person's own sign-in, or one key for the organization | None: a skill's script gets no credentials |
| What the model sees | The tool's name, description and inputs | The server's tools, after an admin has reviewed them | A line in a catalog until it is needed, then the full instructions |

## A tool

```python
from motet_sdk import motet
from pydantic import BaseModel, Field


class OrderLookup(BaseModel):
    """The order to look up."""

    order_id: str = Field(..., description="The order number, as printed on the invoice")


@motet.tool(
    description=(
        "Look up an order's status and delivery date by its order number. Use it when someone asks "
        "where an order is. Do not use it to change an order. Returns the status and the expected date."
    ),
    name="order_status",
    schema=OrderLookup,
)
def order_status(params: dict) -> dict:
    """Read one order from the order system."""
    return {"order_id": params["order_id"], "status": "shipped", "expected": "2026-12-12"}
```

The description is what the model reads to decide whether to call it: say what it does, when to use it, when not to, and what comes back. [Your first bundle](./your-first-bundle.md) builds, tests and publishes one, and [Write a tool](./write-a-tool.md) covers the description, the schema and who is calling.

## An MCP server

Nothing to write. An admin of your organization adds the server by its URL, signs in or supplies a key, and reviews its tools before any agent can use them:

```bash
motet mcp server check https://mcp.example.com/mcp
motet mcp server add crm --url https://mcp.example.com/mcp
```

Where each person signs in to the service themselves, the agent acts there as that person and sees what they may see ([Add an MCP server](./add-an-mcp-server.md#when-each-person-signs-in-with-their-own-account), [Credentials for an MCP server](./mcp-oauth-credentials.md)).

## A skill

```markdown
---
name: refund-policy
description: How to decide and word a refund. Use when someone asks for money back.
---

1. Find the order with helpdesk.order_status.
2. Inside 30 days of delivery, offer a full refund...
```

The model sees only the name and description until it decides the skill applies, then loads the rest. The format is the public Agent Skills one, so a skill you already have can be imported as it is (`motet bundle init --type skills --from`). [Write a skill](./write-a-skill.md) has the steps.

## The limits

- **Public addresses only.** A tool's bundle and an MCP server added by URL reach the internet, not your private network.
- **A tool reaches only what its manifest names.** Other tools, memory, models and credentials are refused unless the bundle's `permissions` list them, and an admin sees that list before installing it.
- **A workflow is not on this list.** When the steps are fixed and you want them run the same way every time, write a workflow and let the agent call it ([Build a workflow](./building-workflows.md)).
