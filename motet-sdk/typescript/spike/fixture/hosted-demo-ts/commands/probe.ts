// hosted-demo-ts command: one pass over the upcalls the spike covers: state,
// models.infer (the stand-in's stub), events.observe with a publish of the
// bundle's own event, and a binary artifact round trip ($bytes attachments).
import { command, z } from "@motet/sdk";

export const probe = command(
  {
    name: "probe",
    description: "Exercise state, models, events and attachments; report what came back.",
    input: z.object({
      text: z.string().default("hello from TypeScript"),
      blob_bytes: z.number().int().min(0).max(80 * 1024 * 1024).default(1024),
    }),
    timeoutSeconds: 60,
  },
  async (data, motet) => {
    const runs = (((await motet.state.get("runs")) as number | null) ?? 0) + 1;
    await motet.state.set("runs", runs);

    const answer = await motet.models.infer({
      provider: "anthropic", modelName: "claude-sonnet-5-5", messages: [{ role: "user", content: data.text }], maxTokens: 64,
    });

    const observation = await motet.observeEvents(["hosted-demo-ts.probe_ran"]);
    motet.events.publish({ kind: "probe_ran", data: { runs } });
    let seen: Record<string, any> | null = null;
    for await (const event of observation) {
      seen = event;
      break; // leaving the loop sends events.unobserve
    }

    const blob = new Uint8Array(data.blob_bytes);
    for (let i = 0; i < blob.length; i += 1) blob[i] = i % 251;
    const artifactId = await motet.artifacts.put(blob, { contentType: "application/octet-stream", kind: "probe" });
    const back = (await motet.artifacts.get(artifactId)) as Uint8Array;
    const slice = await motet.artifacts.getRange(artifactId, 10, 20);

    return {
      runs,
      model: { content: answer?.content ?? null, stub: answer?.stub ?? null },
      event: seen ? { kind: seen.kind, runs: seen.data?.runs, publisher: seen.provenance?.publisher } : null,
      artifact: {
        id: artifactId,
        bytes_sent: blob.length,
        bytes_back: back instanceof Uint8Array ? back.length : null,
        same: back instanceof Uint8Array && back.length === blob.length && back.every((b, i) => b === blob[i]),
        range: Array.from(slice),
      },
      echo_bytes: new Uint8Array([1, 2, 3]),
    };
  },
);
