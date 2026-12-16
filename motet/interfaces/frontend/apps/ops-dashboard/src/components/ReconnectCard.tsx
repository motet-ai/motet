/**
 * Motet - Ops Dashboard - Lockbox entries that need reconnecting
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-13
 *
 * Description:
 *     A card on Credentials listing the organization's people whose
 *     lockbox entry for a service no longer works (GET
 *     /api/v1/health/connections): the service, the person, which
 *     projects the entry serves, since when and why. The person reconnects
 *     it themselves, in their own lockbox, by signing in again or saving a
 *     new token; the card tells the admin whom to ask and shows no account
 *     name and no part of a token. Nothing shows when every entry works or
 *     the reader cannot see them (not the organization's admin).
 *
 * Usage:
 *     <ReconnectCard scope={scope} />
 */
import { Card, Table, Tag, Typography } from "antd";
import { DisconnectOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { entryServes, fetchConnections, healthKeys, reconnectReason, type Connection } from "../api/health";
import { formatUnix } from "../pages/bundles/format";
import type { Scope } from "../hooks/useScope";
import { PrincipalName } from "./PrincipalName";

const { Text } = Typography;

export function ReconnectCard({ scope }: { scope: Scope }) {
  const query = useQuery({
    queryKey: healthKeys.connections(scope.tenantId),
    queryFn: () => fetchConnections(scope),
    enabled: Boolean(scope.tenantId),
    refetchInterval: 60_000,
    retry: false,
  });
  const rows = query.data?.connections ?? [];
  if (!rows.length) return null;
  return (
    <Card
      size="small"
      style={{ marginBottom: 16 }}
      title={<span><DisconnectOutlined style={{ color: "#faad14", marginRight: 8 }} />Lockbox entries that need reconnecting</span>}
    >
      <Text type="secondary" style={{ display: "block", marginBottom: 8 }}>
        These people must reconnect the service in their own lockbox, by signing in again or saving a new token;
        until they do, their agents cannot use its tools.
      </Text>
      <Table<Connection>
        size="small"
        rowKey={(r) => `${r.server_id}:${r.project_id}:${r.principal_id}`}
        dataSource={rows}
        pagination={false}
        columns={[
          { title: "Service", key: "server", render: (_, r) => <Tag>{r.server_id}</Tag> },
          { title: "Person", key: "person", render: (_, r) => <PrincipalName id={r.principal_id} labels={query.data?.principals} /> },
          { title: "Serves", key: "project", render: (_, r) => entryServes(r.project_id) },
          { title: "Since", key: "since", render: (_, r) => formatUnix(r.since) },
          { title: "Why", key: "why", render: (_, r) => <Text type="secondary">{reconnectReason(r.reason)}</Text> },
        ]}
      />
    </Card>
  );
}
