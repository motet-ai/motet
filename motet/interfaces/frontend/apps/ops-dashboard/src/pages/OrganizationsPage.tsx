/**
 * Motet - Ops Dashboard - Organizations Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Description:
 *     The platform admin's catalog of organizations (tenants) and their
 *     projects, which feeds the header's organization and project
 *     selectors: create (with the starter MCP servers checked, installed
 *     with their first review), disable, enable and delete organizations; add,
 *     disable, enable and delete projects (a disabled one, with everything it
 *     holds). The tenant id is its own
 *     column. A Providers column gives each organization's model keys in
 *     one line (own keys, platform keys) and links to its Providers tab on
 *     the Models page. A Plan column gives each organization's plan as
 *     it applies (its own values in bold, its admin's seat budget limit
 *     when it has one; "No compute domain" when it has none), and the
 *     cell or the Plan action opens the plan editor
 *     (``PlanEditorModal``): the organization's tier, seat budget, largest
 *     size class and seats per package, each empty for its tier's. An
 *     organization's admin manages its own projects on Organization
 *     settings.
 *
 * Last Modified: 2026-11-30
 *
 * Notes:
 *     The ``default`` project is never disabled or deleted (the API
 *     refuses both), so it has no Disable or Delete action.
 */
import { useState } from "react";
import {
  Alert,
  Button,
  Checkbox,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import { message } from "../antdApp";
import { GlobalOutlined, PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Scope } from "../hooks/useScope";
import { Link } from "react-router-dom";
import { fetchProviderSummary } from "../api/providers";
import { PlanEditorModal } from "../components/PlanEditorModal";
import { planFor, planParts } from "../api/planRules";
import {
  TENANTS_CATALOG_QUERY_KEY,
  createProject,
  createTenant,
  newOrganizationPeopleNote,
  STARTER_SERVERS,
  deleteProject,
  projectDeleteOutcome,
  deleteTenant,
  ensureTenantDefaults,
  fetchTenantCatalog,
  fetchTenantPlans,
  TENANT_PLANS_QUERY_KEY,
  updateProject,
  updateTenant,
  type ProjectInfo,
  type TenantInfo,
} from "../api/tenants";

const { Title, Text } = Typography;

interface OrganizationsPageProps {
  scope: Scope;
}

export function OrganizationsPage({ scope }: OrganizationsPageProps) {
  void scope;
  const queryClient = useQueryClient();
  const [tenantModalOpen, setTenantModalOpen] = useState(false);
  const [projectModalOpen, setProjectModalOpen] = useState(false);
  const [projectTenantId, setProjectTenantId] = useState<string | null>(null);
  const [planTenantId, setPlanTenantId] = useState<string | null>(null);
  const [tenantForm] = Form.useForm();
  const [projectForm] = Form.useForm();

  const { data, isLoading, error, refetch, isFetching } = useQuery({
    queryKey: TENANTS_CATALOG_QUERY_KEY,
    queryFn: () => fetchTenantCatalog(true),
  });

  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: TENANTS_CATALOG_QUERY_KEY });

  // Platform admins only; anyone else gets a 403 and the column stays empty.
  const { data: providerSummary } = useQuery({
    queryKey: ["providers-summary"],
    queryFn: fetchProviderSummary,
    retry: false,
  });
  const providerLine = (tenantId: string) =>
    providerSummary?.tenants.find((t) => t.tenant_id === tenantId)?.summary;

  const seedMutation = useMutation({
    mutationFn: ensureTenantDefaults,
    onSuccess: (result) => {
      message.success(
        `Defaults ensured (created organizations=${result.created.tenants ?? 0}, projects=${result.created.projects ?? 0})`
      );
      void invalidate();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const createTenantMutation = useMutation({
    mutationFn: createTenant,
    onSuccess: (created) => {
      const failed = Object.entries(created.starter_servers ?? {}).filter(([, what]) => what.startsWith("failed"));
      const people = newOrganizationPeopleNote(created);
      if (failed.length) {
        message.warning(`Organization created; ${failed.map(([id]) => id).join(", ")} did not install. ` +
          "Its admin can install them from MCP servers › Gallery.");
      } else if (!people) {
        message.success(created.admin_invitation === "sent"
          ? "Organization created; its admin was mailed an invitation"
          : "Organization created");
      }
      if (people) message.warning(`Organization created, but ${people}.`, 10);
      setTenantModalOpen(false);
      tenantForm.resetFields();
      void invalidate();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const createProjectMutation = useMutation({
    mutationFn: (values: {
      tenant_id: string;
      id: string;
      name?: string;
      description?: string;
    }) =>
      createProject(values.tenant_id, {
        id: values.id,
        name: values.name,
        description: values.description,
      }),
    onSuccess: () => {
      message.success("Project created");
      setProjectModalOpen(false);
      projectForm.resetFields();
      setProjectTenantId(null);
      void invalidate();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const tenants = data?.tenants ?? [];
  const canManage = data?.is_platform_admin ?? false;

  // Every organization's plan in one request (the platform role).
  const { data: plans, error: plansError } = useQuery({
    queryKey: TENANT_PLANS_QUERY_KEY,
    queryFn: fetchTenantPlans,
    enabled: canManage,
    retry: false,
  });

  const projectColumns = [
    {
      title: "Project ID",
      dataIndex: "id",
      key: "id",
      render: (id: string) => <Text code>{id}</Text>,
    },
    {
      title: "Name",
      dataIndex: "name",
      key: "name",
    },
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      render: (status: string) => (
        <Tag color={status === "active" ? "green" : "default"}>{status}</Tag>
      ),
    },
    {
      title: "Actions",
      key: "actions",
      render: (_: unknown, record: ProjectInfo) =>
        canManage && record.id !== "default" ? (
          <Space size="small">
            <Button
              size="small"
              onClick={() => {
                const next =
                  record.status === "disabled" ? "active" : "disabled";
                void updateProject(record.tenant_id, record.id, { status: next })
                  .then(() => {
                    message.success(`Project ${next}`);
                    void invalidate();
                  })
                  .catch((err: Error) => message.error(err.message));
              }}
            >
              {record.status === "disabled" ? "Enable" : "Disable"}
            </Button>
            {record.status === "disabled" && record.id !== "default" ? (
              <Popconfirm
                title="Delete this project and everything in it?"
                description="Its conversations, memory, files, sign-ins and settings are deleted. It cannot be undone."
                okButtonProps={{ danger: true }}
                onConfirm={() =>
                  void deleteProject(record.tenant_id, record.id)
                    .then((report) => {
                      const outcome = projectDeleteOutcome(report);
                      if (outcome.ok) message.success(outcome.text);
                      else message.warning(outcome.text, 10);
                      void invalidate();
                    })
                    .catch((err: Error) => message.error(err.message))
                }
              >
                <Button size="small" danger>
                  Delete
                </Button>
              </Popconfirm>
            ) : null}
          </Space>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
  ];

  const columns = [
    {
      title: "Tenant ID",
      dataIndex: "id",
      key: "id",
      render: (id: string) => <Text code>{id}</Text>,
    },
    {
      title: "Name",
      dataIndex: "name",
      key: "name",
    },
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      render: (status: string) => (
        <Tag color={status === "active" ? "green" : "default"}>{status}</Tag>
      ),
    },
    {
      title: "Projects",
      key: "project_count",
      render: (_: unknown, record: TenantInfo) => record.projects?.length ?? 0,
    },
    {
      title: "Plan",
      key: "plan",
      render: (_: unknown, record: TenantInfo) => {
        if (!canManage) return <Text type="secondary">—</Text>;
        if (plansError) return <Text type="secondary">Unavailable</Text>;
        if (!plans) return <Text type="secondary">…</Text>;
        const plan = planFor(plans, record.id);
        if (!plan) return <Text type="secondary" style={{ fontSize: 12 }}>No compute domain</Text>;
        return (
          <Typography.Link
            style={{ fontSize: 12 }}
            title="Bold values are the organization's own; the rest are its tier's. Click to change."
            onClick={() => setPlanTenantId(record.id)}
          >
            {planParts(plan).map((part, i) => (
              <span key={part.key}>
                {i > 0 && " · "}
                {part.own ? <strong>{part.text}</strong> : part.text}
              </span>
            ))}
          </Typography.Link>
        );
      },
    },
    {
      title: "Providers",
      key: "providers",
      render: (_: unknown, record: TenantInfo) => {
        const line = providerLine(record.id);
        if (!line) return <Text type="secondary">—</Text>;
        return (
          <Link to={`/credentials/model-keys?tenant=${encodeURIComponent(record.id)}`}>
            <Text style={{ fontSize: 12 }}>{line}</Text>
          </Link>
        );
      },
    },
    {
      title: "Actions",
      key: "actions",
      render: (_: unknown, record: TenantInfo) =>
        canManage ? (
          <Space size="small">
            <Button
              size="small"
              onClick={() => {
                setProjectTenantId(record.id);
                projectForm.setFieldsValue({ tenant_id: record.id });
                setProjectModalOpen(true);
              }}
            >
              Add project
            </Button>
            <Button size="small" onClick={() => setPlanTenantId(record.id)}>
              Plan
            </Button>
            <Button
              size="small"
              onClick={() => {
                const next =
                  record.status === "disabled" ? "active" : "disabled";
                void updateTenant(record.id, { status: next })
                  .then(() => {
                    message.success(`Organization ${next}`);
                    void invalidate();
                  })
                  .catch((err: Error) => message.error(err.message));
              }}
            >
              {record.status === "disabled" ? "Enable" : "Disable"}
            </Button>
            <Popconfirm
              title="Delete this organization everywhere?"
              description="Seats, catalog and vault rows and its encryption key go; this cannot be undone."
              disabled={record.status !== "disabled"}
              onConfirm={() =>
                void deleteTenant(record.id)
                  .then((report) => {
                    message.success(`Organization deleted. ${report.note}`);
                    if (report.errors.length) {
                      message.warning(`Some steps failed: ${report.errors.join("; ")}`);
                    }
                    void invalidate();
                  })
                  .catch((err: Error) => message.error(err.message))
              }
            >
              <Button
                size="small"
                danger
                disabled={record.status !== "disabled"}
                title={record.status !== "disabled" ? "Disable the organization first" : undefined}
              >
                Delete
              </Button>
            </Popconfirm>
          </Space>
        ) : (
          <Text type="secondary">Read only</Text>
        ),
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
              <GlobalOutlined style={{ marginRight: 12 }} />
              Organizations
            </Title>
            <Text type="secondary">
              Every organization (tenant) and its projects, as the header
              selectors offer them. Sign-in decides who belongs to which
              organization; this page manages the catalog.
            </Text>
          </div>
          <Space wrap>
            <Button
              icon={<ReloadOutlined />}
              loading={isFetching}
              onClick={() => void refetch()}
            >
              Refresh
            </Button>
            {canManage && (
              <>
                <Button
                  loading={seedMutation.isPending}
                  onClick={() => seedMutation.mutate()}
                >
                  Seed Defaults
                </Button>
                <Button
                  type="primary"
                  icon={<PlusOutlined />}
                  onClick={() => setTenantModalOpen(true)}
                >
                  Create organization
                </Button>
              </>
            )}
          </Space>
        </div>

        {!canManage && (
          <Alert
            type="info"
            showIcon
            title="You can view your organization only. Creating or deleting organizations needs the platform role."
          />
        )}

        {error && (
          <Alert
            type="error"
            showIcon
            title="Could not load the organizations"
            description={error instanceof Error ? error.message : String(error)}
          />
        )}

        <Table
          rowKey="id"
          loading={isLoading}
          columns={columns}
          dataSource={tenants}
          pagination={false}
          expandable={{
            expandedRowRender: (record: TenantInfo) => (
              <Table
                size="small"
                rowKey="id"
                columns={projectColumns}
                dataSource={record.projects ?? []}
                pagination={false}
              />
            ),
            rowExpandable: (record) => (record.projects?.length ?? 0) > 0,
          }}
          locale={{
            emptyText: canManage
              ? "No organizations yet. Use Seed Defaults or Create organization."
              : "No organizations visible to you.",
          }}
        />
      </Space>

      <Modal
        title="Create organization"
        open={tenantModalOpen}
        onCancel={() => setTenantModalOpen(false)}
        onOk={() => tenantForm.submit()}
        confirmLoading={createTenantMutation.isPending}
        destroyOnHidden
      >
        <Form
          form={tenantForm}
          layout="vertical"
          initialValues={{ starter_servers: STARTER_SERVERS.map((s) => s.id) }}
          onFinish={(values) => createTenantMutation.mutate(values)}
        >
          <Form.Item
            name="id"
            label="Tenant ID"
            extra="The organization's id in the API and at sign-in (lowercase slug)."
            rules={[{ required: true, message: "Required" }]}
          >
            <Input placeholder="acme" />
          </Form.Item>
          <Form.Item name="name" label="Name">
            <Input placeholder="Acme Corp" />
          </Form.Item>
          <Form.Item name="description" label="Description">
            <Input.TextArea rows={2} />
          </Form.Item>
          <Form.Item name="admin_email" label="First admin's email"
                     rules={[{ type: "email", message: "Not an email address" }]}
                     extra="They are mailed an invitation and become the organization's admin when they accept.">
            <Input placeholder="ada@acme.example" />
          </Form.Item>
          <Form.Item name="starter_servers" label="Start with"
            extra="Installed with every tool on and running without approval. The organization's admin can make a tool wait for approval, turn it off, or remove the server in MCP servers › Gallery.">
            <Checkbox.Group options={STARTER_SERVERS.map((s) => ({ value: s.id, label: s.label }))} />
          </Form.Item>
        </Form>
      </Modal>

      <PlanEditorModal tenantId={planTenantId} onClose={() => setPlanTenantId(null)} />

      <Modal
        title="Create project"
        open={projectModalOpen}
        onCancel={() => {
          setProjectModalOpen(false);
          setProjectTenantId(null);
        }}
        onOk={() => projectForm.submit()}
        confirmLoading={createProjectMutation.isPending}
        destroyOnHidden
      >
        <Form
          form={projectForm}
          layout="vertical"
          initialValues={{ tenant_id: projectTenantId ?? undefined }}
          onFinish={(values) => createProjectMutation.mutate(values)}
        >
          <Form.Item
            name="tenant_id"
            label="Organization"
            rules={[{ required: true, message: "Required" }]}
          >
            <Select
              options={tenants.map((t) => ({ value: t.id, label: t.name }))}
              placeholder="Select organization"
            />
          </Form.Item>
          <Form.Item
            name="id"
            label="Project ID"
            rules={[{ required: true, message: "Required" }]}
          >
            <Input placeholder="prod" />
          </Form.Item>
          <Form.Item name="name" label="Name">
            <Input placeholder="Production" />
          </Form.Item>
          <Form.Item name="description" label="Description">
            <Input.TextArea rows={2} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
