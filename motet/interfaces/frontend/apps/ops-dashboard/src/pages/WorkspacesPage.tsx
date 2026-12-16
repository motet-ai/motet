/**
 * Motet - Admin Dashboard - Workspaces Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-18
 *
 * Description:
 *     Operator view of workspaces: one row per conversation workspace
 *     ``(tenant_id, conversation_id)``, skill workspace (with
 *     ``bundle_id`` and ``skill_name``) or fresh workspace still alive, each
 *     a seat with a persistent volume, running, hibernated or stopped.
 *     Mirrors the InstanceManagersPage shape (header card with counts and
 *     the retirement TTL, table with expandable details). Each row shows
 *     the disk use its workspace reported at its last call (used of its
 *     limit), when that call was, and when the idle pass discards it, and
 *     what its volume takes on its host. Accounts names the Lockbox
 *     entries a workspace's code was given at its last call (its proxy
 *     adds that person's credential, and its network is open through that
 *     proxy); names only. Below the table, each
 *     organization's workspace storage (used against its storage, with
 *     the organization's own lower limit when one is in scope: PUT
 *     /api/v1/tenants/{id}/workspace-storage) and, for a platform admin,
 *     each host's volumes.
 *
 *     Observability only: lifecycle actions (release, discard) belong to the
 *     idle pass and the CLI, and a workspace is created by the first
 *     core.code_shell or core.skill_shell call that needs it.
 *
 *     Data source:
 *     - GET /api/v1/workspaces (JWT required).
 */
import {
  Typography,
  Card,
  Table,
  Tag,
  Alert,
  Statistic,
  Tooltip,
  Badge,
  Space,
  Descriptions,
  Collapse,
  Empty,
  Switch,
  InputNumber,
  Button,
} from "antd";
import { useMutation, useQuery } from "@tanstack/react-query";
import { message } from "../antdApp";
import {
  ClusterOutlined,
  ContainerOutlined,
} from "@ant-design/icons";
import { useState } from "react";
import { getAuthHeaders } from "../api/http";
import { formatBytes } from "../api/peopleFileRules";
import { accountNames, accountsNote } from "../api/workspaceAccountRules";
import { scopedUrl } from "../api/scope";
import type { Scope } from "../hooks/useScope";

const { Title, Text } = Typography;

interface WorkspaceEntry {
  tenant_id: string;
  conversation_id: string;
  bundle_id: string;
  skill_name: string;
  image_stack: string;
  /** The Lockbox entries its code was given at its last call, by name. */
  accounts?: string[];
  seat_id: string;
  state: string;
  image: string;
  volume_id: string;
  size_class: string;
  snapshot_id: string;
  endpoint: string | null;
  owner: string | null;
  host_id: string;
  held_bytes: number | null;
  created_at: number;
  last_active_at: number;
  idle_seconds: number;
  used_bytes: number | null;
  limit_bytes: number | null;
  last_call_at: number | null;
  retires_at: number | null;
}

interface WorkspacesConfig {
  retire_ttl_seconds: number;
}

interface TenantStorage {
  used_bytes: number;
  storage_bytes: number;
}

interface HostVolumes {
  volumes: number;
  held_bytes: number;
}

interface WorkspacesResponse {
  status: string;
  config: WorkspacesConfig;
  tenants: Record<string, number>;
  workspaces: WorkspaceEntry[];
  storage: Record<string, TenantStorage>;
  hosts: Record<string, HostVolumes>;
  timestamp: number;
}

async function fetchWorkspaces(scope: Scope): Promise<WorkspacesResponse> {
  const headers = getAuthHeaders();
  const response = await fetch(
    scopedUrl("/api/v1/workspaces", { tenantId: scope.tenantId, projectId: null }),
    { headers },
  );
  if (!response.ok) {
    throw new Error(`Failed to fetch workspaces: ${response.status}`);
  }
  return (await response.json()) as WorkspacesResponse;
}

function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h`;
  return `${Math.round(seconds / 86400)}d`;
}

/** PUT /api/v1/tenants/{id}/workspace-storage: the organization's own limit in GiB (0 for its plan). */
async function setWorkspaceStorageLimit(tenantId: string, limitGib: number): Promise<void> {
  const response = await fetch(`/api/v1/tenants/${encodeURIComponent(tenantId)}/workspace-storage`, {
    method: "PUT",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ limit_gib: limitGib }),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(String(body.detail || `HTTP ${response.status}`));
  }
}

/** The organization's own limit on its workspace storage: at most its plan; 0 restores the plan. */
function StorageLimit({ tenantId, onChanged }: { tenantId: string; onChanged: () => void }) {
  const [gib, setGib] = useState<number | null>(null);
  const change = useMutation({
    mutationFn: (value: number) => setWorkspaceStorageLimit(tenantId, value),
    onSuccess: (_, value) => {
      message.success(value ? `Workspace storage limited to ${value} GiB` : "Workspace storage follows the plan");
      setGib(null);
      onChanged();
    },
    onError: (err) => message.error(err instanceof Error ? err.message : String(err)),
  });
  return (
    <Space size={8}>
      <Text type="secondary" style={{ fontSize: 12 }}>Limit (GiB, 0 for the plan)</Text>
      <InputNumber size="small" min={0} precision={0} value={gib} onChange={(v) => setGib(v)} style={{ width: 90 }} />
      <Button size="small" disabled={gib === null} loading={change.isPending} onClick={() => gib !== null && change.mutate(gib)}>
        Set
      </Button>
    </Space>
  );
}

function UsageCell({ record }: { record: WorkspaceEntry }) {
  if (record.used_bytes == null || !record.limit_bytes) {
    return <Text type="secondary">—</Text>;
  }
  const percent = Math.round((100 * record.used_bytes) / record.limit_bytes);
  const text = `${formatBytes(record.used_bytes)} / ${formatBytes(record.limit_bytes)}`;
  return (
    <Tooltip title={`${percent}% of /scratch, at the last call`}>
      <Text type={percent > 80 ? "warning" : undefined} style={{ fontSize: 12 }}>
        {text}
      </Text>
    </Tooltip>
  );
}

function RetiresCell({ retiresAt }: { retiresAt: number | null }) {
  if (retiresAt == null) {
    return (
      <Tooltip title="Running: it is released when its organization is idle, and its retirement time starts then.">
        <Text type="secondary" style={{ fontSize: 12 }}>released when idle</Text>
      </Tooltip>
    );
  }
  return (
    <Tooltip title={new Date(retiresAt * 1000).toLocaleString()}>
      <Text style={{ fontSize: 12 }}>in {formatDuration(retiresAt - Date.now() / 1000)}</Text>
    </Tooltip>
  );
}

function StateTag({ state }: { state: string }) {
  if (state === "running") {
    return <Tag color="success">running</Tag>;
  }
  if (state === "hibernated") {
    return (
      <Tooltip title="Hibernated: its memory and volume are kept, and the next call restores the seat.">
        <Tag color="default">hibernated</Tag>
      </Tooltip>
    );
  }
  if (state === "stopped") {
    return (
      <Tooltip title="Stopped: its volume is kept, and the next call starts the seat again on it.">
        <Tag color="default">stopped</Tag>
      </Tooltip>
    );
  }
  return <Tag color="processing">{state}</Tag>;
}

function IdleBadge({ idleSeconds, ttl }: { idleSeconds: number; ttl: number }) {
  const fraction = ttl > 0 ? idleSeconds / ttl : 0;
  if (fraction >= 0.9) {
    return <Badge status="warning" text={<span>{formatDuration(idleSeconds)}</span>} />;
  }
  if (fraction >= 0.5) {
    return <Badge status="processing" text={<span>{formatDuration(idleSeconds)}</span>} />;
  }
  return <Badge status="success" text={<span>{formatDuration(idleSeconds)}</span>} />;
}

function WorkspaceExpandedRow({ record }: { record: WorkspaceEntry }) {
  const items = [
    {
      key: "identity",
      label: "Identity",
      children: (
        <Descriptions size="small" column={2} bordered>
          <Descriptions.Item label="tenant_id">
            <Text code>{record.tenant_id}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="conversation_id">
            <Text code>{record.conversation_id}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="bundle_id">
            <Text code>{record.bundle_id}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="skill_name">
            <Text code>{record.skill_name}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="image_stack">
            <Tag color="geekblue">{record.image_stack}</Tag>
          </Descriptions.Item>
          <Descriptions.Item label="image">
            <Text code style={{ fontSize: 11 }}>{record.image || "—"}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="seat_id">
            <Text code style={{ fontSize: 11 }}>{record.seat_id}</Text>
          </Descriptions.Item>
        </Descriptions>
      ),
    },
    {
      key: "seat",
      label: "Seat",
      children: (
        <Descriptions size="small" column={2} bordered>
          <Descriptions.Item label="state">
            <StateTag state={record.state} />
          </Descriptions.Item>
          <Descriptions.Item label="volume">
            <Text code style={{ fontSize: 11 }}>{record.volume_id || "—"}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="size class">
            {record.size_class ? <Tag>{record.size_class}</Tag> : "—"}
          </Descriptions.Item>
          <Descriptions.Item label="wakes from">
            <Text code style={{ fontSize: 11 }}>{record.snapshot_id || "—"}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="link">
            <Text code style={{ fontSize: 11 }}>{record.endpoint ?? "—"}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="created">
            {new Date(record.created_at * 1000).toLocaleString()}
          </Descriptions.Item>
          <Descriptions.Item label="last active">
            {new Date(record.last_active_at * 1000).toLocaleString()}
          </Descriptions.Item>
          <Descriptions.Item label="idle for">
            {formatDuration(record.idle_seconds)}
          </Descriptions.Item>
          <Descriptions.Item label="last call">
            {record.last_call_at ? new Date(record.last_call_at * 1000).toLocaleString() : "—"}
          </Descriptions.Item>
          <Descriptions.Item label="retires">
            {record.retires_at ? new Date(record.retires_at * 1000).toLocaleString() : "released when idle"}
          </Descriptions.Item>
          <Descriptions.Item label="/scratch">
            <UsageCell record={record} />
          </Descriptions.Item>
          <Descriptions.Item label="host">
            <Text code style={{ fontSize: 11 }}>{record.host_id || "—"}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="held on host">
            {record.held_bytes != null ? formatBytes(record.held_bytes) : "—"}
          </Descriptions.Item>
          <Descriptions.Item label="owner">
            <Tooltip title="The worker seat that last ensured this workspace.">
              <Text code style={{ fontSize: 11 }}>{record.owner ?? "—"}</Text>
            </Tooltip>
          </Descriptions.Item>
        </Descriptions>
      ),
    },
  ];

  return <Collapse items={items} size="small" ghost defaultActiveKey={["identity", "seat"]} />;
}

export function WorkspacesPage({ scope }: { scope: Scope }) {
  const [autoRefresh, setAutoRefresh] = useState(true);
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["workspaces", scope.tenantId],
    queryFn: () => fetchWorkspaces(scope),
    refetchInterval: autoRefresh ? 3000 : false,
  });

  const workspaces = data?.workspaces ?? [];
  const config = data?.config;
  const tenants = data?.tenants ?? {};
  const storage = data?.storage ?? {};
  const hosts = data?.hosts ?? {};

  const total = workspaces.length;
  const runningCount = workspaces.filter((w) => w.state === "running").length;
  const tenantCount = Object.keys(tenants).length;
  const retireTtl = config?.retire_ttl_seconds ?? 7 * 24 * 3600;

  const columns = [
    {
      title: "Organization",
      dataIndex: "tenant_id",
      key: "tenant_id",
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) => a.tenant_id.localeCompare(b.tenant_id),
      render: (id: string) => <Text code style={{ fontSize: 12 }}>{id}</Text>,
    },
    {
      title: "Conversation",
      dataIndex: "conversation_id",
      key: "conversation_id",
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) => a.conversation_id.localeCompare(b.conversation_id),
      render: (id: string) => (
        <Tooltip title={id}>
          <Text code style={{ fontSize: 11 }}>
            {id.length > 24 ? id.slice(0, 24) + "…" : id}
          </Text>
        </Tooltip>
      ),
    },
    {
      title: "Bundle",
      dataIndex: "bundle_id",
      key: "bundle_id",
      width: 140,
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) => a.bundle_id.localeCompare(b.bundle_id),
      render: (id: string) => <Text code style={{ fontSize: 11 }}>{id}</Text>,
    },
    {
      title: "Skill",
      dataIndex: "skill_name",
      key: "skill_name",
      width: 140,
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) => a.skill_name.localeCompare(b.skill_name),
      render: (name: string) => <Text code style={{ fontSize: 11 }}>{name}</Text>,
    },
    {
      title: "Image Stack",
      dataIndex: "image_stack",
      key: "image_stack",
      width: 150,
      render: (stack: string) => <Tag color="geekblue">{stack}</Tag>,
    },
    {
      title: "Accounts",
      dataIndex: "accounts",
      key: "accounts",
      width: 130,
      render: (accounts: string[] | undefined, record: WorkspaceEntry) => {
        const names = accountNames(accounts);
        return names.length > 0 ? (
          <Tooltip title={accountsNote(names, record.skill_name)}>
            <Space size={4} wrap>
              {names.map((name) => <Tag key={name} color="gold">{name}</Tag>)}
            </Space>
          </Tooltip>
        ) : (
          <Text type="secondary">-</Text>
        );
      },
    },
    {
      title: "State",
      dataIndex: "state",
      key: "state",
      width: 100,
      filters: [
        { text: "Running", value: "running" },
        { text: "Hibernated", value: "hibernated" },
        { text: "Stopped", value: "stopped" },
      ],
      onFilter: (value: any, record: WorkspaceEntry) => record.state === value,
      render: (state: string) => <StateTag state={state} />,
    },
    {
      title: "Idle",
      key: "idle_seconds",
      width: 110,
      align: "right" as const,
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) => a.idle_seconds - b.idle_seconds,
      defaultSortOrder: "ascend" as const,
      render: (_: any, record: WorkspaceEntry) => (
        <IdleBadge idleSeconds={record.idle_seconds} ttl={retireTtl} />
      ),
    },
    {
      title: "Used",
      key: "used_bytes",
      width: 150,
      align: "right" as const,
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) => (a.used_bytes ?? -1) - (b.used_bytes ?? -1),
      render: (_: any, record: WorkspaceEntry) => <UsageCell record={record} />,
    },
    {
      title: "Last call",
      key: "last_call_at",
      width: 100,
      align: "right" as const,
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) => (a.last_call_at ?? 0) - (b.last_call_at ?? 0),
      render: (_: any, record: WorkspaceEntry) =>
        record.last_call_at ? (
          <Tooltip title={new Date(record.last_call_at * 1000).toLocaleString()}>
            <Text style={{ fontSize: 12 }}>
              {formatDuration(Date.now() / 1000 - record.last_call_at)} ago
            </Text>
          </Tooltip>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
    {
      title: "Retires",
      key: "retires_at",
      width: 120,
      align: "right" as const,
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) =>
        (a.retires_at ?? Number.MAX_VALUE) - (b.retires_at ?? Number.MAX_VALUE),
      render: (_: any, record: WorkspaceEntry) => <RetiresCell retiresAt={record.retires_at} />,
    },
    {
      title: "Created",
      key: "created_at",
      width: 100,
      align: "right" as const,
      sorter: (a: WorkspaceEntry, b: WorkspaceEntry) => a.created_at - b.created_at,
      render: (_: any, record: WorkspaceEntry) => (
        <Tooltip title={new Date(record.created_at * 1000).toLocaleString()}>
          <Text style={{ fontSize: 12 }}>
            {formatDuration((Date.now() / 1000) - record.created_at)} ago
          </Text>
        </Tooltip>
      ),
    },
  ];

  return (
    <div>
      <div className="page-header">
        <Title level={2}>
          <ContainerOutlined style={{ marginRight: 12 }} />
          Workspaces
        </Title>
        <Text type="secondary">
          Where exec calls run, each a seat with a persistent volume: one per conversation for the
          agent's own code, one per conversation and skill, and fresh ones that last one call. Released
          workspaces (hibernated or stopped) come back at their next call and are discarded after the retirement TTL.
        </Text>
      </div>


      <Card size="small" style={{ marginBottom: 16 }}>
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 16,
          }}
        >
          <Statistic
            title={<Text type="secondary" style={{ fontSize: 11 }}>Workspaces</Text>}
            value={total}
            styles={{ content: { fontSize: 18 } }}
          />
          <Statistic
            title={<Text type="secondary" style={{ fontSize: 11 }}>Running / Released</Text>}
            value={`${runningCount} / ${total - runningCount}`}
            styles={{ content: { fontSize: 18 } }}
          />
          <Statistic
            title={<Text type="secondary" style={{ fontSize: 11 }}>Organizations</Text>}
            value={tenantCount}
            styles={{ content: { fontSize: 18 } }}
          />
          {config && (
            <>
              <Statistic
                title={<Text type="secondary" style={{ fontSize: 11 }}>Retire after</Text>}
                value={formatDuration(config.retire_ttl_seconds)}
                styles={{ content: { fontSize: 18 } }}
              />
            </>
          )}
          <Space size={8}>
            <Text type="secondary" style={{ fontSize: 11 }}>Auto-refresh</Text>
            <Switch checked={autoRefresh} size="small" onChange={setAutoRefresh} />
          </Space>
        </div>
      </Card>

      {error && (
        <Alert
          type="error"
          showIcon
          title="Failed to load workspaces"
          description={error instanceof Error ? error.message : String(error)}
          style={{ marginBottom: 16 }}
          action={<a onClick={() => refetch()}>Retry</a>}
        />
      )}

      <Card size="small">
        {workspaces.length === 0 && !isLoading && !error ? (
          <Empty
            description={
              <Space orientation="vertical" size={4}>
                <Text>No workspaces yet.</Text>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  A workspace is created by the first{" "}
                  <Text code>core.code_shell</Text> or{" "}
                  <Text code>core.skill_shell</Text> call in a conversation.
                  Run one and refresh.
                </Text>
              </Space>
            }
          />
        ) : (
          <Table
            rowKey={(r) => r.seat_id}
            dataSource={workspaces}
            columns={columns}
            loading={isLoading}
            size="small"
            pagination={{
              pageSize: 25,
              hideOnSinglePage: true,
              showSizeChanger: false,
            }}
            expandable={{
              expandedRowRender: (record) => <WorkspaceExpandedRow record={record} />,
              rowExpandable: () => true,
            }}
          />
        )}
      </Card>

      {Object.keys(storage).length > 0 && (
        <Card size="small" style={{ marginTop: 16 }}>
          <Title level={5} style={{ marginTop: 0 }}>Workspace storage</Title>
          <Text type="secondary" style={{ fontSize: 12 }}>
            What each organization's kept workspaces use (at their last calls) against its storage. Past it, a new
            workspace is refused; existing ones keep running.
          </Text>
          {scope.tenantId && (
            <div style={{ marginTop: 8 }}>
              <StorageLimit tenantId={scope.tenantId} onChanged={() => void refetch()} />
            </div>
          )}
          <div style={{ marginTop: 8 }}>
            <Space size={[4, 4]} wrap>
              {Object.entries(storage).map(([t, s]) => (
                <Tag key={t} color={s.used_bytes >= s.storage_bytes ? "error" : undefined}>
                  <Text code style={{ fontSize: 11 }}>{t}</Text>: {formatBytes(s.used_bytes)} / {formatBytes(s.storage_bytes)}
                </Tag>
              ))}
            </Space>
          </div>
        </Card>
      )}

      {Object.keys(hosts).length > 0 && (
        <Card size="small" style={{ marginTop: 16 }}>
          <Title level={5} style={{ marginTop: 0 }}>Volumes by host</Title>
          <Space size={[4, 4]} wrap>
            {Object.entries(hosts).map(([h, v]) => (
              <Tag key={h}>
                <Text code style={{ fontSize: 11 }}>{h}</Text>: {v.volumes} volumes, {formatBytes(v.held_bytes)}
              </Tag>
            ))}
          </Space>
        </Card>
      )}

      {tenantCount > 0 && (
        <Card size="small" style={{ marginTop: 16 }}>
          <Title level={5} style={{ marginTop: 0 }}>
            <ClusterOutlined style={{ marginRight: 8 }} />
            Per-Organization Cardinality
          </Title>
          <Space size={[4, 4]} wrap>
            {Object.entries(tenants)
              .sort(([, a], [, b]) => b - a)
              .map(([t, n]) => (
                <Tag key={t}>
                  <Text code style={{ fontSize: 11 }}>{t}</Text>: {n}
                </Tag>
              ))}
          </Space>
        </Card>
      )}
    </div>
  );
}
