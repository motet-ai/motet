/**
 * Motet - Chat Explorer - Background Calls
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     One line above the composer that says how many tool calls the agent
 *     started without waiting are still running, so a turn that has
 *     nothing else to show is seen to be waiting for them. Each call's own
 *     row is in Activity.
 *
 * Dependencies:
 *     - Ant Design: Typography
 *     - @motet/client: countText
 *
 * Usage:
 *     <BackgroundCalls count={backgroundCalls} />
 *
 * Notes:
 *     - ``backgroundCallCount`` (@motet/client) counts them from the messages
 */
import React from "react";
import { Typography } from "antd";
import { countText } from "@motet/client";

export function BackgroundCalls({ count }: { count: number }): React.ReactElement | null {
  if (count <= 0) return null;
  return (
    <Typography.Text type="secondary" className="background-calls" role="status">
      {countText(count, "tool call")} running in the background
    </Typography.Text>
  );
}
