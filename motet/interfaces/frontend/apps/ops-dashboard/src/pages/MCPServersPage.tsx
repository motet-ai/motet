/**
 * Motet - Admin Dashboard - MCP Servers Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     One row per MCP server an organization installed or disabled
 *     (weather, playwright, google_workspace, …): running, not started (a
 *     server's seat starts on its first call) or disabled.
 *
 *     Data source: GET /api/v1/mcp/servers (JWT required). Restart (end
 *     the server's running seats; its next call starts a new one), Disable
 *     and Enable POST to /api/v1/mcp/servers/{id}/{action}?tenant_id=… for
 *     the row's organization and need the platform role; the Organization
 *     and Seats columns, the seat list and those actions show to the
 *     platform role only (``platformOnly``): for anyone else the API sends
 *     a server's state, tools and a short last error, without the seats
 *     behind it.
 *
 *     An organization's admin also sees the servers the organization added
 *     itself, above the health table (``mcp/TenantServersCard``): Add MCP
 *     server, Review and Review changes, Replace key, Remove; and the
 *     gallery of servers it may install from their publishers
 *     (``mcp/GalleryCard``): Install, Review update, Remove. A platform
 *     admin picks an organization to see its servers.
 */
import { Typography, Card, Table, Tag, Alert, Statistic, Tooltip, Badge, Space, Descriptions, Collapse, Empty, Button, Popconfirm } from "antd";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { ApiOutlined, CheckCircleOutlined, PauseCircleOutlined } from "@ant-design/icons";
import { getAuthHeaders } from "../api/http";
import { scopedUrl } from "../api/scope";
import { mcpStateWord } from "../api/vocabulary";
import type { Scope } from "../hooks/useScope";
import type { Authority } from "@motet/ui-common";
import { forReader } from "../components/controlRules";
import { GalleryCard } from "./mcp/GalleryCard";
import { TenantServersCard } from "./mcp/TenantServersCard";
import type { ServerHealth } from "../api/tenantServerRules";

const { Title, Text } = Typography;

interface MCPServerEntry {
  service_id: string;
  tenant_id: string;
  status: string;
  healthy: boolean;
  transport: string;
  visibility?: string | null;
  lifecycle_duration?: string | null;
  state_model?: string | null;
  auth_type: string;
  instance_count: number;
  instance_ids: string[];
  last_error?: string | null;
  failed_instances?: number;
  needs_sign_in?: number;
  last_ready_at?: number | null;
  last_removed_at?: number | null;
  tool_names: string[];
  tool_count: number;
  updated_at: number;
  disabled: boolean;
}

interface MCPServersResponse {
  status: string;
  servers: MCPServerEntry[];
  timestamp: number;
}


async function fetchServers(scope: Scope): Promise<MCPServerEntry[]> {
  const response = await fetch(scopedUrl("/api/v1/mcp/servers", scope), { headers: getAuthHeaders() });
  if (!response.ok) {
    throw new Error(`Failed to fetch MCP servers: ${response.status}`);
  }
  const data: MCPServersResponse = await response.json();
  if (data.status !== "success") {
    throw new Error("API returned error status");
  }
  return data.servers || [];
}

async function postAction(tenantId: string, serviceId: string, action: "restart" | "disable" | "enable"): Promise<void> {
  // The row's own organization: the action names it, and none is assumed.
  const url = `/api/v1/mcp/servers/${encodeURIComponent(serviceId)}/${action}?tenant_id=${encodeURIComponent(tenantId)}`;
  const response = await fetch(url, { method: "POST", headers: getAuthHeaders() });
  if (!response.ok) {
    const text = await response.text();
    throw new Error(text || `Action failed: ${response.status}`);
  }
}

function formatTime(ts?: number | null): string {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString();
}

const BADGE_STATUS: Record<string, "success" | "processing" | "error" | "warning" | "default"> = {
  running: "success",
  failed: "error",
};

function statusBadge(status: string) {
  return <Badge status={BADGE_STATUS[status] ?? "default"} text={mcpStateWord(status)} />;
}

function statusIcon(status: string) {
  switch (status) {
    case "running":
      return <CheckCircleOutlined style={{ color: "#52c41a" }} />;
    case "failed":
      return <ApiOutlined style={{ color: "#ff4d4f" }} />;
    case "disabled":
      return <PauseCircleOutlined style={{ color: "#999" }} />;
    default:
      return <ApiOutlined />;
  }
}

function ExpandedRow({ record, platformAdmin }: { record: MCPServerEntry; platformAdmin: boolean }) {
  return (
    <Collapse
      size="small"
      ghost
      defaultActiveKey={["meta", "instances"]}
      items={forReader([
        {
          key: "meta",
          label: "Isolation & auth",
          children: (
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label="visibility">{record.visibility || "—"}</Descriptions.Item>
              <Descriptions.Item label="lifecycle">{record.lifecycle_duration || "—"}</Descriptions.Item>
              <Descriptions.Item label="state_model">{record.state_model || "—"}</Descriptions.Item>
              <Descriptions.Item label="auth">{record.auth_type}</Descriptions.Item>
              <Descriptions.Item label="last ready">{formatTime(record.last_ready_at)}</Descriptions.Item>
              <Descriptions.Item label="last removed">{formatTime(record.last_removed_at)}</Descriptions.Item>
              <Descriptions.Item label="last error" span={2}>
                {record.last_error || "—"}
              </Descriptions.Item>
            </Descriptions>
          ),
        },
        {
          // The seats behind a server are the operator's; the API sends none to anyone else.
          key: "instances",
          platformOnly: true,
          label: `Running seats (${record.instance_ids.length})`,
          children: record.instance_ids.length ? (
            <Space wrap>
              {record.instance_ids.map((id) => (
                <Tag key={id} style={{ fontSize: 11 }}>{id}</Tag>
              ))}
            </Space>
          ) : (
            <Text type="secondary">No running seat: one starts on the server's next call</Text>
          ),
        },
        {
          key: "tools",
          label: `Tools (${record.tool_count})`,
          children: record.tool_names.length ? (
            <Space wrap>
              {record.tool_names.map((n) => (
                <Tag key={n}>{n}</Tag>
              ))}
            </Space>
          ) : (
            <Text type="secondary">The installed version stores no tools</Text>
          ),
        },
      ], { platformAdmin })}
    />
  );
}

interface MCPServersPageProps {
  scope: Scope;
  authority: Authority;
}

export function MCPServersPage({ scope, authority }: MCPServersPageProps) {
  const queryClient = useQueryClient();
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["mcp-servers", scope.tenantId, scope.projectId],
    queryFn: () => fetchServers(scope),
    refetchInterval: 2000,
  });
  const servers = data || [];

  const action = useMutation({
    mutationFn: ({ tenantId, serviceId, op }: { tenantId: string; serviceId: string; op: "restart" | "disable" | "enable" }) =>
      postAction(tenantId, serviceId, op),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["mcp-servers"] }),
  });

  const healthById: Record<string, ServerHealth> = Object.fromEntries(
    servers.filter((s) => !scope.tenantId || s.tenant_id === scope.tenantId).map((s) => [s.service_id, {
      status: s.status, last_error: s.last_error, disabled: s.disabled,
      failed_instances: s.failed_instances, needs_sign_in: s.needs_sign_in,
    }]));
  const running = servers.filter((s) => s.status === "running").length;
  const notStarted = servers.filter((s) => s.status === "not_started").length;
  // Every organization's servers are listed: say whose each one is.
  const everyOrganization = authority.platformAdmin && !scope.tenantId;
  const disabled = servers.filter((s) => s.disabled || s.status === "disabled").length;

  const columns = [
    {
      title: "Service",
      dataIndex: "service_id",
      key: "service_id",
      sorter: (a: MCPServerEntry, b: MCPServerEntry) => a.service_id.localeCompare(b.service_id),
      render: (id: string) => <Text code style={{ fontSize: 12 }}>{id}</Text>,
    },
    ...(everyOrganization ? [{
      title: "Organization",
      dataIndex: "tenant_id",
      key: "tenant_id",
      width: 160,
      sorter: (a: MCPServerEntry, b: MCPServerEntry) => (a.tenant_id || "").localeCompare(b.tenant_id || ""),
      render: (tenantId?: string) => tenantId || "—",
    }] : []),
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      width: 140,
      filters: [
        { text: "Running", value: "running" },
        { text: "Not started", value: "not_started" },
        { text: "Failed to start", value: "failed" },
        { text: "Disabled", value: "disabled" },
      ],
      onFilter: (value: unknown, record: MCPServerEntry) => record.status === value,
      render: (status: string) => (
        <Space size={4}>{statusIcon(status)} {statusBadge(status)}</Space>
      ),
    },
    {
      title: "Transport",
      dataIndex: "transport",
      key: "transport",
      width: 110,
      render: (t: string) => <Tag>{t}</Tag>,
    },
    {
      title: "Last error",
      key: "last_error",
      ellipsis: true,
      render: (_: unknown, record: MCPServerEntry) =>
        record.last_error ? (
          <Tooltip title={record.last_error}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {record.last_error}
            </Text>
          </Tooltip>
        ) : (
          "—"
        ),
    },
    {
      title: "Seats",
      key: "instances",
      platformOnly: true,
      width: 90,
      align: "center" as const,
      render: (_: unknown, record: MCPServerEntry) => (
        <Tag color={record.instance_count ? "success" : "default"}>
          {record.instance_count}
        </Tag>
      ),
    },
    {
      title: "Tools",
      dataIndex: "tool_count",
      key: "tool_count",
      width: 70,
      align: "center" as const,
    },
    {
      title: "Actions",
      key: "actions",
      platformOnly: true,
      width: 220,
      render: (_: unknown, record: MCPServerEntry) => (
        <Space size={4}>
          <Popconfirm
            title={`Restart ${record.service_id}?`}
            onConfirm={() => action.mutate({ tenantId: record.tenant_id, serviceId: record.service_id, op: "restart" })}
          >
            <Button size="small" disabled={record.disabled}>Restart</Button>
          </Popconfirm>
          {record.disabled ? (
            <Button
              size="small"
              onClick={() => action.mutate({ tenantId: record.tenant_id, serviceId: record.service_id, op: "enable" })}
            >
              Enable
            </Button>
          ) : (
            <Popconfirm
              title={`Disable ${record.service_id}?`}
              onConfirm={() => action.mutate({ tenantId: record.tenant_id, serviceId: record.service_id, op: "disable" })}
            >
              <Button size="small">Disable</Button>
            </Popconfirm>
          )}
        </Space>
      ),
    },
  ];

  return (
    <div>
      <div className="page-header">
        <Title level={2}>
          <ApiOutlined style={{ marginRight: 12 }} />
          MCP Servers
        </Title>
        <Text type="secondary">
          The MCP servers agents can use here. Each runs in a seat of its
          own, started on its first call and released when idle.
        </Text>
      </div>

      {authority.tenantAdmin && (scope.tenantId || !authority.platformAdmin) && (
        <>
          <TenantServersCard tenantId={scope.tenantId} health={healthById} />
          <GalleryCard tenantId={scope.tenantId} health={healthById} />
        </>
      )}
      {authority.platformAdmin && !scope.tenantId && (
        <Alert type="info" showIcon style={{ marginBottom: 16 }}
          title="Pick an organization to see the MCP servers it added itself" />
      )}

      <Card size="small" style={{ marginBottom: 16 }}>
        <div style={{ display: "flex", justifyContent: "space-between", flexWrap: "wrap", gap: 16 }}>
          <Statistic title={<Text type="secondary" style={{ fontSize: 11 }}>Running</Text>} value={running} suffix={<Text type="secondary">/ {servers.length}</Text>} styles={{ content: { fontSize: 18, color: "#52c41a" } }} />
          <Statistic title={<Text type="secondary" style={{ fontSize: 11 }}>Not started</Text>} value={notStarted} styles={{ content: { fontSize: 18 } }} />
          <Statistic title={<Text type="secondary" style={{ fontSize: 11 }}>Disabled</Text>} value={disabled} styles={{ content: { fontSize: 18 } }} />
        </div>
      </Card>

      {error && (
        <Alert
          type="error"
          showIcon
          title="Failed to load MCP servers"
          description={error instanceof Error ? error.message : String(error)}
          style={{ marginBottom: 16 }}
          action={<a onClick={() => refetch()}>Retry</a>}
        />
      )}
      {action.isError && (
        <Alert
          type="error"
          showIcon
          title="MCP action failed"
          description={action.error instanceof Error ? action.error.message : String(action.error)}
          style={{ marginBottom: 16 }}
        />
      )}

      <Card size="small">
        {servers.length === 0 && !isLoading && !error ? (
          <Empty
            description={
              <Space orientation="vertical" size={4}>
                <Text>No MCP server is installed.</Text>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  An installed server is listed at once, as not started: its seat starts on its first call.
                </Text>
              </Space>
            }
          />
        ) : (
          <Table
            rowKey={(r) => `${r.tenant_id}:${r.service_id}`}
            dataSource={servers}
            columns={forReader(columns, authority)}
            loading={isLoading}
            size="small"
            pagination={{ pageSize: 25, hideOnSinglePage: true, showSizeChanger: false }}
            expandable={{
              expandedRowRender: (record) => <ExpandedRow record={record} platformAdmin={authority.platformAdmin} />,
            }}
          />
        )}
      </Card>
    </div>
  );
}
