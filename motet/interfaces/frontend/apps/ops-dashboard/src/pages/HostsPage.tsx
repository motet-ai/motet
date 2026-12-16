/**
 * Motet Manage - Hosts page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-24
 *
 * Description:
 *     Infrastructure › Hosts (platform admins): every seat host the
 *     platform knows, from GET /api/v1/seats/hosts. Each row is the host's
 *     state (active, draining, lost; fenced while a lost host is not back),
 *     how long it has been silent, its agent, the seats the registry means
 *     it to run against what it last reported (by size class on hover), its
 *     vault mode, the memory its seats may use against the host's limit, the
 *     memory they hold against the host's resident limit (its RAM where it
 *     has none), snapshots, links, pushes to the
 *     bucket (queued, failed, and owed: queued and not in the bucket yet,
 *     across agent restarts), bake stamp, hardware and how fresh its observation is. A card
 *     above the table sums the two memory figures over the active hosts. A
 *     lost host and hosts on different bake stamps are called out above it.
 *
 * Dependencies:
 *     - ../api/seats: hostsQuery (shared with Seats' banner)
 *     - ../api/seatRules: HostRow, hostProblems, hostUtilization,
 *       fleetUtilization, fmtGiB, fmtSeconds
 *
 * Usage:
 *     <Route path="/infrastructure/hosts" element={<HostsPage />} />
 */
import { Alert, Card, Progress, Space, Statistic, Table, Tag, Tooltip, Typography } from "antd";
import { HddOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { hostsQuery } from "../api/seats";
import { fleetUtilization, fmtGiB, fmtSeconds, hostProblems, hostUtilization, type HostRow, type HostUtilization } from "../api/seatRules";

const { Title, Text } = Typography;

const HOST_STATE_COLOR: Record<string, string> = { active: "green", draining: "orange", lost: "red" };

const MIB = 2 ** 20;
const COMMITTED_HELP = "The memory the running seats may use (each seat's size class), against the most this host admits. A seat start past the limit is refused here.";
const RESIDENT_HELP = "The host memory the running seats hold now, against the most they may hold before a seat start is refused here (the host's RAM where it has no such limit). Far below committed while seats are idle: pages come in as a seat uses them.";

/** Amber from 70% and red from 90%: the last tenth is where a start is refused. */
function barStatus(percent: number): { strokeColor?: string } {
  if (percent >= 90) return { strokeColor: "#cf1322" };
  if (percent >= 70) return { strokeColor: "#d48806" };
  return {};
}

function classLine(byClass: Record<string, number>): string {
  const parts = Object.entries(byClass).filter(([, n]) => n > 0).map(([name, n]) => `${n} ${name === "-" ? "unclassed" : name}`);
  return parts.length ? parts.join(", ") : "no seats running";
}

function MemoryBar({ used, of, percent, note }: { used: number; of: number | null; percent: number | null; note?: string }) {
  if (of == null || percent == null) return <Text>{fmtGiB(used * MIB)} <Text type="secondary">no limit</Text></Text>;
  return (
    <div style={{ minWidth: 150 }}>
      <Progress percent={Math.min(100, Math.round(percent))} size="small" {...barStatus(percent)} />
      <Text type="secondary" style={{ fontSize: 12 }}>
        {fmtGiB(used * MIB)} of {fmtGiB(of * MIB)}{note ? ` · ${note}` : ""}
      </Text>
    </div>
  );
}

/** Says which ceiling the bar is against: the resident limit as a share of RAM, or the RAM itself. */
function residentNote(u: HostUtilization): string {
  if (u.resident_cap_mib == null) return "of RAM";
  return `limit is ${Math.round((u.resident_cap_mib / u.host_mib) * 100)}% of ${fmtGiB(u.host_mib * MIB)} RAM`;
}

const utilizationOf = (h: HostRow): HostUtilization | null => hostUtilization(h.observation?.admission);

function silentFor(h: HostRow): number | null {
  return h.silent_since ? Math.max(0, Date.now() / 1000 - h.silent_since) : null;
}

const HOST_COLUMNS = [
  { title: "Host", dataIndex: "host_id", key: "host_id", render: (v: string) => <Text code>{v}</Text> },
  {
    title: "State",
    key: "state",
    render: (_: unknown, h: HostRow) => (
      <Space size={4}>
        <Tag color={HOST_STATE_COLOR[h.state]}>{h.state}</Tag>
        {h.fence && (
          <Tooltip title="Lost and not back yet: when it answers, every seat it runs that the registry does not know is stopped before it takes seats">
            <Tag color="volcano">fenced</Tag>
          </Tooltip>
        )}
      </Space>
    ),
  },
  {
    title: "Silent",
    key: "silent",
    render: (_: unknown, h: HostRow) => {
      const s = silentFor(h);
      return s == null ? <Text type="secondary">answering</Text> : <Tag color={h.state === "lost" ? "red" : "orange"}>for {fmtSeconds(s)}</Tag>;
    },
  },
  { title: "Agent", dataIndex: "agent_url", key: "agent_url" },
  { title: "Intended", dataIndex: "intended_running", key: "intended" },
  {
    title: "Running",
    key: "running",
    render: (_: unknown, h: HostRow) => {
      const running = h.observation?.running_seat_ids?.length;
      const u = utilizationOf(h);
      if (running == null) return "—";
      return u ? <Tooltip title={classLine(u.by_class)}><span>{running}</span></Tooltip> : running;
    },
  },
  { title: "Vault mode", key: "vault", render: (_: unknown, h: HostRow) => h.observation?.vault_mode ?? "—" },
  {
    title: <Tooltip title={COMMITTED_HELP}>Committed memory</Tooltip>,
    key: "committed",
    render: (_: unknown, h: HostRow) => {
      const u = utilizationOf(h);
      if (!u) return "—";
      return <MemoryBar used={u.committed_mib} of={u.committed_cap_mib} percent={u.committed_percent}
                        note={u.headroom_mib == null ? undefined : `${fmtGiB(u.headroom_mib * MIB)} left`} />;
    },
  },
  {
    title: <Tooltip title={RESIDENT_HELP}>Memory held</Tooltip>,
    key: "resident",
    render: (_: unknown, h: HostRow) => {
      const u = utilizationOf(h);
      return u ? <MemoryBar used={u.resident_mib} of={u.resident_cap_mib ?? u.host_mib} percent={u.resident_percent} note={residentNote(u)} /> : "—";
    },
  },
  {
    title: "Snapshots",
    key: "snapshots",
    render: (_: unknown, h: HostRow) => {
      const o = h.observation;
      if (!o) return "—";
      const parts = [`${o.snapshot_count ?? 0}`];
      if (o.pushed_snapshot_ids?.length) parts.push(`${o.pushed_snapshot_ids.length} in bucket`);
      if (o.stale_snapshot_count) parts.push(`${o.stale_snapshot_count} stale`);
      return parts.join(" · ");
    },
  },
  {
    title: "Links",
    key: "links",
    render: (_: unknown, h: HostRow) => {
      const l = h.observation?.links;
      if (!l) return "—";
      return l.routable ? (
        <Tooltip title={`Linked seats here are reachable from other hosts at ${l.address}, ports ${l.port_base}–${(l.port_base ?? 0) + (l.port_span ?? 0) - 1}`}>
          <Tag color="blue">cross-host</Tag>
        </Tooltip>
      ) : (
        <Tag>this host only</Tag>
      );
    },
  },
  {
    title: "Pushes",
    key: "pushes",
    render: (_: unknown, h: HostRow) => {
      const p = h.observation?.shelf_sync;
      if (!p?.configured) return <Text type="secondary">off</Text>;
      const errors = Object.keys(p.errors ?? {}).length;
      const owed = p.owed?.count ?? 0;
      const waiting = p.owed?.waiting_for_key ?? 0;
      return (
        <Tooltip title={p.busy ? `pushing ${p.busy}` : errors ? Object.entries(p.errors ?? {}).map(([k, v]) => `${k}: ${v}`).join("; ") : `${p.done ?? 0} done`}>
          <Space size={4}>
            <Tag color={p.queued || p.busy ? "processing" : "default"}>{p.queued ?? 0} queued</Tag>
            {errors > 0 && <Tag color="red">{errors} failed</Tag>}
            {owed > 0 && (
              <Tooltip title={`${owed} queued for the bucket and not there yet; ${waiting} wait for the platform to send the seat's key (after an agent restart or a failed push)`}>
                <Tag color={waiting ? "warning" : "default"}>{owed} owed</Tag>
              </Tooltip>
            )}
          </Space>
        </Tooltip>
      );
    },
  },
  {
    title: "Stamp",
    key: "stamp",
    render: (_: unknown, h: HostRow) => {
      const s = h.stamp;
      const worker = s?.rootfs?.worker;
      if (!worker) return "—";
      return (
        <Tooltip title={`rootfs ${Object.entries(s?.rootfs ?? {}).map(([k, v]) => `${k}=${String(v).slice(0, 12)}`).join(", ")}; ${s?.firecracker_version ?? ""}; ${s?.kernel ?? ""}${s?.cpu_template ? `; cpu ${s.cpu_template}` : ""}`}>
          <Text code>{worker.slice(0, 8)}</Text>
        </Tooltip>
      );
    },
  },
  {
    title: "Hardware",
    key: "hardware",
    render: (_: unknown, h: HostRow) => {
      const hw = h.hardware;
      if (!hw?.cpus) return "—";
      return (
        <Tooltip title={`${hw.cpu_model ?? ""}; ${hw.sockets ?? "?"} socket(s), ${hw.cores ?? "?"} cores; kernel ${hw.kernel ?? "?"}`}>
          <Text>
            {hw.cpus} cpus · {fmtGiB((hw.memory_mib ?? 0) * 2 ** 20)} · {hw.shelf_disk_gib ?? "?"} GiB shelf
          </Text>
        </Tooltip>
      );
    },
  },
  {
    title: "Observed",
    key: "observed",
    render: (_: unknown, h: HostRow) =>
      h.observation_age_seconds == null ? (
        <Tag>never</Tag>
      ) : (
        <Tooltip title="Cached by the reconcile every two minutes">
          <Tag color={h.observation_fresh ? "green" : "orange"}>{fmtSeconds(h.observation_age_seconds)} ago</Tag>
        </Tooltip>
      ),
  },
];

export function HostsPage() {
  const query = useQuery(hostsQuery(15_000));
  const hosts = query.data?.hosts ?? [];
  const { lost, stampsDiffer } = hostProblems(hosts);
  const byState = (state: string) => hosts.filter((h) => h.state === state).length;
  const fleet = fleetUtilization(hosts);

  return (
    <div className="page-container">
      <Card size="small" style={{ marginBottom: 16 }}>
        <div className="page-header" style={{ display: "flex", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
          <Title level={4} style={{ margin: 0 }}>
            <HddOutlined style={{ marginRight: 8 }} />
            Hosts
          </Title>
          <Space size={16} wrap>
            <Statistic title="Hosts" value={hosts.length} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="Active" value={byState("active")} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="Draining" value={byState("draining")} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="Lost" value={lost.length} styles={{ content: { fontSize: 18, color: lost.length ? "#cf1322" : undefined } }} />
          </Space>
        </div>
      </Card>
      {query.error && (
        <Alert type="error" showIcon style={{ marginBottom: 16 }} title="Failed to load the hosts"
               description={query.error instanceof Error ? query.error.message : String(query.error)} />
      )}
      {lost.length > 0 && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          title={`${lost.join(", ")} ${lost.length === 1 ? "is" : "are"} lost`}
          description="Silent past the threshold: its running seats were retired and its organizations wake on the other hosts. It takes no seats until it answers again and its leftover seats are stopped."
        />
      )}
      {stampsDiffer && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          title="Hosts are on different bake stamps"
          description="A snapshot restores only on a host with the stamp it was cut on; publish and pull so every host is on one."
        />
      )}
      {fleet && (
        <Card size="small" style={{ marginBottom: 16 }}
              title={`Capacity in use (${fleet.hosts} active ${fleet.hosts === 1 ? "host" : "hosts"})`}>
          <Space size={48} wrap align="start">
            <div style={{ width: 320 }}>
              <Tooltip title={COMMITTED_HELP}><Text strong>Committed memory</Text></Tooltip>
              <MemoryBar used={fleet.committed_mib} of={fleet.committed_cap_mib} percent={fleet.committed_percent}
                         note={fleet.headroom_mib == null ? undefined : `${fmtGiB(fleet.headroom_mib * MIB)} left`} />
            </div>
            <div style={{ width: 320 }}>
              <Tooltip title={RESIDENT_HELP}><Text strong>Memory held</Text></Tooltip>
              <MemoryBar used={fleet.resident_mib} of={fleet.resident_cap_mib ?? fleet.host_mib} percent={fleet.resident_percent} note={residentNote(fleet)} />
            </div>
            <Statistic title="Seats running" value={fleet.seats} styles={{ content: { fontSize: 18 } }} />
            <div>
              <Text type="secondary">By size</Text>
              <div>{classLine(fleet.by_class)}</div>
            </div>
          </Space>
        </Card>
      )}
      <Card size="small">
        <Table
          rowKey="host_id"
          dataSource={hosts}
          columns={HOST_COLUMNS}
          loading={query.isLoading}
          size="small"
          pagination={false}
          locale={{ emptyText: "No seat hosts registered (the lifecycle worker has no Firecracker backend)." }}
        />
      </Card>
    </div>
  );
}
