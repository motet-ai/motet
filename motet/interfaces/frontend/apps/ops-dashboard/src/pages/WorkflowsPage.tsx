/**
 * Motet - Ops Dashboard - Workflows Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-22
 *
 * Description:
 *     Automations › Workflows: the catalog of workflows that can be run
 *     (GET /api/v1/workflows), each with its steps, the schedules that run
 *     it (Run by, from GET /api/v1/schedules/), a YAML download, and
 *     unregister for a ``user.*`` workflow.
 */
import { useState } from "react";
import {
  Typography,
  Card,
  Table,
  Tag,
  Space,
  Alert,
  Descriptions,
  Collapse,
  Button,
  Popconfirm,
  Tooltip,
} from "antd";
import { message } from "../antdApp";
import { ApartmentOutlined, DeleteOutlined, DownloadOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { getAuthHeaders } from "../api/http";
import { fetchSchedules, schedulesKey } from "../api/schedules";
import { scopedPath, scopedUrl } from "../api/scope";
import { schedulesUsing, type ScheduledCommand } from "../api/automationRules";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";

const { Title, Text } = Typography;

function isUserWorkflow(workflowId: string): boolean {
  return workflowId.startsWith("user.");
}

function canExportWorkflow(record: WorkflowInfo): boolean {
  if (record.source === "catalog") {
    return false;
  }
  if ((record.step_count || 0) > 0) {
    return true;
  }
  return isUserWorkflow(record.workflow_id);
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function formatYamlScalar(value: unknown): string {
  if (value === null || value === undefined) {
    return "null";
  }
  if (typeof value === "boolean") {
    return value ? "true" : "false";
  }
  if (typeof value === "number") {
    return Number.isFinite(value) ? String(value) : "null";
  }
  const text = String(value);
  if (text === "") {
    return '""';
  }
  if (
    /^[A-Za-z0-9_./+-]+$/.test(text) &&
    !/^(?:true|false|null|yes|no|on|off)$/i.test(text)
  ) {
    return text;
  }
  return JSON.stringify(text);
}

function dumpYaml(value: unknown, indent = 0): string {
  const pad = "  ".repeat(indent);
  if (Array.isArray(value)) {
    if (value.length === 0) {
      return "[]";
    }
    return value
      .map((item) => {
        if (isPlainObject(item)) {
          const inner = dumpYaml(item, indent + 1).split("\n");
          return `${pad}- ${inner[0].trimStart()}${
            inner.length > 1 ? `\n${inner.slice(1).join("\n")}` : ""
          }`;
        }
        if (Array.isArray(item) && item.length > 0) {
          return `${pad}-\n${dumpYaml(item, indent + 1)}`;
        }
        return `${pad}- ${formatYamlScalar(item)}`;
      })
      .join("\n");
  }
  if (isPlainObject(value)) {
    const keys = Object.keys(value);
    if (keys.length === 0) {
      return "{}";
    }
    return keys
      .map((key) => {
        const child = value[key];
        if (Array.isArray(child)) {
          if (child.length === 0) {
            return `${pad}${key}: []`;
          }
          return `${pad}${key}:\n${dumpYaml(child, indent + 1)}`;
        }
        if (isPlainObject(child)) {
          if (Object.keys(child).length === 0) {
            return `${pad}${key}: {}`;
          }
          return `${pad}${key}:\n${dumpYaml(child, indent + 1)}`;
        }
        return `${pad}${key}: ${formatYamlScalar(child)}`;
      })
      .join("\n");
  }
  return formatYamlScalar(value);
}

function workflowRecordToYaml(record: WorkflowInfo): string {
  const localId = record.workflow_id.includes(".")
    ? record.workflow_id.split(".").pop() || record.workflow_id
    : record.workflow_id;
  const stepsOut: Record<string, unknown> = {};
  for (const [stepId, step] of Object.entries(record.steps || {})) {
    stepsOut[stepId] = {
      step_id: step.step_id,
      name: step.name,
      command_type: step.command_type,
      command_data: step.command_data || {},
      dependencies: step.dependencies || [],
    };
  }
  const doc: Record<string, unknown> = {
    workflow_id: localId,
    name: record.name || localId,
    description: record.description || "",
    steps: stepsOut,
  };
  if (record.required_inputs && record.required_inputs.length > 0) {
    doc.required_inputs = record.required_inputs;
  }
  if (record.input_parameters && Object.keys(record.input_parameters).length > 0) {
    doc.input_parameters = record.input_parameters;
  }
  if (record.use_for && record.use_for.length > 0) {
    doc.use_for = record.use_for;
  }
  if (record.output_field) {
    doc.output_field = record.output_field;
  }
  return `${dumpYaml(doc)}\n`;
}

function workflowYamlFilename(workflowId: string): string {
  const localId = workflowId.includes(".")
    ? workflowId.split(".").pop() || workflowId
    : workflowId;
  const safe = localId.replace(/[^a-zA-Z0-9_-]/g, "_") || "workflow";
  return `${safe}.yaml`;
}

async function parseApiError(response: Response): Promise<string> {
  let detail = `${response.status} ${response.statusText}`;
  try {
    const body = await response.json();
    const apiDetail = body?.detail;
    if (typeof apiDetail === "string") {
      detail = apiDetail;
    } else if (apiDetail?.errors?.[0]?.message) {
      detail = apiDetail.errors[0].message;
    } else if (typeof body?.message === "string") {
      detail = body.message;
    }
  } catch {
    // keep status text
  }
  return detail;
}

interface WorkflowsPageProps {
  scope: Scope;
}

interface WorkflowStep {
  step_id: string;
  name: string;
  command_type: string;
  command_data?: Record<string, any>;
  dependencies?: string[];
  execution_context?: { timeout_seconds?: number };
}

interface WorkflowInfo {
  workflow_id: string;
  name: string;
  description?: string;
  step_count: number;
  source?: string;
  bundle_id?: string;
  input_parameters?: Record<string, unknown> | null;
  required_inputs?: string[] | null;
  use_for?: string[] | null;
  output_field?: string | null;
  trigger_patterns?: string[];
  steps?: Record<string, WorkflowStep>;
  execution_order?: string[];
}

interface WorkflowsResponse {
  registered_workflows: WorkflowInfo[];
}


async function fetchWorkflows(scope: Scope): Promise<WorkflowsResponse> {
  const headers = getAuthHeaders();
  
  const response = await fetch(scopedUrl("/api/v1/workflows", scope), { headers });
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  }
  const data = await response.json();
  
  // API returns { registered_workflows: [...] }
  return { 
    registered_workflows: data.registered_workflows || [] 
  };
}

async function deleteUserWorkflow(workflowId: string): Promise<void> {
  const headers = getAuthHeaders();
  const response = await fetch(`/api/v1/workflows/${encodeURIComponent(workflowId)}`, {
    method: "DELETE",
    headers,
  });
  if (!response.ok) {
    throw new Error(await parseApiError(response));
  }
}

async function fetchExportedYaml(workflowId: string): Promise<string> {
  const headers = getAuthHeaders();
  const response = await fetch(
    `/api/v1/workflows/${encodeURIComponent(workflowId)}/export`,
    { headers }
  );
  if (!response.ok) {
    throw new Error(await parseApiError(response));
  }
  const body = await response.json();
  const yaml = body?.yaml;
  if (typeof yaml !== "string") {
    throw new Error("Export response missing yaml");
  }
  return yaml;
}

function triggerYamlDownload(filename: string, yaml: string): void {
  const blob = new Blob([yaml], { type: "text/yaml;charset=utf-8" });
  const blobUrl = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = blobUrl;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(blobUrl);
}

async function downloadWorkflowYaml(record: WorkflowInfo): Promise<string> {
  const filename = workflowYamlFilename(record.workflow_id);
  let yaml: string | undefined;
  try {
    yaml = await fetchExportedYaml(record.workflow_id);
  } catch (err) {
    if (record.steps && Object.keys(record.steps).length > 0) {
      yaml = workflowRecordToYaml(record);
    } else {
      throw err;
    }
  }
  triggerYamlDownload(filename, yaml);
  return filename;
}

export function WorkflowsPage({ scope }: WorkflowsPageProps) {
  const [expandedRows, setExpandedRows] = useState<string[]>([]);
  const queryClient = useQueryClient();
  
  const { data, isLoading, error, dataUpdatedAt } = useQuery({
    queryKey: ["workflows", scope.tenantId, scope.projectId],
    queryFn: () => fetchWorkflows(scope),
    refetchInterval: 2000, // Refresh every 2 seconds
  });

  // Which schedules run each workflow (a failed read leaves the column empty).
  useRecordsRefetch(["schedules"], [["schedules"]]);
  const schedules = useQuery({
    queryKey: schedulesKey(scope),
    queryFn: () => fetchSchedules<ScheduledCommand>(scope),
    retry: false,
  });

  const deleteMutation = useMutation({
    mutationFn: deleteUserWorkflow,
    onSuccess: (_result, workflowId) => {
      message.success(`Unregistered ${workflowId}`);
      void queryClient.invalidateQueries({
        queryKey: ["workflows", scope.tenantId, scope.projectId],
      });
    },
    onError: (err: Error) => {
      message.error(`Failed to unregister workflow: ${err.message}`);
    },
  });

  const downloadMutation = useMutation({
    mutationFn: downloadWorkflowYaml,
    onSuccess: (filename) => {
      message.success(`Downloaded ${filename}`);
    },
    onError: (err: Error) => {
      message.error(`Failed to download workflow YAML: ${err.message}`);
    },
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

  const workflows = data?.registered_workflows || [];
  const totalCount = workflows.length;

  const columns = [
    {
      title: "Workflow ID",
      dataIndex: "workflow_id",
      key: "workflow_id",
      sorter: (a: WorkflowInfo, b: WorkflowInfo) => (a.workflow_id || "").localeCompare(b.workflow_id || ""),
      render: (id: string) => (
        <Text code style={{ fontSize: 13, fontWeight: 600 }}>{id}</Text>
      ),
    },
    {
      title: "Description",
      dataIndex: "description",
      key: "description",
      ellipsis: true,
      render: (desc: string) => desc || <Text type="secondary">—</Text>,
    },
    {
      title: "Run by",
      key: "run_by",
      render: (_: unknown, record: WorkflowInfo) => {
        if (schedules.isError) return <Text type="secondary">—</Text>;
        const using = schedulesUsing(record.workflow_id, schedules.data?.schedules ?? []);
        if (!using.length) return <Text type="secondary">No schedule</Text>;
        return (
          <Space size={[4, 4]} wrap>
            {using.map((s) => (
              <Link key={s.schedule_id} to={scopedPath("/automations/schedules", scope)}>
                <Tag color={s.status === "paused" ? "default" : "blue"}>{s.name}</Tag>
              </Link>
            ))}
          </Space>
        );
      },
    },
    {
      title: "Steps",
      dataIndex: "step_count",
      key: "step_count",
      width: 100,
      sorter: (a: WorkflowInfo, b: WorkflowInfo) => (a.step_count || 0) - (b.step_count || 0),
      render: (count: number) => (
        <Tag color={count > 0 ? "blue" : "default"}>{count} steps</Tag>
      ),
    },
    {
      title: "Actions",
      key: "actions",
      width: 140,
      render: (_: unknown, record: WorkflowInfo) => {
        const canDelete = isUserWorkflow(record.workflow_id);
        const canExport = canExportWorkflow(record);
        const downloadButton = canExport ? (
          <Tooltip title="Download YAML">
            <Button
              size="small"
              icon={<DownloadOutlined />}
              loading={
                downloadMutation.isPending &&
                downloadMutation.variables?.workflow_id === record.workflow_id
              }
              onClick={() => downloadMutation.mutate(record)}
            />
          </Tooltip>
        ) : (
          <Tooltip title="Catalog-only listings have no loaded definition to export">
            <Button size="small" icon={<DownloadOutlined />} disabled />
          </Tooltip>
        );
        const deleteButton = canDelete ? (
          <Popconfirm
            title="Unregister workflow"
            description={`Remove ${record.workflow_id} from the catalog and worker registries?`}
            onConfirm={() => deleteMutation.mutate(record.workflow_id)}
            okText="Delete"
            cancelText="Cancel"
            okButtonProps={{ danger: true }}
          >
            <Button
              size="small"
              danger
              icon={<DeleteOutlined />}
              loading={
                deleteMutation.isPending &&
                deleteMutation.variables === record.workflow_id
              }
            />
          </Popconfirm>
        ) : (
          <Tooltip title="Only user.* workflows can be unregistered">
            <Button size="small" danger icon={<DeleteOutlined />} disabled />
          </Tooltip>
        );
        return (
          <Space size={4}>
            {downloadButton}
            {deleteButton}
          </Space>
        );
      },
    },
  ];

  const expandedRowRender = (record: WorkflowInfo) => (
    <div style={{ padding: 8 }}>
      <Descriptions size="small" column={1} bordered>
        {record.description && (
          <Descriptions.Item label="Description">{record.description}</Descriptions.Item>
        )}
        <Descriptions.Item label="Bundle">
          <Text code>{record.bundle_id || "core"}</Text>
        </Descriptions.Item>
        <Descriptions.Item label="Source">
          <Tag color={record.source === "registry" ? "green" : "gold"}>
            {record.source || "unknown"}
          </Tag>
        </Descriptions.Item>
        <Descriptions.Item label="Output Field">
          {record.output_field ? <Text code>{record.output_field}</Text> : <Text type="secondary">—</Text>}
        </Descriptions.Item>
        <Descriptions.Item label="Use For">
          {record.use_for && record.use_for.length > 0 ? (
            <Space wrap>
              {record.use_for.map((item) => (
                <Tag key={item} color="blue">{item}</Tag>
              ))}
            </Space>
          ) : (
            <Text type="secondary">—</Text>
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Required Inputs">
          {record.required_inputs && record.required_inputs.length > 0 ? (
            <Space wrap>
              {record.required_inputs.map((item) => (
                <Tag key={item} color="purple">{item}</Tag>
              ))}
            </Space>
          ) : (
            <Text type="secondary">—</Text>
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Input Parameters">
          {record.input_parameters && Object.keys(record.input_parameters).length > 0 ? (
            <pre style={{ fontSize: 11, margin: 0, maxHeight: 220, overflow: "auto" }}>
              {JSON.stringify(record.input_parameters, null, 2)}
            </pre>
          ) : (
            <Text type="secondary">—</Text>
          )}
        </Descriptions.Item>
        {record.execution_order && record.execution_order.length > 0 && (
          <Descriptions.Item label="Execution Order">
            <Space wrap>
              {record.execution_order.map((stepId, idx) => (
                <Tag key={stepId} color="blue">{idx + 1}. {stepId}</Tag>
              ))}
            </Space>
          </Descriptions.Item>
        )}
        {record.steps && Object.keys(record.steps).length > 0 && (
          <Descriptions.Item label="Steps">
            <div style={{ display: "grid", gap: 8 }}>
              {Object.entries(record.steps).map(([stepId, step]) => (
                <div key={stepId} style={{ 
                  background: "rgba(0,0,0,0.02)", 
                  padding: "8px 12px", 
                  borderRadius: 4,
                  border: "1px solid rgba(0,0,0,0.06)"
                }}>
                  <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 4 }}>
                    <Text code>{step.step_id}</Text>
                    {step.name && <Text strong>{step.name}</Text>}
                  </div>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    <Tag color="purple">{step.command_type}</Tag>
                    {step.dependencies && step.dependencies.length > 0 && (
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        depends on: {step.dependencies.join(", ")}
                      </Text>
                    )}
                  </div>
                  {step.command_data && Object.keys(step.command_data).length > 0 && (
                    <Collapse size="small" style={{ marginTop: 8 }}>
                      <Collapse.Panel header="Command Data" key="1">
                        <pre style={{ fontSize: 10, margin: 0, maxHeight: 150, overflow: "auto" }}>
                          {JSON.stringify(step.command_data, null, 2)}
                        </pre>
                      </Collapse.Panel>
                    </Collapse>
                  )}
                </div>
              ))}
            </div>
          </Descriptions.Item>
        )}
      </Descriptions>
    </div>
  );

  return (
    <div>
      <div className="page-header" style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <Title level={2}>
            <ApartmentOutlined style={{ marginRight: 12 }} />
            Workflows
          </Title>
          <Text type="secondary">Registered workflows available for LLM function calling</Text>
        </div>
        {dataUpdatedAt && (
          <Text type="secondary" style={{ fontSize: 11 }}>
            Updated: {formatLastUpdated(dataUpdatedAt)}
          </Text>
        )}
      </div>

      {/* Stats Row */}
      <Card size="small" style={{ marginBottom: 16 }}>
        <div style={{ display: "flex", gap: 24, alignItems: "center" }}>
          <div>
            <Text type="secondary">Registered Workflows: </Text>
            <Text strong>{totalCount}</Text>
          </div>
          <div>
            <Text type="secondary">Total Steps: </Text>
            <Text strong>{workflows.reduce((sum, w) => sum + (w.step_count || 0), 0)}</Text>
          </div>
        </div>
      </Card>

      {error && (
        <Alert
          title="Error loading workflows"
          description={String(error)}
          type="error"
          style={{ marginBottom: 16 }}
        />
      )}

      <Card>
        <Table
          dataSource={workflows}
          columns={columns}
          rowKey="workflow_id"
          loading={isLoading}
          pagination={{ pageSize: 20 }}
          expandable={{
            expandedRowRender,
            expandedRowKeys: expandedRows,
            onExpandedRowsChange: (keys) => setExpandedRows(keys as string[]),
          }}
          locale={{ emptyText: "No workflows registered" }}
        />
      </Card>
    </div>
  );
}
