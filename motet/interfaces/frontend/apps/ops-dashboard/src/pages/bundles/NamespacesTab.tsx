/**
 * Motet - Ops Dashboard - Namespaces tab
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     The Namespaces tab of the Bundles page: for the organization chosen
 *     in the header, each namespace its installed bundles use (the prefix
 *     of every name a bundle registers) with the bundles in it: id, type,
 *     publisher (the organization's own, the platform's or a third
 *     party's) and the content version it runs. A namespace belongs to one
 *     publisher; one that lists more is marked.
 *
 * Dependencies:
 *     - api/deploy: fetchNamespaces (GET /api/v1/deploy/namespaces)
 *     - api/bundleRules: namespaceTableRows (one row per bundle)
 *     - hooks/useActor: useDeployTarget (who the actor is, which tenant to list)
 *
 * Usage:
 *     <NamespacesTab scope={scope} />
 *
 * Notes:
 *     - A tenant's admin lists its own organization; a platform admin names
 *       one in the header (the API answers 400 without one, so the tab asks
 *       for it instead of calling).
 *     - The project scope is ignored: namespaces are per tenant.
 */
import { useMemo } from "react";
import { Alert, Button, Card, Empty, Space, Table, Tag, Tooltip, Typography } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnsType } from "antd/es/table";
import { fetchNamespaces, namespacesQueryKey } from "../../api/deploy";
import { namespaceTableRows, type NamespaceTableRow } from "../../api/bundleRules";
import type { Scope } from "../../hooks/useScope";
import { useDeployTarget } from "../../hooks/useActor";
import { bundleTypeTag, publisherTag, shortVersion } from "./format";

const { Text } = Typography;

interface NamespacesTabProps {
  scope: Scope;
}

export function NamespacesTab({ scope }: NamespacesTabProps) {
  const queryClient = useQueryClient();
  const { actor, targetTenant } = useDeployTarget(scope);
  const needsTenant = actor.isPlatform && !targetTenant;

  const namespacesQuery = useQuery({
    queryKey: namespacesQueryKey(targetTenant),
    queryFn: () => fetchNamespaces(targetTenant),
    enabled: actor.loaded && !needsTenant,
    refetchInterval: 15000,
    retry: false,
  });

  const rows = useMemo(() => namespaceTableRows(namespacesQuery.data?.namespaces), [namespacesQuery.data]);
  const shownTenant = namespacesQuery.data?.tenant_id || targetTenant;

  const columns: ColumnsType<NamespaceTableRow> = [
    {
      title: "Namespace",
      key: "namespace",
      onCell: (row) => ({ rowSpan: row.namespaceRowSpan }),
      render: (_, row) => (
        <Space size={4} orientation="vertical">
          <Text code strong>
            {row.namespace}
          </Text>
          {row.publishers.length > 1 ? (
            <Tooltip title={`A namespace belongs to one publisher; bundles from ${row.publishers.join(", ")} use this one`}>
              <Tag color="orange" style={{ fontSize: 10 }}>
                {row.publishers.length} publishers
              </Tag>
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
    {
      title: "Bundle",
      key: "bundle_id",
      render: (_, row) => (row.bundle_id ? <Text code>{row.bundle_id}</Text> : <Text type="secondary">—</Text>),
    },
    {
      title: "Type",
      key: "type",
      render: (_, row) => bundleTypeTag(row.type),
    },
    {
      title: "Publisher",
      key: "publisher",
      render: (_, row) =>
        row.publisher ? (
          <Space size={4}>
            <Text code>{row.publisher}</Text>
            {publisherTag(row.publisher, shownTenant)}
          </Space>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
    {
      title: "Version",
      key: "bundle_version",
      render: (_, row) =>
        row.bundle_version ? (
          <Text code style={{ fontSize: 11 }} title={row.bundle_version}>
            {shortVersion(row.bundle_version)}
          </Text>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
  ];

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: namespacesQueryKey(targetTenant) });
  };

  return (
    <>
      {needsTenant ? (
        <Alert type="info" showIcon style={{ marginBottom: 12 }} title="Choose an organization in the header to see its namespaces" />
      ) : null}
      {namespacesQuery.error ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          title="Could not list namespaces"
          description={(namespacesQuery.error as Error).message}
        />
      ) : null}
      <Card
        title={
          <Space>
            <span>Namespaces</span>
            {shownTenant ? <Tag>{shownTenant}</Tag> : null}
          </Space>
        }
        extra={
          <Button size="small" icon={<ReloadOutlined />} onClick={refresh} loading={namespacesQuery.isFetching} disabled={needsTenant}>
            Refresh
          </Button>
        }
      >
        <Text type="secondary" style={{ display: "block", marginBottom: 12 }}>
          A namespace is the prefix of every name a bundle registers. One publisher&apos;s bundles share it.
        </Text>
        <Table<NamespaceTableRow>
          rowKey="key"
          columns={columns}
          dataSource={rows}
          loading={namespacesQuery.isLoading && !needsTenant}
          pagination={false}
          bordered
          size="small"
          locale={{
            emptyText: (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={
                  needsTenant || namespacesQuery.error ? "Nothing to show" : "No installed bundle declares a namespace"
                }
              />
            ),
          }}
        />
        <div style={{ marginTop: 8 }}>
          <Text type="secondary">Total: {namespacesQuery.data?.total ?? 0} namespace(s)</Text>
        </div>
      </Card>
    </>
  );
}
