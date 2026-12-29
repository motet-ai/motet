/**
 * Motet Client - Devices API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     The person's device list is read from GET /api/v1/devices with the
 *     caller's access.
 *
 * Dependencies:
 *     - node:test / node:assert
 *
 * Usage:
 *     npx tsx --test src/api/devices.test.ts
 *
 * Notes:
 *     - fetch is replaced for the test and put back after it.
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { listMyDevices } from "./devices.ts";

const realFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = realFetch;
});

test("the person's devices come from the devices API with their sign-in", async () => {
  const calls: Array<{ url: string; init: RequestInit }> = [];
  const devices = [
    {
      device_id: "d1",
      device_name: "laptop",
      tenant_id: "acme",
      created_at: "2026-12-01T00:00:00Z",
      last_connected_at: null,
      connected: true,
      tools: ["core.device_clipboard_read"],
    },
  ];
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    calls.push({ url, init });
    return new Response(JSON.stringify(devices), { status: 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  assert.deepEqual(await listMyDevices({ headers: { Authorization: "Bearer t" } }), devices);
  assert.equal(calls[0].url, "/api/v1/devices");
  assert.equal(new Headers(calls[0].init.headers).get("Authorization"), "Bearer t");
});
