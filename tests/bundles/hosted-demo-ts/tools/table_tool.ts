// hosted-demo-ts tool: formats rows as a plain-text table.
import { tool, z } from "@motet/sdk";

import { renderTable } from "../commands/format_table.ts";

export const tableTool = tool(
  {
    name: "table_tool",
    description: "Format rows as a plain-text table (hosted-demo-ts bundle). Returns {table, worker_bundle}.",
    input: z.object({
      rows: z.array(z.array(z.union([z.string(), z.number(), z.boolean(), z.null()]))).default([["a", 1], ["b", 2]])
        .describe("Table rows"),
      headers: z.array(z.string()).default(["name", "value"]).describe("Column headers"),
    }),
    category: "formatting",
    keywords: ["table", "format"],
  },
  async (params) => ({ table: renderTable(params.headers, params.rows), worker_bundle: process.env.MOTET_WORKER_BUNDLE_ID ?? "" }),
);
