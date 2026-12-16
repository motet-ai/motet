// hosted-demo-ts command: waits, then makes an upcall, for the cancel path:
// after the runtime's cancel, motet.signal is aborted and the next upcall
// rejects with CallCancelled.
import { command, z } from "@motet/sdk";

export const slow = command(
  {
    name: "slow",
    description: "Sleep for a while (watching motet.signal), then read state.",
    input: z.object({ seconds: z.number().min(0).max(120).default(3) }),
    timeoutSeconds: 120,
  },
  async (data, motet) => {
    const aborted = await new Promise<boolean>((resolve) => {
      const timer = setTimeout(() => resolve(false), data.seconds * 1000);
      motet.signal.addEventListener("abort", () => {
        clearTimeout(timer);
        resolve(true);
      }, { once: true });
    });
    console.log(`slow: woke, aborted=${aborted}`);
    try {
      await motet.state.get("runs");
      return { aborted, upcall_after: "ok" };
    } catch (e) {
      console.log(`slow: upcall after cancel rejected with ${(e as Error).constructor.name}`);
      throw e;
    }
  },
);
