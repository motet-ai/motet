# Memory and conversation search in a bundle

The two things a bundle can recall for the person a command runs for: long-term facts, through `motet.memory`, and what was said in their past conversations, through `motet.conversations.search`.

## Memory

`motet.memory` is the long-term memory of the person the command runs for: **facts**, one sentence each, written to them ("You live in Lisbon"). The person reads and edits their facts in their memory panel, and the agent recalls them in their later conversations in the project. A bundle's own data — reports, schedules, progress, notes — belongs in [`motet.state`](./sdk-reference.md#bundle-state) or the artifact store, not here. Declare `memory: read` to recall and `memory: read_write` to store or forget. `memory: project_write` adds the project's facts ([Project facts](#project-facts) below).

```python
@motet.command()
def note_move(data: MoveData, motet: MotetContext) -> Dict[str, Any]:
    """Record where the person lives now; the old city is kept as superseded."""
    result = motet.memory.store(
        f"You live in {data.city}",
        kind="profile",
        subject="home city",
        source="user_stated",
    )
    facts = motet.memory.recall("where do I live?", limit=5)
    mine = [f.text for f in facts if f.owner == "you"]
    return {"fact_id": result.id, "replaced": [old.text for old in result.superseded], "facts": mine}
```

Every method returns a model from `motet_sdk.models` (also importable from `motet_sdk`). Read its attributes; `model_dump(mode="json")` gives a dict to return or store.

| Method | Returns |
|--------|---------|
| `store(text, *, kind=None, subject=None, source=None, entities=None, confidence=None, pinned=None, evidence_span=None, scope="person", safety_critical=None)` | A `StoreResult`: `id`, `stored` (False when the text was already a current fact: `duplicate_of` and `id` name it, and nothing new is written), `status` (`"current"`, or `"held"`: kept for review and not used as true until confirmed), `superseded` (a `FactRef`, `id` and `text`, for each fact it replaced) |
| `recall(query="", limit=10, *, include_superseded=False)` | A list of `Fact`, most relevant first: by meaning, keywords and names for `query`; newest first without one |
| `forget(memory_ids=None, *, description=None, subject=None, scope="person")` | A `ForgetResult`: `forgotten` (a `FactRef` for each fact deleted), `cascaded` (the older facts they had superseded, deleted with them), and `candidates` (the closest current facts, as `Fact`s, when a `description` or `subject` matched nothing) |

A `Fact` has:

| Field | Meaning |
|-------|---------|
| `id` | Pass it to `forget(memory_ids=[...])` |
| `text` | The fact, one sentence |
| `kind`, `subject` | What it is and what it is about |
| `source` | `user_stated`, `user_confirmed`, `admin` (an organization admin), `tool_result`, `inferred` or `bundle` |
| `owner` | `"you"` for the person's own fact, `"organization"` for a project fact every person in the project has |
| `bundle` | The bundle that wrote it, when `source` is `bundle`; otherwise `None` |
| `status` | `"current"`, `"held"` (waiting for review; not used as true) or `"superseded"` (a newer fact replaced it) |
| `conflicts_with` | For a held fact, the ids of the current facts it contradicts |
| `valid_from`, `valid_to`, `superseded_by` | When it became true, when it stopped, and what replaced it |
| `relevance` | How well it matched the query, 0 to 1, for ordering only: compare it within one result, never across calls or against a fixed threshold. `None` for a recall without a query |

- `kind` is `preference`, `profile`, `instruction`, `plan`, `event` or `knowledge` (the default).
- `source` is `user_stated` (the person said it), `user_confirmed`, `tool_result` or `inferred` (the default; injected into turns marked unconfirmed). `admin` is refused: project facts are written by tenant admins in Manage.
- `subject` is what the fact is about ("home city"). A new fact with the same subject **supersedes** the person's current one, which is kept with its end date, never deleted. Leave it out when facts add up (a second pet).
- `entities`, `confidence` and `evidence_span` are hints: the runtime may ignore them or work them out itself.
- `pinned=True` gives the fact to the person's agent in every turn, whatever they ask. Pass it only when the person asked for that. With `pinned` unset, a `profile` fact the person stated or confirmed is pinned automatically; `pinned=False` keeps it out.
- `safety_critical=True` marks an allergy or intolerance, or a dietary restriction kept for a health or religious reason ("You keep kosher"). It is pinned (unless `pinned=False`). When a turn has more pinned facts than room, safety-critical facts come first, then explicit pins, then automatic ones, newest first within each.
- Third-person text is turned around: "The user lives in Lisbon" is stored as "You live in Lisbon".
- Facts held for review are never returned as current.
- With `include_superseded=True`, `recall` also returns the facts a newer one replaced (`status` `"superseded"`).
- Unknown arguments raise `TypeError`. A transport or store failure raises `CommandExecutionError`; an empty list means no matching facts.

### Forgetting by description or subject

```python
result = motet.memory.forget(description="my favourite fruit is the persimmon")
for fact in result.forgotten:
    print("forgot:", fact.text)

result = motet.memory.forget(description="where I live", subject="home city")
if not result.forgotten:
    for fact in result.candidates:
        print("closest:", fact.id, fact.text)

motet.memory.forget(["mem_abc123"])
```

`description` forgets the person's own facts that match a sentence by meaning, the way recall finds them. It deletes every fact close to the best match and keeps a merely related one ("... is mango"). `subject` forgets the current facts stored under a subject ("home city") with the older ones they replaced: the same stored subject, or one whose words contain it or are contained in it ("city" finds "home city") when that names one subject. Given both, a description that names one value of the subject ("my favourite fruit was the persimmon") keeps the current value. When nothing matched, nothing is deleted and `candidates` lists the person's closest current facts, best first, so the caller can pick one and forget it by `memory_ids`.

### Project facts

A project fact is one every member's agent in the project receives: "Our fiscal year starts in April", "The current release is 4.2". A tenant admin writes them in Manage › Data › Memory. Your bundle writes its own with `scope="project"` once its manifest declares `memory: project_write`, which the install screen shows the admin on its own line. `read_write` does not include it.

```python
@motet.command()
def sync_release(data: ReleaseData, motet: MotetContext) -> Dict[str, Any]:
    """Keep the project's current release as a project fact."""
    result = motet.memory.store(
        f"The current release is {data.version}",
        scope="project",
        kind="knowledge",
        subject="current release",
    )
    return {"fact_id": result.id, "waiting_for_review": result.status == "held"}
```

- Agents see the fact labelled "from <your bundle>, project", as your bundle's claim rather than the organization's word. `recall` returns it with `owner="organization"`, `source="bundle"` and `bundle` set to your bundle's name. The runtime sets the source and the name from the code that is running: `source`, `pinned` and `safety_critical` are refused (`ValueError`).
- By default the organization reviews a bundle's project facts: the write returns `status="held"`, and no agent uses the fact until an admin approves it in Manage (a rejected one is deleted). The organization's memory policy may take your bundle's facts at once (`status="current"`) or refuse them (`PermissionError`).
- `knowledge`, `event`, `plan` and `profile` are taken. `kind="instruction"` and `kind="preference"` are refused (`ValueError`): an instruction to every member's agent ("Always reply in French"), or a soft one ("We prefer formal replies"), is an admin's.
- A new fact with the same `subject` replaces your bundle's own current one. It never replaces a fact an admin or another bundle wrote: that write is held for an admin to decide.
- Each bundle may keep 200 current or held project facts per project, and write 50 in any 24 hours; writes past either are refused (`ValueError`).
- `forget(memory_ids=[...], scope="project")` or `forget(subject="current release", scope="project")` deletes your bundle's own project facts (an id another writer owns is skipped). `description` is refused in this scope.
- Uninstalling your bundle keeps its project facts; an admin can forget every fact of a bundle in Manage.
- Each write, approval and rejection is an Audit row with the bundle, the fact's kind and subject, never its text.

`motet_sdk.testing.MemoryFacts` is an in-memory `motet.memory` that returns the same models. Pass it to `MockMotetContext(memory=MemoryFacts())`, and seed it with facts, such as project facts, to test how your command reads them. `LocalRuntime` uses it too, as `rt.memory`. It keeps facts with their source, kind and subject, supersedes by exact subject, and recalls and forgets by substring rather than by meaning. For project facts, name your bundle: `MemoryFacts(bundle="my-bundle")` holds them for review (`project_facts="direct"` takes them at once), refuses what the runtime refuses, and `memory.approve(fact_id)` plays the admin. It does not count the caps.

```python
from motet_sdk.models import Fact
from motet_sdk.testing import MemoryFacts, MockMotetContext

def test_note_move_replaces_the_old_city():
    fiscal = Fact(id="org-1", text="Our fiscal year starts in April", kind="knowledge", source="admin",
                  owner="organization", status="current", valid_from="2026-01-01T00:00:00Z")
    motet = MockMotetContext(memory=MemoryFacts([fiscal]))
    motet.memory.store("You live in Boston", kind="profile", subject="home city", source="user_stated")
    out = note_move(MoveData(city="Lisbon"), motet)
    assert out["replaced"] == ["You live in Boston"]
```

### Getting it right

**Store facts about the person, nothing else.** A fact is something the person would recognise as true about themselves, in one sentence written to them. A command's scratch values, reports and progress go in `motet.state` or the artifact store; in memory they would be recalled into the person's turns and shown in their memory panel.

**Give a fact a subject when it can change.** "home city", "job", "usual coffee order": the next fact with that subject supersedes the old one, and a question about the past can still find it. Leave `subject` out when facts add up.

**Say where it came from.** `source="user_stated"` only when the person said it; otherwise leave the default `inferred`, which turns present as unconfirmed and the person can confirm.

**Do not try to control isolation from the call site.** Tenant, project, person, agent and conversation are stamped from the verified context. There is no argument for them.

**Remember that search by meaning is eventually consistent.** A fact is in the KV store the moment `store` returns, but not in the vector index until the async indexing command finishes. Tests that store and immediately recall by meaning will be flaky; recall without a query (newest first) does not wait for the index.

## Conversation search

`motet.conversations.search` finds what was said in the person's own past conversations in the project: their messages, the agent's replies and conversation summaries, by meaning and keywords. Declare `conversations: read`; `memory` does not cover it, because it returns conversation content rather than facts. Conversations the person marked "don't remember this chat" are never searched.

```python
@motet.command()
def boat_decision(data: BoatData, motet: MotetContext) -> Dict[str, Any]:
    """What did we settle on for the boat in August?"""
    found = motet.conversations.search("what did we decide about the boat",
                                       since="2026-08-01T00:00:00Z", until="2026-09-01T00:00:00Z")
    return {"said": [(str(m.date), p.speaker, p.text) for m in found.results for p in m.passages]}
```

| Method | Returns |
|--------|---------|
| `search(query, *, limit=5, since=None, until=None, include_current=False, include_older=False, conversation_id=None)` | A `ConversationSearchResult` (`motet_sdk.models`): `results`, best first; `date_range`, the window applied (`phrase`, `start`, `end`) or `None`; and `older`, an `OlderSearch` (`available`, `searched`, `refused`) or `None` |

Each result is a `ConversationMatch`:

| Field | Meaning |
|-------|---------|
| `conversation_id`, `title` | The conversation it was said in, and its title (`None` when untitled) |
| `at`, `date` | When it was said, and the day (UTC) |
| `passages` | `ConversationPassage`s: `speaker` (`"you"` is the person, `"agent"`, or `"summary"` for the conversation's summary) and `text`, the best sentence each |
| `relevance` | How well it matched, 0 to 1, for ordering only: compare it within one result, never across calls or against a fixed threshold |

- `since` / `until` take a `datetime` or an ISO 8601 string (UTC without an offset) and bound when it was said. Without them, date words in `query` ("last week", "in August", "three days ago") put what was said then first and fill from other dates; a query about what was said then ("what did we decide last week?") keeps to them.
- The conversation the command runs in is left out unless `include_current=True`.
- `conversation_id` searches that one conversation. Its best `limit` exchanges come back in the order they were said, each passage with the stored text of that side (up to 4,000 characters), not only the best sentence. An empty `results` means the conversation has nothing stored to search.
- A conversation with no turn for 30 days is shelved. `include_older=True` also compares every exchange of the person's shelved conversations in the project with the query, one by one (a few seconds; the newest 20,000 at most). It runs on its own when nothing else matched. `older.available` says the person has shelved conversations, `older.searched` that it ran, and `older.refused` names the limit that stopped it: `person` (one already running for the person), `organization` (four running) or `hourly` (thirty this hour).
- A refused manifest raises `PermissionError`; a transport or store failure raises `CommandExecutionError`; an empty `results` means nothing matched.

`motet_sdk.testing.MemoryConversations` is an in-memory `motet.conversations` that returns the same models; pass it to `MockMotetContext(conversations=MemoryConversations({...}))`. `LocalRuntime` uses it over the `conversations` you seed. It matches `query` as a substring of the seeded `messages` (`{"role", "content", "at"}`; `at` is optional and defaults to now), returns one match per conversation, newest first, filters on `at` by `since` / `until`, and does not read date words.

`motet.conversations.get(conversation_id, cursor=None, page_size=50)` returns a page of the conversation's `history` (the newest `page_size` turns, 1 to 200, oldest message first), `next_cursor`, `counts` and `summary`. Pass `next_cursor` as `cursor` for the turns before the page; it is `None` on the page that starts the conversation. Declare `conversations: own` to read the conversation the command runs in and `read` for the person's others: a summary is conversation content, covered like the transcript. `summary` is `None` until the conversation has gone quiet, with summaries off by the organization's memory policy, and for a conversation the person marked "don't remember this chat"; otherwise:

| Field | Value |
|-------|-------|
| `text` | The summary's sentences joined, written to the person ("You chose the blue sailboat…") |
| `sentences` | Each sentence as `{"text": ..., "fact_ids": [...]}`: the ids of the person's facts it states (the `id` that `motet.memory.recall` returns) |
| `summarized_at` | When it was written (ISO 8601, UTC); a later turn refreshes it once the conversation goes quiet again |
