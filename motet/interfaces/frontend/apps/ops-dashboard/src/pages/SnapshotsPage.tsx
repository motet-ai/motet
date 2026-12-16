/**
 * Motet Manage - Snapshots page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     Infrastructure › Snapshots (platform admins): the warm seat versions
 *     the platform keeps, from GET /api/v1/seats/snapshots/summary, and the
 *     goldens each host holds by kind and size class (its observation, from
 *     GET /api/v1/seats/hosts). Per
 *     host: how many versions and their disk, by role. Per organization:
 *     its versions, their disk and the hosts that hold them. And how many
 *     versions, for how many organizations, the bucket holds.
 *
 * Dependencies:
 *     - ../api/seats: snapshotsQuery
 *     - ../api/seatRules: SnapshotSummary, fmtGiB
 *
 * Usage:
 *     <Route path="/infrastructure/snapshots" element={<SnapshotsPage />} />
 *
 * Notes:
 *     - The reconcile fills the inventory every two minutes; the page reads
 *       it once a minute.
 */
import { Alert, Card, Space, Statistic, Table, Tag, Typography } from "antd";
import { DatabaseOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { hostsQuery, snapshotsQuery } from "../api/seats";
import { fmtGiB, goldensByClass, type GoldenClassRow, type SnapshotSummary } from "../api/seatRules";

const { Title, Text } = Typography;

type HostSnapshots = SnapshotSummary["hosts"][number];
type OrganizationSnapshots = SnapshotSummary["tenants"][number];

export function SnapshotsPage() {
  const query = useQuery(snapshotsQuery(60_000));
  const hostsRead = useQuery(hostsQuery(60_000));
  const goldens = goldensByClass(hostsRead.data?.hosts ?? []);
  const hostCount = (hostsRead.data?.hosts ?? []).filter((h) => h.observation).length;
  const data = query.data;
  const onHosts = (data?.hosts ?? []).reduce((sum, h) => sum + h.bytes, 0);

  return (
    <div className="page-container">
      <Card size="small" style={{ marginBottom: 16 }}>
        <div className="page-header" style={{ display: "flex", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
          <Title level={4} style={{ margin: 0 }}>
            <DatabaseOutlined style={{ marginRight: 8 }} />
            Snapshots
          </Title>
          <Space size={16} wrap>
            <Statistic title="On hosts" value={fmtGiB(onHosts)} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="In the bucket" value={data ? `${data.bucket.count} versions` : "…"} styles={{ content: { fontSize: 18 } }} />
            <Statistic title="Organizations in the bucket" value={data?.bucket.tenants ?? "…"} styles={{ content: { fontSize: 18 } }} />
          </Space>
        </div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          Warm versions of each organization's seats, so a wake restores instead of starting from scratch. From the
          platform's inventory, which the reconcile fills every two minutes.
        </Text>
      </Card>
      {query.error && (
        <Alert type="error" showIcon style={{ marginBottom: 16 }} title="Failed to load the snapshot inventory"
               description={query.error instanceof Error ? query.error.message : String(query.error)} />
      )}
      <Card size="small" title="Goldens by class" style={{ marginBottom: 16 }}>
        <Text type="secondary" style={{ fontSize: 12, display: "block", marginBottom: 8 }}>
          The images a seat of each kind and size class starts from when it has no warm version. A class missing from a
          host is never placed there; one a re-bake has not recut yet is still being cut.
        </Text>
        <Table<GoldenClassRow>
          rowKey={(g) => `${g.kind}|${g.size_class}`}
          size="small"
          loading={hostsRead.isLoading}
          dataSource={goldens}
          pagination={false}
          locale={{ emptyText: "No host has reported its goldens" }}
          columns={[
            { title: "Kind", dataIndex: "kind", key: "kind", render: (k: string) => <Tag>{k}</Tag> },
            { title: "Size class", dataIndex: "size_class", key: "size_class", render: (c: string) => c || "host default" },
            { title: "Hosts", key: "hosts",
              render: (_, g) => <Text>{g.hosts.length} of {hostCount}{g.hosts.length < hostCount ? ` (${g.hosts.join(", ")})` : ""}</Text> },
            { title: "Still to recut", key: "stale",
              render: (_, g) => (g.stale_hosts.length ? <Text type="warning">{g.stale_hosts.join(", ")}</Text> : <Text type="secondary">—</Text>) },
          ]}
        />
      </Card>
      <Card size="small" title="By host" style={{ marginBottom: 16 }}>
        <Table<HostSnapshots>
          rowKey="host_id"
          dataSource={data?.hosts ?? []}
          loading={query.isLoading}
          size="small"
          pagination={false}
          columns={[
            { title: "Host", dataIndex: "host_id", key: "host_id", render: (v: string) => <Text code>{v}</Text> },
            { title: "Versions", dataIndex: "count", key: "count" },
            { title: "Disk", key: "bytes", render: (_, r) => fmtGiB(r.bytes) },
            {
              title: "By role",
              key: "by_role",
              render: (_, r) => (
                <Space size={4} wrap>
                  {Object.entries(r.by_role).map(([role, v]) => (
                    <Tag key={role}>
                      {role} {v.count} · {fmtGiB(v.bytes)}
                    </Tag>
                  ))}
                </Space>
              ),
            },
          ]}
          locale={{ emptyText: "No warm snapshots recorded yet (the reconcile fills the inventory every two minutes)." }}
        />
      </Card>
      <Card size="small" title="By organization">
        <Table<OrganizationSnapshots>
          rowKey="tenant_id"
          dataSource={data?.tenants ?? []}
          loading={query.isLoading}
          size="small"
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          columns={[
            { title: "Organization", dataIndex: "tenant_id", key: "tenant_id", render: (v: string) => <Text code>{v}</Text> },
            { title: "Versions", dataIndex: "count", key: "count", sorter: (a, b) => a.count - b.count },
            { title: "Disk", key: "bytes", render: (_, r) => fmtGiB(r.bytes), sorter: (a, b) => a.bytes - b.bytes, defaultSortOrder: "descend" },
            { title: "Hosts", key: "hosts", render: (_, r) => r.hosts.join(", ") },
          ]}
        />
      </Card>
    </div>
  );
}
