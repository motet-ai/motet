// hosted-demo-ts command: a resumable body that waits on another command with
// suspend: true. `swallow` catches the suspension, which a body must not do;
// the host still ends the call as Suspended.
import { command, isControlError, z } from "@motet/sdk";

export const suspendProbe = command(
  {
    name: "suspend_probe",
    description: "Wait on core.echo with a suspended wait; optionally swallow the suspension.",
    input: z.object({ swallow: z.boolean().default(false) }),
    resumable: true,
  },
  async (data, motet) => {
    try {
      const echoed = await motet.do("core.echo", { text: "hi" }, { suspend: true });
      return { echoed };
    } catch (e) {
      if (data.swallow) return { swallowed: true, control: isControlError(e) };
      throw e;
    }
  },
);
