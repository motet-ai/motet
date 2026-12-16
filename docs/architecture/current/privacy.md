# Privacy: who reads a person's content

A person's content is what they put in or the agent produced for them: their files (uploads and the artifacts derived from them), their memory facts, their conversations, the inputs and results of their commands, and the output code Motet does not write produced while serving them (a bundle's output, an MCP server's, a workspace command's: seat log sources `bundle`, `mcp`, `workspace`; item kind `command`, read through the check as [observability.md](./observability.md), Reads, describes). Metadata (ids, names of commands and tools, timing, status, sizes, a file's name) is not content. This chapter is the rule for every read of content by anyone other than its owner, and where it is enforced.

## The one check

Every read of a person's content goes through `content_access` (`motet/core/privacy/access.py`). It takes the reader (principal, the project they act in, whether they are an admin of the item's organization), the item (kind, id, owner, tenant, project, whether its owner shared it with the project), the organization's setting and the reader's open grants, and returns the **basis** of the read or raises `AccessRefused` naming why not. No surface decides on its own.

| Basis | When | Writes an access row |
|---|---|---|
| `owner` | The item is the reader's | No |
| `project_share` | The owner shared it with the project the reader acts in (files) | Yes (file activity) |
| `case` | An open `case_access` grant held by the reader covers the item, the reader is an admin, the setting is `with_reason` | Yes |
| `support_share` | The person shared it with support (any setting) | Yes |
| `approval` | An approver's grant covers it (any setting): a call waiting for approval, item kind `action` | Yes |
| `review` | A reviewer's grant covers it (`with_reason` only): an action record entry in the grant's project or agent, item kind `action` | Yes |
| `reason` | An admin gave a reason of 5 to 500 characters for this one read (`with_reason` only) | Yes |

Grants are weighed before a reason, so a read inside an open case is recorded under the case. Which grant kinds can open which items is a table in `access.py`: files and memory facts open only to a case; a reviewer or approver reads the agent's actions, never a person's files or facts.

```mermaid
flowchart TD
    R[Read of an item] --> O{Owner, or shared with<br/>the reader's project?}
    O -->|owner| OK[Read; no row]
    O -->|shared| FA[Write the row: file activity, then read]
    O -->|no| G{An open grant of the reader<br/>covers the item?}
    G -->|yes, and the setting allows its basis| ROW[Write the access row, then read]
    G -->|no| A{Reader is an admin?}
    A -->|no| N404[404: as if it did not exist]
    A -->|yes| S{admin_data_access}
    S -->|off| N403A[403: the setting is off]
    S -->|with_reason| RS{Reason of 5 to 500 characters?}
    RS -->|yes| ROW
    RS -->|no| N403B[403: a case or a reason is needed]
```

The refusal's `why` is `not_yours`, `admin_access_off` or `reason_needed`. The API answers 404 to the first (an item someone has no standing to read is not shown to exist) and 403 to the other two with the public error code of the same name (`admin_access_off`, `reason_needed`) next to the message, so a client branches on the code.

**Admins** are a tenant admin of the item's organization and platform admins (`is_tenant_admin`). Platform staff follow the organization's setting like its own admins. Support requests are the exception: they go to the organization's own tenant admins only.

**Agents never read through the admin bases.** A tool, command, bundle upcall or the agent's retrieval reads with `ordinary_access` only (owner and project share): `project_files.readable_source` is how the agent's file tools resolve a file. An admin's own chats search what any member's do.

## The setting

`catalog.tenants.admin_data_access` is `with_reason` (the default) or `off`, one setting for files, memories and conversations (`motet/core/tenancy/admin_data_access.py`). It is read from the catalog by the API, where every admin read happens; no seat reads it, so it is not projected. Under `off` an admin reads nothing of another person's, inside a case or not, and admin listings show per-person totals only; the person's own reads and a support share or approval are unaffected.

The organization's tenant admin or a platform admin changes it with `PUT /api/v1/tenants/{id}/admin-data-access` (`{admin_data_access, reason}`), which writes `api.admin_data_access_set` (old and new value, the reason) strictly first; tenants carry it as `admin_data_access`. Members are told the mode by `GET /api/v1/privacy/notice` (the setting, the project's `file_sharing`, the sentences a panel shows, `tags` (each part as `{key, label, text}`: `file_sharing`, `admin_access`, then `tools_off`, `approval`, `record`, `review`, `checks`, `provider_tools` when they apply; Chat Explorer shows the labels, each sentence on hover), and `oversight_text` when oversight applies in the project: tools turned off or behind approval and who sees those calls, the action record kept there (what it keeps under the setting, and for how long) "Agent actions in this project are reviewed by your organization." when reviewers are assigned under `with_reason`, which machine checks read the agents' calls, results and replies there (the checks record what they find, not what was said), and whether agents there may use the model provider's own tools (checked only after they run); `motet/interfaces/api/v1/privacy.py`), which Chat Explorer's Files and Memory panels show.

## Cases

A case (`motet/core/privacy/cases.py`, `/api/v1/cases`) is the reason an admin gives once for a piece of work: a name, a reason (5 to 500 characters), named people or one project, and an end (7 days by default, 1 to 30, renewable by its holder; any admin of the organization closes it). Its access part is a `case_access` grant held by the admin who opened it; the case's id is the grant's, and every read under it carries that id as `grant_id`. Opening, renewing and closing write `case.opened`, `case.renewed`, `case.closed` (holder, case id, name, reason, scope, end) strictly first. **The diagnostics part.** A case may also carry a diagnostics part, or have only that (a `case_diagnostics` grant with the case's id as `case_id`; a diagnostics-only case's id is its grant's): while it is open every command in its scope (the case's project, or the whole organization for a case naming people) is recorded in the activity record with its data and result sealed ([observability.md](./observability.md)). It reads nothing, so it opens under `off`. Its end is its own (24 hours by default, 1 to 168, renewable by the holder; any admin ends it); closing the case ends both parts. `case.diagnostics_opened`, `_renewed`, `_ended` are written strictly first, and each change re-projects `{tenant}:tenant:diagnostics` (fields `tenant` and `project:<id>`, each the latest open part's `<grant_id>|<end epoch>`, expiring with the last end), the one value the runtime reads (`project_diagnostics`). `POST /api/v1/cases` takes `access` and `diagnostics_hours`; `POST /cases/{id}/diagnostics` adds or renews the part, `POST /cases/{id}/diagnostics/end` ends it. Under `off` no case is opened or renewed, and open ones give no access. `GET /api/v1/cases?subject_id=` lists the open cases that cover one person, which is how a UI offers "under case X" instead of asking for a reason.

**Search inside a case.** `POST /api/v1/cases/{id}/search` (`{query, kind: files|conversations}`), by the case's holder while it is open and the setting is `with_reason`, searches the covered people's content (a project case: everyone with files or conversations in the project, at most 50 people): files through the members' retrieval (`core.rag_retrieve_context`) and conversations through `core.conversation_search`, each run as the covered person and kept to their own items. Results are a file's name and the pages that matched, or a conversation's id and the days the matching passages were said; never a snippet, passage or title. Before each person's data is searched an access row is written (`api.file_search`, `api.conversation_search_admin`; basis `case`, the case's id, `detail` the query). Memory facts are not searched: a fact is one sentence, so a hit nearly is the fact; the View reads a person's facts.

## Send to support

A person shares part of one of their conversations with their organization's own admins (`motet/core/privacy/support.py`, `/api/v1/support`; Chat Explorer's Support button, `motet-cli support`). They choose a turn (a turn is a user message and the replies after it, named by the user message's `created_at`) and how much: that turn, the turns up to it, or all; the files those turns used (attachments, media, citations) that they tick; and a message of up to 2,000 characters. `GET /support/preview` shows the person their turns and files; nothing is shared by reading it.

The request is a `support_share` grant from the person: `granted_by` and `people` the person, `case_id` the request's id (its grant id), `name` the scope, `reason` the message, `items` the turn refs (`conversation:<id>@<turn time>`) and file refs (`file:<id>`), ending in 30 days. A file the chosen turns did not use is refused (422). The request is a snapshot of which turns: a later turn is never in it, and its text is read from the conversation when an admin opens it, so a deleted conversation or file leaves it (`missing_turns`, `available: false`).

Only the organization's own tenant admins (acting in it; platform admins are refused) list the queue (`GET /support/requests`), open a request and close one. The first admin to open a request becomes its holder (`set_holder`, written only while `holder_id` is empty; a second admin gets 409); only the holder reads it after. Each read goes through the check on the `support_share` basis, under either setting (the person chose to share), and writes one access row (`api.support_read`, item `conversation:<id>`) before the turns are returned; the holder opens a shared file through `POST /api/v1/artifacts/{id}/open` with no reason, the share covering it. The share opens only its items: never the whole conversation, another turn, or a file it does not name. Sharing, picking up, withdrawing (the person) and closing (any of the organization's admins) write `support.shared`, `support.claimed`, `support.withdrawn`, `support.closed` strictly first, with counts in `detail`, never the message. `GET /support/requests?mine=true` lists the person's own.

## Deleting a person's data

`POST /api/v1/privacy/people/{id}/delete-all` (`{reason, files, conversations, facts, audit}`), by an admin of the organization under either setting (removing someone's data does not read it), deletes every artifact the person stored in the project (`motet/core/artifacts/deletion.py`), every conversation they had with its isolated descendants (and their activity record entries in the project), and every memory fact about them, and redacts their id on the project's audit rows, as chosen (all by default). It writes `api.person_data_deleted` (basis `reason`, the person as `subject_id`) strictly first; nothing of what is deleted is shown. The redaction runs last, so the rows the deletion wrote, its own access row included, carry the stand-in ([observability.md](./observability.md), Redaction); the answer says `audit_redacted` and the `redacted_id`, or `audit_redacted: false` when the event could not be appended (the rest is not undone; running the delete again redacts). A conversation or file that could not be deleted is counted, and the rest go on.

## Retention

`GET /api/v1/privacy/retention` is the one place an organization's admins read how long each kind of record is kept and who sets it: conversation search records and memory facts (the memory policy), uploaded files (until the person or an admin deletes them), files from chats (screenshots, generated images, files tools wrote: kept until the person deletes them, alone, all at once or with the chat they came from), workspaces (the files an agent or a skill made where it ran code: discarded with the conversation, and one left idle discarded `MOTET_WORKSPACE_RETIRE_TTL_S` after its release), seat logs (the platform, per organization), the audit record (the organization's admin, within the platform's bounds; the item carries `min_days`, `max_days`, `default_days` and `own_days`, and Manage changes it there), cost history (the platform). Each store keeps enforcing its own retention.

## Grants

`catalog.access_grants` (`motet/core/privacy/grants.py`, `GrantRecord`) holds every standing a reader has beyond the owner and a project share: `case_access` and `case_diagnostics` (the two parts of a case), `approver`, `reviewer`, and `support_share` (from the person). A grant has a holder, who granted it and why, a scope (the organization; or a project, an agent, named people; for a support share, its item refs), `starts_at`, `ends_at` (none for a role) and `ended_at` when closed early. `Grant.covers(item, now=...)` is open, same tenant, inside the scope. Nothing deletes a grant; an ended one keeps its row.

## The access row

Every read but the owner's writes one row to the audit record before anything is returned (`record_access`, `record_api_action(strict=True)`): the action as its command type (`api.file_view`, `api.file_download`, `api.memory_view`, `api.memory_export`, `api.memory_forget`), the reader as `principal_id`, and four access columns on `audit.command_events`: `subject_id` (whose content), `access_basis`, `grant_id` (the case) and `item_ref` (`<kind>:<id>`, for example `file:<artifact id>`, `memory:<person id>`). The reason, or the case's reason, is `detail`; a support share's row has none (its reason is the person's message). When the row cannot be written the API answers 503 and nothing is read. The owner's own reads write nothing.

Two reads of the rows, both under the audit record's scopes and filterable by `subject_id`, `access_basis`, `grant_id` and the reader (`principal_id`); each page's `principals` names the people on it:

- `GET /api/v1/audit?reads=exceptions`: the rows on an exceptional basis (`EXCEPTIONAL_BASES`: case, reason, support share, approval, review), the exceptions to privacy members are told about. Manage › Audit's **Access to people's data** (`?view=access&subjectId=`).
- `GET /api/v1/audit?reads=files`: every recorded open and download of a file, a project share's included, for security review ("what did this person download?") and, later, the file's owner. Manage › Audit's **File activity** (`?view=files`).

A colleague's open of a shared file is file activity and never among the exceptions. In the full record an access row is tagged "access". Reads by the agent (a tool reading a shared file, retrieval over shared chunks) are recorded as the tool call, which names the tool and the person, not one row per file.

## Logs

No process writes a person's content to a log line: a line that would name a command's inputs or results, a search query, conversation text or model output logs `content_shape(value)` instead (`motet/log_safety.py`: a string's length, a mapping's key names, a list's length). Logs are read by platform operators outside the access check, so content stays out of them. `tests/unit/core/observability/test_no_content_in_logs.py` fails on a log call whose content-named field passes anything else. On a developer stack (`MOTET_STACK_KIND=developer`) with `MOTET_LOG_CONTENT` on and `MOTET_LOG_LEVEL=DEBUG`, `content_shape` logs the value itself, for a developer debugging their own stack; a production stack refuses to start with `MOTET_LOG_CONTENT` on (`enforce_stack_policy`), and the deployer never sets it. An exception's text is still logged whole where a failure is logged (agent-turn.md, Loop), and it can quote a command's input (G398).

## Where it is enforced

| Surface | Reads | Action |
|---|---|---|
| Artifacts API (`motet/interfaces/api/v1/artifacts.py`, `_readable_artifact`) | `GET /{id}/metadata`, `/preview`, `POST /{id}/playback-token` (the stream reads under the token); `GET /{id}/download` | `api.file_view`; `api.file_download` |
| Artifacts API, admins | `POST /{id}/open {reason?}` (metadata and a few-minute content link); `POST /{id}/admin-delete {reason?}` | `api.file_view`; `api.file_delete` |
| Memories API (`motet/interfaces/api/v1/memories.py`) | `POST /facts/people/{id}/view`, `/export`, `/forget` (forget is a change, under the same rule) | `api.memory_view` / `_export` / `_forget` |
| Conversations API, admins (`motet/interfaces/api/v1/conversations.py`) | `POST /{id}/admin-open`, `/admin-export` (the transcript with its title), `/admin-delete` | `api.conversation_view` / `_export` / `_delete` |
| Approvals API (`motet/interfaces/api/v1/approvals.py`) | `GET /{id}` by an approver (the waiting calls and their arguments; until a project has approvers, its organization's admins stand on a grant made for the read) | `api.approval_view` |
| Action record API (`motet/interfaces/api/v1/action_record.py`) | `POST /entries/{id}/open` (a tool call's arguments and result, a turn's message and reply) by a reviewer, or an admin in a case or with a reason | `api.action_view` |
| Support API (`motet/interfaces/api/v1/support.py`) | `GET /requests/{id}` (the holder: the shared turns and the files' names) | `api.support_read` |
| The agent's file tools and Files panel | `project_files.readable_source`, `usable_files` | Ordinary bases only; recorded as the tool call |

An admin finds a person's conversations with `GET /api/v1/conversations/people` (owner, agent, start and last activity, never the title, which is the person's first message; per-person totals under `off`; the registry rows are read with their sealed titles unopened, `list_project_conversations_sync`). An admin read of a conversation runs `core.conversation_get` as its owner, the only principal its transcript opens for, after the access row naming the admin is written. An admin finds a file with `GET /api/v1/artifacts/people-files` (every person's files in the project: their uploads, their chats' tool results and images generated for them, with name, owner, source and tool, kind, size, date and shared state; never a generated image's prompt, a file's tags, conversation or text; per-person totals under `off`): a name is metadata, the line an admin needs to find the file a case is about. The plain artifact list, delete and delete-all act on the caller's own artifacts only. An artifact is looked up at project scope whoever stored it, and the check runs on its file: a derived artifact (a `derived_*` kind: extracted text, page images, posters) is part of its source upload; any other artifact, a tool's output made from a file included, is its maker's own (`project_files.source_of`); payload reads then run at project scope, so a colleague opens a file shared with their project. An artifact no person owns is read by admins only. The artifact search runs as the caller ("mine or shared"). The API helper is `motet/interfaces/api/shared/content_access.py` (`authorize_content_read`): it answers the ordinary bases without touching the catalog, and otherwise loads the setting and the reader's grants; every read but the owner's writes its row.
