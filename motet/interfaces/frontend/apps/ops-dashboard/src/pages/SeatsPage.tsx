/**
 * Motet Manage - Seats page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-24
 *
 * Description:
 *     The one view of the machines that run an organization's work. Each
 *     seat row is the seat registry's intent, what its host last reported,
 *     and its live readiness joined by seat id (state, load, the components
 *     it serves), with the name Manage gives its kind: Core, Operator,
 *     Media, Bundle, Device broker, MCP server or Workspace. An MCP server
 *     row names its server; a device broker row lists the organization's
 *     devices its relay holds now.
 *
 *     A platform admin also sees the platform workers (each member's
 *     heartbeat, lanes, backlog, loop lag, memory and command check, and
 *     what waits on the role's streams), and a banner when a host is lost or the hosts are on different bake stamps, which
 *     links to Infrastructure › Hosts (./HostsPage.tsx; the snapshot
 *     inventory is ./SnapshotsPage.tsx). With an organization selected: its
 *     idle marker against its TTL, Ensure and Release.
 *
 *     A tenant admin sees its own organization's seats, without hosts,
 *     snapshots, links or vault leases, its ready and desired workers, its idle marker, and Ensure.
 *
 *     Both see an organization's seat budget (./seats/SeatBudgetCard.tsx):
 *     what its running seats hold against it, by kind and package, and
 *     the seats refused at it this week; and its workspaces kept running
 *     while the rest of it sleeps (./seats/KeptRunningCard.tsx): who, which
 *     chat, until and since when, with Stop.
 *
 *     Data source:
 *     - GET  /api/v1/seats?tenant_id=…            (platform)
 *     - GET  /api/v1/seats/hosts                  (platform; the banner, shared with Hosts)
 *     - GET  /api/v1/seats/platform               (platform)
 *     - GET  /api/v1/tenants/{id}/seats           (platform, or tenant-admin of the tenant)
 *     - GET  /api/v1/tenants/{id}/seats/budget    (platform, or tenant-admin of the tenant)
 *     - POST /api/v1/tenants/{id}/seats/ensure    (platform, or tenant-admin of the tenant)
 *     - POST /api/v1/tenants/{id}/seats/release   (platform)
 *     - GET / DELETE /api/v1/workspaces/keep-awake (platform, or tenant-admin of the tenant; KeptRunningCard)
 */
import {
  Alert,
  Badge,
  Button,
  Card,
  Descriptions,
  Empty,
  Popconfirm,
  Select,
  Space,
  Statistic,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { useQuery } from "@tanstack/react-query";
import { ClusterOutlined, DeploymentUnitOutlined, LaptopOutlined } from "@ant-design/icons";
import { useCallback, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import type { Authority } from "@motet/ui-common";
import { getAuthHeaders, getJson, HttpError } from "../api/http";
import { scopedPath } from "../api/scope";
import { SeatBudgetCard } from "./seats/SeatBudgetCard";
import { KeptRunningCard } from "./seats/KeptRunningCard";
import { hostsQuery } from "../api/seats";
import { fmtSeconds, hostProblemLine, hostProblems } from "../api/seatRules";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";

const { Title, Text } = Typography;

type Observed = "running" | "missing" | "unknown" | "hibernated" | "stopped";

interface SeatLive {
  state: string;
  active_commands: number;
  max_concurrency: number;
  serves: string[];
  heartbeat_age_seconds: number | null;
  motet_version?: string | null;
}

interface SeatDevice {
  device_id: string;
  principal_id: string;
  device_name: string;
}

interface SeatRow {
  seat_id: string;
  role: string;
  label: string;
  tenant_id: string;
  host_id: string;
  owner: string;
  service_id: string;
  instance_key: string;
  snapshot_host: string;
  snapshot_id: string;
  snapshot_pushed?: boolean;
  link: { host?: string; port?: number; http_port?: number } | null;
  size_class: string;
  slots: number;
  state: string;
  generation: number;
  created_at: number;
  updated_at: number;
  lease_expires_at: number;
  lease_hard_expires_at: number;
  has_lease: boolean;
  observed: Observed;
  age_seconds: number | null;
  live: SeatLive | null;
  devices?: SeatDevice[];
}

interface PlatformLane {
  budget: number;
  inflight: number;
  peak: number;
}

interface PlatformMember {
  member: string;
  worker_id: string;
  heartbeat_age_seconds: number;
  joined_at: number;
  lanes: Record<string, PlatformLane>;
  backlog: number;
  loop_lag_peak_ms: number | null;
  rss_mib: number | null;
  commands_ok: boolean | null;
  missing_commands: string[];
}

interface PlatformWorkers {
  status: string;
  heartbeat_age_seconds: number | null;
  members_live: number;
  members: PlatformMember[];
  streams: { stream: string; lag: number; pending: number; groups: number }[];
}

interface TenantSeatsView {
  tenant_id: string;
  domain: Record<string, unknown> | null;
  idle_ttl_seconds: number | null;
  idle_since: number | null;
  idle_for_seconds: number | null;
  desired_workers: number;
  ready_workers: string[];
  seats: SeatRow[];
  by_role: Record<string, SeatRow[]>;
}

async function postJson(path: string, body: Record<string, unknown>, timeoutMs: number) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...getAuthHeaders() },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = (payload as { detail?: string; error?: string })?.detail || (payload as { error?: string })?.error;
      throw new Error(detail || `Request failed (${response.status})`);
    }
    return payload as { result?: Record<string, unknown> };
  } finally {
    window.clearTimeout(timer);
  }
}

function postTenantVerb(tenantId: string, verb: "ensure" | "release", body: Record<string, unknown>, timeoutMs: number) {
  return postJson(`/api/v1/tenants/${encodeURIComponent(tenantId)}/seats/${verb}`, body, timeoutMs);
}

const OBSERVED_BADGE: Record<Observed, { status: "success" | "error" | "default" | "processing"; text: string }> = {
  running: { status: "success", text: "running" },
  missing: { status: "error", text: "missing on host" },
  unknown: { status: "default", text: "unknown" },
  hibernated: { status: "processing", text: "hibernated" },
  stopped: { status: "default", text: "stopped" },
};

function linkText(link: SeatRow["link"]): string {
  if (!link?.host) return "—";
  return `${link.host}:${link.port}${link.http_port ? ` (http ${link.http_port})` : ""}`;
}

function SnapshotTag({ record }: { record: SeatRow }) {
  if (!record.snapshot_id || record.state !== "hibernated") return <Text type="secondary">—</Text>;
  return record.snapshot_pushed ? (
    <Tooltip title="In the bucket: the next wake can restore it on any host, which pulls it">
      <Tag color="geekblue">in bucket</Tag>
    </Tooltip>
  ) : (
    <Tooltip title={`Only on ${record.snapshot_host || record.host_id}: the next wake goes there`}>
      <Tag>host only</Tag>
    </Tooltip>
  );
}

function SeatExpandedRow({ record, platform }: { record: SeatRow; platform: boolean }) {
  return (
    <Space orientation="vertical" style={{ width: "100%" }}>
      <Descriptions size="small" column={2} bordered>
        <Descriptions.Item label="Serves">
          {record.live?.serves.length ? (
            <Space wrap size={[4, 4]}>
              {record.live.serves.map((c) => (
                <Tag key={c} color="blue">{c}</Tag>
              ))}
            </Space>
          ) : (
            "—"
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Motet version">{record.live?.motet_version || "—"}</Descriptions.Item>
        <Descriptions.Item label="Service / instance">{record.service_id ? `${record.service_id} ${record.instance_key || ""}` : "—"}</Descriptions.Item>
        <Descriptions.Item label="Owner">{record.owner || "—"}</Descriptions.Item>
        {platform && (
          <>
            <Descriptions.Item label="Snapshot">{record.snapshot_id ? `${record.snapshot_host || "?"} / ${record.snapshot_id}` : "—"}</Descriptions.Item>
            <Descriptions.Item label="Size class">{record.size_class || "host default"}</Descriptions.Item>
            <Descriptions.Item label="Slots">{record.slots || "—"}</Descriptions.Item>
            <Descriptions.Item label="Generation">{record.generation}</Descriptions.Item>
            <Descriptions.Item label="In bucket">{record.snapshot_id ? (record.snapshot_pushed ? "yes: wakes on any host" : "no: wakes on its host") : "—"}</Descriptions.Item>
            <Descriptions.Item label="Link (as handed to the owner)">{linkText(record.link)}</Descriptions.Item>
            <Descriptions.Item label="Vault lease">
              {record.has_lease ? `expires ${new Date(record.lease_expires_at * 1000).toLocaleTimeString()} (hard ${new Date(record.lease_hard_expires_at * 1000).toLocaleString()})` : "none"}
            </Descriptions.Item>
          </>
        )}
        <Descriptions.Item label="Created">{record.created_at ? new Date(record.created_at * 1000).toLocaleString() : "—"}</Descriptions.Item>
        <Descriptions.Item label="Updated">{record.updated_at ? new Date(record.updated_at * 1000).toLocaleString() : "—"}</Descriptions.Item>
      </Descriptions>
      {record.role === "device_broker" && (
        <div>
          <Text strong style={{ marginRight: 8 }}>Linked devices</Text>
          <DevicesList devices={record.devices ?? []} />
        </div>
      )}
    </Space>
  );
}


const KIND_COLOR: Record<string, string> = {
  Chat: "blue",
  Operator: "geekblue",
  Media: "magenta",
  Bundle: "green",
  "Device broker": "cyan",
  "MCP server": "gold",
  Workspace: "lime",
};

const LIVE_COLOR: Record<string, string> = {
  ready: "success",
  accepting: "success",
  busy: "processing",
  starting: "cyan",
  warming: "cyan",
  draining: "warning",
  terminating: "warning",
};

function bundleOf(live: SeatLive | null): string {
  const component = live?.serves.find((c) => c.startsWith("bundle:"));
  return component ? component.slice("bundle:".length) : "";
}

function KindTag({ record }: { record: SeatRow }) {
  const bundle = record.role === "bundle" ? bundleOf(record.live) : "";
  return <Tag color={KIND_COLOR[record.label]}>{bundle ? `${record.label} ${bundle}` : record.label || record.role}</Tag>;
}

function LiveCell({ live }: { live: SeatLive | null }) {
  if (!live) return <Text type="secondary">—</Text>;
  const heartbeat = live.heartbeat_age_seconds == null ? "no heartbeat" : `heartbeat ${live.heartbeat_age_seconds.toFixed(1)}s ago`;
  return (
    <Tooltip title={`Serves ${live.serves.join(", ") || "nothing"}; ${heartbeat}${live.motet_version ? `; Motet ${live.motet_version}` : ""}`}>
      <Space size={4}>
        <Tag color={LIVE_COLOR[live.state] ?? "error"}>{live.state}</Tag>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {live.active_commands}/{live.max_concurrency}
        </Text>
      </Space>
    </Tooltip>
  );
}

function OwnerCell({ record }: { record: SeatRow }) {
  // An MCP server seat has no owner: it shows the server it runs.
  if (record.service_id) return <span>{record.owner ? `${record.service_id} ← ${record.owner}` : record.service_id}</span>;
  if (record.role === "device_broker") {
    const count = record.devices?.length ?? 0;
    return <Text type={count ? undefined : "secondary"}>{count} device{count === 1 ? "" : "s"} linked</Text>;
  }
  return <span>{record.owner || "—"}</span>;
}

function DevicesList({ devices }: { devices: SeatDevice[] }) {
  if (!devices.length) return <Text type="secondary">No device is linked now.</Text>;
  return (
    <Space wrap size={[4, 4]}>
      {devices.map((d) => (
        <Tooltip key={d.device_id} title={`${d.device_id} · ${d.principal_id}`}>
          <Tag icon={<LaptopOutlined />}>{`${d.device_name || d.device_id} (${d.principal_id})`}</Tag>
        </Tooltip>
      ))}
    </Space>
  );
}

const PLATFORM_STATUS_BADGE: Record<string, "success" | "warning" | "error" | "default"> = {
  ok: "success",
  degraded: "warning",
  stale: "warning",
  down: "error",
  unknown: "default",
};

function laneText(lane: PlatformLane | undefined): string {
  return lane ? `${lane.inflight}/${lane.budget} (peak ${lane.peak})` : "—";
}

function PlatformWorkersCard({ data, loading, error }: { data?: PlatformWorkers; loading: boolean; error: unknown }) {
  const columns = [
    { title: "Member", dataIndex: "member", key: "member", render: (v: string) => <Text code>{v}</Text> },
    { title: "Worker", dataIndex: "worker_id", key: "worker_id" },
    {
      title: "Heartbeat",
      dataIndex: "heartbeat_age_seconds",
      key: "heartbeat",
      render: (v: number) => <Tag color={v <= 15 ? "green" : "orange"}>{`${v.toFixed(1)}s ago`}</Tag>,
    },
    { title: "Wake lane", key: "wake", render: (_: unknown, m: PlatformMember) => laneText(m.lanes?.wake) },
    { title: "Control lane", key: "control", render: (_: unknown, m: PlatformMember) => laneText(m.lanes?.control) },
    { title: "Backlog", dataIndex: "backlog", key: "backlog" },
    { title: "Loop lag", dataIndex: "loop_lag_peak_ms", key: "lag", render: (v: number | null) => (v == null ? "—" : `${Math.round(v)} ms`) },
    { title: "Memory", dataIndex: "rss_mib", key: "rss", render: (v: number | null) => (v == null ? "—" : `${Math.round(v)} MiB`) },
    {
      title: "Commands",
      key: "commands",
      render: (_: unknown, m: PlatformMember) =>
        m.commands_ok === false ? (
          <Tooltip title={m.missing_commands.join(", ")}>
            <Tag color="red">{m.missing_commands.length} missing</Tag>
          </Tooltip>
        ) : m.commands_ok ? (
          <Tag color="green">all registered</Tag>
        ) : (
          <Text type="secondary">not checked yet</Text>
        ),
    },
  ];
  return (
    <Card size="small" style={{ marginBottom: 16 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 16, flexWrap: "wrap", marginBottom: 8 }}>
        <Title level={5} style={{ margin: 0 }}>
          <ClusterOutlined style={{ marginRight: 8 }} />
          Platform workers
        </Title>
        {data && <Badge status={PLATFORM_STATUS_BADGE[data.status] ?? "default"} text={`${data.status} · ${data.members_live} live`} />}
        <div style={{ flex: 1 }} />
        <Space size={4} wrap>
          {(data?.streams ?? []).map((s) => (
            <Tooltip key={s.stream} title={`${s.lag} not read by any member yet; ${s.pending} delivered and not acknowledged`}>
              <Tag color={s.lag > 0 ? "orange" : undefined}>
                {s.stream}: {s.lag} waiting · {s.pending} delivered
              </Tag>
            </Tooltip>
          ))}
        </Space>
      </div>
      <Text type="secondary" style={{ fontSize: 12 }}>
        Wakes, releases, publishes and schedule fires run here. A member is live while it renews its lease; each reports every two seconds.
      </Text>
      {error ? (
        <Alert type="error" showIcon style={{ marginTop: 8 }} title="Failed to load the platform workers" description={error instanceof Error ? error.message : String(error)} />
      ) : (
        <Table
          rowKey="member"
          style={{ marginTop: 8 }}
          dataSource={data?.members ?? []}
          columns={columns}
          loading={loading}
          size="small"
          scroll={{ x: "max-content" }}
          pagination={false}
          locale={{ emptyText: "No platform member has reported in the last minute." }}
        />
      )}
    </Card>
  );
}

const SEAT_ROLES = ["worker", "media", "bundle", "device_broker", "mcp_server", "workspace", "valkey"];
const ROLE_OPTION_LABEL: Record<string, string> = {
  worker: "Chat / Operator",
  media: "Media",
  bundle: "Bundle",
  device_broker: "Device broker",
  mcp_server: "MCP server",
  workspace: "Workspace",
  valkey: "Valkey",
};

function seatColumns(platform: boolean) {
  return [
    { title: "Seat", dataIndex: "seat_id", key: "seat_id", render: (v: string) => <Text code>{v}</Text> },
    { title: "Kind", key: "kind", render: (_: unknown, r: SeatRow) => <KindTag record={r} /> },
    ...(platform ? [{ title: "Organization", dataIndex: "tenant_id", key: "tenant_id" }] : []),
    { title: "Live", key: "live", render: (_: unknown, r: SeatRow) => <LiveCell live={r.live} /> },
    { title: "Registry", dataIndex: "state", key: "state" },
    {
      title: "Observed",
      dataIndex: "observed",
      key: "observed",
      render: (v: Observed) => {
        const badge = OBSERVED_BADGE[v] ?? OBSERVED_BADGE.unknown;
        return <Badge status={badge.status} text={badge.text} />;
      },
    },
    ...(platform
      ? [
          { title: "Host", dataIndex: "host_id", key: "host_id" },
          { title: "Snapshot", key: "snapshot", render: (_: unknown, r: SeatRow) => <SnapshotTag record={r} /> },
        ]
      : []),
    { title: "Owner / service", key: "owner", render: (_: unknown, r: SeatRow) => <OwnerCell record={r} /> },
    ...(platform
      ? [{ title: "Vault lease", dataIndex: "has_lease", key: "lease", render: (v: boolean) => (v ? <Tag color="green">vault lease</Tag> : <Text type="secondary">none</Text>) }]
      : []),
    { title: "Updated", dataIndex: "age_seconds", key: "age", render: (v: number | null) => `${fmtSeconds(v)} ago` },
  ];
}

/** A tenant admin's view: its own organization's seats, without the platform's detail. */
function OrganizationSeats({ tenantId }: { tenantId: string }) {
  const [busy, setBusy] = useState(false);
  const tenantQuery = useQuery({
    queryKey: ["tenant-seats", tenantId],
    queryFn: () => getJson<TenantSeatsView>(`/api/v1/tenants/${encodeURIComponent(tenantId)}/seats`),
    refetchInterval: 5000,
    retry: (count, err) => !(err instanceof HttpError && err.status === 404) && count < 2,
  });
  const view = tenantQuery.data;
  const notProvisioned = tenantQuery.error instanceof HttpError && tenantQuery.error.status === 404;

  const ensure = useCallback(async () => {
    setBusy(true);
    try {
      const payload = await postTenantVerb(tenantId, "ensure", { timeout_seconds: 360 }, 390_000);
      message.success(`Seat ready: ${String((payload.result as { worker_id?: string } | undefined)?.worker_id ?? "")}`);
      void tenantQuery.refetch();
    } catch (err) {
      message.error(`Failed to ensure seats: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  }, [tenantId, tenantQuery]);

  return (
    <div className="page-container">
      <Card size="small" style={{ marginBottom: 16 }}>
        <div className="page-header" style={{ display: "flex", alignItems: "center", gap: 24, flexWrap: "wrap" }}>
          <Title level={4} style={{ margin: 0 }}>
            <DeploymentUnitOutlined style={{ marginRight: 8 }} />
            Seats
          </Title>
          <Statistic title="Workers (ready / desired)" value={`${view?.ready_workers.length ?? 0} / ${view?.desired_workers ?? "?"}`} styles={{ content: { fontSize: 16 } }} />
          <Statistic title="Idle TTL" value={view ? (view.idle_ttl_seconds == null ? "never" : fmtSeconds(view.idle_ttl_seconds)) : "…"} styles={{ content: { fontSize: 16 } }} />
          <Statistic title="Quiet for" value={view?.idle_for_seconds == null ? "—" : fmtSeconds(view.idle_for_seconds)} styles={{ content: { fontSize: 16 } }} />
          <div style={{ flex: 1 }} />
          <Tooltip title="Wake or claim a worker seat for this organization">
            <Button type="primary" size="small" loading={busy} onClick={ensure} disabled={notProvisioned}>
              Ensure seats
            </Button>
          </Tooltip>
        </div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          The machines that run {tenantId}'s work. Seats wake when work arrives and are released after the idle TTL.
        </Text>
      </Card>
      {tenantQuery.error && !notProvisioned && (
        <Alert type="error" showIcon style={{ marginBottom: 16 }} title="Failed to load seats" description={String(tenantQuery.error)} />
      )}
      {!notProvisioned && <SeatBudgetCard tenantId={tenantId} />}
      {!notProvisioned && <KeptRunningCard tenantId={tenantId} />}
      <Card size="small">
        {notProvisioned || (view && view.seats.length === 0) ? (
          <Empty description={notProvisioned ? `${tenantId} has no compute domain yet, so it has no seats.` : "No seats yet. They start when work arrives, or with Ensure seats."} />
        ) : (
          <Table
            rowKey="seat_id"
            dataSource={view?.seats ?? []}
            columns={seatColumns(false)}
            loading={tenantQuery.isLoading}
            size="small"
            scroll={{ x: "max-content" }}
            pagination={{ pageSize: 50, hideOnSinglePage: true, showSizeChanger: false }}
            expandable={{ expandedRowRender: (record) => <SeatExpandedRow record={record} platform={false} /> }}
          />
        )}
      </Card>
    </div>
  );
}

export function SeatsPage({ scope, authority, ownTenantId }: { scope: Scope; authority: Authority; ownTenantId: string | null }) {
  if (!authority.platformAdmin) {
    const tenantId = scope.tenantId || ownTenantId;
    if (!tenantId) return <Empty description="Sign in to an organization to see its seats." />;
    return <OrganizationSeats tenantId={tenantId} />;
  }
  return <PlatformSeats scope={scope} />;
}

function PlatformSeats({ scope }: { scope: Scope }) {
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [role, setRole] = useState<string | undefined>(undefined);
  const [state, setState] = useState<string | undefined>(undefined);
  const [busy, setBusy] = useState<"ensure" | "release" | null>(null);
  const tenantId = scope.tenantId && scope.tenantId !== "platform" ? scope.tenantId : null;

  const seatsQuery = useQuery({
    queryKey: ["seats", scope.tenantId, role ?? "", state ?? ""],
    queryFn: () => {
      const params = new URLSearchParams();
      if (scope.tenantId) params.set("tenant_id", scope.tenantId);
      if (role) params.set("role", role);
      if (state) params.set("state", state);
      const qs = params.toString();
      return getJson<{ seats: SeatRow[]; count: number }>(`/api/v1/seats${qs ? `?${qs}` : ""}`);
    },
    refetchInterval: autoRefresh ? 5000 : false,
  });
  const hostsRead = useQuery(hostsQuery(autoRefresh ? 15000 : false));
  const platformQuery = useQuery({
    queryKey: ["seat-platform"],
    queryFn: () => getJson<PlatformWorkers>("/api/v1/seats/platform"),
    refetchInterval: autoRefresh ? 5000 : false,
  });
  const tenantQuery = useQuery({
    queryKey: ["tenant-seats", tenantId],
    queryFn: () => getJson<TenantSeatsView>(`/api/v1/tenants/${encodeURIComponent(tenantId as string)}/seats`),
    enabled: Boolean(tenantId),
    refetchInterval: autoRefresh ? 5000 : false,
  });

  const seats = seatsQuery.data?.seats ?? [];
  const tenant = tenantQuery.data;

  const counts = useMemo(() => {
    const byObserved: Record<string, number> = {};
    for (const s of seats) byObserved[s.observed] = (byObserved[s.observed] ?? 0) + 1;
    return byObserved;
  }, [seats]);


  const refetchAll = useCallback(() => {
    void seatsQuery.refetch();
    void hostsRead.refetch();
    void platformQuery.refetch();
    if (tenantId) void tenantQuery.refetch();
  }, [seatsQuery, hostsRead, platformQuery, tenantQuery, tenantId]);

  const runVerb = useCallback(
    async (verb: "ensure" | "release") => {
      if (!tenantId) return;
      setBusy(verb);
      try {
        const body = verb === "release" ? { keep: 0, reason: "manage", timeout_seconds: 600 } : { timeout_seconds: 360 };
        const payload = await postTenantVerb(tenantId, verb, body, verb === "release" ? 630_000 : 390_000);
        const result = payload.result ?? {};
        message.success(
          verb === "release"
            ? `Released ${tenantId}: ${JSON.stringify((result as { workers?: unknown }).workers ?? result).slice(0, 160)}`
            : `Seat ready for ${tenantId}: ${String((result as { worker_id?: string }).worker_id ?? "")}`,
        );
        refetchAll();
      } catch (err) {
        message.error(`Failed to ${verb} ${tenantId}: ${err instanceof Error ? err.message : String(err)}`);
      } finally {
        setBusy(null);
      }
    },
    [tenantId, refetchAll],
  );

  const error = seatsQuery.error || tenantQuery.error;
  const hostLine = hostProblemLine(hostProblems(hostsRead.data?.hosts ?? []));

  return (
    <div className="page-container">
      <Card size="small" style={{ marginBottom: 16 }}>
        <div className="page-header" style={{ display: "flex", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
          <Title level={4} style={{ margin: 0 }}>
            <DeploymentUnitOutlined style={{ marginRight: 8 }} />
            Seats
          </Title>
          <Space size={16} wrap>
            <Statistic title="Seats" value={seats.length} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="Running" value={counts.running ?? 0} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="Hibernated" value={counts.hibernated ?? 0} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="Stopped" value={counts.stopped ?? 0} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="Missing" value={counts.missing ?? 0} styles={{ content: { fontSize: 18, color: counts.missing ? "#cf1322" : undefined } }} />
          </Space>
          <div style={{ flex: 1 }} />
          <Select
            allowClear
            placeholder="Kind"
            size="small"
            style={{ width: 150 }}
            value={role}
            onChange={setRole}
            options={SEAT_ROLES.map((r) => ({ value: r, label: ROLE_OPTION_LABEL[r] }))}
          />
          <Select
            allowClear
            placeholder="Registry state"
            size="small"
            style={{ width: 150 }}
            value={state}
            onChange={setState}
            options={["starting", "running", "hibernated", "stopped"].map((s) => ({ value: s, label: s }))}
          />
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
          title="Failed to load seats"
          description={error instanceof Error ? error.message : String(error)}
          style={{ marginBottom: 16 }}
          action={<a onClick={refetchAll}>Retry</a>}
        />
      )}

      {hostLine && (
        <Alert
          type={hostsRead.data?.hosts.some((h) => h.state === "lost") ? "error" : "warning"}
          showIcon
          style={{ marginBottom: 16 }}
          title={hostLine}
          action={<Link to={scopedPath("/infrastructure/hosts", scope)}>Hosts</Link>}
        />
      )}

      {tenantId && (
        <Card size="small" style={{ marginBottom: 16 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 24, flexWrap: "wrap" }}>
            <Title level={5} style={{ margin: 0 }}>{tenantId}</Title>
            <Statistic title="Workers (ready / desired)" value={`${tenant?.ready_workers.length ?? 0} / ${tenant?.desired_workers ?? "?"}`} styles={{ content: { fontSize: 16 } }} />
            <Statistic
              title="Idle TTL"
              value={tenant ? (tenant.idle_ttl_seconds == null ? "never" : fmtSeconds(tenant.idle_ttl_seconds)) : "…"}
              styles={{ content: { fontSize: 16 } }}
            />
            <Statistic
              title="Quiet for"
              value={tenant?.idle_for_seconds == null ? "—" : fmtSeconds(tenant.idle_for_seconds)}
              styles={{ content: { fontSize: 16, color: tenant?.idle_ttl_seconds != null && tenant.idle_for_seconds != null && tenant.idle_for_seconds >= tenant.idle_ttl_seconds ? "#d46b08" : undefined } }}
            />
            <div style={{ flex: 1 }} />
            <Button type="primary" size="small" loading={busy === "ensure"} disabled={busy != null} onClick={() => runVerb("ensure")}>
              Ensure seats
            </Button>
            <Popconfirm
              title={`Release ${tenantId} to zero?`}
              description="Each seat is hibernated where its host can keep its memory, else stopped or discarded; its MCP server seats go last. The next command wakes the organization again."
              okText="Release"
              okButtonProps={{ danger: true }}
              onConfirm={() => runVerb("release")}
            >
              <Button danger size="small" loading={busy === "release"} disabled={busy != null}>
                Release seats
              </Button>
            </Popconfirm>
          </div>
        </Card>
      )}
      {tenantId && <SeatBudgetCard tenantId={tenantId} />}
      {tenantId && <KeptRunningCard tenantId={tenantId} />}

      {!tenantId && <PlatformWorkersCard data={platformQuery.data} loading={platformQuery.isLoading} error={platformQuery.error} />}

      <Card size="small">
        {seats.length === 0 && !seatsQuery.isLoading && !seatsQuery.error ? (
          <Empty
            description={
              <Space orientation="vertical" size={4}>
                <Text>No seats in the registry{scope.tenantId ? ` for ${scope.tenantId}` : ""}.</Text>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  Seats are written by the platform worker when an organization is ensured, released or woken.
                </Text>
              </Space>
            }
          />
        ) : (
          <Table
            rowKey="seat_id"
            dataSource={seats}
            columns={seatColumns(true)}
            loading={seatsQuery.isLoading}
            size="small"
            scroll={{ x: "max-content" }}
            pagination={{ pageSize: 50, hideOnSinglePage: true, showSizeChanger: false }}
            expandable={{ expandedRowRender: (record) => <SeatExpandedRow record={record} platform />, rowExpandable: () => true }}
          />
        )}
      </Card>


    </div>
  );
}
