// hosted-demo-ts command: formats rows as a plain-text table (hosted-demo's
// format_table in TypeScript), prints a line and warns, which reach the
// seat logs tagged with the call's command id.
import { command, z } from "@motet/sdk";

export const formatTable = command(
  {
    name: "format_table",
    description: "Format rows as a plain-text table.",
    input: z.object({
      rows: z.array(z.array(z.union([z.string(), z.number(), z.boolean(), z.null()]))).default([["a", 1], ["b", 2]])
        .describe("Table rows"),
      headers: z.array(z.string()).default(["name", "value"]).describe("Column headers"),
    }),
    timeoutSeconds: 30,
  },
  async (data, _motet) => {
    console.log(`format_table: ${data.rows.length} rows, ${data.headers.length} headers`);
    console.warn(`formatting ${data.rows.length} rows`);
    return { table: render(data.headers, data.rows), worker_bundle: process.env.MOTET_WORKER_BUNDLE_ID ?? "" };
  },
);

function render(headers: string[], rows: unknown[][]): string {
  const cells = rows.map((r) => r.map((c) => (c === null ? "" : String(c))));
  const widths = headers.map((h, i) => Math.max(h.length, ...cells.map((r) => (r[i] ?? "").length)));
  const numeric = headers.map((_, i) => rows.every((r) => typeof r[i] === "number"));
  const pad = (s: string, i: number) => (numeric[i] ? s.padStart(widths[i]) : s.padEnd(widths[i]));
  const line = (r: string[]) => r.map((c, i) => pad(c, i)).join("  ").trimEnd();
  return [line(headers), widths.map((w) => "-".repeat(w)).join("  "), ...cells.map(line)].join("\n");
}

export function onWake(): void {
  console.log(`HOSTED_DEMO_TS_WAKE worker=${process.env.MOTET_WORKER_ID ?? ""}`);
}

export function onHibernate(): void {
  console.log(`HOSTED_DEMO_TS_HIBERNATE worker=${process.env.MOTET_WORKER_ID ?? ""}`);
}
