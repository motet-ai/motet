/**
 * Motet - Ops Dashboard - An App Package's Declared Schedules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     The drawer the Packages tab opens for an installed app package's
 *     declared schedules (GET/PUT /api/v1/deploy/{id}/schedules): each one as
 *     the package declares it (its target, timing and time zone), its status
 *     and next run, and what the organization may change: the project they
 *     run in, a timing of its own (a cron with its time zone, or an interval)
 *     and paused. The target, data and run_as stay the publisher's. Save keeps
 *     the choices on the install and makes the schedules match.
 *
 * Usage:
 *     <DeclaredSchedulesDrawer open bundleId="sales-app" tenantId="acme" onClose={...} />
 */
import { useEffect, useState } from "react";
import { Alert, Button, Drawer, Empty, Input, InputNumber, Space, Switch, Table, Tag, Typography, message } from "antd";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchDeclaredSchedules, saveDeclaredSchedules, type DeclaredSchedule } from "../../api/deploy";
import { errorText } from "../../api/http";

const { Text } = Typography;

interface Props {
  open: boolean;
  bundleId: string;
  tenantId: string | null;
  onClose: () => void;
}

type Override = DeclaredSchedule["override"];

function packageTiming(s: DeclaredSchedule): string {
  const when = s.cron ? s.cron : `every ${s.interval_seconds} s`;
  return s.cron && s.timezone ? `${when} (${s.timezone})` : s.cron ? `${when} (UTC)` : when;
}

export function DeclaredSchedulesDrawer({ open, bundleId, tenantId, onClose }: Props) {
  const queryClient = useQueryClient();
  const key = ["declared-schedules", bundleId, tenantId];
  const { data, isLoading, error } = useQuery({ queryKey: key, queryFn: () => fetchDeclaredSchedules(bundleId, tenantId), enabled: open });
  const [project, setProject] = useState("");
  const [overrides, setOverrides] = useState<Record<string, Override>>({});
  const [busy, setBusy] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    if (!data) return;
    setProject(data.project);
    setOverrides(Object.fromEntries(data.schedules.map((s) => [s.name, { ...s.override }])));
    setSaveError(null);
  }, [data]);

  const change = (name: string, patch: Override) =>
    setOverrides((current) => ({ ...current, [name]: { ...current[name], ...patch } }));

  const save = async () => {
    setBusy(true);
    setSaveError(null);
    try {
      const cleaned = Object.fromEntries(Object.entries(overrides).map(([name, o]) => [name, Object.fromEntries(
        Object.entries(o).filter(([, v]) => v !== undefined && v !== "" && v !== null))]));
      const saved = await saveDeclaredSchedules(bundleId, tenantId, { project, overrides: cleaned });
      queryClient.setQueryData(key, saved);
      message.success("Schedules saved");
    } catch (e) {
      setSaveError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const columns = [
    {
      title: "Schedule", key: "name",
      render: (_: unknown, s: DeclaredSchedule) => (
        <Space orientation="vertical" size={0}>
          <Text strong>{s.name}</Text>
          {s.description && <Text type="secondary" style={{ fontSize: 12 }}>{s.description}</Text>}
          <Text type="secondary" style={{ fontSize: 12 }}>runs <Text code style={{ fontSize: 12 }}>{s.target}</Text>
            {s.run_as ? ` as ${s.run_as}` : ""}</Text>
        </Space>
      ),
    },
    {
      title: "When", key: "when", width: 300,
      render: (_: unknown, s: DeclaredSchedule) => {
        const o = overrides[s.name] ?? {};
        return (
          <Space orientation="vertical" size={4} style={{ width: "100%" }}>
            <Text type="secondary" style={{ fontSize: 12 }}>The package&apos;s: {packageTiming(s)}</Text>
            <Input size="small" placeholder="Your cron, e.g. 0 8 * * MON" value={o.cron ?? ""}
              onChange={(e) => change(s.name, { cron: e.target.value || undefined, interval_seconds: undefined })} />
            <Space size={4}>
              <InputNumber size="small" min={60} placeholder="or every … s" value={o.interval_seconds ?? null}
                onChange={(v) => change(s.name, { interval_seconds: v ?? undefined, cron: undefined })} />
              <Input size="small" placeholder="Time zone, e.g. Europe/Paris" value={o.timezone ?? ""}
                onChange={(e) => change(s.name, { timezone: e.target.value || undefined })} />
            </Space>
          </Space>
        );
      },
    },
    {
      title: "Status", key: "status", width: 170,
      render: (_: unknown, s: DeclaredSchedule) => (
        <Space orientation="vertical" size={2}>
          <Tag color={s.status === "active" ? "green" : s.status === "paused" ? "default" : "red"}>{s.status}</Tag>
          {s.next_run && <Text type="secondary" style={{ fontSize: 12 }}>next {new Date(s.next_run).toLocaleString()}</Text>}
        </Space>
      ),
    },
    {
      title: "Paused", key: "paused", width: 80,
      render: (_: unknown, s: DeclaredSchedule) => (
        <Switch size="small" checked={Boolean(overrides[s.name]?.paused ?? !s.enabled)}
          onChange={(paused) => change(s.name, { paused })} />
      ),
    },
  ];

  return (
    <Drawer open={open} onClose={onClose} size="large" title={`${bundleId}: declared schedules`}>
      {error && <Alert type="error" showIcon title={String((error as Error).message ?? error)} />}
      {data && data.schedules.length === 0 ? (
        <Empty description="This package declares no schedules" />
      ) : (
        <Space orientation="vertical" style={{ width: "100%" }}>
          <Text type="secondary">
            The package sets what each schedule runs. You choose the project they run in, a timing of your own, and
            whether one is paused; your changes are kept when the package is upgraded.
          </Text>
          <Space>
            <Text>Project</Text>
            <Input style={{ width: 220 }} value={project} onChange={(e) => setProject(e.target.value.trim())} />
          </Space>
          <Table rowKey="name" size="small" loading={isLoading} dataSource={data?.schedules ?? []} columns={columns}
            pagination={false} />
          {saveError && <Alert type="error" showIcon title={saveError} />}
          <Button type="primary" onClick={save} loading={busy} disabled={!data}>Save</Button>
        </Space>
      )}
    </Drawer>
  );
}
