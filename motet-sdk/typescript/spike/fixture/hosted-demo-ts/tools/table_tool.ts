// hosted-demo-ts tool: the table_tool of hosted-demo in TypeScript.
import { tool, z } from "@motet/sdk";

export const tableTool = tool(
  {
    name: "table_tool",
    description: "Count the rows and columns of a table the model passes.",
    input: z.object({ rows: z.array(z.array(z.string())).min(1).describe("The table's rows") }),
    category: "data",
    keywords: ["table", "rows"],
  },
  async ({ rows }) => ({ rows: rows.length, columns: Math.max(...rows.map((r) => r.length)) }),
);
