# Streaming responses

For the developer whose client reads a turn's stream, or whose command writes to one. Motet streams a chat turn over Server-Sent Events, so a UI can show tokens, reasoning steps, tool calls, and workflow progress as they happen rather than after the fact.

This page covers what a client receives from `POST /api/v1/chat`, how to read it and reconnect, and what a command may write onto that stream. Every event and its fields are in the [Chat stream reference](./chat-stream-reference.md).

## Server-Sent Events

SSE is plain HTTP with `Content-Type: text/event-stream`, one-way from server to client. Each message is a named event plus a JSON payload, terminated by a blank line:

```
event: <event_name>
data: <json_payload>

```

The blank line is what marks the end of a message — a proxy that strips or buffers it will break the stream, which is the cause of most "no events arriving" reports.

## Endpoints

| Endpoint | Transport | Use |
|----------|-----------|-----|
| `POST /api/v1/chat` with `stream: true` | SSE | Chat completions: tokens, reasoning, tool events |
| `WS /api/v1/chat/ws` | WebSocket | The same frames as SSE, as JSON messages; see [WebSocket](#websocket) |
| `GET /api/v1/events` | SSE | Tenant command and turn events (event bus) |
| `GET /api/v1/tasks/{task_id}/events` | SSE | One task's stream (a command, a workflow or a turn) to its last frame; see [Task stream](#task-stream) |
| `POST /api/v1/commands/{command_type}/execute` with `Accept: text/event-stream` | SSE | Run a command and stream it; `POST /api/v1/workflows/execute` does the same for a workflow |
| `GET /api/v1/workflows/runs/{workflow_run_id}/events` | SSE | A workflow run across its tasks (`?follow=true` waits through a pause); see [Task stream](#task-stream) |

Every endpoint needs a credential: `Authorization: Bearer <token>`, where the token is a JWT from sign-in or a service account token (`sa_...`). See [Authentication](./authentication.md).

`GET /api/v1/events` is an observability stream, not a chat stream — tokens still come from `POST /api/v1/chat`.

## Clients

### TypeScript and React

`@motet/client` reads the stream for you: `ChatTurns` runs a turn, reattaches a dropped connection and folds the events into the message a page shows, and `@motet/react`'s `useChat` is the same as a hook ([Add an agent to your app](./add-an-agent-to-your-app.md)). Chat Explorer runs on them. An app that reads the stream itself needs only `fetch` with a `ReadableStream`; parse frames by the blank line:

```typescript
type ChatEvent = { event: string; data: Record<string, any> };

async function* streamChat(
  apiUrl: string,
  token: string,
  body: { messages: Array<{ role: string; content: string }>; conversation_id?: string },
  signal?: AbortSignal,
): AsyncGenerator<ChatEvent> {
  const response = await fetch(`${apiUrl}/api/v1/chat`, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${token}`,
      "Content-Type": "application/json",
      "Accept": "text/event-stream",
    },
    body: JSON.stringify({ ...body, stream: true }),
    signal,
  });
  if (!response.ok) {
    throw new Error(`${response.status}: ${(await response.json()).detail}`);
  }

  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    let boundary: number;
    while ((boundary = buffer.indexOf("\n\n")) >= 0) {
      const frame = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      const name = frame.match(/^event: (.*)$/m)?.[1];
      const data = frame.match(/^data: (.*)$/m)?.[1];
      if (name) yield { event: name, data: data ? JSON.parse(data) : {} };
    }
  }
}

let reply = "";
let taskId: string | undefined;
for await (const { event, data } of streamChat(apiUrl, token, { messages: [{ role: "user", content: "Hello" }] })) {
  if (event === "agent_turn_start") taskId ??= data.task_id;
  else if (event === "token") reply += data.t;
  else if (event === "end") reply = data.content;
  else if (event === "error") showNotice(data.error, data.retryable ? data.retry_after_seconds : null);
}
```

A cross-origin app needs its origin in `MOTET_CORS_ALLOWED_ORIGINS` on the API ([Configuration Reference](./configuration-reference.md)).

### Python

```python
import json
import os

import requests

def stream_chat(messages: list):
    """Yield (event, data) for each frame of a streamed chat turn."""
    response = requests.post(
        f"{os.environ['MOTET_API_URL']}/api/v1/chat",
        json={"messages": messages, "stream": True},
        headers={
            "Authorization": f"Bearer {os.environ['MOTET_JWT_TOKEN']}",
            "Accept": "text/event-stream",
        },
        stream=True,
    )
    response.raise_for_status()

    event_type = None
    for line in response.iter_lines(decode_unicode=True):
        if line.startswith("event:"):
            event_type = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            yield event_type, json.loads(line.split(":", 1)[1])

for event_type, data in stream_chat([{"role": "user", "content": "Hello"}]):
    if event_type == "token":
        print(data["t"], end="", flush=True)
    elif event_type == "tool_execution_started":
        print(f"\n> {data.get('label') or data['tool_name']}...")
    elif event_type == "reasoning_step":
        print(f"\n[Step {data['step']}]: {data['thought']}")
    elif event_type == "auth_required":
        # connect, allow or reconnect; a sign-in has an authorization_endpoint, a token an entry_endpoint
        where = data.get("authorization_endpoint") or data["entry_endpoint"]
        print(f"\n{data['action'] or 'cannot use'} {data['display_name']}: {where}")
    elif event_type == "end":
        print(f"\n\nDone ({data.get('stop_reason')}). Task: {data['task_id']}")
    elif event_type == "error":
        hint = f" (retry in {data['retry_after_seconds']} s)" if data["retryable"] and data["retry_after_seconds"] else ""
        print(f"\nError [{data['code']}]: {data['error']}{hint}")
```

### WebSocket

`WS /api/v1/chat/ws` sends the same frames as SSE, each as one JSON message: `{"event": "<name>", "data": {...}}`, where `data` is the SSE frame's JSON body, fields and all. The [reference](./chat-stream-reference.md) applies unchanged. Credentials go on the handshake headers, so a browser's `WebSocket` cannot use it; use SSE from a browser.

```json
{"event": "token", "data": {"t": "Hello", "agent_id": "core.default"}}
```

A message sent while a turn runs in its conversation joins that turn, or does what its `if_running` says, as on the REST route. Each message the client sends is one turn's request: the `POST /api/v1/chat` body, every field of it (`agent_id`, `conversation_id`, `surface_id`, `context`, `overrides`, ...). The socket always streams, so `stream` is ignored. The handshake authenticates the same way as a request, and `X-Role` on the handshake selects one of the caller's own roles for every turn. A request the REST route would refuse (an unknown agent, another principal's conversation, a body that does not validate) gets one `error` message, and the socket stays open for the next one. A socket that closes before a turn's `end` or `suspended` cancels that turn, as a dropped SSE stream does.

### curl

```bash
# Stream chat via SSE (-N disables buffering)
curl -N -X POST $MOTET_API_URL/api/v1/chat \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  -H "Accept: text/event-stream" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Hello"}],"stream":true}'

# Tenant event bus
curl -N -H "Authorization: Bearer $MOTET_JWT_TOKEN" $MOTET_API_URL/api/v1/events
```

### The CLI

`motet chat --stream` prints the reply's text as it is written. With `--json` it prints every event of the turn instead, one JSON object a line (`{"event": "token", "data": {...}}`, and `"id"` when the event has one), which a script can filter without reading the event-stream format:

```bash
motet chat --message "Hello" --stream --json | jq -r 'select(.event == "token").data.t'
```

A service account token goes in the same header: `Authorization: Bearer sa_...`.

### A note on EventSource

The browser's built-in `EventSource` is GET-only and cannot send an `Authorization` header, so it does not work for `POST /api/v1/chat` and does not work for `GET /api/v1/events` either, since that endpoint requires a token. Use `fetch()` with a `ReadableStream`, as above.

## When the connection drops

A dropped connection does not stop the turn: it runs to its end, and its reply lands in the conversation. Every frame carries its task stream entry id (the SSE `id:` line; `id` on a WebSocket message), so a client that drops reattaches through `GET /api/v1/tasks/{task_id}/events` with `Last-Event-ID` and receives every frame after that id, live until `end` (or `suspended`). Sending the same request again starts a new turn, so reattach or read the history instead.

- A turn is stopped only by an explicit cancel: `POST /api/v1/tasks/{task_id}/cancel`.
- The finished reply is in the conversation's history: `GET /api/v1/conversations/{conversation_id}`.
- `GET /api/v1/tasks/{task_id}` reports a turn that is running, and its final status for an hour after it ended.

## Building a good streaming UI

**Throttle renders, do not render per token.** A token event can arrive every few milliseconds; re-rendering on each one causes visible jank. Batch on a ~50ms timer and flush.

**Always abort on unmount.** Hold an `AbortController`, pass `signal` into `fetch`, and call `controller.abort()` in the effect cleanup. Without it, the stream keeps running and writing into a component that is gone — the usual cause of a "memory leak" during streaming.

**Show what is happening, not just tokens.** The `turn` event carries state (`THINKING`, `RESPONDING`), `reasoning_step` carries the current thought, and the tool events carry the tool name. A UI that renders only tokens leaves the user staring at nothing during a 30-second tool call.

**Stop with a cancel, not only an abort.** Keep the `task_id` from `agent_turn_start`, and when the user presses stop, `POST /api/v1/tasks/{task_id}/cancel` with the same credentials, then abort the `fetch`. Aborting alone stops nothing: the server does not cancel a turn when the connection closes. A cancelled turn stops its model call within about half a second and is billed for the tokens generated until then. The stream then ends with `end` and `stop_reason: "cancelled"`. The conversation keeps the exchange: the person's message, and the reply as far as it had streamed, which the history returns with `stopped: true` (the next turn's model sees that cut-off reply as it was).

**Handle `auth_required` and `error` explicitly.** Both look identical to a hang if unhandled. Show an `error` as a notice on the turn, not as the agent's reply, and treat `end` with `stop_reason: "cancelled"` as a stop the user asked for.

**Offer a retry only when `retryable` is true.** Wait `retry_after_seconds` (or the HTTP `Retry-After`) before sending the same message again; `tenant_waking` usually clears within seconds. A retry sends a new turn.

**Bound retained history.** If you keep an event log for debugging, cap it (`events.slice(-500)`), because a long agentic turn can emit thousands of events.

## Task stream

Every command, workflow and turn is a task, and everything it and its children write lands on the task's stream. Two ways to watch one:

- **Start and stream in one request.** Send `POST /api/v1/commands/{command_type}/execute` (or `POST /api/v1/workflows/execute`) with `Accept: text/event-stream`. The answer is the task's stream: `task_created` first, then the run's frames, then `task_end`.
- **Start now, watch from anywhere.** Send the same request with `"wait": false`. It answers `202` at once with `task_id`, `command_id`, `stream_url` and `result_url`, and the run goes on. Open `GET /api/v1/tasks/{task_id}/events` to watch it, from this client or another.

```bash
curl -N -X POST $MOTET_API_URL/api/v1/commands/core.model_stream/execute \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: text/event-stream" \
  -d '{"data": {"messages": [{"role": "user", "content": "Say hello"}]}}'
```

The frames are the chat stream's frames with the same fields (see the [reference](./chat-stream-reference.md)), so a client that renders chat renders a command or a workflow too. A task stream also carries a command's own events: `motet.stream_event("rows_loaded", count=3)` arrives as `event: rows_loaded` with `{"count": 3}` (the chat stream drops such names). The name must match `^[a-z][a-z0-9_.]*$` and not be one Motet writes itself (the frames in the reference, and the runtime's own `agentic_loop_*`, `agent_turn_*`, `command_*`, `tool_use` events, which never reach a watcher); the fields are the call's keywords, less routing ids and raw error fields (`error_type`, `traceback`, ...), and a frame over 16 KiB arrives as `{"truncated": true}`. Each frame carries the stream entry id as its SSE `id`. A dropped connection reattaches with `GET /api/v1/tasks/{task_id}/events` and the `Last-Event-ID` header, and gets every frame after that id. Without it, the route sends the stream from the start. A comment line every 15 seconds keeps a quiet connection open. Closing the stream never cancels the run; `POST /api/v1/tasks/{task_id}/cancel` does.

`task_created` (execute only) carries `task_id`, `command_id`, `command_type`, `conversation_id`, `stream_url` and `result_url`.

The last frame is `task_end`, written by the worker when the run finishes; its fields are in the [reference](./chat-stream-reference.md#task_end).

**A workflow run across a pause.** A workflow that pauses (a handback, an answer, an operator) ends its task with `task_end` `status: "paused"` and `workflow_run_id`; its resume runs as a new task. `GET /api/v1/workflows/runs/{workflow_run_id}/events` follows the run instead of one task: the current task's frames to its `task_end`, then, with `?follow=true`, the resumed task's, until the run completes, fails or is cancelled. Each frame's id is `{task_id}:{entry_id}`, so `Last-Event-ID` resumes on the right task. Without `follow` the stream closes at the pause. The run stream is for watching a live run and short reconnects; `GET /api/v1/workflows/runs/{workflow_run_id}` is the record. An agent turn ends its task stream with its own `end` (or `suspended`) instead, as on the chat stream. A command's `error` frame does not end the task stream: its `task_end` with `status: "failed"` follows.

Who can watch: the principal who started the task, and nobody else. An organization's tenant admin can cancel any of its tasks but not watch them or read their results, because a turn's stream is the person's conversation. The stream, and the task's record (`GET /api/v1/tasks/{task_id}`, which keeps the task's final status), last an hour after the task ends; any other task id, or one that expired, is `404`. `GET /api/v1/tasks/{task_id}/result` answers the same callers with `status` and the full `result`, or the public error, while the result is stored.

## Writing to the stream from a command

A command that runs inside a turn (a bundle tool the agent calls, or a command one of those calls) writes onto the turn's task stream through the `motet` context. Child commands write to their parent's stream by default, so everything a turn does lands in one stream, in execution order.

The chat stream forwards only the events in the [reference](./chat-stream-reference.md). Of those, a command uses one:

```python
for chunk in chunks:
    motet.stream_token(chunk)
```

`stream_token` adds text to the agent's visible reply, as `token` frames.

`motet.stream_event(event_type, stream_key=None, **fields)` writes any other name, with the event's fields as keywords. The task stream record also carries routing fields (`timestamp`, `command_id`, `task_id`, the tenant); the chat stream never forwards them. A name the chat stream does not forward stays on the task stream, where the [task stream](#task-stream) route does send it. The chat stream's own frames are Motet's: a bundle command's `stream_event` with one of their names (`end`, `suspended`, `error`, `reasoning_step`, `tool_execution_started`, and the rest of the [reference](./chat-stream-reference.md)) raises `PermissionError` in your code, as does writing to another task's response stream (the seat's runtime refuses both too and logs `bundle_process_stream_refused`). `token` is the one you write, through `stream_token`. To show a step in the client's activity view, label the command instead: `@motet.command(activity="Looking up orders")` (see [`activity`](./chat-stream-reference.md#activity)). To end a command, return; to fail it, raise, and the run reports the failure.

To tell a client about progress or a domain event, publish it. `GET /api/v1/events` streams it to the person whose command published it, in that project (the runtime stamps both on the event), and the manifest needs `events: publish`:

```python
from typing import Any, Dict

from motet_sdk import motet, MotetContext

@motet.command()
def process_data(data: ProcessData, motet: MotetContext) -> Dict[str, Any]:
    """Process items and report progress on the tenant's event stream."""
    for i, item in enumerate(data.items):
        motet.publish_event({
            "kind": "progress",
            "data": {"step": i + 1, "total": len(data.items), "item": item},
        })
    return {"processed": len(data.items)}
```

The kind is put under the bundle's name (`progress` from bundle `orders` goes out as `orders.progress`). [SDK reference](./sdk-reference.md) has the rules.

### Stream keys

`motet.stream_key` resolves in priority order:

1. `data.stream_key` at runtime (highest)
2. `@motet.command(streaming_enabled=True, stream_key="...")` on the decorator: `"auto"` for the command's own stream, or a key in which `{task_id}` is filled in (without `streaming_enabled` the key is not used). A stream you name, here or as `stream_event(..., stream_key=...)`, is written as `{tenant}:stream:{key}` (a task response stream, `task:{id}:response`, stays where it is). A bundle cannot write another task's response stream
3. The unified task stream for the turn (default, tenant-scoped when the command has a tenant)

Override the key only when you want a command's output kept *off* the turn's stream, a background job whose tokens should not appear in a chat reply, for example. A stream always has a TTL: one hour, set by a command's first event and refreshed at most once a minute while its events arrive, so a stream expires an hour after its last event, less at most that minute. `ensure_stream(ttl_seconds=...)` chooses another TTL for the command's later events (refreshed within a quarter of it) and is safe to call repeatedly; a bundle's is held to between a minute and a day.

## Troubleshooting

**No events at all.** Confirm `stream: true` is in the body and `Accept: text/event-stream` in the headers, then reproduce with `curl -N` — if curl streams and the browser does not, the problem is CORS or a proxy rather than Motet. Check that the response really carries `Content-Type: text/event-stream`.

**Events arrive in bursts.** Something is buffering. In nginx set `proxy_buffering off` and `proxy_cache off`, or send `X-Accel-Buffering: no`. This is by far the most common streaming complaint in production and is almost never in application code — a stream that is smooth against `localhost:8000` and bursty through a load balancer is diagnostic on its own.

**Text appears jumbled.** Something is processing token events concurrently. Tokens carry no sequence number, so ordering comes from the single-consumer assumption; parallelizing the handler or attaching two consumers to one stream will interleave them.

**Memory grows during long turns.** Usually an unbounded event array or a stream that outlived its component. Cap retained history and check that every stream path aborts on unmount.

## The limits

- The browser's built-in `EventSource` cannot read these streams: it is GET-only and sends no `Authorization` header. A browser's `WebSocket` cannot either, because credentials go on the handshake headers.
- Closing the connection does not stop a turn. Only `POST /api/v1/tasks/{task_id}/cancel` does.
- Only the principal who started a task can watch its stream. An organization's admin can cancel it, not watch it.
- A task's stream and record last an hour after the task ends.
- Tokens carry no sequence number. Order comes from one consumer reading one stream.
- The chat stream forwards only the events in the [Chat stream reference](./chat-stream-reference.md). A command's own event names stay on the task stream.
- `GET /api/v1/events` is an observability stream, not a chat stream.

## Where to go next

- [Chat stream reference](./chat-stream-reference.md): every event of the stream, and its fields
- [Add an agent to your app](./add-an-agent-to-your-app.md): the client and the React hooks that read the stream for you
- [Chat Explorer's code and the shared UI library](./chat-explorer-code.md): the reducer and hooks in depth
- [Building your first command](./building-your-first-command.md): emit events from your own command
- [Observability & Debugging](./observability-debugging.md): tracing a turn end to end
