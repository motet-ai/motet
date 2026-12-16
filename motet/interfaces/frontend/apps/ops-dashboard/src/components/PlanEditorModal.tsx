/**
 * Motet - Ops Dashboard - Plan editor
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     The operator's editor for one organization's plan, opened from
 *     Organizations (platform role): its tier, seat budget, largest size
 *     class and seats per package. A field left empty takes the chosen
 *     tier's value, shown as its placeholder. Saving sends only what
 *     changed (PATCH /api/v1/tenants/{id}/plan); nothing else on the
 *     compute domain moves. The API's notes (an admin's limit cleared, a
 *     tier no setting names) show after the save, and the page's Plan
 *     column is fetched again.
 *
 * Usage:
 *     <PlanEditorModal tenantId="acme" onClose={() => setPlanTenant(null)} />
 *
 * Notes:
 *     - Rules are ``planRules.ts``; the fetches are in ``tenants.ts``.
 */
import { useEffect } from "react";
import { Alert, Form, InputNumber, Modal, Select, Spin, Typography } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { message } from "../antdApp";
import { TENANT_PLANS_QUERY_KEY, changeTenantPlan, fetchTenantPlan } from "../api/tenants";
import {
  budgetFloorGiB,
  budgetHelp,
  planChange,
  planForm,
  planPlaceholders,
  planSummary,
  tierValues,
  type PlanFormValues,
} from "../api/planRules";

const { Text } = Typography;

interface PlanEditorModalProps {
  /** The organization whose plan is edited; null keeps the modal closed. */
  tenantId: string | null;
  onClose: () => void;
}

export function PlanEditorModal({ tenantId, onClose }: PlanEditorModalProps) {
  const queryClient = useQueryClient();
  const [form] = Form.useForm<PlanFormValues>();
  const queryKey = ["tenants", "plan", tenantId];
  const { data: plan, isLoading, error } = useQuery({
    queryKey,
    queryFn: () => fetchTenantPlan(tenantId as string),
    enabled: tenantId != null,
    retry: false,
  });

  useEffect(() => {
    if (plan) form.setFieldsValue(planForm(plan));
  }, [plan, form]);

  const chosenTier = Form.useWatch("tier", form) ?? plan?.tier ?? "standard";
  const placeholders = plan ? planPlaceholders(tierValues(plan, chosenTier)) : null;
  const floor = budgetFloorGiB(plan?.fixed_mib);

  const save = useMutation({
    mutationFn: (values: PlanFormValues) => {
      const change = plan ? planChange(plan, values) : null;
      if (!change) return Promise.resolve(null);
      return changeTenantPlan(tenantId as string, change);
    },
    onSuccess: (saved) => {
      if (!saved) {
        message.info("Nothing changed");
      } else {
        queryClient.setQueryData(queryKey, saved);
        void queryClient.invalidateQueries({ queryKey: TENANT_PLANS_QUERY_KEY });
        message.success(`Plan of ${saved.tenant_id}: ${planSummary(saved.applies)}`);
        for (const note of saved.notes) message.warning(note);
      }
      onClose();
    },
    onError: (err: Error) => message.error(err.message),
  });

  return (
    <Modal
      title={tenantId ? `Plan of ${tenantId}` : "Plan"}
      open={tenantId != null}
      onCancel={onClose}
      onOk={() => form.submit()}
      okText="Save plan"
      okButtonProps={{ disabled: !plan }}
      confirmLoading={save.isPending}
      destroyOnHidden
    >
      {isLoading && <Spin />}
      {error && (
        <Alert
          type="error"
          showIcon
          title="Could not load the plan"
          description={`${error instanceof Error ? error.message : String(error)}. An organization without a compute domain has no plan yet; provision it first (motet tenants domain provision).`}
        />
      )}
      {plan && placeholders && (
        <>
          <Text type="secondary" style={{ display: "block", marginBottom: 16 }}>
            Applies now: {planSummary(plan.applies)}. Leave a field empty for the tier's value. Seats already running
            keep running; the next start or settings change is held to the new plan.
          </Text>
          <Form
            form={form}
            layout="vertical"
            initialValues={planForm(plan)}
            onFinish={(values) => save.mutate(values)}
          >
            <Form.Item name="tier" label="Tier" rules={[{ required: true, message: "Required" }]}>
              <Select
                options={plan.tiers.map((t) => ({
                  value: t.tier,
                  label: `${t.tier} (${t.seat_budget_gib} GiB, up to ${t.max_size_class}, ${t.max_package_seats} seats)`,
                }))}
              />
            </Form.Item>
            <Form.Item
              name="seat_budget_gib"
              label="Seat budget (GiB)"
              extra={budgetHelp(plan)}
              rules={[
                {
                  validator: (_, value: number | null | undefined) =>
                    value != null && value > 0 && floor != null && value < floor && value < plan.applies.seat_budget_gib
                      ? Promise.reject(new Error(`At least ${floor} GiB: its seats that always run hold that much`))
                      : Promise.resolve(),
                },
              ]}
            >
              <InputNumber min={1} precision={0} placeholder={placeholders.seat_budget_gib} style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item
              name="max_size_class"
              label="Largest size class"
              extra="The largest class the organization may choose for a package's seats and its own MCP servers."
            >
              <Select
                allowClear
                placeholder={placeholders.max_size_class}
                options={plan.size_classes.map((c) => ({ value: c, label: c }))}
              />
            </Form.Item>
            <Form.Item
              name="max_package_seats"
              label="Seats per package"
              extra="The most seats the organization may run one package on."
            >
              <InputNumber min={1} precision={0} placeholder={placeholders.max_package_seats} style={{ width: "100%" }} />
            </Form.Item>
          </Form>
        </>
      )}
    </Modal>
  );
}
