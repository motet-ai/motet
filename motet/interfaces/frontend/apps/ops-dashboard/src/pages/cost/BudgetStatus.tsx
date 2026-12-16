/**
 * Motet - Ops Dashboard - Budget status
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     An organization's budget status from GET /api/v1/cost/usage, two ways.
 *     ``BudgetStatusCard`` (Cost › Budgets): the status tag (the worse of
 *     the daily and monthly status), and a bar for each limit that is set,
 *     coloured against the alert threshold. ``BudgetStatusLine`` (Cost ›
 *     Spend): the tag and today's and this month's spend against their
 *     limits on one line, linking to Budgets. Neither says "OK" before the
 *     status has loaded or when it could not be read; the catalog's sum
 *     ("All organizations") has no budget and says to choose one.
 *
 * Dependencies:
 *     - ../../api/budgetRules: the status words, colours and shares
 *
 * Usage:
 *     <BudgetStatusCard usage={usage} failed={Boolean(usageError)} />
 *     <BudgetStatusLine usage={usage} failed={Boolean(usageError)} budgetsPath="/cost/budgets" />
 */
import { Link } from "react-router-dom";
import { Card, Progress, Space, Tag, Typography } from "antd";
import { CheckCircleOutlined, ExclamationCircleOutlined, WarningOutlined } from "@ant-design/icons";
import {
  budgetBarStatus, budgetLine, budgetPercent, budgetStatusColor, budgetStatusText, DEFAULT_ALERT_PCT, limitText,
} from "../../api/budgetRules";
import type { UsageSummary } from "../../api/cost";
import { money } from "../../api/costRules";

const { Text } = Typography;

function statusIcon(status: string) {
  if (status === "exceeded" || status === "critical") return <ExclamationCircleOutlined />;
  if (status === "warning") return <WarningOutlined />;
  if (status === "ok") return <CheckCircleOutlined />;
  return undefined;
}

function StatusTag({ status, failed, large = false }: { status: string; failed: boolean; large?: boolean }) {
  return (
    <Tag color={budgetStatusColor(status)} icon={statusIcon(status)} style={large ? { fontSize: 14, padding: "4px 12px" } : undefined}>
      {budgetStatusText(status, failed)}
    </Tag>
  );
}

interface BudgetStatusProps {
  usage: UsageSummary | undefined;
  failed: boolean;
}

export function BudgetStatusCard({ usage, failed }: BudgetStatusProps) {
  const status = usage?.budget_status ?? "unknown";
  const alertPct = usage?.limits?.alert_threshold_pct ?? DEFAULT_ALERT_PCT;
  const bars = [
    { key: "daily", label: "Today (resets 00:00 UTC)", spent: usage?.daily?.cost_usd ?? 0, limit: usage?.limits?.daily_limit_usd },
    { key: "monthly", label: "This month (UTC)", spent: usage?.monthly?.cost_usd ?? 0, limit: usage?.limits?.monthly_limit_usd },
  ];
  return (
    <Card size="small" title="Status" style={{ maxWidth: 760 }}>
      <Space align="center" style={{ marginBottom: 16 }} wrap>
        <StatusTag status={status} failed={failed} large />
        {status === "no_limit" && <Text type="secondary" style={{ fontSize: 12 }}>No daily or monthly limit is set, so spend is not capped.</Text>}
        {failed && <Text type="secondary" style={{ fontSize: 12 }}>The status could not be read.</Text>}
      </Space>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(240px, 1fr))", gap: 24 }}>
        {bars.map((bar) => {
          const percent = budgetPercent(bar.spent, bar.limit);
          return (
            <div key={bar.key}>
              <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 4 }}>
                <Text>{bar.label}</Text>
                <Text>{usage ? `${money(bar.spent)} of ${limitText(bar.limit)}` : "—"}</Text>
              </div>
              {percent !== null && (
                <Progress percent={percent} status={budgetBarStatus(percent, alertPct)} format={(p) => `${p?.toFixed(0)}%`} size="small" />
              )}
            </div>
          );
        })}
      </div>
    </Card>
  );
}

export function BudgetStatusLine({ usage, failed, budgetsPath }: BudgetStatusProps & { budgetsPath: string }) {
  const status = usage?.budget_status ?? "unknown";
  return (
    <Space align="center" wrap style={{ marginBottom: 16 }}>
      <Text strong>Budget</Text>
      <StatusTag status={status} failed={failed} />
      {status === "not_applicable" ? (
        <Text type="secondary">Budgets are set per organization; choose one in the header to see its limits.</Text>
      ) : usage ? (
        <Text type="secondary">{budgetLine(usage.daily?.cost_usd ?? 0, usage.monthly?.cost_usd ?? 0, usage.limits ?? {})}</Text>
      ) : null}
      <Link to={budgetsPath}>Budgets</Link>
    </Space>
  );
}
