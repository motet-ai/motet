// Motet TypeScript SDK - mock context tests.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { test } from "node:test";

import { HelperError } from "../src/errors.ts";
import { command, tool } from "../src/registry.ts";
import { createMockContext, runRegistered } from "../src/testing.ts";
import { z } from "zod";

const triple = command({ name: "mock_triple", description: "Triple n.", input: z.object({ n: z.number() }) },
  async (data) => ({ n: data.n * 3 }));
const shout = tool({ name: "mock_shout", description: "Upper-case text. Returns {text}.", input: z.object({ text: z.string() }) },
  async (params) => ({ text: params.text.toUpperCase() }));

test("state, memory and artifacts are in-memory fakes, and every upcall is recorded", async () => {
  const motet = createMockContext({ namespace: "shop", state: { seeded: 1 } });
  assert.equal(await motet.state.get("seeded"), 1);
  assert.equal(await motet.state.set("k", { a: 1 }), true);
  assert.equal(await motet.state.set("k", 2, { if_absent: true }), false);
  assert.deepEqual(await motet.state.keys(), ["k", "seeded"]);
  const stored = await motet.memory.store("Ada likes tea", { kind: "preference" });
  assert.equal(stored.stored, true);
  assert.equal((await motet.memory.recall({ query: "tea" }))[0].text, "Ada likes tea");
  assert.deepEqual((await motet.memory.forget({ memory_ids: [stored.id] })).forgotten, [{ id: stored.id, text: "Ada likes tea" }]);
  const id = await motet.artifacts.put(new Uint8Array([1, 2, 3]), { content_type: "application/octet-stream" });
  assert.deepEqual(await motet.artifacts.getRange(id, 1, 3), new Uint8Array([2, 3]));
  assert.equal(await motet.artifacts.delete(id), true);
  assert.equal(motet.mock.upcalls[0].method, "state.get");
});

test("composition and tools reach the registered functions, with their input validated", async () => {
  const motet = createMockContext();
  assert.deepEqual(await motet.do(triple, { n: 2 }), { n: 6 });
  assert.deepEqual(await motet.join([[triple, { n: 1 }], [triple, { n: 2 }]]), [{ n: 3 }, { n: 6 }]);
  const [data, error] = await motet.maybe(triple, { n: "x" });
  assert.equal(data, null);
  assert.equal(error!.type, "ZodError");
  assert.deepEqual(await motet.tools.execute(shout.name, { text: "hi" }), { text: "HI" });
  assert.deepEqual(await runRegistered(triple, { n: 5 }), { n: 15 });
  const stubbed = createMockContext({ commands: { "core.echo": async (d) => ({ echoed: d }) } });
  assert.deepEqual(await stubbed.do("core.echo", { a: 1 }), { echoed: { a: 1 } });
});

test("published events follow the runtime's rules, and what the call streams and logs is recorded", async () => {
  const motet = createMockContext({ namespace: "shop", tenant_id: "acme" });
  motet.publishEvent({ kind: "order_done", data: { id: 1 } });
  assert.equal(motet.mock.published[0].kind, "shop.order_done");
  assert.equal(motet.mock.published[0].data.tenant_id, "acme");
  assert.throws(() => motet.publishEvent({ kind: "billing.paid" }), /publishes only shop\.\* events/);
  motet.streamToken("t");
  motet.addWarning("careful");
  motet.log("info", "done", { n: 1 });
  motet.toolOutput("line\n");
  motet.flushToolOutput();
  assert.deepEqual([motet.mock.tokens, motet.mock.warnings, motet.mock.logs[0].event, motet.mock.tool_output[0].text],
                   [["t"], ["careful"], "done", "line\n"]);
});

test("an upcall the mock has no fake for throws, naming the answers option; answers stand in for any method", async () => {
  const motet = createMockContext();
  await assert.rejects(motet.vault.getApiKey("svc"), (e: unknown) => e instanceof HelperError && /answers: \{ "vault\.get_api_key"/.test(e.message));
  const answered = createMockContext({ answers: { "vault.get_api_key": { api_key: "k" }, "agents.get": (p) => ({ agent: { id: p.agent_id } }) } });
  assert.equal(await answered.vault.getApiKey("svc"), "k");
  assert.deepEqual(await answered.agents.get("core.default"), { id: "core.default" });
});
