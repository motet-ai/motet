/**
 * Motet - Admin Dashboard - Runs Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Activity › Runs: what ran, one row per run. A run is what the API and
 *     CLI call a task (``task_id``, ``motet audit task``); the page
 *     says so once.
 *
 *     Recent tasks from the audit record (``GET /api/v1/audit/tasks``), one
 *     row each: the command that started it, its status, who it ran for,
 *     how many commands ran and failed, when it started and how long it has
 *     taken. Metadata only, on every stack. Sends the manage-app scope as
 *     query params. "Started by" narrows the list on the server
 *     (``root_command_type``) to the tasks one command type started: the
 *     agent turns, the workflows, or any other type the list has shown. Per-task Flow, copy-JSON and Cancel actions are in the
 *     first column; Cancel calls POST /api/v1/tasks/{task_id}/cancel for a
 *     running or suspended task.
 *
 * Notes:
 *     A task's rows reach the audit record within its ingest interval (2
 *     seconds); the list refreshes when the records feed says runs changed,
 *     and once a minute (every 10 seconds while the feed is down).
 */
import { useState, useMemo, useCallback, useEffect } from "react";
import { useNavigate } from "react-router-dom";
import { Typography, Card, Table, Tag, Alert, Button, Statistic, Space, Tooltip, Popconfirm, Select } from "antd";
import { message } from "../antdApp";
import { useQuery } from "@tanstack/react-query";
import {
  UnorderedListOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
  SyncOutlined,
  PauseCircleOutlined,
  CodeOutlined,
  NodeIndexOutlined,
  StopOutlined,
} from "@ant-design/icons";
import { getAuthHeaders, readHttpError } from "../api/http";
import { scopedPath, scopedUrl } from "../api/scope";
import { runsBounds, type ActivityRange } from "../api/activityRange";
import { useActivityRange } from "../hooks/useActivityRange";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import type { Scope } from "../hooks/useScope";
import { cancelLiveTask, taskStatusIsCancellable } from "./taskCancel";
import { fetchTaskFlow, getStatusColor } from "./taskFlowShared";

const { Title, Text } = Typography;

interface TasksPageProps {
  scope: Scope;
}

/** One task as ``GET /api/v1/audit/tasks`` returns it. */
interface TaskRow {
  task_id: string;
  tenant_id: string;
  started_at: string;
  last_at?: string | null;
  command_count: number;
  failed_count: number;
  root_command_type?: string | null;
  status: string;
  principal_id?: string | null;
  conversation_id?: string | null;
}

interface PrincipalLabel {
  display_name?: string | null;
  email?: string | null;
}

interface TaskListResponse {
  tasks: TaskRow[];
  principals: Record<string, PrincipalLabel>;
}

/** What starts most tasks; the "Started by" filter also offers every other root type the list has shown. */
const COMMON_STARTERS = ["core.agent_turn", "core.workflow_execution"];

async function fetchTasks(scope: Scope, startedBy: string | null, range: ActivityRange): Promise<TaskListResponse> {
  const params = { limit: 200, root_command_type: startedBy, ...runsBounds(range) };
  const response = await fetch(scopedUrl("/api/v1/audit/tasks", scope, params), { headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

/** The scope a task's row opens in: the page's, with the task's own organization when none is selected. */
function taskScope(scope: Scope, tenantId?: string): Scope {
  return { ...scope, tenantId: scope.tenantId ?? tenantId ?? null };
}

async function copyTaskFlowJson(taskId: string, scope: Scope): Promise<void> {
  try {
    const flow = await fetchTaskFlow(taskId, scope);
    await navigator.clipboard.writeText(JSON.stringify(flow, null, 2));
    message.success("Task flow JSON copied");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "Failed to copy task flow JSON");
  }
}

function getStatusIcon(status: string) {
  switch (status?.toLowerCase()) {
    case "completed":
      return <CheckCircleOutlined style={{ color: "#52c41a" }} />;
    case "dispatched":
    case "started":
      return <SyncOutlined spin style={{ color: "#1890ff" }} />;
    case "suspended":
      return <PauseCircleOutlined style={{ color: "#722ed1" }} />;
    case "failed":
      return <CloseCircleOutlined style={{ color: "#ff4d4f" }} />;
    default:
      return null;
  }
}

function formatDuration(task: TaskRow): string {
  if (!task.last_at) return "—";
  const ms = new Date(task.last_at).getTime() - new Date(task.started_at).getTime();
  if (Number.isNaN(ms) || ms < 0) return "—";
  return ms < 1000 ? `${ms}ms` : ms < 60_000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms / 60_000)}m`;
}

export function TasksPage({ scope }: TasksPageProps) {
  const { range, rangeId, resolve } = useActivityRange();
  const navigate = useNavigate();
  const [cancellingId, setCancellingId] = useState<string | null>(null);
  const [startedBy, setStartedBy] = useState<string | null>(null);
  const [seenStarters, setSeenStarters] = useState<string[]>([]);

  const { every } = useRecordsRefetch(["runs"], [["audit-tasks"]]);

  const { data, isLoading, error, refetch, dataUpdatedAt } = useQuery({
    queryKey: ["audit-tasks", scope.tenantId, scope.projectId, startedBy, rangeId],
    queryFn: () => fetchTasks(scope, startedBy, resolve()),
    refetchInterval: every(10_000),
  });

  const tasks = data?.tasks ?? [];
  useEffect(() => {
    const types = (data?.tasks ?? []).map((task) => task.root_command_type).filter((t): t is string => !!t);
    if (types.length) setSeenStarters((seen) => (types.every((t) => seen.includes(t)) ? seen : [...new Set([...seen, ...types])]));
  }, [data]);
  const starterOptions = useMemo(
    () => [...new Set([...COMMON_STARTERS, ...[...seenStarters].sort()])].map((type) => ({ value: type, label: type })),
    [seenStarters],
  );
  const principals = data?.principals ?? {};
  const failedTasks = tasks.filter((task) => task.status === "failed").length;

  const handleCancelTask = useCallback(async (taskId: string) => {
    setCancellingId(taskId);
    try {
      await cancelLiveTask(taskId);
      message.success("Cancel requested");
      refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "Failed to cancel task");
    } finally {
      setCancellingId(null);
    }
  }, [refetch]);

  const columns = useMemo(() => [
    {
      title: "",
      key: "actions",
      width: 168,
      render: (_: unknown, record: TaskRow) => (
        <Space size={4}>
          <Tooltip title="Open task flow">
            <Button
              type="primary"
              ghost
              size="small"
              icon={<NodeIndexOutlined />}
              onClick={() => navigate(scopedPath("/task-flow", taskScope(scope, record.tenant_id), { taskId: record.task_id }))}
            >
              Flow
            </Button>
          </Tooltip>
          <Tooltip title="Copy task flow JSON to clipboard">
            <Button
              size="small"
              icon={<CodeOutlined />}
              aria-label="Copy task flow JSON"
              onClick={() => void copyTaskFlowJson(record.task_id, taskScope(scope, record.tenant_id))}
            />
          </Tooltip>
          {taskStatusIsCancellable(record.status) && (
            <Popconfirm
              title="Cancel this task?"
              description="The turn stops. An in-flight model call may finish the current generation."
              okText="Cancel run"
              cancelText="Keep running"
              okButtonProps={{ danger: true }}
              onConfirm={() => void handleCancelTask(record.task_id)}
            >
              <Tooltip title="Cancel a running or suspended run">
                <Button size="small" danger icon={<StopOutlined />} aria-label="Cancel run"
                  loading={cancellingId === record.task_id} />
              </Tooltip>
            </Popconfirm>
          )}
        </Space>
      ),
    },
    {
      title: "Task id",
      dataIndex: "task_id",
      key: "task_id",
      width: 120,
      render: (id: string) => <Text code copyable={{ text: id }}>...{id.slice(-5)}</Text>,
    },
    {
      title: "Started by",
      dataIndex: "root_command_type",
      key: "root_command_type",
      render: (type: string | null) => type ? <Text>{type}</Text> : <Text type="secondary">—</Text>,
    },
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      filters: ["completed", "started", "suspended", "failed", "cancelled", "unknown"].map((s) => ({ text: s, value: s })),
      onFilter: (value: unknown, record: TaskRow) => record.status === value,
      render: (status: string) => (
        <Tag color={getStatusColor(status)} icon={getStatusIcon(status)}>{status.toUpperCase()}</Tag>
      ),
    },
    {
      title: "For",
      dataIndex: "principal_id",
      key: "principal_id",
      render: (id: string | null) => {
        if (!id) return <Text type="secondary">—</Text>;
        const label = principals[id];
        return <Tooltip title={label?.email || id}><Text>{label?.display_name || label?.email || `...${id.slice(-5)}`}</Text></Tooltip>;
      },
    },
    {
      title: "Commands",
      key: "commands",
      width: 120,
      sorter: (a: TaskRow, b: TaskRow) => a.command_count - b.command_count,
      render: (_: unknown, record: TaskRow) => (
        <Space size={4}>
          <Tag color="blue">{record.command_count}</Tag>
          {record.failed_count > 0 && <Tag color="error">{record.failed_count} failed</Tag>}
        </Space>
      ),
    },
    ...(scope.tenantId ? [] : [{ title: "Organization", dataIndex: "tenant_id", key: "tenant_id", width: 120 }]),
    {
      title: "Started",
      dataIndex: "started_at",
      key: "started_at",
      sorter: (a: TaskRow, b: TaskRow) => new Date(a.started_at).getTime() - new Date(b.started_at).getTime(),
      defaultSortOrder: "descend" as const,
      render: (ts: string) => {
        const date = new Date(ts);
        return <Tooltip title={date.toLocaleString()}><Text>{date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}</Text></Tooltip>;
      },
    },
    {
      title: "Took",
      key: "took",
      width: 90,
      render: (_: unknown, record: TaskRow) => <Text type="secondary">{formatDuration(record)}</Text>,
    },
  ], [navigate, scope, principals, cancellingId, handleCancelTask]);

  return (
    <div>
      <div className="page-header" style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <Title level={2}>
            <UnorderedListOutlined style={{ marginRight: 12 }} />
            Runs
          </Title>
          <Text type="secondary">
            Runs in the time range above ({range.label.toLowerCase()}), newest first, from the audit record; a new one
            appears within a few seconds. A run's id is the task id the API and <Text code>motet audit task</Text> use.
          </Text>
        </div>
        {dataUpdatedAt ? (
          <Text type="secondary" style={{ fontSize: 11 }}>Updated: {new Date(dataUpdatedAt).toLocaleTimeString()}</Text>
        ) : null}
      </div>

      <Card size="small" style={{ marginBottom: 16 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 32, flexWrap: "wrap" }}>
          <Statistic title={<Text type="secondary" style={{ fontSize: 11 }}>Runs</Text>} value={tasks.length}
            styles={{ content: { fontSize: 18 } }} />
          <Statistic title={<Text type="secondary" style={{ fontSize: 11 }}>Failed</Text>} value={failedTasks}
            styles={{ content: { fontSize: 18 } }} />
          <Space direction="vertical" size={2}>
            <Text type="secondary" style={{ fontSize: 11 }}>Started by</Text>
            <Select
              allowClear
              showSearch
              placeholder="All"
              style={{ width: 260 }}
              aria-label="Started by"
              value={startedBy ?? undefined}
              options={starterOptions}
              onChange={(value?: string) => setStartedBy(value || null)}
            />
          </Space>
        </div>
      </Card>

      {error && (
        <Alert type="error" title="Could not load the runs" description={error instanceof Error ? error.message : String(error)}
          style={{ marginBottom: 16 }} />
      )}

      <Card>
        <Table dataSource={tasks} columns={columns} rowKey={(task) => `${task.tenant_id}:${task.task_id}`}
          loading={isLoading} pagination={{ pageSize: 20 }} size="middle" />
      </Card>
    </div>
  );
}
