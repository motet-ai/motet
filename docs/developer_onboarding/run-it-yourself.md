# Run it yourself

The whole stack runs on Docker (`motet local up`): on your machine for development and evaluation, and it is the stack you host yourself. Running Motet for your own company is allowed under the FSL; offering it to others as a service is not.

## What you take on

- A **compose stack** (API, workers, Redis/Valkey, Postgres, identity, MCP server seats) and its upgrades, backups and TLS. A production setup of your own is not documented.
- **Docker seats, not microVMs.** Each organization's seats are containers, and the Valkey gateway, the egress policy and user grants stay at their code defaults until you turn them on ([What Motet decides for you](./what-motet-decides-for-you.md#the-limits)).
- Operational details: worker warmup, MCP health, cancel across a task tree.
- The runtime does not phone home: there is no analytics, crash reporting, license check, or update ping in it, so the vectors land in your Valkey, artifacts in your object store, traces on your disk.
- Imported on its own, without the stack, the runtime keeps memory in-process with no vector search, and tracing and the OpenAI-compatible facade are off.

## What leaves the stack

The data that *accumulates* stays inside the stack. Embeddings are computed by the stack's own EmbeddingGemma 2. There is no cloud embedding backend in the codebase at all, so indexing a document or writing to memory never ships text to a third party.

What does go out is mostly what you would expect, plus one you might not:

| Leaves the stack | When |
|---|---|
| Model inference | Every agent turn, to whichever provider your organization configured |
| Conversation analysis | Never by default — only if you turn extra analysis on |
| Video transcription | Artifact processing: the hosted service and the Docker stack both set `MOTET_VIDEO_TRANSCRIPTION_BACKEND=openai_api` |
| Tools that reach out | `core.web_search`, `core.http_get` and `core.http_post`, the OAuth tools, image generation |
| MCP servers | Whatever the server itself talks to — Google Workspace, weather, a browser |

The transcription row is the one to read twice: it is the only default that reaches a provider you did not choose.

This describes where data comes to rest and what leaves; it is not a compliance posture, and it is not the tenant boundary ([What Motet decides for you](./what-motet-decides-for-you.md#the-limits)). If you need a provider to retain nothing, that is your agreement with them — Motet sends `store=false` on OpenAI and Meta Responses calls, and there is no equivalent in the other adapters.

## The path

1. **[Quick Start](./quick-start-guide.md)**: boot the stack and talk to an agent
2. **[Local Development Setup](./local-development-setup.md)**: the Docker workflow, day to day
3. **[Configuration Reference](./configuration-reference.md)**: every setting
4. **[Secure your stack](./secure-your-stack.md)**: TLS, the network, the vault's settings, and a checklist before production
5. **[Troubleshooting](./troubleshooting-guide.md)**: when something is wrong
