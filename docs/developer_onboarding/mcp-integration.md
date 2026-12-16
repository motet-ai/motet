# Package an MCP server as a bundle

For whoever runs a Motet stack: its operator, or a developer with a local stack. You will publish an MCP server as an `mcp` bundle, so organizations on the stack can install it, and check that its tools run. An organization's admin who wants a server for their own organization needs no bundle: see [Add an MCP server](./add-an-mcp-server.md).

It is done from a terminal, signed in as a platform admin (`motet-admin` on the local stack).

## What the bundle holds

An `mcp` bundle holds two files:

```text
weather/
├── manifest.yaml   # type: mcp; name is the server id
└── server.yaml     # the server's settings
```

`motet bundle init my_server --type mcp` scaffolds one. This is the weather server from the repository's test bundles:

```yaml
# manifest.yaml
format_version: "1"
type: mcp
namespace: "weather"
name: "weather"          # the server id: its tools are mcp.weather.<tool>
version: "0.1.0"
description: "Weather forecasts and current conditions (AccuWeather)"
```

```yaml
# server.yaml
transport: "stdio"
exec_image: "motet-weather-mcp:local"   # the image the server runs from; publish pins it by digest
command: "mcp-weather"
args: []
env:
  ACCUWEATHER_API_KEY: "${ACCUWEATHER_API_KEY}"
state_model: "stateless"
credential_scope: "project"
visibility: "project"
lifecycle_duration: "permanent"
instance_timeout: 3600
```

The server id is the bundle's name, and its tools are named `mcp.<server_id>.<tool_name>` in code and configuration: `mcp.playwright.browser_navigate`. Every setting of `server.yaml`, with a stdio and an HTTP example, is in the [MCP servers reference](./mcp-servers-reference.md#a-server-bundles-serveryaml).

## What lint and publish refuse

`motet bundle lint` and publish hold a server to these rules:

- The bundle's `name` is the server id: lowercase letters, digits and `_`, the namespace itself or the namespace followed by `_` and more (`sales` or `sales_crm` in namespace `sales`). `server.yaml` has no `service_id`.
- `server.yaml` names an `exec_image` and a `command`. The bundle names an image and never builds one, so `x-build` is refused.
- `bundle_publisher` and `bundle_version` are the platform's to set; `server.yaml` may not.
- A server with `auth.type: oauth2` must have `visibility: user`, names the Lockbox entry its callers sign in with (`entry`, with `from: person`), and defines no provider, address or scope of its own: those are the entry's template's ([Credentials for an MCP server](./mcp-oauth-credentials.md)).
- The platform's lint also validates every setting with the runtime's own model, so a server that lints is one the runtime runs.

## Publish it

```bash
motet deploy dir-deploy ./weather
```

This publishes the bundle into the platform's registry, and with no organizations named every organization gets it. Publish:

1. copies the image into the stack's build registry and pins `exec_image` to its digest, so a version always runs the same image;
2. runs the version's image once and stores its tool list with the version (a server that does not start, lists no tools or does not answer in time fails the publish);
3. installs it: the organization's workers register its tools from the stored list.

Changing `server.yaml` means publishing a new version. Publishing the same files again is the same version, which keeps its pin and its stored list.

## Check that it works

After publishing a server or a new version of one:

1. Confirm the version is installed for your organization: `motet deploy list --tenant-id <organization>`. The organization's running workers take an install change at once; nothing needs restarting.
2. Check each server's state (`running`, `not_started` until its first call, `failed` when its last start did not succeed, or `disabled`). A failed server's row in Manage and `last_error` say why:
   - `motet mcp list --tenant-id <organization>`
   - after a call, the server's seat log: `motet local logs --tenant acme --role mcp_server`
3. Check tool registration:
   - `motet tools list --json`
4. Execute a simple tool call:
   - `motet tools call --name "mcp.<server_id>.<tool_name>" --params '{"...":"..."}'`

## When it fails

### Publish fails while listing the server's tools

- Cause: the version's image did not start, listed no tools, or did not answer in time (`MOTET_MCP_PUBLISH_LIST_TIMEOUT_SECONDS`, 300).
- Fix:
  - run the image with its `command` yourself and check it speaks MCP on stdio (or on `base_url` for HTTP)
  - a server that will not start without a credential needs `auth.discovery_placeholder: true` (see [Credentials for an MCP server](./mcp-oauth-credentials.md))

### `Request ... timed out after <n> seconds`

- Cause: nothing answered the call within its timeout (`call_timeout_seconds`, default 60): startup failure, bad endpoint, auth or network issue. When the instance cannot be started at all (a missing credential, a server that will not start), the call fails at once with that error instead.
- Fix:
  - check the server's seat log (`motet local logs --tenant <organization> --role mcp_server`)
  - verify credentials/token setup (see [Credentials for an MCP server](./mcp-oauth-credentials.md))
  - raise `call_timeout_seconds` for a server whose calls are slow, and publish the new version
  - re-run with a simple tool and observe logs

## Add a server to the stack's own list

The servers a stack comes with are the operator's, published as `mcp` bundles from `config/operator_mcp_servers.yaml`. Its `services:` list is what the deploy, and `motet local up` on your machine, publish from: one `mcp` bundle per entry. An entry is a `server.yaml` plus its `service_id` (the bundle's name) and, optionally, an `x-build` recipe for building its image; neither goes into the published `server.yaml`. Who gets each server:

| Servers | Who gets them |
|---|---|
| `weather`, `everything_http_test`, `changing_tools_test` | Test servers: published and installed only for a stack's test organizations (`MOTET_OPERATOR_MCP_TEST_TENANTS`; `acme` locally). `changing_tools_test` changes its own tool list on request (`add_tool`, `remove_tool`, `change_shape`, `change_description`, `reset`), to try what a running server's changes do under the review rule and under trust; its `count_slowly` tool takes the seconds you give it and reports progress on the way, and `ask_environment` asks you a question in the middle of its call |
| Every other entry (`playwright`, `google_workspace`, `github`) | In every organization's gallery to install, installed for `operator` |

To add a server to your local stack the way the operator does, add an entry to that file, build or pull its image (each entry's comment has its `docker build` line), and run `motet local up` again. `local up` reports each server it published, and a server whose image the engine lacks is reported and skipped. A server for anyone else is an `mcp` bundle of its own.

## The limits

- Only the platform publishes an `mcp` bundle with an image. An organization adds its own server at a URL, from an image or from a package ([Add an MCP server](./add-an-mcp-server.md)).
- The bundle names an image and never builds one.
- A server's tools are listed once, when its version is published, and every worker reads that list. No setting of the package changes that: whether a running server's changes are followed is the choice of the organization that installs it ([When a server's tools change](./when-a-servers-tools-change.md)).
- Every server runs in a seat of its own, one per instance. No setting changes that, and `instances` is not a replica pool.

## Where to go next

- [MCP servers reference](./mcp-servers-reference.md#a-server-bundles-serveryaml): every `server.yaml` setting, and the stdio and HTTP examples
- [Credentials for an MCP server](./mcp-oauth-credentials.md): the `auth` block, and each person's own sign-in
- [How an MCP server runs](./how-an-mcp-server-runs.md): the seat, the link and what stops it
- [Add an MCP server](./add-an-mcp-server.md): connecting a server someone else hosts, with no bundle
- [When a server's tools change](./when-a-servers-tools-change.md): what an installed server's new tool list does
