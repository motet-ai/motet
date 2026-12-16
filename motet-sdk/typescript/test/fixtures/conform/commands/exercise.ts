// The conformance bundle's command: one call that makes many upcalls through the TypeScript context.
import { command, z } from "@motet/sdk";

import { echo } from "../tools/echo.ts";

export const double = command(
  { name: "double", description: "Double a number.", input: z.object({ n: z.number() }) },
  async (data) => ({ n: data.n * 2 }),
);

export const fails = command(
  { name: "fails", description: "Always throws.", input: z.object({}) },
  async () => {
    throw new RangeError("out of range");
  },
);

export default command(
  { name: "exercise", description: "Make one of each kind of upcall.", input: z.object({ label: z.string() }), timeout_seconds: 60 },
  async (data, motet) => {
    const out: Record<string, unknown> = { replaying: await motet.replaying() };
    out.stored = await motet.state.set("label", data.label, { ttl_seconds: 600 });
    out.label = await motet.state.get("label");
    out.keys = await motet.state.keys("la");
    out.deleted = await motet.state.delete("label");
    const fact = await motet.memory.store(`The label is ${data.label}`, { kind: "knowledge" });
    out.factStored = Boolean(fact);
    out.facts = (await motet.memory.recall({ query: data.label, limit: 3, include_superseded: false })).length;
    out.models = (await motet.models.list()).length;
    out.inferred = Boolean(await motet.models.infer({
      provider: "stub", model_name: "stub", messages: [{ role: "user", content: "hi" }], max_tokens: 16, temperature: 0,
    }));
    out.tools = Array.isArray(await motet.tools.list());
    out.toolResult = await motet.tools.execute(echo.name, { text: "hi" });
    out.double = await motet.do(double, { n: 21 });
    out.maybe = await motet.maybe("conform.fails", {});
    out.join = await motet.join([[double, { n: 1 }], ["conform.double", { n: 2 }]], { timeout_seconds: 30 });
    out.apply = await motet.apply(double, [{ n: 3 }, { n: 4 }]);
    out.commands = await motet.commands.list({ bundle_id: "conform" });
    const artifactId = await motet.artifacts.put(new TextEncoder().encode("hello bytes"), { content_type: "text/plain" });
    out.artifact = Boolean(artifactId);
    out.range = Array.from((await motet.artifacts.getRange(artifactId, 0, 5)) as Uint8Array);
    out.meta = Boolean(await motet.artifacts.getMetadata(artifactId));
    out.listed = (await motet.artifacts.list({ limit: 5 })).length;
    out.removed = await motet.artifacts.delete(artifactId);
    out.conversations = Array.isArray(await motet.conversations.list({ limit: 5 }));
    motet.publishEvent({ kind: "label_seen", data: { label: data.label } });
    motet.streamToken("tok");
    motet.toolOutput("live line\n");
    motet.log("info", "exercised", { label: data.label });
    motet.addWarning("a warning from TypeScript");
    return out;
  },
);
