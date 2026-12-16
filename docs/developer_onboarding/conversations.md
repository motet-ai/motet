# Conversations

For the developer whose command or client lists, reads, renames or clears a person's conversations. **Conversations** are chat sessions for a principal in a tenant. The system keeps a registry of conversations (id, title, created_at, updated_at, optional agent and surface) so UIs can list, switch, rename, and clear sessions. This page explains what conversations are, how they relate to memory and the chat API, and how to work with them from commands using the **conversations helper** on MotetContext.

## Which interface to use

| Use case | Use |
|----------|-----|
| **From inside a command** (list/get/clear/register/rename) | **`motet.conversations`** helper. Easiest and delegates to the right command. |
| **From an HTTP client** (UI, integration) | **Conversations API** (`GET/PATCH/POST/DELETE /api/v1/conversations`). See [API Reference](./api-reference.md#conversations-api). |
| **From CLI** | **Motet CLI** `conversations` command group (list, get, clear, rename, delete). See [Motet CLI Reference](./motet-cli-reference.md). |
| **Outside a command** (no MotetContext task_id) | **`motet.do(conversations_list, data=...)`** (and the other conversation commands) with explicit context. |

## What a conversation is

- **What they are**: A registry of conversation metadata per (project, tenant, principal). Each entry has an id, display title, timestamps, optional agent/surface scope, and `parent_conversation_id` (null for root chats). Conversation **history** (messages) and **memory/vector** are stored separately and can be cleared per conversation.
- **Where they live**: Backed by the conversation registry (Redis); list/get/clear/register/rename are exposed as distributed commands and as the **Conversations API** (HTTP) for clients.
- **Relationship to chat**: Starting a chat with a new conversation ID implicitly creates that conversation (register/touch). The Chat API sends messages and streams responses; the Conversations API manages the session list and lifecycle.

## Conversation operations

| Operation | Description |
|-----------|-------------|
| **List** | List conversations for the current principal in the tenant, optionally filtered by agent or surface. Returns id, title, created_at, updated_at, agent_id?, surface_id?, turn_agent_id?, and `parent_conversation_id` (null for root chats) sorted by updated_at descending. Spawn-child chats stay listed under the parent chat agent, set `turn_agent_id` to `core.subagent`, and set `parent_conversation_id` to the parent chat. |
| **Get** | Get one conversation: a page of its history plus memory/vector counts. The page is the newest 50 turns (`page_size`, 1 to 200), oldest message first; pass the answer's `next_cursor` as `cursor` for the turns before them. `next_cursor` is null on the page that starts the conversation, and a cursor no page returned is 422. History items are `user` and `assistant` messages only; tool results are never returned. They can include artifact references for multimodal display, `thinking_text` when provider reasoning was stored (with `thinking_ms`, how long the agent thought, when it was timed), `model_calls` (each model call of the turn as its live activity row read: `label`, `status`, `step`, `duration_ms`, `model`), `tool_summaries` (name, status, preview, and for a shell command `output`, the last 16 KB of what it printed; a failed call has `status: "error"`, a `code` such as `tool_failed` or `timeout`, and the preview "The tool '<name>' failed.", never the error text) when tools ran, `media` (artifact-backed images from this turn), `citations` (the places in the person's files the turn's file tools showed the model, `cited` where the reply names them; same list as the live `end` frame), `cost_usd` when that agent loop recorded a priced estimate, `history_sent` (how much of the conversation the turn's model was sent; the same record as on the live `end` frame), `spawn_children` when that turn created isolated spawn conversations, and `stopped: true` on a reply the person stopped (its text is what had streamed, and its tool summaries are the calls that had finished). Each spawn card includes that child's thinking, tool summaries, and cost when those were stored on the child conversation. The conversation may include `cost_usd` for the priced conversation rollup, `turn_agent_id` when follow-up should use a different agent than the list scope, and `parent_conversation_id` (null for root chats). |
| **Register (touch)** | Ensure a conversation exists in the registry; create or update updated_at. Optional title, agent_id, surface_id (set on create). |
| **Rename** | Update a conversation’s display title. |
| **Clear** | Remove the conversation from the registry and clear conversation-scoped memory and vector data. Isolated descendants (spawn-child chats and workflow `conversation_scope` children) are cleared too. Deleting a child does not delete its parent. |

New conversations are created implicitly when a client starts a chat with a new conversation ID (the chat path registers or touches the conversation). There is no separate “create conversation” endpoint; use register when you need to ensure a session exists from code.

## The conversations helper (from commands)

From inside another command, the preferred way to list, get, clear, register, or rename conversations is the **conversations helper** on MotetContext. It delegates to the conversation commands when task context exists.

- **`motet.conversations.list(limit=100, agent_id=None, surface_id=None)`** – List conversations for the current principal. When you have task context, delegates to the list command; otherwise uses an inner path with motet’s tenant/principal.
- **`motet.conversations.get(conversation_id, cursor=None, page_size=50)`** – Get a page of one conversation (history, `next_cursor`, counts): the newest `page_size` turns, or with `cursor` the turns before the page that returned it. Requires task context; delegates to the get command.
- **`motet.conversations.clear(conversation_id)`** – Clear the conversation (registry + memory/vector) and its isolated descendants. Requires task context; delegates to the clear command.
- **`motet.conversations.register(conversation_id, title=None, agent_id=None, surface_id=None)`** – Register or touch a conversation. Requires task context; delegates to the register command.
- **`motet.conversations.rename(conversation_id, title)`** – Rename a conversation. Requires task context; delegates to the rename command.
- **`motet.conversations.search(query, ...)`** – Passages from the person's own past conversations in the project. It needs `conversations: read` in the manifest; see [Conversation search](./sdk-memory-and-search.md#conversation-search).

Example from a command:

```python
@motet.command()
def my_command(data: MyData, motet: MotetContext) -> Dict[str, Any]:
    """List recent conversations and read one."""
    # List recent conversations (e.g. for a sidebar or export)
    convs = motet.conversations.list(limit=20, agent_id="core.default")

    # Get one conversation’s history and counts, newest page first
    detail = motet.conversations.get(data.conversation_id)
    while detail["next_cursor"]:  # read back to the conversation's start
        older = motet.conversations.get(data.conversation_id, cursor=detail["next_cursor"])
        detail = {**detail, "history": older["history"] + detail["history"], "next_cursor": older["next_cursor"]}

    # Register a new session when starting a flow
    motet.conversations.register(
        data.conversation_id,
        title="Support session",
        agent_id="core.default",
        surface_id="demo_chat",
    )

    # Rename after user edits title
    motet.conversations.rename(data.conversation_id, "Updated title")

    # Clear when user deletes the conversation
    motet.conversations.clear(data.conversation_id)

    return {"conversations": convs}
```

When you do **not** have task context (e.g. outside a command), use `motet.do(conversations_list, data=ListConversationsData(...))` and the other conversation commands directly. For when to use helpers vs composition, see [Distributed Command System – Resource helpers vs command composition](./distributed-command-system.md#resource-helpers-versus-command-composition) and the [SDK Reference](./sdk-reference.md).

## Scoping (agent and surface)

Conversations can be scoped by **agent** and **surface** (e.g. which agent and which channel or app the session belongs to). List accepts optional `agent_id` and `surface_id` filters. Register accepts optional `agent_id` and `surface_id`; when provided, they are stored on the conversation and used for filtered listing. This supports multiple agents and surfaces per principal without mixing session lists.

Surfaces are each organization's. **`GET /api/v1/surfaces`** lists the caller's organization's catalog: the built-ins (`demo_chat`, `openai_compat`, `ops_dashboard`, `cli`), the surfaces its admin created (`POST`/`PATCH`/`DELETE /api/v1/surfaces/...`, CLI `motet surfaces …`, or Manage › Agents › Surfaces), and those its installed bundles declare in `config/surfaces.yaml`, named `<bundle>.<id>` (the `cursor` bundle's `cursor_ide` is `cursor.cursor_ide`; it comes and goes with the install). A chat or list request that names a surface outside the caller's organization's catalog is refused. Agents may restrict which surfaces they use via `allowed_surface_ids` (null/empty = every surface in the catalog); the organization's admin can override that for the organization with `PUT /api/v1/agents/{qualified_id}/surfaces`. A turn whose agent may not use its surface is refused however it starts: a chat request answers 400, and a scheduled run, or a turn bundle code starts (`motet.agents.turn`) inside a conversation on that surface, fails with the same message.

Common surface ids include `demo_chat` (Chat Explorer default channel), `openai_compat` (OpenAI-compatible `/v1` facade), `ops_dashboard`, and `cli`. Chat Explorer can browse conversations across these surfaces.

The OpenAI-compatible `/v1` facade stamps `surface_id` from the agent's surface allow-list when unambiguous (the `cursor` bundle's agent gets `cursor.cursor_ide`), otherwise `openai_compat` ([The OpenAI-compatible endpoint](./openai-compatible-endpoint.md)).
