# The Lockbox

The Lockbox holds the accounts and tokens that agents and tools use: each person's own, and the organization's. This page is the reference for both, for the person connecting an account, the admin saving the organization's, and the builder who needs to know what a tool will find.

A person's lockbox is their own entries: the accounts they signed in to and the tokens they pasted, each with where it is used and what may use it, its value never returned. The vault is the raw store beneath it, an organization's and the platform's rows by id.

## A person's lockbox

A person connects a service from Chat Explorer: the **Connect** card a chat shows when a tool needs their account, or its **Lockbox** view. Manage's **Credentials** page has the same.

| Do | API | CLI |
|----|-----|-----|
| See the services your lockbox lists (ones you have, or that something installed asks for), the entry your project uses for each, and the others you can add | `GET /api/v1/lockbox/entries` | `motet lockbox list` |
| See one entry: its state, the account it acts as, its expiry, what uses it | `GET /api/v1/lockbox/entries/{entry}` | `motet lockbox show <entry>` |
| Sign in to a service | `POST /api/v1/oauth/{service}/initiate`, then the provider's page | `motet lockbox connect <service>` |
| Save a token you made at the provider | `PUT /api/v1/lockbox/entries/{entry}` | `motet lockbox add <entry>` (asks for the token, hidden; or reads it from standard input) |
| Let an MCP server use an entry in your project, or switch that off | `PUT /api/v1/lockbox/entries/{entry}/uses/mcp:{server}` | `motet lockbox allow <entry> <server>` (`--off`) |
| Remove an entry (a sign-in is revoked at its provider when it can be) | `DELETE /api/v1/lockbox/entries/{entry}` | `motet lockbox remove <entry>` |

Only a signed-in person calls these routes, as themselves: a service account, an API key or a header identity is answered 403. No route returns a value. An entry serves every project of the organization unless it is made for one project, whose own entry is used there in place of the other; a tool is allowed to use an entry one project at a time. A sign-in made from a project that already has its own replaces that one.

A service that takes a token has a template in `config/lockbox_templates.yaml` (`github`): its title, the help text for making a token, the one request that checks a token and names the account it belongs to, the response header that reports its expiry, and `proxy`: the hosts a workspace's proxy adds the token to, with the header each takes, when a person lets their agent's code or a skill use it. A token is checked before it is stored; one its provider answers 401 to is refused. A template can take a token or a sign-in: `github` also has a `sign_in` block for the platform's GitHub App, and a person connects it either way. A sign-in made where a token was pasted replaces the token, and a token pasted where a sign-in was made replaces the sign-in; what the entry was allowed to do stays. Every consumer (the GitHub MCP server, a bundle, a workspace's proxy, a schedule) uses either kind the same way. A sign-in's template can have a `proxy` part too: with `google_workspace`, a workspace's proxy adds the person's Google sign-in to requests for Google's APIs (`*.googleapis.com`) that send its placeholder, from a skills bundle's scripts, a chat's own code and a schedule the person approved, and the code never holds it.

```bash
motet lockbox add github                                   # asks for the token (hidden); checked with GitHub, stored, never shown again
motet lockbox show github                                  # connected, token ending 4f2a, as <login>, every project
```

[Lockbox API](./api-reference.md#lockbox-api) has each route's fields and answers.

### A service's template

A service's sign-in is the service's, not any server's: the provider's addresses and the scopes a sign-in asks for are in its template.

```yaml
# config/lockbox_templates.yaml (an excerpt: the file also has every scope, a description and a proxy part)
templates:
  google_workspace:
    title: Google Workspace
    kinds: [sign_in]
    sign_in:
      provider: google
      auth_url: https://accounts.google.com/o/oauth2/v2/auth
      token_url: https://oauth2.googleapis.com/token
      revoke_url: https://oauth2.googleapis.com/revoke
      tokeninfo_url: https://www.googleapis.com/oauth2/v3/tokeninfo
      scopes:
        - https://www.googleapis.com/auth/gmail.send
        - https://www.googleapis.com/auth/calendar
        - https://www.googleapis.com/auth/drive
      params: {access_type: offline, prompt: consent}
```

## The organization's own entries

An organization has a lockbox of its own, for its admins: tokens of a bot or team account (`acme-bot`) that work with no person behind it uses. A tenant admin saves one per service, for every project or for one project, from the same services a person's lockbox offers that take a token; it is checked first and acts as the account the check names. Its value is returned to no one, the admin included. Each entry says what may use it, project by project: **Used by** (the installed MCP servers that read it, each switched by an admin) and **Shared with** (the service principals it is used as: names an installed bundle declares under `run_as`, which its schedules and event handlers run as). A share with any other name is refused, and a share holds only while the bundle that declared the name is installed. Sharing switches on no server: an admin switches each server under Used by, so the work runs only through servers the admin chose. A person's own call never uses an organization entry: it uses their own entry, or asks them to connect one.

| Do | API | CLI |
|----|-----|-----|
| See the organization's entries for your project, servers whose key is their own row, and what needs you | `GET /api/v1/lockbox/organization` | `motet lockbox org list` |
| Save the organization's token (checked first, never shown again) | `PUT /api/v1/lockbox/organization/entries/{entry}` | `motet lockbox org add <entry>` (asks for the token, hidden; or reads it from standard input) |
| Check it with the service | `POST /api/v1/lockbox/organization/entries/{entry}/check` | `motet lockbox org check <entry>` |
| Let an installed server use it in your project, or switch that off | `PUT /api/v1/lockbox/organization/entries/{entry}/uses/mcp:{server}` | `motet lockbox org use <entry> <server>` (`--off`) |
| Let work that runs as a service principal use it in your project, or stop | `PUT /api/v1/lockbox/organization/entries/{entry}/shares` | `motet lockbox org share <entry> <principal>` (`--stop`) |
| Remove it | `DELETE /api/v1/lockbox/organization/entries/{entry}` | `motet lockbox org remove <entry>` |

Only the organization's admin calls these routes (a platform admin names the organization with `tenant_id`). Each change is an Audit row, written first; every use of the entry is a credential read in the Audit log, naming the organization as its owner, the principal it was used as and the server. **Needs you** lists an entry whose token was refused or expired, and each call a service principal made that no share allowed, with the bundle that declares it.

```bash
motet lockbox org add github                               # asks for the bot's token (hidden); checked with GitHub, as acme-bot, every project
motet lockbox org share github triage/bot                  # triage's nightly job may act as acme-bot
motet lockbox org use github github                        # through the github server, in this project
```

## What the organization's admin sees

Manage's **Organization › People** shows, for each person, the services they have connected in their lockbox, each tagged **Connected** or **Needs reconnect**, and how many of the services the organization's installed servers and bundles ask for they have not connected. It reads `GET /api/v1/people/services` (the organization's admin only), which answers a service's id, its title and its state and nothing else: never a value, a token's last characters, the account a person signed in as or an expiry. The admin cannot connect, allow, reconnect or remove anything there; a person whose service needs reconnecting fixes it in their own lockbox.

```bash
export MOTET_JWT_TOKEN=$(motet auth token)
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" "$MOTET_API_URL/api/v1/people/services?tenant_id=acme"
# {"tenant_id": "acme", "people": [{"principal_id": "…", "services": [{"service": "github", "title": "GitHub", "state": "connected"}]}],
#  "asked": [{"service": "github", "title": "GitHub"}], "asked_known": true}
```

## Where entries are stored

All sign-in rows in the vault use a colon-separated id.

**A person's sign-in.** Stored after a user completes the login flow. OAuth tokens are always one user's, in one project:

```
oauth:tokens:{server_id}:{tenant_id}:{project_id}:{principal_id}
```

Storing, reading, refreshing and revoking all use this one key; an empty project is `default`. There is no tenant, project or global token key, so a token one user stored is never served to another user, and a caller without a tenant or principal gets no token. For example, for a user `matt@motet.dev` in tenant `default_tenant`, project `default`:

```
oauth:tokens:google_workspace:default_tenant:default:matt@motet.dev
```

**The platform's client for a sign-in.** Stores the OAuth application's `client_id` and `client_secret` — the credentials registered in the provider's developer console. Used to initiate the OAuth flow, not per-user.

```
oauth:client_credentials:{server_id}
# e.g. oauth:client_credentials:google_workspace
```

The value stored at this key is a dict with at minimum:
```json
{"client_id": "...", "client_secret": "..."}
```

There is one client per Lockbox service that signs in, for the whole platform. It is a global credential (empty principal) in the `platform` organization, where the OAuth start and callback read it for every organization's sign-in. A copy stored in any other organization is never read.

`motet vault` reads the vault without touching Valkey or Postgres:

```bash
# List all credentials visible to your principal
motet vault list

# Retrieve a specific credential by key
motet vault get oauth:tokens:google_workspace:{tenant_id}:{project_id}:{principal_id}

# Which of an MCP server's variables are set for you, and by which credential (never a value)
motet vault mcp-env --server google_workspace

# List all MCP servers and their auth/credential status
motet vault mcp-servers

# Check vault service health
motet vault health

# View vault usage stats
motet vault stats
```

## The limits

- **No route returns a value**: not to the person whose entry it is, and not to an admin.
- **Only a signed-in person reaches their own lockbox.** A service account, an API key or a header identity is answered 403.
- **An admin cannot connect, allow, reconnect or remove a person's entry.** They see which services each person has connected, and nothing else.
- **A tool is allowed to use an entry one project at a time.**
