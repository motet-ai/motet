# TypeScript bundle process (spike)

A hand-written Node host for the bundle-process interface
(`motet-sdk/src/motet_sdk/process/interface_v1.json`). It connects to a
seat's session socket, sends `ready` with `language: "typescript"`, and
serves `describe`, `call`, `cancel`, `hook`, `quiesce`, `reload` and
`ping` for a bundle whose `commands/*.ts` and `tools/*.ts` register with
`command()` / `tool()` and Zod 4 input schemas. This is a spike, not the
SDK: the context covers state, `models.infer`, `events.publish` /
`observeEvents`, artifacts (`put`, `get`, `getRange`), `do`, `maybe` and
`replaying`.

Node 22.18+ or 23.6+ runs the `.ts` files directly (type stripping), with
no build step.

| Path | What it is |
|---|---|
| `src/wire.ts` | Frames: the 8-byte `>II` header, JSON, `$bytes` attachments, the 64 MiB limit |
| `src/errors.ts` | Named errors and their mapping both ways; `CallSuspended`, `isControlError` |
| `src/context.ts` | The `motet` argument of a call; every helper is an upcall |
| `src/registry.ts` | `command()` and `tool()`, registering `<namespace>.<name>` on import |
| `src/host.ts` | `serve` and `describe` |
| `src/index.ts` | What a bundle imports as `@motet/sdk` |
| `fixture/hosted-demo-ts/` | A bundle: `format_table`, `upcall_bench`, `probe`, `slow`, `suspend_probe`, `table_tool` |
| `bench.py` | Cold start, RSS, call and upcall round trips and cancel, next to the Python host |
| `session_probe.py` | Suspend, hooks, quiesce and reconnect, an oversized frame and reload, from a hand-driven runtime side |
| `strip.mjs` | Writes the spike as plain `.js` (types stripped ahead of time) |

## Run it

```bash
cd motet-sdk/typescript/spike && npm ci && (cd fixture/hosted-demo-ts && npm ci)
```

From the repository root, point `motet bundle run`'s plain launcher at
the Node host with `MOTET_LOCAL_BUNDLE_HOST`:

```bash
MOTET_LOCAL_BUNDLE_HOST="node --disable-warning=ExperimentalWarning $PWD/motet-sdk/typescript/spike/src/host.ts" \
  motet bundle run format_table motet-sdk/typescript/spike/fixture/hosted-demo-ts --no-container --fresh
```

```bash
node motet-sdk/typescript/spike/src/host.ts describe --bundle motet-sdk/typescript/spike/fixture/hosted-demo-ts
```

`bench.py` and `session_probe.py` need the repository's SDK on
`PYTHONPATH` (`PYTHONPATH=$PWD/motet-sdk/src`).

## Limits

- The host reads only the manifest's top-level `name`, `namespace` and
  `load_order`.
- No egress forwarder: Node's `fetch` does not read `HTTP_PROXY`.
- No event handlers, streaming (`stream.*`, `tool_output.*`) or the other
  upcalls of the interface.
- `bundle run` without `--no-container` runs the bundle in its runtime's
  container with the SDK's own Node host, not this one; use `--no-container`.
