# Build your first agent

You will make an agent with its own instructions, its own model and a fixed set of tools, publish it, and talk to it. It takes about fifteen minutes and no code.

You need the CLI signed in to your organization ([Get started](./get-started.md)), as an admin of it or with a service account, since this publishes.

```mermaid
graph LR
    A[Scaffold] --> B[Write the agent]
    B --> C[Check]
    C --> D[Publish]
    D --> E[Talk to it]
```

## 1. Scaffold

```bash
motet bundle init helpdesk --type app -d "Answers questions about our products"
```

An agent ships in a **bundle**, the package you publish. An `app` bundle holds agents and workflows and has no code. The scaffold writes two files that matter:

```yaml
# manifest.yaml
format_version: "1"
type: app
namespace: "helpdesk"
name: "helpdesk"
version: "0.1.0"
description: "Answers questions about our products"
permissions: {}
```

The namespace is yours once you publish: everything in the bundle is named under it, so the agent below is `helpdesk.assistant`.

## 2. Write the agent

Replace `agents/agents.yaml` with this:

```yaml
# agents/agents.yaml
agents:
  - agent_id: "assistant"
    display_name: "Helpdesk"
    description: "Answers questions about our products"
    system_prompt: |
      You answer questions about Acme's products for Acme's staff.
      Look things up before you answer: search the web with core.web_search
      and read a page with core.http_get. Say where each fact came from.
      If you cannot find an answer, say so.
    model_provider: "anthropic"
    model_name: "claude-haiku-5-5"
    tool_filter:
      mode: "explicit"
      required_tools: ["core.web_search", "core.http_get"]
```

Three things make it yours:

| Field | What it sets |
|---|---|
| `system_prompt` | The agent's instructions. Name a tool the way the catalog does (`core.web_search`); Motet shows the model the name its tool list uses |
| `model_provider`, `model_name` | The model its turns run on ([Supported Models](./supported-models.md)). Leave them out and the agent uses your stack's default |
| `tool_filter` | Which tools it may use. `explicit` is exactly the list you give. The default, `discovery`, lets the agent search the whole catalog for what it needs |

Everything else has a default. The full list of fields is in [Agent Loop](./agents-reference.md#configuring-agents-in-a-bundle-yaml).

You did not write a loop, a tool-calling protocol, or anything to store the conversation. Those are Motet's.

## 3. Check

```bash
motet bundle check helpdesk
```

It runs what publish will run and tells you what it would refuse. A bundle with no code needs no Docker for this.

## 4. Publish

```bash
cd helpdesk
motet deploy dir-deploy .
```

Publishing from your organization installs the bundle for your organization. Nobody else can see it.

## 5. Talk to it

In Chat Explorer, start a new chat and pick **Helpdesk** from the agent list.

Or call the API, naming the agent:

```bash
export MOTET_JWT_TOKEN=$(motet auth token)
curl -N -X POST $MOTET_API_URL/api/v1/chat \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "agent_id": "helpdesk.assistant",
    "messages": [{"role": "user", "content": "What is new in the latest release of Python?"}],
    "stream": true
  }'
```

The reply streams as the agent writes it, with the searches it ran on the way ([How a turn works](./how-a-turn-works.md)).

## 6. Change it

Edit the instructions and run `motet deploy dir-deploy .` again. Each publish is a new version, and the one before it can be put back ([From your machine to production](./from-your-machine-to-production.md#10-take-a-version-back)).

## What you have

An agent of your own, running on your organization's seats, with a record of every turn. From here:

- [Connect it to your systems](./connect-your-systems.md): give it a tool of your own, an MCP server, or a skill
- [See what your agent did](./see-what-it-did.md): the steps and the cost of the turn you just ran
- [Put it in front of people](./put-it-in-front-of-people.md): who can use it, and where
