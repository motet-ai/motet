/**
 * Motet - Ops Dashboard - Organization Settings Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     Organization › Projects and Organization › Settings (``part``).
 *
 *     Projects: an organization's projects, for its administrator: create a project,
 *     rename it, disable it (requests that work in it are refused; its
 *     data is kept) and enable it again, delete a disabled project and
 *     everything it holds (it cannot be undone; a delete left part way
 *     says what is left and is run again), choose who may share a file
 *     with it (members, only admins, or nobody), and choose whether its
 *     members may give the agent's own code their accounts (off unless
 *     turned on). A project keeps its own
 *     conversations, memory, credentials and bundle state; everyone in the
 *     organization can use every active project.
 *
 *     A project's name opens its detail view (ProjectDetailPage): what is
 *     set for it across Manage.
 *
 *     Settings: the organization's name and id, its admin access to
 *     people's data (changed on Privacy), and where each organization-wide
 *     setting is changed.
 *
 *     A tenant admin manages its own organization (its identity's tenant,
 *     whatever the URL says). A platform admin manages the organization
 *     chosen in the header.
 *
 * Dependencies:
 *     - @tanstack/react-query: organization query and project mutations
 *     - ../api/tenants: fetchTenant, createProject, updateProject, deleteProject
 *     - ../api/adminAccessRules: the setting's label
 *     - ../api/privacyRules: file and workflow sharing in words
 *     - ../components/scopeRules: projectIdFromName, PROJECT_ID_PATTERN, withProject
 *
 * Usage:
 *     <OrganizationSettingsPage part="projects" scope={scope} authority={authority} ownTenantId={userTenantId} />
 *     <OrganizationSettingsPage part="settings" scope={scope} authority={authority} ownTenantId={userTenantId} />
 *
 * Notes:
 *     - The ``default`` project is where requests that name no project
 *       work, so it is never disabled or deleted; it can be renamed.
 *     - A create or update puts the project the API returned into this
 *       page's organization (``withProject``) so the table shows it at
 *       once, then invalidates every ``["tenants", …]`` query, so the
 *       header's project selector picks up a new or disabled project too.
 */
import { useState } from "react";
import {
  Alert,
  Button,
  Descriptions,
  Empty,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { BankOutlined, LockOutlined, PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import {
  createProject,
  deleteProject,
  projectDeleteOutcome,
  fetchTenant,
  updateProject,
  type ProjectInfo,
  type TenantInfo,
} from "../api/tenants";
import { adminDataAccessLabel, parseAdminDataAccess } from "../api/adminAccessRules";
import {
  AGENT_ACCOUNTS_ON, AGENT_ACCOUNTS_TITLE, FILE_SHARING_MODES, agentAccountsLabel, fileSharingLabel, workflowSharingLabel,
} from "../api/privacyRules";
import { scopedPath } from "../api/scope";
import { PROJECT_ID_PATTERN, projectIdFromName, withProject } from "../components/scopeRules";
import { PageIntro } from "../components/PageIntro";

const { Title, Text, Paragraph } = Typography;

const DEFAULT_PROJECT_ID = "default";

/** Who may share a file with the project, as an admin reads it. */
const FILE_SHARING_OPTIONS = FILE_SHARING_MODES.map((value) => ({ value, label: fileSharingLabel(value) }));
const WORKFLOW_SHARING_OPTIONS = FILE_SHARING_MODES.map((value) => ({ value, label: workflowSharingLabel(value) }));

/** Where each organization-wide setting is changed. */
const ORGANIZATION_SETTINGS = [
  { label: "Admin access to people's data, retention, deleting a person's data", path: "/privacy" },
  { label: "Tool rules, approvers and provider tools", path: "/oversight/tool-policy" },
  { label: "Checks on what agents send and receive", path: "/oversight/checks" },
  { label: "The action record and its reviewers", path: "/oversight/action-record" },
  { label: "Model provider keys and own key only", path: "/credentials/model-keys" },
  { label: "Credentials and connected accounts", path: "/credentials" },
  { label: "Daily and monthly budgets", path: "/cost/budgets" },
  { label: "Installed bundles and what they may reach", path: "/tools/bundles" },
];

interface OrganizationSettingsPageProps {
  /** The projects, or the organization's own settings. */
  part: "projects" | "settings";
  scope: Scope;
  authority: Authority;
  /** The signed-in principal's tenant (identity), for a tenant admin. */
  ownTenantId?: string | null;
}

interface NewProjectValues {
  name: string;
  id: string;
  description?: string;
}

export function OrganizationSettingsPage({ part, scope, authority, ownTenantId }: OrganizationSettingsPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const queryClient = useQueryClient();
  const [createOpen, setCreateOpen] = useState(false);
  const [idEdited, setIdEdited] = useState(false);
  const [renaming, setRenaming] = useState<ProjectInfo | null>(null);
  const [createForm] = Form.useForm<NewProjectValues>();
  const [renameForm] = Form.useForm<{ name: string }>();

  const organizationKey = ["tenants", "organization", tenantId];
  const { data: organization, isLoading, error, refetch, isFetching } = useQuery({
    queryKey: organizationKey,
    queryFn: () => fetchTenant(tenantId as string, true),
    enabled: Boolean(tenantId),
  });

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["tenants"] });

  const createMutation = useMutation({
    mutationFn: (values: NewProjectValues) =>
      createProject(tenantId as string, {
        id: values.id.trim(),
        name: values.name.trim(),
        description: values.description?.trim() || undefined,
      }),
    onSuccess: (project) => {
      message.success(`Project ${project.name} created`);
      queryClient.setQueryData<TenantInfo>(organizationKey, (current) => withProject(current, project));
      setCreateOpen(false);
      createForm.resetFields();
      setIdEdited(false);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const updateMutation = useMutation({
    mutationFn: (args: {
      project: ProjectInfo;
      payload: { name?: string; status?: string; file_sharing?: string; workflow_sharing?: string; agent_accounts?: boolean };
    }) =>
      updateProject(tenantId as string, args.project.id, args.payload),
    onSuccess: (project, args) => {
      queryClient.setQueryData<TenantInfo>(organizationKey, (current) => withProject(current, project));
      if (args.payload.file_sharing) {
        const label = FILE_SHARING_OPTIONS.find((o) => o.value === project.file_sharing)?.label ?? project.file_sharing;
        message.success(`${project.name}: ${label}`);
      } else if (args.payload.workflow_sharing) {
        message.success(`${project.name}: ${workflowSharingLabel(project.workflow_sharing)}`);
      } else if (args.payload.agent_accounts !== undefined) {
        message.success(`${project.name}: ${agentAccountsLabel(Boolean(project.agent_accounts))}`);
      } else if (args.payload.status) {
        message.success(`${project.name} ${project.status === "disabled" ? "disabled" : "enabled"}`);
      } else {
        message.success(`Renamed to ${project.name}`);
      }
      setRenaming(null);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const deleteMutation = useMutation({
    mutationFn: (project: ProjectInfo) => deleteProject(tenantId as string, project.id),
    onSuccess: (report) => {
      const outcome = projectDeleteOutcome(report);
      if (outcome.ok) message.success(outcome.text);
      else message.warning(outcome.text, 10);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  if (!tenantId) {
    return (
      <div>
        <Title level={2}>
          <BankOutlined style={{ marginRight: 12 }} />
          {part === "projects" ? "Projects" : "Organization settings"}
        </Title>
        <Empty description="Choose an organization in the header to manage its projects." />
      </div>
    );
  }

  const projects = organization?.projects ?? [];
  const organizationName = organization?.name || tenantId;

  const columns = [
    {
      title: "Project",
      dataIndex: "name",
      key: "name",
      render: (name: string, record: ProjectInfo) => (
        <Space size="small">
          <Link to={scopedPath(`/organization/projects/${encodeURIComponent(record.id)}`, { tenantId, projectId: null })}>
            <Text strong>{name || record.id}</Text>
          </Link>
          {record.id === DEFAULT_PROJECT_ID ? <Tag>Default</Tag> : null}
        </Space>
      ),
    },
    {
      title: "ID",
      dataIndex: "id",
      key: "id",
      render: (id: string) => <Text code>{id}</Text>,
    },
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      render: (status: string) => (
        <Tag color={status === "disabled" ? "default" : "green"}>
          {status === "disabled" ? "Disabled" : "Active"}
        </Tag>
      ),
    },
    {
      title: (
        <Tooltip title="Who may share their files with the project. Changing it unshares nothing.">
          <span>File sharing</span>
        </Tooltip>
      ),
      dataIndex: "file_sharing",
      key: "file_sharing",
      render: (value: string | undefined, record: ProjectInfo) => (
        <Select
          size="small"
          style={{ minWidth: 220 }}
          aria-label={`Who can share files in ${record.name || record.id}`}
          value={value || "members"}
          options={FILE_SHARING_OPTIONS}
          loading={updateMutation.isPending && updateMutation.variables?.project.id === record.id}
          onChange={(next: string) => updateMutation.mutate({ project: record, payload: { file_sharing: next } })}
        />
      ),
    },
    {
      title: (
        <Tooltip title="Who may share a workflow they saved with the project, so everyone working there can run it. Changing it unshares nothing.">
          <span>Workflow sharing</span>
        </Tooltip>
      ),
      dataIndex: "workflow_sharing",
      key: "workflow_sharing",
      render: (value: string | undefined, record: ProjectInfo) => (
        <Select
          size="small"
          style={{ minWidth: 240 }}
          aria-label={`Who can share workflows in ${record.name || record.id}`}
          value={value || "members"}
          options={WORKFLOW_SHARING_OPTIONS}
          loading={updateMutation.isPending && updateMutation.variables?.project.id === record.id}
          onChange={(next: string) => updateMutation.mutate({ project: record, payload: { workflow_sharing: next } })}
        />
      ),
    },
    {
      title: (
        <Tooltip title="Whether a member may let the code an agent runs in a workspace act as them at a service, with an account they chose in their Lockbox. The code never holds the credential. Turning it off stops every such use and keeps what each person chose.">
          <span>{AGENT_ACCOUNTS_TITLE}</span>
        </Tooltip>
      ),
      dataIndex: "agent_accounts",
      key: "agent_accounts",
      render: (value: boolean | undefined, record: ProjectInfo) => (
        <Switch
          size="small"
          aria-label={`${AGENT_ACCOUNTS_ON} in ${record.name || record.id}`}
          checked={Boolean(value)}
          loading={updateMutation.isPending && updateMutation.variables?.project.id === record.id}
          onChange={(next: boolean) => updateMutation.mutate({ project: record, payload: { agent_accounts: next } })}
        />
      ),
    },
    {
      title: "Description",
      dataIndex: "description",
      key: "description",
      render: (description?: string | null) =>
        description ? <Text type="secondary">{description}</Text> : <Text type="secondary">—</Text>,
    },
    {
      title: "Actions",
      key: "actions",
      render: (_: unknown, record: ProjectInfo) => {
        const isDefault = record.id === DEFAULT_PROJECT_ID;
        const disabled = record.status === "disabled";
        return (
          <Space size="small" wrap>
            <Button
              size="small"
              onClick={() => {
                setRenaming(record);
                renameForm.setFieldsValue({ name: record.name || record.id });
              }}
            >
              Rename
            </Button>
            {isDefault ? null : disabled ? (
              <Button
                size="small"
                loading={updateMutation.isPending && updateMutation.variables?.project.id === record.id}
                onClick={() => updateMutation.mutate({ project: record, payload: { status: "active" } })}
              >
                Enable
              </Button>
            ) : (
              <Popconfirm
                title={`Disable ${record.name || record.id}?`}
                description="Requests that work in this project are refused until it is enabled again. Its data is kept."
                okText="Disable"
                onConfirm={() => updateMutation.mutate({ project: record, payload: { status: "disabled" } })}
              >
                <Button size="small">Disable</Button>
              </Popconfirm>
            )}
            {disabled && !isDefault ? (
              <Popconfirm
                title={`Delete ${record.name || record.id} and everything in it?`}
                description="Its conversations, memory, files, sign-ins and settings are deleted. It cannot be undone."
                okText="Delete"
                okButtonProps={{ danger: true }}
                onConfirm={() => deleteMutation.mutate(record)}
              >
                <Button size="small" danger loading={deleteMutation.isPending && deleteMutation.variables?.id === record.id}>
                  Delete
                </Button>
              </Popconfirm>
            ) : null}
          </Space>
        );
      },
    },
  ];

  return (
    <div>
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        <div
          className="page-header"
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "flex-start",
            gap: 16,
            flexWrap: "wrap",
          }}
        >
          <div>
            <Title level={2}>
              <BankOutlined style={{ marginRight: 12 }} />
              {part === "projects" ? "Projects" : "Organization settings"}
            </Title>
            <Text type="secondary">
              {organizationName}
              {authority.platformAdmin && organizationName !== tenantId ? ` · tenant id ${tenantId}` : ""}
            </Text>
          </div>
          <Space wrap>
            <Button icon={<ReloadOutlined />} loading={isFetching} onClick={() => void refetch()}>
              Refresh
            </Button>
            {part === "projects" ? (
              <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
                New project
              </Button>
            ) : null}
          </Space>
        </div>

        {part === "projects" ? (
          <>
        <PageIntro>
          Each project keeps its own conversations, memory and credentials. Bundles, budgets and model keys are shared.
        </PageIntro>

        {error ? (
          <Alert
            type="error"
            showIcon
            title="Could not load this organization"
            description={error instanceof Error ? error.message : String(error)}
          />
        ) : null}

        {isLoading ? (
          <Spin />
        ) : (
          <Table
            rowKey="id"
            columns={columns}
            dataSource={projects}
            pagination={false}
            locale={{ emptyText: "No projects" }}
          />
        )}
          </>
        ) : null}

        {part === "settings" && error ? (
          <Alert
            type="error"
            showIcon
            title="Could not load this organization"
            description={error instanceof Error ? error.message : String(error)}
          />
        ) : null}
        {part === "settings" && organization ? (
          <>
            <Descriptions column={1} bordered size="small" style={{ maxWidth: 760 }}>
              <Descriptions.Item label="Name">{organization.name || organization.id}</Descriptions.Item>
              <Descriptions.Item label="Organization id">
                <Text code>{organization.id}</Text>
              </Descriptions.Item>
              <Descriptions.Item label="Active projects">
                {projects.filter((p) => p.status !== "disabled").length}
              </Descriptions.Item>
              <Descriptions.Item label="Admin access to people's data">
                <Space size={4} wrap>
                  <LockOutlined />
                  <Tag color={parseAdminDataAccess(organization.admin_data_access) === "off" ? "green" : "orange"}>
                    {adminDataAccessLabel(organization.admin_data_access)}
                  </Tag>
                  <Link to={scopedPath("/privacy", { tenantId, projectId: null })}>Change on Privacy</Link>
                </Space>
              </Descriptions.Item>
            </Descriptions>
            <Title level={4} style={{ marginBottom: 0 }}>
              Where the rest is set
            </Title>
            <Space orientation="vertical" size={4}>
              {ORGANIZATION_SETTINGS.map((item) => (
                <Link key={item.path} to={scopedPath(item.path, { tenantId, projectId: null })}>
                  {item.label}
                </Link>
              ))}
            </Space>
          </>
        ) : null}
      </Space>

      <Modal
        title="New project"
        open={createOpen}
        onCancel={() => {
          setCreateOpen(false);
          setIdEdited(false);
        }}
        onOk={() => createForm.submit()}
        okText="Create"
        confirmLoading={createMutation.isPending}
        destroyOnHidden
      >
        <Form
          form={createForm}
          layout="vertical"
          onFinish={(values) => createMutation.mutate(values)}
          onValuesChange={(changed: Partial<NewProjectValues>) => {
            if ("id" in changed) {
              setIdEdited(true);
            } else if ("name" in changed && !idEdited) {
              createForm.setFieldsValue({ id: projectIdFromName(changed.name || "") });
            }
          }}
        >
          <Form.Item name="name" label="Name" rules={[{ required: true, whitespace: true, message: "Name the project" }]}>
            <Input placeholder="Research" autoFocus />
          </Form.Item>
          <Form.Item
            name="id"
            label="Project ID"
            extra="Used by the API (X-Project-Id). Lowercase letters, digits, - and _. It cannot be changed later."
            rules={[
              { required: true, message: "A project ID is required" },
              { pattern: PROJECT_ID_PATTERN, message: "Lowercase letters, digits, - and _, starting with a letter or digit" },
            ]}
          >
            <Input placeholder="research" />
          </Form.Item>
          <Form.Item name="description" label="Description">
            <Input.TextArea rows={2} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={renaming ? `Rename ${renaming.name || renaming.id}` : "Rename"}
        open={renaming !== null}
        onCancel={() => setRenaming(null)}
        onOk={() => renameForm.submit()}
        okText="Rename"
        confirmLoading={updateMutation.isPending}
        destroyOnHidden
      >
        <Form
          form={renameForm}
          layout="vertical"
          onFinish={(values) =>
            renaming && updateMutation.mutate({ project: renaming, payload: { name: values.name.trim() } })
          }
        >
          <Form.Item name="name" label="Name" rules={[{ required: true, whitespace: true, message: "Name the project" }]}>
            <Input autoFocus />
          </Form.Item>
          <Text type="secondary">The project ID ({renaming?.id}) stays the same.</Text>
        </Form>
      </Modal>
    </div>
  );
}
