# @motet/sdk (TypeScript)

The TypeScript side of the bundle-process session: a bundle process written in TypeScript speaks the same interface as the Python SDK (`motet-sdk/src/motet_sdk/process/interface_v1.json`), JSON-RPC 2.0 over the seat's Unix socket.

```bash
npm create motet-bundle my-bundle   # a new bundle on this SDK, its tests and a type check
npm install @motet/sdk zod          # add the SDK to an existing bundle (Node 22.18 or later)
```

A TypeScript bundle is a `tools` bundle with `runtime: node26` and `worker_lockfile_path: package-lock.json` in `config/exec.yaml`, and a `package.json` with `"type": "module"` that depends on `@motet/sdk` and `zod` (`tests/bundles/hosted-demo-ts` is one). Publish builds its image on its runtime's `bundle-base-node` with `npm ci --omit=dev --ignore-scripts` and puts the release's packed SDK in as `node_modules/@motet/sdk`, so a bundle runs on the SDK of the release it was published on. In a checkout of the Motet repository, a bundle can depend on this folder with a `file:` path instead (or on an unpacked `npm pack` of `scripts/pack.mjs`'s output). Publish strips the bundle's `.ts` to `.js` before storing it, and its seats run the `.js` on the platform's Node of that major (`/opt/node/26`).

A bundle's command, tool and event handler register on import:

```ts
// commands/format_table.ts
import { command, z } from "@motet/sdk";

export default command(
  {
    name: "format_table",
    description: "Format rows as a Markdown table and remember the last header.",
    input: z.object({ rows: z.array(z.record(z.string(), z.string())).min(1) }),
    timeout_seconds: 60,
  },
  async (data, motet) => {
    const header = Object.keys(data.rows[0]);
    await motet.state.set("last_header", header, { ttl_seconds: 3600 });
    const facts = await motet.memory.recall({ query: header.join(" "), limit: 3 });
    return { header, related_facts: facts.length };
  },
);
```

The `motet` context has the Python SDK's helpers (`state`, `memory`, `tools`, `agents`, `models`, `workflows`, `schedules`, `commands`, `conversations`, `vault`, `artifacts`, `events`, `do` / `join` / `apply` / `maybe` / `dispatch`, `observeEvents`, `streamToken`, `streamEvent`, `toolOutput`, `log`, `addWarning`) and returns what they return. Methods are camelCase and every key is snake_case, as the runtime, the Python SDK, workflows and the model name it. A helper's leading identifiers are positional (`motet.state.get(key)`, `motet.tools.execute(name, params)`); its other options are one object (`{ ttl_seconds: 3600 }`, `{ include_superseded: true }`), checked against the names the interface lists. A spec's settings (`timeout_seconds`, `expose_to_agents`), the call's identity (`motet.conversation_id`, `motet.task_id`), error fields (`command_type`) and results (`artifact_id`, `run_id`) are snake_case too. A bundle's own Zod input fields and returned keys should be: workflows and the model use them as written, and `motet bundle check` warns about a camelCase input field. Every helper returns a Promise; `motet.signal` is aborted when the runtime cancels the call.

A bundle's unit tests run its functions on a mock context, under `node --test`:

```ts
import { createMockContext, runRegistered } from "@motet/sdk/testing";
import { upcallBench } from "../commands/upcall_bench.ts";

const motet = createMockContext({ namespace: "hosted-demo-ts" });
const out = await runRegistered(upcallBench, { count: 3 }, motet);
motet.mock.upcalls;   // [{ method: "context.replaying", params: {...} }, ...]
```

A command, tool or handler registers under its bare name when a test imports its module directly, and under `<namespace>.<name>` when the host imports the bundle. `tests/bundles/hosted-demo-ts` is a whole bundle with its own tests.

A `catch` around an upcall must rethrow `CallSuspended` and `CallCancelled` (`isControlError(e)`). The host answers a suspended call `Suspended` and sends no reply to a cancelled one whatever the body does after, but code after a swallowed suspension still runs. `motet bundle check` warns about a `catch` in a resumable command's module that neither rethrows nor calls `isControlError`, and `runResumeCheck` fails a body that goes on after its wait suspended:

```ts
import { runResumeCheck } from "@motet/sdk/testing";
import { research } from "../commands/research.ts";

const report = await runResumeCheck(research, { topic: "x" }, { commands: { fetch_page: () => ({ text: "..." }) } });
report.resume_count;   // one re-entry per suspended wait; each child ran once
```

It holds:

| Path | What it is |
|---|---|
| `src/interface.ts` | The interface as types, generated from `interface_v1.json`: `INTERFACE` (protocol, version, the description's sha256), `FRAME`, `ERROR_CODES`, `METHODS` (direction, kind, streamed), a `<Method>Params` / `<Method>Result` type per method and `MethodTypes`; for each method a bundle sends, its `<Method>Options` and `WIRE_NAMES` (which options go under `kwargs`) |
| `src/wire.ts` | Frames: the 8-byte `>II` header, the JSON, `$bytes` attachments as `Uint8Array`, the 64 MiB limit; request, notification and reply builders |
| `src/errors.ts` | One class per named error and the mapping both ways (`exceptionForError`, `errorFromException`); `isControlError` for the suspension and cancellation a `catch` must rethrow |
| `src/context.ts` | `MotetContext`, the `motet` argument: every helper an upcall; `toWire` (options to wire params, `kwargs` grouped) |
| `src/registry.ts` | `command`, `tool` and `handler`, registering `<namespace>.<name>` on import; `EventBatch` |
| `src/host.ts` | The bundle process: `node src/host.ts serve --socket S --bundle DIR [--bundle-id ID] [--slots N]` and `describe --bundle DIR` (exit codes 0, 2 usage, 3 import failed, 4 no socket, 75 reload) |
| `src/egress.ts` | The egress forwarder: `127.0.0.1:MOTET_BUNDLE_EGRESS_PORT` to the runtime's egress socket, started by `serve` when the runtime names one. Node's `fetch`, `http` and `https` use the runtime's `HTTP_PROXY` / `HTTPS_PROXY` only when the process starts with `NODE_USE_ENV_PROXY=1` (Node 24, 22.21); the host logs `egress_proxy_unused` otherwise |
| `src/testing.ts` | `@motet/sdk/testing`: `createMockContext()` (in-memory state, facts and artifacts, the registered commands and tools behind composition and `tools.execute`, a stub model, everything recorded on `motet.mock`; `answers` stands in for any other upcall), `runRegistered(handle, input, motet)`, and `runResumeCheck(handle, input, options)`, which runs a resumable command through every suspended wait as the runtime does and throws `ResumeCheckError` when a re-entry calls in another order or the body goes on after its wait suspended |
| `src/strip.ts` | `@motet/sdk/strip`: a tree's `.ts` / `.mts` to `.js` / `.mjs` with Node's own type stripper (lines and columns kept, so stack traces need no source maps), relative `.ts` imports rewritten; `node dist/strip.js <dir>` strips in place. An `enum`, `namespace`, parameter property or decorator fails naming the file |
| `src/index.ts` | What a bundle imports as `@motet/sdk` (with Zod's `z`) |
| `scripts/generate_interface.py` | Writes `src/interface.ts` (`--check` exits 1 when it is out of date) |
| `scripts/pack.mjs` | `npm run pack -- OUT` writes `OUT/package` (default `build/package`): `dist/*.js` stripped from `src`, the `.ts` sources for type checkers, the license, and a `package.json` whose exports point at `dist` with their types in `src`. Node strips no types under `node_modules`, so this is the package a bundle installs; in this repository the exports point at `src` |
| `test/` | `node --test` tests; `test/fixtures/conform` is a bundle whose command makes two dozen kinds of upcall |
| `spike/` | The Phase 0 spike's hand-written host, kept for its bench and session probe |

The sources are TypeScript a type stripper can run: `tsconfig.json` sets `erasableSyntaxOnly`, so no `enum`, `namespace`, parameter properties or decorators.

## Develop

Node 22.18 or later runs the `.ts` files directly.

```bash
cd motet-sdk/typescript
npm ci --ignore-scripts
npm test
npx tsc -p .
```

After a change to `interface_v1.json`, regenerate the types:

```bash
python3 motet-sdk/typescript/scripts/generate_interface.py
```

`motet bundle check`, `run` and `test` take a `node26` bundle: `check` builds its image as publish does, runs `tsc --noEmit` from its dev dependencies when it has a `tsconfig.json`, strips it and describes it; `run` runs a call in its image beside the local runtime stand-in (fakes behind every upcall, every message checked against the interface), or with `--no-container` on the PATH's Node and the `@motet/sdk` in the bundle's `node_modules`; `test` runs `npm test` in its image with its dev dependencies. `npm create motet-bundle` scaffolds a bundle. The `motet` CLI is in the Python SDK; an author without Python installs it with `uv tool install "motet-sdk[cli]"`, which brings its own Python.

```bash
motet bundle run format_table tests/bundles/hosted-demo-ts --no-container --fresh --data '{"rows": [["a", 1]]}'
motet bundle test tests/bundles/hosted-demo-ts
```

To run a bundle on this checkout's host rather than its own `@motet/sdk`, set `MOTET_LOCAL_BUNDLE_HOST` for the `plain` launcher:

```bash
MOTET_LOCAL_BUNDLE_HOST="node --disable-warning=ExperimentalWarning $PWD/motet-sdk/typescript/src/host.ts" \
  motet bundle run exercise motet-sdk/typescript/test/fixtures/conform --no-container --fresh --data '{"label": "blue"}'
```

`tests/unit/sdk/test_typescript_sdk.py` runs, as part of the unit suite: the drift check, `npm test`, `tsc`, a frame round trip against the Python wire, a check that the context sends and the host answers every method `interface_v1.json` lists, the conformance bundle and `hosted-demo-ts` under `LocalRuntime`, and `hosted-demo-ts`'s own tests. The Node steps skip without Node 22.18 on the PATH.
