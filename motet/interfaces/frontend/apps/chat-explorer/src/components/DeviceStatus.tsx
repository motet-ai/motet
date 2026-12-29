/**
 * Motet - Chat Explorer - Device status
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     The header's device indicator: a laptop button with a dot while one
 *     of the person's own devices is connected, so they can tell at a
 *     glance whether their agents can act on their computer. Its popover
 *     lists their devices (connected or when each last was, and what each
 *     shares: files, commands, the clipboard, processes) and, with none
 *     connected, the one command that connects this computer, ready to
 *     copy.
 *
 * Dependencies:
 *     - Ant Design: Badge, Button, Popover, Tag, Tooltip, Typography
 *     - @ant-design/icons: LaptopOutlined
 *     - @motet/client: listMyDevices, chatTurnErrorFromUnknown
 *     - ../hooks/usePanel: usePolling (stops while the page is hidden)
 *     - ../utils/deviceSummary: the words shown
 *
 * Usage:
 *     <DeviceStatus headers={headers} />
 *
 * Notes:
 *     - The list loads when the header mounts, every minute while the page
 *       shows, and again each time the popover opens.
 *     - A list that cannot be read shows the cause in the popover and no
 *       dot; the indicator never guesses that a device is connected.
 *     - What a device shares is known once the organization's broker has
 *       held its link (its first use); before that the row shows no tags.
 *     - Devices are registered and started from the command line; this
 *       only reads them.
 */
import { useCallback, useRef, useState } from "react";
import { Badge, Button, Popover, Tag, Tooltip, Typography } from "antd";
import { LaptopOutlined } from "@ant-design/icons";
import { chatTurnErrorFromUnknown, listMyDevices, type MyDevice } from "@motet/client";

import { usePolling } from "../hooks/usePanel";
import { CONNECT_COMMAND, deviceState, devicesHeadline, sharedLabels, sortedDevices } from "../utils/deviceSummary";

const { Paragraph, Text } = Typography;

const REFRESH_MS = 60_000;

export interface DeviceStatusProps {
  /** The signed-in person's request headers. */
  headers: Record<string, string>;
}

function DeviceList({ devices, error }: { devices: MyDevice[] | null; error: string | null }) {
  if (error) return <Text type="danger">Your devices could not be read: {error}</Text>;
  if (devices === null) return <Text type="secondary">Loading…</Text>;
  const anyConnected = devices.some((d) => d.connected);
  const now = Date.now();
  return (
    <div className="device-status-list">
      {sortedDevices(devices).map((d) => {
        const shared = sharedLabels(d.tools);
        return (
          <div key={d.device_id} className="device-status-row">
            <Badge status={d.connected ? "success" : "default"} />
            <div className="device-status-row-text">
              <Text strong>{d.device_name}</Text>
              <Text type="secondary"> · {deviceState(d, now)}</Text>
              <div>
                {shared === null ? null : shared.length ? (
                  shared.map((label) => <Tag key={label}>{label}</Tag>)
                ) : d.connected ? (
                  <Text type="secondary">Shares nothing yet</Text>
                ) : null}
              </div>
            </div>
          </div>
        );
      })}
      {!anyConnected ? (
        <div className="device-status-connect">
          <Text>
            {devices.length
              ? "None of your devices is connected, so your agents cannot act on your computer."
              : "Your agents can work with files, programs and the clipboard on your own computer once you connect it."}
          </Text>
          <Text type="secondary"> In a terminal on that computer, run:</Text>
          <Paragraph code copyable className="device-status-command">
            {CONNECT_COMMAND}
          </Paragraph>
        </div>
      ) : null}
    </div>
  );
}

export function DeviceStatus({ headers }: DeviceStatusProps) {
  const [devices, setDevices] = useState<MyDevice[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const headersRef = useRef(headers);
  headersRef.current = headers;

  const load = useCallback(async () => {
    try {
      setDevices(await listMyDevices({ headers: headersRef.current }));
      setError(null);
    } catch (e) {
      setError(chatTurnErrorFromUnknown(e).message);
    }
  }, []);

  usePolling(true, load, REFRESH_MS);

  const connected = !error && (devices ?? []).some((d) => d.connected);
  const headline = error ? "Your devices could not be read" : devicesHeadline(devices ?? []);
  return (
    <Popover
      trigger="click"
      placement="bottomRight"
      title="Your devices"
      content={<DeviceList devices={devices} error={error} />}
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) void load();
      }}
    >
      {/* The tooltip would lie over the open popover, which says the same and more. */}
      <Tooltip title={headline} open={open ? false : undefined}>
        <Button
          type="text"
          aria-label={`Your devices: ${headline}`}
          aria-haspopup="dialog"
          icon={
            <Badge dot={connected} status="success" offset={[-2, 2]}>
              <LaptopOutlined />
            </Badge>
          }
        />
      </Tooltip>
    </Popover>
  );
}
