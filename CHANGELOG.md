# Changelog

All notable changes to the Motet project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.3] - 2026-09-11

The snapshot after 0.2.2: DeepSeek-V4.1-Flash and the live Kimi catalog
(K2.6 / K2.7 / K3 reasoning), plus `OPENAI_API_KEY` and `ANTHROPIC_API_KEY`
aliases so Chat Explorer sees those models as keyed. HTTP `/api/v1` is
unchanged.

### Added
- DeepSeek-V4.1-Flash (`deepseek-v4.1-flash`, wire `deepseek-flash`) with a
  floating `deepseek-flash` alias. Off-peak pricing, vision, and MIT
  provenance are refreshed; V4 ids stay as compatibility entries so cost
  estimates track Flash after the Pro cutover.
- Moonshot Kimi K2.6 (`kimi-k2.6`) and K2.7 Code Highspeed
  (`kimi-k2.7-code-highspeed`). The adapter treats K2.6 thinking as
  toggleable, K2.7 thinking as always-on, and K3 `reasoning_effort` as
  `low|high|max`. Formula web search stays unregistered.

### Fixed
- OpenAI and Anthropic accept unprefixed `OPENAI_API_KEY` and
  `ANTHROPIC_API_KEY` the same way Gemini, xAI, and Moonshot already alias
  vendor env names. AWS and local `.env` files set those names, so Chat
  Explorer listed those models as unkeyed.
- Moonshot registry matches the live Kimi catalog: dead K2.5 / K2 preview
  specs that now 404 are retired.

## [0.2.2] - 2026-09-10

The snapshot after 0.2.1: tool-produced images persist as artifacts and
render in Chat Explorer, Playwright screenshots stay at capture resolution
with a run-scoped browser, and snapshot observations keep a 48k article
head. HTTP `/api/v1` is unchanged.

### Added
- Anthropic cache diagnostics opt-in (`anthropic_cache_diagnostics` /
  `anthropic_previous_message_id`) so a live cache miss reports
  `cache_miss_reason` instead of only rewrite token counts.
- OpenAI GPT-6 Astra (`gpt-6-astra`) in the model registry: 128k max
  output, Responses default with Chat Completions fallback, `openai.web_search`,
  and $10 / $50 per 1M token pricing (cached input $1; cache writes $12.50).
  Responses accepts reasoning effort `max`; Chat Completions still clamps to
  `xhigh`.
- Tools whose product is an image opt in with
  `RegisteredTool.presentation.observation_media=image`. The loop offloads
  in-band pixels to a tool artifact and attaches a `MediaPart` sidecar
  when the model has vision (`core.image_generation`, `core.clipboard_read`,
  Playwright `browser_take_screenshot`). A text `http_get_browser` fetch
  does not attach; `screenshot=true` does via the result `media` list.
  `presentation.drop_arguments` hides named parameters from the model
  schema and strips them at execution. Playwright screenshot drops
  `filename` so the MCP result keeps in-band image content.
- Manage workflows can download a loaded definition as bundle-shaped YAML
  from the actions column.

### Fixed
- Gemini live calls no longer crash on retry with
  `aiohttp.ClientConnectorDNSError` missing. Floor is now `aiohttp>=3.10.11`
  so `google-genai` can classify DNS failures (the class landed in 3.10.11;
  3.10.5 was still installable under the old `>=3.9.0` pin).
- `WorkflowExecutionData.conversation_scope` omitted by `motet.workflows.run`
  and HTTP run now uses the registered workflow's scope (so
  `navigate_screenshot` still mints a run-scoped browser) instead of
  forcing `inherit`.

### Changed
- `workflow_navigate_screenshot` sets `conversation_scope: run`:
  one child conversation (and Playwright browser) per run, shared by
  navigate then screenshot. Two parallel captures no longer race on the
  parent chat's browser. Workflow `conversation_scope` is `inherit` or
  `run`; a step uses `inherit` or `step`.
- Chat Explorer paints loop failures on the live bubble (`agentic_loop_error`
  is forwarded as SSE `error`; `end` with `stop_reason=error` replaces
  earlier tokens with the failure text). The model-rendering boundary fits
  vision images to 4096px on a side (DCI 4K width) so a tall Playwright screenshot cannot
  400 Anthropic's 8000px limit; the lightbox still uses the stored original.
- Playwright MCP is `@playwright/mcp@0.0.80` so `browser_take_screenshot`
  returns the captured pixels instead of shrinking them to Claude's 1568px
  / 1.15MP vision cap. The default context is 1920×1080 at `deviceScaleFactor`
  2 (pass `scale=device` on the tool for a 2× bitmap).
- Chat Explorer renders tool-produced images with the same FileCard
  thumbnail and lightbox as user uploads.
- Conversation GET returns assistant-turn `media` (the same artifact-backed
  image list as the live `end` event) so Chat Explorer can redraw a
  screenshot after reload. `store_turn_transcript` stamps it as
  display-only metadata; the next model turn does not replay it.
- MCP stdio stdout is read in chunks and split on newline instead of
  `StreamReader.readline()`, so a Playwright screenshot JSON-RPC line
  larger than the 1 MiB reader cap is published instead of dropped
  (which previously looked like a 30s MCP client timeout). Handshake
  and the live loop share one reader per pipe so leftover bytes after
  `initialize` are not dropped.
- Observation image bytes persist through `create_artifact` (filename,
  conversation scope, image derivations) instead of a raw store put.
  Clipboard images use the same helper; non-image clipboard binaries
  still use a store put.
- Snapshot tool observations keep a 48k article start instead of an 8k
  tail, so a fetch-then-answer turn can write up without a default
  `artifact_read`. Clip side is `RegisteredTool.presentation.observation_clip`
  (`head` or `tail`, default `tail`): built-ins set it on register
  (`core.http_get`, `core.http_get_browser`, `core.web_search`); MCP YAML
  merges a service default with per-tool overrides (Playwright page reads
  are head). CLI / exec / click stay on the 8k tail.
  `MOTET_AGENTIC_SNAPSHOT_OBSERVATION_MAX_CHARS` overrides the head budget.

## [0.2.1] - 2026-09-08

The snapshot after 0.2.0: workflow step waits use the same journaled re-entry
as turn waits, and Chat Explorer remembers model and thinking per conversation.
HTTP `/api/v1` is unchanged.

### Added
- `MOTET_WORKFLOW_SUSPEND_WAITS` (default on for local compose and EC2):
  `workflow_execution` / `resume_workflow` are `resumable=True` and suspend
  step `do` / parallel-level `join` instead of parking. Set `0` or `off` to
  park. Domain `PAUSED` (handback / elicitation / operator) is unchanged.
- Isolate, workflow-run, and spawn-child ids are allocated once per command
  (or step) so journal re-entry reuses the same conversations.

### Changed
- Chat Explorer persists model and thinking per conversation. Switching chats
  restores that thread; a new chat copies the last saved setting.
- Bundle YAML steps use the map key as the graph id. `step_id` is optional
  in YAML (the loader copies the key) and still required on the command list.
- Manage task-flow keeps executing / suspended on the graph key only.

### Fixed
- A fast child resume no longer drops the slice: the continuation node is
  marked `resuming` before the Taskiq message is queued.
- Unprefixed workflow `command_type` values resolve the same way validation
  does (`test_decorator_command` → `core.test_decorator_command`).

## [0.2.0] - 2026-09-07

The snapshot after 0.1.2: Taskiq command transport, resumable commands, and
obstore for S3 artifacts. HTTP `/api/v1` is unchanged. The command-author
contract grows two opt-in flags (`on_loop`, `resumable` / `suspend=True`);
defaults keep 0.1.2 placement and parked waits.

### Added
- Resumable commands: `@motet.command(resumable=True)` and `suspend=True` on
  `do` / `join` / `apply` / `maybe`. The worker slice ends for the wait; the
  body re-enters from the top and replays completed children from a journal.
- Manage task-flow shows a suspended command as in-progress (`suspended`,
  `resume_epoch`).
- `MOTET_TURN_SUSPEND_WAITS` (default on for local compose and EC2): the
  turn's model call, tool batch, and spawn join suspend instead of parking.
  Set `0` or `off` to park. The test compose stays unset so CI keeps the
  parked path.
- `motet_sdk.run_resume_check` so a resumable body fails in CI on unstable
  call order or a twice-executed child.
- `@motet.command(on_loop=True)` / `@motet.tool(on_loop=True)`: bundle code
  may run on the Taskiq portal. Default stays the thread pool. Orthogonal
  to `resumable`.

### Changed
- Commands enqueue and run on Taskiq (Valkey streams). Celery is removed.
- Sync command bodies on the Taskiq worker open a portal so parks and I/O
  yield the loop: portal Redis facade, official async provider SDKs, and
  `run_async_safe` / `run_blocking_io`.
- S3 artifact object I/O uses obstore. Instance role and `AWS_PROFILE` go
  through `Boto3CredentialProvider`. Envelope encryption, Redis indexes, and
  SSE for raw video are unchanged.
- Long hops that pinned the worker loop now yield: Taskiq kicks
  (`wrap_future` plus a batch `kiq` for `join` / `apply` / spawn children),
  S3 object `*_async`, and hosted video transcription via `portal_request`.
- MotetContext is the typed SDK surface; vault identity binds on the context.

### Fixed
- Raw-video metadata rehydrates from `{id}.bin.metadata.json` after a Redis
  flush (recovery used to look only at the envelope sidecar).
- Worker heartbeat no longer sticks Manage Active after a slice ends.
- Hosted video transcription no longer blocks the worker loop for up to 300s
  per chunk.

## [0.1.2] - 2026-08-31

### Added
- Isolated spawn-child conversations: each `core.spawn_agents` child is its own
  conversation with parent/root pointers, a first-turn brief and reply, and a card
  on the parent turn. Chat Explorer opens those cards as real chats.
- `core.subagent` follow-up while the child stays listed under the parent chat agent.
- `parent_conversation_id` on conversation list and GET (`null` for roots).
- Persist and restore thinking, tool summaries, and chat cost across reload.
- Chat Explorer can stream more than one conversation at once and shows in-flight
  list state.
- Evaluation/public snapshots include the Chat Explorer and Manage screenshots
  (`docs/images/`) so the README and Chat Explorer onboarding embeds render.

### Changed
- Deleting a parent conversation also clears its isolated children.
- `prepare_context` skips empty-query memory recall (the 60s timeout path).
- Expert-panel `discuss` puts the topic on a user message and defaults to o3-mini.

### Fixed
- Memory store no longer files a row under a caller-supplied `conversation_id`.
- A spawn card is kept for each child even when one transcript persist fails.
- Chat Explorer pins the live stream and auto-title to the owning conversation.

## [0.1.1] - 2026-08-28

### Added
- Local-stack sign-in docs: seeded Keycloak users (`motet-admin`, `acme-user`) in Quick Start
  and Chat Explorer, so the first `local up` has a path through the SSO page.

### Changed
- Prometheus series on `/metrics` use the `motet_` prefix (`motet_requests_total`,
  `motet_auth_attempts_total`, tool/model/breaker/scheduler series). The `imf_`
  names are not emitted.
- Public quick start no longer requires `docker login ghcr.io` for `ghcr.io/motet-ai` images.

## [0.1.0] - 2026-06-18

### Added
- Public/prospect repository policy describing the clean-history source-available
  distribution model.
- Public export script for generating FSL/Apache-preserving release snapshots.
- `.env.example`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, and `COMMERCIAL_LICENSE.md`
  for public repository readiness.
- Pre-release code quality review and remediation (ADR-0091)
- `CONTRIBUTING.md` for external contributors
- This `CHANGELOG.md` for tracking project changes
- Configurable CORS origins via `MOTET_CORS_ALLOWED_ORIGINS` (replaces wildcard default)
- Configurable vault salt via `MOTET_VAULT_SALT` (replaces hardcoded salt)
- Optional auth gating for operational endpoints via `MOTET_REQUIRE_AUTH_FOR_OPS_ENDPOINTS`

### Changed
- ADR-0080 amended to make the runtime source-available under FSL/commercial terms via
  a clean public/prospect repository, with hardened images reserved for managed or
  enterprise packaging.
- README and onboarding docs updated for the `motet-ai/motet` public repository.
- Debug endpoints (`/api/v1/debug/*`) now require authentication in addition to debug mode
- Auth debug claims endpoint (`/api/v1/auth/debug/claims`) now requires debug mode and authentication
- Auth debug claims endpoint no longer returns raw JWT claims or token previews on error
- CORS middleware only added when origins are explicitly configured (no more wildcard default)

### Security
- Fixed CORS configuration allowing credentials from any origin
- Fixed unauthenticated access to debug endpoints that could expose command data and allow task deletion
- Fixed unauthenticated JWT claims inspection endpoint that decoded tokens without verification
- Fixed hardcoded PBKDF2 salt in vault service
- Added optional authentication for `/metrics`, `/ops`, and `/managers/status` endpoints

### Fixed
- License references in README.md now correctly reference FSL-1.1-ALv2 and Apache 2.0 (was incorrectly stating MIT)
- Eliminated all bare `except:` clauses (10 instances across 5 files) — replaced with `except Exception:`
- Added justifying comments and debug logging to ~85 silent `except Exception: pass` blocks across the codebase
- Created GitHub issue (#80) to track resolution of 20+ TODO/FIXME/HACK comments
