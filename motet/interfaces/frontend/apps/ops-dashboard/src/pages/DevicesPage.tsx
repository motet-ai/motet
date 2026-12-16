/**
 * Motet - Ops Dashboard - Devices Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     Tools and skills › Devices: the machines in the organization its
 *     agents can reach through a person's device (``motet device``),
 *     from GET /api/v1/devices/organization. One row per live device: its
 *     name, who registered it, whether it is connected now, how it runs
 *     commands (sandboxed, or the owner's choice to run without one, shown
 *     as a warning), how many command rules its owner keeps, and when it
 *     registered and last connected. Metadata only: never a key, a token or
 *     the rules themselves, which stay the owner's (Chat Explorer and
 *     ``motet device``). The device tools follow the organization's
 *     tool policy like any tool; the page links to it.
 *
 * Dependencies:
 *     - ../api/health: fetchOrganizationDevices, sandboxLine
 *     - ../components/PrincipalName: owners by name
 *
 * Usage:
 *     <Route path="/tools/devices" element={<DevicesPage scope={scope} />} />
 *
 * Notes:
 *     - The organization's admin reads it; a platform admin picks an
 *       organization first. Listing only: a device is revoked by its owner.
 */
import { Link } from "react-router-dom";
import { Alert, Table, Tag, Tooltip, Typography } from "antd";
import { LaptopOutlined, WarningOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { fetchOrganizationDevices, healthKeys, sandboxLine, type OrganizationDevice } from "../api/health";
import { HttpError } from "../api/http";
import { scopedPath } from "../api/scope";
import { PrincipalName } from "../components/PrincipalName";
import { formatUnix } from "./bundles/format";
import type { Scope } from "../hooks/useScope";

const { Title, Text, Paragraph } = Typography;

export function DevicesPage({ scope }: { scope: Scope }) {
  const query = useQuery({
    queryKey: healthKeys.devices(scope.tenantId),
    queryFn: () => fetchOrganizationDevices(scope),
    enabled: Boolean(scope.tenantId),
    refetchInterval: 30_000,
    retry: false,
  });
  const devices = query.data?.devices ?? [];

  return (
    <div>
      <div className="page-header">
        <Title level={2}>
          <LaptopOutlined style={{ marginRight: 12 }} />
          Devices
        </Title>
        <Paragraph type="secondary">
          People's machines your agents can reach. They follow your{" "}
          <Link to={scopedPath("/oversight/tool-policy", scope)}>tool policy</Link>; each owner can revoke theirs.
        </Paragraph>
      </div>
      {!scope.tenantId ? (
        <Alert type="info" showIcon title="Choose an organization in the header to see its devices." />
      ) : query.isError ? (
        <Alert type="error" showIcon title="Could not load the organization's devices"
               description={query.error instanceof HttpError ? query.error.message : String(query.error)} />
      ) : (
        <Table<OrganizationDevice>
          rowKey="device_id"
          loading={query.isLoading}
          dataSource={devices}
          pagination={false}
          locale={{ emptyText: "No one in this organization has registered a device." }}
          columns={[
            { title: "Device", dataIndex: "device_name", key: "name", render: (name: string) => <Text strong>{name}</Text> },
            {
              title: "Owner",
              key: "owner",
              render: (_, d) => <PrincipalName id={d.principal_id} labels={query.data?.principals} />,
            },
            {
              title: "Now",
              key: "connected",
              filters: [{ text: "Connected", value: true }, { text: "Offline", value: false }],
              onFilter: (value, d) => d.connected === value,
              render: (_, d) => (d.connected ? <Tag color="green">connected</Tag> : <Tag>offline</Tag>),
            },
            {
              title: "Commands",
              key: "sandbox",
              render: (_, d) =>
                d.sandboxed === false ? (
                  <Tooltip title="Its owner runs commands on it without a sandbox: an approved command can reach the whole machine.">
                    <Text type="warning"><WarningOutlined style={{ marginRight: 4 }} />{sandboxLine(d)}</Text>
                  </Tooltip>
                ) : (
                  <Text type={d.sandboxed === null ? "secondary" : undefined}>{sandboxLine(d)}</Text>
                ),
            },
            {
              title: "Owner's rules",
              dataIndex: "rule_count",
              key: "rules",
              align: "center" as const,
              render: (n: number) => (n ? n : <Text type="secondary">none</Text>),
            },
            { title: "Registered", key: "created", render: (_, d) => formatUnix(d.created_at) },
            { title: "Last connected", key: "last", render: (_, d) => formatUnix(d.last_connected_at) },
          ]}
        />
      )}
    </div>
  );
}
