# Tools / discovery

Tools come from three places and look identical to the model once registered:

| Source | Canonical name | Example |
|---|---|---|
| Built-in | `core.<name>` | `core.web_search`, `core.http_get` |
| MCP | `mcp.<server_id>.<name>` | `mcp.playwright.browser_navigate` |
| Bundle | `{bundle_id}.<name>` | `my_bundle.lookup_customer` |

Workflows also surface as `workflow_<id>` — a multi-step pipeline as one function. Motet admin tools use `motet_admin.<name>`.

Inside Motet (registry, `command_data`, `motet.tools.execute`) always use **canonical** names. Wire form (`mcp__server_id__tool_name`) exists only at the LLM provider boundary. See [llm-protocol.md](./llm-protocol.md).

## How the loop sees tools

The agentic loop does **not** send the full catalog each iteration. The model gets a frozen sticky prefix:

- Always: `core.help`, `core.tools_search`, `core.tool_call`
- Plus keyword pins from the request

Catalog reachability is `tools_search` → `tool_call`. `tools_search` returns matches **with full JSON schemas** (the catalog may rank by embedding; that is on-demand, not a per-turn shortlist). `tool_call` invokes any tool or workflow by canonical name whether or not it was in the request schemas. See [embeddings-rag.md](./embeddings-rag.md).

`core.agent_turn` stays out of function discovery. Agent-to-agent from the model is `core.handoff`. Parallel work is `core.spawn_agents`.

## Built-ins worth knowing

- HTTP: `core.http_get`, `core.http_post`, `core.http_get_browser`, `core.web_search`, `core.oauth_download_url_with_token`. `http_get` / `http_post` / `oauth_download_url_with_token` and Instant Answers await on a command portal (`portal_http`). Usable successes may attach `cache_control=same-turn`; a fresh same-signature hit replays a short notice instead of refetching. Default for other tools is `no-store`. Builtin tools read conversation, task, and schedule fields from MotetContext (`get_tool_execution_context()`), not from attributes on the process MotetStack.
- Files: `core.file_read`, `core.file_write`, `core.file_search` run on a **device worker**, not a datacenter worker.
- Memory: `core.memory_store`, `core.memory_recall`, … — see [memory-artifacts.md](./memory-artifacts.md).
- Skills: `core.activate_skill` — see [skills.md](./skills.md).

Large or binary tool output is stored as an artifact; the conversation holds a `ToolInvocation` reference, not the bytes. The loop clips what the model sees using `RegisteredTool.presentation.observation_clip` (`head` or `tail`, default `tail`). Tail tools (CLI / exec / click) keep an 8k end (`MOTET_AGENTIC_TOOL_OBSERVATION_MAX_CHARS`). Head tools keep a 48k article start (`MOTET_AGENTIC_SNAPSHOT_OBSERVATION_MAX_CHARS`, matching the browser tool's preferred token budget) so the next step can write up without a default `artifact_read`. Built-ins set the key on `register()` (`core.http_get`, `core.http_get_browser`, `core.web_search`). MCP YAML merges a service `presentation.default` with per-tool `presentation.tools.<name>` overrides — Playwright page reads are head; click / type / console stay tail. Bundle tools pass the same dict to `@motet.tool`. Catalog fetches through `core.tool_call` unwrap to the target name before reading presentation. `core.artifact_read` is invited only when a head clip discarded a large remainder.

Images that are the product of a tool go through canonical `MediaPart(artifact_id=…)` — never in-band base64. Opt in with `presentation.observation_media=image` (`core.image_generation`, `core.clipboard_read`, Playwright `browser_take_screenshot`). Bytes persist through `create_artifact` as `tool_artifact` (filename, conversation scope, image derivations). The loop attaches a vision sidecar when the model advertises vision, and evicts stale image parts after two iterations (same age as `core.artifact_view` frames). The same artifact list is stamped on the transcript row as display-only `media` so chat reload matches the live `end` event. Chat Explorer previews the stored original; the model-rendering boundary fits either side to 4096px (`MODEL_VISION_MAX_SIDE`, DCI 4K width) so a tall full-page screenshot cannot 400 a provider that rejects images over 8000px. Do not sniff every `image/*` download: a text `http_get_browser` fetch stays text; `screenshot=true` attaches only because the result already has a `media` list.

`presentation.drop_arguments` is a list of parameter names hidden from the LLM-visible schema (`tools_search` / `describe` / canonical export) and stripped after injection in `tool_execution`. Use it when a caller-only argument would change the server's result shape. Playwright `browser_take_screenshot` drops `filename` so the MCP result keeps in-band image content.

## Writing a tool

Bundle tools: `@motet.tool(description=..., name=...)` in `tools/*.py`. Registration as `{bundle_id}.{name}` is automatic when the bundle loads. Import from `motet_sdk`. Pass `presentation={"observation_clip": "head"}` when the live observation is page text that should keep the article start. Pass `presentation={"observation_media": "image"}` when the product of the tool is an image artifact the next model step should see. Pass `presentation={"drop_arguments": ["filename"]}` to hide and strip caller-only arguments.

## Paths

- Registry / execution: `motet/core/tools/`
- Observation clip / image sidecar: `motet/core/tools/observation_media.py`, `motet/core/reasoning/react/loop_observations.py`, `loop_skills.py`
- Presentation drop-list: `motet/core/tools/presentation.py`
- Loop discovery: `motet/core/reasoning/react/loop_discovery.py`, `tool_shortlist.py`
- Meta tools: `core.tools_search`, `core.tool_call`
- Onboarding: `docs/developer_onboarding/21-tool-ecosystem.md`
