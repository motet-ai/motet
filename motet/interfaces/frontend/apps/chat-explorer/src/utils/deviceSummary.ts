/**
 * Motet - Chat Explorer - Device summary
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     The words the header's device indicator shows for the person's
 *     devices: what a device shares, from the device tools it offered
 *     (files, commands, the clipboard, processes), whether it is connected
 *     or when it last was, and the one line for the whole list.
 *
 * Dependencies:
 *     - @motet/client: the MyDevice the devices API answers
 *
 * Usage:
 *     sharedLabels(["core.device_file_read", "core.device_shell"]); // ["Files", "Commands"]
 *     sharedLabels(null);                // null: not known until the device is first used
 *     deviceState(device, Date.now());   // "Connected" | "Last connected 3 hours ago" | "Never connected"
 *     devicesHeadline(devices);          // "laptop is connected" | "No device connected"
 *
 * Notes:
 *     - A connected device comes first in ``sortedDevices``, then by name.
 *     - ``CONNECT_COMMAND`` is the one command that connects a machine; the
 *       indicator shows it when no device is connected.
 */
import type { MyDevice } from "@motet/client";

/** The command a person runs in a terminal to connect their computer. */
export const CONNECT_COMMAND = "motet device connect";

const SHARED: Array<{ label: string; prefix: string }> = [
  { label: "Files", prefix: "core.device_file_" },
  { label: "Commands", prefix: "core.device_shell" },
  { label: "Clipboard", prefix: "core.device_clipboard_" },
  { label: "Processes", prefix: "core.device_process_" },
];

/** What a device shares, in a person's words, from the device tools it offers; null while that is not known. */
export function sharedLabels(tools: string[] | null): string[] | null {
  if (tools === null) return null;
  return SHARED.filter(({ prefix }) => tools.some((t) => t.startsWith(prefix))).map(({ label }) => label);
}

function ago(ms: number): string {
  const minutes = Math.floor(ms / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? "" : "s"} ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} hour${hours === 1 ? "" : "s"} ago`;
  const days = Math.floor(hours / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

/** Whether a device is connected, or when it last was. */
export function deviceState(device: MyDevice, now: number): string {
  if (device.connected) return "Connected";
  const last = device.last_connected_at ? Date.parse(device.last_connected_at) : NaN;
  return Number.isNaN(last) ? "Never connected" : `Last connected ${ago(Math.max(0, now - last))}`;
}

/** Connected devices first, then by name. */
export function sortedDevices(devices: MyDevice[]): MyDevice[] {
  return [...devices].sort(
    (a, b) => Number(b.connected) - Number(a.connected) || a.device_name.localeCompare(b.device_name),
  );
}

/** One line for the whole list: which device an agent can use now, or that none is connected. */
export function devicesHeadline(devices: MyDevice[]): string {
  const connected = sortedDevices(devices).filter((d) => d.connected);
  if (connected.length === 0) return "No device connected";
  if (connected.length === 1) return `${connected[0].device_name} is connected`;
  return `${connected.length} devices are connected`;
}
