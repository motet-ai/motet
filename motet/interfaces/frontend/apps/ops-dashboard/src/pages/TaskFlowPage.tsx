/**
 * Motet - Admin Dashboard - Task Flow Page (Popup Route)
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     In-app task flow view for a single task (main dashboard layout, not a popup).
 *     Opened from Activity › Runs via "Flow", or from Cost events with
 *     ?taskId=&commandId= to jump to a specific command detail.
 *     Keeps the Runs page header for continuity.
 *     Cancel on a still-running or suspended task calls POST /api/v1/tasks/{task_id}/cancel.
 *     The flow comes from the audit record (metadata only): each step's type,
 *     status, timing, worker, what it acted on and its error class. "Show
 *     inputs and result" reads a step's content through the access check
 *     (GET /api/v1/audit/commands/{id}/content): from its working state for a
 *     few minutes, else from the activity record while a case's diagnostics
 *     part recorded it. The command's owner reads it; an admin reads another
 *     person's inside a case covering them, or with a reason typed in the
 *     row; nobody else when admin data access is off.
 *
 * Notes:
 *     Dark mode comes from ThemeContext (not hard-coded Ant token hex sniffing).
 *     Tenant admins and platform admins open it. It reads the organization in
 *     the URL (``tenant``), so links to it carry the task's organization. A
 *     refused load (401, 403) shows its reason and stops auto-refresh with no
 *     Retry; a task not recorded yet (404, rows arrive within a few seconds) and
 *     a server failure keep both. It refetches when the records feed names
 *     its task, and polls every 3 seconds only while the feed is down.
 */
import { useState, useEffect, useCallback, useRef } from "react";
import { useSearchParams, useNavigate } from "react-router-dom";
import { pollEvery, useRecordsChanged } from "@motet/ui-common";
import {
  Typography,
  Card,
  Button,
  Space,
  Spin,
  Alert,
  Tabs,
  Tag,
  theme,
  Popconfirm,
  Input,
} from "antd";
import {
  ReloadOutlined,
  NodeIndexOutlined,
  UnorderedListOutlined,
  ArrowLeftOutlined,
  StopOutlined,
} from "@ant-design/icons";
import { message } from "../antdApp";
import { HttpError } from "../api/http";
import { cancelLiveTask, taskStatusIsCancellable } from "./taskCancel";
import type { Scope } from "../hooks/useScope";
import { contentNote, refusalNote, type CommandContent } from "../api/commandContentRules";
import { reasonValid, refusalCode } from "../api/adminAccessRules";
import {
  fetchTaskFlow,
  fetchCommandContent,
  COMMAND_FAMILY_LEGEND,
  getCommandFamilyColors,
  baseCommandType,
  getAgenticLoopIterationLabel,
  getCommandSubject,
  getResumeEpochLabel,
  isCommandInProgressStatus,
  isCommandRunning,
  isCommandSuspended,
  type TaskFlowData,
  type TaskFlowCommand,
} from "./taskFlowShared";
import { TaskFlowGraph } from "./TaskFlowGraph";
import { useTheme } from "../context/ThemeContext";

const { Title, Text } = Typography;

function getStatusIconEmoji(status: string): string {
  switch (status?.toLowerCase()) {
    case "completed":
      return "✅";
    case "failed":
      return "❌";
    case "dispatched":
    case "started":
      return "🔄";
    case "suspended":
      return "⏸";
    default:
      return "⏳";
  }
}

function getStatusColorHex(status: string): string {
  switch (status?.toLowerCase()) {
    case "completed":
      return "#28a745";
    case "failed":
      return "#dc3545";
    case "dispatched":
    case "started":
      return "#ffc107";
    case "suspended":
      return "#722ed1";
    default:
      return "#6c757d";
  }
}

/** What the step's subject is called in the detail line: Tool, Workflow or Model. */
function getSubjectLabel(cmd: TaskFlowCommand): string {
  const base = baseCommandType(cmd.command_type);
  if (base === "tool_execution") return "Tool";
  if (base.includes("workflow")) return "Workflow";
  return "Model";
}

function isCommandInProgress(cmd: TaskFlowCommand): boolean {
  return isCommandInProgressStatus(cmd.status);
}

function getDurationDisplay(cmd: TaskFlowCommand): string {
  if (isCommandSuspended(cmd.status)) {
    if (cmd.started_at) {
      const elapsed = Date.now() - new Date(cmd.started_at).getTime();
      if (!Number.isNaN(elapsed) && elapsed >= 0) {
        if (elapsed < 1000) return "waiting";
        if (elapsed < 60_000) return `waiting ${Math.round(elapsed / 1000)}s`;
        return `waiting ${Math.round(elapsed / 60000)}m`;
      }
    }
    return "waiting";
  }
  if (isCommandRunning(cmd.status) && cmd.duration_ms == null) return "TBD";
  if (cmd.duration_ms != null) return `${cmd.duration_ms}ms`;
  return "N/A";
}

export function TaskFlowPage({ scope }: { scope: Scope }) {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const taskId = searchParams.get("taskId") ?? "";
  const focusCommandId = searchParams.get("commandId") ?? "";
  const { token } = theme.useToken();
  const focusHandledRef = useRef<string | null>(null);

  useEffect(() => {
    const previousTitle = document.title;
    document.title = "Motet Administration : Task Flow";
    return () => {
      document.title = previousTitle;
    };
  }, []);

  const handleBackToTasks = () => {
    navigate("/activity/runs");
  };
  const [taskFlow, setTaskFlow] = useState<TaskFlowData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refused, setRefused] = useState(false);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [cancelling, setCancelling] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [lastRefresh, setLastRefresh] = useState<Date | null>(null);
  const [activeTab, setActiveTab] = useState<string>(
    focusCommandId ? "commands" : "visualization"
  );
  const [fullCommandData, setFullCommandData] = useState<Record<string, CommandContent>>({});
  const [reasonFor, setReasonFor] = useState<Record<string, string>>({});
  const [needsReason, setNeedsReason] = useState<Record<string, boolean>>({});
  const [loadingFullData, setLoadingFullData] = useState<Record<string, boolean>>({});
  const [fullDataErrors, setFullDataErrors] = useState<Record<string, string>>({});

  const scrollToCommand = useCallback((commandId: string) => {
    setActiveTab("commands");
    window.setTimeout(() => {
      document.getElementById(`cmd-${commandId}`)?.scrollIntoView({
        behavior: "smooth",
        block: "start",
      });
    }, 120);
  }, []);

  const handleGraphNodeSelect = useCallback(
    (commandId: string) => {
      scrollToCommand(commandId);
    },
    [scrollToCommand]
  );

  // Deep-link from Cost (or elsewhere): /task-flow?taskId=…&commandId=…
  useEffect(() => {
    if (!focusCommandId || !taskFlow || loading) return;
    if (focusHandledRef.current === focusCommandId) return;
    const exists = taskFlow.commands?.some((c) => c.command_id === focusCommandId);
    if (!exists) return;
    focusHandledRef.current = focusCommandId;
    scrollToCommand(focusCommandId);
  }, [focusCommandId, taskFlow, loading, scrollToCommand]);

  const loadFullCommandData = useCallback(async (commandId: string, reason?: string) => {
    setLoadingFullData((prev) => ({ ...prev, [commandId]: true }));
    setFullDataErrors((prev) => {
      const next = { ...prev };
      delete next[commandId];
      return next;
    });
    try {
      const data = await fetchCommandContent(commandId, scope, reason);
      setNeedsReason((prev) => ({ ...prev, [commandId]: false }));
      if (data.source === "none") {
        setFullDataErrors((prev) => ({ ...prev, [commandId]: contentNote(data) ?? "No longer kept." }));
      } else {
        setFullCommandData((prev) => ({ ...prev, [commandId]: data }));
      }
    } catch (error) {
      const code = refusalCode(error);
      if (code === "reason_needed") setNeedsReason((prev) => ({ ...prev, [commandId]: true }));
      const message =
        refusalNote(code) ??
        (error instanceof Error && error.message ? error.message : "Failed to load the command's inputs and result");
      setFullDataErrors((prev) => ({ ...prev, [commandId]: message }));
    } finally {
      setLoadingFullData((prev) => ({ ...prev, [commandId]: false }));
    }
  }, [scope]);

  // Use ThemeContext — do not sniff hard-coded container hexes (theme tokens change).
  const isDarkMode = useTheme();

  // Done when every recorded step has ended (none dispatched, started or suspended).
  const isTaskCompleted =
    (taskFlow?.commands?.length ?? 0) > 0 &&
    (taskFlow?.commands ?? []).every((command) => !isCommandInProgressStatus(command.status));
  const hasActiveCommand = (taskFlow?.commands || []).some((command) =>
    taskStatusIsCancellable(command.status)
  );

  const fetchData = useCallback(
    async (isInitial = false) => {
      if (!taskId) return;
      if (isInitial) setLoading(true);
      else setIsRefreshing(true);
      setError(null);
      try {
        const data = await fetchTaskFlow(taskId, scope);
        setTaskFlow(data);
        setLastRefresh(new Date());
        setRefused(false);
      } catch (err) {
        // A refusal does not change by asking again: stop auto-refresh. A task not
        // recorded yet (404) appears within the ingest interval, so keep trying.
        if (err instanceof HttpError && (err.status === 401 || err.status === 403)) {
          setRefused(true);
          setAutoRefresh(false);
        }
        setError(err instanceof Error && err.message ? err.message : "Failed to load task flow");
      } finally {
        setLoading(false);
        setIsRefreshing(false);
      }
    },
    [taskId, scope]
  );

  const handleCancelTask = async () => {
    if (!taskId) return;
    setCancelling(true);
    try {
      await cancelLiveTask(taskId);
      message.success("Cancel requested");
      await fetchData(false);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "Failed to cancel task");
    } finally {
      setCancelling(false);
    }
  };

  useEffect(() => {
    fetchData(true);
  }, [fetchData]);

  // The feed names this task when its rows are written (also after it ends: late rows).
  const { live } = useRecordsChanged(["runs"], () => void fetchData(false), {
    taskId,
    enabled: autoRefresh && Boolean(taskId),
  });
  useEffect(() => {
    if (!autoRefresh || isTaskCompleted || !taskId) return;
    const t = setInterval(() => fetchData(false), pollEvery(live, 3000));
    return () => clearInterval(t);
  }, [autoRefresh, isTaskCompleted, taskId, fetchData, live]);

  const tasksPageHeader = (
    <div className="page-header" style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
      <div>
        <Title level={2}>
          <UnorderedListOutlined style={{ marginRight: 12 }} />
          Runs
        </Title>
        <Text type="secondary">One run's flow: every command it ran, with its timing and outcome</Text>
      </div>
    </div>
  );

  if (!taskId) {
    return (
      <div>
        {tasksPageHeader}
        <Alert type="warning" title="Missing task ID" description="Open this page from Runs with a run's “Flow” button." />
        <div style={{ marginTop: 16 }}>
          <Button icon={<ArrowLeftOutlined />} onClick={handleBackToTasks}>
            Back to Runs
          </Button>
        </div>
      </div>
    );
  }

  if (loading && !taskFlow) {
    return (
      <div>
        {tasksPageHeader}
        <div style={{ padding: 24, textAlign: "center" }}>
          <Spin size="large" />
          <div style={{ marginTop: 16 }}>
            <Text type="secondary">Loading task flow…</Text>
          </div>
        </div>
      </div>
    );
  }

  if (error && !taskFlow) {
    return (
      <div>
        {tasksPageHeader}
        <Alert type="error" title="Failed to load task flow" description={error} />
        <div style={{ marginTop: 16 }}>
          {refused ? null : <Button onClick={() => fetchData(true)} style={{ marginRight: 8 }}>Retry</Button>}
          <Button icon={<ArrowLeftOutlined />} onClick={handleBackToTasks}>
            Back to Runs
          </Button>
        </div>
      </div>
    );
  }

  const { commands = [] } = taskFlow ?? {};
  const familyColors = getCommandFamilyColors(isDarkMode);

  const tabItems = [
    {
      key: "visualization",
      label: (
        <span>
          <NodeIndexOutlined /> Visualization
        </span>
      ),
      children: (
        <div style={{ paddingTop: 8 }}>
          {taskFlow && commands.length > 0 ? (
            <>
              <div
                style={{
                  marginBottom: 10,
                  padding: 10,
                  background: isDarkMode ? "#2d2d2d" : "#f8f9fa",
                  borderRadius: 4,
                }}
              >
                <div
                  style={{
                    margin: 0,
                    marginBottom: 8,
                    fontSize: 12,
                    fontWeight: 600,
                    color: isDarkMode ? "#adb5bd" : "#495057",
                  }}
                >
                  Command families
                </div>
                <div style={{ display: "flex", flexWrap: "wrap", gap: 8, fontSize: 12 }}>
                  {COMMAND_FAMILY_LEGEND.map(({ family, label }) => {
                    const colors = familyColors[family];
                    return (
                      <span
                        key={family}
                        style={{ display: "flex", alignItems: "center", gap: 4 }}
                      >
                        <div
                          style={{
                            width: 12,
                            height: 12,
                            background: colors.fill,
                            borderRadius: 2,
                          }}
                        />
                        {label}
                      </span>
                    );
                  })}
                </div>
              </div>
              <TaskFlowGraph
                taskFlow={taskFlow}
                isDarkMode={isDarkMode}
                onNodeSelect={handleGraphNodeSelect}
              />
            </>
          ) : (
            <Text type="secondary">No visualization available</Text>
          )}
        </div>
      ),
    },
    {
      key: "commands",
      label: (
        <span>
          <NodeIndexOutlined /> Commands ({commands.length})
        </span>
      ),
      children: (() => {
        const executionFlow = taskFlow?.execution_flow;
        const edges = executionFlow?.edges ?? [];
        const haveRealEdges = edges.length > 0;
        const childMap: Record<string, string[]> = {};
        if (haveRealEdges) {
          edges.forEach((edge: { source: string; target: string }) => {
            if (!childMap[edge.source]) childMap[edge.source] = [];
            childMap[edge.source].push(edge.target);
          });
        }
        const jsonContentStyle = {
          background: isDarkMode ? "#1a1a2e" : "#f8f9fa",
          padding: 10,
          borderRadius: 4,
          fontFamily: "monospace",
          fontSize: 12,
          whiteSpace: "pre-wrap",
          marginTop: 4,
          marginBottom: 0,
        };
        const commandItemStyle = {
          marginBottom: 15,
          padding: 10,
          border: `1px solid ${isDarkMode ? "#434343" : "#ddd"}`,
          borderRadius: 4,
          background: isDarkMode ? token.colorBgElevated : "#fff",
        };
        const tocBoxStyle = {
          marginBottom: 30,
          padding: 20,
          background: isDarkMode ? "#2d2d2d" : "#f8f9fa",
          borderRadius: 8,
          border: `1px solid ${isDarkMode ? "#434343" : "#dee2e6"}`,
        };
        return (
          <div style={{ paddingTop: 8 }}>
            {commands.length > 0 ? (
              <>
                {/* Table of Contents - matching task_flow_popup.html */}
                <div style={tocBoxStyle}>
                  <div
                    style={{
                      margin: 0,
                      marginBottom: 15,
                      fontSize: 14,
                      fontWeight: 600,
                      color: isDarkMode ? "#adb5bd" : "#495057",
                    }}
                  >
                    📋 Command Execution Table of Contents
                  </div>
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))",
                      gap: 10,
                    }}
                  >
                    {commands.map((cmd) => {
                      const additionalInfo = getCommandSubject(cmd);
                      const iterationLabel = getAgenticLoopIterationLabel(cmd);
                      const epochLabel = getResumeEpochLabel(cmd);
                      const statusColor = getStatusColorHex(cmd.status);
                      const inProgress = isCommandInProgress(cmd);
                      return (
                        <a
                          key={cmd.command_id}
                          href={`#cmd-${cmd.command_id}`}
                          className={
                            isCommandSuspended(cmd.status)
                              ? "task-flow-command-suspended"
                              : inProgress
                                ? "task-flow-command-in-progress"
                                : undefined
                          }
                          style={{
                            display: "flex",
                            alignItems: "center",
                            gap: 8,
                            padding: "10px 12px",
                            background: isDarkMode ? "#1f1f1f" : "#fff",
                            border: `1px solid ${isDarkMode ? "#434343" : "#dee2e6"}`,
                            borderRadius: 4,
                            textDecoration: "none",
                            color: isDarkMode ? "#e4e4e4" : "#495057",
                            borderLeft: `4px solid ${statusColor}`,
                          }}
                        >
                          <span style={{ fontSize: 16 }}>{getStatusIconEmoji(cmd.status)}</span>
                          <div style={{ flex: 1, minWidth: 0 }}>
                            <div
                              style={{
                                fontWeight: 500,
                                fontSize: 13,
                                whiteSpace: "nowrap",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                              }}
                            >
                              {cmd.command_type}
                              {additionalInfo ? ` • ${additionalInfo}` : ""}
                              {iterationLabel ? ` • ${iterationLabel}` : ""}
                              {epochLabel ? ` • ${epochLabel}` : ""}
                            </div>
                            <div
                              style={{
                                fontSize: 11,
                                color: isDarkMode ? "#8c8c8c" : "#6c757d",
                                whiteSpace: "nowrap",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                              }}
                            >
                              {cmd.command_id.substring(0, 12)}... • {getDurationDisplay(cmd)}
                            </div>
                          </div>
                        </a>
                      );
                    })}
                  </div>
                </div>
                {/* Command detail blocks - matching task_flow_popup.html */}
                {commands.map((cmd) => {
                  const subject = getCommandSubject(cmd);
                  const iterationLabel = getAgenticLoopIterationLabel(cmd);
                  const epochLabel = getResumeEpochLabel(cmd);
                  const childIds = childMap[cmd.command_id] ?? [];
                  const inProgress = isCommandInProgress(cmd);
                  const full = fullCommandData[cmd.command_id];
                  const fullError = fullDataErrors[cmd.command_id];
                  const displayInputs = full?.data as Record<string, unknown> | undefined;
                  const displayResults = full?.result as Record<string, unknown> | undefined;
                  const fullNote = full ? contentNote(full) : null;
                  const reasonDraft = reasonFor[cmd.command_id] ?? "";
                  return (
                    <div
                      key={cmd.command_id}
                      id={`cmd-${cmd.command_id}`}
                      className={
                        isCommandSuspended(cmd.status)
                          ? "task-flow-command-suspended"
                          : inProgress
                            ? "task-flow-command-in-progress"
                            : undefined
                      }
                      style={{
                        ...commandItemStyle,
                        scrollMarginTop: 20,
                      }}
                    >
                      <div
                        style={{
                          fontWeight: "bold",
                          color: "#007bff",
                          marginBottom: 8,
                        }}
                      >
                        {cmd.command_type} ({cmd.command_id})
                      </div>
                      <p style={{ margin: "0 0 8px 0", fontSize: 13 }}>
                        <strong>Status:</strong> {cmd.status} | <strong>Duration:</strong>{" "}
                        {getDurationDisplay(cmd)} | <strong>Worker:</strong> {cmd.worker_id ?? "N/A"}
                        {subject ? <> | <strong>{getSubjectLabel(cmd)}:</strong> {subject}</> : null}
                        {cmd.error_class ? <> | <strong>Error:</strong> {cmd.error_class}</> : null}
                        {iterationLabel ? <> | <strong>Loop:</strong> {iterationLabel}</> : null}
                        {epochLabel ? <> | <strong>Resume:</strong> {epochLabel}</> : null}
                      </p>
                      <div style={{ marginBottom: 8, display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                        {full ? null : (
                          <Button
                            size="small"
                            loading={loadingFullData[cmd.command_id] ?? false}
                            onClick={() => loadFullCommandData(cmd.command_id)}
                          >
                            Show inputs and result
                          </Button>
                        )}
                        {fullError && (
                          <Text type="danger" style={{ fontSize: 12 }}>
                            {fullError}
                          </Text>
                        )}
                        {fullNote && (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            {fullNote}
                          </Text>
                        )}
                        {needsReason[cmd.command_id] && !full ? (
                          <>
                            <Input
                              size="small"
                              style={{ width: 320 }}
                              placeholder="Why you need this command's inputs and result"
                              value={reasonDraft}
                              aria-label="Reason to read this command's inputs and result"
                              onChange={(e) => setReasonFor((prev) => ({ ...prev, [cmd.command_id]: e.target.value }))}
                            />
                            <Button
                              size="small"
                              disabled={!reasonValid(reasonDraft)}
                              loading={loadingFullData[cmd.command_id] ?? false}
                              onClick={() => loadFullCommandData(cmd.command_id, reasonDraft.trim())}
                            >
                              Read with this reason
                            </Button>
                          </>
                        ) : null}
                      </div>
                      {displayInputs != null && Object.keys(displayInputs).length > 0 && (
                        <details style={{ marginTop: 8 }} open>
                          <summary style={{ cursor: "pointer", fontWeight: 600, fontSize: 13 }}>
                            Inputs ({Object.keys(displayInputs).length} keys)
                          </summary>
                          <pre style={jsonContentStyle}>
                            {JSON.stringify(displayInputs, null, 2)}
                          </pre>
                        </details>
                      )}
                      {haveRealEdges && childIds.length > 0 && (
                        <div style={{ marginTop: 8 }}>
                          <p style={{ margin: "0 0 6px 0", fontWeight: 600 }}>Calls Commands:</p>
                          <ul style={{ margin: "6px 0 10px 16px", padding: 0 }}>
                            {childIds.map((childId) => {
                              const childCmd = commands.find((c) => c.command_id === childId);
                              const labelType = childCmd?.command_type ?? "unknown";
                              const labelStatus = childCmd?.status ?? "pending";
                              const labelWorker = childCmd?.worker_id ?? "N/A";
                              const shortId = childId.substring(0, 12) + "...";
                              return (
                                <li key={childId} style={{ margin: "2px 0" }}>
                                  <a
                                    href={`#cmd-${childId}`}
                                    style={{ color: "#007bff", textDecoration: "none" }}
                                  >
                                    {labelType} • {labelStatus} • {shortId} • worker: {labelWorker}
                                  </a>
                                </li>
                              );
                            })}
                          </ul>
                        </div>
                      )}
                      {displayResults != null && Object.keys(displayResults).length > 0 && (
                        <details style={{ marginTop: 8 }} open>
                          <summary style={{ cursor: "pointer", fontWeight: 600, fontSize: 13 }}>
                            Result ({Object.keys(displayResults).length} keys)
                          </summary>
                          <pre style={jsonContentStyle}>
                            {JSON.stringify(displayResults, null, 2)}
                          </pre>
                        </details>
                      )}
                    </div>
                  );
                })}
              </>
            ) : (
              <Text type="secondary">No commands</Text>
            )}
          </div>
        );
      })(),
    },
  ];

  return (
    <div style={{ padding: 0 }}>
      {tasksPageHeader}

      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "flex-start",
          flexWrap: "wrap",
          gap: 16,
          marginBottom: 16,
        }}
      >
        <div>
          <Button
            type="link"
            icon={<ArrowLeftOutlined />}
            onClick={handleBackToTasks}
            style={{ paddingLeft: 0, marginBottom: 12, height: "auto" }}
          >
            Back to Runs
          </Button>
          <Title level={4} style={{ margin: 0 }}>
            Task ID: <Text code copyable={{ text: taskId }}>{taskId.slice(0, 16)}…</Text>
          </Title>
        </div>
        <Space size={12} wrap>
          {lastRefresh && !isRefreshing && (
            <Text type="secondary" style={{ fontSize: 11 }}>
              Last: {lastRefresh.toLocaleTimeString()}
            </Text>
          )}
          <Button
            size="small"
            icon={<ReloadOutlined spin={isRefreshing} />}
            onClick={() => fetchData(false)}
            disabled={isRefreshing}
          >
            Refresh
          </Button>
          <Button
            size="small"
            type={autoRefresh && !isTaskCompleted ? "primary" : "default"}
            onClick={() => setAutoRefresh(!autoRefresh)}
            disabled={isTaskCompleted}
          >
            Auto-refresh: {autoRefresh && !isTaskCompleted ? "ON" : "OFF"}
          </Button>
          {hasActiveCommand && (
            <Popconfirm
              title="Cancel this task?"
              description="The turn stops. An in-flight model call may finish the current generation."
              okText="Cancel task"
              cancelText="Keep running"
              okButtonProps={{ danger: true }}
              onConfirm={() => void handleCancelTask()}
            >
              <Button size="small" danger icon={<StopOutlined />} loading={cancelling}>
                Cancel task
              </Button>
            </Popconfirm>
          )}
          {isTaskCompleted && <Tag color="success">Task Completed</Tag>}
        </Space>
      </div>

      {/* Task Progress - floats above, click to scroll to top (matches task_flow_popup.html) */}
      {taskFlow && commands.length > 0 && (
        <div
          role="button"
          tabIndex={0}
          title="Click to scroll to top"
          onClick={() => window.scrollTo({ top: 0, behavior: "smooth" })}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              window.scrollTo({ top: 0, behavior: "smooth" });
            }
          }}
          style={{
            position: "fixed",
            top: 60,
            right: 15,
            zIndex: 1000,
            padding: 12,
            fontFamily: token.fontFamily,
            background: token.colorBgContainer,
            border: `1px solid ${token.colorBorderSecondary}`,
            borderRadius: token.borderRadius,
            boxShadow: token.boxShadowSecondary,
            cursor: "pointer",
          }}
        >
          <div
            style={{
              fontWeight: 600,
              marginBottom: 8,
              fontSize: 13,
              color: token.colorText,
            }}
          >
            Task Progress
          </div>
          {(() => {
            const completed = commands.filter((c) =>
              (c.status || "").toLowerCase() === "completed"
            ).length;
            const running = commands.filter((c) => isCommandRunning(c.status)).length;
            const suspended = commands.filter((c) => isCommandSuspended(c.status)).length;
            const failed = commands.filter((c) =>
              (c.status || "").toLowerCase() === "failed"
            ).length;
            const total = commands.length;
            const percentage = total > 0 ? Math.round((completed / total) * 100) : 0;
            const barColor = failed > 0 ? token.colorError : token.colorSuccess;
            return (
              <>
                <div style={{ marginBottom: 4, fontSize: 12, color: token.colorText }}>
                  ✅ Completed: {completed}/{total} ({percentage}%)
                </div>
                {running > 0 && (
                  <div style={{ marginBottom: 4, fontSize: 12, color: token.colorText }}>
                    🟡 Running: {running}
                  </div>
                )}
                {suspended > 0 && (
                  <div style={{ marginBottom: 4, fontSize: 12, color: token.colorText }}>
                    ⏸ Suspended: {suspended}
                  </div>
                )}
                {failed > 0 && (
                  <div style={{ marginBottom: 4, fontSize: 12, color: token.colorText }}>
                    ❌ Failed: {failed}
                  </div>
                )}
                <div
                  style={{
                    width: "100%",
                    background: token.colorFillSecondary,
                    borderRadius: 3,
                    height: 6,
                    marginTop: 6,
                    overflow: "hidden",
                  }}
                >
                  <div
                    style={{
                      width: `${percentage}%`,
                      background: barColor,
                      height: "100%",
                      borderRadius: 3,
                      transition: "width 0.3s ease",
                    }}
                  />
                </div>
              </>
            );
          })()}
        </div>
      )}

      <Card>
        <Tabs activeKey={activeTab} onChange={setActiveTab} items={tabItems} />
      </Card>
    </div>
  );
}
