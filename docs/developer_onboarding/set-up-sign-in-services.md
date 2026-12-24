# Set up sign-in to Google and GitHub

For whoever runs the stack. Before a person can sign in to Google Workspace or GitHub from their Lockbox, the platform needs its own client with that provider: you register it once, and put its id and secret where the stack reads them. On the hosted service this is already done.

There is one client per service that signs in, for the whole platform. Each person's tokens come only from that person's own browser sign-in; nothing here stores one.

## Create the Google OAuth client

Create the client once in [Google Cloud Console](https://console.cloud.google.com/):

1. Create a project, or select an existing one
2. Enable the APIs the tools use: Gmail, Calendar, Drive, Docs, Sheets and Slides
3. Under **APIs & Services → Credentials**, create an **OAuth client ID** of type **Web application**
4. Add `<public origin>/api/v1/oauth/google_workspace/callback` as an authorized redirect URI for every origin users sign in from: `http://localhost:8000/api/v1/oauth/google_workspace/callback` for the local stack, and `https://<your stack's host>/api/v1/oauth/google_workspace/callback` for a hosted one. The callback is built from the origin the browser used, so each one must be listed.

## Register the GitHub App

A person connects GitHub by pasting a token, or by signing in through the platform's GitHub App. The sign-in is offered only once the app's client is stored (below). Register the app once, as the account or organization that will own it:

1. On GitHub, open <https://github.com/settings/apps/new> (**Settings → Developer settings → GitHub Apps → New GitHub App**). For an organization, open the organization's **Settings → Developer settings → GitHub Apps** instead.
2. **GitHub App name**: the name people see on GitHub's pages. Names are unique across GitHub, so a plain one such as "Motet" is likely taken: add your stack's or organization's name ("Motet Acme"). The app's slug is this name in lowercase with spaces turned into `-`; the app's page, `https://github.com/apps/<slug>`, shows it.
3. **Homepage URL**: the stack's public address.
4. **Redirect URI** (under **Identifying and authorizing users**): `<public origin>/api/v1/oauth/github/callback`, one for each origin people sign in from (up to ten): `http://localhost:8000/api/v1/oauth/github/callback` for the local stack and `https://<your stack's host>/api/v1/oauth/github/callback` for a hosted one. The address is built from the origin the browser used, so each one must be listed. Leave **Allow wildcard matching** unchecked: each address is listed exactly.
5. Leave **Expire user authorization tokens** selected: a sign-in's token lasts eight hours and is renewed with its refresh token when due.
6. Leave **Request user authorization (OAuth) during installation** and **Enable Device Flow** unselected, and **Setup URL** empty. A person signs in from their Lockbox, never from the install page.
7. Under **Webhook**, clear **Active**: the platform receives no events from the app.
8. **Repository permissions** (an access level of `read` reaches only what the app may read; `write` needs the write permissions):
   - **Contents**: Read and write (`git clone` and `git fetch` read it; `git push` writes it)
   - **Issues**: Read and write
   - **Pull requests**: Read and write
   - **Metadata**: Read-only (GitHub selects it)

   No account permission is needed: who signed in is read from `GET https://api.github.com/user`. The person's Lockbox level decides what a use may do: `read` sends only reads, whatever the app may do.
9. **Where can this GitHub App be installed?**: **Any account**, so people can install it on their own accounts and organizations. **Only on this account** keeps it to the owner's.
10. **Create GitHub App**. On its settings page, copy the **Client ID** (not the App ID) and **Generate a new client secret**; copy the secret once, it is not shown again.
11. Put the three values where `vault-init` reads them: `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET` and `GITHUB_APP_SLUG` in the local `.env`, then restart the stack. A platform admin can store the same row with the CLI instead (`--id oauth:client_credentials:github`, data `{"client_id", "client_secret", "slug"}`).

A sign-in reaches only the accounts and organizations the app is installed on, and only the repositories it was given there; a person's token reaches what that person and the app can both reach. GitHub leaves the rest out of its answers without an error. After signing in, the Lockbox says where the sign-in reaches and links to the app's install page (`https://github.com/apps/<slug>/installations/new`), and an agent that uses GitHub for the person is told the same, so it can say when an answer may be missing something and give the link; installing it on an organization needs that organization's owner, and GitHub sends a member's install to the owners as a request. Removing a GitHub sign-in from the Lockbox deletes it here; the person revokes the app's authorization on GitHub under **Settings → Applications → Authorized GitHub Apps**.

## Give the clients to the stack

The `vault-init` Docker service reads credential env vars and stores them when the stack starts. Add these to your `.env` (on a hosted stack, the deployer's env file):

```bash
# Google Workspace: the platform's OAuth client (see "Create the Google OAuth client" above),
# stored as oauth:client_credentials:google_workspace. Both are needed.
GOOGLE_OAUTH_CLIENT_ID=1234-abc.apps.googleusercontent.com
GOOGLE_OAUTH_CLIENT_SECRET=GOCSPX-...

# GitHub: the platform's GitHub App (see "Register the GitHub App" above), stored as
# oauth:client_credentials:github with its slug. The id and secret are both needed; without
# them GitHub is connected by pasting a token only.
GITHUB_APP_CLIENT_ID=Iv23li...
GITHUB_APP_CLIENT_SECRET=...
GITHUB_APP_SLUG=your-app-slug
```

After adding env vars, restart the stack to re-run `vault-init`:

```bash
motet local down
motet local up
```

A fresh hosted stack runs `vault-init` on its first start, and every app deploy runs it again after the schema migrator, so no manual step is needed. When the keys change on a running hosted stack, the deployer's env-key sync writes them into the stack's `.env` and, with a restart, reruns `vault-init`.

Each client is stored as a global credential with an empty principal in the `platform` organization: `{"client_id", "client_secret"}`, and for the GitHub App also `"slug"`. A credential already stored with the same values is left alone, so a rerun writes nothing; different values replace it. Its log names the key and whether it was stored, updated or unchanged, never the values. None of the credentials it stores is an `oauth:tokens:` key: MCP OAuth tokens only come from a user's own browser login, so Google Workspace is connected per user that way.

### Or store one by hand

A platform admin (`motet-admin`) can store the same client by hand. Name the `platform` organization: a store without `--tenant` lands in your own organization, where the OAuth start never reads it.

```bash
motet vault store --tenant platform \
  --id oauth:client_credentials:google_workspace \
  --type oauth_token --scope global \
  --data '{"client_id": "YOUR_CLIENT_ID", "client_secret": "YOUR_CLIENT_SECRET"}'
```

Restarting `vault-init` with `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` set to other values replaces a client stored this way.

To see what is stored (a platform admin; prints the client id and secret):

```bash
motet vault retrieve --tenant platform --key oauth:client_credentials:google_workspace
```

## When sign-in fails

### "No client credentials in vault"

The browser OAuth flow needs `oauth:client_credentials:google_workspace` in the `platform` organization before it can start. Check what `vault-init` did:

```bash
motet local logs vault-init | grep oauth:client_credentials
```

A line saying `GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET not set, skipped` means the stack started without them: create the client (see [Create the Google OAuth client](#create-the-google-oauth-client)), set both variables and restart the stack, or store it with the CLI as a platform admin (see [Or store one by hand](#or-store-one-by-hand)). A client stored without `--tenant platform` sits in another organization and does not count.

### The callback returns 400

The redirect URI registered in Google Cloud Console must match the origin the browser used, exactly:
```
<public origin>/api/v1/oauth/google_workspace/callback
```
For the local stack that is `http://localhost:8000/api/v1/oauth/google_workspace/callback`; for a hosted stack, `https://<your stack's host>/api/v1/oauth/google_workspace/callback`. Google answers `redirect_uri_mismatch` for an origin it does not list.

## The limits

- **One client per service, for every organization.** An organization cannot bring its own Google client or GitHub App.
- **Every origin people sign in from is listed at the provider**, exactly. There is no wildcard.
- **Without the GitHub App, GitHub is connected by pasting a token only.**
- **A client stored outside the `platform` organization is never read.**

## Where to go next

- [The Lockbox](./lockbox.md): what people and admins do once sign-in works
- [Credentials for an MCP server](./mcp-oauth-credentials.md): how a server is handed a person's sign-in
- [Secure your stack](./secure-your-stack.md): the rest of what an operator sets
