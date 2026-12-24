# Tools reference

For the builder who needs a tool's exact name, the tools that ship with Motet, or how a call from code behaves. To write a tool of your own, see [Write a tool](./write-a-tool.md); for how an agent reaches a tool in the middle of a turn, see [How an agent finds a tool](./how-an-agent-finds-a-tool.md).

## Tool names

Tools come from three places and look the same to a model once registered. In your code, in descriptions and in an agent's instructions, always use the canonical name, with dots. The registry does not convert names: the wrong form answers "tool not found".

| Source | Canonical name | Example |
|---|---|---|
| Built-in | `core.<tool_name>` | `core.web_search`, `core.http_get`, `core.memory_recall` |
| An MCP server your organization installed | `mcp.<server_id>.<tool_name>` | `mcp.playwright.browser_navigate`, `mcp.google_workspace.list_docs_in_folder` |
| A `tools` bundle | `<namespace>.<tool_name>` | `my-bundle.math_add` |
| The operator's admin tools | `motet_admin.<tool_name>` | `motet_admin.get_worker_summary` |

A workflow is callable as a tool under `workflow_<workflow_id>`.

A model provider sees another form, with double underscores (`core__web_search`, `mcp__playwright__browser_navigate`), because providers allow only letters, digits, `_` and `-` in a tool's name. Motet converts on the way to and from the model. `core.tool_execution` accepts the provider's form when the name comes from a model; `motet.tools.execute()` does not.

## Built-in tools

Most work with no further setup. The rest need a connected device, a provider key, or an MCP server.

### Web and HTTP

- `core.http_get`: GET requests for APIs and simple static content
- `core.http_post`: POST requests with JSON/form data
- `core.http_get_browser`: Browser-based GET with JavaScript execution (recommended for web pages). `main_content` is the whole page's text, menus and footer included (up to 5,000,000 characters); `content_length` is its size and `truncated` is set when that bound cut it. The live observation keeps a 48k head (`presentation.observation_clip=head`); the rest stays on the tool artifact. `include_links=true` adds the page's links (up to 200, each with its text and URL); the model reads them, and the images and script result when asked for, ahead of the page text. `screenshot=true` stores a PNG artifact and attaches it as a vision sidecar; a text fetch does not.

A successful fetch from `core.http_get`, `core.http_get_browser`, or `core.web_search` may return `cache_control` (`same-turn` when the page or results are usable, `no-store` on errors and empty shells). If the model asks for the same tool with the same arguments while that result is still fresh, Motet replays a short cached notice instead of fetching again. Other tools default to `no-store` (a file read after an edit still runs). Bundle tools can opt in with `ok(..., cache_control="same-turn")`.

- `core.web_search`: Search the public web

For a page that builds itself with JavaScript, use `core.http_get_browser`, not `core.http_get`.

```python
# Basic HTTP GET (use canonical name core.http_get)
result = motet.tools.execute(
    "core.http_get",
    {"url": "https://api.example.com/data"}
)

# Browser-based GET (executes JavaScript; preferred for most websites)
result = motet.tools.execute(
    "core.http_get_browser",
    {"url": "https://spa.example.com", "wait_for": ".content-loaded"}
)
```

### Memory and past conversations

The person's long-term memory: facts about them, kept across their conversations in the project.

- `core.memory_store`: Remember a fact about the person, written to them in one sentence ("You live in Lisbon"). Takes `content`, `source` (`user_stated` or `inferred`, required), `kind`, `subject` (a new fact with the same subject supersedes the old one) and `entities`; the result names the facts it replaced
- `core.memory_recall`: Look up the person's and the project's facts by meaning (`query`, `limit`; `include_superseded` for questions about the past)
- `core.memory_forget`: Forget the person's facts by `description` (by meaning) or `subject` ("home city"), or exact `memory_ids`; the facts a forgotten one replaced go with it. When nothing matches, it lists the closest facts with ids
- `core.conversation_search`: Find what was said in the person's own past conversations ("what did we decide about...", "what did you tell me last week about..."): passages labelled with who said them, the date and the conversation; date words in the query put what was said then first

Chat already injects the person's relevant facts each turn; use `core.memory_store` when the person says "remember this" or states a lasting fact, and `core.memory_recall` when the injected facts are not enough. Use `core.memory_forget` when the person asks to forget something, and `core.conversation_search` when they ask what was said in an earlier chat.

```python
# Remember a fact the person stated
result = motet.tools.execute(
    "core.memory_store",
    {"content": "You prefer email over phone calls", "source": "user_stated",
     "kind": "preference", "subject": "contact channel"},
)

# Recall by meaning
result = motet.tools.execute(
    "core.memory_recall",
    {"query": "how does the user like to be contacted", "limit": 10}
)

# Forget what the person asked to forget
result = motet.tools.execute(
    "core.memory_forget",
    {"description": "where I live", "subject": "home city"}
)
```

### Files and artifacts

- `core.artifact_list`: List the files the person uploaded in this project and the files shared with the project, newest first
- `core.artifact_read`: Read a file's text by `artifact_id`: a page or a few pages, a section by its heading, or the whole text
- `core.artifact_view`: Look at an image artifact, or at a video artifact's poster and keyframes; with `show: true` the person sees it under the reply too
- `core.search_artifacts`: Search those files for passages that answer a question, files from earlier conversations included
- `core.image_generation`: Generate one or more images from a text prompt, or edit existing images

Tool execution can produce large or binary outputs. Motet stores these as **artifacts** (by `artifact_id`) outside the hot conversation path; conversation memory holds **ToolInvocation** records that reference artifacts for schema-correct transcript reconstruction. User file uploads are also stored as artifacts, with optional derived artifacts (extracted text, page images) for multimodal context. See [Artifacts and Multimodal Context](./artifacts-and-multimodal-context.md) for the full model and API.

### Workspace and exec tools

Run commands in a workspace, a seat of its own with a persistent `/scratch`, with the platform's data and credentials out of reach. No tenant command runs on a worker. [Workspaces](./workspaces.md) has the model: the four kinds of workspace, what persists and for how long, what the sandbox refuses. [Workspace tools](./workspace-tools-reference.md) has each tool's parameters and results.

- `core.code_shell`: Run the agent's own code. A shell command run with `bash -lc` from `/scratch` in the conversation workspace, on the built-in `code` image stack (Python 3.14 with `uv` and pip, Node and npm, git, the GitHub CLI, the Google Workspace CLI, jq, build essentials, LibreOffice, Poppler, pandoc). Files in `/scratch` stay for the conversation; `workspace: "fresh"` gives a clean workspace for that one call.
- `core.skill_shell`: Run an activated skill's commands. A shell command run from the skill's folder `/scratch/skills/<name>`, with the skill's files placed there on every call, in the skill workspace on the bundle's image stack. The model is handed it after `core.activate_skill` loads a script-backed skill.
- `core.code_file_read`, `core.code_file_write`, `core.code_file_edit`: Read, write or edit one file in the conversation workspace, beside `core.code_shell`. Relative paths start at `/scratch`. A read of a PNG, JPEG, GIF or WebP shows the model the image.
- `core.skill_file_read`, `core.skill_file_write`, `core.skill_file_edit`: The same in a skill's workspace, beside `core.skill_shell`. Each takes the activated skill's `skill_id`; relative paths start at the skill's folder.
- `core.code_process`, `core.skill_process`: Start and manage a process that keeps running between calls (a dev server, a test watcher, a skill's model server, a REPL) in the conversation workspace or a skill's (`skill_id`). One `action` per call: `start`, `list`, `read`, `write`, `stop`. A process a shell call leaves behind ends with the call; one of these runs until it is stopped, the workspace is reset, or the workspace is parked.
- `core.code_preview`: Show the person who owns the conversation a server a managed process runs in the conversation workspace, on its own address. One `action` per call: `open` (`process`, `port`), `list`, `close` (`preview_id`).

Both shells take `input_artifacts` (copied under `/scratch` before the command runs), `output_paths` (files under `/scratch` saved as the user's artifacts after a successful run) and `reset: true` (discard the kept workspace before the command; artifacts stay). A file a command writes into `/scratch/outputs` is kept the same way and sent to the user with the reply. Both answer the same result: `process_status`, `returncode`, `stdout`, `stderr`, `workspace`, `working_directory`, `materialized_inputs`, `output_artifacts`, and `unkept_files`: files the command wrote elsewhere, which the user cannot open.

The file tools act on the kept workspace only. Read returns a window of numbered lines (`offset`, `limit`) with a footer naming the next offset; write replaces a whole file; edit replaces `old_string` with `new_string`, which must occur exactly once unless `replace_all` is true, and refuses a file changed since it was read. Search with `rg` or `find` in the shell.

```python
# Run a skill script against an uploaded file and keep the output as an artifact
result = motet.tools.execute(
    "core.skill_shell",
    {
        "skill_id": "acme-docs.pdf",
        "command": "python3 scripts/to_text.py /scratch/input.pdf > /scratch/output.txt",
        "input_artifacts": [{"artifact_id": "art_123", "filename": "input.pdf"}],
        "output_paths": ["output.txt"],
    },
)

# The agent's own code, in the conversation workspace
result = motet.tools.execute(
    "core.code_shell",
    {
        "command": "pdftotext input.pdf - | wc -w",
        "input_artifacts": [{"artifact_id": "art_123", "filename": "input.pdf"}],
    },
)
```

A call with no conversation runs in a fresh workspace by default. Naming a kept workspace (`workspace: "conversation"` or `workspace: "skill"`) on such a call is refused: pass `workspace: "fresh"` for a clean one. The file tools need a conversation. `core.skill_shell` needs a `skill_id` from the turn's skill list unless the turn has exactly one skill; the skill file tools always need one.

### Device tools

Work on a person's own machine: its files, programs, clipboard and processes. The person connects the machine with **`motet device`** and chooses what it shares (folders) and turns on (running programs, the clipboard, processes); everything is off until then. The organization's device broker seat runs each call: it validates the call, the leaf runs on the device under its allowlists, and the result comes back like any tool's. A turn offers a device tool only while a device of the person that offers it is connected; see [Connect your machine as a device](./connect-your-machine-as-a-device.md).

- `core.device_file_read`: Read a text file in a shared folder, one window at a time (`offset_chars` / `max_chars`; a footer names the next offset)
- `core.device_file_write`: Write, append to or create a UTF-8 text file in a shared folder
- `core.device_file_edit`: Replace exact text in a file
- `core.device_file_search`: Find files by name under a shared folder
- `core.device_file_grep`: Search the text files under a shared folder for a regular expression
- `core.device_clipboard_read` / `core.device_clipboard_write`: Read or write the clipboard (text, or an image you see on the next step)
- `core.device_shell`: Run a shell command line (`command`, run with `bash -c`, not a login shell) in a shared folder, inside the device's OS sandbox (writes only in shared folders, no network except the hosts the person lists); returns the exit code and the end of its output. Rules decide whether it runs, asks the person first or is refused: the organization's command patterns on `core.device_shell` (`motet tool-policy add core.device_shell ask --command 'git push *'`), the person's own rules for the device, and the device's own deny list. A command that asks waits for the person's decision in the chat (the turn suspends, as for an approval); `escalate` with a `reason` runs it outside the sandbox, which the person approves every time. Called from a bundle's command, such a command cannot wait and is refused with the cause, so a bundle that needs one makes it a workflow tool step (app-builder's test gate does)
- `core.device_process_control`: List or stop processes that run from a shared folder

Every device tool takes an optional `device_id` for a person with several devices; without it the call goes to the device the conversation used last, else the most recently connected one.

```python
# Read a file the person shares from their device (canonical name core.device_file_read)
result = motet.tools.execute("core.device_file_read", {"path": "/Users/me/projects/app/README.md"})
```

### Agents and skills

- `core.handoff`: Delegate the turn to one configured teammate agent
- `core.spawn_agents`: Run several pieces of work at the same time, each in a sub-agent
- `core.message_agent`: Tell a sub-agent started with `core.spawn_agents` and `wait: false` something while it works
- `core.agents_list`: List the configured agents
- `core.activate_skill`: Load the full instructions of one skill from the turn's skill list

### Finding tools, commands and documentation

- `core.help`: Answer "how do I ...?" questions about Motet by searching its tools, commands and workflows. Returns recommendations and next steps, no schemas
- `core.tools_list`: List available tools one page at a time (`offset` / `limit`, result carries `total` and `next_offset`; `fields` for a compact listing)
- `core.tools_search`: Search the live catalog by task intent. Always searches tools, workflows and the turn's agent skills; returns top matching tools (best first, with schemas; `include_x_imf` adds planner hints) plus up to 3 workflows (left out when they have no signal versus the tools, or when the agent's tool filter disables workflows) and up to 3 skills (`type: skill`, with `skill_id` and no schema: load one with `core.activate_skill`). Pair it with `core.tool_call` — see [How an agent finds a tool](./how-an-agent-finds-a-tool.md).
- `core.tool_call`: Invoke any tool or workflow by canonical name, whether or not it was sent with the request. Takes `tool_name` and `parameters`. With `wait: false` it answers with a call id at once and the agent goes on: the result comes to it in a later message, and the turn stays open until then. At most 4 such calls run at once, each with the time limit it has when the agent waits. An agent in a workflow step, one another agent handed over to, and the OpenAI-compatible endpoint cannot use `wait: false`.
- `core.tool_describe`: Get detailed tool information
- `core.docs_read`: Read Motet's developer documentation (these pages). Omit `doc_id` to list the catalog by section; pass `query`, a question in your own words or a few words (`"how do I invite a teammate"`, `"monthly_limit"`), to find the pages that answer it; pass a `doc_id` (`memory-management`) and an optional heading (`Memory layers`) to read a page; `offset_chars` pages a long one.
- `core.commands_list`, `core.command_describe`: List command types, or describe one with its schema and an example
- `core.workflows_list`: List the registered workflows
- `core.workflow_builder`: Author a workflow from YAML ([Build a workflow](./building-workflows.md#runtime-register-via-api-or-cli))

```python
# Math evaluation (use canonical name core.math_eval)
result = motet.tools.execute(
    "core.math_eval",
    {"expression": "2 + 2 * 3"}
)

# List all tools
result = motet.tools.execute(
    "core.tools_list",
    {"limit": 50}
)

# Search tools
result = motet.tools.execute(
    "core.tools_search",
    {"query": "http", "limit": 10}
)

# Describe tool (use canonical name for the tool being described)
result = motet.tools.execute(
    "core.tool_describe",
    {"name": "core.http_get"}
)

# Read the developer docs: find a page by words, then read a heading of it
result = motet.tools.execute("core.docs_read", {"query": "workflow yaml"})
result = motet.tools.execute(
    "core.docs_read",
    {"doc_id": "workflow-system", "section": "YAML structure"}
)
```

### Schedules

- `core.schedule_command`: Schedule a command to run later: at once, after a delay, or on a repeat
- `core.scheduled_commands_list`: List the schedules the current person created, by status or kind, a page at a time
- `core.manage_schedule`: Suspend, resume, cancel or delete one of them

See [Run work on a schedule](./scheduled-commands.md).

### Lockbox

- `core.lockbox_ask`: Connect a service to the person's Lockbox so tools can act as them
- `core.lockbox_list`: List what is in the person's Lockbox, and what installed servers and bundles ask them to connect
- `core.lockbox_remove`: Remove a service's entry: the sign-in they made or the token they saved

### Other

- `core.math_eval`: Evaluate a mathematical expression
- `core.current_time`: The current date and time, in UTC and an optional IANA time zone

## Browser tools from the Playwright server

Driving a browser step by step is not built in. Browser tools come from the operator's `playwright` MCP server, which an organization installs from its gallery; an organization that has not installed it has none.

- `mcp.playwright.browser_navigate`: Navigate to a URL
- `mcp.playwright.browser_snapshot`: Accessibility snapshot — the usual way to
  read page content, and what you pass refs from
- `mcp.playwright.browser_take_screenshot`: Capture an image
- `mcp.playwright.browser_click`: Click an element
- `mcp.playwright.browser_type`: Type into a field
- `mcp.playwright.browser_wait_for`: Wait for text or a condition

The server exposes more than these; check what your configured version actually
registers with `motet.tools.list()` rather than assuming. Note the `browser_`
prefix on every one — the shorter names you might guess at (`navigate`,
`screenshot`) are not what the server registers.

Optional `presentation.default` plus per-tool `presentation.tools.<name>` overrides attach to each registered MCP tool. Playwright page reads set `observation_clip: head`; click / type stay on the default tail. `browser_take_screenshot` sets `observation_media: image` so the next vision-capable step sees the PNG as a `MediaPart`, not in-band base64, and `drop_arguments: [filename]` so Playwright returns that image in the MCP result instead of writing a file Motet cannot read.

## Call a tool from your code

`motet.tools.execute` runs the `core.tool_execution` command for you. Each call goes to a worker that serves the tool's component: `core`, `mcp`, `core.device`, or the bundle's own.

```python
# Execute a tool (use the canonical tool name)
result = motet.tools.execute("core.http_get", {"url": "https://api.example.com"})

# The same command by name, as a handle for join / apply / dispatch
tool_execution = motet.commands.get("core.tool_execution")
pages = motet.apply(
    tool_execution,
    inputs=[
        {"tool_name": "core.http_get", "parameters": {"url": "https://api.example.com/a"}},
        {"tool_name": "core.http_get", "parameters": {"url": "https://api.example.com/b"}},
    ],
)
```

`motet.tools.list()` answers every registered tool, and `motet.tools.get(name)` one:

```python
# List all available tools: a dict of canonical name -> registered tool
tools = motet.tools.list()

# Filter by prefix, since names are canonical
mcp_tools = {n: t for n, t in tools.items() if n.startswith("mcp.")}

# Get a single tool by canonical name
tool_info = motet.tools.get("core.http_get")
```

The registry holds the built-in tools, registered at start; the tools of each `mcp` bundle your organization installed, from the tool list stored with each version; and every `@motet.tool` of an installed `tools` bundle.

### Parameters are checked only against a model

Validation is **not** unconditional. The registry validates only when the tool
registered a Pydantic model as its schema; a tool registered with a plain JSON
Schema dict, or none at all, is called with whatever it was given:

```python
from pydantic import BaseModel, Field

class FetchParams(BaseModel):
    url: str = Field(..., description="URL to fetch")
    timeout: int = Field(default=10, ge=1, le=60)

# Registered as the tool's schema, so these bounds are enforced at call time
```

When validation does fail it **returns rather than raises** — you get
`{"status": "validation_error", "error": ...}` back from `execute`. Code that
only catches exceptions will sail past it and treat the error dict as a result,
so check `status` on the way out:

```python
result = motet.tools.execute("core.http_get", {"url": "https://api.example.com"})
if result.get("status") == "validation_error":
    logger.warning("bad tool parameters", error=result["error"])
```

### Errors

A tool run as a command raises like any command:

```python
# ✅ CORRECT: Handle tool execution errors
from motet_sdk import CommandExecutionError

tool_execution = motet.commands.get("core.tool_execution")

try:
    result = motet.do(
        tool_execution,
        data={"tool_name": "core.web_search", "parameters": {"query": "Motet"}},
    )
except CommandExecutionError as e:
    logger.error(
        "Tool execution failed",
        tool_name="core.web_search",
        error=str(e),
        error_type=e.error_type
    )
    # Handle error appropriately
    raise
```

### Timeouts

`timeout` is how long your call waits for the tool, in seconds (rounded up
to a whole second). It belongs to the call, not to the tool's parameters:

```python
result = motet.tools.execute(
    "core.http_get",
    {"url": "https://api.example.com"},
    timeout=30,  # wait at most 30 seconds for the answer
)
if result.get("status") == "timeout":
    logger.warning("the tool did not answer in time", error=result["error"])
```

- A call from a command runs the tool as a child `core.tool_execution`
  command, and `timeout` is that child's time limit. When it passes, your call
  answers `{"status": "timeout", "error": ...}` and your command carries on.
- The limit ends the wait, not the tool. The tool's own run is not interrupted:
  it finishes on its worker and its result is dropped. A tool that should stop
  early needs a limit of its own, usually a parameter (`core.http_get` takes
  `timeout`; `core.device_shell` takes `timeout_seconds`).
- A bundle's tool is cancelled at the same limit: every `motet.*` call it
  makes afterwards is refused. Code between those calls still runs to its end.
- Without `timeout` nothing about the call changes: it waits for what is left
  of your command's own `timeout_seconds` (300 seconds when your command has
  no limit to pass on), and a wait that runs out raises instead of answering a
  status. There is no default `timeout`.
- A `timeout` is used as given, with no cap: `timeout=900` waits up to 900
  seconds, past the 300 a tool call has otherwise. A `timeout` longer than
  what is left of your own command's limit gains nothing: whoever waits for
  your command stops at its limit.
- A call from inside a tool (a tool that calls another tool), and a call that
  passes `allow`, `deny` or `role`, runs the tool in the calling thread, where
  nothing can interrupt it. `timeout` does not apply there. The limit is the
  inner tool's own, and behind it the time limit of the command the outer tool
  is running under.

### A model call proposes tools; an agent turn runs them

`model_inference` and `model_stream` can return tool call proposals (`tool_calls_canonical`). Nothing runs them: you do, or you run an agent turn, whose loop runs each proposed call as a command and gives the model the result.

```python
# One-shot model inference can propose tool calls
response = motet.models.infer(
    "openai",
    "gpt-6-luna",
    [{"role": "user", "content": "Navigate to example.com and take a screenshot"}],
    tools=tool_schemas,
)

# Inspect proposed tool calls (if any)
tool_calls = response.get("tool_calls_canonical") or []
if tool_calls:
    # In one-shot usage, you execute tool calls yourself or pass through an agent loop.
    print("Model proposed tool calls:", tool_calls)
```

## How a result is shown to the model

The live observation keeps the start of a result by default (a 48k head). A tool whose verdict comes last, like a shell command, sets `presentation={"observation_clip": "tail"}` to keep an 8k end instead. A tool whose output is already bounded adds `"observation_max_chars": <n>` as its own ceiling (`core.artifact_read` declares one head budget plus its paging footer, so a requested window is never clipped). A tool whose result is a view over something that already exists adds `"offload_result": false` so it is never stored as a tool artifact. Tools whose product is an image: `presentation={"observation_media": "image"}`. Caller-only arguments the model must not send: `presentation={"drop_arguments": ["filename"]}`. An MCP server sets the same keys in its `server.yaml` under `presentation.default` plus per-tool `presentation.tools.<name>` overrides.

When a model asks for the same tool with the same arguments again in a turn, the tool runs again unless its result opted in. A bundle tool that returns `ok(..., cache_control="same-turn")` has the repeat answered with a short cached notice instead.

## Search the catalog by meaning

The `core.tool_discovery` command ranks tools against a sentence, using the same index an agent turn uses to choose which schemas to send:

```python
# Discover tools via embedding search
result = motet.commands.run(
    "core.tool_discovery",
    {
        "content": "I need to search the web and take a screenshot",
        "max_tools": 5,
    },
)
# Returns tools ranked by relevance, under their canonical names:
# - core.web_search (high relevance)
# - mcp.playwright.browser_take_screenshot (high relevance)
# - core.http_get (medium relevance)
```

### Descriptions are indexed for discovery

Tool discovery (and help) uses a shared semantic search index. What you write in descriptions directly affects how well your tools and commands are found when users ask in natural language.

**Tools** — The following are indexed for each tool:

- Tool name (normalized for keyword matching)
- **Description** — the `description` you pass when registering the tool
- **Keywords** — optional list you can pass at registration
- Parameter names and **parameter descriptions** from the tool schema

**Commands** — For each distributed command type, the index includes:

- Command type name (normalized)
- **Command description** — registered at command definition time (same idea as a tool’s `description`). By default this is the first line of the command **function** docstring (or the command class docstring for class-based commands). You can also pass an explicit `description=` on `@motet.command(...)`. Field/data-class docs are still indexed, but they are not the primary command summary.
- **Field names** and **field descriptions** — from your Pydantic model (`Field(..., description="...")`)

**Workflows** — Workflow name and **description** are indexed.

**Recommendation**: Write a clear, task-oriented command function docstring (or pass `description=`), and keep `Field(..., description="...")` accurate, so help and discovery can surface your commands for the right user intents. The index is refreshed when bundles are loaded or reloaded.

## When a call fails

| What you see | Check |
|---|---|
| "Tool not found" | The name is canonical and exact, case included: `core.web_search`, not `web_search` or `core__web_search`. `motet.tools.list()` shows the registered names. For an `mcp.*` tool, the server is installed for your organization |
| `{"status": "validation_error", ...}` came back as a result | The parameters did not match the tool's model. `execute` returns this; it does not raise |
| `{"status": "timeout", ...}` | The call's `timeout` passed. The tool was not interrupted; see [Timeouts](#timeouts) |
| The model calls the right tool with bad arguments | The tool's schema and description: [Write a tool](./write-a-tool.md#when-the-model-fills-the-arguments-badly) |
