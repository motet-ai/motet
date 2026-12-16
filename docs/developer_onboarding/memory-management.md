# Memory

For the builder deciding what an agent should remember, and for anyone who wants to know what Motet keeps about a person. This page says what is kept, what a turn is given, and what is written without anyone asking.

Motet remembers what a person tells it. Long-term memory is **facts**: one-sentence claims about the person, kept across their conversations in a project, recalled into later turns, and shown to them in their memory panel where they can edit or forget them.

The picture shows what is kept, on the top row, and who each thing reaches, below it.

```mermaid
graph TB
    subgraph conv [Each conversation]
        E[Its transcript]
        S[A record of each turn, and its summary]
    end
    subgraph person [Each person, in a project]
        F[Their facts]
    end
    subgraph project [The project]
        P[Project facts]
    end
    E --> L[Later turns of that conversation]
    S --> CS[That person's conversation search]
    F --> T[That person's turns, in any conversation]
    P --> ET[Every person's turns in the project]
```

A conversation's transcript stays with that conversation. A record of each turn and the conversation's summary serve the same person's conversation search. A person's facts reach their own turns in every conversation of the project, and project facts reach everyone's.

## Memory layers

Motet keeps three layers. Only the last is long-term memory.

| Layer | Holds | Lives | Written by |
|-------|-------|-------|------------|
| Episodes | The conversation's transcript: user messages, replies, tool invocations; and one transcript record per turn (the person's message and the agent's reply, copied from the transcript) for conversation search | As long as the conversation; transcript records for the policy's `search_retention_days` (365 by default) | The runtime |
| Summaries | A few sentences per conversation, written once it has been quiet for a while | As long as the conversation | Background summarizer |
| Facts | One-sentence claims about the person, or about the project | Until forgotten or past the memory policy's `retention_days` (kept forever when unset); a superseded fact 30 days after it was replaced | The agent's tool, background extraction, bundles, the person, tenant admins |

Every row is sealed (encrypted) in the KV store. Transcript records and summaries are indexed (an embedding, no text) for **conversation search**; the transcript itself is not. Recall, the turn's injected memory and `motet.memory` deal only in facts: they never return a transcript record, a summary or a reply.

A bundle's own data — reports, notes, schedules, progress — is none of these. It belongs in `motet.state` ([Bundle state](./sdk-reference.md#bundle-state)) or the artifact store, where it does not crowd the person's recall.

## Facts

A fact is written **to the person**, in the second person: "You live in Lisbon". They read it that way in Chat Explorer's Memory panel, and the block a turn injects tells the model that "you" in a line is the user. Third-person text is turned around before it is stored, whoever writes it ("The user lives in Lisbon" becomes "You live in Lisbon"), and so is a sentence the person wrote about themselves, such as one typed in the Memory panel ("I'm vegetarian" becomes "You are vegetarian", "My sister lends me her car" becomes "Your sister lends you her car").

Each fact carries a record, sealed with it: its kind, its subject, where it came from, whether it is pinned, and when it was true ([A fact's record](./memory-reference.md#a-facts-record)).

A new fact with the same subject **supersedes** the current one: the old fact keeps its text and gets `valid_to` and `superseded_by`, and is deleted 30 days later. Writing a fact that is already current stores nothing new; the result's `duplicate_of` names it. Leave `subject` out when a fact adds to others (a second pet).

A person's facts are theirs alone. **Project facts** (owner `organization`) reach every person's turns in the project. Tenant admins write them in Manage, and every person's turns receive those as true. A bundle with `memory: project_write` writes its own ([Project facts](./sdk-memory-and-search.md#project-facts)); turns receive those labelled with the bundle's name, as its claim. By default an admin approves each one before any turn uses it.

## What a turn sees

Every chat turn injects the person's current facts that match the message, and the project's, as one block: at most 8 facts in about 600 tokens, plus up to 5 pinned facts (safety-critical ones first, then explicit pins, then automatic ones, the newest first within each). A broad or indirect message ("Plan my week", "What should I cook tonight?") that matches some fact only weakly also takes facts that match it more loosely, up to 12; a message no fact matches gets none. Stated, confirmed and admins' project facts are presented as true; a bundle's project fact is labelled "from <bundle>, project"; inferred ones are marked unconfirmed, so the model does not state a guess as fact. A fact **held** for the person's review (an inference that contradicts something they stated) is never used until they keep it.

**Instructions** (facts of kind `instruction`: how the person, or the organization for the project, wants the agent to work, such as "You want short answers with bullet points" or "Reply in British English") come first in the block in every turn, whatever the message: up to 20 in about 600 tokens, the project's first, then the newest. Only stated, confirmed and admins' instructions are applied; one the agent inferred waits until the person confirms it. The Memory panel marks each instruction **Every chat**, or **Not applied** with the reason (more instructions than fit, so the newest are applied; or the organization's memory settings), and `GET /api/v1/memories/facts` returns the same as `every_turn` (`applied`, `over_limit`, `unconfirmed`, `off`).

Superseded facts are injected only when the message asks about the past ("Where did I live before?", "What was my old job?"; English cues): up to 4 of them in about 150 tokens, each as a `previously` line, with the date it ended, under the fact that replaced it. Other turns never see them.

## Background extraction

People rarely say "remember". After each completed turn of a chat agent, Motet reads what the person said and keeps what is worth remembering, in the background: the reply has already streamed and is never delayed.

- **One small model call per turn** (`core.memory_extract`) reads the person's message, with the agent's previous message only to understand an answer ("Lisbon") and tool results as evidence, plus the person's nearest stored facts. It returns operations: ADD a new fact, UPDATE one that changed (the old one is kept as superseded), NOOP when it is already known, CONFLICT when it contradicts what the person said without saying it changed.
- **What is written is checked by code, not trusted from the model.** A fact must be supported by the person's own words; one found only in a tool result is `inferred`; one found only in the agent's message is dropped, so the agent's own replies never become facts about the person. An inference never replaces a fact the person stated: it is **held** for them to check in their Memory panel ("Check these": keep it, and it replaces the old one, or forget it).
- **Safety-critical facts are pinned.** The model marks an allergy or intolerance, or a dietary restriction kept for a health or religious reason, as safety-critical; it is then injected into every turn, so the agent sees a peanut allergy when asked for a restaurant. Restating one already stored marks it too. It is never counted as health, so it is kept even where health is refused. A profile fact the person states (name, home, job, family) is pinned automatically, after these.
- **Sensitive values are not stored** by default (allergies and dietary restrictions excepted, above): health conditions, financial account numbers, government ids and credentials are refused (an organization may allow a category in its policy).
- **"Don't remember this chat"** in Chat Explorer turns it off for one conversation, before or after its first message. Facts stored explicitly (`core.memory_store`, `motet.memory.store`, the Memory panel) are unaffected.
- **Summaries.** Once a conversation has been quiet for 30 minutes, a short summary of it is written, to the person and never as a fact ([Summaries](./memory-reference.md#summaries)).
- **Cost.** The call is billed to the tenant like any model call, with the tenant's own provider key when it has one. The default model, Claude Haiku 5.5, costs about $0.22 per 1,000 turns.

Extraction is on by default for chat agents (agents offered in the new-chat picker, `selectable: true`) and off for others. An agent can set it either way in its config:

```yaml
agents:
  - agent_id: intake
    display_name: Intake
    system_prompt: "You take support requests."
    memory_extraction: false
```

An organization's admins turn memory and extraction on or off, for the organization, a project or an agent, in the [memory policy](./memory-reference.md#the-memory-policy).

## The limits

- **A fact is not found by meaning at once.** It is stored when the write returns and indexed a moment later, typically in under a second, with no guarantee under load.
- **A question about the past is recognised by English cues.** A turn in another language is given current facts only; `core.memory_recall` with `include_superseded` still finds the older ones.
- **Sensitive values are refused by default**: health conditions, financial account numbers, government ids and credentials. An allergy or a dietary restriction is the exception.
- **An inference waits.** An instruction the agent inferred is not applied, and an inferred fact that contradicts what the person stated is not used, until the person confirms it.

## Where to go next

- [Memory reference](./memory-reference.md): a fact's record, recall, the policy, the tools, the commands, the API and the CLI
- [Memory and conversation search in a bundle](./sdk-memory-and-search.md): `motet.memory` from your code
- [Artifacts and multimodal context](./artifacts-and-multimodal-context.md): the files a conversation keeps
- [Isolation and encryption](./isolation-and-encryption.md): how one organization's data is kept from another's
