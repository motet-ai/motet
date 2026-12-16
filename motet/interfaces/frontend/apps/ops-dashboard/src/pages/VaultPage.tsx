/**
 * Motet - Ops Dashboard - Vault Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Credentials, in four tabs: Your lockbox, Organization accounts, Tool
 *     and skill secrets, and All stored credentials. Above them, the people
 *     whose lockbox entry needs reconnecting (ReconnectCard) and the
 *     credential store's counts. "Your lockbox" is the admin's own entries (GET
 *     /api/v1/lockbox/entries: every service in the organization that
 *     takes a person's own account or token, the organization's remote
 *     MCP servers included), drawn by the shared LockboxEntries: who each
 *     entry acts as, how it was made, Connect (a sign-in in a popup, or a
 *     token field), Replace, Refresh, Disconnect, and what uses it. It is
 *     the same list Chat Explorer's Lockbox shows; no value reaches the
 *     page. "Organization accounts" is the organization's own tokens, for
 *     its admin (``OrganizationLockbox``): who each acts as, the servers
 *     that use it and the service principals it is shared with. "Tool and
 *     skill secrets" is each installed bundle's own space, read only here
 *     with Remove. "All stored credentials" is every row in the credential
 *     store the admin may read, with Add Credential.
 */
import { useState } from "react";
import { Typography, Card, Table, Tag, Button, Space, Alert, Statistic, Tabs, Form, Input, Select, Popconfirm, Descriptions, Modal, Tooltip, theme } from "antd";
import { message } from "../antdApp";
import { AppstoreOutlined, BankOutlined, InfoCircleOutlined, LockOutlined, KeyOutlined, PlusOutlined, DeleteOutlined, EyeOutlined, EyeInvisibleOutlined, SafetyOutlined } from "@ant-design/icons";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { getAuthHeaders } from "../api/http";
import { scopedUrl } from "../api/scope";
import { removeBundleCredential } from "../api/bundleSecrets";
import { LOCKBOX_ABOUT, LOCKBOX_INTRO, listLockbox } from "@motet/client";
import { InfoTip, LockboxEntries } from "@motet/ui-common/components";
import type { Scope } from "../hooks/useScope";
import { ReconnectCard } from "../components/ReconnectCard";
import { OrganizationLockbox } from "./OrganizationLockbox";
import { CREDENTIALS_TABS, TOOL_SECRETS_INTRO, TOOL_SECRETS_MORE } from "../api/organizationLockbox";

const { Title, Text, Paragraph } = Typography;

interface VaultPageProps {
  scope: Scope;
}

interface VaultStats {
  total_credentials: number;
  active_credentials: number;
  expired_credentials: number;
  vault_status: string;
}

interface Credential {
  credential_id: string;
  credential_type: string;
  description?: string;
  created_at?: string;
  updated_at?: string;
  expires_at?: string;
  metadata?: Record<string, any>;
}



async function parseApiError(response: Response): Promise<string> {
  try {
    const body = await response.json();
    if (typeof body?.detail === "string") return body.detail;
    if (typeof body?.error === "string") return body.error;
    return JSON.stringify(body?.detail ?? body);
  } catch {
    return `${response.status} ${response.statusText}`;
  }
}

async function fetchVaultStats(scope: Scope): Promise<VaultStats | null> {
  const response = await fetch(scopedUrl("/api/v1/vault/stats", scope), {
    headers: getAuthHeaders(),
  });
  if (!response.ok) {
    throw new Error(await parseApiError(response));
  }
  const data = await response.json();
  if (data.status === "success") {
    return data.stats ?? null;
  }
  throw new Error(typeof data?.error === "string" ? data.error : "Vault stats failed");
}

/** One row of a bundle's credential space: metadata only, written by the bundle or set on it. */
interface BundleSpaceRow {
  credential_id: string;
  name: string;
  scope: "tenant" | "user";
  principal_id: string | null;
  tenant_id: string;
  set_at: string | null;
  set_by: string | null;
}

interface BundleSpace {
  bundle_id: string;
  credentials: BundleSpaceRow[];
}

interface VaultListing {
  credentials: Credential[];
  bundleSpaces: BundleSpace[];
}

async function fetchCredentials(scope: Scope): Promise<VaultListing> {
  const response = await fetch(scopedUrl("/api/v1/vault/credentials", scope), {
    headers: getAuthHeaders(),
  });
  if (!response.ok) {
    throw new Error(await parseApiError(response));
  }
  const data = await response.json();
  if (data.status === "success") {
    return { credentials: data.credentials || [], bundleSpaces: data.bundle_spaces || [] };
  }
  throw new Error(typeof data?.error === "string" ? data.error : "Vault credentials failed");
}

async function deleteCredential(credentialId: string): Promise<boolean> {
  try {
    const headers = { ...getAuthHeaders(), "Content-Type": "application/json" };
    
    const response = await fetch("/api/v1/vault/credentials", {
      method: "DELETE",
      headers,
      body: JSON.stringify({ credential_id: credentialId }),
    });
    return response.ok;
  } catch {
    return false;
  }
}

async function addCredential(data: {
  credential_id: string;
  credential_type: string;
  credential_data_json: string;
  description?: string;
  scope?: string;
}): Promise<{ success: boolean; error?: string }> {
  try {
    const trimmed = (data.credential_data_json ?? "").trim();
    if (!trimmed) {
      return { success: false, error: "Credential data (JSON) is required" };
    }
    let credentialData: Record<string, unknown>;
    try {
      credentialData = JSON.parse(trimmed) as Record<string, unknown>;
    } catch {
      return { success: false, error: "Invalid JSON. Use e.g. {\"client_id\": \"...\", \"client_secret\": \"...\"} or {\"value\": \"...\"}" };
    }
    if (typeof credentialData !== "object" || credentialData === null || Array.isArray(credentialData)) {
      return { success: false, error: "Credential data must be a JSON object" };
    }
    const headers = { ...getAuthHeaders(), "Content-Type": "application/json" };
    const credentialType = data.credential_type === "other" ? "custom" : data.credential_type;
    const body = {
      credential_id: data.credential_id,
      credential_data: credentialData,
      credential_type: credentialType,
      scope: data.scope ?? "principal",
      description: data.description ?? "",
    };
    const response = await fetch("/api/v1/vault/credentials", {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      const err = await response.json().catch(() => ({}));
      console.error("Vault store credential failed", response.status, err);
      const detail = typeof err?.detail === "string" ? err.detail : err?.detail?.msg ?? "Request failed";
      return { success: false, error: detail };
    }
    return { success: true };
  } catch (e) {
    console.error("Vault addCredential error", e);
    return { success: false, error: String(e) };
  }
}

export function VaultPage({ scope }: VaultPageProps) {
  const { token: themeToken } = theme.useToken();
  const [showAddModal, setShowAddModal] = useState(false);
  const [addingCredential, setAddingCredential] = useState(false);
  const [form] = Form.useForm();
  
  const { data: stats, isError: statsIsError, error: statsError, refetch: refetchStats, dataUpdatedAt } = useQuery({
    queryKey: ["vault-stats", scope.tenantId, scope.projectId],
    // Identity auto-fills scope after login; keep the first payload on screen.
    queryFn: () => fetchVaultStats(scope),
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: false,
    retry: 1,
  });

  const { data: credentials, isPending: credentialsPending, isError: credentialsIsError, error: credentialsError, refetch: refetchCredentials } = useQuery({
    queryKey: ["vault-credentials", scope.tenantId, scope.projectId],
    queryFn: () => fetchCredentials(scope),
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: false,
    retry: 1,
  });

  const { data: lockbox, isPending: lockboxPending, error: lockboxError, refetch: refetchLockbox } = useQuery({
    queryKey: ["lockbox-entries"],
    queryFn: () => listLockbox({ headers: getAuthHeaders() }),
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: false,
  });

  const formatLastUpdated = (timestamp: number) => {
    if (!timestamp) return "";
    return new Date(timestamp).toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  };

  const credentialList = credentials?.credentials || [];
  const bundleSpaces = credentials?.bundleSpaces || [];

  const handleDelete = async (credentialId: string) => {
    const success = await deleteCredential(credentialId);
    if (success) {
      message.success("Credential deleted");
      refetchCredentials();
      refetchStats();
    } else {
      message.error("Failed to delete credential");
    }
  };

  const handleRemoveBundleRow = async (bundleId: string, row: BundleSpaceRow) => {
    try {
      const answer = await removeBundleCredential(bundleId, row.tenant_id || scope.tenantId, row.credential_id);
      if (answer.removed) {
        message.success(`Removed ${row.name} from ${bundleId}'s space`);
      } else {
        message.warning("Nothing was removed");
      }
      refetchCredentials();
      refetchStats();
    } catch (e) {
      message.error(e instanceof Error ? e.message : String(e));
    }
  };

  const bundleSpaceColumns = (bundleId: string) => [
    {
      title: "Name",
      dataIndex: "name",
      key: "name",
      render: (name: string) => <Text code>{name}</Text>,
    },
    {
      title: "Scope",
      key: "scope",
      render: (_: unknown, row: BundleSpaceRow) =>
        row.scope === "user" ? (
          <Space size={4}>
            <Tag color="purple">user</Tag>
            <Text type="secondary" style={{ fontSize: 12 }}>{row.principal_id}</Text>
          </Space>
        ) : (
          <Tag color="blue">organization</Tag>
        ),
    },
    {
      title: "Set",
      key: "set_at",
      width: 220,
      render: (_: unknown, row: BundleSpaceRow) => (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {row.set_at ? new Date(`${row.set_at}${row.set_at.endsWith("Z") ? "" : "Z"}`).toLocaleString() : "—"}
          {row.set_by ? ` · ${row.set_by}` : ""}
        </Text>
      ),
    },
    {
      title: "Actions",
      key: "actions",
      width: 100,
      render: (_: unknown, row: BundleSpaceRow) => (
        <Popconfirm
          title="Remove from the bundle's space"
          description={`The bundle's code will no longer find ${row.name}${row.scope === "user" ? ` for ${row.principal_id}` : ""}.`}
          onConfirm={() => handleRemoveBundleRow(bundleId, row)}
          okText="Remove"
          cancelText="Cancel"
          okButtonProps={{ danger: true }}
        >
          <Button size="small" danger icon={<DeleteOutlined />} />
        </Popconfirm>
      ),
    },
  ];

  const handleAddCredential = async (values: Record<string, unknown>) => {
    setAddingCredential(true);
    try {
      const result = await addCredential({
        credential_id: String(values.credential_id ?? ""),
        credential_type: String(values.credential_type ?? ""),
        credential_data_json: String(values.credential_data_json ?? ""),
        description: values.description != null ? String(values.description) : undefined,
        scope: values.scope != null ? String(values.scope) : undefined,
      });
      if (result.success) {
        message.success("Credential added");
        setShowAddModal(false);
        form.resetFields();
        refetchCredentials();
        refetchStats();
      } else {
        message.error(result.error ?? "Failed to add credential");
      }
    } finally {
      setAddingCredential(false);
    }
  };

  const credentialColumns = [
    {
      title: "Credential ID",
      dataIndex: "credential_id",
      key: "credential_id",
      sorter: (a: Credential, b: Credential) => (a.credential_id || "").localeCompare(b.credential_id || ""),
      render: (id: string) => <Text code>{id}</Text>,
    },
    {
      title: "Type",
      dataIndex: "credential_type",
      key: "credential_type",
      sorter: (a: Credential, b: Credential) => (a.credential_type || "").localeCompare(b.credential_type || ""),
      filters: [...new Set(credentialList.map(c => c.credential_type).filter(Boolean))].map(t => ({ text: t, value: t })),
      onFilter: (value: any, record: Credential) => record.credential_type === value,
      render: (type: string) => <Tag color="blue">{type}</Tag>,
    },
    {
      title: "Description",
      dataIndex: "description",
      key: "description",
      ellipsis: true,
      render: (desc: string) => desc || <Text type="secondary">—</Text>,
    },
    {
      title: "Created",
      dataIndex: "created_at",
      key: "created_at",
      width: 160,
      sorter: (a: Credential, b: Credential) => new Date(a.created_at || 0).getTime() - new Date(b.created_at || 0).getTime(),
      defaultSortOrder: "descend" as const,
      render: (ts: string) => ts ? new Date(ts).toLocaleString() : "—",
    },
    {
      title: "Actions",
      key: "actions",
      width: 100,
      render: (_: any, record: Credential) => (
        <Popconfirm
          title="Delete Credential"
          description="Are you sure you want to delete this credential?"
          onConfirm={() => handleDelete(record.credential_id)}
          okText="Delete"
          cancelText="Cancel"
          okButtonProps={{ danger: true }}
        >
          <Button size="small" danger icon={<DeleteOutlined />} />
        </Popconfirm>
      ),
    },
  ];

  const credentialTypes = [
    { value: "api_key", label: "API Key" },
    { value: "oauth_token", label: "OAuth Token" },
    { value: "database_password", label: "Database Password" },
    { value: "ssh_key", label: "SSH Key" },
    { value: "certificate", label: "Certificate" },
    { value: "service_account_key", label: "Service Account Key" },
    { value: "other", label: "Other" },
  ];

  const scopeOptions = [
    { value: "principal", label: "Principal (only me)" },
    { value: "tenant", label: "Organization (everyone in it)" },
    { value: "project", label: "Project" },
    { value: "global", label: "Global (e.g. OAuth client credentials)" },
  ];

  const tabItems = [
    {
      key: "lockbox",
      icon: <SafetyOutlined />,
      label: CREDENTIALS_TABS.lockbox,
      children: (
        <>
          <Paragraph type="secondary" style={{ marginBottom: 16 }}>
            {LOCKBOX_INTRO} These are yours; each person has their own, here or in Chat Explorer's Lockbox.{" "}
            <InfoTip text={LOCKBOX_ABOUT} />
          </Paragraph>
          {lockboxError && (
            <Alert type="error" showIcon style={{ marginBottom: 16 }} title="Could not load your lockbox"
              description={lockboxError instanceof Error ? lockboxError.message : String(lockboxError)} />
          )}
          {lockboxPending ? (
            <Text type="secondary">Loading…</Text>
          ) : lockbox && lockbox.entries.length === 0 ? (
            <Text type="secondary">Nothing in this organization takes an account or a token of yours.</Text>
          ) : (
            <LockboxEntries entries={lockbox?.entries ?? []} projectId={lockbox?.project_id ?? ""}
              getHeaders={getAuthHeaders} onChanged={() => refetchLockbox()} showRefresh
              organizationServers={lockbox?.organization_servers ?? []} />
          )}
        </>
      ),
    },
    {
      key: "organization-lockbox",
      icon: <BankOutlined />,
      label: CREDENTIALS_TABS.organization,
      children: <OrganizationLockbox scope={scope} />,
    },
    {
      key: "bundle-spaces",
      icon: <AppstoreOutlined />,
      label: CREDENTIALS_TABS.tools,
      children: (
        <>
          <Paragraph type="secondary" style={{ marginBottom: 16 }}>
            {TOOL_SECRETS_INTRO}{" "}
            <Tooltip title={TOOL_SECRETS_MORE}>
              <InfoCircleOutlined aria-label="About tool and skill secrets" />
            </Tooltip>
          </Paragraph>
          {bundleSpaces.length === 0 ? (
            <Text type="secondary">No tool or skill keeps secrets in this organization.</Text>
          ) : (
            <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
              {bundleSpaces.map((space) => (
                <Card key={space.bundle_id} size="small" title={<Text code>{space.bundle_id}</Text>}>
                  <Table
                    dataSource={space.credentials}
                    columns={bundleSpaceColumns(space.bundle_id)}
                    rowKey="credential_id"
                    pagination={space.credentials.length > 10 ? { pageSize: 10 } : false}
                    size="small"
                  />
                </Card>
              ))}
            </Space>
          )}
        </>
      ),
    },
    {
      key: "credentials",
      icon: <KeyOutlined />,
      label: CREDENTIALS_TABS.stored,
      children: (
        <>
          <div style={{ marginBottom: 16, display: "flex", justifyContent: "flex-end" }}>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setShowAddModal(true)}>
              Add Credential
            </Button>
          </div>
          <Table
            dataSource={credentialList}
            columns={credentialColumns}
            rowKey="credential_id"
            loading={credentialsPending}
            pagination={{ pageSize: 10 }}
            size="small"
            locale={{ emptyText: "No credentials stored" }}
          />
        </>
      ),
    },
  ];

  return (
    <div>
      <div className="page-header" style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <Title level={2}>
            <LockOutlined style={{ marginRight: 12 }} />
            Credentials
          </Title>
          <Text type="secondary">Your organization's credentials and the services people have connected</Text>
        </div>
        {dataUpdatedAt && (
          <Text type="secondary" style={{ fontSize: 11 }}>
            Updated: {formatLastUpdated(dataUpdatedAt)}
          </Text>
        )}
      </div>

      <ReconnectCard scope={scope} />

      {(credentialsIsError || statsIsError) && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          title="Credentials unavailable"
          description={
            (credentialsError instanceof Error && credentialsError.message) ||
            (statsError instanceof Error && statsError.message) ||
            "Credential list or stats failed. Check that you are signed in as admin."
          }
        />
      )}

      {/* Stats Row */}
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 16, marginBottom: 16 }}>
        <Card size="small">
          <Statistic
            title="Total Credentials"
            value={stats?.total_credentials || 0}
          />
        </Card>
        <Card size="small">
          <Statistic
            title="Active Credentials"
            value={stats?.active_credentials || 0}
            styles={{ content: { color: themeToken.colorSuccess } }}
          />
        </Card>
        <Card size="small">
          <Statistic
            title="Expired Credentials"
            value={stats?.expired_credentials || 0}
            styles={{ content: { color: (stats?.expired_credentials || 0) > 0 ? themeToken.colorError : undefined } }}
          />
        </Card>
        <Card size="small">
          <Statistic
            title="Credential store"
            value={stats?.vault_status === "healthy" ? "Healthy" : stats?.vault_status === "unhealthy" ? "Unhealthy" : stats?.vault_status || "Unknown"}
            styles={{ content: { color: stats?.vault_status === "healthy" ? themeToken.colorSuccess : stats?.vault_status === "unhealthy" ? themeToken.colorError : undefined } }}
          />
        </Card>
      </div>

      <Card>
        <Tabs items={tabItems} />
      </Card>

      {/* Add Credential Modal */}
      <Modal
        title="Add New Credential"
        open={showAddModal}
        onCancel={() => setShowAddModal(false)}
        footer={null}
      >
        <Form form={form} layout="vertical" onFinish={handleAddCredential} initialValues={{ scope: "principal" }}>
          <Form.Item
            name="credential_id"
            label="Credential ID"
            rules={[{ required: true, message: "Please enter a credential ID" }]}
            extra="For OAuth client credentials use: oauth:client_credentials:{server_id} (e.g. oauth:client_credentials:google_workspace) and set Scope to Global."
          >
            <Input placeholder="e.g., openai-api-key or oauth:client_credentials:google_workspace" />
          </Form.Item>
          <Form.Item
            name="credential_type"
            label="Type"
            rules={[{ required: true, message: "Please select a type" }]}
          >
            <Select options={credentialTypes} placeholder="Select credential type" />
          </Form.Item>
          <Form.Item
            name="scope"
            label="Scope"
          >
            <Select options={scopeOptions} placeholder="Who can access this credential" />
          </Form.Item>
          <Form.Item
            name="credential_data_json"
            label="Credential Data (JSON)"
            rules={[{ required: true, message: "Please enter credential data as JSON" }]}
            extra='Enter the credential payload as JSON. For OAuth client credentials use: {"client_id": "...", "client_secret": "..."}. For simple values: {"value": "..."}. Other examples: {"api_key": "sk-..."}, {"token": "abc123"}.'
          >
            <Input.TextArea
              rows={4}
              placeholder='{"client_id": "your-client-id", "client_secret": "your-secret"}'
              style={{ fontFamily: "monospace", fontSize: 13 }}
            />
          </Form.Item>
          <Form.Item name="description" label="Description">
            <Input.TextArea placeholder="Optional description" rows={2} />
          </Form.Item>
          <Form.Item>
            <Space wrap>
              <Button type="primary" htmlType="submit" loading={addingCredential}>
                Add Credential
              </Button>
              <Button
                onClick={() => {
                  const json = form.getFieldValue("credential_data_json")?.trim() ?? "";
                  if (!json) {
                    message.warning("Enter credential data first");
                    return;
                  }
                  try {
                    const parsed = JSON.parse(json);
                    message.success("Valid JSON");
                    console.log("Credential data (parsed):", parsed);
                  } catch (e) {
                    message.error("Invalid JSON: " + (e instanceof Error ? e.message : String(e)));
                  }
                }}
              >
                Validate JSON
              </Button>
              <Button onClick={() => setShowAddModal(false)}>Cancel</Button>
            </Space>
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
