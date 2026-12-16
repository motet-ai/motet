/**
 * Motet - Ops Dashboard - Tool policy Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-09
 *
 * Description:
 *     The organization's tool policy and its approvers, for its admins.
 *     The page says only how rules combine; what a device command rule
 *     does is said in Add rule when the tool is core.device_shell, and the
 *     intro links to the privacy guide for the rest.
 *
 *     - Rules (GET /api/v1/tool-policy/rules): a tool, a group
 *       (mcp.github.*) or every tool (*); a project or every project; an
 *       agent or every agent; Allow, Needs approval or Deny; who added it
 *       and why. The strictest matching rule wins; a tool no rule names is
 *       allowed. A rule on core.device_shell may name a command pattern
 *       (git push *): it applies to the commands it matches on people's
 *       devices, and may also ask the person whose device it is. Add rule
 *       and Remove write an Audit row first, and the agents apply the
 *       change within seconds.
 *     - Provider tools (GET /api/v1/tool-policy/provider-tools): whether
 *       agents may use the model provider's own tools (its web search),
 *       Denied by default, with overrides per project or agent. Denied, agents
 *       use Motet's tools and every gate applies; Allowed, the rules still
 *       apply by name, and each call is recorded and checked after it runs,
 *       flag only.
 *     - Approvers (GET /api/v1/approvals/approvers): who approves calls
 *       that need approval, per project or agent. Until a project has one,
 *       the organization's admins approve there. Assign and Remove write an
 *       Audit row first.
 *
 * Dependencies:
 *     - @tanstack/react-query: the lists and the changes
 *     - ../api/oversight: rules and approvers, and their pure rules
 *     - ../api/principals: searchPrincipals for the approver picker
 *
 * Usage:
 *     <Route path="/oversight/tool-policy" element={<ToolPolicyPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - A platform admin works in the organization chosen in the header; a
 *       tenant admin in their own.
 */
import { useState } from "react";
import { Alert, Button, Empty, Input, Modal, Popconfirm, Radio, Segmented, Select, Space, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { PlusOutlined, ReloadOutlined, SafetyOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { principalOptionLabel, searchPrincipals, type PrincipalLabel } from "../api/principals";
import { GUIDES, PageIntro } from "../components/PageIntro";
import { PrincipalName } from "../components/PrincipalName";
import {
  COMMAND_TOOL,
  EFFECT_LABELS,
  addToolRule,
  assignApprover,
  commandPatternProblem,
  fetchApprovers,
  fetchProviderTools,
  fetchToolRules,
  removeApprover,
  removeProviderToolSetting,
  removeToolRule,
  setProviderTools,
  ruleWhere,
  toolPatternProblem,
  type Approver,
  type Effect,
  type ProviderToolMode,
  type ProviderToolSetting,
  type ToolRule,
} from "../api/oversight";

const { Title, Text, Paragraph } = Typography;

const EFFECT_COLORS: Record<Effect, string> = { allow: "green", ask: "blue", approve: "gold", deny: "red" };

interface ToolPolicyPageProps {
  scope: Scope;
  authority: Authority;
  ownTenantId?: string | null;
}

export function ToolPolicyPage({ scope, authority, ownTenantId }: ToolPolicyPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const orgScope: Scope = { tenantId, projectId: scope.projectId };
  const queryClient = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [assigning, setAssigning] = useState(false);
  useRecordsRefetch(["policy"], [["tool-policy"]]);

  const rules = useQuery({
    queryKey: ["tool-policy", "rules", tenantId],
    queryFn: () => fetchToolRules(orgScope),
    enabled: Boolean(tenantId),
  });
  const approvers = useQuery({
    queryKey: ["tool-policy", "approvers", tenantId],
    queryFn: () => fetchApprovers(orgScope),
    enabled: Boolean(tenantId),
  });
  const providerTools = useQuery({
    queryKey: ["tool-policy", "provider-tools", tenantId],
    queryFn: () => fetchProviderTools(orgScope),
    enabled: Boolean(tenantId),
  });
  const [addingProvider, setAddingProvider] = useState(false);
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["tool-policy"] });
  const labels = {
    ...(rules.data?.principals ?? {}),
    ...(approvers.data?.principals ?? {}),
    ...(providerTools.data?.principals ?? {}),
  };
  const setOrgProvider = useMutation({
    mutationFn: (mode: ProviderToolMode) => setProviderTools(orgScope, { mode }),
    onSuccess: (s) => {
      message.success(`Provider tools ${s.mode} for the organization`);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });
  const removeProvider = useMutation({
    mutationFn: (s: ProviderToolSetting) => removeProviderToolSetting(orgScope, s.setting_id),
    onSuccess: () => {
      message.success("Setting removed");
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const remove = useMutation({
    mutationFn: (rule: ToolRule) => removeToolRule(orgScope, rule.rule_id),
    onSuccess: (rule) => {
      message.success(`Rule for ${rule.tool} removed`);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });
  const unassign = useMutation({
    mutationFn: (a: Approver) => removeApprover(orgScope, a.grant_id),
    onSuccess: () => {
      message.success("Approver removed");
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const header = (
    <Title level={2}>
      <SafetyOutlined style={{ marginRight: 12 }} />
      Tool policy
    </Title>
  );
  if (!tenantId) {
    return (
      <div>
        {header}
        <Empty description="Choose an organization in the header to see its tool policy." />
      </div>
    );
  }

  const ruleColumns: ColumnsType<ToolRule> = [
    {
      title: "Tool",
      key: "tool",
      render: (_: unknown, r: ToolRule) => (
        <Space orientation="vertical" size={0}>
          <Text code>{r.tool}</Text>
          {r.command ? <Text type="secondary" style={{ fontSize: 12 }}>command <Text code>{r.command}</Text></Text> : null}
        </Space>
      ),
    },
    {
      title: "Effect",
      key: "effect",
      render: (_: unknown, r: ToolRule) => <Tag color={EFFECT_COLORS[r.effect]}>{EFFECT_LABELS[r.effect]}</Tag>,
    },
    { title: "Where", key: "where", render: (_: unknown, r: ToolRule) => ruleWhere(r) },
    {
      title: "Note",
      key: "note",
      render: (_: unknown, r: ToolRule) => <Text type="secondary">{r.note || "—"}</Text>,
    },
    {
      title: "Added by",
      key: "by",
      render: (_: unknown, r: ToolRule) => <PrincipalName id={r.created_by} labels={labels} />,
    },
    {
      title: "",
      key: "actions",
      render: (_: unknown, r: ToolRule) => (
        <Popconfirm title={`Remove the rule for ${r.tool}?`} okText="Remove" onConfirm={() => remove.mutate(r)}>
          <Button size="small">Remove</Button>
        </Popconfirm>
      ),
    },
  ];

  const providerColumns: ColumnsType<ProviderToolSetting> = [
    { title: "Where", key: "where", render: (_: unknown, p: ProviderToolSetting) => ruleWhere(p) },
    {
      title: "Provider tools",
      key: "mode",
      render: (_: unknown, p: ProviderToolSetting) => (
        <Tag color={p.mode === "allowed" ? "gold" : "default"}>{p.mode === "allowed" ? "Allowed" : "Denied"}</Tag>
      ),
    },
    { title: "Set by", key: "by", render: (_: unknown, p: ProviderToolSetting) => <PrincipalName id={p.created_by} labels={labels} /> },
    {
      title: "",
      key: "actions",
      render: (_: unknown, p: ProviderToolSetting) => (
        <Popconfirm title="Remove this setting?" okText="Remove" onConfirm={() => removeProvider.mutate(p)}>
          <Button size="small">Remove</Button>
        </Popconfirm>
      ),
    },
  ];

  const approverColumns: ColumnsType<Approver> = [
    {
      title: "Approver",
      key: "who",
      render: (_: unknown, a: Approver) => <PrincipalName id={a.principal_id} labels={labels} />,
    },
    { title: "Where", key: "where", render: (_: unknown, a: Approver) => ruleWhere(a) },
    {
      title: "Assigned by",
      key: "by",
      render: (_: unknown, a: Approver) => <PrincipalName id={a.assigned_by} labels={labels} />,
    },
    {
      title: "",
      key: "actions",
      render: (_: unknown, a: Approver) => (
        <Popconfirm title="Remove this approver?" okText="Remove" onConfirm={() => unassign.mutate(a)}>
          <Button size="small">Remove</Button>
        </Popconfirm>
      ),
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
          <Space wrap>
            <Button icon={<ReloadOutlined />} loading={rules.isFetching} onClick={() => void refresh()}>
              Refresh
            </Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setAdding(true)}>
              Add rule
            </Button>
          </Space>
        </div>
        <PageIntro guide={GUIDES.toolPolicy}>
          Which tools your agents may use. The strictest matching rule wins; a tool no rule names is allowed.
        </PageIntro>
        {rules.isError ? (
          <Alert type="error" showIcon title="Could not load the rules" description={(rules.error as Error).message} />
        ) : null}
        <Table<ToolRule>
          rowKey="rule_id"
          size="small"
          columns={ruleColumns}
          dataSource={rules.data?.rules ?? []}
          loading={rules.isLoading}
          pagination={{ pageSize: 50, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No rules: every tool is allowed" /> }}
        />

        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
          <Title level={4} style={{ margin: 0 }}>
            Provider tools
          </Title>
          <Space wrap>
            <Segmented<ProviderToolMode>
              value={providerTools.data?.mode ?? "denied"}
              options={[
                { value: "denied", label: "Denied" },
                { value: "allowed", label: "Allowed" },
              ]}
              onChange={(mode) => setOrgProvider.mutate(mode)}
            />
            <Button icon={<PlusOutlined />} onClick={() => setAddingProvider(true)}>
              Add setting
            </Button>
          </Space>
        </div>
        <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 820 }}>
          Tools a model runs inside its provider, such as its web search. Allowed, they cannot wait for approval or be
          blocked; they are only checked after they run.
        </Paragraph>
        <Table<ProviderToolSetting>
          rowKey="setting_id"
          size="small"
          columns={providerColumns}
          dataSource={(providerTools.data?.settings ?? []).filter((p) => p.project_id || p.agent_id)}
          loading={providerTools.isLoading}
          pagination={false}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="The organization's setting applies everywhere" /> }}
        />

        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
          <Title level={4} style={{ margin: 0 }}>
            Approvers
          </Title>
          <Button icon={<PlusOutlined />} onClick={() => setAssigning(true)}>
            Assign approver
          </Button>
        </div>
        <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 820 }}>
          Where a project has no approver, your admins approve.
        </Paragraph>
        <Table<Approver>
          rowKey="grant_id"
          size="small"
          columns={approverColumns}
          dataSource={approvers.data?.approvers ?? []}
          loading={approvers.isLoading}
          pagination={{ pageSize: 50, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No approvers: admins approve" /> }}
        />
      </Space>

      <AddRuleDialog open={adding} scope={orgScope} onClose={() => setAdding(false)} onAdded={() => void refresh()} />
      <ProviderToolDialog
        open={addingProvider}
        scope={orgScope}
        onClose={() => setAddingProvider(false)}
        onDone={() => void refresh()}
      />
      <AssignApproverDialog
        open={assigning}
        scope={orgScope}
        onClose={() => setAssigning(false)}
        onAssigned={() => void refresh()}
      />
    </div>
  );
}

interface DialogProps {
  open: boolean;
  scope: Scope;
  onClose: () => void;
}

function AddRuleDialog({ open, scope, onClose, onAdded }: DialogProps & { onAdded: () => void }) {
  const [tool, setTool] = useState("");
  const [command, setCommand] = useState("");
  const [effect, setEffect] = useState<Effect>("approve");
  const [project, setProject] = useState("");
  const [agent, setAgent] = useState("");
  const [note, setNote] = useState("");
  const onCommands = tool.trim() === COMMAND_TOOL;
  const problem = (tool.trim() ? toolPatternProblem(tool) : "Name a tool, a group or *.")
    ?? commandPatternProblem(tool, onCommands ? command : "", effect);
  const adder = useMutation({
    mutationFn: () =>
      addToolRule(scope, {
        tool: tool.trim(), effect, command: onCommands ? command.trim() || null : null,
        project_id: project.trim() || null, agent_id: agent.trim() || null, note,
      }),
    onSuccess: (rule) => {
      message.success(`Rule for ${rule.tool} added`);
      setTool("");
      setNote("");
      onAdded();
      onClose();
    },
  });
  return (
    <Modal
      open={open}
      title="Add a rule"
      okText="Add and record"
      okButtonProps={{ disabled: Boolean(problem), loading: adder.isPending }}
      onOk={() => adder.mutate()}
      onCancel={() => {
        adder.reset();
        onClose();
      }}
      destroyOnHidden
      width={560}
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <div>
          <Text strong>Tool</Text>
          <Input autoFocus value={tool} placeholder="mcp.github.create_issue, mcp.github.* or *" onChange={(e) => setTool(e.target.value)} />
          {tool.trim() && problem ? <Text type="danger" style={{ fontSize: 12 }}>{problem}</Text> : null}
        </div>
        {onCommands ? (
          <div>
            <Text strong>Command</Text>
            <Input value={command} placeholder="git push * (empty: every command)" onChange={(e) => setCommand(e.target.value)} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              Words compared one by one, * within a word, a last * for any further words. The rule applies on people's
              devices whatever their own rules say.
            </Text>
          </div>
        ) : null}
        <div>
          <Text strong>Effect</Text>
          <div>
            <Radio.Group value={effect} onChange={(e) => setEffect(e.target.value as Effect)}>
              <Radio value="approve">Needs approval</Radio>
              {onCommands ? <Radio value="ask">Asks the person</Radio> : null}
              <Radio value="deny">Deny</Radio>
              <Radio value="allow">Allow</Radio>
            </Radio.Group>
          </div>
        </div>
        <div>
          <Text strong>Project</Text>
          <Input value={project} placeholder={scope.projectId ?? "Every project"} onChange={(e) => setProject(e.target.value)} />
        </div>
        <div>
          <Text strong>Agent</Text>
          <Input value={agent} placeholder="Every agent (or an agent id, such as core.default)" onChange={(e) => setAgent(e.target.value)} />
        </div>
        <div>
          <Text strong>Note</Text>
          <Input value={note} maxLength={300} placeholder="Why, for the next admin" onChange={(e) => setNote(e.target.value)} />
        </div>
        {adder.isError ? <Alert type="error" showIcon title={(adder.error as Error).message} /> : null}
      </Space>
    </Modal>
  );
}

function AssignApproverDialog({ open, scope, onClose, onAssigned }: DialogProps & { onAssigned: () => void }) {
  const [query, setQuery] = useState("");
  const [person, setPerson] = useState<string | null>(null);
  const [picked, setPicked] = useState<PrincipalLabel | null>(null);
  const [project, setProject] = useState("");
  const [agent, setAgent] = useState("");
  const people = useQuery({
    queryKey: ["audit-principals", scope.tenantId, query],
    queryFn: () => searchPrincipals(scope, query),
    staleTime: 60_000,
    enabled: open,
  });
  const options = [...(people.data ?? [])];
  if (picked && !options.some((o) => o.principal_id === picked.principal_id)) options.unshift(picked);
  const assigner = useMutation({
    mutationFn: () =>
      assignApprover(scope, { principal_id: person ?? "", project_id: project.trim() || null, agent_id: agent.trim() || null }),
    onSuccess: () => {
      message.success("Approver assigned");
      setPerson(null);
      setPicked(null);
      onAssigned();
      onClose();
    },
  });
  return (
    <Modal
      open={open}
      title="Assign an approver"
      okText="Assign and record"
      okButtonProps={{ disabled: !person, loading: assigner.isPending }}
      onOk={() => assigner.mutate()}
      onCancel={() => {
        assigner.reset();
        onClose();
      }}
      destroyOnHidden
      width={560}
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <div>
          <Text strong>Who</Text>
          <Select
            showSearch
            style={{ width: "100%" }}
            placeholder="Search people by name or email"
            filterOption={false}
            value={person ?? undefined}
            onSearch={setQuery}
            loading={people.isFetching}
            notFoundContent={people.isError ? "Could not search people" : "No one matches"}
            options={options.map((p) => ({ value: p.principal_id, label: principalOptionLabel(p) }))}
            onChange={(id: string) => {
              setPerson(id);
              setPicked(options.find((p) => p.principal_id === id) ?? null);
            }}
          />
        </div>
        <div>
          <Text strong>Project</Text>
          <Input value={project} placeholder={scope.projectId ?? "Every project"} onChange={(e) => setProject(e.target.value)} />
        </div>
        <div>
          <Text strong>Agent</Text>
          <Input value={agent} placeholder="Every agent" onChange={(e) => setAgent(e.target.value)} />
        </div>
        {assigner.isError ? <Alert type="error" showIcon title={(assigner.error as Error).message} /> : null}
      </Space>
    </Modal>
  );
}

function ProviderToolDialog({ open, scope, onClose, onDone }: DialogProps & { onDone: () => void }) {
  const [mode, setMode] = useState<ProviderToolMode>("allowed");
  const [project, setProject] = useState("");
  const [agent, setAgent] = useState("");
  const saver = useMutation({
    mutationFn: () => setProviderTools(scope, { mode, project_id: project.trim() || null, agent_id: agent.trim() || null }),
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
      title="Provider tools for a project or agent"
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
        <Segmented<ProviderToolMode>
          value={mode}
          options={[
            { value: "denied", label: "Denied" },
            { value: "allowed", label: "Allowed" },
          ]}
          onChange={setMode}
        />
        <div>
          <Text strong>Project</Text>
          <Input value={project} placeholder={scope.projectId ?? "A project id"} onChange={(e) => setProject(e.target.value)} />
        </div>
        <div>
          <Text strong>Agent</Text>
          <Input value={agent} placeholder="An agent id, such as core.default" onChange={(e) => setAgent(e.target.value)} />
        </div>
        {saver.isError ? <Alert type="error" showIcon title={(saver.error as Error).message} /> : null}
      </Space>
    </Modal>
  );
}
