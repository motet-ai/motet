/**
 * Motet Manage - Workspaces kept running table
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-24
 *
 * Description:
 *     The table of an organization's workspaces kept running, drawn from
 *     what GET /api/v1/workspaces/keep-awake listed: who keeps it running
 *     (by name; the email and id on hover), the chat and its workspace in
 *     the admin's words ("The agent's own code", "Skill pdf"), until when
 *     with the choice it was kept running for, since when, and Stop (asked
 *     once). With none, one quiet line and no table.
 *
 * Dependencies:
 *     - Ant Design: Button, Popconfirm, Table, Tooltip, Typography
 *     - ../../api/keptRunningRules: the wording
 *
 * Usage:
 *     <KeptRunningTable kept={rows} principals={names} loading={false} stopping={null} onStop={stop} />
 *
 * Notes:
 *     - It reads nothing itself (``KeptRunningCard`` does), so a test renders it without a query.
 */
import { Button, Popconfirm, Table, Tooltip, Typography } from "antd";
import {
  choiceWords,
  clockText,
  keptWorkspace,
  shortConversation,
  whoText,
  type KeptRunning,
} from "../../api/keptRunningRules";

const { Text } = Typography;

type Labels = Record<string, { display_name?: string | null; email?: string | null }>;

export function KeptRunningTable({ kept, principals, loading, stopping, onStop, now }: {
  kept: KeptRunning[];
  principals: Labels;
  loading: boolean;
  /** The seat a Stop is under way for. */
  stopping: string | null;
  onStop: (seatId: string) => void;
  /** For tests: the time "today" is judged against. */
  now?: Date;
}) {
  if (kept.length === 0 && !loading) {
    return (
      <Text type="secondary">
        None now. People can keep a chat's workspace running while they are away; each one uses seats like any running
        workspace.
      </Text>
    );
  }
  const columns = [
    {
      title: "Who",
      key: "who",
      render: (_: unknown, row: KeptRunning) => (
        <Tooltip title={[principals[row.approved_by]?.email, row.approved_by].filter(Boolean).join(" · ")}>
          <span>{whoText(row.approved_by, principals)}</span>
        </Tooltip>
      ),
    },
    {
      title: "Chat",
      key: "chat",
      render: (_: unknown, row: KeptRunning) => (
        <span>
          <Tooltip title={row.conversation_id}>
            <Text code copyable={{ text: row.conversation_id }} style={{ fontSize: 11 }}>
              {shortConversation(row.conversation_id)}
            </Text>
          </Tooltip>{" "}
          <Text type="secondary" style={{ fontSize: 12 }}>{keptWorkspace(row)}</Text>
        </span>
      ),
    },
    {
      title: "Until",
      key: "until",
      render: (_: unknown, row: KeptRunning) => (
        <span>
          {clockText(row.ends_at, now)}{" "}
          <Text type="secondary" style={{ fontSize: 12 }}>({choiceWords(row.choice)})</Text>
        </span>
      ),
    },
    { title: "Started", key: "started", render: (_: unknown, row: KeptRunning) => clockText(row.approved_at, now) },
    {
      title: "",
      key: "stop",
      align: "right" as const,
      render: (_: unknown, row: KeptRunning) => (
        <Popconfirm
          title="Stop keeping this workspace running?"
          description="Its job pauses when the organization is next idle. The person's chat says an admin stopped it."
          okText="Stop"
          okButtonProps={{ danger: true }}
          onConfirm={() => onStop(row.seat_id)}
        >
          <Button size="small" danger loading={stopping === row.seat_id}>Stop</Button>
        </Popconfirm>
      ),
    },
  ];
  return (
    <Table
      rowKey="seat_id"
      dataSource={kept}
      columns={columns}
      loading={loading}
      size="small"
      scroll={{ x: "max-content" }}
      pagination={{ pageSize: 20, hideOnSinglePage: true, showSizeChanger: false }}
    />
  );
}
