# Credentials for an MCP server

For the builder whose MCP server calls an outside service: GitHub, Google Workspace, your own API. You declare whose credential the server uses, and Motet hands it to the server's process when it starts. Your server's code never touches the vault; it reads an environment variable.

## How the credential reaches the server

The worker that runs a tool call starts the server's instance. Before it does, it reads the `auth` block of the server's installed `server.yaml` and looks up what that block names. The worker sends those values, sealed, to the server's seat, which starts the server's process with them as environment variables. A per-user instance reads the calling user's credentials when it is started; a shared one reads its scope's, never a user's. The seat holds no vault key of its own.

```mermaid
sequenceDiagram
    participant Worker as Worker
    participant Vault as Vault (Valkey copy, Postgres record)
    participant Seat as MCP server seat
    participant MCP as MCP Server Process

    Worker->>Vault: look up oauth:tokens:google_workspace:{tenant}:{project}:{principal}
    Vault-->>Worker: {access_token, refresh_token, ...}
    Worker->>Seat: spawn with GOOGLE_BEARER_TOKEN=<access_token> (sealed)
    Seat->>MCP: launch with GOOGLE_BEARER_TOKEN=<access_token>
    Worker->>Seat: tool call on the stream link
    Seat->>MCP: MCP request
    MCP-->>Seat: MCP response
    Seat-->>Worker: tool result
```

## Declare it in `server.yaml`

A server that needs credentials has an `auth` block in its `server.yaml` (see the [MCP servers reference](./mcp-servers-reference.md#a-server-bundles-serveryaml)). The operator's Google Workspace server:

```yaml
# server.yaml (google_workspace)
transport: "stdio"
# ...transport config...
credential_scope: "user"
visibility: "user"          # required for auth.type oauth2: one instance per user

auth:
  type: "oauth2"
  entry: "google_workspace"                               # each caller's own Google sign-in, by its Lockbox id
  from: "person"
  env_var: "GOOGLE_BEARER_TOKEN"                          # env var injected into the server's process
  token_field: "access_token"                             # which field from the token dict to inject
  discovery_placeholder: true                             # the server will not start without a token
```

The sign-in itself is not the server's. Google's addresses and the scopes a sign-in asks for are in the service's template ([The Lockbox](./lockbox.md#a-services-template)). So a person can sign in to a service whether or not a server that uses it is installed, and a server that signs in names the entry and nothing else about it. Publish refuses a `server.yaml` whose `oauth2` block names no entry or defines a provider, an address or a scope of its own.

`entry` and `from` say whose credential the server uses:

| The server acts as | Write | Instances |
|---|---|---|
| Each person, with their own sign-in | `type: oauth2`, `entry`, `from: person` | One for each person (`visibility: user`) |
| Each person, with a token they saved | `type: api_key`, `entry`, `from: person` | One for each person (`visibility: user`) |
| An account the organization owns, such as a bot | `entry`, `from: organization` | One for each project (`visibility: project`) |
| Either, as the installing admin chooses | `from: [person, organization]` | `user` or `project` |
| A key of the organization's, by its vault key | `type: api_key`, `vault_credential_key` | As the server declares |

[The `auth` block](./mcp-servers-reference.md#the-auth-block) has each case in full.

The credential goes into `env_var`, from the value's `token_field`. A stdio server whose `env_var` is still unset after the vault read is not started, and the call fails at once saying why (the service is not connected for this user, or the vault refused the read). Servers without an `auth` block receive no credential injection.

`discovery_placeholder: true` puts a placeholder token in `env_var` when the server runs without a user: at publish, when its tool list is taken. Set it for a server that will not start without a token.

## Check what a server would get

```bash
motet vault mcp-env --server google_workspace
```

`mcp-env` prints one line for each variable the server's credentials fill: its name, `set` or `missing`, and which credential fills it. It prints no value, for any caller:

```text
GITHUB_PERSONAL_ACCESS_TOKEN  set      your token ending 4f2a, as ada-lovelace, every project
GOOGLE_ACCESS_TOKEN           set      your sign-in, as ada@example.com, this project's own
MOTET_REMOTE_MCP_CREDENTIAL   set      set by your organization
GITHUB_PERSONAL_ACCESS_TOKEN  missing  not allowed: your token ending 4f2a, every project (motet lockbox allow github github)
```

Your own lockbox entry is named with its scope, the account it acts as and, for a token, the four characters the lockbox keeps for it. A key your organization set and a platform credential are named only by whose they are. A missing variable says why: `not connected` (you have no sign-in the server can use in this project: `motet lockbox connect google_workspace`), `not allowed` (you have an entry and have not allowed this server to use it), `needs reconnecting` (the provider refused it), or `not set up by your organization` (the organization has stored no key for that variable). Asking is not a use: nothing is recorded and nothing is allowed by it. `--json` prints the same as data.

A server's tools are registered from the tool list stored with its installed version, whether or not anyone has connected it, so `motet tools list | grep google_workspace` shows them before the first login. Credentials matter when a call builds an instance: a user who has not connected gets an error saying so.

## Use a credential from your own code

A command or tool in a bundle does not read a person's sign-in or token: every `motet.vault` method raises `PermissionError` for one, whatever the manifest declares. To act as a person at a service, call an MCP server's tool. The server uses that person's entry, and only when the person has allowed it. A tools bundle whose own code needs the person's credential names the entry under `permissions.entries` and calls `motet.lockbox.use(entry)`, on the same terms. [Permissions, credentials and identity in a bundle](./sdk-permissions-and-credentials.md#credentials-and-secrets) has the methods and the manifest lines.

## When a token is not refreshed

A token is refreshed on use: a worker reads a user's credentials only for that user's own tool calls. When it starts a per-user `oauth2` instance and the token is expired or within five minutes of it, it refreshes the token first with its refresh token; a call to a running instance whose token is due starts the server again the same way. The one timer is for a workspace a person keeps awake, whose held sign-ins the platform renews before they expire.

A refresh the provider refuses is logged, the call reports the provider's answer, and the connection is listed as needing reconnecting on Manage's **Credentials** page. A person can also refresh as themselves, with `motet lockbox refresh <service>` or the **Refresh** action on that page; their next call starts the server with the new token. The organization's worker log records each refresh:

```bash
motet local logs --tenant acme --role worker
```

## The limits

- **A server that signs people in runs one instance for each person.** `oauth2` needs `visibility: user`; lint refuses any other.
- **A server defines no sign-in of its own.** It names a Lockbox entry; the provider, the addresses and the scopes are the service's.
- **A person's call never uses the organization's entry.** It uses their own, or asks them to connect one.
- **A server with no `auth` block is handed nothing.**

## Where to go next

- [The Lockbox](./lockbox.md): what a person connects, what an organization saves, and what an admin sees
- [Add an MCP server](./add-an-mcp-server.md): publish and install the server this page gives credentials to
- [MCP servers: reference](./mcp-servers-reference.md#sign-in): sign-in for a remote server added by its URL
- [Set up sign-in to Google and GitHub](./set-up-sign-in-services.md): for whoever runs the stack
