/**
 * Motet - Ops Dashboard - MCP Server Review Table
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     The table a tenant admin reviews an MCP server's tools in, for the
 *     organization's own servers (``TenantServerDrawer``) and for gallery
 *     servers (``GalleryDrawer``): each tool on or off, its name with what
 *     changed since the last review and the server's hints (read-only,
 *     destructive, too large to offer), its description, and its rule
 *     (each call waits for approval, or runs).
 *
 * Usage:
 *     <ReviewToolsTable rows={rows} changeOf={changeOf} onChange={(name, patch) => ...} />
 *
 * Notes:
 *     - ``onChange`` gets a row's name and the fields to change; the drawer keeps the rows.
 */
import { Select, Space, Switch, Table, Tag, Typography } from "antd";
import type { TablePaginationConfig } from "antd";
import type { ChangeKind, ReviewedTool } from "../../api/tenantServers";
import { changeWord } from "../../api/tenantServerRules";

const { Text, Paragraph } = Typography;

interface Props {
  rows: ReviewedTool[];
  changeOf?: Record<string, ChangeKind>;
  onChange: (name: string, patch: Partial<ReviewedTool>) => void;
  pagination?: false | TablePaginationConfig;
}

export function ReviewToolsTable({ rows, changeOf = {}, onChange, pagination = false }: Props) {
  const columns = [
    {
      title: "On",
      key: "on",
      width: 60,
      render: (_: unknown, row: ReviewedTool) => (
        <Switch size="small" checked={row.state === "offered"} disabled={row.state === "unfit"}
          onChange={(on) => onChange(row.name, { state: on ? "offered" : "off" })} />
      ),
    },
    {
      title: "Tool",
      key: "tool",
      render: (_: unknown, row: ReviewedTool) => (
        <Space orientation="vertical" size={2} style={{ width: "100%" }}>
          <Space size={4} wrap>
            <Text code>{row.name}</Text>
            {changeOf[row.name] && <Tag color="gold">{changeWord(changeOf[row.name])}</Tag>}
            {row.annotations?.readOnlyHint === true && <Tag>read-only</Tag>}
            {row.annotations?.destructiveHint === true && <Tag color="red">destructive</Tag>}
            {row.state === "unfit" && <Tag color="default">too large to offer</Tag>}
          </Space>
          <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 0 }}
            ellipsis={{ rows: 2, expandable: true, symbol: "more" }}>
            {row.description || "No description"}
          </Paragraph>
        </Space>
      ),
    },
    {
      title: "Each call",
      key: "rule",
      width: 170,
      render: (_: unknown, row: ReviewedTool) => (
        <Select size="small" style={{ width: 160 }} value={row.rule} disabled={row.state !== "offered"}
          onChange={(rule) => onChange(row.name, { rule })}
          options={[{ value: "approve", label: "waits for approval" }, { value: "none", label: "runs" }]} />
      ),
    },
  ];

  return <Table rowKey="name" size="small" dataSource={rows} columns={columns} pagination={pagination} />;
}
