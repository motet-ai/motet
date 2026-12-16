/**
 * Motet Manage - Seat budget card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-15
 *
 * Description:
 *     An organization's seat budget on Seats: the class memory its running
 *     seats hold against the budget (a bar, amber near it, red when another
 *     small seat would not fit), where the budget comes from (the plan or
 *     the admin's limit), what its seats that always run hold, its Valkey's
 *     class once it has grown, what holds the budget by kind and by
 *     package, and the seats refused at it this week. Its Limit sets the
 *     organization's own lower budget (at least what its seats that always
 *     run hold, at most the plan) or puts it back on the plan; raising the
 *     plan is the operator's.
 *
 *     Data source:
 *     - GET /api/v1/tenants/{id}/seats/budget   (platform, or tenant-admin of the tenant)
 *     - PUT /api/v1/tenants/{id}/seat-budget    (the same callers): the limit in GiB, 0 for the plan
 *
 * Usage:
 *     <SeatBudgetCard tenantId="acme" />
 *
 * Notes:
 *     - Roles read in the organization's words (``vocabulary.roleWord``), as on Logs and Compute time.
 */
import { useState } from "react";
import { Alert, Button, Card, InputNumber, Progress, Space, Statistic, Tag, Tooltip, Typography } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  budgetLevel,
  budgetPercent,
  budgetSource,
  holders,
  limitBounds,
  limitProblem,
  valkeyNote,
} from "../../api/seatBudget";
import type { SeatBudget } from "../../api/seatBudget";
import { fmtMiB } from "../../api/sizeClasses";
import { errorText } from "../../api/http";
import { seatBudgetQuery, setSeatBudgetLimit } from "../../api/seats";
import { roleWord } from "../../api/vocabulary";
import { message } from "../../antdApp";

const { Text } = Typography;

const LEVEL_STATUS = { ok: "normal", near: "normal", full: "exception" } as const;
// Near the budget the bar is amber; full, red (the exception status); otherwise the theme's.
const LEVEL_COLOR: Record<string, string | undefined> = { ok: undefined, near: "#faad14", full: undefined };

/** The organization's own limit on its budget: a whole number of GiB up to the plan, or back to the plan. */
function BudgetLimit({ tenantId, budget }: { tenantId: string; budget: SeatBudget }) {
  const queryClient = useQueryClient();
  const [gib, setGib] = useState<number | null>(null);
  const { min, max } = limitBounds(budget);
  const problem = gib === null ? null : limitProblem(gib, budget);
  const change = useMutation({
    mutationFn: (value: number) => setSeatBudgetLimit(tenantId, value),
    onSuccess: (_, value) => {
      message.success(value ? `Seat budget limited to ${value} GiB` : `Seat budget follows the plan (${budget.plan_gib} GiB)`);
      setGib(null);
      void queryClient.invalidateQueries({ queryKey: seatBudgetQuery(tenantId).queryKey });
    },
    onError: (err) => message.error(`The limit was not set: ${errorText(err)}`),
  });
  return (
    <div style={{ marginTop: 12 }}>
      <Space size={8} wrap>
        <Text type="secondary" style={{ fontSize: 12 }}>
          Limit (GiB, {min === max ? max : `${min}–${max}`}; the plan is {budget.plan_gib} GiB)
        </Text>
        <InputNumber size="small" min={0} max={max} precision={0} value={gib} aria-label="Seat budget limit in GiB"
                     placeholder={budget.limit_gib ? String(budget.limit_gib) : String(budget.plan_gib)}
                     onChange={(v) => setGib(v)} style={{ width: 90 }} />
        <Button size="small" disabled={gib === null || problem !== null} loading={change.isPending}
                onClick={() => gib !== null && change.mutate(gib)}>
          Set
        </Button>
        {budget.limit_gib > 0 && (
          <Button size="small" type="link" loading={change.isPending} onClick={() => change.mutate(0)}>
            Use the plan
          </Button>
        )}
      </Space>
      {problem && <Text type="danger" style={{ fontSize: 12, display: "block" }}>{problem}</Text>}
    </div>
  );
}

export function SeatBudgetCard({ tenantId }: { tenantId: string }) {
  const query = useQuery(seatBudgetQuery(tenantId));
  const budget = query.data;
  if (query.error) {
    return (
      <Alert type="warning" showIcon style={{ marginBottom: 16 }} title="The seat budget could not be read"
             description={errorText(query.error)} />
    );
  }
  if (!budget) return null;
  const level = budgetLevel(budget);
  const grown = valkeyNote(budget.valkey_class);
  const lastRefusal = budget.refusals[0];
  return (
    <Card size="small" style={{ marginBottom: 16 }} title="Seat budget">
      <div style={{ display: "flex", alignItems: "center", gap: 24, flexWrap: "wrap" }}>
        <div style={{ minWidth: 260, flex: 1 }}>
          <Progress percent={budgetPercent(budget)} status={LEVEL_STATUS[level]} strokeColor={LEVEL_COLOR[level]}
                    showInfo={false} />
          <Text type="secondary" style={{ fontSize: 12 }}>
            Running seats hold {fmtMiB(budget.held_mib)} of {fmtMiB(budget.budget_mib)}, {budgetSource(budget)}.
          </Text>
        </div>
        <Tooltip title="Worker seats, media seats, the device broker and the Valkey, when all run. They always start; the rest is room for packages' seats, MCP servers and workspaces.">
          <Statistic title="Seats that always run" value={budget.fixed_mib == null ? "—" : fmtMiB(budget.fixed_mib)}
                     styles={{ content: { fontSize: 16 } }} />
        </Tooltip>
        <Statistic title="Refused this week" value={budget.refusals_7d}
                   styles={{ content: { fontSize: 16, color: budget.refusals_7d ? "#d4380d" : undefined } }} />
      </div>
      {budget.fixed_mib == null && (
        <Text type="secondary" style={{ fontSize: 12, display: "block" }}>
          Its Valkey sleeps, so the seats that always run are not counted now.
        </Text>
      )}
      {budget.fixed_mib != null && budget.fixed_mib > budget.budget_mib && (
        <Alert type="warning" showIcon style={{ marginTop: 8 }}
               title={`Seats that always run hold ${fmtMiB(budget.fixed_mib)}, more than the budget: every MCP server, workspace and extra package seat is refused while they all run.`} />
      )}
      {grown && <Text type="secondary" style={{ fontSize: 12, display: "block" }}>{grown}</Text>}
      <Space size={[6, 6]} wrap style={{ marginTop: 8 }}>
        {holders(budget.by_role, roleWord).map((h) => (
          <Tag key={`role-${h.key}`}>{h.label}: {fmtMiB(h.mib)}</Tag>
        ))}
        {holders(budget.by_package).map((h) => (
          <Tag key={`pkg-${h.key}`} color="blue">{h.label}: {fmtMiB(h.mib)}</Tag>
        ))}
      </Space>
      {lastRefusal && (
        <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 8 }}>
          Last refused {new Date(lastRefusal.at * 1000).toLocaleString()}: {roleWord(lastRefusal.role)}
          {lastRefusal.what ? ` for ${lastRefusal.what}` : ""} needed {fmtMiB(lastRefusal.need_mib)} with{" "}
          {fmtMiB(lastRefusal.held_mib)} of {fmtMiB(lastRefusal.budget_mib)} held.
        </Text>
      )}
      <BudgetLimit tenantId={tenantId} budget={budget} />
    </Card>
  );
}
