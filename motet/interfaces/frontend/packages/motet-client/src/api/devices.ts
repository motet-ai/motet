/**
 * Motet Client - Devices API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     The signed-in person's devices (GET /api/v1/devices): the machines of
 *     their own that their agents can act on through the device runtime.
 *     Each says whether it is connected now and which device tools it
 *     offered the last time it was used, which is what its owner shares.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { listMyDevices } from "@motet/client";
 *
 *     const devices = await listMyDevices(access);
 *     devices.filter((d) => d.connected); // the ones an agent can use now
 *
 * Notes:
 *     - Only the person's own devices are listed, never another person's.
 *     - A device is registered and started from the command line
 *       (``motet device connect``); this client only reads.
 */

import { apiJson, type AccessSource } from "./access.ts";

/** The API's ``DeviceInfo``: one of the person's devices. */
export type MyDevice = {
  device_id: string;
  device_name: string;
  tenant_id: string;
  /** ISO 8601. */
  created_at: string;
  /** ISO 8601; null when it never connected. */
  last_connected_at?: string | null;
  /** A relay holds its link now: the person's agents can use it. */
  connected: boolean;
  /**
   * The device tools it offered the last time the organization's broker held its link
   * (core.device_file_read ...); null before that: a device is connected before its first use.
   */
  tools: string[] | null;
};

/** The signed-in person's registered devices. */
export function listMyDevices(access: AccessSource): Promise<MyDevice[]> {
  return apiJson<MyDevice[]>(access, "/api/v1/devices");
}
