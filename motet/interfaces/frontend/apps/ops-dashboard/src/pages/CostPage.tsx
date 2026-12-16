/**
 * Motet - Ops Dashboard - Cost › Spend
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     Cost's landing tab: what the scope's model calls cost. Today's cost,
 *     requests, prompt-cache savings and tokens (GET /api/v1/cost/summary);
 *     the budget on one line, linking to Budgets (GET /api/v1/cost/usage);
 *     Who paid, today's and the month's spend on the organization's own
 *     provider keys against the platform's, what is billed, and calls with
 *     no price (counted, never shown as $0); today's cost by person
 *     (GET /api/v1/cost/summary/by_principal); and the token breakdown
 *     (prompt, output, cache read, cache write, reasoning). Compute time,
 *     Model calls and Budgets are the entry's other tabs.
 *
 * Dependencies:
 *     - ../api/cost: the reads, costKeys, costScope
 *     - ./cost/parts: the header, tiles and load alerts Cost's tabs share
 *     - ./cost/BudgetStatus: BudgetStatusLine
 *
 * Usage:
 *     <Route path="/cost" element={<CostPage scope={scope} authority={authority} />} />
 *
 * Notes:
 *     - "All organizations" asks the API to sum the catalog (it narrows to
 *       the caller's own organization without global scope); it is not the
 *       platform's own tenant. Budgets are per organization, so the budget
 *       line says to choose one.
 *     - Days and months are UTC, as the API counts them and budgets reset.
 *     - A read that fails says so; nothing missing is shown as $0, "OK" or
 *       a platform key. People show by name from the API's ``principals``.
 */
import { Card, Table, Tag, Tooltip, Typography } from "antd";
import { DollarOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import {
  costKeys, costScope, fetchCostByPrincipal, fetchCostSummary, fetchUsageSummary, type KeySourceTotals,
} from "../api/cost";
import { count, money, sumKnown } from "../api/costRules";
import { scopedPath } from "../api/scope";
import { PrincipalName } from "../components/PrincipalName";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { BudgetStatusLine } from "./cost/BudgetStatus";
import { CostHeader, CostTiles, LoadErrors } from "./cost/parts";

const { Text } = Typography;

interface CostPageProps {
  scope: Scope;
  authority: Authority;
}

type WhoPaidRow = KeySourceTotals & { key: string; period: string };

/** "$0.3000 (52 calls)", or "—" when the API sent no split. */
function paidCell(cost?: number, calls?: number) {
  if (cost === undefined && calls === undefined) return <Text type="secondary">—</Text>;
  return (
    <span>
      {money(cost)}{" "}
      <Text type="secondary" style={{ fontSize: 11 }}>({count(calls)} calls)</Text>
    </span>
  );
}

export function CostPage({ scope }: CostPageProps) {
  const tenantId = costScope(scope);
  const { every } = useRecordsRefetch(["cost", "budget"], [["cost-summary"], ["cost-usage"], ["cost-by-principal"]]);

  const summaryQuery = useQuery({
    queryKey: costKeys.summary(tenantId),
    queryFn: () => fetchCostSummary(tenantId),
    refetchInterval: every(2000),
  });
  const usageQuery = useQuery({
    queryKey: costKeys.usage(tenantId),
    queryFn: () => fetchUsageSummary(tenantId),
    refetchInterval: every(2000),
  });
  const byPrincipalQuery = useQuery({
    queryKey: costKeys.byPrincipal(tenantId),
    queryFn: () => fetchCostByPrincipal(tenantId),
    refetchInterval: every(2000),
  });
  const summary = summaryQuery.data;
  const usage = usageQuery.data;
  const principalLabels = byPrincipalQuery.data?.principals ?? {};
  const principalEntries = Object.entries(byPrincipalQuery.data?.by_principal ?? {}).sort((a, b) => b[1] - a[1]);
  const totalTokens = (summary?.total_prompt_tokens || 0) + (summary?.total_output_tokens || 0);

  return (
    <div>
      <CostHeader
        title="Spend"
        icon={<DollarOutlined />}
        subtitle="What your model calls cost, whose keys paid, and who spent it"
        tenantId={summary?.tenant_id || tenantId}
        aggregated={summary?.aggregated_tenant_ids}
        updatedAt={summaryQuery.dataUpdatedAt}
      />
      <LoadErrors
        errors={[
          ["Today's spend", summaryQuery.error],
          ["Budget and Who paid", usageQuery.error],
          ["Cost by person", byPrincipalQuery.error],
        ]}
      />

      <CostTiles
        large
        tiles={[
          { label: "Today's cost (UTC day)", value: money(summary?.total_cost_usd) },
          { label: "Requests today (UTC day)", value: count(summary?.total_requests) },
          { label: "Cache savings today", value: money(summary?.cache_savings_usd) },
          { label: "Tokens today", value: summary ? totalTokens.toLocaleString() : "—" },
        ]}
      />

      <BudgetStatusLine usage={usage} failed={Boolean(usageQuery.error)} budgetsPath={scopedPath("/cost/budgets", scope)} />

      <Card size="small" title="Who paid" style={{ marginBottom: 16 }}>
        <Text type="secondary" style={{ display: "block", marginBottom: 12, fontSize: 12 }}>
          Spend on the organization's own provider keys (its provider bills it) and on the platform's keys
          (billed at cost plus any markup, less any allowance). Calls with no price are counted, not costed.
        </Text>
        <Table<WhoPaidRow>
          size="small"
          pagination={false}
          dataSource={
            usage
              ? [
                  { key: "daily", period: "Today (UTC day)", ...usage.daily },
                  { key: "monthly", period: "This month (UTC)", ...usage.monthly },
                ]
              : []
          }
          locale={{ emptyText: usageQuery.error ? "Could not be loaded" : "Loading…" }}
          columns={[
            { title: "Period", dataIndex: "period", key: "period" },
            {
              title: "Own keys",
              key: "tenant",
              align: "right" as const,
              render: (_, r) =>
                paidCell(sumKnown(r.cost_tenant_usd, r.cost_principal_usd), sumKnown(r.requests_tenant, r.requests_principal)),
            },
            {
              title: "Platform keys",
              key: "platform",
              align: "right" as const,
              render: (_, r) => paidCell(r.cost_platform_usd, r.requests_platform),
            },
            {
              title: "Billed",
              key: "billed",
              align: "right" as const,
              render: (_, r) => <Text strong>{money(r.billed_usd)}</Text>,
            },
            {
              title: "Unpriced calls",
              key: "unpriced",
              align: "right" as const,
              render: (_, r) =>
                (r.unpriced_requests || 0) > 0 ? (
                  <Tooltip title="Calls to models with no catalog or organization price; not in the totals or budgets">
                    <Tag color="orange">{r.unpriced_requests}</Tag>
                  </Tooltip>
                ) : (
                  <Text type="secondary">0</Text>
                ),
            },
          ]}
        />
      </Card>

      {principalEntries.length > 0 && (
        <Card size="small" title="Cost by person (today, UTC day)" style={{ marginBottom: 16 }}>
          <Text type="secondary" style={{ display: "block", marginBottom: 12, fontSize: 12 }}>
            Spending attributed to each person who called the model
          </Text>
          <Table
            size="small"
            dataSource={principalEntries.map(([principal_id, cost_usd]) => ({ key: principal_id, principal_id, cost_usd }))}
            columns={[
              {
                title: "Person",
                dataIndex: "principal_id",
                key: "principal_id",
                render: (pid: string) => <PrincipalName id={pid} labels={principalLabels} fontSize={12} />,
              },
              {
                title: "Cost (USD)",
                dataIndex: "cost_usd",
                key: "cost_usd",
                align: "right" as const,
                render: (c: number) => <Text type="success">{money(c || 0)}</Text>,
              },
            ]}
            pagination={false}
          />
        </Card>
      )}

      <Card size="small" title="Tokens today">
        <CostTiles
          tiles={[
            { label: "Prompt", value: count(summary?.total_prompt_tokens) },
            { label: "Output", value: count(summary?.total_output_tokens) },
            { label: "Cache read", value: count(summary?.total_cache_read_tokens) },
            { label: "Cache write", value: count(summary?.total_cache_creation_tokens) },
            { label: "Reasoning", value: count(summary?.total_reasoning_tokens) },
          ]}
        />
      </Card>
    </div>
  );
}
