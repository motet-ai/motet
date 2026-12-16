# Artifacts and Multimodal Context

For a developer whose app uploads files, whose tools return large results, or whose agent answers from documents. Artifacts are **large, raw, or binary payloads** stored outside the hot conversational memory path. They support **user file uploads** (PDF, images, etc.) and **tool outputs** that are referenced by ID in conversation and rendered into model context when needed. This page explains how a file gets from an upload or a tool to the model; every kind, route and store method is in the [Artifacts reference](./artifacts-reference.md).

```mermaid
graph LR
    U["Upload or<br/>tool result"] --> S["Artifact Store<br/>the bytes"]
    U --> R["Conversation<br/>a reference: artifact_id,<br/>name, type, size"]
    R --> P["Context for the next turn<br/>files list, attachment<br/>text or outline"]
    S --> P
    P --> M["Model<br/>text and image parts"]
    M -->|"core.search_artifacts<br/>core.artifact_read"| S
```

## Why a file is not put in the prompt

- **Token and safety**: Avoid inlining raw bytes or base64 into prompts; reference by ID and fetch only when building context.
- **Schema correctness**: Tool results and uploads are stored in a provider-neutral way; provider adapters render them into the correct message format (e.g. OpenAI image parts, Claude blocks) at the boundary.
- **Replay and audit**: Stable `artifact_id`s and metadata allow deterministic reconstruction of context and conversation.

## Where a file's bytes live

1. **Lightweight references in conversation**  
   Conversation memory stores **references** (e.g. `artifact_id`, filename, content type, size), not raw payloads. Used for UI display, context assembly, and policy (e.g. which artifacts to include in the next turn).

2. **Raw payloads in the Artifact Store**  
   The **Artifact Store** holds the actual bytes (or structured payloads). Access is gated by tenant/principal and optional encryption-at-rest. Implementations include `RedisArtifactStore` (still supported) and `S3ArtifactStore` for S3-compatible backends — **SeaweedFS** in local distributed compose, **AWS S3** on EC2. S3 object I/O uses obstore.

## What happens to an upload

- **Upload flow**: Client uploads a file → API stores raw bytes in the Artifact Store → API returns `artifact_id` and metadata. A lightweight **upload reference** (artifact_id, filename, content_type, size, optional derived IDs) is associated with the conversation turn (e.g. in memory).
- **Rule**: Never inline raw base64 file bytes into the text prompt. Images are attached via the provider’s multimodal schema; documents are included via **extracted text** (and optionally page images for vision models).
- **Provider-agnostic content parts**: Internally, messages can use **content parts** (e.g. `{"type": "text", "text": "..."}`, `{"type": "image", "artifact_id": "...", "content_type": "image/png"}`). Provider adapters convert these to OpenAI/Claude/Gemini-specific message shapes.

## How a tool's large result is kept

- **ToolInvocation** records (in memory) describe each tool call and outcome; they reference **ToolArtifact**s by `artifact_id` for large/raw payloads.
- **Schema-correct reconstruction**: When preparing context for a new turn, the system reconstructs valid tool-call transcripts (e.g. `assistant` message with `tool_calls` followed by `tool` messages with matching `tool_call_id`) from ToolInvocation records, instead of injecting orphan tool outputs.
- Tool transcript rendering is provider-specific (see `motet.core.tools.rendering.*`); artifact payloads are fetched only when needed and rendered in a provider-safe way.

## How a file reaches the model

- **prepare_context** (or helpers it calls) decides which artifacts to include for the next turn (policy, model capabilities, token/image budgets).
- Content is represented as **provider-agnostic content parts** (text + image/artifact references). The **provider layer** (e.g. `motet.core.models.rendering.*` or provider adapters) converts these to provider-native message schemas (OpenAI, Anthropic, Gemini).
- Rule: never put base64 image data into a text field; use the provider’s image/multimodal part types, populated from artifact bytes at render time.

## Answering from files

This is what makes "ask questions about the document I just uploaded" a configuration rather than a project.

A turn makes no retrieval decision for the model. Two context stages tell it what the person has, and the agent's tools do the rest:

- **Files section.** When the person has indexed files in the project, the turn lists up to 10 of them (this conversation's first, then newest, each with its type, pages, date and `artifact_id`) with a short instruction: search before answering, read around a passage, cite the file and page.
- **Attachments.** Each attached file stays on the message it was sent with. Its text goes in whole when it fits 16,000 tokens per document and 48,000 for the conversation (`MOTET_ARTIFACT_RAG_INLINE_TOKENS`, `MOTET_ARTIFACT_RAG_CONVERSATION_TOKENS`); a longer file comes as its outline (size, contents by page or heading, its opening) with a line saying how to search and read it.
- **Tools.** `core.search_artifacts` searches the person's files in the project (this conversation's first among close matches) and returns passages with file, page, section, `artifact_id` and text. `core.artifact_read` reads a file whole, by `page` (up to 10 pages) or by `section`. `core.artifact_list` lists the person's files by name, kind, upload date or conversation.
- **Project files.** A file is private to the person who uploaded it until they share it with the project (Chat Explorer's Files panel, or `POST /api/v1/artifacts/{id}/share`); then everyone in the project can search, read and list it, and the agent's results mark it `project_file`. The project's `file_sharing` setting (Manage, Organization settings) says who may share: members (their own files), only admins, or nobody. A bundle shares a file it stored with `core.artifact_share` (`motet.commands.run("core.artifact_share", data={"artifact_id": ..., "shared": True})`, with `core.artifact_share` in its manifest's `commands`), when members may share.
- **Citations.** The reply names the file and page in its text, and the turn's end (the stream's `end` frame, the chat response's `citations`) lists every place the file tools showed the model, numbered `S1`, `S2`... with `artifact_id`, file, page, section, a snippet (the passage's sentences that best match the search and the reply) and the file's `api_path`. `cited` marks the places the reply names (its page, or its section or file), so a client shows those as the reply's sources.

## The limits

- A file is private to the person who uploaded it until they share it with the project, and the project's `file_sharing` setting says who may share.
- An attached file's text goes in whole only when it fits 16,000 tokens per document and 48,000 for the conversation; a longer one comes as its outline, and the agent searches and reads it with tools.
- A turn lists up to 10 of the person's indexed files, and `core.artifact_read` reads up to 10 pages at a time.
- Raw bytes and base64 never go into a text field of a prompt. Images are attached through the provider's multimodal parts; documents go in as extracted text.

## Where to go next

- [Artifacts reference](./artifacts-reference.md): every kind, the API routes, the store in code
- [SDK reference](./sdk-reference.md#artifacts): every method on `motet.artifact_store`
- [Workspaces](./workspaces.md): scripts that read artifacts in and write them out
- [Chat stream reference](./chat-stream-reference.md#end): the `citations` a turn returns
- [Tools reference](./tool-ecosystem.md): the file tools an agent is given
