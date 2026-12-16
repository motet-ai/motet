// hosted-demo-ts command: formats rows as a plain-text table and reports the worker that ran it. Its lifecycle
// hooks log when the seat hibernates and wakes; the command prints a line and warns, which reach the tenant's
// seat logs under its command.
import { command, z } from "@motet/sdk";

const Cell = z.union([z.string(), z.number(), z.boolean(), z.null()]);

export const formatTable = command(
  {
    name: "format_table",
    description: "Format rows as a plain-text table.",
    input: z.object({
      rows: z.array(z.array(Cell)).default([["a", 1], ["b", 2]]).describe("Table rows"),
      headers: z.array(z.string()).default(["name", "value"]).describe("Column headers"),
    }),
    timeout_seconds: 30,
  },
  async (data) => {
    console.log(`format_table: ${data.rows.length} rows, ${data.headers.length} headers`);
    console.warn(`formatting ${data.rows.length} rows`);
    return { table: renderTable(data.headers, data.rows), worker_bundle: process.env.MOTET_WORKER_BUNDLE_ID ?? "" };
  },
);

/** The rows under their headers: text columns left-aligned, numeric ones right-aligned, a dashed rule between. */
export function renderTable(headers: string[], rows: unknown[][]): string {
  const cells = rows.map((r) => headers.map((_, i) => (r[i] === null || r[i] === undefined ? "" : String(r[i]))));
  const widths = headers.map((h, i) => Math.max(h.length, ...cells.map((r) => r[i].length)));
  const numeric = headers.map((_, i) => rows.length > 0 && rows.every((r) => typeof r[i] === "number"));
  const line = (r: string[]) => r.map((c, i) => (numeric[i] ? c.padStart(widths[i]) : c.padEnd(widths[i]))).join("  ").trimEnd();
  return [line(headers), widths.map((w) => "-".repeat(w)).join("  "), ...cells.map(line)].join("\n");
}

export function onHibernate(): void {
  console.log(`HOSTED_DEMO_TS_HIBERNATE worker=${process.env.MOTET_WORKER_ID ?? ""}`);
}

export function onWake(): void {
  console.log(`HOSTED_DEMO_TS_WAKE worker=${process.env.MOTET_WORKER_ID ?? ""}`);
}
