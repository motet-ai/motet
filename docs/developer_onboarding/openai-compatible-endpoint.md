# The OpenAI-compatible endpoint

Motet can answer the OpenAI HTTP API, so a client that already speaks it (the OpenAI SDKs, LangChain, Open WebUI, Cursor) can use Motet by changing its base URL and its key.

```python
from openai import OpenAI

client = OpenAI(base_url="https://motet.example.com/v1", api_key="sa_2026...")
client.chat.completions.create(
    model="openai/gpt-4o-mini",
    messages=[{"role": "user", "content": "hello"}],
)
```

The key is a Motet service account's token. Model ids are `provider/model`, matching what `GET /api/v1/models` reports ([Supported Models](./supported-models.md)).

## When it is enough

| You want | Enough? |
|---|---|
| One place to call several model vendors, with spend recorded and capped | Yes |
| Motet's tools or your MCP servers run for a client you already have | Yes |
| A coding tool with Motet's memory and tools behind it | Yes |
| Each of your app's users as a distinct person, with their own conversations, memory and files | No |
| Approvals, sign-ins to services and questions shown to the person | No |

The dividing line is who is asking. This endpoint signs in with a service account, so every request is that one account. A product with users of its own needs each of them to be a person to the agent, and that is what [Add an agent to your app](./add-an-agent-to-your-app.md) does.

## What you need first

- **The endpoint turned on for your stack.** It is off unless the stack's operator sets `MOTET_OPENAI_COMPAT_ENABLED=true`. It mounts at `/v1` (`MOTET_OPENAI_COMPAT_PREFIX` moves it), outside `/api/v1`, because OpenAI clients hard-code the rest of the path.
- **A service account** with the `api` scope, a mode and the models it may use. A token with no model list can call nothing ([Execution modes](./api-reference.md#execution-modes) has the command).

## Routes

| Endpoint | Purpose |
|----------|---------|
| `GET /v1/models` | Models the credential may use, filtered by its allowlist |
| `POST /v1/chat/completions` | Chat Completions, streaming and non-streaming |
| `POST /v1/responses` | Responses API, streaming and non-streaming |

`/chat/completions` also accepts Responses-shaped bodies (an `input` field instead of `messages`) for clients such as Cursor that post that shape to the chat path. Either inbound shape, and either route, can back a model whose provider adapter is Chat Completions — Motet translates at the edge and picks the outbound adapter from the model registry.

## Modes

A token is bound to one of three modes when it is created, and a request can ask for a weaker one but never a stronger one:

- **`passthrough`** (the default): a gateway to several model vendors. The client runs its own tools.
- **`hosted_tools`**: the gateway, and Motet runs the tools you allow.
- **`agent`**: the OpenAI wire in front of a Motet agent, with its memory, tools and files.

[API Reference](./api-reference.md#execution-modes) has what each mode enables, how a request picks one, and how conversations carry across requests.

## Where to go next

This page is the overview. Deeper operator detail (wire quirks, session banner, thinking, streaming tool-call fragments) lives in the package README next to the implementation.

| Topic | Where |
|-------|--------|
| Env vars | [Configuration Reference](./configuration-reference.md#openai-compatible-api) |
| Service-account `--facade-mode` / `--allowed-models` | [Authentication](./authentication.md) |
| Conversation `surface_id` from agent allow-list (facade) | [Conversations](./conversations.md), [Chat Explorer](./chat-explorer.md) |
| Passthrough gateway cookbook (multi-provider drop-in) | [`openai-gateway`](../../motet-sdk/examples/bundles/openai-gateway/) example |
| Cursor / IDE agent mode + client-tool handback | [`cursor`](../../motet-sdk/examples/bundles/cursor/) example; [Example Bundles](./example-bundles.md#cursor--openai-compatible-ide-backend) |
| Wire behavior, session continuity for stateless clients, thinking, full config | [`motet/interfaces/api/openai_compat/README.md`](../../motet/interfaces/api/openai_compat/README.md) |
