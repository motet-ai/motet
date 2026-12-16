// The conformance bundle's tool and event handler.
import { handler, tool, z } from "@motet/sdk";

export const echo = tool(
  {
    name: "echo",
    description: "Echo the text back. Use it to test tool calls; it returns {text}.",
    input: z.object({ text: z.string().min(1) }),
    keywords: ["echo", "test"],
    expose_to_agents: false,
  },
  async (params) => ({ text: params.text }),
);

export const seen = handler(
  { name: "seen", events: ["conform.label_seen"], batch: 5 },
  async (events, motet) => {
    await motet.state.set("seen", events.events.length);
  },
);
