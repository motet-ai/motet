# How an agent finds a tool

For the builder deciding which tools an agent starts with. A model can call only a tool whose schema was sent with the request, and an organization's catalog is too large to send whole. This page explains how an agent reaches a tool it was never handed.

```mermaid
sequenceDiagram
    participant M as Model
    participant S as core.tools_search
    participant C as core.tool_call
    participant T as The tool
    M->>S: what I am trying to do
    S-->>M: matching tools, each with its schema
    M->>C: tool_name, parameters
    C->>T: run it, if the agent's filter allows
    T-->>M: the result
```

## Knowing about a tool and being able to call it are separate

| What the agent needs | How |
|---|---|
| To learn a capability exists | `core.tools_search` returns matches with their full JSON schemas |
| To call a tool that was not sent with the request | `core.tool_call` runs it by the name the search returned |
| An answer to "how do I ..." about Motet, or a command to schedule | `core.help` returns recommendations and next steps, no schemas |

The split follows how providers cache prompts. A cache matches an exact prefix of tools, then system, then messages. A schema in the tools list is paid for on every call and can break the cached prefix when the list changes. The same schema arriving in a tool's result is paid for once and leaves the prefix alone. So schemas are disclosed in the messages, and only a small set of tools needs to be sent every time.

```python
# 1. Search by what you are trying to do, not by keywords
result = motet.tools.execute("core.tools_search", {
    "query": "navigate to a website and take a screenshot",
    "limit": 5,
})
# Each hit comes back with its JSON schema and a similarity score

# 2. Call one by the canonical name the search returned
result = motet.tools.execute("core.tool_call", {
    "tool_name": "mcp.playwright.browser_navigate",
    "parameters": {"url": "https://example.com"},
})
```

Phrase the query as what you are trying to do: "navigate to a website and take a screenshot", not a pile of keywords. Ranking is by meaning when the discovery index is available and by words when it is not.

## Workflows are reached the same way

A workflow is exposed under the name `workflow_<workflow_id>`. Search returns it beside tools, and `core.tool_call` runs it:

```python
result = motet.tools.execute("core.tool_call", {
    "tool_name": "workflow_web_research",
    "parameters": {"query": "recent developments in ..."},
})
```

A workflow also appears in an agent's own tool list when its filter selects workflows, so the same process is reachable both ways without being declared twice.

## An agent that starts small

An agent with `tool_filter.mode: discovery` is sent a small set of tools and reaches the rest through search:

```yaml
tool_filter:
  mode: discovery
  required_tools:
    - core.tools_search
    - core.tool_call
```

Four tools are always sent: `core.help`, `core.tools_search`, `core.tool_call` and `core.spawn_agents`. So are the tools a turn pins by keyword and any the filter marks as required. `max_tools` bounds what the conversation keeps from earlier turns on top of those.

## Search cannot get around the filter

- Search and call both apply the calling agent's tool filter, so search cannot list a tool the agent may not call.
- A tool registered as hidden from agents is refused by both.
- `core.tool_call` refuses to call itself.
- A call whose parameters do not validate gets the schema back, so the model can repair the call from the result.

## The limits

- The model fills every argument from the schema and the description. Motet has no step that infers or repairs them; see [Write a tool](./write-a-tool.md#let-the-schema-do-the-work).
- An agent whose `max_tools` is smaller than the always-sent tools plus its largest pinned group loses part of that group on the next turn that does not pin it.
- Search ranks by words alone when the discovery index is not available.

## Where to go next

- [Agent loop](./agents-reference.md#configuring-agents-in-a-bundle-yaml): `tool_filter`, `max_tools` and the rest of an agent's settings
- [Tools reference](./tool-ecosystem.md): the search tools' parameters, and every built-in tool
- [Write a tool](./write-a-tool.md): descriptions and schemas that search and models can use
