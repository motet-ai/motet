# Add an MCP server

This page is for an organization's admin. It connects an outside system to your agents through an MCP server, with no code: you choose the server, see every tool it offers, decide which ones agents get, and turn it on.

You do it on **Manage › Tools and skills › MCP servers**, or with `motet mcp` from a terminal. To publish a server for every organization on a stack you run, see [Package an MCP server as a bundle](./mcp-integration.md).

![Add MCP server in Manage: four steps (Where, Sign-in, Review tools, Turn on), the first asking for a server by URL, from an image or from a package](../images/manage-add-mcp-server.png)

## Choose where the server comes from

| The server | Use it when | Start with |
|---|---|---|
| **In the gallery** | A publisher already offers it: GitHub, a browser and others | **Gallery**, or `motet mcp gallery list` |
| **At a URL** | A product hosts its own MCP server at an `https` address | **Add MCP server**, or `motet mcp server add <id> --url <url>` |
| **A container image** | The server ships as an image and talks over stdio | **Add MCP server › From an image** |
| **A package** | The server is published to PyPI or npm | **Add MCP server › From a package** |

The server's tools are named `mcp.<server_id>.<tool>`, and tool policy, approvals and the action record apply to them like any other tool.

## Connect a server at a URL

1. Choose **Add MCP server** and enter the server's address.
2. Choose **Check**. Motet answers how the server signs in: with nothing, with a key, or with each person's own account.
3. Give the key, or sign in with your own account, if it asks.
4. Choose **Review tools**. You see every tool as the server describes it.
5. Decide tool by tool, then choose **Turn on**.

The same from a terminal:

```bash
motet mcp server check https://mcp.example.com/mcp
motet mcp server add example --url https://mcp.example.com/mcp --key-stdin --off delete_record
motet mcp server list
```

`add` shows the review and asks before it turns the server on. `--on`, `--off`, `--approve` and `--no-rule` change single tools, and `--yes` skips the question.

The id is your own name for the server: lowercase letters, digits and `_`.

## Review its tools

For each tool you decide two things:

- **On or off.** Agents are offered only the tools you turned on, with the description you reviewed.
- **Whether it needs approval.** A first review lets every tool run without approval until you make it wait ([Tool policy and approvals](./tool-policy-and-approvals.md)).

**Turn on** also asks who shares one running copy of the server, and how long it lives. One for the organization, released when idle, is the default. One per conversation suits a server that keeps state for its caller, such as a browser.

After that the tools stay as you reviewed them, even if the server changes ([When a server's tools change](./when-a-servers-tools-change.md)).

## When each person signs in with their own account

Some servers sign in with OAuth. Such a server runs one copy per person, each with that person's own sign-in, so an agent working for someone sees what that person may see.

- **You** connect your own account during the review, so Motet can list the tools.
- **Your people** connect theirs from Chat Explorer's account menu, **Lockbox**, or from the card a chat shows when a call needs it. `motet lockbox connect example` does the same from a terminal.

Some providers make you register an app before anyone can sign in. **Check** says so. Register an app with the provider whose redirect URL is `https://<your stack>/api/v1/oauth/callback`, and give Motet its client id and secret.

**Example: Zoom.** Zoom hosts its server at `https://mcp.zoom.us/mcp/zoom/streamable`, and you register the app.

1. In the [Zoom App Marketplace](https://marketplace.zoom.us/), under **Develop › Build app**, create a **General app** in your organization's Zoom account. Under **OAuth Information**, set the redirect URL above.
2. Under **Scopes**, add every scope the server asks for. `motet mcp server check https://mcp.zoom.us/mcp/zoom/streamable --json` lists them under `oauth.scopes`.
3. Add the server with the app's client id and secret, then connect your own account when asked:

```bash
motet mcp server add zoom --url https://mcp.zoom.us/mcp/zoom/streamable --client-id <client id> --client-secret <client secret>
```

Zoom's list includes write and delete scopes; your review decides which tools agents are offered and which wait for approval. What each tool returns depends on the person's Zoom license and the features their account has turned on.

## Install from the gallery

The gallery lists the servers your organization may install from their publishers. You install the publisher's version as it is, with your own review.

```bash
motet mcp gallery list
motet mcp gallery add playwright --off browser_close
motet mcp gallery add github --key-stdin
```

A server that signs in with your organization's own key, such as GitHub, asks for it when you install it: **Your organization's key** in Manage, or `--key-stdin`. The install stays on the version you reviewed until you review a newer one.

## Run a server from an image or a package

A server that talks over stdio runs in a small virtual machine of its own, with the public internet and nothing else of Motet.

```bash
motet mcp server add crm --image ghcr.io/acme/crm-mcp@sha256:<digest> --command crm-mcp --key-env CRM_TOKEN --key-stdin
motet mcp server add everything --npm @modelcontextprotocol/server-everything@2.1.0
motet mcp server add clock --pypi mcp-server-time==2026.10.28 --arg=--local-timezone=UTC
```

- **An image** is named by its digest, never by a tag alone. You name the program to run and, if it needs a secret, the variable its key goes in.
- **A package** is one exact version. Motet builds it and checks its dependencies for known vulnerabilities before the build is used, and again every day.
- **Review takes a minute or more**, because Motet runs the server once to list its tools.

A server listed in the MCP Registry fills all of this in from its `server.json`: **Import a server.json** in Manage, or `motet mcp server import server.json`.

## Change or remove a server

```bash
motet mcp server review example        # list its tools again and change your choices
motet mcp server remove example --yes
```

Removing a server removes its key and the rules its review made. For a server that signs in with OAuth it also deletes every person's connection, revoking each at the provider when it can.

## The limits

- **The address must be public.** A server at a URL must be `https` and resolve only to public addresses, so agents cannot reach a system inside your private network this way.
- **20 servers** of your own for an organization, at a URL and from an image or package together.
- **Your review limits what agents are offered, not what a server does** behind a tool's name. Approvals, automatic checks and the action record still apply to every call.
- **A server that signs in with OAuth is always one copy per person.** You cannot share one sign-in across the organization.
- **An image** must be 2 GiB or smaller and on a registry Motet pulls from.

## Where to go next

- [When a server's tools change](./when-a-servers-tools-change.md): what agents see when a server changes, and trusting a server to change
- [MCP servers: reference](./mcp-servers-reference.md): every option, the address rules and the API routes
- [Tool policy and approvals](./tool-policy-and-approvals.md): rules for the tools you turned on
