# Changelog

All notable changes to the Motet project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
