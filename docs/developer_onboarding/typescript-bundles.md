# TypeScript bundles

A `tools` bundle can be written in TypeScript. Its bundle process runs on the platform's Node (`runtime: node26`) with the TypeScript SDK, `@motet/sdk`, which speaks the same interface to the seat's runtime as the Python SDK, so permissions, upcalls, composition, suspended waits and the seat's sandbox are the same. Scaffold one with `npm create motet-bundle` (`create-motet-bundle`):

```bash
npm create motet-bundle shop -- --description "Shop tools"
cd shop
npm test
```

To work on the SDK itself, scaffold from a checkout: `node motet-sdk/npm/create-motet-bundle/index.mjs shop --sdk motet-sdk/typescript` points the bundle's `@motet/sdk` at the checkout's.

The bundle names its runtime and its lockfile in `config/exec.yaml`, and its `package.json` has `"type": "module"` and depends on `@motet/sdk` and its peer `zod`:

```yaml
# config/exec.yaml
runtime: node26
worker_lockfile_path: package-lock.json
```

A command, tool or event handler registers when its module is imported. Its input is a Zod schema; the host validates every call's data against it before the function runs. The helpers on `motet` are the Python SDK's, each returning a Promise. A helper's leading identifiers are positional; its other options are one object.

**Names.** What you call is camelCase; every key is snake_case. Methods read as TypeScript (`motet.vault.getCredential`, `motet.observeEvents`, `runResumeCheck`). Keys are the names the runtime, the Python SDK, workflows and the model use: a helper's options (`{ ttl_seconds: 3600 }`), a spec's settings (`timeout_seconds`, `expose_to_agents`), the call's identity (`motet.conversation_id`), error fields (`e.command_type`) and every result (`run_id`, `artifact_id`). The context refuses an option the interface does not list, so `{ ttlSeconds: 3600 }` fails the type check and throws at run time. Name your Zod input fields, and the keys your command or tool returns, in snake_case too: a workflow step's `command_data`, its `{{step.field}}` references and the model's tool schema use them as written, and a workflow that mixes Python and TypeScript commands then reads one way. `motet bundle check` warns about a camelCase input field. Your own functions and variables are yours to name; `const { order_id: orderId } = data` renames a field on the way in:

```ts
// commands/remember.ts
import { command, z } from "@motet/sdk";

export const remember = command(
  {
    name: "remember",
    description: "Remember the last order a customer asked about.",
    input: z.object({ order_id: z.string().describe("The order id") }),
    timeout_seconds: 30,
  },
  async (data, motet) => {
    const { order_id: orderId } = data;
    await motet.state.set("last_order", orderId, { ttl_seconds: 3600 });
    const facts = await motet.memory.recall({ query: orderId, limit: 3, include_superseded: false });
    return { remembered: orderId, related_facts: facts.length };
  },
);
```

`motet.memory.recall` reads the person's memory, which a bundle's code reaches only when its manifest asks for it. Add this to `manifest.yaml`, or the call is refused ("does not declare memory read"):

```yaml
permissions:
  memory: read
```

```ts
// tools/shout.ts
import { tool, z } from "@motet/sdk";

export const shout = tool(
  {
    name: "shout",
    description: "Upper-case a piece of text. Use it when the user asks for capitals; it changes nothing else. "
      + "Returns {text}.",
    input: z.object({ text: z.string().describe("The text to upper-case") }),
  },
  async (params) => ({ text: params.text.toUpperCase() }),
);
```

In a resumable command (`resumable: true`), `do`, `join`, `apply` and `maybe` take `{ suspend: true }`: the wait ends the slice, and the body re-enters from the top when the children finish, with the waits already done replayed. A suspended wait throws `CallSuspended` into the body, so a `catch` around one starts with `if (isControlError(e)) throw e;`. `motet bundle check` warns about a `catch` in a resumable command's module that does neither:

```ts
// commands/greet_both.ts
import { command, isControlError, z } from "@motet/sdk";

import { remember } from "./remember.ts";

export const greetBoth = command(
  {
    name: "greet_both",
    description: "Remember two orders, releasing the worker during each.",
    input: z.object({ first: z.string(), second: z.string() }),
    resumable: true,
  },
  async (data, motet) => {
    const first = await motet.do(remember, { order_id: data.first }, { suspend: true });
    try {
      const second = await motet.do(remember, { order_id: data.second }, { suspend: true });
      return { first, second };
    } catch (e) {
      if (isControlError(e)) throw e;
      return { first, second: null };
    }
  },
);
```

**Testing.** `@motet/sdk/testing` has the doubles: `createMockContext()` (in-memory state, facts and artifacts, the bundle's own registered commands and tools behind composition and `tools.execute`, a stub model, every upcall recorded on `motet.mock`; `answers` stands in for any other upcall), `runRegistered(handle, input, motet)` (validates the input as the host does), and `runResumeCheck(handle, input, options)`, the counterpart of `run_resume_check`: it forces every suspended wait through a re-entry and fails with `ResumeCheckError` when a re-entry calls in another order, when the body goes on after its wait suspended, or when a command that suspends is not resumable. Its report has `resume_count`, `journal_entries`, `child_executions` and `result`. Run the tests with `node --test`:

```ts
// tests/bundle.test.ts
import assert from "node:assert/strict";
import { test } from "node:test";

import { createMockContext, runRegistered, runResumeCheck } from "@motet/sdk/testing";

import { greetBoth } from "../commands/greet_both.ts";
import { remember } from "../commands/remember.ts";

test("remember keeps the order in state", async () => {
  const motet = createMockContext({ namespace: "shop" });
  assert.deepEqual(await runRegistered(remember, { order_id: "A1" }, motet), { remembered: "A1", related_facts: 0 });
  assert.equal(motet.mock.state.get("project:last_order"), "A1");
});

test("greet_both survives a suspend at each wait", async () => {
  const report = await runResumeCheck(greetBoth, { first: "A1", second: "B2" });
  assert.equal(report.resume_count, 2);
});
```

**Check, run and test.** `motet bundle check`, `run` and `test` take a TypeScript bundle as they take a Python one. `check` builds its image on `bundle-base-node` as publish does (`npm ci --omit=dev --ignore-scripts` from the lockfile, with this release's `@motet/sdk` frozen in as `node_modules/@motet/sdk`), runs your own TypeScript over it when the bundle has a `tsconfig.json` (`tsc --noEmit`, from your dev dependencies, a failure fails the check: publish strips types without checking them), strips the `.ts` to `.js` as publish does and describes the stripped bundle. `run` runs one call in the bundle's image beside the local runtime stand-in, or with `--no-container` on your Node and the SDK in your `node_modules` (`--in-process` is Python's only). `test` runs `npm test` in the image with your dev dependencies, as `nobody`, read-only and with no network; arguments after the path go to the script (`npm test -- ARGS`), and a `node --test` script's results come back as the same summary `--json` gives for pytest.

The `motet` CLI is in the Python SDK. Without Python, uv installs it with its own Python:

```bash
uv tool install "motet-sdk[cli]"
motet bundle check .
motet bundle run remember . --data '{"order_id": "A1"}'
```

**Versions.** Publish freezes the release's `@motet/sdk` into the bundle's image: an installed version keeps the SDK, and the interface version, it was published with. Your `@motet/sdk` range must include the release's version (`^0.7.1` for this one), or the build fails and says which to ask for. Node's own patch and minor releases reach installed bundles with the platform's images.
