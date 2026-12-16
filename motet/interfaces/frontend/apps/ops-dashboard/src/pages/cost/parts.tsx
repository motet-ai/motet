/**
 * Motet - Ops Dashboard - Cost tab parts
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-28
 *
 * Description:
 *     What Cost's tabs (Spend, Compute time, Model calls) share on screen:
 *     the header (the tab's title, what it shows, that days and times are
 *     UTC, the organization it reads or the organizations it sums, and
 *     when it last updated), a row of figure tiles in the theme's colours,
 *     and the alerts for reads that failed.
 *
 * Usage:
 *     <CostHeader title="Spend" icon={<DollarOutlined />} subtitle="…" tenantId={tenantId} aggregated={ids} updatedAt={t} />
 *     <CostTiles tiles={[{ label: "Hours today", value: "1.20" }]} />
 *     <LoadErrors errors={[["Today's spend", summaryError]]} />
 */
import type { ReactNode } from "react";
import { Alert, Space, Tooltip, Typography, theme } from "antd";
import { formatUtc } from "../../api/costRules";

const { Title, Text } = Typography;

interface CostHeaderProps {
  title: string;
  icon: ReactNode;
  subtitle: string;
  tenantId: string;
  /** The organizations the API summed, when the scope is all of them. */
  aggregated?: string[] | null;
  updatedAt?: number;
}

export function CostHeader({ title, icon, subtitle, tenantId, aggregated, updatedAt }: CostHeaderProps) {
  const scopeLabel = aggregated ? `All organizations (${aggregated.length})` : tenantId;
  return (
    <div className="page-header" style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}>
      <div>
        <Title level={2}>
          <span style={{ marginRight: 12 }}>{icon}</span>
          {title}
        </Title>
        <Text type="secondary">{subtitle}</Text>
        <div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            Days and months are UTC (00:00 to 24:00 UTC), the days budgets reset on. Times are shown in UTC.
          </Text>
        </div>
      </div>
      <Space align="center">
        <Tooltip title={aggregated ? `Summed across ${aggregated.join(", ")}` : undefined}>
          <Text type="secondary" style={{ fontSize: 11 }}>Organization: {scopeLabel}</Text>
        </Tooltip>
        {updatedAt ? <Text type="secondary" style={{ fontSize: 11 }}>Updated: {formatUtc(updatedAt)}</Text> : null}
      </Space>
    </div>
  );
}

export interface CostTile {
  label: string;
  value: ReactNode;
  note?: string;
}

/** Figure tiles in a row that wraps, in the theme's fill and text colours. */
export function CostTiles({ tiles, large = false }: { tiles: CostTile[]; large?: boolean }) {
  const { token } = theme.useToken();
  return (
    <div style={{ display: "grid", gridTemplateColumns: `repeat(auto-fit, minmax(${large ? 180 : 140}px, 1fr))`, gap: 12, marginBottom: 16 }}>
      {tiles.map((tile) => (
        <div key={tile.label} style={{ background: token.colorFillSecondary, padding: large ? 16 : 12, borderRadius: 8, textAlign: large ? "left" : "center" }}>
          <div style={{ fontSize: 12, color: token.colorTextSecondary }}>{tile.label}</div>
          <div style={{ fontSize: large ? 28 : 20, fontWeight: "bold", color: token.colorText }}>{tile.value}</div>
          {tile.note && <div style={{ fontSize: 11, color: token.colorTextSecondary }}>{tile.note}</div>}
        </div>
      ))}
    </div>
  );
}

/** One alert per read that failed, naming what could not be loaded. */
export function LoadErrors({ errors }: { errors: [string, unknown][] }) {
  return (
    <>
      {errors
        .filter(([, error]) => error)
        .map(([what, error]) => (
          <Alert
            key={what}
            title={`${what} could not be loaded`}
            description={error instanceof Error ? error.message : String(error)}
            type="error"
            showIcon
            style={{ marginBottom: 16 }}
          />
        ))}
    </>
  );
}
