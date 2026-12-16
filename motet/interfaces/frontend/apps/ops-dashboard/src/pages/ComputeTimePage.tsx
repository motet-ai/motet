/**
 * Motet - Ops Dashboard - Compute time page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-11
 *
 * Description:
 *     Cost › Compute time: how long the scope's agents, MCP servers,
 *     bundles and workspaces ran. Today's and the month's hours, start-ups
 *     and slow start-ups (from GET /api/v1/cost/usage), and a per-day table
 *     of what ran for the last 7 or 30 UTC days (GET /api/v1/cost/seats),
 *     with totals. The platform role also sees the committed GiB-hours;
 *     the API's seat names stay in tooltips. With one organization chosen,
 *     its seat budget (./seats/SeatBudgetCard.tsx). With every
 *     organization in scope, By organization: the window's seat time,
 *     start-ups and kept workspace storage per organization, the one whose
 *     seats held the most memory first, with its part of the whole and
 *     the memory it held on average (platform role). By package: each
 *     package's seat time, class, peak memory against what its code may
 *     use, out-of-memory kills and the larger class to apply when it needs
 *     one (the API's ``suggestion``). Workspace storage: what the
 *     scope's parked workspaces held, in GiB-days, today, this month and
 *     per day.
 *
 * Dependencies:
 *     - ../api/cost: fetchUsageSummary, fetchSeatUsage, costKeys, costScope
 *     - ../api/costRules: rankOrganizations, windowHours (By organization)
 *     - ../components/controlRules: forReader (GiB-hours are platform-only)
 *
 * Usage:
 *     <Route path="/cost/compute" element={<ComputeTimePage scope={scope} authority={authority} />} />
 *
 * Notes:
 *     - Refetches when seat usage or the cost record changes
 *       (records.changed), else polls.
 */
import { useState } from "react";
import { Card, Radio, Table, Tag, Tooltip, Typography } from "antd";
import { FieldTimeOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import {
  costKeys, costScope, fetchSeatUsage, fetchUsageSummary, type SeatUsageDay, type SeatUsagePackage,
  type SeatUsageResponse, type WorkspaceStorageDay,
} from "../api/cost";
import { rankOrganizations, windowHours, type OrganizationSeatCost } from "../api/costRules";
import { fmtMiB } from "../api/sizeClasses";
import { SeatBudgetCard } from "./seats/SeatBudgetCard";
import { hoursText, roleWord } from "../api/vocabulary";
import { forReader } from "../components/controlRules";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { CostHeader, CostTiles, LoadErrors, type CostTile } from "./cost/parts";

const { Text } = Typography;

export function ComputeTimePage({ scope, authority }: { scope: Scope; authority: Authority }) {
  const tenantId = costScope(scope);
  const [days, setDays] = useState<number>(7);
  const usageRefetch = useRecordsRefetch(["cost", "seat_usage"], [["cost-usage"]]);
  const seatsRefetch = useRecordsRefetch(["seat_usage"], [["cost-seats"]]);
  const usageQuery = useQuery({
    queryKey: costKeys.usage(tenantId),
    queryFn: () => fetchUsageSummary(tenantId),
    refetchInterval: usageRefetch.every(10_000),
  });
  const seatsQuery = useQuery({
    queryKey: costKeys.seats(tenantId, days),
    queryFn: () => fetchSeatUsage(tenantId, days),
    refetchInterval: seatsRefetch.every(10_000),
  });
  const usage = usageQuery.data;
  const seatData = seatsQuery.data;

  const tiles = forReader<CostTile & { platformOnly?: boolean }>([
    { label: "Hours today", value: hoursText(usage?.daily?.seat_hours) },
    { label: "GiB-hours today", value: hoursText(usage?.daily?.seat_gib_hours), platformOnly: true },
    { label: "Start-ups today", value: `${usage?.daily?.seat_wakes || 0}`, note: `${usage?.daily?.seat_cold_wakes || 0} slow` },
    { label: "Hours this month", value: hoursText(usage?.monthly?.seat_hours) },
    { label: "GiB-hours this month", value: hoursText(usage?.monthly?.seat_gib_hours), platformOnly: true },
  ], authority);
  const storageTiles: CostTile[] = [
    { label: "Workspace storage today", value: gibDaysText(usage?.daily?.workspace_gib_days) },
    { label: "Workspace storage this month", value: gibDaysText(usage?.monthly?.workspace_gib_days) },
  ];

  return (
    <div>
      <CostHeader
        title="Compute time"
        icon={<FieldTimeOutlined />}
        subtitle="How long your agents, MCP servers, bundles and workspaces ran"
        tenantId={tenantId}
        aggregated={seatData?.aggregated_tenant_ids ?? usage?.aggregated_tenant_ids}
        updatedAt={seatsQuery.dataUpdatedAt}
      />
      <LoadErrors errors={[["Today's and this month's compute time", usageQuery.error], ["Compute time by day", seatsQuery.error]]} />
      <Text type="secondary" style={{ display: "block", marginBottom: 12, fontSize: 12 }}>
        A slow start-up began from scratch instead of picking up where it left off, so its first answer took longer.
        {authority.platformAdmin
          ? " GiB-hours weigh each hour by the memory the seat's size commits; seats no organization has claimed count under platform."
          : ""}
      </Text>
      <CostTiles tiles={tiles} />
      {scope.tenantId ? <SeatBudgetCard tenantId={scope.tenantId} /> : null}
      {seatData?.aggregated_tenant_ids
        ? <OrganizationsCard seats={seatData} loading={seatsQuery.isLoading} now={seatsQuery.dataUpdatedAt} authority={authority} />
        : null}
      <PackagesCard packages={seatData?.packages ?? []} loading={seatsQuery.isLoading}
                    aggregated={Boolean(seatData?.aggregated_tenant_ids)} authority={authority} days={days} />
      <Card
        size="small"
        title="By day (UTC)"
        extra={
          <Radio.Group
            size="small"
            optionType="button"
            value={days}
            onChange={(e) => setDays(e.target.value)}
            options={[
              { value: 7, label: "7 days" },
              { value: 30, label: "30 days" },
            ]}
          />
        }
      >
        <Table
          size="small"
          loading={seatsQuery.isLoading}
          dataSource={(seatData?.rows || []).map((row) => ({ ...row, key: `${row.date}|${row.tenant_id}|${row.role}` }))}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: "Nothing ran in this window" }}
          columns={forReader([
            { title: "Day (UTC)", dataIndex: "date", key: "date", width: 110,
              sorter: (a: SeatUsageDay, b: SeatUsageDay) => a.date.localeCompare(b.date), defaultSortOrder: "descend" as const },
            ...(seatData?.aggregated_tenant_ids
              ? [{ title: "Organization", dataIndex: "tenant_id", key: "tenant_id",
                   sorter: (a: SeatUsageDay, b: SeatUsageDay) => a.tenant_id.localeCompare(b.tenant_id),
                   render: (tid: string) => <Text code style={{ fontSize: 11 }}>{tid}</Text> }]
              : []),
            { title: "What ran", dataIndex: "role", key: "role",
              render: (role: string) => <Tooltip title={`seat role ${role}`}><Tag>{roleWord(role)}</Tag></Tooltip> },
            { title: "Hours", dataIndex: "seat_hours", key: "seat_hours", align: "right" as const,
              sorter: (a: SeatUsageDay, b: SeatUsageDay) => (a.seat_hours || 0) - (b.seat_hours || 0), render: hoursText },
            { title: "GiB-hours", dataIndex: "seat_gib_hours", key: "seat_gib_hours", align: "right" as const,
              platformOnly: true,
              sorter: (a: SeatUsageDay, b: SeatUsageDay) => (a.seat_gib_hours || 0) - (b.seat_gib_hours || 0),
              render: hoursText },
            { title: "Start-ups", dataIndex: "seat_wakes", key: "seat_wakes", align: "right" as const },
            { title: "Slow", dataIndex: "seat_cold_wakes", key: "seat_cold_wakes", align: "right" as const,
              render: (cold: number) => (cold ? <Text type="warning">{cold}</Text> : <Text type="secondary">0</Text>) },
          ], authority)}
          summary={() =>
            seatData && seatData.rows.length > 0 ? (
              <Table.Summary.Row>
                <Table.Summary.Cell index={0} colSpan={seatData.aggregated_tenant_ids ? 3 : 2}>
                  <Text strong>Total ({seatData.days} days from {seatData.start})</Text>
                </Table.Summary.Cell>
                {forReader([
                  { key: "seat_hours", value: hoursText(seatData.totals.seat_hours) },
                  { key: "seat_gib_hours", platformOnly: true, value: hoursText(seatData.totals.seat_gib_hours) },
                  { key: "seat_wakes", value: seatData.totals.seat_wakes || 0 },
                  { key: "seat_cold_wakes", value: seatData.totals.seat_cold_wakes || 0 },
                ], authority).map((cell, i) => (
                  <Table.Summary.Cell key={cell.key} index={i + 1} align="right"><Text strong>{cell.value}</Text></Table.Summary.Cell>
                ))}
              </Table.Summary.Row>
            ) : null
          }
        />
      </Card>
      <Card size="small" title="Workspace storage by day (UTC)" style={{ marginTop: 16 }}>
        <Text type="secondary" style={{ display: "block", marginBottom: 12, fontSize: 12 }}>
          A parked workspace keeps its files until its next call or until it is deleted. What those files take is
          counted in GiB-days: one GiB kept for a day.
        </Text>
        <CostTiles tiles={storageTiles} />
        <Table
          size="small"
          loading={seatsQuery.isLoading}
          dataSource={(seatData?.storage || []).map((row) => ({ ...row, key: `${row.date}|${row.tenant_id}` }))}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: "No parked workspace held storage in this window" }}
          columns={[
            { title: "Day (UTC)", dataIndex: "date", key: "date", width: 110,
              sorter: (a: WorkspaceStorageDay, b: WorkspaceStorageDay) => a.date.localeCompare(b.date),
              defaultSortOrder: "descend" as const },
            ...(seatData?.aggregated_tenant_ids
              ? [{ title: "Organization", dataIndex: "tenant_id", key: "tenant_id",
                   render: (tid: string) => <Text code style={{ fontSize: 11 }}>{tid}</Text> }]
              : []),
            { title: "GiB-days", dataIndex: "gib_days", key: "gib_days", align: "right" as const, render: gibDaysText },
          ]}
        />
      </Card>
    </div>
  );
}

function gibDaysText(value: number | undefined): string {
  return value ? value.toFixed(value < 1 ? 3 : 2) : "0";
}

/** The window per organization, the one whose seats held the most memory first: what each organization's compute
 * took, beside the others'. */
function OrganizationsCard({ seats, loading, now, authority }: {
  seats: SeatUsageResponse; loading: boolean; now: number; authority: Authority;
}) {
  const ranked = rankOrganizations(seats.rows, seats.storage, windowHours(seats.start, seats.days, now));
  const number = (a: number, b: number) => a - b;
  return (
    <Card size="small" title={`By organization (last ${seats.days} days)`} style={{ marginBottom: 16 }}>
      <Table
        size="small"
        loading={loading}
        dataSource={ranked.map((row) => ({ ...row, key: row.tenant_id }))}
        pagination={{ pageSize: 20, hideOnSinglePage: true }}
        locale={{ emptyText: "Nothing ran in this window" }}
        columns={forReader([
          { title: "Organization", dataIndex: "tenant_id", key: "tenant_id",
            sorter: (a: OrganizationSeatCost, b: OrganizationSeatCost) => a.tenant_id.localeCompare(b.tenant_id),
            render: (tid: string) => <Text code style={{ fontSize: 11 }}>{tid}</Text> },
          { title: "Hours", dataIndex: "seat_hours", key: "seat_hours", align: "right" as const, render: hoursText,
            sorter: (a: OrganizationSeatCost, b: OrganizationSeatCost) => number(a.seat_hours, b.seat_hours) },
          { title: "GiB-hours", dataIndex: "seat_gib_hours", key: "seat_gib_hours", align: "right" as const,
            render: hoursText, platformOnly: true, defaultSortOrder: "descend" as const,
            sorter: (a: OrganizationSeatCost, b: OrganizationSeatCost) => number(a.seat_gib_hours, b.seat_gib_hours) },
          { title: "Share", dataIndex: "share_percent", key: "share_percent", align: "right" as const, platformOnly: true,
            render: (percent: number) => `${percent.toFixed(1)}%` },
          { title: <Tooltip title="GiB-hours over the window's hours: the memory its seats held on average">Average GiB held</Tooltip>,
            dataIndex: "average_gib", key: "average_gib", align: "right" as const, platformOnly: true,
            render: (gib: number) => gib.toFixed(2) },
          { title: "Start-ups", dataIndex: "seat_wakes", key: "seat_wakes", align: "right" as const,
            sorter: (a: OrganizationSeatCost, b: OrganizationSeatCost) => number(a.seat_wakes, b.seat_wakes) },
          { title: "Slow", dataIndex: "seat_cold_wakes", key: "seat_cold_wakes", align: "right" as const,
            render: (cold: number) => (cold ? <Text type="warning">{cold}</Text> : <Text type="secondary">0</Text>) },
          { title: "Workspace storage (GiB-days)", dataIndex: "workspace_gib_days", key: "workspace_gib_days",
            align: "right" as const, render: gibDaysText,
            sorter: (a: OrganizationSeatCost, b: OrganizationSeatCost) => number(a.workspace_gib_days, b.workspace_gib_days) },
        ], authority)}
      />
    </Card>
  );
}

function suggestionText(p: SeatUsagePackage): string {
  if (!p.suggestion) return "";
  const why = p.suggestion.reason === "out_of_memory"
    ? `${p.suggestion.oom_kills} run${p.suggestion.oom_kills === 1 ? "" : "s"} ran out of memory`
    : "came near its memory limit";
  return p.suggestion.raise_to ? `${why}: raise it to ${p.suggestion.raise_to}` : `${why}; it is at the largest class`;
}

/** Seat time per package over the window: its class, hours, the peak against what its code may use, and the raise to
 * apply when its runs ran out of memory or came near the limit (the size is set in the package's Details). */
function PackagesCard({ packages, loading, aggregated, authority, days }: {
  packages: SeatUsagePackage[]; loading: boolean; aggregated: boolean; authority: Authority; days: number;
}) {
  return (
    <Card size="small" title={`By package (last ${days} days)`} style={{ marginBottom: 16 }}>
      <Table
        size="small"
        loading={loading}
        dataSource={packages.map((p) => ({ ...p, key: `${p.tenant_id}|${p.role}|${p.package}` }))}
        pagination={{ pageSize: 20, hideOnSinglePage: true }}
        locale={{ emptyText: "No package ran in this window" }}
        columns={forReader([
          ...(aggregated
            ? [{ title: "Organization", dataIndex: "tenant_id", key: "tenant_id",
                 render: (tid: string) => <Text code style={{ fontSize: 11 }}>{tid}</Text> }]
            : []),
          { title: "Package", dataIndex: "package", key: "package", render: (name: string) => <Text strong>{name}</Text> },
          { title: "What ran", dataIndex: "role", key: "role", render: (role: string) => <Tag>{roleWord(role)}</Tag> },
          { title: "Size", dataIndex: "size_class", key: "size_class", render: (c: string) => c || "—" },
          { title: "Hours", dataIndex: "seat_hours", key: "seat_hours", align: "right" as const, render: hoursText,
            defaultSortOrder: "descend" as const,
            sorter: (a: SeatUsagePackage, b: SeatUsagePackage) => a.seat_hours - b.seat_hours },
          { title: "GiB-hours", dataIndex: "seat_gib_hours", key: "seat_gib_hours", align: "right" as const,
            render: hoursText, platformOnly: true,
            sorter: (a: SeatUsagePackage, b: SeatUsagePackage) => a.seat_gib_hours - b.seat_gib_hours },
          { title: "Peak memory", key: "peak", align: "right" as const,
            render: (_: unknown, p: SeatUsagePackage) => (p.peak_mib == null
              ? <Tooltip title="No run of it has reported its peak yet (a run reports it when it is released)"><Text type="secondary">—</Text></Tooltip>
              : <Text type={(p.peak_percent ?? 0) >= 90 ? "warning" : undefined}>
                  {fmtMiB(p.peak_mib)}{p.peak_percent != null ? ` (${p.peak_percent}%)` : ""}
                </Text>) },
          { title: "Out of memory", dataIndex: "oom_kills", key: "oom_kills", align: "right" as const,
            render: (n: number) => (n ? <Text type="danger">{n}</Text> : <Text type="secondary">0</Text>) },
          { title: "Suggestion", key: "suggestion",
            render: (_: unknown, p: SeatUsagePackage) => (p.suggestion
              ? <Tooltip title="Change the size in the package's Details (Tools › Bundles or MCP servers)">
                  <Text type="warning">{suggestionText(p)}</Text>
                </Tooltip>
              : <Text type="secondary">fits</Text>) },
        ], authority)}
      />
    </Card>
  );
}
