# Workspace tools

The reference for the tools that reach a [workspace](./workspaces.md): the two shells, the file, process and preview tools, what a person does in Chat Explorer's Workspace view, and the routes behind each. An agent is handed these tools; a bundle's code calls them with `motet.tools.execute`.

## `core.code_shell`

`core.code_shell` runs the agent's own code. It runs `bash -c <command>` from `/scratch` in the conversation workspace, on the built-in `code` stack: Python 3.14 with `uv` and pip, Node and npm, git, the GitHub CLI (`gh`), the Google Workspace CLI (`gws`), jq, build essentials, LibreOffice (headless), Poppler and pandoc.

No shell startup file is read: neither shell, and no process tool, reads `.bashrc`, `.profile` or the other profile and logout files under `/scratch`, or `/etc/profile`. `PATH` and the other variables are the image's. A command that needs more sets it itself (`export PATH="/scratch/bin:$PATH"; ...`), and a bundle's image sets its own in `ENV`.

| Parameter | Meaning |
|---|---|
| `command` | The shell command, run with `bash -c` from `/scratch` |
| `workspace` | `conversation` (the default when the call has a conversation) or `fresh` (the default when it has none): a clean workspace made for this call and discarded after it |
| `input_artifacts` | Artifacts to copy in first: each names an `artifact_id` and a `path` under `/scratch`, or a `filename` that becomes `/scratch/<filename>` |
| `output_paths` | Files under `/scratch` to store as the user's artifacts after the command succeeds |
| `reset` | `true` discards the conversation workspace first, so the command runs in an empty one; artifacts stay |
| `timeout_seconds` | The command's timeout |
| `max_output_bytes` | The cap on each of stdout and stderr; at least 1024, 1 MiB by default |

## `core.skill_shell`

After `core.activate_skill` loads a script-backed skill, the model is handed `core.skill_shell`. It runs `bash -c <command>` from the skill's folder, `/scratch/skills/<name>`, in the skill workspace, so a command written in `SKILL.md` as `python3 scripts/x.py` runs as written. Before the command runs the tool places the skill's files in that folder (on every call) and the input artifacts the call asked for. After a successful command it reads the declared output paths back and stores each as an artifact.

| Parameter | Meaning |
|---|---|
| `command` | The shell command, run with `bash -c` from `/scratch/skills/<name>` |
| `skill_id` | A skill in the turn's skill list, such as `acme-docs.pdf`; may be left out when the turn has one skill |
| `workspace` | `skill` (the default when the call has a conversation) or `fresh` (the default when it has none) |
| `input_artifacts` | Artifacts to copy in first: each names an `artifact_id` and a `path` under `/scratch`, or a `filename` that becomes `/scratch/<filename>` |
| `output_paths` | Files under `/scratch` to store as the user's artifacts after the command succeeds |
| `reset` | `true` discards the skill workspace first, so the command runs in an empty one; artifacts stay |
| `timeout_seconds` | The command's timeout |

The stack is the bundle's `config/exec.yaml` `base_image_stack`, else the stack that matches its `runtime_capabilities`, else `MOTET_WORKSPACE_DEFAULT_IMAGE_STACK`.

Both shells answer the same result: `process_status` (`succeeded`, `failed` or `timed_out`), `returncode`, `killed_for` (`memory` or `disk`) and `killed_note` when the workspace killed the command for passing its size, `workspace_disk` (used and total bytes, the percentage and a note) when `/scratch` is more than 80% full, `stdout` and `stderr` with `stdout_truncated` and `stderr_truncated`, `timed_out`, `workspace` (the kind it ran in), `working_directory`, `materialized_inputs` (what went in, with bytes and content type), `unkept_files` and `unkept_note` (see [Files in and out](#files-in-and-out)), and `output_artifacts`: for each captured file its `artifact_id`, `path`, `content_type`, `bytes` and, for text, a preview. An output that could not be read back or saved is listed under `output_errors`; an output path a failed command left behind is not captured, and the result says so under `output_capture_skipped`.

From bundle code the same tool is one call. A command running in a chat turn has the conversation the workspace is keyed on:

```python
from typing import Any, Dict

from motet_sdk import BaseCommandData, MotetContext, motet


class ConvertData(BaseCommandData):
    artifact_id: str


@motet.command()
def convert_to_text(data: ConvertData, motet: MotetContext) -> Dict[str, Any]:
    """Convert a PDF to text with the skill's script."""
    observation = motet.tools.execute(
        "core.skill_shell",
        {
            "skill_id": "acme-docs.pdf",
            "command": "python3 scripts/to_text.py /scratch/input.pdf > /scratch/output.txt",
            "input_artifacts": [{"artifact_id": data.artifact_id, "filename": "input.pdf"}],
            "output_paths": ["output.txt"],
            "timeout_seconds": 120,
        },
    )
    result = observation.get("result") or {}
    return {
        "status": result.get("process_status"),
        "artifacts": [item["artifact_id"] for item in result.get("output_artifacts", [])],
    }
```

## Reading and editing files

Each shell has three file tools for its own workspace:

| Tools | Workspace | Relative paths start at |
|---|---|---|
| `core.code_file_read`, `core.code_file_write`, `core.code_file_edit` | the conversation workspace | `/scratch` |
| `core.skill_file_read`, `core.skill_file_write`, `core.skill_file_edit` | the workspace of `skill_id` (required, a skill in the turn's list) | the skill's folder, `/scratch/skills/<name>` |

- **Read** takes `path`, `offset` (the first line, 1 by default) and `limit` (lines, 1000 by default, at most 2000). It returns the lines numbered as `cat -n` shows them, at most one observation's worth, with `total_lines` and `next_offset`; the text ends with a footer naming the next offset when the file goes on. A PNG, JPEG, GIF or WebP of up to 5 MiB is shown to the model instead: it is kept in the conversation's files and arrives as an image on the model's next step, so an agent can check a page or slide it rendered.
- **Write** takes `path` and `content`, the whole file. It makes the folders, and an existing file keeps its mode.
- **Edit** takes `path`, `old_string`, `new_string` and `replace_all`. `old_string` must occur exactly once (or `replace_all` is true); otherwise nothing is written and the result says how many times it occurs. A file changed between the edit's read and its write is refused.

They act on the kept workspace only, so a call with no conversation is refused. A skill workspace that does not exist yet is made by a file call, with the skill's files in place, so a skill's `references/` can be read before anything runs. The skill's folder is placed again before every `core.skill_shell` call; files elsewhere under `/scratch` stay. Searching uses the shell (`rg`, `find`). The agent is handed each family with its shell, so an agent that may use skills but not run its own code gets the `skill_file_*` tools only.

From bundle code, in a command running in a chat turn:

```python
from typing import Any, Dict

from motet_sdk import BaseCommandData, MotetContext, motet


class FlagData(BaseCommandData):
    flag: str


@motet.command()
def turn_off_flag(data: FlagData, motet: MotetContext) -> Dict[str, Any]:
    """Turn a feature flag off in the workspace's settings file."""
    observation = motet.tools.execute(
        "core.code_file_edit",
        {"path": "settings.py", "old_string": f"{data.flag} = True", "new_string": f"{data.flag} = False"},
    )
    return {"replacements": (observation.get("result") or {}).get("replacements", 0)}
```

## Processes that keep running

A dev server, a test watcher, a skill's model server or a REPL must outlive one call. Each shell has a process tool for its workspace: `core.code_process` for the conversation workspace and `core.skill_process` for a skill's (with `skill_id`; a relative `cwd` starts at the skill's folder, and a `start` places the skill's files there first). One `action` per call:

| Action | Takes | Answers |
|---|---|---|
| `start` | `name`, `command` (run with `bash -c`), `cwd`, `stdin`, `restart` (`on_wake` to start it again when the workspace comes back without it), and `ready_port` or `ready_text` with `ready_timeout_seconds` (default 30, at most 120) | the process, `ready` and `ready_note` (with the newest output when it was not ready) |
| `list` | nothing | every process: `name`, `state` (`running`, `exited`, `stopped`, or `lost` when the workspace was parked under it), `command`, `pid`, `exit_code`, `started_at`, CPU and memory, `log` |
| `read` | `name`, `offset` (omit for what came since the last read), `wait_seconds` (at most 30 for new output), `until_exit` (wait for the process to end; `wait_seconds` is then at most 240, and 240 when omitted) | its output (stdout and stderr) and `next_offset`; the text leads with the process's state. Once the process has ended it also carries `files_note`, which says how its files are kept |
| `write` | `name`, `text` (at most 64 KiB), `close` | `next_offset`, where the answer starts |
| `stop` | `name`, `grace_seconds` (SIGTERM, then SIGKILL; default 5) | the process with its exit code |
| `status` | nothing | the workspace at a glance: `disk` (used of its size), `largest` (the largest folders and files, two levels below the workspace's root, each with its size), every process, and its previews |
| `offer_keep_running` | nothing | `offered` and `text`: the person sees a card asking whether to keep the workspace running while they are away (below), or `text` says why there is none |

- A server a process starts is reached from the shell on `localhost`: start `npm run dev` with `ready_port: 5173`, then `curl -s localhost:5173` with `core.code_shell`.
- A process started with `stdin: true` reads what `write` sends; a REPL turn is one `write` and one `read` with a few `wait_seconds`. Its input is a pipe, not a terminal, so start Python's prompt with `python3 -i`. Input is not echoed into the output.
- Output goes to `/scratch/.motet/processes/<name>.log`, capped at 1 MiB (the oldest half is dropped). Python programs run unbuffered, so their output arrives as they print.
- At most 8 run at once in a workspace. A running process holds nothing awake: the workspace is parked when the conversation goes quiet, as any other ([What persists](./workspaces.md#what-persists-and-for-how-long) says what happens to the process across a park).
- A command that ends by itself belongs in a process too when it may take more than 5 minutes, where a shell call is stopped. While several agents work in one workspace (an agent and the sub-agents it started together or in the background), so does one that may take more than 30 seconds: a workspace runs one shell command at a time, so the others' commands would wait for it, and a process holds nobody up. A timing run is the exception: it stays in the shell, where no other command runs beside it. Wait for the command with `read` and `until_exit: true`, again while its state is `running`, and check `exit_code`. A process's files are not kept or sent to the person by themselves: name them in a later shell call's `output_paths` (one under `/scratch/outputs` goes to the person). The agent is told all of this, and a sub-agent given `core.code_shell` gets `core.code_process` with it.
- A skill that keeps a server loaded says so in its `SKILL.md`: "start `serve.py` with `core.skill_process`, then call it from `core.skill_shell`".

## Showing a server: previews

A server running as a managed process in the conversation workspace can be shown to the person who owns the conversation. `core.code_preview` opens a preview of its port, which gets its own address, `https://p-<id>.<preview domain>/`, on a domain apart from Motet's:

| Action | Takes | Answers |
|---|---|---|
| `open` | `process` (the managed process's name) and `port` (a port it listens on) | the preview: `id`, `url`, `state` |
| `list` | nothing | the conversation's previews, open and recently ended |
| `link` | `preview_id`, `path` | a one-time address for the agent's own browser tool, valid two minutes |
| `close` | `preview_id` | the preview, ended |

- Start the server first with `ready_port`, bound to `0.0.0.0` or `localhost`: `open` is refused for a process that is not running, a port it does not listen on, or the workspace's own link port.
- Only the person who owns the conversation can open the address; an admin cannot. A turn that runs for someone else opens none.
- The person sees the chat's previews in Chat Explorer's **Workspace** view (the right rail, or **Workspace…** on the conversation's menu), with Open and Close. Opening the preview's address anywhere (a link in the chat, say) goes through Chat Explorer first, where the person is signed in, and lands on the preview with a cookie of its own; Motet's sign-in never reaches the preview's domain. The API is `GET /api/v1/previews?conversation_id=…`, `POST /api/v1/previews/{id}/open` (a one-time link, valid two minutes) and `POST /api/v1/previews/{id}/close`.
- The preview reaches the server as `localhost:<port>`, with the preview's own address in `X-Forwarded-Host`; HTTP and WebSockets both pass, so a dev server's hot reload works.
- The agent looks at its own preview with `link`: the address opens the preview once in the agent's browser tool, which then keeps the preview's cookie. It is never for the person, who opens the preview's own address.
- A preview ends when it is closed, its process stops, the workspace is reset, the conversation is deleted, or it is not used for a day. When the conversation goes quiet and its workspace is put to sleep, the preview's address shows an "asleep" page; **Wake it** wakes the workspace (the server comes back if the workspace kept its memory or the process was started with `restart: on_wake`; otherwise the preview ends). Nothing wakes it on its own. Skill workspaces open no previews.

## Resetting a workspace

A kept workspace collects state, so a bad file or a broken install stays for the rest of the conversation. `reset: true` on either shell discards that workspace (its seat, its volume and every file under `/scratch`, packages and running programs) and then runs the command in a new, empty one. The person can do the same in Chat Explorer: the right rail's **Workspace** view (or **Workspace…** on a conversation's menu) lists the chat's workspaces (the agent's own and each skill's), each with the disk it used out of its size, "Parks when idle" or the day it is deleted if unused, its running programs, and a Reset button. The API is `GET /api/v1/workspaces/conversations/{conversation_id}` and `POST /api/v1/workspaces/conversations/{conversation_id}/reset` with `bundle_id` and `skill_name` (both empty for the conversation's own workspace); both answer 404 for a conversation that is not the caller's. A reset never touches artifacts.

## Keeping a workspace running

A managed process pauses with its workspace when the organization goes idle (about 30 minutes after its last command). The conversation's owner can keep one of the chat's workspaces running instead, while a program runs in it: **Keep running** in the Workspace view, for 1 hour, 4 hours, 8 hours or until it finishes, each held to the organization's cap (8 hours unless its admin sets another, at most 24). The view then reads "Kept running until 4:30 PM", with **Stop**. Only that workspace stays up; the organization's other seats are put away as usual. It ends at its time, when no program runs in it any more (its last call said so), when its person or an admin stops it, or when the workspace is reset; the workspace is then put away like any other, its programs kept with it. When it ends, the chat shows one line on the person's return ("Your job finished at 3:12 PM.").

The agent never keeps a workspace running itself. When a job it started should go on while the person is away, it calls `core.code_process` (or `core.skill_process`) with `action: "offer_keep_running"`, which shows the person a card in the thread with the same choices and one line on cost; the person's click keeps it running. With the organization's setting off, or nothing running, the tool answers in words and shows no card.

The API is `POST /api/v1/workspaces/conversations/{conversation_id}/keep-awake` with `bundle_id` and `skill_name` (both empty for the conversation's own workspace) and a `choice` (`1h`, `4h`, `8h`, `until_finished`) or `duration_seconds` within the cap; `GET` on the same path lists the chat's workspaces kept running with the organization's setting, and how each workspace's last keep-awake ended (`ended`: `kind` is `finished`, `time_chosen`, `cap_reached`, `stopped_by_person`, `stopped_by_admin`, `organization` or `stopped`, with `ended_at`; kept for a week, or until the workspace is kept running again), and `DELETE` (with `bundle_id` and `skill_name` as query parameters) stops one. Only the conversation's owner may call them: 404 otherwise. A start answers 409 when no program runs in the workspace, 403 when the organization has it off, and 400 for a duration past the cap. Each start and stop writes an Audit row (`workspace.keep_awake_started`, `workspace.keep_awake_stopped`), and nothing changes when it cannot be written (503). The organization's admin turns it off or sets the cap with `PUT /api/v1/tenants/{tenant_id}/keep-awake` (`motet tenants keep-awake <tenant> --on|--off [--cap-hours N]`).

## A person's own workspace

A person working on one project over many conversations can keep a workspace of their own: a repository cloned, packages installed and a build cached carry over from one chat to the next. They make one in Chat Explorer's **Workspace** view (**New workspace…**: a name, a size, and the days it is kept unused, 90 by default) or with `POST /api/v1/workspaces/own`, and attach it to a chat (**Attach**, or `PUT /api/v1/workspaces/conversations/{conversation_id}/attachment` with `workspace_id`). From the next call, `core.code_shell` and the code file, process and preview tools in that chat run there instead of in the chat's own workspace; skill workspaces stay the chat's. **Use for my new chats** attaches it to each new chat.

- **Only the person attaches it.** The agent never names a workspace, and nothing a tool returns changes which one a chat works in. Each call checks the workspace is the calling person's.
- **Nobody else reaches it.** `GET /api/v1/workspaces/own` lists the caller's own; another person's, an admin's included, answers 404.
- **Only its owner resets it.** `reset: true` on a call that runs in it is refused; the person resets it in the Workspace view or with `POST /api/v1/workspaces/own/{workspace_id}/reset`.
- **It goes when its owner says.** `DELETE /api/v1/workspaces/own/{workspace_id}` deletes it, files included, and detaches it from every chat; deleting a chat only detaches it. Unused for its days (any call or attach resets the clock), it is deleted the same way. The organization's tenant admin sets the most days (`PUT /api/v1/tenants/{tenant_id}/workspace-retire-max`; 365 by default).
- **It counts.** Its disk counts in the organization's workspace storage, so making one is refused while that is full, and its volume is metered while it is parked.

## Files in and out

Artifacts are how data crosses into and out of a workspace ([Artifacts](./artifacts-and-multimodal-context.md)):

- **In**: `input_artifacts` on `core.code_shell` or `core.skill_shell`. Each is read from the artifact store under the caller's identity and written to its `/scratch` path before the command runs. An artifact the caller cannot see fails the call before anything runs.
- **To the user**: `/scratch/outputs`. The folder exists before every call, and after a successful command each file the command wrote there is read back, stored as a tool artifact of the user and sent with the reply (the tool result's `media`, which the turn's `end` frame carries): an image as an image, anything else as a file named by its path in the folder. A file written there again later in the turn is sent once, as its latest version.
- **Kept**: `output_paths`. After a successful command each named file is read back over the link and stored as a tool artifact of the user, with the conversation, command and source artifact ids (and, from a skill, the skill and bundle) in its metadata. It is listed in the person's files but not sent with the reply. The result lists the new artifact ids of both.
- **Not out**: anything else a call wrote. In a kept workspace it stays in `/scratch` for later calls and goes with the workspace at retire; a fresh workspace discards it with the call. A successful call's result names those files under `unkept_files` (newest first, at most 20; `unkept_files_truncated` when there were more) with an `unkept_note` saying to copy one into `/scratch/outputs`, so the model knows which files the user cannot open. Hidden names (tool caches under the home, which is `/scratch`), `node_modules`, `__pycache__`, `site-packages` and the files the call placed are left out.

A file is never addressed by a host path. Paths in parameters are under `/scratch`, relative or absolute, and a path that escapes it is refused.

## On a Firecracker host and on a Docker host

| | Firecracker host | Docker host |
|---|---|---|
| The seat | A microVM restored with its volume; each call runs under bubblewrap in the workspace image's root with `/scratch` bound in | A container from the workspace's image on the workspaces bridge, with a named volume at `/scratch` |
| Parked | Terminated, with only the volume held | `docker stop` |
| Woken | Restored from the stack's golden with the volume | `docker start`; re-minted when the pinned image changed, the volume kept |
| What a call reaches | DNS and the public internet; not the platform API, Valkey, the host agent, the instance metadata service or any other seat | The workspaces bridge, which carries no platform service |

The same record, the same link and the same tools serve both. A bundle does not know which it is on.

## Routes for admins and operators

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/workspaces/keep-awake` | The organization's workspaces kept running: whose (with `principals`, their names), which conversation, since and until when (`tenant_id`; its tenant admin or a platform admin; Manage's Seats page shows them). `DELETE /api/v1/workspaces/keep-awake/{seat_id}` stops one |
| `GET` | `/api/v1/workspaces` | For an organization's admin: its workspace seats, with how long each has been idle, the disk each used at its last call (`used_bytes` of `limit_bytes`), `last_call_at` and `retires_at` |
| `GET` | `/api/v1/exec/image-stacks` | The image stacks and their pins |

`motet workers skill-workspaces` prints the first; Manage shows it as **Workspaces**. Its **Accounts** column names the Lockbox entries a workspace's code was given at its last call (`github`): that workspace acts as its person on those services, with the credential added by the workspace's proxy and never held by the code, and its network is open to the internet through that proxy. It shows names only, never who the person is. `MOTET_WORKSPACE_DEFAULT_IMAGE_STACK` (`python-minimal`) is the stack a skill workspace runs on when its bundle names none; the conversation workspace always runs on `code`. Settings are in the [Configuration reference](./configuration-reference.md#tool-configuration).
