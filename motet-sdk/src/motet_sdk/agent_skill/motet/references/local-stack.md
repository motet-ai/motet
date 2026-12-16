# The local stack

`motet local` runs a whole Motet stack (API, platform worker, seats, Valkey, Postgres, Keycloak) on this machine with Docker Compose. The API serves at `http://localhost:8000`, which is the CLI's default API URL.

## Start, check, stop

```bash
motet local up                  # pull the published images and start
motet local up --build          # rebuild the Motet images from this source tree
motet local up --no-warm        # don't start the seeded tenant's seats yet
motet local status              # containers, each tenant's seats, workers readiness
motet local doctor              # Docker and Compose available, services up, workers ready
motet local down                # stop; also removes this stack's own seat containers
```

- `local up` uses the Compose file named by `MOTET_COMPOSE_FILE`, else `docker-compose.distributed.yml` from the current directory or a parent (a Motet source checkout). Run it from the checkout: anywhere else every `local` command that needs the stack fails with exit 1 and says there is no checkout.
- `local up` waits for the platform to serve before it starts the seeded tenant's seats. It can take several minutes on a first pull or build, so run it in the background or with a long timeout.
- The seeded tenant is `acme`. `local up` starts its seats unless `--no-warm` is set (`--warm-tenant T` names others).
- `local status` and `local doctor` end with a readiness line: workers ready out of the total, and whether the platform worker is present. Wait for that line to show the workers ready before running commands against the stack.
- These commands print text only. They take no `--json`.
- `motet local down --volumes` also deletes the stack's data. Ask the person first.

## Logs

```bash
motet local logs platform --tail 200                  # one Compose service
motet local logs --tenant acme --role worker --tail 200
motet local logs --tenant acme --seat <seat_id>
```

`--follow` keeps streaming until it is stopped. Use `--tail` for a snapshot. For a bundle's own output or an MCP server's stderr through the API, use `motet logs --since 15m --json`.

## Restart after a code change

```bash
motet local restart             # restart running Compose services in place; stop running seats
motet local recreate            # force-recreate containers in one pass
motet local recreate <service>  # one service
```

A stopped seat is made again when the next request needs it.

## Sign in to the local stack

```bash
motet auth login                # opens the stack's Keycloak sign-in in a browser
motet auth status --json
```

A person has to complete the browser sign-in. Ask them to run it, or use `--no-browser` and hand them the URL.

## Firecracker seats

```bash
motet local mode lima           # saved: Compose inside the Lima VM, seats in Firecracker
motet local mode docker         # saved: ordinary Docker seats (the default)
motet local up --worker-backend firecracker   # one run, without saving a mode
```

Later `local up`, `down` and `status` follow the saved mode.

## Admin UI

```bash
motet local manage --print-only     # print the Manage UI URL; without it, opens a browser
```
