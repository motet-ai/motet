/**
 * Motet Manage - Workspaces kept running card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     An organization's workspaces its people keep running while the rest
 *     of it sleeps, on Seats: one table (./KeptRunningTable.tsx), soonest
 *     end first, with Stop. Stop ends the keep-awake as the admin (the
 *     person's chat says an admin stopped it); the workspace pauses with
 *     its job when the organization is next idle.
 *
 *     Data source:
 *     - GET    /api/v1/workspaces/keep-awake?tenant_id=…        (tenant-admin, or platform)
 *     - DELETE /api/v1/workspaces/keep-awake/{seat_id}?tenant_id=…
 *
 * Usage:
 *     <KeptRunningCard tenantId="acme" />
 *
 * Notes:
 *     - Each keep-awake counts against the seat budget like any running seat.
 */
import { Card, Typography } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { errorText } from "../../api/http";
import { keptRunningQuery, stopKeptRunning } from "../../api/seats";
import { message } from "../../antdApp";
import { KeptRunningTable } from "./KeptRunningTable";

const { Text } = Typography;

export function KeptRunningCard({ tenantId }: { tenantId: string }) {
  const queryClient = useQueryClient();
  const query = useQuery(keptRunningQuery(tenantId));
  const stop = useMutation({
    mutationFn: (seatId: string) => stopKeptRunning(tenantId, seatId),
    onSuccess: () => {
      message.success("Stopped. The workspace pauses when the organization is next idle.");
      void queryClient.invalidateQueries({ queryKey: keptRunningQuery(tenantId).queryKey });
    },
    onError: (err) => message.error(`It was not stopped: ${errorText(err)}`),
  });
  return (
    <Card size="small" style={{ marginBottom: 16 }} title="Workspaces kept running">
      {query.error ? (
        <Text type="danger">The workspaces kept running could not be read: {errorText(query.error)}</Text>
      ) : (
        <KeptRunningTable
          kept={query.data?.kept ?? []}
          principals={query.data?.principals ?? {}}
          loading={query.isLoading}
          stopping={stop.isPending ? (stop.variables ?? null) : null}
          onStop={(seatId) => stop.mutate(seatId)}
        />
      )}
    </Card>
  );
}
