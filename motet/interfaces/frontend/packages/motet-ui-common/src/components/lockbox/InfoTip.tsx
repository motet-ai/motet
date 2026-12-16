/**
 * Motet UI Common - Info Tip
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     The small info icon the Lockbox screens put beside a row: the row
 *     answers the person's question at a glance, and what explains it
 *     (where an entry is sent, what a level means, why the organization
 *     refuses a use) is one hover or one tap away. The text is also the
 *     icon's accessible name, so a screen reader reads it in place.
 *
 * Dependencies:
 *     - antd: Tooltip
 *     - @ant-design/icons: InfoCircleOutlined
 *
 * Usage:
 *     <InfoTip text="Tools published by acme. Its code can send it only to api.github.com." />
 *     <InfoTip text={["All my projects", "Added by acme · sent to api.crm.example"]} />
 *
 * Notes:
 *     - Nothing is drawn for empty text.
 *     - Several lines are joined with a space in the accessible name and
 *       shown one a line in the tooltip.
 *     - The JSX import source is named in this file so a test in another
 *       package (Chat Explorer's) compiles it the same way.
 */
/** @jsxRuntime automatic */
/** @jsxImportSource react */
import { Tooltip } from "antd";
import { InfoCircleOutlined } from "@ant-design/icons";

export interface InfoTipProps {
  /** What the icon explains: one string, or one fact a line. */
  text: string | string[];
}

export function InfoTip({ text }: InfoTipProps) {
  const lines = (Array.isArray(text) ? text : [text]).filter(Boolean);
  if (!lines.length) return null;
  return (
    <Tooltip title={<div style={{ maxWidth: 320 }}>{lines.map((line) => <div key={line}>{line}</div>)}</div>}>
      <InfoCircleOutlined className="lockbox-info" tabIndex={0} aria-label={lines.join(" ")}
        style={{ color: "rgba(128, 128, 128, 0.85)", cursor: "help", fontSize: 12 }} />
    </Tooltip>
  );
}
