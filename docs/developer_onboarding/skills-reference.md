# Skills reference

The reference for a skills bundle beyond its `SKILL.md` text: importing skills, the image a skill's scripts run on, what they may reach, and the credentials they are given. [Write a skill](./write-a-skill.md) is the place to start.

## A skill's commands: `SKILL.md`

A skill is its `SKILL.md`, its scripts and its bundle's `config/exec.yaml`, as in the public Agent Skills format. `SKILL.md` is the only place a skill describes its commands: the model reads them on activation and runs them with `core.skill_shell`. A skill registers no tools of its own.

**Importing skills from elsewhere.** Skills published as Agent Skills folders in a git repository or a zip archive become a skills bundle with `motet bundle init my-skills --type skills --from https://github.com/org/skills#skills/pdf` (a folder of the repository; without `#PATH`, every skill in it), `--from skills.zip` or `--from ./folder`. Each folder is copied unchanged under its `SKILL.md` name; the command writes the manifest, `config/exec.yaml` (the `code` stack, and `network: none` unless you pass `--network open` or `--network hosts:api.example.com`) and `config/source.yaml` (the repository, path and commit, or the archive's hash), and prints each skill's license, the programs it needs and its scripts' packages. A folder it cannot import is skipped with the reason. Then `motet bundle check` and publish as for any bundle.

**Skills that read each other.** A skill may read another skill of the same bundle by relative path, as published skill sets do ("Read `../gws-shared/SKILL.md` for auth"). The workspace places every skill a skill links to (Markdown links and backticked paths that start `../`) in its own folder beside it, so the path works as written; activation names those skills and loads none of their instructions. `motet bundle lint` warns on a link that leaves the bundle or names no skill, and on an instruction to generate skills (`generate-skills`).

**Programs a skill needs.** A skill names the programs it runs in its frontmatter, as `metadata: {requires-bins: "gws git"}` (a string, as the Agent Skills format's metadata values are) or as published sets write it, `metadata.openclaw.requires.bins: [gws]`. Publish refuses a skill whose bundle's image stack does not carry one of them, naming the program and the stack. Nested `metadata` like that is a lint warning, not an error, so a published set imports as it is.

**A command-line tool's skills: keep them few.** A CLI documents itself (`gws schema drive.files.list`, `gh help`), so the right skill set for one is short: one skill that says when to use the CLI, how the person connects, the global flags and safety rules, and how to ask the CLI for detail, with worked examples (recipes, personas) as its resources rather than skills of their own. Per-command skills that restate the CLI's help crowd the catalog: past 40 skills in a turn (`MOTET_SKILL_CATALOG_MAX_LISTED`) the catalog becomes one line and every lookup a search. Where an MCP server covers a service, it stays the surface for the calls it covers.

A bundle that wants a typed tool for one script writes a `@motet.tool` that calls `core.skill_shell` with a fixed command, the way the [`convert_to_text` command](./workspace-tools-reference.md#coreskill_shell) calls it. The script still runs in the skill workspace, and the tool keeps its typed parameters. The example bundle `skills-demo` carries a script skill ([Example bundles](./example-bundles.md#skills-demo--agent-skills)).

## Image stacks

An **image stack** is a base image the platform knows by name. Four are built in:

- `python-minimal`: Python 3.14, no `uv`.
- `code`: Python 3.14 with `uv` and pip, Node and npm (with `pptxgenjs` and `docx` on `NODE_PATH`), git, the GitHub CLI (`gh`), the Google Workspace CLI (`gws`), jq, build essentials, LibreOffice, Poppler and pandoc. Office skills that write decks and documents in JavaScript build on it.
- `python-office`: LibreOffice, python-docx, openpyxl, pypdf and `uv`.
- `python-browser`: Playwright with Chromium.

An operator registers more. A skill that runs `uv run` (a script with inline PEP 723 dependencies) uses `code` (the default for such a bundle) or `python-office`. A bundle picks one in `config/exec.yaml`:

```yaml
# config/exec.yaml
base_image_stack: python-office
requirements_path: requirements-skills.txt
```

A skill that calls a service names it in `network`, which the installing organization's admin approves:

```yaml
# config/exec.yaml
base_image_stack: code
network:
  hosts: [api.deepl.com]
```

Without `network`, another organization's install of the bundle reaches no network and your own organization's reaches the internet. A skill whose scripts run `uv run` with inline dependencies lists `pypi.org` and `files.pythonhosted.org`.

A skill that calls such a service with the installing organization's key declares a **credential**. A skill's scripts get no key in their environment: the workspace's proxy adds it on the way to the service (for a secret that cannot be a header, see delivering a secret into the sandbox, below). Declare the key as a secret of the bundle, which the organization's admin sets on the bundle, and name the one host it goes to and the header that carries it:

```yaml
# manifest.yaml (excerpt)
secrets:
  - name: deepl
    description: The organization's DeepL API key
    required: true
```

```yaml
# config/exec.yaml
base_image_stack: code
network:
  hosts: [api.deepl.com]
credentials:
  - name: deepl
    host: api.deepl.com
    header: Authorization
    scheme: DeepL-Auth-Key
```

The script sends plain HTTP to `$MOTET_UPSTREAM_DEEPL` (`http://127.0.0.1:18080/deepl`). A request to `$MOTET_UPSTREAM_DEEPL/v2/translate` goes to `https://api.deepl.com/v2/translate` with `Authorization: DeepL-Auth-Key <the key>`:

```python
import json
import os
import urllib.request

request = urllib.request.Request(
    os.environ["MOTET_UPSTREAM_DEEPL"] + "/v2/translate",
    data=json.dumps({"text": ["Hello"], "target_lang": "DE"}).encode(),
    headers={"Content-Type": "application/json"},
)
print(json.load(urllib.request.urlopen(request))["translations"][0]["text"])
```

The key is never in the script's environment, its output or the tool call, and the proxy sends it to that host only. Lint refuses a credential whose name is not a declared secret or whose host is not in `network`. The admin approves the credentials on the install screen with the rest, and a later version that adds or changes one waits for the admin. A key the admin has not set answers `403` with the cause, listed under `network_refused`.

A skill that acts as the person who is talking to the agent, at a service they connected in their Lockbox, names that person's **entry** instead of a secret of the bundle:

```yaml
# config/exec.yaml
base_image_stack: code
network:
  hosts: [pypi.org]        # the skill's own hosts; the list may be empty
credentials:
  - name: github
    entry: github          # the service, by its Lockbox id
    from: person           # each person's own entry
    access: read           # read, or write (the default)
    description: Your GitHub account, to read pull requests
```

You write `name`, `entry`, `from`, `access`, `description` and, for a service people sign in to, `scopes_needed` (a list of the scopes the person's sign-in must hold). The service supplies the rest: its hosts, which are added to the skill's `network`, and the header each one takes, so lint refuses `host`, `header`, `scheme`, `hosts` and `rules` on such a credential. It needs no `secrets:` line, since the value is each person's and no admin sets it. `entry` is a service the platform can send an entry to from a workspace (`github`, `google_workspace`), `network` must be a host list, and an entry is named by one credential. `motet bundle lint` checks all of it.

Each person allows the bundle to use their entry once, in their Lockbox, at the level you declared or read only. From then on the workspace's proxy adds their credential to the skill's requests for the service's hosts, in every conversation of theirs: `gh pr list` in a skill's command runs as the person who is talking to the agent. Your scripts never see the value. A program that insists on a token in its environment finds a placeholder there (`GH_TOKEN` for `github`, `GOOGLE_WORKSPACE_CLI_TOKEN` for `google_workspace`), which the proxy replaces. With `google_workspace`, `read` admits `GET` and `HEAD` requests to Google's APIs, and only a request that sends the placeholder as its bearer token carries the person's sign-in. Activating the skill tells the agent whether each such account is ready for the person it is working for. When one is not and the task needs it, the agent asks, and the person gets a card in the chat: connect the service, or allow your bundle, with your publisher name, the hosts and the level shown. A command run before that gets the proxy's refusal naming the credential, and its result tells the agent to ask. In a scheduled run the skill uses a person's entry only when that person allowed that schedule to.

With `scopes_needed`, a skill can use the person's sign-in once it holds every scope you list, by its exact name. Until then nothing is sent for the skill, activation tells the agent which scopes are missing, and the person is offered a Reconnect that adds them and keeps what the sign-in already holds. List only scopes the service's sign-in offers: `motet bundle lint` warns about any other, because no person can grant it and the person's card can only say so. A service that takes a token, such as `github`, has no scopes, so lint refuses `scopes_needed` there.

Some secrets cannot be a header: a database password a client reads from its environment, or a service-account key file. For the bundle's own secret, and only for it, a credential may **deliver** it into the sandbox instead:

```yaml
# manifest.yaml (excerpt)
secrets:
  - name: db_password
    description: The reports database's password
  - name: gcp_sa
    description: The service account key the reports read BigQuery as
```

```yaml
# config/exec.yaml
base_image_stack: code
credentials:
  - name: db_password
    delivery: env                            # the value in one variable
    env: PGPASSWORD
  - name: gcp_sa
    delivery: file                           # the value in a file, its path in one variable
    path_env: GOOGLE_APPLICATION_CREDENTIALS
    description: The service account the reports read BigQuery as
```

Each command your skill runs gets the value: `PGPASSWORD` holds it, and `GOOGLE_APPLICATION_CREDENTIALS` holds the path of a file with it, kept in memory for that command. The file is removed when the command ends, and a managed process (`core.skill_process`) gets neither, since it outlives the command. Any exact copy of a delivered value in the command's output, its errors and the files it returns reaches the agent as `***`; a copy your script encodes or splits does not, so print nothing of it. Name a variable your clients read; one the workspace sets itself (`PATH`, `HOME`, the proxy and certificate variables, `NODE_OPTIONS`, `PYTHONPATH`, `LD_*`, `MOTET_*`) is refused. It needs no host list.

Your scripts receive this secret, so the install screen and the bundle's drawer say so beside a **sees the secret** flag, and `motet bundle lint` warns on each one. Use `host` and `header` whenever the service reads the secret from a header: then the scripts never hold it. A person's Lockbox entry is never delivered: lint refuses `delivery` on a credential that names an entry.

A skill that needs more than a `small` workspace asks for a size class, which the admin approves the same way:

```yaml
# config/exec.yaml
base_image_stack: code
x-seat:
  size_class: medium    # 1 GiB memory, 2 vCPUs, 5 GiB /scratch (large: 2 GiB, 2 vCPUs, 10 GiB)
```

`base_image_stack` names the stack; `runtime_capabilities` instead lists what the script needs and lets the platform choose a stack that declares them. With `requirements_path`, publish builds the bundle's exec image on that stack with those packages, pinned by digest, and the workspace runs that image. A stack with no pinned image is refused at call time, and `motet bundle lint` warns about it before. `GET /api/v1/exec/image-stacks` lists the stacks a platform knows and whether each is pinned. The keys of `config/exec.yaml` are in the [The bundle manifest, exec configuration and image](./bundle-manifest-and-image.md#exec-configuration).

## Packages

When the bundle's `config/exec.yaml` names `requirements_path`, publish builds those packages into the bundle's exec image, and the skill workspace runs that image. Nothing is installed when a call runs. A script with inline PEP 723 dependencies (a `# /// script` block) runs with `uv run`: publish resolves each block, audits its packages and puts their wheels in the exec image, and `uv run` installs from there with no network. A bundle with such scripts builds on `code` unless it names another stack with `uv`. Publish checks the block: one `script` block, valid TOML, each dependency a plain requirement (no URL, path or option), no `[tool.uv]` key that names a package source (`sources`, `index`, `index-url`, `extra-index-url`, `find-links`, `no-index`), and a `requires-python` that admits Python 3.14, the exec stacks' Python, or one of the Pythons publish installs (`MOTET_SKILL_SCRIPT_PYTHONS`, default 3.12 to 3.14).
