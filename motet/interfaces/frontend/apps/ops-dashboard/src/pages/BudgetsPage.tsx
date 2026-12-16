/**
 * Motet - Ops Dashboard - Budgets Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-06
 *
 * Description:
 *     Cost › Budgets: the signed-in organization's budget status (the
 *     status and a bar for each limit set, from GET /api/v1/cost/usage)
 *     above its daily and monthly spending limits, each person's daily and
 *     monthly limits (people and service-account tokens alike) and the
 *     alert threshold,
 *     read from GET /api/v1/cost/budget and set with PUT /api/v1/cost/budget
 *     (the organization's admin). An empty limit means no limit. Days and
 *     months are UTC, as budgets reset; Cost › Spend shows the status on
 *     one line. Beside the limits, the conversation history card: the
 *     organization's history size and ceiling in tokens (its memory policy).
 *
 * Dependencies:
 *     - @tanstack/react-query: the limits and the save
 *     - ../api/budgetRules: the form, its checks and the request body
 *     - ../api/budget: the calls
 *     - ../api/cost: the organization's usage (the status)
 *     - ./cost/BudgetStatus: BudgetStatusCard
 *     - ./cost/HistorySizeCard: the history size and ceiling
 *
 * Usage:
 *     <Route path="/cost/budgets" element={<BudgetsPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - The budget API acts on the caller's own organization, so a
 *       platform admin viewing another organization is told whose limits
 *       these are; the status is that organization's too.
 */
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Alert, Button, Card, Form, Input, Space, Spin, Typography } from "antd";
import { DollarOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import { scopedPath } from "../api/scope";
import { budgetForm, budgetProblem, type BudgetForm } from "../api/budgetRules";
import { fetchBudget, saveBudget } from "../api/budget";
import { costKeys, fetchUsageSummary } from "../api/cost";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { BudgetStatusCard } from "./cost/BudgetStatus";
import { HistorySizeCard } from "./cost/HistorySizeCard";

const { Title, Paragraph, Text } = Typography;
interface BudgetsPageProps {
  scope: Scope;
  authority: Authority;
  ownTenantId?: string | null;
}

export function BudgetsPage({ scope, authority, ownTenantId }: BudgetsPageProps) {
  const queryClient = useQueryClient();
  useRecordsRefetch(["budget"], [["cost", "budget"]]);
  const { every } = useRecordsRefetch(["cost", "budget"], [["cost-usage"]]);
  const budget = useQuery({ queryKey: ["cost", "budget"], queryFn: fetchBudget });
  const [form, setForm] = useState<BudgetForm>(budgetForm(undefined));
  useEffect(() => {
    if (budget.data) setForm(budgetForm(budget.data));
  }, [budget.data]);
  const save = useMutation({
    mutationFn: saveBudget,
    onSuccess: (saved) => {
      message.success("Budget saved");
      queryClient.setQueryData(["cost", "budget"], saved);
      void queryClient.invalidateQueries({ queryKey: ["cost"] });
      void queryClient.invalidateQueries({ queryKey: ["cost-usage"] });
    },
    onError: (err: Error) => message.error(err.message),
  });
  const problem = budgetProblem(form);
  const organization = budget.data?.tenant_id || ownTenantId || "";
  const usage = useQuery({
    queryKey: costKeys.usage(organization),
    queryFn: () => fetchUsageSummary(organization),
    enabled: Boolean(organization),
    refetchInterval: every(10_000),
  });
  const otherOrganization = authority.platformAdmin && scope.tenantId && scope.tenantId !== organization;

  return (
    <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
      <div className="page-header">
        <Title level={2}>
          <DollarOutlined style={{ marginRight: 12 }} />
          Budgets
        </Title>
        <Text type="secondary">{organization}</Text>
      </div>
      <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 760 }}>
        At a limit, model calls are refused until the day or month resets (UTC). What was spent is on{" "}
        <Link to={scopedPath("/cost", scope)}>Spend</Link>.
      </Paragraph>
      {otherOrganization ? (
        <Alert
          type="info"
          showIcon
          title={`These are the limits of your own organization (${organization}), not ${scope.tenantId}'s`}
          description="The budget API sets the signed-in organization's limits; an organization's admin sets theirs."
        />
      ) : null}
      {organization ? <BudgetStatusCard usage={usage.data} failed={usage.isError} /> : null}
      {budget.isError ? (
        <Alert type="error" showIcon title="Could not load the budget" description={(budget.error as Error).message} />
      ) : null}
      {budget.isLoading ? (
        <Spin />
      ) : (
        <Card style={{ maxWidth: 520 }}>
          <Form layout="vertical" onFinish={() => save.mutate(form)}>
            <Form.Item label="Daily limit (USD)" extra="Resets at 00:00 UTC">
              <Input
                inputMode="decimal"
                placeholder="No limit"
                value={form.daily}
                onChange={(e) => setForm({ ...form, daily: e.target.value })}
              />
            </Form.Item>
            <Form.Item label="Monthly limit (USD)" extra="Resets on the first of the month, UTC">
              <Input
                inputMode="decimal"
                placeholder="No limit"
                value={form.monthly}
                onChange={(e) => setForm({ ...form, monthly: e.target.value })}
              />
            </Form.Item>
            <Form.Item
              label="Daily limit per person (USD)"
              extra="Each person's and each service-account token's own spend today; resets at 00:00 UTC"
            >
              <Input
                inputMode="decimal"
                placeholder="No limit"
                value={form.personDaily}
                onChange={(e) => setForm({ ...form, personDaily: e.target.value })}
              />
            </Form.Item>
            <Form.Item label="Monthly limit per person (USD)" extra="Resets on the first of the month, UTC">
              <Input
                inputMode="decimal"
                placeholder="No limit"
                value={form.personMonthly}
                onChange={(e) => setForm({ ...form, personMonthly: e.target.value })}
              />
            </Form.Item>
            <Form.Item label="Alert at (% of a limit)">
              <Input
                inputMode="numeric"
                suffix="%"
                value={form.alertPct}
                onChange={(e) => setForm({ ...form, alertPct: e.target.value })}
              />
            </Form.Item>
            {problem ? <Alert type="warning" showIcon title={problem} style={{ marginBottom: 16 }} /> : null}
            <Button type="primary" htmlType="submit" disabled={Boolean(problem)} loading={save.isPending}>
              Save
            </Button>
          </Form>
        </Card>
      )}
      <HistorySizeCard />
    </Space>
  );
}
