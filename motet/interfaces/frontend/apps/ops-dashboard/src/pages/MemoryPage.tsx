/**
 * Motet - Ops Dashboard - Memory Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     Manage › Memory: the organization's view of what agents remember in a
 *     project, for its tenant admins (a platform admin picks the
 *     organization first). Two tabs:
 *
 *     - People: the project's totals and one row per person with facts,
 *       counted by kind, source and status with first and last dates
 *       (GET /api/v1/memories/facts/summary). No fact text. A row opens the
 *       person's drawer (``memory/PersonFactsDrawer``): their facts as rows
 *       without text, and View, Export and Forget, each recorded in Audit.
 *     - Project facts (``memory/ProjectFactsPanel``): facts an admin writes
 *       that every agent takes as true for everyone in the project.
 *
 *     The open tab and person are in the URL (``tab``, ``person``) so a
 *     link or reload reopens them; fact text never is.
 *
 * Usage:
 *     <Route path="/data/memory" element={<RequireAuthority need="tenant" authority={authority}>
 *       <MemoryPage scope={scope} authority={authority} />
 *     </RequireAuthority>} />
 *
 * Notes:
 *     - A failed load is shown as an error with the API's message, never as
 *       an empty list.
 *     - The tabs leave room for policy per project and agent, conflicts
 *       and health when the API serves them.
 */
import { useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import { Alert, Button, Card, Empty, Space, Statistic, Table, Tabs, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { DatabaseOutlined, ReloadOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import {
  FACT_KINDS,
  FACT_SOURCES,
  fetchFactSummary,
  projectTotals,
  type PersonFactSummary,
} from "../api/memoryFacts";
import { PrincipalName } from "../components/PrincipalName";
import type { Scope } from "../hooks/useScope";
import { CountTags, When } from "./memory/FactTags";
import { PersonFactsDrawer } from "./memory/PersonFactsDrawer";
import { ProjectFactsPanel } from "./memory/ProjectFactsPanel";

const { Title, Text, Paragraph } = Typography;

interface MemoryPageProps {
  scope: Scope;
  authority: Authority;
}

type TabKey = "people" | "project";

export function MemoryPage({ scope, authority }: MemoryPageProps) {
  const [searchParams, setSearchParams] = useSearchParams();
  const tab: TabKey = searchParams.get("tab") === "project" ? "project" : "people";
  const personId = searchParams.get("person");
  const needsOrganization = authority.platformAdmin && !scope.tenantId;

  const setParam = (key: string, value: string | null) => {
    const next = new URLSearchParams(searchParams);
    if (value) next.set(key, value);
    else next.delete(key);
    setSearchParams(next, { replace: key === "tab" });
  };

  const summary = useQuery({
    queryKey: ["memory-fact-summary", scope.tenantId, scope.projectId],
    queryFn: () => fetchFactSummary(scope),
    enabled: !needsOrganization,
    placeholderData: undefined,
  });
  const data = summary.data;
  const labels = data?.principals ?? {};
  const totals = useMemo(() => (data ? projectTotals(data) : null), [data]);
  const personSummary = data?.people.find((p) => p.principal_id === personId);

  const columns: ColumnsType<PersonFactSummary> = [
    {
      title: "Person",
      dataIndex: "principal_id",
      key: "person",
      ellipsis: true,
      render: (id: string) => <PrincipalName id={id} labels={labels} />,
    },
    {
      title: "Facts",
      key: "facts",
      width: 150,
      sorter: (a, b) => a.current - b.current,
      render: (_: unknown, row: PersonFactSummary) => (
        <span>
          <Text strong>{row.current}</Text> current
          {row.held ? <Text type="warning">, {row.held} held</Text> : null}
          {row.superseded ? <Text type="secondary">, {row.superseded} replaced</Text> : null}
        </span>
      ),
    },
    {
      title: "Kinds",
      key: "kinds",
      render: (_: unknown, row: PersonFactSummary) => <CountTags counts={row.kinds} order={FACT_KINDS} kind="kind" />,
    },
    {
      title: "Sources",
      key: "sources",
      render: (_: unknown, row: PersonFactSummary) => (
        <CountTags counts={row.sources} order={FACT_SOURCES} kind="source" />
      ),
    },
    {
      title: "First stored",
      dataIndex: "first_at",
      key: "first_at",
      width: 120,
      render: (v?: string | null) => <When value={v} />,
    },
    {
      title: "Last updated",
      dataIndex: "last_at",
      key: "last_at",
      width: 120,
      sorter: (a, b) => Date.parse(a.last_at || "0") - Date.parse(b.last_at || "0"),
      render: (v?: string | null) => <When value={v} />,
    },
    {
      title: "",
      key: "open",
      width: 80,
      render: (_: unknown, row: PersonFactSummary) => (
        <Button size="small" type="link" onClick={() => setParam("person", row.principal_id)}>
          Open
        </Button>
      ),
    },
  ];

  const people = (
    <Space orientation="vertical" size={16} style={{ width: "100%" }}>
      {summary.isError ? (
        <Alert
          type="error"
          showIcon
          title="Could not load memory for this project"
          description={(summary.error as Error).message}
          action={<Button size="small" onClick={() => summary.refetch()}>Retry</Button>}
        />
      ) : null}
      {data?.truncated ? (
        <Alert
          type="warning"
          showIcon
          title="Counts cover the newest facts only"
          description="This project holds more facts than the count reads at once, so older facts are missing from these numbers."
        />
      ) : null}
      {totals ? (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(170px, 1fr))", gap: 12 }}>
          <Card size="small">
            <Statistic title="People with facts" value={totals.people} />
          </Card>
          <Card size="small">
            <Statistic title="Current facts" value={totals.current} />
          </Card>
          <Card size="small">
            <Statistic title="Replaced facts" value={totals.superseded} />
          </Card>
          <Card size="small">
            <Statistic title="Project facts" value={totals.projectFacts} />
          </Card>
          <Card size="small">
            <Statistic
              title="Last updated"
              value={totals.lastAt ? new Date(totals.lastAt).toLocaleDateString() : "—"}
            />
          </Card>
        </div>
      ) : null}
      {summary.isError && !data ? null : (
      <Card size="small">
        <Table<PersonFactSummary>
          rowKey="principal_id"
          size="small"
          columns={columns}
          dataSource={data?.people ?? []}
          loading={summary.isLoading}
          pagination={{ pageSize: 50, hideOnSinglePage: true }}
          onRow={(row) => ({ onClick: () => setParam("person", row.principal_id), style: { cursor: "pointer" } })}
          locale={{
            emptyText: summary.isError ? (
              " "
            ) : (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={
                  <Space orientation="vertical" size={4} style={{ maxWidth: 560 }}>
                    <Text strong>No one has facts in this project yet.</Text>
                    <Text type="secondary">
                      Agents keep a fact when a person tells them something worth remembering, such as a preference or
                      where they work. Each person sees, edits and forgets their own facts in Chat Explorer. This page
                      counts them per person, without their text.
                    </Text>
                  </Space>
                }
              />
            ),
          }}
        />
      </Card>
      )}
    </Space>
  );

  return (
    <div>
      <Space style={{ width: "100%", justifyContent: "space-between" }} align="start">
        <div>
          <Title level={3} style={{ marginBottom: 4 }}>
            <DatabaseOutlined /> Memory
          </Title>
          <Paragraph type="secondary" style={{ maxWidth: 760, marginBottom: 0 }}>
            What agents remember in this project. You see a person's facts by kind and source, not what they say.
          </Paragraph>
          {data ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              Organization {data.tenant_id} · project {data.project_id}
            </Text>
          ) : null}
        </div>
        {!needsOrganization ? (
          <Button icon={<ReloadOutlined />} onClick={() => summary.refetch()} loading={summary.isFetching}>
            Refresh
          </Button>
        ) : null}
      </Space>

      {needsOrganization ? (
        <Alert
          style={{ marginTop: 16 }}
          type="info"
          showIcon
          title="Choose an organization"
          description="Memory is kept per organization and project. Pick one in the header to see it."
        />
      ) : (
        <Tabs
          style={{ marginTop: 8 }}
          activeKey={tab}
          onChange={(key) => setParam("tab", key === "people" ? null : key)}
          items={[
            {
              key: "people",
              label: data ? `People (${data.people.length})` : "People",
              children: people,
            },
            { key: "project", label: "Project facts", children: <ProjectFactsPanel scope={scope} /> },
          ]}
        />
      )}

      <PersonFactsDrawer
        scope={scope}
        personId={needsOrganization ? null : personId}
        labels={labels}
        summary={personSummary}
        onClose={() => setParam("person", null)}
      />
    </div>
  );
}
