// hosted-demo-ts command: times the bundle process's upcalls from inside the process, for the latency bench: a
// round trip that touches nothing (motet.replaying) and one that reads the bundle's state; and reports the
// process's resident set.
import { command, z } from "@motet/sdk";

export const upcallBench = command(
  {
    name: "upcall_bench",
    description: "Time the upcall round trip: the median seconds per call, for a bare round trip and for a state read.",
    input: z.object({ count: z.number().int().min(1).max(1000).default(50).describe("Upcalls per kind") }),
    timeout_seconds: 60,
  },
  async (data, motet) => {
    const bare: number[] = [];
    for (let i = 0; i < data.count; i += 1) {
      const started = performance.now();
      await motet.replaying();
      bare.push((performance.now() - started) / 1000);
    }
    await motet.state.set("bench", { n: 1 });
    const state: number[] = [];
    for (let i = 0; i < data.count; i += 1) {
      const started = performance.now();
      await motet.state.get("bench");
      state.push((performance.now() - started) / 1000);
    }
    bare.sort((a, b) => a - b);
    state.sort((a, b) => a - b);
    return {
      count: data.count,
      round_trip_median_seconds: bare[Math.floor(bare.length / 2)],
      round_trip_min_seconds: bare[0],
      state_get_median_seconds: state[Math.floor(state.length / 2)],
      process_rss_mib: Math.round((process.memoryUsage().rss / 1048576) * 10) / 10,
      in_process: false,
    };
  },
);
