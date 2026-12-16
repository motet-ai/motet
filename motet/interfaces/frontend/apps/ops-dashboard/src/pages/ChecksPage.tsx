/**
 * Motet - Ops Dashboard - Checks Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-09
 *
 * Description:
 *     The organization's machine checks, for its admins.
 *
 *     - Checks (GET /api/v1/checks/settings): Secrets, Personal data and
 *       Injection in tool results, each Off, Flag or Block for the whole
 *       organization (a segmented control); a narrower setting for a project
 *       or an agent overrides it (Add setting, Remove). Every change writes
 *       an Audit row first.
 *     - Flags (GET /api/v1/checks/flags): what the checks found, as
 *       metadata: when, who, the agent, the check, what it found and where,
 *       flagged or blocked. "Agent actions" opens the turn's action record
 *       entries, where reading the content is recorded.
 *
 * Dependencies:
 *     - @tanstack/react-query: the lists and the changes
 *     - ../api/checks: the calls and their pure rules
 *
 * Usage:
 *     <Route path="/oversight/checks" element={<ChecksPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - A reply is flagged, never blocked: it has already streamed. The
 *       page says so under the settings.
 *     - Under Block a call or result the check could not run on is stopped
 *       too; its flag reads "content that could not be checked".
 */
import { useState } from "react";
import { Alert, Button, Empty, Input, Modal, Popconfirm, Radio, Segmented, Space, Table, Tag, Tooltip, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { AlertOutlined, PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { PrincipalName } from "../components/PrincipalName";
import { ruleWhere } from "../api/oversight";
import {
  CHECK_LABELS,
  MODE_LABELS,
  fetchCheckSettings,
  fetchFlags,
  flagWhat,
  removeCheckSetting,
  setCheck,
  type CheckMode,
  type CheckName,
  type CheckSetting,
  type CheckSummary,
  type Flag,
} from "../api/checks";
import { GUIDES, PageIntro } from "../components/PageIntro";

const { Title, Text, Paragraph } = Typography;
const MODE_COLORS: Record<CheckMode, string> = { off: "default", flag: "gold", block: "red" };
const MODES: CheckMode[] = ["off", "flag", "block"];

/** What each mode does, on hover, where it is chosen. */
const MODE_HINTS: Record<CheckMode, string> = {
  off: "Not checked.",
  flag: "Records what was found and raises a core.check_flagged event.",
  block: "Also stops the tool call or withholds its result, and the agent tells the person, also when the check cannot run. A reply is only flagged.",
};

const modeOptions = MODES.map((m) => ({
  value: m,
  label: (
    <Tooltip title={MODE_HINTS[m]}>
      <span>{MODE_LABELS[m]}</span>
    </Tooltip>
  ),
}));

interface ChecksPageProps {
  scope: Scope;
  authority: Authority;
  ownTenantId?: string | null;
}

export function ChecksPage({ scope, authority, ownTenantId }: ChecksPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const orgScope: Scope = { tenantId, projectId: scope.projectId };
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [adding, setAdding] = useState(false);
  useRecordsRefetch(["policy"], [["checks", "settings"]]);
  useRecordsRefetch(["checks"], [["checks", "flags"]]);

  const settings = useQuery({
    queryKey: ["checks", "settings", tenantId],
    queryFn: () => fetchCheckSettings(orgScope),
    enabled: Boolean(tenantId),
  });
  const flags = useQuery({
    queryKey: ["checks", "flags", tenantId, scope.projectId],
    queryFn: () => fetchFlags(orgScope),
    enabled: Boolean(tenantId),
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["checks"] });
  const labels = { ...(settings.data?.principals ?? {}), ...(flags.data?.principals ?? {}) };

  const orgSetter = useMutation({
    mutationFn: (v: { check: CheckName; mode: CheckMode }) => setCheck(orgScope, v),
    onSuccess: (s) => {
      message.success(`${CHECK_LABELS[s.check]}: ${MODE_LABELS[s.mode]} for the organization`);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });
  const remover = useMutation({
    mutationFn: (s: CheckSetting) => removeCheckSetting(orgScope, s.setting_id),
    onSuccess: () => {
      message.success("Setting removed");
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const header = (
    <Title level={2}>
      <AlertOutlined style={{ marginRight: 12 }} />
      Checks
    </Title>
  );
  if (!tenantId) {
    return (
      <div>
        {header}
        <Empty description="Choose an organization in the header to see its checks." />
      </div>
    );
  }

  const checkColumns: ColumnsType<CheckSummary> = [
    {
      title: "Check",
      key: "check",
      render: (_: unknown, c: CheckSummary) => (
        <Space orientation="vertical" size={0}>
          <Text strong>{CHECK_LABELS[c.check]}</Text>
          <Text type="secondary">{c.description}</Text>
        </Space>
      ),
    },
    {
      title: "Whole organization",
      key: "mode",
      width: 260,
      render: (_: unknown, c: CheckSummary) => (
        <Segmented<CheckMode>
          value={c.mode}
          options={modeOptions}
          onChange={(mode) => orgSetter.mutate({ check: c.check, mode })}
        />
      ),
    },
    {
      title: "Default",
      key: "default",
      width: 100,
      render: (_: unknown, c: CheckSummary) => <Text type="secondary">{MODE_LABELS[c.default_mode]}</Text>,
    },
  ];

  const narrower = (settings.data?.settings ?? []).filter((s) => s.project_id || s.agent_id);
  const settingColumns: ColumnsType<CheckSetting> = [
    { title: "Check", key: "check", render: (_: unknown, s: CheckSetting) => CHECK_LABELS[s.check] },
    { title: "Where", key: "where", render: (_: unknown, s: CheckSetting) => ruleWhere(s) },
    {
      title: "Mode",
      key: "mode",
      render: (_: unknown, s: CheckSetting) => <Tag color={MODE_COLORS[s.mode]}>{MODE_LABELS[s.mode]}</Tag>,
    },
    { title: "Set by", key: "by", render: (_: unknown, s: CheckSetting) => <PrincipalName id={s.created_by} labels={labels} /> },
    {
      title: "",
      key: "actions",
      render: (_: unknown, s: CheckSetting) => (
        <Popconfirm title="Remove this setting? The organization's mode applies there again." okText="Remove"
          onConfirm={() => remover.mutate(s)}>
          <Button size="small">Remove</Button>
        </Popconfirm>
      ),
    },
  ];

  const flagColumns: ColumnsType<Flag> = [
    { title: "When", key: "when", render: (_: unknown, f: Flag) => new Date(f.created_at).toLocaleString() },
    { title: "Person", key: "who", render: (_: unknown, f: Flag) => <PrincipalName id={f.principal_id} labels={labels} /> },
    { title: "Agent", key: "agent", render: (_: unknown, f: Flag) => <Text code>{f.agent_id || "—"}</Text> },
    { title: "Check", key: "check", render: (_: unknown, f: Flag) => CHECK_LABELS[f.check] ?? f.check },
    { title: "Found", key: "found", render: (_: unknown, f: Flag) => flagWhat(f) },
    {
      title: "Verdict",
      key: "verdict",
      render: (_: unknown, f: Flag) => <Tag color={MODE_COLORS[f.verdict]}>{f.verdict === "block" ? "Blocked" : "Flagged"}</Tag>,
    },
    {
      title: "",
      key: "open",
      render: (_: unknown, f: Flag) =>
        f.conversation_id ? (
          <Button size="small" onClick={() => navigate(`/activity/agent-actions?conversation=${encodeURIComponent(f.conversation_id)}`)}>
            Agent actions
          </Button>
        ) : null,
    },
  ];

  return (
    <div>
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        <div
          className="page-header"
          style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}
        >
          <div>
            {header}
            <Text type="secondary">{tenantId}</Text>
          </div>
          <Button icon={<ReloadOutlined />} loading={settings.isFetching || flags.isFetching} onClick={() => void refresh()}>
            Refresh
          </Button>
        </div>
        <PageIntro guide={GUIDES.toolPolicy}>
          Checks scan what your agents send and receive and record what they find, never the content.
        </PageIntro>
        {settings.isError ? (
          <Alert type="error" showIcon title="Could not load the checks" description={(settings.error as Error).message} />
        ) : null}
        <Table<CheckSummary>
          rowKey="check"
          size="small"
          columns={checkColumns}
          dataSource={settings.data?.checks ?? []}
          loading={settings.isLoading}
          pagination={false}
        />

        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
          <Title level={4} style={{ margin: 0 }}>
            Projects and agents
          </Title>
          <Button icon={<PlusOutlined />} onClick={() => setAdding(true)}>
            Add setting
          </Button>
        </div>
        <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 820 }}>
          The most specific setting applies. Block stops a tool call or withholds a tool result, also when the
          check cannot run just then. The agent's reply is only ever flagged: it has already been shown when it is
          checked.
        </Paragraph>
        <Table<CheckSetting>
          rowKey="setting_id"
          size="small"
          columns={settingColumns}
          dataSource={narrower}
          loading={settings.isLoading}
          pagination={false}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="The organization's modes apply everywhere" /> }}
        />

        <Title level={4} style={{ margin: 0 }}>
          Flags
        </Title>
        {flags.isError ? (
          <Alert type="error" showIcon title="Could not load the flags" description={(flags.error as Error).message} />
        ) : null}
        <Table<Flag>
          rowKey="outcome_id"
          size="small"
          columns={flagColumns}
          dataSource={flags.data?.flags ?? []}
          loading={flags.isLoading}
          pagination={{ pageSize: 50, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Nothing found" /> }}
        />
      </Space>

      <AddSettingDialog open={adding} scope={orgScope} onClose={() => setAdding(false)} onDone={() => void refresh()} />
    </div>
  );
}

function AddSettingDialog({ open, scope, onClose, onDone }: { open: boolean; scope: Scope; onClose: () => void; onDone: () => void }) {
  const [check, setCheckName] = useState<CheckName>("secrets");
  const [mode, setMode] = useState<CheckMode>("block");
  const [project, setProject] = useState("");
  const [agent, setAgent] = useState("");
  const saver = useMutation({
    mutationFn: () => setCheck(scope, { check, mode, project_id: project.trim() || null, agent_id: agent.trim() || null }),
    onSuccess: () => {
      message.success("Setting saved");
      setProject("");
      setAgent("");
      onDone();
      onClose();
    },
  });
  const noScope = !project.trim() && !agent.trim();
  return (
    <Modal
      open={open}
      title="Add a setting for a project or agent"
      okText="Save and record"
      okButtonProps={{ disabled: noScope, loading: saver.isPending }}
      onOk={() => saver.mutate()}
      onCancel={() => {
        saver.reset();
        onClose();
      }}
      destroyOnHidden
      width={560}
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <div>
          <Text strong>Check</Text>
          <div>
            <Radio.Group value={check} onChange={(e) => setCheckName(e.target.value as CheckName)}>
              {(Object.keys(CHECK_LABELS) as CheckName[]).map((c) => (
                <Radio key={c} value={c}>
                  {CHECK_LABELS[c]}
                </Radio>
              ))}
            </Radio.Group>
          </div>
        </div>
        <div>
          <Text strong>Mode</Text>
          <div>
            <Segmented<CheckMode> value={mode} options={modeOptions} onChange={setMode} />
          </div>
        </div>
        <div>
          <Text strong>Project</Text>
          <Input value={project} placeholder={scope.projectId ?? "A project id"} onChange={(e) => setProject(e.target.value)} />
        </div>
        <div>
          <Text strong>Agent</Text>
          <Input value={agent} placeholder="An agent id, such as core.default" onChange={(e) => setAgent(e.target.value)} />
        </div>
        {noScope ? <Text type="secondary">Name a project, an agent or both; the organization's mode is set above.</Text> : null}
        {saver.isError ? <Alert type="error" showIcon title={(saver.error as Error).message} /> : null}
      </Space>
    </Modal>
  );
}
