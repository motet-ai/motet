/**
 * Motet - Ops Dashboard - Home Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Where an organization's admin lands in Manage, answering "is it
 *     working for people?" from one read (GET /api/v1/health, the last 24
 *     hours): what needs them now (people who must reconnect a service, an
 *     MCP server that cannot be reached or needs sign-in, a bundle that
 *     failed to start), how the agents are answering (turns, failures, the
 *     slowest median reply), the runs and why the failed ones failed (with
 *     agents that could not start), and approval requests waiting. Each
 *     line links to where the admin acts or looks: Credentials, Tools and
 *     skills, Activity › Runs, Approvals. Activity's pages close the page.
 *
 * Dependencies:
 *     - antd: Card, Statistic, List, Typography
 *     - @tanstack/react-query: the health read
 *     - ../api/health: fetchHealth and the wording rules
 *     - ../api/oversight: fetchApprovals, the waiting requests (refetched when approvals change)
 *     - ../hooks/useRecordsRefetch: that refetch; the health read itself is once a minute
 *     - ../api/scope: scopedPath (links keep the scope)
 *
 * Usage:
 *     <Route path="/home" element={<HomePage scope={scope} />} />
 *
 * Notes:
 *     - Gated to the organization's admin by the route; the platform role
 *       lands on Seats and picks an organization to see an organization's
 *       Home. Seats, workers and workspaces never show here.
 */
import { Link } from "react-router-dom";
import { Alert, Card, Col, List, Row, Space, Statistic, Typography } from "antd";
import {
  CheckCircleOutlined,
  ExclamationCircleOutlined,
  HistoryOutlined,
  HomeOutlined,
  RobotOutlined,
} from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { agentTotals, attentionLine, causeLines, failureRate, fetchHealth, healthKeys } from "../api/health";
import { fetchApprovals } from "../api/oversight";
import { HttpError } from "../api/http";
import { scopedPath } from "../api/scope";
import { replyText } from "../api/vocabulary";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { NAV_GROUPS } from "../layout/navModel";

const { Title, Paragraph, Text } = Typography;

const ACTIVITY_PAGES = NAV_GROUPS.flatMap((g) => g.entries).find((e) => e.key === "activity")?.pages ?? [];

const ACTIVITY_DETAIL: Record<string, string> = {
  "/activity/runs": "every run, with its flow and outcome",
  "/activity/logs": "what agents, tools and bundles wrote",
  "/activity/audit": "who did what, and access to people's data",
  "/activity/agent-actions": "what agents said and did, where the record is on",
};

interface HomePageProps {
  scope: Scope;
}

export function HomePage({ scope }: HomePageProps) {
  // The waiting count follows approvals as they change (the pending list, a light read); the 24-hour
  // numbers are read once a minute: a health read is three audit queries over a day of rows.
  const { every } = useRecordsRefetch(["approvals"], [["approvals", "list", "pending"]]);
  const waiting = useQuery({
    queryKey: ["approvals", "list", "pending"],
    queryFn: () => fetchApprovals("pending"),
    refetchInterval: every(15_000),
  });
  const health = useQuery({
    queryKey: healthKeys.summary(scope.tenantId),
    queryFn: () => fetchHealth(scope),
    refetchInterval: 60_000,
    retry: false,
  });
  const data = health.data;
  const totals = agentTotals(data?.agents ?? []);
  const runs = data?.runs;
  const causes = runs ? causeLines(runs) : [];
  const attention = data?.attention ?? [];
  const noOrganization = health.error instanceof HttpError && health.error.status === 400;

  return (
    <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
      <Title level={2} className="page-header">
        <HomeOutlined style={{ marginRight: 12 }} />
        Home
      </Title>
      {noOrganization ? (
        <Alert type="info" showIcon title="Choose an organization in the header to see how its agents are doing." />
      ) : health.isError ? (
        <Alert type="error" showIcon title="Could not load the organization's health"
               description={(health.error as Error).message} />
      ) : null}
      {attention.length > 0 ? (
        <Card title={<Space><ExclamationCircleOutlined style={{ color: "#faad14" }} />Needs you</Space>}>
          <List
            size="small"
            dataSource={attention}
            renderItem={(item) => {
              const line = attentionLine(item);
              return (
                <List.Item>
                  <Link to={scopedPath(line.path, scope)}>{line.text}</Link>
                </List.Item>
              );
            }}
          />
        </Card>
      ) : null}
      <Row gutter={[16, 16]}>
        <Col xs={24} lg={8}>
          <Card title={<Space><RobotOutlined />Agents, last 24 hours</Space>}
                extra={<Link to={scopedPath("/agents", scope)}>Agents</Link>}>
            <Space size="large" wrap>
              <Statistic title="Turns" value={totals.turns} loading={health.isLoading} />
              <Statistic title="Failed" value={totals.failed} loading={health.isLoading}
                         styles={{ content: { color: totals.failed ? "#cf1322" : undefined } }} />
            </Space>
            {totals.slowest ? (
              <Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0 }}>
                Slowest median reply: {replyText(totals.slowest.median_reply_seconds ?? 0)} ({totals.slowest.agent_id})
              </Paragraph>
            ) : null}
          </Card>
        </Col>
        <Col xs={24} lg={8}>
          <Card title={<Space><HistoryOutlined />Runs, last 24 hours</Space>}
                extra={<Link to={scopedPath("/activity/runs", scope)}>Runs</Link>}>
            <Space size="large" wrap>
              <Statistic title="Runs" value={runs?.total ?? 0} loading={health.isLoading} />
              <Statistic title="Failed" value={runs?.failed ?? 0} loading={health.isLoading}
                         suffix={runs && failureRate(runs.failed, runs.total) !== null
                           ? <Text type="secondary" style={{ fontSize: 14 }}>({failureRate(runs.failed, runs.total)}%)</Text>
                           : undefined}
                         styles={{ content: { color: runs?.failed ? "#cf1322" : undefined } }} />
            </Space>
            {causes.length > 0 ? (
              <Space orientation="vertical" size={2} style={{ marginTop: 12 }}>
                {causes.map((line) => (
                  <Text key={line.cause} type="secondary">{line.count} because {line.text}</Text>
                ))}
              </Space>
            ) : null}
            {runs?.start_failures ? (
              <Paragraph type="danger" style={{ marginTop: 8, marginBottom: 0 }}>
                Agents could not start {runs.start_failures} {runs.start_failures === 1 ? "time" : "times"}.
              </Paragraph>
            ) : null}
          </Card>
        </Col>
        <Col xs={24} lg={8}>
          <Card title={<Space><CheckCircleOutlined />Approvals</Space>}
                extra={<Link to={scopedPath("/oversight/approvals", scope)}>Open Approvals</Link>}>
            <Statistic title="Waiting for a decision" value={waiting.data?.approvals.length ?? 0} loading={waiting.isLoading} />
            <Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0 }}>
              Calls your tool policy holds for approval wait here until someone decides them.
            </Paragraph>
          </Card>
        </Col>
      </Row>
      <Card title={<Space><HistoryOutlined />Activity</Space>}>
        <Space orientation="vertical" size={8}>
          {ACTIVITY_PAGES.map((page) => (
            <span key={page.path}>
              <Link to={scopedPath(page.path, scope)}>{page.label}</Link>
              {ACTIVITY_DETAIL[page.path] ? <Text type="secondary">: {ACTIVITY_DETAIL[page.path]}</Text> : null}
            </span>
          ))}
        </Space>
      </Card>
    </Space>
  );
}
