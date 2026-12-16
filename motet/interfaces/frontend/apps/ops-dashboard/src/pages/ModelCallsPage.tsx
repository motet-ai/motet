/**
 * Motet - Ops Dashboard - Model calls page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-28
 *
 * Description:
 *     Cost › Model calls: the scope's latest model calls from
 *     GET /api/v1/cost/events (the last 200, newest first, 20 a page). Each
 *     row is when (UTC, local time on hover), the model, what it cost
 *     ("unpriced" for a model with no price, never $0), whose key paid
 *     (own key or the platform's), what was billed, the prompt-cache
 *     savings, tokens in and out (reasoning on hover), cache reads and
 *     writes, the organization (for "All organizations"), the person, and
 *     the task and command it was part of.
 *
 * Dependencies:
 *     - ../api/cost: fetchCostEvents, costKeys, costScope
 *     - ../components/PrincipalName: people by name from the API's ``principals``
 *
 * Usage:
 *     <Route path="/cost/calls" element={<ModelCallsPage scope={scope} authority={authority} />} />
 *
 * Notes:
 *     - Task and command ids open the task flow for an admin; for anyone
 *       else they open the Audit filtered to that task. Links keep the
 *       page's scope.
 *     - Refetches when the cost record changes (records.changed), else
 *       polls.
 */
import { Link } from "react-router-dom";
import { Card, Table, Tag, Tooltip, Typography } from "antd";
import { UnorderedListOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { costKeys, costScope, fetchCostEvents, type CostEvent } from "../api/cost";
import { formatUtc } from "../api/costRules";
import type { PrincipalLabels } from "../api/principals";
import { scopedPath } from "../api/scope";
import { PrincipalName } from "../components/PrincipalName";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { CostHeader, LoadErrors } from "./cost/parts";

const { Text } = Typography;

/** How many of the latest calls the page reads. */
const CALLS = 200;

function shortId(id: string) {
  return <Text code style={{ fontSize: 9, color: "inherit" }}>{id.slice(0, 8)}...</Text>;
}

export function ModelCallsPage({ scope, authority }: { scope: Scope; authority: Authority }) {
  const tenantId = costScope(scope);
  const { every } = useRecordsRefetch(["cost"], [["cost-events"]]);
  const events = useQuery({
    queryKey: costKeys.events(tenantId),
    queryFn: () => fetchCostEvents(tenantId, CALLS),
    refetchInterval: every(5000),
  });
  const rows = events.data?.events ?? [];
  const labels: PrincipalLabels = events.data?.principals ?? {};

  const admin = authority.platformAdmin || authority.tenantAdmin;
  /** Where a task or command id leads: the task flow for an admin, else the Audit for that task. */
  const taskLink = (taskId: string, commandId?: string) =>
    admin ? scopedPath("/task-flow", scope, { taskId, commandId }) : scopedPath("/activity/audit", scope, { taskId });
  const taskLinkTitle = admin ? "Open in task flow" : "Show this task's commands in Audit";

  const columns = [
    {
      title: "Time (UTC)",
      dataIndex: "timestamp",
      key: "timestamp",
      width: 170,
      sorter: (a: CostEvent, b: CostEvent) => new Date(a.timestamp || 0).getTime() - new Date(b.timestamp || 0).getTime(),
      defaultSortOrder: "descend" as const,
      render: (ts: string) =>
        ts ? (
          <Tooltip title={`${new Date(ts).toLocaleString()} (your time)`}>
            <span>{formatUtc(ts)}</span>
          </Tooltip>
        ) : (
          "—"
        ),
    },
    {
      title: "Model",
      key: "model",
      width: 120,
      ellipsis: true,
      sorter: (a: CostEvent, b: CostEvent) => `${a.provider}/${a.model}`.localeCompare(`${b.provider}/${b.model}`),
      render: (_: unknown, record: CostEvent) => (
        <Tooltip title={`${record.provider}/${record.model}`}>
          <Text code style={{ fontSize: 11 }}>{record.model}</Text>
        </Tooltip>
      ),
    },
    {
      title: "Cost",
      dataIndex: "cost_usd",
      key: "cost_usd",
      width: 100,
      sorter: (a: CostEvent, b: CostEvent) => (a.cost_usd || 0) - (b.cost_usd || 0),
      render: (c: number | null) =>
        c === null || c === undefined ? (
          <Tooltip title="No catalog or organization price for this model: the cost is unknown, not free">
            <Text type="secondary" style={{ fontSize: 11 }}>unpriced</Text>
          </Tooltip>
        ) : (
          <Text type="success">${c.toFixed(6)}</Text>
        ),
    },
    {
      title: "Key",
      dataIndex: "key_source",
      key: "key_source",
      width: 90,
      filters: [
        { text: "Own key", value: "tenant" },
        { text: "Platform key", value: "platform" },
      ],
      onFilter: (value: unknown, record: CostEvent) =>
        value === "platform" ? record.key_source === "platform" : !!record.key_source && record.key_source !== "platform",
      render: (source?: string) =>
        !source ? (
          <Text type="secondary" style={{ fontSize: 11 }}>—</Text>
        ) : source === "platform" ? (
          <Tag style={{ fontSize: 11 }}>platform</Tag>
        ) : (
          <Tag color="blue" style={{ fontSize: 11 }}>own key</Tag>
        ),
    },
    {
      title: "Billed",
      dataIndex: "billed_usd",
      key: "billed_usd",
      width: 90,
      render: (b: number | null) =>
        b === null || b === undefined ? <Text type="secondary" style={{ fontSize: 11 }}>—</Text> : <Text style={{ fontSize: 11 }}>${b.toFixed(6)}</Text>,
    },
    {
      title: "Savings",
      dataIndex: "cache_savings_usd",
      key: "cache_savings_usd",
      width: 90,
      sorter: (a: CostEvent, b: CostEvent) => (a.cache_savings_usd || 0) - (b.cache_savings_usd || 0),
      render: (savings: number | null) =>
        savings && savings > 0 ? (
          <Tooltip title="USD saved vs full price from prompt-cache hits">
            <Text type="success" style={{ fontSize: 11 }}>${savings.toFixed(6)}</Text>
          </Tooltip>
        ) : (
          <Text type="secondary" style={{ fontSize: 11 }}>—</Text>
        ),
    },
    {
      title: "Tokens",
      key: "tokens",
      width: 100,
      sorter: (a: CostEvent, b: CostEvent) => ((a.prompt_tokens || 0) + (a.output_tokens || 0)) - ((b.prompt_tokens || 0) + (b.output_tokens || 0)),
      render: (_: unknown, record: CostEvent) => {
        const prompt = record.prompt_tokens || 0;
        const output = record.output_tokens || 0;
        const reasoning = record.reasoning_tokens || 0;
        return (
          <Tooltip title={`In: ${prompt.toLocaleString()}, Out: ${output.toLocaleString()}, Reasoning: ${reasoning.toLocaleString()}`}>
            <Text style={{ fontSize: 11 }}>{(prompt + output).toLocaleString()}</Text>
          </Tooltip>
        );
      },
    },
    {
      title: "Cache read",
      dataIndex: "cache_read_tokens",
      key: "cache_read_tokens",
      width: 90,
      sorter: (a: CostEvent, b: CostEvent) => (a.cache_read_tokens || 0) - (b.cache_read_tokens || 0),
      render: (cached: number) => (cached ? <Tag color="green" style={{ fontSize: 10 }}>{cached.toLocaleString()}</Tag> : "—"),
    },
    {
      title: "Cache write",
      dataIndex: "cache_creation_tokens",
      key: "cache_creation_tokens",
      width: 95,
      sorter: (a: CostEvent, b: CostEvent) => (a.cache_creation_tokens || 0) - (b.cache_creation_tokens || 0),
      render: (created: number) => (created ? <Tag color="blue" style={{ fontSize: 10 }}>{created.toLocaleString()}</Tag> : "—"),
    },
    {
      title: "Organization",
      dataIndex: "tenant_id",
      key: "tenant_id",
      width: 110,
      ellipsis: true,
      sorter: (a: CostEvent, b: CostEvent) => (a.tenant_id || "").localeCompare(b.tenant_id || ""),
      render: (tid: string) =>
        tid ? (
          <Tooltip title={tid}>
            <Text code style={{ fontSize: 10 }}>{tid.length > 14 ? `${tid.slice(0, 12)}…` : tid}</Text>
          </Tooltip>
        ) : (
          <Text type="secondary" style={{ fontSize: 10 }}>—</Text>
        ),
    },
    {
      title: "Person",
      dataIndex: "principal_id",
      key: "principal_id",
      width: 150,
      ellipsis: true,
      sorter: (a: CostEvent, b: CostEvent) => (a.principal_id || "").localeCompare(b.principal_id || ""),
      render: (pid: string) => <PrincipalName id={pid} labels={labels} fontSize={11} />,
    },
    {
      title: "Task",
      dataIndex: "task_id",
      key: "task_id",
      width: 100,
      render: (id: string) =>
        id ? (
          <Tooltip title={`${taskLinkTitle}: ${id}`}>
            <Link to={taskLink(id)}>{shortId(id)}</Link>
          </Tooltip>
        ) : (
          "—"
        ),
    },
    {
      title: "Command",
      dataIndex: "command_id",
      key: "command_id",
      width: 100,
      render: (_: string, record: CostEvent) => {
        const commandId = record.command_id;
        if (!commandId) return <Text type="secondary" style={{ fontSize: 10 }}>—</Text>;
        if (!record.task_id) return <Tooltip title={commandId}>{shortId(commandId)}</Tooltip>;
        return (
          <Tooltip title={`${taskLinkTitle}: ${commandId}`}>
            <Link to={taskLink(record.task_id, commandId)}>{shortId(commandId)}</Link>
          </Tooltip>
        );
      },
    },
  ];

  return (
    <div>
      <CostHeader
        title="Model calls"
        icon={<UnorderedListOutlined />}
        subtitle="Each model call: what it cost, whose key paid, its tokens, and the task it was part of"
        tenantId={tenantId}
        updatedAt={events.dataUpdatedAt}
      />
      <LoadErrors errors={[["Model calls", events.error]]} />
      <Card size="small">
        <Table
          dataSource={rows}
          columns={columns}
          rowKey="event_id"
          loading={events.isLoading}
          pagination={{ pageSize: 20, showSizeChanger: false }}
          size="small"
          scroll={{ x: "max-content" }}
          locale={{ emptyText: "No model calls recorded yet" }}
        />
        {events.data?.has_more && (
          <Text type="secondary" style={{ display: "block", textAlign: "center", marginTop: 8, fontSize: 11 }}>
            Showing the latest {rows.length} calls
          </Text>
        )}
      </Card>
    </div>
  );
}
