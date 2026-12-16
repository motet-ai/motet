// hosted-demo-ts's own tests: the command and the bench on a mock motet context, as a bundle author writes them.
import assert from "node:assert/strict";
import { test } from "node:test";

import { createMockContext, runRegistered } from "@motet/sdk/testing";

import { formatTable, renderTable } from "../commands/format_table.ts";
import { upcallBench } from "../commands/upcall_bench.ts";

test("format_table lines up text left and numbers right", async () => {
  const out = await runRegistered(formatTable, { rows: [["apple", 3], ["kiwi", 12]], headers: ["fruit", "count"] });
  assert.equal(out.table, "fruit  count\n-----  -----\napple      3\nkiwi      12");
  assert.equal(renderTable(["a"], []), "a\n-");
});

test("upcall_bench makes its upcalls through the motet context", async () => {
  const motet = createMockContext({ namespace: "hosted-demo-ts" });
  const out = await runRegistered(upcallBench, { count: 3 }, motet);
  assert.equal(out.count, 3);
  assert.deepEqual(motet.mock.upcalls.map((u) => u.method),
    ["context.replaying", "context.replaying", "context.replaying", "state.set", "state.get", "state.get", "state.get"]);
  assert.deepEqual(motet.mock.state.get("project:bench"), { n: 1 });
});
