// The host test's bundle: a body that waits on an upcall, one that swallows a suspension, and one that returns.
import { command, z } from "@motet/sdk";

export const waits = command(
  { name: "waits", description: "Make one upcall and return after it.", input: z.object({}) },
  async (_data, motet) => {
    try {
      await motet.state.get("k");
    } catch {
      // swallowed on purpose: a cancelled call still gets no reply
    }
    return { returned: true };
  },
);

export const swallows = command(
  { name: "swallows", description: "Catch a suspension and return anyway.", input: z.object({}), resumable: true },
  async (_data, motet) => {
    try {
      await motet.do("core.echo", {}, { suspend: true });
    } catch {
      // the wrong thing to do: the host answers Suspended all the same
    }
    return { returned: true };
  },
);

export const plain = command(
  { name: "plain", description: "Return its input.", input: z.object({ x: z.number() }) },
  async (data) => ({ x: data.x }),
);
