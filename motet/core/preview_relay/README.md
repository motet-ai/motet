# Preview relay

The public door to a workspace's previews. A preview shows one managed
process's port in a conversation workspace to the person who owns the
conversation, on its own origin, `p-<id>.<preview domain>`, apart from
Motet's. A host process beside the device relay, shared by every
organization, with two listeners:

| Listener | Who reaches it | Local stack | Deployed stack | Setting |
|---|---|---|---|---|
| Workspace port (TLS deployed) | a workspace's link server, once per open preview, with that preview's dial token | `host.docker.internal:6395` | `<public name>:6395`, open to the internet | `MOTET_PREVIEW_RELAY_LISTEN`, `MOTET_PREVIEW_RELAY_TLS_*`, `MOTET_PREVIEW_RELAY_DIAL` |
| HTTP port | browsers (behind nginx deployed) | `http://p-<id>.preview.localhost:8095` | `127.0.0.1:8095`, nginx serving `https://p-<id>.<preview domain>` | `MOTET_PREVIEW_RELAY_HTTP_LISTEN`, `MOTET_PREVIEW_RELAY_PUBLIC_URL` |

- At start it announces its public URL and dial address
  (`platform:preview_relay`, with a copy in every tenant that a tenant's
  seat reads), which `core.code_preview` and the previews API read; with no public URL it withdraws them and serves no preview.
- A one-time link (`/__motet/enter?t=...`, minted by the API for the
  conversation's owner or by the tool for the agent's browser) is swapped for
  an HttpOnly cookie on that preview's name alone, valid an hour from the last
  request. Every other request needs that cookie, for that preview, from the
  record's owner. A page load without one is sent to Motet
  (`/chat?open_preview=<id>`), where the signed-in owner gets a
  link. Motet's sign-in never reaches the preview origin.
- Each request is a channel on the preview's workspace connection, spliced to
  the preview's port on the workspace's `localhost`: HTTP/1.1, one request a
  channel, and WebSocket upgrades. The app sees `Host: localhost:<port>` and
  the preview's name as `X-Forwarded-Host`.
- Each HTTP request counts as the organization's activity (the idle release)
  and the preview's use; WebSocket frames do not.
- Its own pages: the preview ended (and why), asleep (the workspace holds no
  connection; **Wake it** opens Chat Explorer, where `POST /api/v1/previews/{id}/wake`
  wakes it for the owner), the app
  is not answering, a used or forged link. It wakes nothing itself.

| Module | What it does |
|---|---|
| `server.py` | `PreviewRelay`: the workspace dial-in, tickets and cookies, splicing, pings |
| `pages.py` | The relay's own pages |
| `__main__.py` | `python -m motet.core.preview_relay`, configured by `MOTET_PREVIEW_RELAY_*`; a request clears the organization's idle mark |
