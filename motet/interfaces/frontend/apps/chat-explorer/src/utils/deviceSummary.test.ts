/**
 * Motet - Chat Explorer - Device summary tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     What the header's device indicator says about the person's devices.
 *
 * Dependencies:
 *     - node:test / node:assert
 *
 * Usage:
 *     npx tsx --test src/utils/deviceSummary.test.ts
 *
 * Notes:
 *     - Times are passed in, so the tests do not depend on the clock.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import type { MyDevice } from "@motet/client";

import { deviceState, devicesHeadline, sharedLabels, sortedDevices } from "./deviceSummary";

const device = (over: Partial<MyDevice>): MyDevice => ({
  device_id: "d1",
  device_name: "laptop",
  tenant_id: "acme",
  created_at: "2026-12-01T00:00:00Z",
  last_connected_at: null,
  connected: false,
  tools: null,
  ...over,
});

test("what a device shares is named from the tools it offers", () => {
  assert.deepEqual(sharedLabels([]), []);
  assert.equal(sharedLabels(null), null); // connected, not used yet: what it shares is not known
  assert.deepEqual(sharedLabels(["core.device_clipboard_read", "core.device_clipboard_write"]), ["Clipboard"]);
  assert.deepEqual(
    sharedLabels(["core.device_process_control", "core.device_shell", "core.device_file_grep", "core.other"]),
    ["Files", "Commands", "Processes"],
  );
});

test("a device is connected, was last connected some time ago, or never was", () => {
  const now = Date.parse("2026-12-28T12:00:00Z");
  assert.equal(deviceState(device({ connected: true, last_connected_at: "2026-12-01T00:00:00Z" }), now), "Connected");
  assert.equal(deviceState(device({}), now), "Never connected");
  assert.equal(deviceState(device({ last_connected_at: "2026-12-28T11:59:40Z" }), now), "Last connected just now");
  assert.equal(deviceState(device({ last_connected_at: "2026-12-28T11:59:00Z" }), now), "Last connected 1 minute ago");
  assert.equal(deviceState(device({ last_connected_at: "2026-12-28T09:00:00Z" }), now), "Last connected 3 hours ago");
  assert.equal(deviceState(device({ last_connected_at: "2026-12-26T09:00:00Z" }), now), "Last connected 2 days ago");
});

test("the headline names the connected device, and connected devices come first", () => {
  const off = device({ device_id: "a", device_name: "desktop" });
  const on = device({ device_id: "b", device_name: "laptop", connected: true });
  assert.equal(devicesHeadline([]), "No device connected");
  assert.equal(devicesHeadline([off]), "No device connected");
  assert.equal(devicesHeadline([off, on]), "laptop is connected");
  assert.equal(devicesHeadline([on, device({ device_id: "c", device_name: "mini", connected: true })]), "2 devices are connected");
  assert.deepEqual(sortedDevices([off, on]).map((d) => d.device_name), ["laptop", "desktop"]);
});
