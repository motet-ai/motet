# A sample app on Motet

A small app with its own sign-in that puts a Motet agent in its page. It uses
`@motet/client` and `@motet/react` and no UI library: an agent picker, a
conversation list, a chat with Stop and retry, the card for a tool that waits
for approval, and the card for an account a turn needs from the person.

The app has two halves, as a real one does:

- **The page** (`src/`, React and plain CSS) calls Motet's API directly from
  the browser with the signed-in person's token.
- **The app's backend** (`server.mjs`, Node built-ins only) knows who is
  signed in and gives the page that person's token. Motet is not behind it:
  a chat goes from the page to Motet.

The sample has no real sign-in. You type a name, and the backend signs a
ten-minute token for it with a key you make. An app with a sign-in that
already issues tokens (Auth0, Clerk, Firebase, Cognito) needs no such
backend: the page sends the token it holds.

## Run it

You need a Motet stack to talk to (a local one is fine), the `motet` CLI
signed in as an admin of the organization, and Node 20 or newer.

```bash
cd motet/interfaces/frontend
npm install                 # the workspace: the sample reads the two packages from it
cd examples/app-on-motet
npm run keys
```

`npm run keys` writes `.keys/private.pem` (the backend's signing key; it is
git-ignored and never leaves your machine) and `.keys/public.jwk.json`, and
prints the command that adds the app to your organization as an identity
provider. Run it from this folder:

```bash
motet identity-providers add sample-app \
  --issuer https://sample-app.example \
  --audience sample-app \
  --public-key-file .keys/public.jwk.json \
  --project default \
  --surface demo_chat \
  --origin http://localhost:5199
```

Then start the two halves, each in its own terminal:

```bash
npm run server
```

```bash
VITE_MOTET_API_URL=$MOTET_API_URL VITE_MOTET_ORGANIZATION=acme npm run dev
```

`VITE_MOTET_API_URL` is where the Motet API is and `VITE_MOTET_ORGANIZATION`
is the organization you added the provider to. Open `http://localhost:5199`,
type a name and chat. Each name is a separate person of the organization
(`idp:sample-app:<name>`) with their own conversations.

## What to read

| File | |
|---|---|
| `src/main.tsx` | `bearerAccess` (the API's address, the organization, the person's token) and `MotetProvider` |
| `src/session.ts` | The token the page sends: asked from the backend, renewed a minute before it expires |
| `src/App.tsx` | The agent list, the conversation list, a title for a new conversation, delete |
| `src/Chat.tsx` | `useChat`: messages, send, Stop, retry, a failed turn, and the sign-in popup for an account a turn needs |
| `server.mjs` | The app's backend: one route that signs a person's token |
| `scripts/make-keys.mjs` | The signing key and the public key Motet verifies with |

## When you are done

```bash
motet identity-providers disable sample-app
motet identity-providers delete sample-app
```

What the sample's people made (their conversations) stays in the organization
until an admin deletes it per person.

## Outside this repository

`vite.config.ts` reads the two packages from `../../packages` when that
folder is there. Copied anywhere else, the sample installs them from npm
(`npm install`) and runs the same way.

## License

The sample is Apache 2.0 (`LICENSE` in this folder), like `@motet/client`
and `@motet/react`: copy it into your own app and change it as you like.
