/**
 * Motet Manage - A package's seats for the organization
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     In a package's drawer: the size class its seats run in and, for a
 *     tools package that allows more than one, how many seats, with what
 *     the choice commits ("up to 2 seats of 2 GiB while it runs"). The
 *     classes offered are those at or above the publisher's minimum and
 *     within the plan; the count runs up to the lesser of the package's
 *     max_seats and the plan's most. Saving needs no publish: a running
 *     package's seats start over on the new class, an MCP server's
 *     instances start over at their next call, a skill's workspace takes
 *     it at its next start. A choice the plan or the seat budget refuses
 *     shows the reason.
 *
 *     Data: GET/PUT /api/v1/deploy/{bundle}/seats?tenant_id=
 *
 * Usage:
 *     <SeatsSection bundleId="hosted-demo" tenantId="acme" />
 */
import { useEffect, useState } from "react";
import { Alert, Button, InputNumber, Select, Space, Tag, Typography } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { seatsCommitment } from "../../api/bundleRules";
import { DeployApiError, fetchBundleSeats, saveBundleSeats } from "../../api/deploy";
import { errorText } from "../../api/http";

const { Text, Title } = Typography;

const PLATFORM_CHOICE = "";

export function SeatsSection({ bundleId, tenantId }: { bundleId: string; tenantId: string | null }) {
  const queryClient = useQueryClient();
  const key = ["bundle-seats", bundleId, tenantId];
  const query = useQuery({
    queryKey: key,
    queryFn: () => fetchBundleSeats(bundleId, tenantId),
    retry: (count, err) => !(err instanceof DeployApiError && [404, 422].includes(err.status)) && count < 2,
  });
  const view = query.data;
  const [sizeClass, setSizeClass] = useState<string>(PLATFORM_CHOICE);
  const [count, setCount] = useState<number | null>(null);
  useEffect(() => {
    if (!view) return;
    setSizeClass(view.chosen_size_class || PLATFORM_CHOICE);
    setCount(view.chosen_count ?? null);
  }, [view]);
  const save = useMutation({
    mutationFn: () => saveBundleSeats(bundleId, tenantId, { size_class: sizeClass, count: view?.max_seats ? count : null }),
    onSuccess: (saved) => {
      queryClient.setQueryData(key, saved);
      void queryClient.invalidateQueries({ queryKey: ["seat-budget"] });
    },
  });

  if (query.error instanceof DeployApiError && [404, 422].includes(query.error.status)) return null;
  if (!view) return null;
  const isTools = view.max_seats != null;
  const changed = (view.chosen_size_class || PLATFORM_CHOICE) !== sizeClass || (isTools && (view.chosen_count ?? null) !== count);
  const commitment = seatsCommitment(sizeClass ? sizeClass : view.size_class, isTools ? count ?? view.count : 1);
  return (
    <div style={{ marginTop: 16 }}>
      <Title level={5}>Seats</Title>
      <Space orientation="vertical" size={8} style={{ width: "100%" }}>
        <Space wrap>
          <Text>Size</Text>
          <Select
            size="small"
            style={{ width: 200 }}
            value={sizeClass}
            onChange={setSizeClass}
            options={[
              { value: PLATFORM_CHOICE, label: `Platform's choice (${view.size_class})` },
              ...view.size_classes.map((c) => ({ value: c, label: c })),
            ]}
          />
          {isTools && (view.max_seats ?? 1) > 1 && (
            <>
              <Text>Seats</Text>
              <InputNumber size="small" min={1} max={view.max_seats} value={count ?? undefined} placeholder="1"
                           onChange={(v) => setCount(v == null ? null : Number(v))} style={{ width: 80 }} />
              <Text type="secondary">up to {view.max_seats}</Text>
            </>
          )}
          <Button size="small" type="primary" disabled={!changed} loading={save.isPending} onClick={() => save.mutate()}>
            Save
          </Button>
        </Space>
        {commitment && <Text type="secondary" style={{ fontSize: 12 }}>Runs as {commitment}, counted in your seat budget.</Text>}
        <Space size={4} wrap>
          {view.min_size ? <Tag>needs at least {view.min_size}</Tag> : null}
          <Tag>your plan allows up to {view.plan_max_size_class}</Tag>
        </Space>
        {save.isError && (
          <Alert type="error" showIcon title="Not saved"
                 description={errorText(save.error)} />
        )}
        {save.isSuccess && !changed && (
          <Text type="success" style={{ fontSize: 12 }}>
            Saved{save.data?.instances_restarted ? "; its running seats are starting over on the new class" : ""}.
          </Text>
        )}
      </Space>
    </div>
  );
}
