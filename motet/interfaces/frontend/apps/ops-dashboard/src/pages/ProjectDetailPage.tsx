/**
 * Motet - Ops Dashboard - Project Detail Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     Organization › Projects › one project: everything set for it across
 *     Manage in one list (tool rules, approvers, provider tools, check
 *     settings, the action record and its reviewers, project facts, file
 *     sharing), each line linking to the page where it is changed. Read
 *     only: it reads the existing APIs and picks out the project's rows.
 *
 * Dependencies:
 *     - @tanstack/react-query: the reads
 *     - ../api/oversight, ../api/checks, ../api/actionRecord, ../api/memoryFacts, ../api/tenants: the lists
 *     - ../api/projectDetailRules: the lines
 *
 * Usage:
 *     <Route path="/organization/projects/:projectId" element={<ProjectDetailPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - A read that fails leaves its line out and is named under the list.
 */
import { Link, useParams } from "react-router-dom";
import { Alert, Card, Descriptions, Space, Spin, Tag, Typography } from "antd";
import { FolderOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { fetchApprovers, fetchProviderTools, fetchToolRules } from "../api/oversight";
import { fetchCheckSettings } from "../api/checks";
import { fetchRecordScopes, fetchReviewers } from "../api/actionRecord";
import { fetchProjectFacts, projectFactGroup } from "../api/memoryFacts";
import { fetchTenant } from "../api/tenants";
import { projectSettingLines } from "../api/projectDetailRules";
import { scopedPath } from "../api/scope";
import type { Scope } from "../hooks/useScope";

const { Title, Text } = Typography;

interface ProjectDetailPageProps {
  scope: Scope;
  authority: Authority;
  ownTenantId?: string | null;
}

export function ProjectDetailPage({ scope, authority, ownTenantId }: ProjectDetailPageProps) {
  const { projectId = "" } = useParams();
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const org: Scope = { tenantId, projectId: null };
  const here: Scope = { tenantId, projectId };
  const enabled = Boolean(tenantId && projectId);
  // The same query keys as the pages that own these lists, so their edits show here.
  const organization = useQuery({ queryKey: ["tenants", "organization", tenantId],
    queryFn: () => fetchTenant(tenantId as string, true), enabled });
  const rules = useQuery({ queryKey: ["tool-policy", "rules", tenantId], queryFn: () => fetchToolRules(org), enabled });
  const approvers = useQuery({ queryKey: ["tool-policy", "approvers", tenantId], queryFn: () => fetchApprovers(org),
    enabled });
  const providerTools = useQuery({ queryKey: ["tool-policy", "provider-tools", tenantId],
    queryFn: () => fetchProviderTools(org), enabled });
  const checks = useQuery({ queryKey: ["checks", "settings", tenantId], queryFn: () => fetchCheckSettings(org), enabled });
  const recordScopes = useQuery({ queryKey: ["action-record", "scopes", tenantId], queryFn: () => fetchRecordScopes(org),
    enabled });
  const reviewers = useQuery({ queryKey: ["action-record", "reviewers", tenantId], queryFn: () => fetchReviewers(org),
    enabled });
  const facts = useQuery({ queryKey: ["memory-project-facts", tenantId, projectId],
    queryFn: () => fetchProjectFacts(here, true), enabled });

  const project = organization.data?.projects?.find((p) => p.id === projectId);
  const reads = [organization, rules, approvers, providerTools, checks, recordScopes, reviewers, facts];
  const failed = reads.filter((r) => r.isError).map((r) => (r.error as Error).message);
  const lines = projectSettingLines(projectId, {
    rules: rules.data,
    approvers: approvers.data,
    providerTools: providerTools.data,
    checks: checks.data,
    recordScopes: recordScopes.data,
    reviewers: reviewers.data,
    factCount: facts.data ? facts.data.facts.filter((f) => projectFactGroup(f) === "current").length : undefined,
    fileSharing: project ? (project.file_sharing ?? null) : undefined,
    workflowSharing: project ? (project.workflow_sharing ?? null) : undefined,
    agentAccounts: project ? Boolean(project.agent_accounts) : undefined,
  });

  return (
    <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
      <div className="page-header">
        <Title level={2}>
          <FolderOutlined style={{ marginRight: 12 }} />
          {project?.name || projectId}
        </Title>
        <Space size={6}>
          <Text code>{projectId}</Text>
          {project?.status === "disabled" ? <Tag>Disabled</Tag> : <Tag color="green">Active</Tag>}
          <Link to={scopedPath("/organization", org)}>All projects</Link>
        </Space>
      </div>
      <Text type="secondary" style={{ maxWidth: 760 }}>
        What is set for this project across Manage. Each line is changed on the page it links to; settings for every
        project apply here too.
      </Text>
      {reads.some((r) => r.isLoading) ? <Spin /> : null}
      <Card style={{ maxWidth: 760 }}>
        <Descriptions column={1} size="small">
          {lines.map((line) => (
            <Descriptions.Item key={line.key} label={line.label}>
              <Space size={8} wrap>
                <Text>{line.value}</Text>
                <Link to={scopedPath(line.path, here, line.params)}>
                  Change
                </Link>
              </Space>
            </Descriptions.Item>
          ))}
        </Descriptions>
      </Card>
      {failed.length ? (
        <Alert type="warning" showIcon title="Some settings could not be read" description={failed.join(" · ")} />
      ) : null}
    </Space>
  );
}
