/**
 * Motet Client - Schedules and Workflows API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     The requests the person's schedule and workflow lists and actions send.
 *     Run: npx tsx --test src/api/automations.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  deleteSchedule, deleteWorkflow, mySchedules, myWorkflows, shareWorkflow, suspendSchedule,
} from "./automations.ts";

test("the lists ask for the person's own and the actions name the item", async () => {
  const seen: Array<{ url: string; method: string }> = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init: RequestInit) => {
    seen.push({ url, method: init.method ?? "GET" });
    return new Response(JSON.stringify({ schedules: [], registered_workflows: [] }), { status: 200 });
  }) as typeof fetch;
  try {
    await mySchedules({ headers: {} });
    await myWorkflows({ headers: {} });
    await suspendSchedule({ headers: {} }, "s 1");
    await deleteSchedule({ headers: {} }, "s1");
    await deleteWorkflow({ headers: {} }, "user.acme.digest");
    await shareWorkflow({ headers: {} }, "user.acme.digest", true);
  } finally {
    globalThis.fetch = original;
  }
  assert.deepEqual(seen, [
    { url: "/api/v1/schedules?mine=true&limit=100", method: "GET" },
    { url: "/api/v1/workflows?mine=true", method: "GET" },
    { url: "/api/v1/schedules/s%201/suspend", method: "POST" },
    { url: "/api/v1/schedules/s1/delete", method: "DELETE" },
    { url: "/api/v1/workflows/user.acme.digest", method: "DELETE" },
    { url: "/api/v1/workflows/user.acme.digest/share", method: "POST" },
  ]);
});
