/**
 * Motet - Chat Explorer - Panel Notice
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-02
 *
 * Description:
 *     The result line at the top of a panel (Files, Memory, Workspace, Send
 *     to support): what the last action did, or why it failed. A success is
 *     green text; a failure with an error is a TurnErrorNotice, and one
 *     without (a partial result, "3 deleted; 1 could not be") is red text.
 *
 * Dependencies:
 *     - Ant Design: Typography for the text lines
 *     - ./TurnErrorNotice: the error notice
 *
 * Usage:
 *     const [notice, setNotice] = useState<Notice | null>(null);
 *     setNotice({ kind: "error", text: "Could not reset the workspace", error: chatTurnErrorFromUnknown(e) });
 *     <PanelNotice notice={notice} />
 *
 * Notes:
 *     - The region is always rendered and polite-live, so a screen reader
 *       announces each new result; it is empty with no notice.
 */
import { Typography } from "antd";
import type { ChatTurnError } from "@motet/client";
import { TurnErrorNotice } from "./TurnErrorNotice";

const { Text } = Typography;

export type Notice = { kind: "success" | "error"; text: string; error?: ChatTurnError };

export function PanelNotice({ notice }: { notice: Notice | null }) {
  return (
    <div aria-live="polite" className="panel-notice">
      {notice?.kind === "success" ? (
        <Text type="success" role="status">
          {notice.text}
        </Text>
      ) : null}
      {notice?.kind === "error" ? (
        notice.error ? <TurnErrorNotice error={notice.error} title={notice.text} /> : <Text type="danger">{notice.text}</Text>
      ) : null}
    </div>
  );
}
