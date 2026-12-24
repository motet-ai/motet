# Chat stream reference

For the developer whose client reads a chat turn's stream: an app of your own, a script, or a renderer for another surface. This page lists every event of the stream, and its fields. [Streaming Responses](./streaming-responses.md) covers reading the stream, reconnecting, and what a command may write to it.

This is the protocol `POST /api/v1/chat` speaks when `stream` is `true`. Every frame is one named event and one line of JSON:

```
event: <name>
data: <json object>

```

Every frame that comes from the turn's task stream carries its entry id as an `id:` line (`task_created` and a synthetic `error` have none); there is no `retry:` line. The chat POST itself cannot be resumed, but the turn can: see [When the connection drops](./streaming-responses.md#when-the-connection-drops).

## Fields on every frame

| Field | Type | Present | Meaning |
|---|---|---|---|
| `agent_id` | string | when known | Qualified id of the agent the frame belongs to, such as `core.default` or `expert-panel.researcher` |
| `parent_agent_id` | string | nested loops only | The agent that started this loop: the parent of a `core.spawn_agents` child, or the agent whose tool, handoff or workflow step started another agent's turn (a panelist a bundle tool invites with `motet.agents.turn`); the conversation's primary agent omits it |

Route each frame to a pane by `agent_id`. A client that ignores both fields still works; it interleaves every agent into one transcript.

`task_id` is on `task_created` (the first frame), `steered`, `end`, `suspended`, `error`, `agent_turn_start`, `agent_turn_complete` and `reasoning_step`, and nowhere else. A frame has no `timestamp` or sequence number, and no tenant, command or other internal id.

## Failures inside a turn

A tool call or workflow step that fails does not end the turn: the agent reads the error and usually carries on. Its frame (`tool_execution_failed`, `tool_execution_completed` with `status: "error"`, `workflow_step` with `status: "failed"`) says so with the same fields as the `error` frame, plus a reference:

| Field | Type | Meaning |
|---|---|---|
| `error` | string | A message safe to show a user, such as `The tool 'mcp.google_workspace.search_docs' failed.` Never the exception text |
| `code` | string | `tool_failed` or `step_failed`, or a more specific cause from the [`error` codes](#error) (`timeout`, `no_worker_available`, `cancelled`, ...) |
| `retryable` | boolean | Whether the same call could succeed if made again |
| `retry_after_seconds` | integer or null | Seconds to wait before retrying, when known |
| `error_ref` | string or null | Quote it when reporting the failure. It is the id of the command that failed: `GET /api/v1/logs?command_id=<error_ref>` shows its seat log lines, and Audit has its row |

The full error stays on the server: in the logs under `error_ref`, on the tool call's record, and in the observation the agent reads.

## Order and terminal frames

A turn runs `task_created` first, then `agent_turn_start`, usually `turn` (`PREPARING`), `conversation_analyzed`, `turn` (`THINKING`), then `usage`, `reasoning_step`, tool frames and `token` frames as the loop works, `turn` (`RESPONDING`, `COMPLETING`), and one terminal frame. The stream closes after it.

| Terminal frame | Means |
|---|---|
| `end` | The turn finished. `stop_reason` says how |
| `suspended` | The turn handed tool calls back to the caller and waits to be resumed |
| `error` | The turn failed. After a failure inside the agent loop, an `end` with `stop_reason: "error"` and empty `content` follows it |

The stream forwards only the event names below. A command can write other names onto the turn's task stream with `motet.stream_event`, but the chat stream drops them. `GET /api/v1/events` carries events a command publishes with `motet.publish_event`.

## Events

### `task_created`

The first frame of every turn: the task the turn runs as. Keep it: `POST /api/v1/tasks/{task_id}/cancel` stops the turn, and `GET /api/v1/tasks/{task_id}/events` reattaches to it after a dropped connection. It has no `id:` line and no agent fields.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `task_id` | string | always | The turn's task |

```json
{"task_id": "5f0c2b1e-7d7a-4d3b-9a39-2f4b1c9e8a10"}
```

### `token`

A chunk of the reply. Tokens are batched, so one frame may carry several words. Append `t` to build the text. When an agent writes, uses a tool and writes again, the later part's first chunk starts with a blank line.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `t` | string | always | The next chunk of the reply |
| `agent_id` | string | when known | See [Fields on every frame](#fields-on-every-frame) |
| `parent_agent_id` | string | nested loops | See [Fields on every frame](#fields-on-every-frame) |

```json
{"t": "Price is $12.", "agent_id": "core.default.spawn-1", "parent_agent_id": "core.default"}
```

### `thinking`

Extended thinking from a model that supports it. Append `text` until `is_complete` is true. This is raw model reasoning, not the structured `reasoning_step`.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `text` | string | always | The next chunk of thinking |
| `is_complete` | boolean | always | True on the last chunk of this thinking block |
| `thinking_ms` | integer | on the frame that ends a model call's thinking | How long that call thought, in milliseconds, from the request to the end of its thinking. The turn stores the total as `thinking_ms` on the history item |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `turn`

| Field | Type | Present | Meaning |
|---|---|---|---|
| `state` | string | always | `PREPARING`, `THINKING`, `RESPONDING` or `COMPLETING` |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `usage`

The loop's running totals after each model call. The counters are totals for the turn so far, not deltas.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `prompt_tokens` | integer | always | |
| `completion_tokens` | integer | always | |
| `total_tokens` | integer | always | |
| `cache_read_tokens` | integer | always | |
| `cache_creation_tokens` | integer | always | |
| `reasoning_tokens` | integer | always | |
| `tool_time_ms` | integer | always | Time spent in tools so far |
| `cost_usd` | number | when priced | Cost so far. Absent means unknown, not free |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

```json
{"prompt_tokens": 1200, "completion_tokens": 80, "total_tokens": 1280, "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0, "tool_time_ms": 0, "cost_usd": 0.0042, "agent_id": "core.default"}
```

### `tool_execution_started`

| Field | Type | Present | Meaning |
|---|---|---|---|
| `tool_name` | string | always | Canonical tool name, such as `core.web_search` |
| `tool_call_id` | string | always | Matches the `tool_execution_completed` or `tool_execution_failed` frame for this call |
| `label` | string | when the tool has one | The step in plain words, such as `Searching your files`, at most 80 characters. Show it in place of `tool_name`; without it, show the tool name. Every core tool has one; a workflow reads `Running the <title> workflow` from its name; an MCP tool has its server's own title; a bundle tool has the label it declares (`presentation={"activity": ...}` on `@motet.tool`) |
| `workflow_id` | string | when a workflow step runs the call | The workflow whose step this call is |
| `workflow_step_id` | string | when a workflow step runs the call | The step (its `workflow_step` frames' `step_id`). The step's own row already says what ran, so a client can leave this call out of the step list |
| `background` | boolean | when the agent does not wait for the call | `true`: the agent goes on while the call runs. Its `tool_execution_completed` or `tool_execution_failed` frame can come many steps later, after reply text. A turn that ends without one never read the call's result |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `tool_execution_completed`

The tool returned.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `tool_name` | string | always | |
| `tool_call_id` | string | always | |
| `status` | string | always | `success`; `auth_required` when the tool needs the user to authorize a service (an `auth_required` frame follows); `error` when the tool returned an error result, such as an MCP result marked `isError` |
| `duration_ms` | integer or null | always | Null when not measured |
| `preview` | string | always | Up to 200 characters of the result; empty when the result is not an object or is an error result |
| `error` | string | `status: "error"` | See [Failures inside a turn](#failures-inside-a-turn) |
| `code` | string | `status: "error"` | |
| `retryable` | boolean | `status: "error"` | |
| `retry_after_seconds` | integer or null | `status: "error"` | |
| `error_ref` | string or null | `status: "error"` | |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `tool_output`

A running tool's output while it runs: what a `core.code_shell` or `core.skill_shell` command prints, or what a bundle tool writes with `motet.tool_output(text)`, in pieces sent about every quarter second. It comes between that call's `tool_execution_started` and `tool_execution_completed`; show it on the call's card, as a live tail. The model does not see it: the tool's result is unchanged. Each piece is at most the last 4 KiB a stream printed in that quarter second, so a noisy command's view stays current; `skipped` says how many bytes were dropped before it. A call streams at most 1 MiB; past that one frame says `truncated`, and the rest is in the result.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `tool_name` | string | always | |
| `tool_call_id` | string | always | The call this output belongs to |
| `stream` | string | with `text` | `stdout` or `stderr` for what a command printed; `progress` for an MCP server's report of how far its call is (one line, such as `40% Fetching page 4`) |
| `text` | string | a piece of output | The output since the previous frame, as UTF-8 text |
| `skipped` | integer | a piece of output | Bytes dropped before `text` to keep the view current; 0 when none |
| `truncated` | boolean | once, past the cap | The live output stopped here; the result carries the rest |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

```json
{"tool_name": "core.code_shell", "tool_call_id": "toolu_01", "stream": "stdout", "text": "added 212 packages in 6s\n", "skipped": 0, "agent_id": "core.default"}
```

### `tool_question`

A question an MCP server asks the person while one of its tools runs. It comes between that call's `tool_execution_started` and its end. Show `message` as the server's words, under the server's name, with one control per field in `schema` (a flat form of text, number and yes/no fields), and send the person's answer to `answer`: `POST` with `{"action": "accept", "content": {...}}` or `{"action": "decline"}`. Only the person whose call it is can answer, once, before `expires_at`. The call waits for the answer; the model does not see the question. A second frame with `closed` ends it: the question was answered, ran out of time, or its call ended. A turn with nobody to ask (a schedule's run, a client that runs its own tools) never gets this frame: the question is declined for the person.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `tool_name` | string | always | |
| `tool_call_id` | string | always | The call the question belongs to |
| `ask_id` | string | always | The question's id |
| `server_id` | string | the question | The MCP server that asks |
| `message` | string | the question | The server's question, in its own words |
| `schema` | object | the question | The fields the server asks for: `properties` (each with a `type` of `string`, `number`, `integer` or `boolean`, and optionally `title`, `description`, `enum`, `default`) and `required` |
| `expires_at` | number | the question | Unix seconds after which the server is told nobody answered |
| `answer` | string | the question | The path to `POST` the answer to |
| `closed` | boolean | the closing frame | The question is over |
| `action` | string | the closing frame | `accept`, `decline` or `cancel` (nobody answered, or the call ended) |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

```json
{"tool_name": "mcp.deploy.release", "tool_call_id": "toolu_02", "ask_id": "5f0c1d", "server_id": "deploy", "message": "Which environment?", "schema": {"required": ["environment"], "properties": {"environment": {"type": "string", "enum": ["staging", "production"]}}}, "expires_at": 1794790000.0, "answer": "/api/v1/mcp/asks/5f0c1d", "agent_id": "core.default"}
```

### `activity`

One row of what the turn is doing, for a step that has no tool card: each model call ("Calling the model", with `model` once the model is known) while it runs, and each command declared with a label, such as a bundle's `@motet.command(activity="Looking up orders")`. The runtime writes it, never a command's own code. A row starts `running`, may be updated while running (`model` once a model call resolved its model, or `detail` naming the tool whose arguments the model is writing), and ends `done` or `failed`; match the frames by `activity_id` and replace the row. Key on `activity_id` and `status`, not on `label` text, which is display copy. Model call rows are kept with the turn: conversation history returns them as the assistant item's `model_calls`. Other rows are live only.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `activity_id` | string | always | The row: the same id on its running, updated and finished frames |
| `label` | string | always | What the step is, in plain words |
| `status` | string | always | `running`, `done` or `failed` |
| `source` | string | always | `motet` for Motet's own steps, the bundle's id for a bundle command |
| `round` | integer | inside an agent loop | The loop round (`step` on `reasoning_step`) |
| `detail` | string | sometimes, while running | More about the running step (`Preparing core.code_shell`) |
| `model` | string | a model call, once its model is known | The model that answers (`claude-haiku-5-5`); kept on its later frames |
| `duration_ms` | integer | `done`, `failed` | |
| `code` | string | `failed` | A stable code clients branch on |
| `error` | string | `failed` | A fixed, user-safe message, never the error's own text |
| `retryable` | boolean | `failed` | |
| `retry_after_seconds` | integer | `failed`, when known | |
| `error_ref` | string | `failed` | Finds the full error in the worker log, the seat log (`/api/v1/logs?command_id=`) and Audit |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

```json
{"activity_id": "cmd_7f3a", "label": "Calling the model", "status": "running", "source": "motet", "round": 2, "detail": "Preparing core.code_shell", "model": "claude-haiku-5-5", "agent_id": "core.default"}
```

### `tool_execution_failed`

The tool raised. The agent sees the failure and usually carries on, so this frame is not terminal.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `tool_name` | string | always | |
| `tool_call_id` | string | always | |
| `status` | string | always | `error` |
| `error` | string | always | User-safe message; see [Failures inside a turn](#failures-inside-a-turn) |
| `code` | string | always | |
| `retryable` | boolean | always | |
| `retry_after_seconds` | integer or null | always | |
| `error_ref` | string or null | always | |
| `duration_ms` | integer | always | |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

```json
{"tool_name": "mcp.google_workspace.search_docs", "tool_call_id": "call_8f2", "status": "error", "error": "The tool 'mcp.google_workspace.search_docs' failed.", "code": "tool_failed", "retryable": false, "retry_after_seconds": null, "error_ref": "5f0c2a9e-3b1d-4c7e-9a40-2d8e6f1b7c33", "duration_ms": 412, "agent_id": "core.default"}
```

### `reasoning_step`

One iteration of the agent loop.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `kind` | string | always | `reasoning_step` |
| `step` | integer | always | Loop iteration, from 1 |
| `thought` | string | always | What the agent decided this iteration |
| `action` | string or null | always | The tool or action it chose; null when it only answered |
| `observation` | string or null | always | What came back, cut to 200 characters plus `...`. For a failed tool it is only `The tool '<name>' failed.` |
| `goal` | string | when set | |
| `spawn_children` | array | `core.spawn_agents` only | One object per child: `child_conversation_id`, `agent_id`, `title` |
| `strategy` | string | always | `agentic_loop` |
| `source` | string | always | `reasoning` |
| `task_id` | string | always | |
| `trace_id` | string | always | Same as `task_id` |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `workflow_step`

| Field | Type | Present | Meaning |
|---|---|---|---|
| `workflow_id` | string | always | |
| `workflow_name` | string | always | |
| `step_id` | string | always | |
| `step_name` | string | always | |
| `command_type` | string | always | The command the step runs |
| `status` | string | always | `started`, `completed` or `failed` |
| `duration_ms` | integer | after the step | |
| `error` | string | `failed` only | User-safe message; see [Failures inside a turn](#failures-inside-a-turn) |
| `code` | string | `failed` only | `step_failed`, or a more specific cause such as `timeout` |
| `retryable` | boolean | `failed` only | |
| `retry_after_seconds` | integer or null | `failed` only | |
| `error_ref` | string or null | `failed` only | |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `conversation_analyzed`

The turn's analysis of the incoming message. Every value is an object, not a string, and the keys inside depend on the analysis mode (`metadata.analysis_mode`), so treat them as informational.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `intent` | object | lightweight and skipped modes, or when requested | `primary` (for example `general`, `tool_usage`, `question`) and `confidence` |
| `tone` | object | as `intent` | `emotion`, `urgency`, `satisfaction`, `communication_style`, `confidence` |
| `complexity` | object | as `intent` | `level`, `estimated_turns`, `scope`, `tool_requirements`, `expertise_needed` |
| `context` | object | as `intent` | `needs_clarification`, `references_previous`, `missing_info`, `resolved_references` |
| `reasoning` | string | always | |
| `metadata` | object | always | `analyzer_type`, `analysis_mode` (`lightweight`, `skipped` or `full`), `model` and counts |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

```json
{"intent": {"primary": "tool_usage", "confidence": 0.7}, "tone": {"emotion": "neutral", "urgency": "normal", "satisfaction": "neutral", "communication_style": "casual", "confidence": 0.5, "fallback_reason": "lightweight_analysis"}, "reasoning": "Lightweight analysis completed", "metadata": {"analyzer_type": "lightweight", "analysis_mode": "lightweight"}, "agent_id": "core.default"}
```

### `agent_turn_start`

An agent's turn began. The first frame that carries `task_id`; keep it to cancel the turn.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `agent_id` | string | always | The agent whose turn began |
| `parent_agent_id` | string | nested loops | |
| `task_id` | string | always | The turn's task, for `POST /api/v1/tasks/{task_id}/cancel` |

```json
{"agent_id": "core.default", "task_id": "task-xyz789"}
```

### `agent_turn_complete`

A nested agent's turn finished (a workflow step's agent, for example). The root turn ends with `end` instead.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `next_task_id` | string | another turn starts | The turn that runs next in the conversation: a queued message's, or one that waited for this turn. Follow it at `GET /api/v1/tasks/{next_task_id}/events` |
| `agent_id` | string | always | |
| `parent_agent_id` | string | nested loops | |
| `final_response` | string | always | The nested agent's reply; empty when its turn failed (`stop_reason: "error"`) |
| `media` | array | always | As on `end` |
| `citations` | array | always | As on `end` |
| `usage` | object | when known | As on `end` |
| `cost_usd` | number | when known | |
| `history_sent` | object | when known | As on `end`, for the nested agent's turn |
| `stop_reason` | string | when set | As on `end` |
| `task_id` | string | always | |

### `auth_required`

A tool call needs the person's own account or token for a service and cannot use it. Without handling it, such a call looks like a hang. The turn then ends with `end` and `stop_reason: "auth_required"`. The frame says which of three things the person must do (`action`) and everything a client needs to offer it:

| Field | Type | Present | Meaning |
|---|---|---|---|
| `service_id` | string | always | The MCP service, such as `google_workspace` |
| `display_name` | string | always | Name to show the user |
| `message` | string | always | What to tell the user |
| `state` | string | always | `needs_connection` (the person has no entry), `needs_consent` (they have one and have not allowed this server to use it in this project), `needs_reconnect` (it stopped working), `needs_scopes` (a skill needs a scope the person's sign-in does not hold) or `not_a_person` (the call runs as no person) |
| `action` | string | always | `connect`, `allow` or `reconnect`; empty where there is nothing the person can do: `not_a_person`, and `needs_scopes` when the service's sign-in offers none of the missing scopes |
| `kind` | string | always | How the entry is made: `sign_in` (send the person to `authorization_endpoint`) or `token` (take a token from them and `PUT` it to `entry_endpoint`) |
| `entry` | string | always | The person's lockbox entry the service uses, such as `github` |
| `consumer` | string | always | What asks for the entry, `mcp:{server}`; the name to allow |
| `reason` | string | `needs_reconnect`, `needs_scopes` | Why the entry stopped working, such as `check_failed` or `refresh_refused`; with `needs_scopes`, `scopes_missing` or `scopes_not_recorded` (the entry records no scopes to check) |
| `authorization_endpoint` | string | `kind: "sign_in"` | Where to send the person to sign in; with `needs_scopes` it carries `add_scopes`, so the new sign-in adds the scopes and keeps what the old one held. Absent for a token: there is no sign-in to start |
| `entry_endpoint` | string | always | `PUT` a token here (`{"token", "allow": consumer}`), for `kind: "token"` |
| `allow_endpoint` | string | always | `PUT {"on": true}` here to allow the server, for `action: "allow"` |
| `required_scopes` | array | always | Scopes the service asks for, as strings; with `needs_scopes`, the missing scopes the reconnect asks for |
| `missing_scopes` | array | always | With `needs_scopes`, the scopes the skill needs that the sign-in does not hold; otherwise empty |
| `scopes_not_offered` | array | always | With `needs_scopes`, the missing scopes the service's sign-in does not offer, which no reconnect can grant; otherwise empty |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `mcp_not_installed`

A tool call named an MCP server the organization has not installed. The call answers the model with a message saying so, and the turn goes on; show the person the notice so an admin can install the server.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `service_id` | string | always | The server, such as `playwright` |
| `display_name` | string | always | Name to show the user |
| `message` | string | always | What to tell the user |
| `gallery_url` | string | always | Where an admin installs it (Manage's MCP servers page) |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `seat_budget_full`

A tool call needed a seat (an MCP server, a workspace) and the organization's running seats already hold its seat budget, the memory they may hold at once. The call answers the model with an error, and the turn goes on; show the person the notice, since only finishing other conversations or an admin raising the budget makes room.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `tool_name` | string | always | The tool that was called |
| `message` | string | always | What to tell the user: the budget, what the seats hold and what the call needed |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `keep_awake_offer`

The agent asks the user to keep a workspace running while they are away (`core.code_process` or `core.skill_process` with `action: "offer_keep_running"`), because a job it started there pauses when the organization goes quiet. The turn goes on; show the user a card with the question, one button per choice and the cost line. A button keeps the workspace running as the user: `POST /api/v1/workspaces/conversations/{conversation_id}/keep-awake` with `bundle_id`, `skill_name` and the choice. The agent cannot keep it running itself.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `tool_name` | string | always | The process tool that asked |
| `tool_call_id` | string | always | Its call |
| `conversation_id` | string | always | The conversation whose workspace it is (the parent's, for a sub-agent working in it) |
| `bundle_id` | string | always | The skill's package for a skill's workspace; empty for the conversation's own |
| `skill_name` | string | always | The skill for a skill's workspace; empty for the conversation's own |
| `workspace` | string | always | The workspace in the user's words: "The agent's own code" or "Skill pdf" |
| `running` | array | always | The names of the programs running in it |
| `cap_seconds` | number | always | The longest the organization lets one be kept running |
| `choices` | object | always | Each choice (`1h`, `4h`, `8h`, `until_finished`) to the seconds it lasts once held to the cap |
| `message` | string | always | The question to show |
| `cost_note` | string | always | One line on what it costs |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `conversation_offer`

The agent offers the user a new chat on one topic (`core.start_conversation`). Nothing exists yet: show a card with the title, the whole brief and one button, and on the click call `POST /api/v1/conversations/{conversation_id}/start` with `offer_id`, `title`, `brief` and `mode`. With `mode` `discuss` the brief is the new chat's first message and nothing runs. With `do`, let the user read and change the brief, then send it to the returned `conversation_id` through `POST /api/v1/chat` as their message. A reload finds the card on the call's `tool_summaries` row (`conversation_offer`) and the chats already made in `started`.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `tool_name` | string | always | `core.start_conversation` |
| `tool_call_id` | string | always | Its call |
| `offer_id` | string | always | The card's id; one card creates one chat |
| `conversation_id` | string | always | The conversation the card is in |
| `title` | string | always | The new chat's title |
| `brief` | string | always | What the new chat starts from, at most 8,000 characters |
| `mode` | string | always | `discuss` or `do` |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `steered`

A person sent a message to this conversation while the turn ran, and it joined the turn: the agent reads it before its next step. Every client that reads the turn's stream receives it, so a second tab can show the message too. For the request that sent it, this is the first frame, and the turn's own frames follow. A message sent while the turn stores its reply starts the next turn: the request's `steered` then names that turn.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `task_id` | string | always | The turn the message joined |
| `conversation_id` | string | always | The conversation it was sent to. A message to a sub-agent arrives on the stream of the turn that started the sub-agent and names the sub-agent's conversation |
| `message_id` | string | always | The message's id in the conversation |
| `sender` | string | always | `person` |
| `text` | string | always | What it says |
| `attachments` | array | always | The files sent with it |
| `sent_at` | number | always | When it was sent, in Unix seconds |
| `not_applied` | array | always | The settings of its request the turn did not take, such as `model_name`: the turn had already chosen its model and limits |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `steer_taken`

The agent has read messages sent to the conversation; what it does from here takes them into account. A turn that a waiting message started (the turn before it named it in `next_task_id`) opens with this frame, so a client that follows it shows what the turn answers. A client that has not shown one of the messages shows it here.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `conversation_id` | string | always | The conversation whose agent read them, as on `steered` |
| `messages` | array | always | The messages, in the order they were sent: each has `message_id`, `sender`, `text`, `attachments` and `sent_at`, as on `steered`. `sender` is `parent` for what an agent told a sub-agent it started, which has no `steered` frame |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `end`

The turn finished. Terminal.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `content` | string | always | The whole reply, also when it was streamed as `token` frames. Empty after an error or a stop |
| `stop_reason` | string | when set | How the turn ended; see the table below |
| `media` | array | normal end | Media the turn produced: `artifact_id`, `type`, `media_type` (`image`, `video`, `audio` or `file`), `mime_type`, `alt` |
| `citations` | array | normal end | The sources the turn's tools showed the model, in the order it saw them, numbered `citation_id` (`S1`, `S2`...), each with `kind`, `label` (for display), `snippet` (the sentences that best match the query and the reply), `tool_name` and `cited`. `kind: "file"`: a place in the person's files from `core.search_artifacts` or `core.artifact_read`, one per file, page and section: `artifact_id`, `file`, `page`, `section`, `api_path`; `cited` when the reply names its page, or its section or file. `kind: "link"`: a web page or record from `core.web_search`, a bundle tool's `sources` or an MCP tool's resource links, one per URL or record: `title`, `url` (`http`/`https`) or `record_id`, `page`, and `source` (`core.web_search`, the bundle, or the MCP server); `cited` when the reply names its URL, record id, title or host. Show the cited ones as the reply's sources. Empty when no tool gave a source |
| `usage` | object | when known | Token counters for the turn, as on `usage` without `tool_time_ms` |
| `cost_usd` | number | when known | Cost of the turn; may be `0` |
| `history_sent` | object | when known | How much of the conversation the turn's model was sent: `tokens` (the history's estimated tokens, at four characters a token, the agent's instructions included), `size` (the turn's history size in tokens) and `limited_by` (what set it: `setting`, `context_window`, `context_window_unknown`, `price_step`, `max_prompt_tokens` or `max_cost_usd`), `turns_sent` (earlier turns sent), `turns_left_out` (the earliest turns not sent), `prompt_tokens` and `cache_read_tokens` (the turn's model calls: the whole prompt, and the part read from the provider's cache) |
| `auth_required` | boolean | `stop_reason: "auth_required"` | `true` |
| `service_id`, `display_name`, `message`, `state`, `action`, `kind`, `entry`, `consumer`, `reason`, `authorization_endpoint`, `entry_endpoint`, `allow_endpoint`, `required_scopes`, `missing_scopes`, `scopes_not_offered` | | `stop_reason: "auth_required"` | The same fields as the `auth_required` frame, with the same values |
| `next_task_id` | string | another turn starts | The turn that runs next in the conversation: a queued message's, or one that waited for this turn. Follow it at `GET /api/v1/tasks/{next_task_id}/events` |
| `task_id` | string | always | |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

| `stop_reason` | Meaning |
|---|---|
| `stop` | The agent finished |
| `length`, `content_filter` | The model stopped on its token limit or its provider's filter |
| `max_iterations`, `max_model_calls` | The turn's budget ran out; offer Continue ([Agent loop](./agent-loop.md#turn-budgets-and-continue)) |
| `max_cost`, `max_prompt_tokens`, `max_tool_time` | Another turn limit was reached |
| `stalled` | The loop stopped making progress |
| `auth_required` | A tool needs authorization; see `auth_required` |
| `cancelled` | The turn was stopped. Not a failure; `content` is empty |
| `error` | The turn failed; the `error` frame before this one says why |
| absent | A turn that ran without tools |

```json
{"content": "Quantum computers use qubits...", "media": [], "citations": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 80, "total_tokens": 1280, "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0}, "cost_usd": 0.0042, "history_sent": {"tokens": 3400, "size": 100000, "limited_by": "setting", "turns_sent": 4, "turns_left_out": 0, "prompt_tokens": 1200, "cache_read_tokens": 0}, "stop_reason": "stop", "agent_id": "core.default", "task_id": "task-xyz789"}
```

### `suspended`

The turn handed tool calls back to the caller and waits, or waits for an approver. Terminal for this stream; the turn stays alive to be resumed, so it is not cancelled when the stream closes. `stop_reason` is never `suspended`: this frame is the signal.

With `approval`, a call needs approval under the organization's tool policy, or a command on the person's own device waits for them: show the person `approval.notice`, and do not run `handed_back_tool_calls` yourself. When `approval.you_decide` is true the person decides it from your app: show each of `approval.commands` (the command text is the matching `handed_back_tool_calls` entry's `parameters.command`, with its `asks` and, for `escalate`, the agent's `reason`) and offer `approval.choices`: `approve` (`POST approval.decide.approve` with `{}`), `always_allow` (the same with `{"remember": true}`: it saves `suggested_patterns` as the person's rules for that device) and `reject` (`POST approval.decide.reject`). Your client receiving the frame counts as showing it; a request nobody showed is announced on the person's device after half a minute. To know when it is decided, react to `core.approval_decided` (an event handler, or a webhook your backend relays) or read `GET /api/v1/approvals?mine=true&conversation_id=` now and then. When an approver decides, the turn resumes as a new task (`resume_task_id` on the request): follow it at `GET /api/v1/tasks/{resume_task_id}/events`, or read the conversation when it ends, where its reply lands.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `checkpoint_id` | string | always | The checkpoint the turn resumes from |
| `handed_back_tool_calls` | array | always | The calls for the caller to run: `tool_call_id`, `tool_name`, `parameters` |
| `content` | string | always | Text the agent produced before handing back |
| `usage` | object | when known | As on `end` |
| `approval` | object | waiting for approval | `approval_id`, `tool_names`, `expires_at`, `notice` (the sentence to show the person), `deciders` (`approvers`, `person_or_approvers`, `person`, `person_then_approvers`), `you_decide`, `choices`, `commands` (per gated command: `tool_call_id`, `device_id`, `escalate`, `reason`, `asks`, `suggested_patterns`) and `decide` (the approve and reject routes); when sub-agents or an asked conversation wait, `approval_ids`, `subagents` (how many sub-agents) and `you_decide` instead |
| `next_task_id` | string | another turn starts | The turn that runs next in the conversation: a queued message's, or one that waited for this turn. Follow it at `GET /api/v1/tasks/{next_task_id}/events` |
| `task_id` | string | always | |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

### `error`

The turn failed. `error` is a message safe to show a user, `code` is stable to branch on, and `retryable` / `retry_after_seconds` say whether sending the same request again can work and how long to wait. Internal detail (worker routing, breaker state, stack traces) is only in the server logs; quote `task_id` when you report a failure.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `error` | string | always | User-safe message |
| `code` | string | always | See the table below |
| `retryable` | boolean | always | |
| `retry_after_seconds` | integer or null | always | Seconds to wait before retrying, when known |
| `error_type` | string | `command_failed` only | The exception type a command raised |
| `task_id` | string | once the turn started | |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

```json
{
  "error": "Your workspace is starting up. Try again in a few seconds.",
  "code": "tenant_waking",
  "retryable": true,
  "retry_after_seconds": 10,
  "task_id": "task-xyz789",
  "agent_id": "core.default"
}
```

| `code` | Meaning | Retry |
|---|---|---|
| `tenant_waking` | The tenant's seats are starting | yes, after `retry_after_seconds` |
| `no_worker_available` | No worker can take the turn right now | yes, after `retry_after_seconds` |
| `service_recovering` | Recent failures paused dispatch for this tenant | yes, after `retry_after_seconds` |
| `unavailable` | A backing service failed | yes, after `retry_after_seconds` |
| `timeout` | The turn ran past its time limit | yes |
| `agent_not_found`, `access_denied`, `tenant_disabled`, `invalid_request` | The request cannot succeed as sent | no |
| `turn_failed`, `internal_error` | The turn failed | no |
| `turn_running` | A turn runs in the conversation and this request cannot join it; the frame's `task_id` is that turn | yes, once it ends |
| `queue_full` | The conversation already has ten queued messages | no |
| `not_queued` | The queued message's turn has started, or it was deleted | no |
| `tool_failed`, `step_failed` | Only on a tool or workflow-step frame, not on `error`; see [Failures inside a turn](#failures-inside-a-turn) | as `retryable` says |

A failure is never sent as `token` or `end` content: do not render it as the agent's reply. A stop is not an error: it arrives as `end` with `stop_reason: "cancelled"`.

Failures found before the stream starts are HTTP errors, not frames: an unknown `agent_id` is `404` (`agent_not_found`), another principal's `conversation_id` is `403`. The body is `{"detail": "<message>", "code": "...", "retryable": ..., "retry_after_seconds": ...}`, with a `Retry-After` header when a wait is known. The non-streaming form (`stream: false`) answers every failure this way, with the status from the table in [API Reference](./api-reference.md#errors).

## Event bus

`GET /api/v1/events` is a separate stream: the caller's tenant event bus (command and turn lifecycle, and events commands publish), not the chat token stream. Each frame is `event: event_bus` with the event as `data`. Frames without a tenant (some `task_state_changed` and `task_completed` payloads) are not streamed. A comment line as soon as the stream is subscribed, and every 20 seconds while it is quiet, keeps it open; skip lines that start with `:`.

`event_kinds=records.changed` also streams the organization's record changes: a frame of kind `records.changed` whenever a record a page shows was written, naming the records (`runs`, `approvals`, `cost`, `schedules`, `policy`, ...) and, for runs, the task ids, never what changed. A frame with `data.resync: true` means changes may have been missed: refetch whatever you show. Manage and Chat Explorer refresh their pages this way; a client of your own can too, refetching through the usual APIs:

```bash
curl -N -H "Authorization: Bearer $MOTET_JWT_TOKEN" "$MOTET_API_URL/api/v1/events?event_kinds=records.changed"
```

```json
{
  "kind": "core.agent_turn_started",
  "source": "worker",
  "data": {
    "command_id": "9162fa6c-d018-4c5a-9e2a-0b1c2d3e4f5a",
    "command_type": "core.agent_turn",
    "status": "started",
    "tenant_id": "acme",
    "conversation_id": "conv-42",
    "task_id": "task-123"
  }
}
```

## Task streams

### `task_end`

Task streams only (`GET /api/v1/tasks/{task_id}/events`, and the execute routes with `Accept: text/event-stream`): the last frame of a command's or workflow's stream, written by its worker. Terminal. A turn's stream ends with `end` or `suspended` instead.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `status` | string | always | `completed`, `failed`, `cancelled`, or `paused` (a workflow waiting on a handback, an answer or an operator) |
| `task_id` | string | always | The task |
| `result` | any | `completed` | The command's data, up to 256 KiB |
| `result_truncated` | boolean | large results | Read the whole result from `GET /api/v1/tasks/{task_id}/result` |
| `code` | string | `failed`, `cancelled` | As on [`error`](#error) |
| `error` | string | `failed`, `cancelled` | As on [`error`](#error) |
| `retryable` | boolean | `failed`, `cancelled` | As on [`error`](#error) |
| `retry_after_seconds` | integer or null | `failed`, `cancelled` | As on [`error`](#error) |
| `error_type` | string or null | `failed` | The exception type the command raised, as on [`error`](#error) |
| `workflow_run_id` | string | `paused` | The paused run; resume it with `POST /api/v1/workflows/runs/{workflow_run_id}/resume` |
| `suspend_reason` | string | `paused` | Why it paused |
| `agent_id` | string | when known | |
| `parent_agent_id` | string | nested loops | |

```json
{"status": "completed", "task_id": "task-xyz789", "result": {"table": "name  value\n----  -----\nx         1"}}
```

## Where to go next

- [Streaming Responses](./streaming-responses.md): reading the stream, reconnecting after a drop, writing to it from a command
- [Draw a turn](./draw-a-turn.md): what to show for each frame
- [Errors and retries](./errors-and-retries.md): what each `code` asks of your app
- [API Reference](./api-reference.md#chat-api): the chat request
