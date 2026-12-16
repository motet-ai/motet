# MCP servers: reference

Every setting, rule and route for the MCP servers an organization's admin adds: at a URL, from an image, from a package, or from the gallery. The steps are in [Add an MCP server](./add-an-mcp-server.md), and what happens when a server changes is in [When a server's tools change](./when-a-servers-tools-change.md). Publishing a server for a whole stack as an `mcp` bundle is in [Package an MCP server as a bundle](./mcp-integration.md), and that bundle's settings are [below](#a-server-bundles-serveryaml).

What an admin reviews becomes a remote `mcp` bundle the organization publishes for itself. Its tools are `mcp.<server_id>.<tool>`.

## Ids and limits

| | Rule |
|---|---|
| Server id | Lowercase letters, digits and `_` (`example`, `example_crm`). Not an id the platform's own servers use, and not the name of a Lockbox service (`github`, `google_workspace`) |
| Servers per organization | 20 of its own, remote and from an image together |
| Package builds | An organization starts at most 20 a day |
| Image size | 2 GiB at most, built for the stack's platform |

## The address of a remote server

- The URL must be `https`, carry no credentials or fragment, and resolve only to public addresses. The platform does not follow redirects.
- A query is the server's own settings and is kept as given (`https://mcp.supabase.com/mcp?read_only=true&project_ref=...`).
- A query parameter named like a credential (`key`, `api_key`, `token`, `secret`, `password`, `auth`, `signature`, …) is refused. The URL is shown in Manage and the audit record, so a server that takes a key signs in with one instead.
- A local stack also accepts a server at `http://host.docker.internal:8080/mcp`: local compose sets `MOTET_MCP_REMOTE_ALLOW_PRIVATE=true`, which a hosted stack refuses.

## Sign-in

`POST /api/v1/mcp/tenant-servers/probe` answers one of three:

| `auth` | Meaning |
|---|---|
| none | The server needs no sign-in; the answer lists its tools |
| `key` | One key for the organization, stored when the server is turned on |
| `oauth` | Each person signs in. The answer names the server's authorization server, the scopes it asks for, and the client the platform would sign in with |

The client is one of:

| Client | Meaning |
|---|---|
| `metadata_document` | This stack's own client metadata document |
| `dynamic` | A client the platform registers for you |
| `manual` | One you register with the provider yourself, with the redirect URI `https://<your stack>/api/v1/oauth/callback` |

An OAuth server always runs one instance per person, each with that person's own sign-in. An agent that needs a person's sign-in hands them the link.

**Connecting an account.** `motet lockbox connect <id>` opens the provider's sign-in. A page does it with a popup: `POST /api/v1/oauth/example/popup-ticket` with the hash of a verifier the page keeps, then `GET /api/v1/oauth/example/initiate?ticket=...` in the popup, which asks the page for the verifier.

A member connects from Chat Explorer's account menu, **Lockbox**; from Manage's **Credentials › Your lockbox**; or from the card a chat shows when a call needs it. `GET /api/v1/lockbox/entries` and `motet lockbox list` list what they can connect. Manage counts the people connected to each OAuth server, without names.

## Who shares an instance, and how long it lives

| Setting | Values | CLI |
|---|---|---|
| `visibility` | `tenant`: one instance for the organization (the default). `project`: one per project. `user`: one per person in a project | `--scope organization\|project\|person` |
| `lifecycle_duration` | `idle_timeout`: shared, released when idle (the default). `conversation`: one per conversation, released as the conversation goes idle | `--per-conversation` |

In Manage they are the two choices on **Turn on**. With one per conversation, each active conversation runs its own instance, and a server from an image runs each in a seat of its own. A gallery server is held to what its publisher allows: Playwright is one browser per person per conversation everywhere.

## The review

- A first review offers every tool that fits, each with no rule, so its calls run. A tool too large to offer is listed with the reason.
- Each tool has a `state`, `offered` or `off`, and a `rule`: none, or `approve` for calls that wait for approval.
- CLI: `add` and `review` show the review and ask before turning the server on. `--on`, `--off`, `--approve` and `--no-rule` change single tools; `--yes` skips the question.
- Turning the server on lists it again and refuses if a tool you reviewed is gone or its parameters changed. It then stores the key, publishes the version, installs it for the organization, and writes the rules you chose to the Tool policy page.
- Agents are offered only the tools turned on, with the description reviewed.

## A server from an image

In Manage, **Add MCP server › From an image**; from a terminal, `motet mcp server add <id> --image <name@sha256:...> --command <program>`; through the API, the tenant-servers routes with `"kind": "image"`. The server runs in a seat of its own, with the public internet and nothing else of the platform.

```bash
motet mcp server add crm --image ghcr.io/acme/crm-mcp@sha256:<digest> --command crm-mcp \
  --arg --read-only --env REGION=eu --key-env CRM_TOKEN --key-stdin --size small
```

| | |
|---|---|
| The image | Named by digest, never by tag alone, on a registry this stack pulls from: by default `docker.io`, `ghcr.io`, `quay.io` and `public.ecr.aws`. It is copied into the stack |
| The program | The command its seat runs, with its arguments and plain environment values. The image's own entrypoint is not run |
| Its key | A secret is the server's key. Name the variable it goes in (`key_env`); it is stored in the vault and given to the server when it starts |
| Its signature | Recorded when the image has one. Name its signer (`image.signed_by`: the certificate identity and OIDC issuer) to require that signature. A signer named that does not verify refuses the server |
| Its seat | `small`, `medium` or `large` (`--size`, `image.size_class`), up to the largest class the organization's plan allows; a larger one is refused. The listing names the classes it may choose (`size_classes`, `plan_max_size_class`). A gallery install is held to the same plan |
| Review | Publishes a draft version: the image is copied, checked and run once in a seat of its own to list its tools. That takes a minute or more. A draft is never installed; turning the server on publishes the reviewed version and deletes the draft |

## A server bundle's `server.yaml`

The settings of an `mcp` bundle's `server.yaml` ([Package an MCP server as a bundle](./mcp-integration.md) has the steps).

| Scenario | Transport | Key settings |
|---|---|---|
| A process the server's seat starts and talks to over stdio | `stdio` | `exec_image`, `command`, `args` |
| An HTTP server the server's seat starts | `http` | `exec_image`, `command`, `start_server: true`, `base_url`, `port` |

- `transport`: `stdio`, `http`, or `streamable-http` (the MCP spec's name for `http`)
- `exec_image`, `command`, `args`, `env`: the image and the process it runs. `env` values may use `${VAR}`.
- `start_server`, `base_url`, `port`, `streamable_http_sse`: HTTP transport. An HTTP server runs in its own seat, so `start_server` is `true` and `base_url` is on the seat's loopback with a port (`http://127.0.0.1:3301/mcp`); lint and publish refuse anything else. A server that runs somewhere else is a remote server (`transport: remote`)
- `instance_timeout`: the seconds an instance may sit unused before the platform ends its seat (default 3600); one per conversation left at that default ends after 10 minutes, which is what the operator's `playwright` uses.
- `call_timeout_seconds`: how long a worker waits for one tool call (default 60; the operator's `playwright` sets 120 and `google_workspace` 90)
- `auth`: the credentials the server needs and where they go; see [The `auth` block](#the-auth-block)
- `presentation`: `default` plus per-tool `tools.<name>` overrides for how a tool's result is shown to the model; see [Tools reference](./tool-ecosystem.md)

Every server runs in its own MCP server seat, one per instance: a microVM on Firecracker, and on local compose a container of the server's pinned image that the platform starts. No setting changes that.

### Isolation and sharing fields

These fields define logical routing and sharing behavior:

- `state_model`: `stateless` or `stateful`
- `credential_scope`: `project`, `tenant`, `user`, `global`
- `visibility`: who can share an instance key (`project`, `tenant`, `user`, `global`)
- `lifecycle_duration`: `permanent`, `idle_timeout`, `conversation`, `task`, or `session`
- `instances`: `0`, or omit / `1`: one identity-keyed instance per caller identity, started by the first call (nothing starts before a call, so the two values behave the same). This is not a replica pool.
- `x-seat`: `size_class` (the server seat's size) and `warm` (default `true`): on the Firecracker backend a server's seat hibernates with the server running and is re-attached on the next wake, stdio and HTTP alike; `warm: false` stops it instead, for a server that keeps state an upstream would not accept after a pause.

Combinations that fit common cases:

- Shared service for all users in one project:
  - `visibility: project`, `lifecycle_duration: permanent`
- Per-tenant separation:
  - `visibility: tenant`, `lifecycle_duration: permanent`
- Per-user OAuth-style separation (required for `auth.type: oauth2`):
  - `credential_scope: user`, `visibility: user`, `lifecycle_duration: idle_timeout`
- Short-lived task-specific state:
  - `visibility: user` or `tenant`, `lifecycle_duration: task`

### A stdio server

The operator's Playwright server, trimmed:

```yaml
# server.yaml
transport: "stdio"
exec_image: "motet-playwright-mcp:local"
command: "/usr/local/bin/start-playwright-mcp.sh"
args: []
env:
  PLAYWRIGHT_BROWSERS_PATH: "/ms-playwright"
  PLAYWRIGHT_HEADLESS: "true"
call_timeout_seconds: 120     # cold-start Chromium plus a page load
x-seat:
  size_class: "large"

state_model: "stateful"
credential_scope: "project"
visibility: "user"
lifecycle_duration: "conversation"   # one browser per chat
```

### An HTTP server, started in the server's seat

```yaml
# server.yaml
transport: "http"
start_server: true
exec_image: "motet-everything-http-test-mcp:local"
command: "mcp-server-everything"
args:
  - "streamableHttp"
env:
  PORT: "3301"
base_url: "http://127.0.0.1:3301/mcp"
port: 3301
streamable_http_sse: true

state_model: "stateless"
credential_scope: "project"
visibility: "project"
lifecycle_duration: "permanent"
instances: 0
```

- The server listens on its seat's own loopback, so each instance has the port to itself and nothing is published on the host.
- The seat waits for the server to listen before it answers the first call (`MOTET_MCP_SERVER_HTTP_LISTEN_TIMEOUT`, 60 seconds).

## The `auth` block

A server that needs credentials has an `auth` block in its `server.yaml` ([Credentials for an MCP server](./mcp-oauth-credentials.md) has an example). `auth.type` decides which vault keys the server reads:

- `entry` with `from: person` names the lockbox entry each caller gives. The operator's GitHub server has `entry: github`, `from: person`: it acts as each person with the token they saved in their lockbox (`motet lockbox add github`), reads no vault key at all, and so two people never share a GitHub identity and installing it asks an organization for no key. `type` is `api_key` for an entry that is a token and `oauth2` for one that is a sign-in; it needs `visibility: user`.
- `entry` with `from: organization` names the organization's own entry: a token of an account the organization owns (a bot or team account) that a tenant admin saves in the organization's lockbox (`motet lockbox org add <entry>`). The server runs one instance per project (`visibility: project`) and acts as that account for everyone who calls it there. Installing it switches it on in the installing admin's project; an admin switches it on or off in each other project in the organization's lockbox, and a later version that changes whose entry it reads waits for the admin. It reads no vault key of its own. A server that can do either says `from: [person, organization]` (visibility `user` or `project`), and the installing admin's choice of instance scope decides: one instance per user acts as each person, one per project as the organization.
- `credential_keys`, when set, names the vault keys a server reads, in order.
- An `oauth2` server names the entry its callers sign in with (`entry` with `from: person`) and reads the calling user's sign-in for it (`oauth:tokens:{entry}`, at [the user's key](./lockbox.md#where-entries-are-stored)); the platform's OAuth client for the sign-in is `oauth:client_credentials:{entry}`. It must have `visibility: user`. Lint refuses any other visibility, an `oauth2` block that names no entry, and one that defines a provider, an address or a scope of its own.
- Otherwise an `api_key` server reads the key `vault_credential_key` names (`{server_id}_api_key` when it names none).

## A server from a package

In Manage, **Add MCP server › From a package**; from a terminal, `motet mcp server add <id> --pypi NAME==VERSION` or `--npm NAME@VERSION`; through the API, `"kind": "image"` with `image.package` (`registry`, `name`, `version`, `bin`) in place of `image.ref` and `image.command`. It runs exactly as a server from an image does: in a seat of its own, with its arguments, plain environment, key and seat size.

| | |
|---|---|
| The version | One exact version of a package on PyPI's or npm's public registry |
| The build | Review builds it. The version and its dependencies are resolved with their hashes and installed into `/opt/mcp` with none of the package's own code running (PyPI wheels only; npm install scripts off), on Python 3.14 or Node 22 |
| The audit | Its dependencies are audited against OSV before the build is used. A vulnerability with a fixed version and HIGH or CRITICAL severity refuses the server; others are listed with it. The audit runs again every day, and Manage's Packages tab shows the latest |
| The program | The package's executable (a PyPI console script, an npm `bin`): its only one, or the one named after the package. A package with several names the one to run with `--bin` (in Manage, **Its executable**); a review that cannot tell says which it has |
| Reuse | A build is kept. Turning the server on after its review, or reviewing it again without changing the package or version, reuses the build |

## A server from the MCP Registry

A server's `server.json` fills in an image or a package. In Manage, **Import a server.json** in the drawer. From a terminal, `motet mcp server import server.json` lists the ways to add it, and `--choice <n>` adds one:

- an image, with its tag resolved to its digest and the image's own program as the default;
- an npm or PyPI package, as a server built from that package.

What the file leaves to you, such as a required argument with no default, is listed before you add it. In the drawer, **Resolve** turns an image named by tag into the digest it names now.

## The gallery

The gallery is the servers an organization may install from their publishers, the operator's first. You install the publisher's version as it is, with your own review. To run a server differently (another image, other arguments), add your own server instead.

```bash
motet mcp gallery add weather --scope person --per-conversation
motet mcp gallery add github --key-stdin
```

A server that signs in with the organization's own key asks for it at install: **Your organization's key** in the drawer, `--key` or `--key-stdin`, or `key` through the API. Every call of its tools signs in with that key. For GitHub it is a fine-grained personal access token or a GitHub App token with the access your agents need. The key is stored in the organization's vault, kept when you review the server again without one, and deleted when you remove the server.

## When tools change

| | |
|---|---|
| How a change is seen | A running server announces it with MCP's `notifications/tools/list_changed`, and the organization's workers list it again. A server that changes without announcing it is listed the next time it starts |
| Where it is reported | `GET /api/v1/mcp/tenant-servers` and the gallery listing carry what changed (`changes`) and the setting (`trust_changes`) |
| The setting | **Trust this server to change its tools** in the review drawer, for your own servers and for gallery servers. `--trust-changes` / `--no-trust-changes` on `motet mcp server add`, `motet mcp server review` and `motet mcp gallery add`. `trust_changes` on both `PUT` routes; kept when omitted |
| A trusted server's new tool | Offered at once. The tool search finds it by name and by what it does, and no longer finds a tool the server removed |
| One instance per person | Trusted the same way, for each person separately. A person's agent is offered what that person's own connection lists, with its descriptions and parameters. A tool only their connection lists is found, shown and callable for them and for nobody else |
| Changing the setting | The server keeps running. Its next call is held to the new rule, and so is any other change to its review: a tool turned off, a changed tool accepted |
| Questions | **Let this server ask people questions** in the review; `--no-questions` on `review` |

## Routes

Every route here needs the organization's admin.

| Method | Path | What it does |
|---|---|---|
| POST | `/api/v1/mcp/tenant-servers/probe` | Check a URL: `{"url": "https://mcp.example.com/mcp"}`. Answers how the server signs in |
| POST | `/api/v1/mcp/tenant-servers/review-listing` | List every tool as the server describes it: `{"server_id": "example", "url": "...", "auth": "key", "key": "..."}`. The key is not stored by this call |
| GET | `/api/v1/mcp/tenant-servers` | The organization's own servers, with what changed (`changes`) and the seat classes it may choose |
| GET | `/api/v1/mcp/tenant-servers/{server_id}` | One of the organization's own servers |
| POST | `/api/v1/mcp/tenant-servers/resolve-image` | Resolve an image to its digest and the program it declares |
| POST | `/api/v1/mcp/tenant-servers/import` | Read an MCP Registry `server.json` into the ways to add its server |
| PUT | `/api/v1/mcp/tenant-servers/{server_id}` | Turn a server on: the URL or image, `auth`, the key, `visibility`, `lifecycle_duration`, `trust_changes`, and every listed tool with its `state` and `rule`. An OAuth server sends `"auth": "oauth"` and no key |
| POST | `/api/v1/mcp/tenant-servers/{server_id}/sign-in` | Set up an OAuth server's sign-in: `{"url": "..."}`, with `client_id` (and `client_secret`, if it has one) for a `manual` client. `scopes` replaces the server's own list |
| POST | `/api/v1/mcp/tenant-servers/{server_id}/key` | Replace the key. Running instances restart with the new one |
| DELETE | `/api/v1/mcp/tenant-servers/{server_id}` | Remove the server, its key and the rules its review made. For an OAuth server, also its sign-in and every member's connection, revoked at the provider when it can be |
| GET | `/api/v1/mcp/gallery` | The servers the organization may install |
| PUT | `/api/v1/mcp/gallery/{server_id}` | Install or review: the version, every tool with its `state` and `rule`, and optionally `visibility`, `lifecycle_duration`, `key` and `trust_changes` |
| DELETE | `/api/v1/mcp/gallery/{server_id}` | Remove the install, the rules its review made and the organization's key for it |

The state of a running server, and restarting or disabling one, are in the [Admin API reference](./admin-api-reference.md).

## Commands

| Command | What it does |
|---|---|
| `motet mcp server check <url>` | Check a URL; `--json` prints the answer, with `oauth.scopes` for an OAuth server |
| `motet mcp server add <id>` | Add a server: `--url`, or `--image` with `--command`, or `--pypi` / `--npm`. `--key-stdin`, `--client-id`, `--client-secret`, `--arg`, `--env`, `--key-env`, `--size`, `--bin`, `--scope`, `--per-conversation` |
| `motet mcp server import server.json` | List the ways to add a server from the MCP Registry; `--choice <n>` adds one |
| `motet mcp server review <id>` | List a server's tools again and change the review |
| `motet mcp server list` | The organization's own servers |
| `motet mcp server remove <id> --yes` | Remove a server |
| `motet mcp gallery list` | The gallery |
| `motet mcp gallery add <id>` | Install a gallery server, or review it again |
| `motet mcp gallery remove <id> --yes` | Remove a gallery install |
| `motet lockbox connect <id>`, `motet lockbox list` | Connect your own account; list what you can connect |
