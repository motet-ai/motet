# Workspaces

For the builder whose agent runs code: its own, a skill's script, or a command of yours that sends work there. This page says what a workspace is, what it keeps and what it cannot reach, so you know what your code can count on.

A workspace is a scratch directory, `/scratch`, on a seat of its own. Every exec call runs in one: the agent's own code, a script-backed skill, a bundle command that sends work there. No tenant command runs on a worker. In a kept workspace, files written on one call are there on the next, and when the conversation goes quiet the seat is parked and the files kept.

In the picture, follow one call: who sends it, where your code runs, and what your code can reach from there.

```mermaid
graph TB
    W[The agent's worker]
    subgraph ws [A workspace: a seat of its own]
        C[Your code, one call at a time]
        F[("/scratch: the files it keeps")]
        C --- F
    end
    subgraph no [Out of its reach]
        M[Motet's platform, its data and its credentials]
        O[Another conversation's workspace]
        H[The host it runs on]
    end
    W -->|sends files in, runs the call, takes results out| C
    C --> I[The public internet, or only the hosts a skill is allowed]
    C -. refused .-x no
```

The agent's worker sends the call's files in, runs it and takes its results out. Your code runs beside the files the workspace keeps. From there it reaches the public internet, or only the hosts its skill is allowed; Motet's platform, another conversation's workspace and the host are out of its reach ([The limits](#the-limits)).

Workspaces exist so that "run this script against the files the conversation produced, and keep the result for the next step" is one tool call, with the platform's data and credentials out of the script's reach.

## The four kinds

| Kind | One per | Image stack | Reached by |
|---|---|---|---|
| Conversation workspace | `(tenant, conversation)` | The built-in `code` stack | `core.code_shell` (`workspace: "conversation"`) |
| Skill workspace | `(tenant, conversation, bundle, skill)` | The skill's bundle stack | `core.skill_shell` (`workspace: "skill"`) |
| Fresh workspace | call | `code` for `core.code_shell`, the skill's stack for `core.skill_shell` | either shell with `workspace: "fresh"` |
| A person's own workspace | person | The built-in `code` stack | `core.code_shell` and the code file, process and preview tools, in each conversation its owner attached it to |

Two `core.code_shell` calls in the same conversation share `/scratch`; two `core.skill_shell` calls from the same skill in the same conversation share theirs, and a different skill gets its own. A fresh workspace is made for one call and discarded after it. A skill workspace runs the bundle's exec image, or the stack's own pinned image when the bundle has none.

The key always comes from the call: its conversation, its skill, or its command id. A call that leaves `workspace` out runs in the kept kind when it has a conversation and in a fresh workspace when it has none. A call that names a kept kind with no conversation is refused with the cause "workspace: conversation needs a conversation; pass workspace: fresh for a clean one". Files cross workspaces and conversations through artifacts.

The workspace is a **seat**: a guest the platform worker starts, parks and wakes on demand, with a persistent volume at `/scratch`. The worker that owns the conversation reaches it over a private link and moves every byte itself: the files a call needs go in before it runs, and the files it produced come back by path afterwards. The workspace holds no store, no lease and no credential of its own.

A workspace is the same to a bundle on a Firecracker host and on a Docker host ([how each runs one](./workspace-tools-reference.md#on-a-firecracker-host-and-on-a-docker-host)).

## What persists, and for how long

- **Between calls**: everything under `/scratch` of a kept workspace. Each call's working directory is under it, and paths a call names must resolve under it. A fresh workspace keeps nothing.
- **Between calls, processes**: only a [managed process](./workspace-tools-reference.md#processes-that-keep-running) keeps running after the call that started it. Anything else a call starts, `&` included, ends with the call.
- **Across a park**: `/scratch`, with the managed processes' logs and records. On Firecracker a workspace parked with managed processes running keeps its memory for 24 hours (`MOTET_WORKSPACE_MEMORY_TTL_S`), so they resume where they were on the next call. Otherwise (on Docker, after the 24 hours, or after a deploy or a new exec image) they end, and one started with `restart: "on_wake"` is started again before the next call.
- **Until retire**: the idle pass parks a tenant's workspaces before its workers. A parked workspace that stays unused for `MOTET_WORKSPACE_RETIRE_TTL_S` (seven days) is forgotten, volume included. The next call after that starts from an empty `/scratch`.
- **In a person's own workspace**: everything under `/scratch`, across every conversation its owner attaches it to, until they delete it or it goes unused for the days they set ([A person's own workspace](./workspace-tools-reference.md#a-persons-own-workspace)).

Nothing in `/scratch` is an artifact until a call says so ([Files in and out](./workspace-tools-reference.md#files-in-and-out)). Treat the workspace as a cache the conversation owns and the artifact store as the record.

## The limits

A workspace call runs with the files it was sent and the conversation's `/scratch`, and nothing else of the platform:

- No lease, no vault key, no Valkey connection, no database credential. A script cannot call the platform API, read another conversation's workspace, or reach the host.
- On Firecracker the call reaches DNS and the public internet only; the platform's addresses, the host agent, the instance metadata service and the private ranges are denied by the host's egress policy. On Docker the container's network is the workspaces bridge, which carries no platform service.
- A skill reaches only what its install allows (`network` in its bundle's `config/exec.yaml`). A skill limited to some hosts, or to none, runs with no network of its own, on Firecracker and on Docker: its HTTP and HTTPS go through a proxy (`HTTPS_PROXY` is set for it) that connects only to those hosts, at public addresses, and answers anything else `403` naming the host and the reason. The result lists what was refused under `network_refused`. A client that ignores the proxy settings, or another protocol (SSH, raw TCP), has no route out.
- Write under `/scratch`. On Firecracker the image root is read-only; on Docker anything written outside the volume is lost when the container is re-minted.
- Stay inside the workspace's size. The conversation workspace has 1 GiB of memory, 2 vCPUs and a 5 GiB `/scratch` (`medium`); a skill workspace has 512 MiB, 1 vCPU and 2 GiB (`small`) unless its bundle asks for `medium` or `large` (10 GiB). On Docker a workspace's processes are capped too, one per MiB of memory. A command that runs the workspace out of memory, or takes `/scratch` past its size, is killed and the result says which. On Docker Desktop a single write larger than the workspace's memory is killed for memory; write large files in pieces.
- Stay inside the organization's workspace storage. An organization's kept workspaces may use 20 GiB between them by default (its plan, which its admin may lower). Once they do, a call that needs a new workspace fails with the cause ("this organization's workspaces hold … of its …; reset a workspace or delete a conversation to make room for a new one"); workspaces already made keep working.
- Nothing runs on the worker itself, on Firecracker or on Compose: every command goes to a workspace, and a worker that can reach none runs no command.

Text-only skills need none of this and run on any worker.

## Where to go next

- [Workspace tools](./workspace-tools-reference.md): the shells, the file, process and preview tools, and the routes
- [Write a skill](./write-a-skill.md): scripts that run in a workspace of their own
- [Skills reference](./skills-reference.md): image stacks, a skill's network and its credentials
- [Artifacts and multimodal context](./artifacts-and-multimodal-context.md): the store files move through
